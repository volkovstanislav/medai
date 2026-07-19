"""Подключение к БД."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from medai.config import settings
from medai.models import Base


def _prepare_sqlite_dir() -> None:
    """SQLite не создаёт директорию под файл сам."""
    if not settings.is_sqlite:
        return
    tail = settings.database_url.split("///", 1)[-1]
    if tail and tail != ":memory:":
        Path(tail).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


_prepare_sqlite_dir()

engine = create_async_engine(settings.database_url, echo=False, future=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Сессия с автоматическим commit/rollback."""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Создать таблицы. Для первого запуска; дальше — Alembic."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
