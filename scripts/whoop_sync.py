"""Синхронизация Whoop.

    python scripts/whoop_sync.py            # последние 120 дней
    python scripts/whoop_sync.py --days 365 # больше истории

Повторный запуск безопасен: приём идемпотентный, дубликатов не будет.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from medai.config import settings  # noqa: E402
from medai.db import init_db, session_scope  # noqa: E402
from medai.whoop import sync as whoop_sync  # noqa: E402


async def main(days: int) -> None:
    await init_db()
    user_id = settings.allowed_user_ids[0] if settings.allowed_user_ids else 0

    print(f"Забираю данные Whoop за последние {days} дней…")
    async with session_scope() as session:
        added = await whoop_sync.sync(session, user_id=user_id, days=days)

    if not added:
        print("Новых записей нет — всё уже было в базе.")
        return

    print("\nДобавлено:")
    for name, count in sorted(added.items(), key=lambda kv: -kv[1]):
        print(f"  {name:18s} {count}")
    print(f"\nВсего новых точек: {sum(added.values())}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=120)
    args = parser.parse_args()
    asyncio.run(main(args.days))
