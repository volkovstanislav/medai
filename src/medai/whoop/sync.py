"""Синхронизация данных Whoop.

Только API v2: v1 удалена (вебхуки отключены 01.11.2025), её эндпоинты
и типы больше не работают.

Идентификаторы записей в v2 — UUID, а не числа. Поэтому external_id в
схеме строковый; попытка хранить его как integer сломалась бы молча.

Приём идемпотентный: уникальный индекс (user_id, source, metric, ts)
плюс upsert. Повторная синхронизация того же периода не создаёт дублей,
поэтому можно спокойно перезапускать и добирать историю.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from medai.models import MetricPoint, MetricSource
from medai.whoop import oauth

log = logging.getLogger(__name__)

BASE = "https://api.prod.whoop.com/developer/v2"
PAGE_LIMIT = 25

# Сколько записей забирать максимум за одну синхронизацию — предохранитель
# от бесконечного листания при первой выгрузке.
MAX_PAGES = 60


async def _get(
    token: str, path: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.get(
            f"{BASE}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
        )
    if resp.status_code == 429:
        raise RuntimeError("Whoop: превышен лимит запросов, попробуй позже")
    if resp.status_code >= 400:
        raise RuntimeError(f"Whoop {resp.status_code} на {path}: {resp.text[:200]}")
    return resp.json()


async def _paginate(
    token: str, path: str, start: dt.datetime, end: dt.datetime
) -> list[dict[str, Any]]:
    """Собрать все записи за период, листая по next_token."""
    records: list[dict[str, Any]] = []
    next_token: str | None = None

    for _ in range(MAX_PAGES):
        params: dict[str, Any] = {
            "start": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "end": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "limit": PAGE_LIMIT,
        }
        if next_token:
            params["nextToken"] = next_token

        payload = await _get(token, path, params)
        records.extend(payload.get("records") or [])

        next_token = payload.get("next_token")
        if not next_token:
            break

    return records


def _parse_ts(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(dt.UTC).replace(tzinfo=None)


async def _upsert(
    session: AsyncSession,
    user_id: int,
    metric: str,
    ts: dt.datetime,
    value: float | None,
    unit: str | None = None,
    external_id: str | None = None,
) -> bool:
    """Записать точку. Возвращает True, если она новая."""
    if value is None or ts is None:
        return False

    existing = await session.scalar(
        select(MetricPoint).where(
            MetricPoint.user_id == user_id,
            MetricPoint.source == MetricSource.WHOOP,
            MetricPoint.metric == metric,
            MetricPoint.ts == ts,
        )
    )
    if existing is not None:
        existing.value = float(value)
        return False

    session.add(
        MetricPoint(
            user_id=user_id,
            source=MetricSource.WHOOP,
            metric=metric,
            ts=ts,
            value=float(value),
            unit=unit,
            external_id=external_id,
        )
    )
    return True


async def sync(
    session: AsyncSession, user_id: int, days: int = 120
) -> dict[str, int]:
    """Забрать данные за последние `days` дней.

    По умолчанию 120 дней: покрывает пару месяцев ношения с запасом.
    Повторный запуск безопасен — дубликатов не будет.
    """
    token = await oauth.valid_token(session, user_id=0)
    if token is None:
        raise RuntimeError("Нет токена Whoop — сначала пройди авторизацию")

    end = dt.datetime.now(dt.UTC).replace(tzinfo=None)
    start = end - dt.timedelta(days=days)
    added: dict[str, int] = {}

    def bump(name: str, is_new: bool) -> None:
        if is_new:
            added[name] = added.get(name, 0) + 1

    # --- Восстановление: HRV, пульс покоя, recovery score ---
    for record in await _paginate(token, "/recovery", start, end):
        score = record.get("score") or {}
        ts = _parse_ts(record.get("created_at"))
        uid = str(record.get("cycle_id") or "")
        bump("recovery", await _upsert(
            session, user_id, "recovery_score", ts, score.get("recovery_score"), "%", uid))
        bump("hrv", await _upsert(
            session, user_id, "hrv_rmssd", ts, score.get("hrv_rmssd_milli"), "ms", uid))
        bump("resting_hr", await _upsert(
            session, user_id, "resting_hr", ts, score.get("resting_heart_rate"), "bpm", uid))
        bump("spo2", await _upsert(
            session, user_id, "spo2", ts, score.get("spo2_percentage"), "%", uid))
        bump("skin_temp", await _upsert(
            session, user_id, "skin_temp", ts, score.get("skin_temp_celsius"), "Cel", uid))

    # --- Сон ---
    for record in await _paginate(token, "/activity/sleep", start, end):
        score = record.get("score") or {}
        stages = score.get("stage_summary") or {}
        ts = _parse_ts(record.get("end"))
        uid = str(record.get("id") or "")

        def minutes(key: str) -> float | None:
            millis = stages.get(key)
            return round(millis / 60000, 1) if millis else None

        light = minutes("total_light_sleep_time_milli") or 0
        deep = minutes("total_slow_wave_sleep_time_milli") or 0
        rem = minutes("total_rem_sleep_time_milli") or 0

        bump("sleep", await _upsert(
            session, user_id, "sleep_total_min", ts, (light + deep + rem) or None, "min", uid))
        bump("sleep_deep", await _upsert(
            session, user_id, "sleep_deep_min", ts, deep or None, "min", uid))
        bump("sleep_rem", await _upsert(
            session, user_id, "sleep_rem_min", ts, rem or None, "min", uid))
        bump("sleep_eff", await _upsert(
            session, user_id, "sleep_efficiency", ts,
            score.get("sleep_efficiency_percentage"), "%", uid))
        bump("sleep_perf", await _upsert(
            session, user_id, "sleep_performance", ts,
            score.get("sleep_performance_percentage"), "%", uid))
        bump("respiratory", await _upsert(
            session, user_id, "respiratory_rate", ts,
            score.get("respiratory_rate"), "/min", uid))

    # --- Тренировки ---
    for record in await _paginate(token, "/activity/workout", start, end):
        score = record.get("score") or {}
        ts = _parse_ts(record.get("start"))
        uid = str(record.get("id") or "")
        bump("workout_strain", await _upsert(
            session, user_id, "workout_strain", ts, score.get("strain"), None, uid))
        bump("workout_hr", await _upsert(
            session, user_id, "workout_avg_hr", ts,
            score.get("average_heart_rate"), "bpm", uid))
        kj = score.get("kilojoule")
        bump("workout_kcal", await _upsert(
            session, user_id, "workout_kcal", ts,
            round(kj / 4.184, 1) if kj else None, "kcal", uid))

    # --- Суточная нагрузка ---
    for record in await _paginate(token, "/cycle", start, end):
        score = record.get("score") or {}
        ts = _parse_ts(record.get("start"))
        uid = str(record.get("id") or "")
        bump("day_strain", await _upsert(
            session, user_id, "day_strain", ts, score.get("strain"), None, uid))
        bump("day_avg_hr", await _upsert(
            session, user_id, "day_avg_hr", ts, score.get("average_heart_rate"), "bpm", uid))

    # --- Телесные измерения (одна запись, не листается) ---
    try:
        body = await _get(token, "/user/measurement/body")
        now = end
        bump("body_weight", await _upsert(
            session, user_id, "body_weight", now, body.get("weight_kilogram"), "kg"))
        bump("max_hr", await _upsert(
            session, user_id, "max_heart_rate", now, body.get("max_heart_rate"), "bpm"))
    except RuntimeError as exc:
        log.warning("Телесные измерения не получены: %s", exc)

    return added
