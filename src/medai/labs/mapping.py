"""Агент сопоставления: название с бланка → канонический биомаркер.

Задача, которую не решить кодом: на бланках «Гемоглобин», «HGB», «Hb»,
«Гемоглобин (HGB)» — это одно и то же, а «Нейтрофилы» и «Нейтрофилы %» —
разное. Правил тут не написать, зато модель справляется хорошо.

Что делает модель: подбирает соответствие названию среди 191 биомаркера
справочника EFLM, предлагает LOINC-код и каноническую единицу.
Что модель НЕ делает: не считает и не пересчитывает значения. Коэффициенты
живут в units.py, потому что выдуманный множитель испортил бы архив молча.

Справочник EFLM англоязычный (191 аналит), поэтому русские названия с
бланков напрямую в него не попадают — это и есть причина существования
этого модуля.

Результат сопоставления сохраняется как BiomarkerAlias с confirmed=False
и ждёт подтверждения человеком. Подтверждённое живёт вечно: один и тот же
бланк больше не потребует вопросов.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from medai.config import settings
from medai.labs.extract import normalize_name
from medai.labs.units import normalize_unit
from medai.llm.base import LLMError, build_client
from medai.models import Biomarker, BiomarkerAlias

log = logging.getLogger(__name__)

# Ниже этого порога сопоставление не применяется даже как предложение.
MIN_CONFIDENCE = 0.5


MAPPING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "mappings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name_raw": {
                        "type": "string",
                        "description": "Название с бланка, точно как передано",
                    },
                    "canonical_name": {
                        "type": "string",
                        "description": (
                            "Точное название из предложенного справочника, если "
                            "показатель там есть. Иначе пустая строка."
                        ),
                    },
                    "english_name": {
                        "type": "string",
                        "description": (
                            "Общепринятое английское название показателя. "
                            "Заполняется всегда, даже если в справочнике его нет."
                        ),
                    },
                    "loinc_code": {
                        "type": "string",
                        "description": "LOINC-код, если уверен. Иначе пустая строка.",
                    },
                    "canonical_unit": {
                        "type": "string",
                        "description": "Обычная единица для этого показателя, как на бланках",
                    },
                    "category": {
                        "type": "string",
                        "description": (
                            "Раздел: гематология, биохимия, гормоны, липиды, "
                            "витамины и микроэлементы, иммунология, коагулограмма, прочее"
                        ),
                    },
                    "confidence": {
                        "type": "number",
                        "description": "Уверенность в сопоставлении, 0..1",
                    },
                },
                "required": ["name_raw", "english_name", "confidence"],
            },
        }
    },
    "required": ["mappings"],
}


def build_prompt(names: list[str], dictionary: list[str]) -> str:
    listing = "\n".join(f"- {name}" for name in dictionary)
    targets = "\n".join(f"- {name}" for name in names)
    return f"""Сопоставь названия показателей с русских лабораторных бланков со
справочником биомаркеров.

СПРАВОЧНИК (англоязычный, {len(dictionary)} позиций):
{listing}

НАЗВАНИЯ С БЛАНКОВ:
{targets}

Правила:

1. Если показатель есть в справочнике — верни его название ТОЧНО как в списке,
   символ в символ. Это ключ, по которому подтянутся данные биологической
   вариабельности.

2. Если показателя в справочнике нет (например «Цветной показатель»,
   «Тромбокрит») — оставь canonical_name пустым, но обязательно заполни
   english_name общепринятым английским названием.

3. Различай похожее, но разное:
   - абсолютное количество и процент («Нейтрофилы» и «Нейтрофилы %») — РАЗНЫЕ
   - общий и свободный («Тестостерон» и «Тестостерон свободный») — РАЗНЫЕ
   - прямой и общий («Билирубин общий» и «Билирубин прямой») — РАЗНЫЕ

4. Учитывай сокращения и латиницу: HGB = Гемоглобин, RBC = Эритроциты,
   WBC = Лейкоциты, PLT = Тромбоциты, ALT/АЛТ, AST/АСТ, TSH/ТТГ.

5. confidence ставь честно. Если сомневаешься — ниже 0.7, это отправит
   сопоставление на подтверждение человеком.

6. LOINC-код указывай только если уверен. Пустая строка лучше выдуманного кода.

Верни результат вызовом инструмента."""


@dataclass
class MappingProposal:
    name_raw: str
    english_name: str
    canonical_name: str | None
    loinc_code: str | None
    canonical_unit: str | None
    category: str | None
    confidence: float
    matched_existing: bool = False
    note: str | None = None

    @property
    def is_confident(self) -> bool:
        return self.confidence >= 0.7 and self.note is None


def detect_collisions(proposals: list[MappingProposal]) -> list[MappingProposal]:
    """Поймать разные показатели, сведённые к одному биомаркеру.

    Наблюдалось на практике: «Нейтрофилы» и «Нейтрофилы %» модель сводит к
    Neutrophils, несмотря на явный запрет в промпте. Склеить абсолютное
    количество (2.0 ×10⁹/л) с долей (50%) — значит получить бессмысленный
    ряд, причём молча.

    Промпт такое не гарантирует, а проверка — гарантирует: если на одну
    цель претендует больше одного названия, все они уходят на подтверждение
    человеком.
    """
    targets: dict[str, list[MappingProposal]] = {}
    for proposal in proposals:
        key = (proposal.canonical_name or proposal.english_name).strip().lower()
        targets.setdefault(key, []).append(proposal)

    for key, group in targets.items():
        if len(group) < 2:
            continue
        others = [p.name_raw for p in group]
        for proposal in group:
            rivals = [name for name in others if name != proposal.name_raw]
            proposal.note = (
                f"на ту же цель претендует: {', '.join(rivals)} — "
                "возможно, это разные показатели"
            )

    return proposals


async def _dictionary(session: AsyncSession) -> list[str]:
    """Названия справочника, у которых есть данные биовариабельности."""
    stmt = select(Biomarker.canonical_name).where(Biomarker.cvi.isnot(None))
    return sorted(await session.scalars(stmt))


async def unmapped_names(session: AsyncSession, user_id: int) -> list[str]:
    """Названия из подтверждённых бланков, для которых нет сопоставления."""
    from medai.models import LabReport, LabResult, ReportStatus

    stmt = (
        select(LabResult.name_raw)
        .join(LabReport, LabResult.report_id == LabReport.id)
        .where(
            LabReport.user_id == user_id,
            LabReport.status == ReportStatus.CONFIRMED,
            LabResult.biomarker_id.is_(None),
        )
    )
    raw_names = list(await session.scalars(stmt))

    known = set(await session.scalars(select(BiomarkerAlias.alias_norm)))
    seen: dict[str, str] = {}
    for name in raw_names:
        key = normalize_name(name)
        if key not in known and key not in seen:
            seen[key] = name
    return list(seen.values())


async def propose(session: AsyncSession, names: list[str]) -> list[MappingProposal]:
    """Спросить модель, чему соответствуют названия."""
    if not names:
        return []

    dictionary = await _dictionary(session)
    client = build_client(settings.llm_config("chat"))

    try:
        payload = await client.extract([], build_prompt(names, dictionary), MAPPING_SCHEMA)
    except (LLMError, json.JSONDecodeError):
        log.exception("Сопоставление не удалось")
        return []

    known = {name.lower(): name for name in dictionary}
    proposals: list[MappingProposal] = []

    for item in payload.get("mappings") or []:
        name_raw = (item.get("name_raw") or "").strip()
        if not name_raw:
            continue

        canonical = (item.get("canonical_name") or "").strip()
        # Модель могла слегка исказить название справочника — принимаем
        # только точное совпадение, иначе данные CVI подтянутся не те.
        matched = known.get(canonical.lower()) if canonical else None

        confidence = float(item.get("confidence") or 0.0)
        if confidence < MIN_CONFIDENCE:
            continue

        proposals.append(
            MappingProposal(
                name_raw=name_raw,
                english_name=(item.get("english_name") or name_raw).strip(),
                canonical_name=matched,
                loinc_code=(item.get("loinc_code") or "").strip() or None,
                canonical_unit=normalize_unit(item.get("canonical_unit")),
                category=(item.get("category") or "").strip() or None,
                confidence=confidence,
                matched_existing=matched is not None,
            )
        )

    return detect_collisions(proposals)


async def apply(
    session: AsyncSession, proposal: MappingProposal, confirmed: bool
) -> Biomarker:
    """Записать сопоставление: алиас + при необходимости новый биомаркер."""
    marker: Biomarker | None = None

    if proposal.canonical_name:
        marker = await session.scalar(
            select(Biomarker).where(Biomarker.canonical_name == proposal.canonical_name)
        )

    if marker is None:
        # Показателя нет в EFLM — заводим свой. Без CVI: порог значимости
        # для него честно останется неизвестным.
        marker = await session.scalar(
            select(Biomarker).where(Biomarker.canonical_name == proposal.english_name)
        )
        if marker is None:
            marker = Biomarker(canonical_name=proposal.english_name)
            session.add(marker)
            await session.flush()

    marker.name_ru = marker.name_ru or proposal.name_raw
    marker.loinc_code = marker.loinc_code or proposal.loinc_code
    marker.canonical_unit = marker.canonical_unit or proposal.canonical_unit
    marker.category = marker.category or proposal.category

    key = normalize_name(proposal.name_raw)
    alias = await session.scalar(
        select(BiomarkerAlias).where(BiomarkerAlias.alias_norm == key)
    )
    if alias is None:
        alias = BiomarkerAlias(
            biomarker_id=marker.id,
            alias_raw=proposal.name_raw,
            alias_norm=key,
            confirmed=confirmed,
        )
        session.add(alias)
    else:
        alias.biomarker_id = marker.id
        alias.confirmed = alias.confirmed or confirmed

    return marker


async def link_results(session: AsyncSession, user_id: int) -> int:
    """Проставить biomarker_id в результатах по подтверждённым алиасам.

    Применяется и к уже загруженным бланкам: словарь, выросший сегодня,
    оживляет архив, залитый месяц назад.
    """
    from medai.models import LabReport, LabResult

    aliases = {
        alias.alias_norm: alias.biomarker_id
        for alias in await session.scalars(select(BiomarkerAlias))
    }
    if not aliases:
        return 0

    stmt = (
        select(LabResult)
        .join(LabReport, LabResult.report_id == LabReport.id)
        .where(LabReport.user_id == user_id, LabResult.biomarker_id.is_(None))
    )

    linked = 0
    for result in await session.scalars(stmt):
        marker_id = aliases.get(normalize_name(result.name_raw))
        if marker_id:
            result.biomarker_id = marker_id
            linked += 1
    return linked
