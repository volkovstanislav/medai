"""Схема данных.

Принципы:

1. Только портируемые типы (без ARRAY/JSONB) — чтобы переезд SQLite → Postgres
   был сменой DATABASE_URL, а не миграцией схемы.
2. У результата анализа хранятся И сырое значение с бланка, И нормализованное.
   Сырое — чтобы можно было перепроверить и починить ошибку нормализации задним
   числом. Нормализованное — чтобы графики через разные лаборатории складывались.
3. Референсный диапазон хранится НА КАЖДОМ результате, а не в справочнике:
   лаборатории дают разные интервалы, и переписывать историю при их смене нельзя.
4. Все datetime — наивные UTC (SQLite не хранит таймзону; держим одно правило).
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


class ReportStatus(StrEnum):
    UPLOADED = "uploaded"      # файл принят, ещё не разобран
    PARSED = "parsed"          # модель извлекла результаты, ждём подтверждения
    CONFIRMED = "confirmed"    # человек сверил с бланком
    FAILED = "failed"          # разобрать не удалось


class MetricSource(StrEnum):
    MANUAL = "manual"
    WHOOP = "whoop"
    APPLE_HEALTH = "apple_health"
    WITHINGS = "withings"


# --------------------------------------------------------------------------
# Справочник биомаркеров
# --------------------------------------------------------------------------


class Biomarker(Base):
    """Канонический биомаркер.

    Наполняется инкрементально: при встрече незнакомого названия на бланке
    модель предлагает сопоставление, человек подтверждает один раз — и оно
    остаётся здесь навсегда.
    """

    __tablename__ = "biomarker"

    id: Mapped[int] = mapped_column(primary_key=True)

    canonical_name: Mapped[str] = mapped_column(String(200), unique=True)
    name_ru: Mapped[str | None] = mapped_column(String(200))
    loinc_code: Mapped[str | None] = mapped_column(String(20), index=True)

    # Единица, к которой приводим все значения этого биомаркера (UCUM).
    canonical_unit: Mapped[str | None] = mapped_column(String(50))

    category: Mapped[str | None] = mapped_column(String(80))

    # Биологическая вариабельность (EFLM) — входы для RCV.
    # cvi/cvg в процентах. cva — аналитическая; если лаборатория не даёт,
    # используем целевой ориентир 0.5 * cvi (см. analytics/rcv.py).
    cvi: Mapped[float | None] = mapped_column(Float)
    cvi_ci_low: Mapped[float | None] = mapped_column(Float)
    cvi_ci_high: Mapped[float | None] = mapped_column(Float)
    cvg: Mapped[float | None] = mapped_column(Float)
    cva: Mapped[float | None] = mapped_column(Float)
    bv_source: Mapped[str | None] = mapped_column(String(100))

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    aliases: Mapped[list[BiomarkerAlias]] = relationship(
        back_populates="biomarker", cascade="all, delete-orphan"
    )
    results: Mapped[list[LabResult]] = relationship(back_populates="biomarker")

    def __repr__(self) -> str:
        return f"<Biomarker {self.canonical_name!r} loinc={self.loinc_code}>"


class BiomarkerAlias(Base):
    """Как этот биомаркер назван на бланках разных лабораторий.

    Рабочий индекс для сопоставления: нормализованное (lower, без лишних
    пробелов) название с бланка → биомаркер. Это и есть тот самый словарь,
    который решает задачу «русское название → LOINC» инкрементально.
    """

    __tablename__ = "biomarker_alias"
    __table_args__ = (UniqueConstraint("alias_norm", name="uq_alias_norm"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    biomarker_id: Mapped[int] = mapped_column(ForeignKey("biomarker.id", ondelete="CASCADE"))

    alias_raw: Mapped[str] = mapped_column(String(300))
    alias_norm: Mapped[str] = mapped_column(String(300), index=True)
    lab_name: Mapped[str | None] = mapped_column(String(100))

    # False = сопоставление предложено моделью и ещё не проверено человеком.
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    biomarker: Mapped[Biomarker] = relationship(back_populates="aliases")

    def __repr__(self) -> str:
        return f"<Alias {self.alias_raw!r} -> {self.biomarker_id}>"


# --------------------------------------------------------------------------
# Лабораторные анализы
# --------------------------------------------------------------------------


class LabReport(Base):
    """Один загруженный бланк."""

    __tablename__ = "lab_report"
    __table_args__ = (
        # Защита от повторной заливки того же файла при разборе архива.
        UniqueConstraint("file_sha256", name="uq_report_sha"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, default=0, index=True)

    lab_name: Mapped[str | None] = mapped_column(String(100))
    collected_at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)
    reported_at: Mapped[dt.datetime | None] = mapped_column(DateTime)

    file_path: Mapped[str | None] = mapped_column(String(500))
    file_sha256: Mapped[str | None] = mapped_column(String(64))
    original_filename: Mapped[str | None] = mapped_column(String(300))

    raw_text: Mapped[str | None] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(20), default=ReportStatus.UPLOADED)
    parse_error: Mapped[str | None] = mapped_column(Text)
    parsed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    confirmed_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    results: Mapped[list[LabResult]] = relationship(
        back_populates="report", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<LabReport {self.id} {self.lab_name} {self.collected_at} {self.status}>"


class LabResult(Base):
    """Один показатель из бланка."""

    __tablename__ = "lab_result"
    __table_args__ = (
        Index("ix_result_biomarker_time", "biomarker_id", "collected_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("lab_report.id", ondelete="CASCADE"))
    biomarker_id: Mapped[int | None] = mapped_column(
        ForeignKey("biomarker.id", ondelete="SET NULL"), index=True
    )

    # Денормализовано с отчёта — чтобы строить ряды без join на каждый запрос.
    collected_at: Mapped[dt.datetime | None] = mapped_column(DateTime, index=True)

    # --- как на бланке ---
    name_raw: Mapped[str] = mapped_column(String(300))
    value_raw: Mapped[str | None] = mapped_column(String(100))
    unit_raw: Mapped[str | None] = mapped_column(String(50))
    ref_raw: Mapped[str | None] = mapped_column(String(120))
    flag_raw: Mapped[str | None] = mapped_column(String(20))

    # --- нормализовано ---
    value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(50))
    ref_low: Mapped[float | None] = mapped_column(Float)
    ref_high: Mapped[float | None] = mapped_column(Float)

    # Качественный результат («не обнаружено», «отрицательно») — value будет NULL.
    value_text: Mapped[str | None] = mapped_column(String(200))

    extraction_confidence: Mapped[float | None] = mapped_column(Float)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    review_reason: Mapped[str | None] = mapped_column(String(300))
    user_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    user_edited: Mapped[bool] = mapped_column(Boolean, default=False)

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    report: Mapped[LabReport] = relationship(back_populates="results")
    biomarker: Mapped[Biomarker | None] = relationship(back_populates="results")

    def __repr__(self) -> str:
        return f"<LabResult {self.name_raw!r}={self.value_raw} {self.unit_raw}>"


# --------------------------------------------------------------------------
# Временные ряды: носимые устройства, вес
# --------------------------------------------------------------------------


class OAuthToken(Base):
    """Токены доступа к внешним сервисам.

    Живут в БД, а не в файле: переезд на VDS — копирование одного файла
    базы, и авторизацию не придётся проходить заново.
    """

    __tablename__ = "oauth_token"
    __table_args__ = (UniqueConstraint("provider", "user_id", name="uq_oauth_provider_user"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(30))
    user_id: Mapped[int] = mapped_column(Integer, default=0)

    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    scope: Mapped[str | None] = mapped_column(String(300))

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    @property
    def is_expired(self) -> bool:
        if self.expires_at is None:
            return False
        # Минута запаса, чтобы не отправить запрос с токеном, протухающим в полёте.
        return utcnow() >= self.expires_at - dt.timedelta(minutes=1)

    def __repr__(self) -> str:
        return f"<OAuthToken {self.provider} expires={self.expires_at}>"


class MetricPoint(Base):
    """Точка временного ряда из любого источника.

    Одна таблица на всё: Whoop, Apple Health, ручной ввод веса, весы.
    Уникальный индекс (source, metric, ts) делает приём идемпотентным —
    повторная доставка тех же данных не создаёт дублей.
    """

    __tablename__ = "metric_point"
    __table_args__ = (
        UniqueConstraint("user_id", "source", "metric", "ts", name="uq_metric_point"),
        Index("ix_metric_lookup", "user_id", "metric", "ts"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, default=0, index=True)

    source: Mapped[str] = mapped_column(String(30))
    metric: Mapped[str] = mapped_column(String(60))
    ts: Mapped[dt.datetime] = mapped_column(DateTime)

    value: Mapped[float] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String(30))

    # Идентификатор записи в источнике. Для Whoop это UUID — НЕ integer.
    external_id: Mapped[str | None] = mapped_column(String(64))

    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)

    def __repr__(self) -> str:
        return f"<MetricPoint {self.metric}={self.value} @{self.ts:%Y-%m-%d}>"
