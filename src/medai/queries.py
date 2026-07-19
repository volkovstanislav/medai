"""Запросы к архиву.

Вынесены отдельно от бота: этими же функциями будет пользоваться агент,
когда дойдём до диалога. Всё, что здесь возвращается, — уже посчитанные
факты; LLM их только пересказывает и ничего не вычисляет сам.

Пока показатели группируются по нормализованному названию с бланка.
Когда появится справочник с маппингом в LOINC, группировка переедет на
biomarker_id, а сигнатуры функций не изменятся.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from medai.analytics import ChangeAssessment, assess_change, personal_baseline
from medai.labs.extract import normalize_name
from medai.models import (
    Biomarker,
    BiomarkerAlias,
    LabReport,
    LabResult,
    MetricPoint,
    ReportStatus,
)


@dataclass
class MarkerSummary:
    """Строка для списка показателей."""

    key: str
    name: str
    count: int
    last_value: float | None
    last_unit: str | None
    last_date: dt.datetime | None

    @property
    def last_date_text(self) -> str:
        return self.last_date.strftime("%d.%m.%Y") if self.last_date else "дата неизвестна"


@dataclass
class MarkerPoint:
    value: float | None
    value_text: str | None
    unit: str | None
    at: dt.datetime | None
    lab: str | None
    ref_low: float | None
    ref_high: float | None


@dataclass
class MarkerHistory:
    name: str
    points: list[MarkerPoint]
    baseline: float | None
    assessment: ChangeAssessment | None
    cvi: float | None

    @property
    def unit(self) -> str | None:
        for point in reversed(self.points):
            if point.unit:
                return point.unit
        return None


async def _confirmed_results(session: AsyncSession, user_id: int):
    """Только подтверждённые бланки: неподтверждённое в аналитику не идёт."""
    return (
        select(LabResult)
        .join(LabReport, LabResult.report_id == LabReport.id)
        .where(
            LabReport.user_id == user_id,
            LabReport.status == ReportStatus.CONFIRMED,
        )
    )


async def list_reports(session: AsyncSession, user_id: int, limit: int = 50):
    """Загруженные бланки, новые сверху."""
    stmt = (
        select(LabReport)
        .where(LabReport.user_id == user_id)
        .order_by(
            LabReport.collected_at.desc().nullslast(),
            LabReport.created_at.desc(),
        )
        .limit(limit)
    )
    return list(await session.scalars(stmt))


async def report_results(session: AsyncSession, report_id: int) -> list[LabResult]:
    stmt = select(LabResult).where(LabResult.report_id == report_id).order_by(LabResult.id)
    return list(await session.scalars(stmt))


async def list_markers(session: AsyncSession, user_id: int) -> list[MarkerSummary]:
    """Все показатели, которые встречались в подтверждённых бланках."""
    stmt = await _confirmed_results(session, user_id)
    rows = list(await session.scalars(stmt))

    grouped: dict[str, list[LabResult]] = {}
    for row in rows:
        grouped.setdefault(normalize_name(row.name_raw), []).append(row)

    summaries: list[MarkerSummary] = []
    for key, items in grouped.items():
        items.sort(key=lambda r: r.collected_at or dt.datetime.min)
        last = items[-1]
        summaries.append(
            MarkerSummary(
                key=key,
                name=last.name_raw,
                count=len(items),
                last_value=last.value,
                last_unit=last.unit_raw,
                last_date=last.collected_at,
            )
        )

    summaries.sort(key=lambda s: (-s.count, s.name.lower()))
    return summaries


async def marker_history(
    session: AsyncSession, user_id: int, key: str
) -> MarkerHistory | None:
    """История одного показателя с вердиктом по последнему изменению."""
    stmt = await _confirmed_results(session, user_id)
    rows = [r for r in await session.scalars(stmt) if normalize_name(r.name_raw) == key]
    if not rows:
        return None

    rows.sort(key=lambda r: r.collected_at or dt.datetime.min)
    reports = {r.report_id for r in rows}
    lab_names = {
        report.id: report.lab_name
        for report in await session.scalars(
            select(LabReport).where(LabReport.id.in_(reports))
        )
    }

    points = [
        MarkerPoint(
            value=r.value,
            value_text=r.value_text,
            unit=r.unit_raw,
            at=r.collected_at,
            lab=lab_names.get(r.report_id),
            ref_low=r.ref_low,
            ref_high=r.ref_high,
        )
        for r in rows
    ]

    numeric = [p.value for p in points if p.value is not None]
    baseline = personal_baseline(numeric[:-1]) if len(numeric) > 1 else None

    # Данные биовариабельности ищем по каноническому имени справочника.
    cvi = await _lookup_cvi(session, rows[-1].name_raw, rows[-1].biomarker_id)

    assessment = None
    if len(numeric) >= 2:
        assessment = assess_change(previous=numeric[-2], current=numeric[-1], cvi=cvi)

    return MarkerHistory(
        name=rows[-1].name_raw,
        points=points,
        baseline=baseline,
        assessment=assessment,
        cvi=cvi,
    )


async def _lookup_cvi(
    session: AsyncSession, name_raw: str, biomarker_id: int | None
) -> float | None:
    """CVI показателя.

    Порядок поиска: прямая связь → словарь алиасов → точное совпадение имени.
    Второй шаг и есть тот мост между русскими бланками и англоязычным
    справочником EFLM, ради которого написан labs/mapping.py.
    """
    if biomarker_id is not None:
        marker = await session.get(Biomarker, biomarker_id)
        if marker and marker.cvi:
            return marker.cvi

    alias = await session.scalar(
        select(BiomarkerAlias).where(BiomarkerAlias.alias_norm == normalize_name(name_raw))
    )
    if alias is not None:
        marker = await session.get(Biomarker, alias.biomarker_id)
        if marker and marker.cvi:
            return marker.cvi

    # Бланк на английском — редкий случай, но проверить дёшево.
    marker = await session.scalar(
        select(Biomarker).where(Biomarker.canonical_name.ilike(name_raw.strip()))
    )
    return marker.cvi if marker else None


async def coverage_map(session: AsyncSession, user_id: int) -> dict[str, list[MarkerSummary]]:
    """Карта измеренного: что свежее, что давно не мерил.

    Пороги выбраны из практических соображений: до полугода — свежее,
    до полутора лет — стареет, дальше — давно.
    """
    markers = await list_markers(session, user_id)
    now = dt.datetime.now()

    buckets: dict[str, list[MarkerSummary]] = {"fresh": [], "aging": [], "stale": []}
    for marker in markers:
        if marker.last_date is None:
            buckets["stale"].append(marker)
            continue
        age_days = (now - marker.last_date).days
        if age_days <= 180:
            buckets["fresh"].append(marker)
        elif age_days <= 550:
            buckets["aging"].append(marker)
        else:
            buckets["stale"].append(marker)

    for items in buckets.values():
        items.sort(key=lambda m: m.last_date or dt.datetime.min)
    return buckets


async def archive_stats(session: AsyncSession, user_id: int) -> dict[str, int]:
    reports = await session.scalar(
        select(func.count()).select_from(LabReport).where(LabReport.user_id == user_id)
    )
    confirmed = await session.scalar(
        select(func.count())
        .select_from(LabReport)
        .where(LabReport.user_id == user_id, LabReport.status == ReportStatus.CONFIRMED)
    )
    pending = await session.scalar(
        select(func.count())
        .select_from(LabReport)
        .where(LabReport.user_id == user_id, LabReport.status == ReportStatus.PARSED)
    )
    results = await session.scalar(
        select(func.count())
        .select_from(LabResult)
        .join(LabReport, LabResult.report_id == LabReport.id)
        .where(LabReport.user_id == user_id)
    )
    return {
        "reports": reports or 0,
        "confirmed": confirmed or 0,
        "pending": pending or 0,
        "results": results or 0,
    }


# --------------------------------------------------------------------------
# Данные носимых устройств
# --------------------------------------------------------------------------

# Что показываем и как называем. Порядок задаёт вид в боте.
WEARABLE_METRICS: list[tuple[str, str, str, int]] = [
    # (metric, подпись, единица, делитель для отображения)
    ("sleep_total_min", "Сон", "ч", 60),
    ("sleep_deep_min", "Глубокий сон", "ч", 60),
    ("sleep_rem_min", "REM-сон", "ч", 60),
    ("sleep_efficiency", "Эффективность сна", "%", 1),
    ("recovery_score", "Восстановление", "%", 1),
    ("hrv_rmssd", "HRV", "мс", 1),
    ("resting_hr", "Пульс покоя", "уд/мин", 1),
    ("respiratory_rate", "Частота дыхания", "/мин", 1),
    ("day_strain", "Дневная нагрузка", "", 1),
    ("workout_strain", "Нагрузка тренировок", "", 1),
    ("spo2", "SpO2", "%", 1),
    ("skin_temp", "Температура кожи", "°C", 1),
]

METRIC_LABELS = {m: (label, unit, div) for m, label, unit, div in WEARABLE_METRICS}


@dataclass
class MetricSeries:
    metric: str
    label: str
    unit: str
    points: list[tuple[dt.datetime, float]]

    @property
    def values(self) -> list[float]:
        return [v for _, v in self.points]

    @property
    def median(self) -> float | None:
        if not self.points:
            return None
        ordered = sorted(self.values)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[mid]
        return (ordered[mid - 1] + ordered[mid]) / 2

    @property
    def last(self) -> float | None:
        return self.points[-1][1] if self.points else None

    @property
    def coverage_note(self) -> str:
        """Сколько дней покрыто данными.

        Важная деталь: устройство носят не каждый день, и пробелы надо
        показывать честно, а не молча усреднять по тому, что есть.
        """
        if not self.points:
            return ""
        span = (self.points[-1][0] - self.points[0][0]).days + 1
        return f"{len(self.points)} записей за {span} дней"


async def metric_series(
    session: AsyncSession, user_id: int, metric: str, days: int = 90
) -> MetricSeries:
    """Временной ряд одной метрики с устройства."""
    label, unit, divisor = METRIC_LABELS.get(metric, (metric, "", 1))
    since = dt.datetime.now() - dt.timedelta(days=days)

    stmt = (
        select(MetricPoint)
        .where(
            MetricPoint.user_id == user_id,
            MetricPoint.metric == metric,
            MetricPoint.ts >= since,
        )
        .order_by(MetricPoint.ts)
    )
    points = [(p.ts, p.value / divisor) for p in await session.scalars(stmt)]
    return MetricSeries(metric=metric, label=label, unit=unit, points=points)


async def wearable_overview(
    session: AsyncSession, user_id: int, days: int = 30
) -> list[MetricSeries]:
    """Все метрики устройств за период — для сводки."""
    result = []
    for metric, _, _, _ in WEARABLE_METRICS:
        series = await metric_series(session, user_id, metric, days)
        if series.points:
            result.append(series)
    return result


async def weight_history(
    session: AsyncSession, user_id: int, limit: int = 30
) -> list[MetricPoint]:
    stmt = (
        select(MetricPoint)
        .where(MetricPoint.user_id == user_id, MetricPoint.metric == "body_weight")
        .order_by(MetricPoint.ts.desc())
        .limit(limit)
    )
    return list(reversed(list(await session.scalars(stmt))))
