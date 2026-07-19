"""Извлечение показателей из бланка в два прогона со сверкой.

Что известно из замеров
-----------------------
На двух реальных бланках (биохимия с графическими шкалами референсов и
водяным знаком; гематология на 25 строк) GLM-4.6V извлёк ВСЁ верно —
значения, единицы, границы референсов и пометки отклонений. Ошибок не
зафиксировано.

Это важная оговорка: два бланка — не доказательство надёжности. Оба были
цифровыми изображениями хорошего качества. На фото под углом, при плохом
свете и на многостраничных бланках поведение не проверялось.

Зачем тогда два прогона
-----------------------
Не потому, что наблюдался пропуск строк — не наблюдался. А потому, что
цена молчаливой ошибки асимметрична: неверное число не выдаёт себя ничем,
ложится в архив и годами портит тренды и вердикты RCV. На подписочном
тарифе второй прогон ничего не стоит, а срабатывает параллельно.

Ключевая деталь реализации: прогоны РАСКОРРЕЛИРОВАНЫ. При temperature=0
модель почти детерминирована, и два одинаковых запроса совпали бы даже
будучи оба неверными — такая «сверка» подтверждала бы сама себя. Поэтому
второй прогон идёт с другой температурой и иначе сформулированным
промптом (чтение снизу вверх с явным пересчётом строк).

    строка есть в обоих, значения совпали   → доверяем
    строка есть в обоих, значения разошлись → на проверку
    строка есть только в одном прогоне      → на проверку

Экран подтверждения получается точечным: человек смотрит спорные строки,
а не весь бланк.
"""

from __future__ import annotations

import asyncio
import re
from difflib import SequenceMatcher
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from medai.config import settings
from medai.labs.schema import EXTRACTION_PROMPT, EXTRACTION_SCHEMA, VERIFICATION_PROMPT
from medai.llm import build_client

# Причины, по которым строка отправляется на проверку человеком.
REASON_VALUE_MISMATCH = "прогоны дали разные значения"
REASON_UNIT_MISMATCH = "прогоны дали разные единицы"
REASON_SINGLE_PASS = "строка найдена только в одном прогоне"
REASON_UNPARSED = "значение не разобрано как число"

# Порог схожести названий при нечётком сопоставлении строк между прогонами.
NAME_MATCH_THRESHOLD = 0.82


def normalize_name(name: str) -> str:
    """Ключ для сопоставления строк между прогонами."""
    cleaned = re.sub(r"[\s ]+", " ", (name or "").strip().lower())
    return re.sub(r"[^\wа-яё%()/ .-]", "", cleaned)


def parse_number(raw: str | None) -> float | None:
    """Число из строки бланка. Десятичная запятая, пробелы-разделители.

    Не трогает качественные результаты («не обнаружено») — для них вернёт None,
    и значение уедет в отдельное текстовое поле.
    """
    if raw is None:
        return None
    text = str(raw).strip().replace(" ", " ")
    # Ведущие знаки сравнения: "<0.5", "> 1000"
    text = re.sub(r"^[<>≤≥]\s*", "", text)
    text = text.replace(" ", "").replace(",", ".")
    match = re.match(r"^-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group())
    except ValueError:
        return None


@dataclass
class ExtractedRow:
    name_raw: str
    value_raw: str | None = None
    unit_raw: str | None = None
    ref_low_raw: str | None = None
    ref_high_raw: str | None = None
    abnormal: bool = False

    value: float | None = None
    ref_low: float | None = None
    ref_high: float | None = None
    value_text: str | None = None

    needs_review: bool = False
    review_reason: str | None = None
    seen_in_passes: int = 1

    def finalize(self) -> ExtractedRow:
        """Разобрать числа и пометить то, что требует внимания."""
        self.value = parse_number(self.value_raw)
        self.ref_low = parse_number(self.ref_low_raw)
        self.ref_high = parse_number(self.ref_high_raw)

        if self.value is None and self.value_raw:
            # Качественный результат — это нормально, не ошибка.
            self.value_text = str(self.value_raw).strip()

        if self.value is None and self.value_text is None:
            self._flag(REASON_UNPARSED)
        return self

    def _flag(self, reason: str) -> None:
        self.needs_review = True
        self.review_reason = (
            reason if not self.review_reason else f"{self.review_reason}; {reason}"
        )


@dataclass
class ExtractionResult:
    lab_name: str | None = None
    collected_at: str | None = None
    rows: list[ExtractedRow] = field(default_factory=list)
    passes: int = 1

    @property
    def needs_review(self) -> list[ExtractedRow]:
        return [r for r in self.rows if r.needs_review]

    @property
    def confident(self) -> list[ExtractedRow]:
        return [r for r in self.rows if not r.needs_review]

    def summary(self) -> str:
        total, flagged = len(self.rows), len(self.needs_review)
        if not flagged:
            return f"{total} показателей, расхождений между прогонами нет"
        return f"{total} показателей, на проверку: {flagged}"


def _to_rows(payload: dict[str, Any]) -> list[ExtractedRow]:
    rows: list[ExtractedRow] = []
    for item in payload.get("results") or []:
        name = (item.get("name") or "").strip()
        if not name:
            continue
        rows.append(
            ExtractedRow(
                name_raw=name,
                value_raw=item.get("value"),
                unit_raw=(item.get("unit") or "").strip() or None,
                ref_low_raw=(item.get("ref_low") or "").strip() or None,
                ref_high_raw=(item.get("ref_high") or "").strip() or None,
                abnormal=bool(item.get("abnormal")),
            )
        )
    return rows


def _fuzzy_match(
    key: str, row: ExtractedRow, index: dict[str, ExtractedRow], used: set[str]
) -> str | None:
    """Найти ту же строку, записанную чуть иначе.

    Прогоны транскрибируют сокращения по-разному ("Относит.ширина" против
    "Относ.ширина"), и точное сравнение имён задваивает такие строки.
    Считаем строки одинаковыми при похожем названии И совпадающем значении —
    одного лишь сходства имён мало, легко склеить "Нейтрофилы" с
    "Нейтрофилы %".
    """
    value = parse_number(row.value_raw)
    best_key, best_ratio = None, 0.0

    for candidate_key, candidate in index.items():
        if candidate_key in used:
            continue
        if parse_number(candidate.value_raw) != value:
            continue
        ratio = SequenceMatcher(None, key, candidate_key).ratio()
        if ratio > best_ratio:
            best_key, best_ratio = candidate_key, ratio

    return best_key if best_ratio >= NAME_MATCH_THRESHOLD else None


def reconcile(
    first: list[ExtractedRow], second: list[ExtractedRow]
) -> list[ExtractedRow]:
    """Свести два прогона, пометив расхождения.

    Порядок строк берём из того прогона, который нашёл больше — он полнее.
    """
    if len(second) > len(first):
        first, second = second, first

    index = {normalize_name(r.name_raw): r for r in second}
    merged: list[ExtractedRow] = []
    matched: set[str] = set()

    for row in first:
        key = normalize_name(row.name_raw)
        twin = index.get(key)

        if twin is None or key in matched:
            # Точного совпадения нет — возможно, название записано иначе.
            alt_key = _fuzzy_match(key, row, index, matched)
            if alt_key is not None:
                key, twin = alt_key, index[alt_key]

        if twin is None:
            row.seen_in_passes = 1
            row._flag(REASON_SINGLE_PASS)
            merged.append(row.finalize())
            continue

        matched.add(key)
        row.seen_in_passes = 2

        # Сравниваем разобранные числа, а не строки: "5,0" и "5.0" это одно.
        a, b = parse_number(row.value_raw), parse_number(twin.value_raw)
        if a is not None and b is not None:
            if a != b:
                row._flag(f"{REASON_VALUE_MISMATCH} ({row.value_raw} / {twin.value_raw})")
        elif (row.value_raw or "").strip().lower() != (twin.value_raw or "").strip().lower():
            row._flag(f"{REASON_VALUE_MISMATCH} ({row.value_raw} / {twin.value_raw})")

        if (row.unit_raw or "") != (twin.unit_raw or ""):
            row._flag(f"{REASON_UNIT_MISMATCH} ({row.unit_raw} / {twin.unit_raw})")

        # Референс достраиваем из второго прогона, если в первом его нет.
        row.ref_low_raw = row.ref_low_raw or twin.ref_low_raw
        row.ref_high_raw = row.ref_high_raw or twin.ref_high_raw
        row.abnormal = row.abnormal or twin.abnormal

        merged.append(row.finalize())

    # Строки, которые нашёл только второй прогон.
    for key, row in index.items():
        if key not in matched:
            row.seen_in_passes = 1
            row._flag(REASON_SINGLE_PASS)
            merged.append(row.finalize())

    return merged


async def extract_once(
    images: list[Path],
    prompt: str = EXTRACTION_PROMPT,
    temperature: float | None = None,
) -> dict[str, Any]:
    """Один прогон модели по бланку."""
    config = settings.llm_config("parser")
    if temperature is not None:
        config = replace(config, temperature=temperature)
    client = build_client(config)
    return await client.extract(images, prompt, EXTRACTION_SCHEMA)


async def extract(images: list[Path], passes: int = 2) -> ExtractionResult:
    """Извлечь показатели. По умолчанию два раскоррелированных прогона.

    Второй прогон намеренно отличается от первого температурой и промптом.
    Одинаковый запрос к модели при temperature=0 почти детерминирован, и
    два таких прогона совпали бы даже будучи оба неверными — «сверка»
    подтверждала бы сама себя. Расхождение имеет смысл только между
    независимыми попытками.

    Прогоны идут параллельно: вдвое больше вызовов, столько же ожидания.
    """
    if passes < 2:
        payload = await extract_once(images)
        rows = [r.finalize() for r in _to_rows(payload)]
        return ExtractionResult(
            lab_name=payload.get("lab_name") or None,
            collected_at=payload.get("collected_at") or None,
            rows=rows,
            passes=1,
        )

    first_payload, second_payload = await asyncio.gather(
        extract_once(images, EXTRACTION_PROMPT, temperature=0.0),
        extract_once(images, VERIFICATION_PROMPT, temperature=0.4),
    )

    rows = reconcile(_to_rows(first_payload), _to_rows(second_payload))
    return ExtractionResult(
        lab_name=first_payload.get("lab_name") or second_payload.get("lab_name") or None,
        collected_at=(
            first_payload.get("collected_at") or second_payload.get("collected_at") or None
        ),
        rows=rows,
        passes=2,
    )
