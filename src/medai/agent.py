"""Диалоговый агент над архивом.

Главный принцип, ради которого всё устроено именно так:

    АГЕНТ НЕ СЧИТАЕТ ЧИСЛА.

Все вычисления — RCV, дельты, базовые линии, вердикты «шум или сигнал»,
сроки давности — делает Python в analytics/ и queries.py. Агент получает
УЖЕ ПОСЧИТАННЫЕ факты и только пересказывает их словами и связывает с
вопросом пользователя.

Это снимает основной класс галлюцинаций архитектурно: модель не может
ошибиться в вычислении, которого не выполняет. Она не видит сырых рядов
и не занимается арифметикой — ей приходит готовая структура.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from medai import queries
from medai.analytics import Verdict
from medai.config import settings
from medai.db import session_scope
from medai.labs.extract import normalize_name

log = logging.getLogger(__name__)

MAX_STEPS = 6  # защита от зацикливания в tool loop


SYSTEM_PROMPT = """Ты — помощник по личному медицинскому архиву. Отвечаешь на
русском, коротко и по делу.

ЧТО ТЫ ДЕЛАЕШЬ
Отвечаешь на вопросы о том, что у человека измерено: какие показатели есть,
как менялись, что давно не проверялось, что сейчас за пределами нормы.

ЖЁСТКИЕ ПРАВИЛА

1. НИКОГДА не вычисляй сам. Проценты изменений, пороги значимости, средние,
   давность — всё это приходит из инструментов уже посчитанным. Если нужного
   числа в ответе инструмента нет, так и скажи, а не считай в уме.

2. НИКОГДА не выдумывай значений. Если данных нет — «в архиве этого нет».

3. Различай «вышло за референс лаборатории» и «значимо изменилось».
   Инструменты возвращают вердикт: noise (в пределах биологического шума),
   rise / fall (значимое изменение), unknown (порог неизвестен, нет данных
   о биологической вариабельности). Пересказывай именно его.
   Изменение показателя в пределах шума — это НЕ ухудшение и НЕ улучшение.

4. Ты не ставишь диагнозов и не назначаешь лечение. Можешь объяснить, что
   показатель означает и на что обычно обращают внимание, но решения о
   здоровье принимает человек с врачом.

5. Не додумывай причины. Связи вида «упал ферритин, потому что мало спал»
   на таких данных не устанавливаются. Можно приводить факты рядом, но не
   утверждать причинность.

СТИЛЬ
Без обращений «дорогой пользователь», без списков ради списков. Как коллега,
который посмотрел данные и коротко рассказал, что видит."""


TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_markers",
            "description": (
                "Список всех показателей в архиве: сколько раз измерялся, "
                "когда последний раз, последнее значение."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "marker_history",
            "description": (
                "История одного показателя: все замеры, личная базовая линия, "
                "посчитанный вердикт по последнему изменению (шум или значимо) "
                "и порог значимости."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Название показателя, как он назван на бланке",
                    }
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "coverage_map",
            "description": (
                "Карта измеренного по давности: что свежее (до полугода), "
                "что стареет, что давно не мерилось. Отвечает на вопрос "
                "«что стоит пересдать»."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "archive_stats",
            "description": "Сводка: сколько бланков, сколько подтверждено, сколько показателей.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "weight_history",
            "description": "История веса: замеры с датами.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wearable_overview",
            "description": (
                "Сводка с носимого устройства (Whoop) за период: сон, глубокий "
                "сон, REM, эффективность сна, восстановление, HRV, пульс покоя, "
                "частота дыхания, нагрузка, SpO2, температура кожи. "
                "Для каждой метрики даёт медиану, последнее значение и охват "
                "данными — сколько записей за сколько дней."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "За сколько дней, по умолчанию 30",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wearable_metric",
            "description": (
                "Подробный ряд одной метрики с устройства с датами. "
                "Доступные метрики: sleep_total_min, sleep_deep_min, "
                "sleep_rem_min, sleep_efficiency, recovery_score, hrv_rmssd, "
                "resting_hr, respiratory_rate, day_strain, workout_strain, "
                "spo2, skin_temp."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "metric": {"type": "string", "description": "Идентификатор метрики"},
                    "days": {"type": "integer", "description": "За сколько дней, по умолчанию 30"},
                },
                "required": ["metric"],
            },
        },
    },
]


VERDICT_RU = {
    Verdict.NOISE: "в пределах биологического шума, значимым изменением не является",
    Verdict.RISE: "значимый рост",
    Verdict.FALL: "значимое снижение",
    Verdict.UNKNOWN: "порог значимости неизвестен — нет данных о биологической вариабельности",
}


async def run_tool(name: str, args: dict[str, Any], user_id: int) -> dict[str, Any]:
    """Выполнить инструмент. Всё числовое считается здесь, а не моделью."""
    async with session_scope() as session:
        if name == "list_markers":
            markers = await queries.list_markers(session, user_id)
            return {
                "markers": [
                    {
                        "name": m.name,
                        "measurements": m.count,
                        "last_value": m.last_value,
                        "unit": m.last_unit,
                        "last_date": m.last_date_text,
                    }
                    for m in markers
                ]
            }

        if name == "marker_history":
            key = normalize_name(args.get("name", ""))
            history = await queries.marker_history(session, user_id, key)
            if history is None:
                # Пробуем найти похожее название, чтобы не отвечать «нет данных»
                # на опечатку или другое написание.
                markers = await queries.list_markers(session, user_id)
                needle = args.get("name", "").lower()
                close = [m.name for m in markers if needle in m.name.lower()]
                return {"found": False, "similar_names": close[:5]}

            a = history.assessment
            return {
                "found": True,
                "name": history.name,
                "unit": history.unit,
                "points": [
                    {
                        "date": p.at.strftime("%d.%m.%Y") if p.at else None,
                        "value": p.value if p.value is not None else p.value_text,
                        "lab": p.lab,
                        "lab_reference": (
                            f"{p.ref_low}–{p.ref_high}"
                            if p.ref_low is not None and p.ref_high is not None
                            else None
                        ),
                    }
                    for p in history.points
                ],
                "personal_baseline": history.baseline,
                "change_percent": round(a.change_pct, 1)
                if a and a.change_pct is not None
                else None,
                "verdict": VERDICT_RU.get(a.verdict) if a else "одно измерение, сравнить не с чем",
                "significance_threshold": a.bounds.as_text if a and a.bounds else None,
            }

        if name == "coverage_map":
            buckets = await queries.coverage_map(session, user_id)
            return {
                label: [{"name": m.name, "last_date": m.last_date_text} for m in items]
                for label, items in (
                    ("свежее_до_полугода", buckets["fresh"]),
                    ("стареет_полгода_полтора", buckets["aging"]),
                    ("давно_больше_полутора_лет", buckets["stale"]),
                )
            }

        if name == "archive_stats":
            return await queries.archive_stats(session, user_id)

        if name == "weight_history":
            points = await queries.weight_history(session, user_id)
            return {
                "points": [
                    {"date": p.ts.strftime("%d.%m.%Y"), "kg": p.value} for p in points
                ]
            }

        if name == "wearable_overview":
            days = int(args.get("days") or 30)
            overview = await queries.wearable_overview(session, user_id, days)
            if not overview:
                return {"found": False, "note": "данных с устройства нет"}
            return {
                "found": True,
                "period_days": days,
                "metrics": [
                    {
                        "name": s.label,
                        "median": round(s.median, 1) if s.median is not None else None,
                        "last": round(s.last, 1) if s.last is not None else None,
                        "unit": s.unit,
                        "coverage": s.coverage_note,
                    }
                    for s in overview
                ],
            }

        if name == "wearable_metric":
            days = int(args.get("days") or 30)
            series = await queries.metric_series(
                session, user_id, args.get("metric", ""), days
            )
            if not series.points:
                return {
                    "found": False,
                    "available_metrics": [m for m, *_ in queries.WEARABLE_METRICS],
                }
            return {
                "found": True,
                "name": series.label,
                "unit": series.unit,
                "median": round(series.median, 1) if series.median is not None else None,
                "last": round(series.last, 1) if series.last is not None else None,
                "coverage": series.coverage_note,
                "points": [
                    {"date": ts.strftime("%d.%m.%Y"), "value": round(value, 1)}
                    for ts, value in series.points[-40:]
                ],
            }

    return {"error": f"неизвестный инструмент {name}"}


async def _call_model(messages: list[dict[str, Any]]) -> dict[str, Any]:
    config = settings.llm_config("chat")
    base = (config.base_url or "https://api.z.ai/api/coding/paas/v4").rstrip("/")

    payload = {
        "model": config.model,
        "max_tokens": 2000,
        "temperature": 0.3,
        "messages": messages,
        "tools": TOOLS,
    }
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            f"{base}/chat/completions",
            json=payload,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
            },
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"LLM {resp.status_code}: {resp.text[:300]}")
    return resp.json()["choices"][0]["message"]


async def ask(question: str, user_id: int, history: list[dict[str, Any]] | None = None) -> str:
    """Ответить на вопрос по архиву.

    Цикл: модель просит инструменты → Python считает → модель формулирует.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    if history:
        messages.extend(history[-8:])  # короткая память диалога
    messages.append({"role": "user", "content": question})

    for _ in range(MAX_STEPS):
        message = await _call_model(messages)
        calls = message.get("tool_calls") or []

        if not calls:
            return (message.get("content") or "").strip() or "Не смог сформулировать ответ."

        messages.append(message)
        for call in calls:
            function = call["function"]
            try:
                args = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}

            result = await run_tool(function["name"], args, user_id)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                }
            )

    return "Запрос оказался слишком сложным — попробуй спросить конкретнее."
