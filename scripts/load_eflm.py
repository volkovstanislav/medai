"""Загрузка базы биологической вариабельности EFLM в справочник биомаркеров.

Источник: https://biologicalvariation.eu/api/meta_calculations — открытый JSON
без авторизации. Отдаёт медианы CVI и CVG с 95% доверительными интервалами по
мета-анализу. Это входы формулы RCV.

Эндпоинты не версионированы, поэтому кэшируем локально и дёргаем не в рантайме,
а этим скриптом раз в квартал.

Запуск:
    python scripts/load_eflm.py            # скачать и загрузить
    python scripts/load_eflm.py --cache X  # взять из локального файла

Ограничение: лицензия EFLM на редистрибуцию не проверена. Для личного
использования вопросов нет; при появлении сторонних пользователей условия
надо выяснить отдельно.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from medai.db import init_db, session_scope  # noqa: E402
from medai.models import Biomarker  # noqa: E402

API_URL = "https://biologicalvariation.eu/api/meta_calculations"
CACHE_PATH = Path(__file__).resolve().parents[1] / "data" / "eflm_meta.json"

# Предпочтительная матрица: анализы сдаются в сыворотке/плазме.
MATRIX_PRIORITY = ["Serum/plasma", "Plasma", "Whole Blood"]


def _matrix_rank(meta: dict[str, Any]) -> int:
    name = (meta.get("matrix") or {}).get("matrix_expansion") or ""
    return MATRIX_PRIORITY.index(name) if name in MATRIX_PRIORITY else len(MATRIX_PRIORITY)


def _pick(metas: list[dict[str, Any]], var_type: str) -> dict[str, Any] | None:
    """Выбрать оценку нужного типа, предпочитая сыворотку/плазму."""
    candidates = [m for m in metas if m.get("var_type") == var_type and m.get("median")]
    if not candidates:
        return None
    return sorted(candidates, key=_matrix_rank)[0]


def _aliases(analyte: dict[str, Any]) -> list[str]:
    """alternate_names лежит строкой вида '{ "0" : "17OHP" }'."""
    raw = analyte.get("alternate_names")
    if not raw:
        return []
    try:
        return [v for v in json.loads(raw).values() if v]
    except (json.JSONDecodeError, AttributeError):
        return []


async def fetch(cache: Path | None) -> list[dict[str, Any]]:
    if cache and cache.exists():
        print(f"Читаю кэш: {cache}")
        payload = json.loads(cache.read_text(encoding="utf-8"))
    else:
        print(f"Скачиваю {API_URL} ...")
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.get(API_URL)
            resp.raise_for_status()
            payload = resp.json()
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"Кэш сохранён: {CACHE_PATH}")

    return payload["data"] if isinstance(payload, dict) else payload


async def load(cache: Path | None) -> None:
    await init_db()
    items = await fetch(cache)
    print(f"Аналитов в выдаче: {len(items)}")

    created = updated = skipped = 0

    async with session_scope() as session:
        for item in items:
            analyte = item.get("analyte") or {}
            metas = item.get("metas") or []

            name = analyte.get("full_name") or analyte.get("display_name")
            if not name:
                skipped += 1
                continue

            cvi_meta = _pick(metas, ":cvi")
            cvg_meta = _pick(metas, ":cvg")
            if not cvi_meta and not cvg_meta:
                skipped += 1
                continue

            canonical = name.strip()
            existing = await session.scalar(
                select(Biomarker).where(Biomarker.canonical_name == canonical)
            )
            marker = existing or Biomarker(canonical_name=canonical)

            if cvi_meta:
                marker.cvi = float(cvi_meta["median"])
                lo, hi = cvi_meta.get("lower"), cvi_meta.get("upper")
                marker.cvi_ci_low = float(lo) if lo else None
                marker.cvi_ci_high = float(hi) if hi else None
            if cvg_meta:
                marker.cvg = float(cvg_meta["median"])

            marker.bv_source = "EFLM biologicalvariation.eu"

            if existing:
                updated += 1
            else:
                session.add(marker)
                created += 1

    print(f"Создано: {created}, обновлено: {updated}, пропущено: {skipped}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cache",
        type=Path,
        nargs="?",
        const=CACHE_PATH,
        help="взять данные из локального файла вместо сети",
    )
    args = parser.parse_args()
    asyncio.run(load(args.cache))


if __name__ == "__main__":
    main()
