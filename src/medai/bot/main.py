"""Telegram-бот — точка входа в архив.

Навигация кнопками: постоянное нижнее меню для разделов, инлайн-кнопки
внутри раздела. Команды остались как алиасы, но пользоваться ими не нужно.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
from contextlib import suppress
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Document, Message, PhotoSize
from sqlalchemy import select

from medai import agent, queries
from medai.analytics import Verdict
from medai.bot import keyboards as kb
from medai.charts import marker_chart, metric_chart, weight_chart
from medai.config import settings
from medai.db import init_db, session_scope
from medai.labs import extract, mapping
from medai.labs.extract import parse_number
from medai.labs.files import to_images
from medai.models import (
    LabReport,
    LabResult,
    MetricPoint,
    MetricSource,
    ReportStatus,
    utcnow,
)

log = logging.getLogger(__name__)
dp = Dispatcher()


class WeightInput(StatesGroup):
    waiting = State()


class RowEdit(StatesGroup):
    waiting = State()


# --------------------------------------------------------------------------
# Доступ: бот отвечает только владельцу
# --------------------------------------------------------------------------


def _is_allowed(event: Message | CallbackQuery) -> bool:
    if not settings.allowed_user_ids:
        # Пустой список = защита не настроена. Молчим, а не пускаем всех.
        log.warning("ALLOWED_USER_IDS не задан — бот никого не обслуживает")
        return False
    return bool(event.from_user and event.from_user.id in settings.allowed_user_ids)


# Фильтр нужен на ОБА типа событий: нажатие инлайн-кнопки приходит как
# callback_query и фильтр сообщений его не проверяет.
dp.message.filter(_is_allowed)
dp.callback_query.filter(_is_allowed)


# --------------------------------------------------------------------------
# Старт
# --------------------------------------------------------------------------


@dp.message(Command("start", "help"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "<b>medai</b> — твой медицинский архив.\n\n"
        "Пришли <b>PDF или фото анализа</b> — разберу и покажу на сверку.\n"
        "Разделы — кнопками внизу.\n\n"
        "Или просто спроси словами:\n"
        "<i>«когда я последний раз мерил ферритин?»</i>\n"
        "<i>«что стоит пересдать?»</i>",
        parse_mode="HTML",
        reply_markup=kb.MAIN_MENU,
    )


@dp.callback_query(F.data == "noop")
async def on_noop(callback: CallbackQuery) -> None:
    await callback.answer()


# --------------------------------------------------------------------------
# Раздел: Анализы
# --------------------------------------------------------------------------

STATUS_ICON = {
    ReportStatus.CONFIRMED: "✅",
    ReportStatus.PARSED: "🕓",
    ReportStatus.FAILED: "⚠️",
    ReportStatus.UPLOADED: "⏳",
}


async def _render_reports(user_id: int, page: int = 0) -> tuple[str, object]:
    async with session_scope() as session:
        reports = await queries.list_reports(session, user_id)
        stats = await queries.archive_stats(session, user_id)

    if not reports:
        return (
            "В архиве пока пусто.\n\nПришли PDF или фото бланка — разберу.",
            None,
        )

    text = (
        f"<b>Архив анализов</b>\n"
        f"Бланков: {stats['reports']} · подтверждено: {stats['confirmed']} · "
        f"ждут сверки: {stats['pending']}\n"
        f"Показателей записано: {stats['results']}"
    )

    items = []
    for report in reports:
        icon = STATUS_ICON.get(report.status, "·")
        date = report.collected_at or report.created_at
        label = f"{icon} {date:%d.%m.%y} · {report.lab_name or 'бланк'}"
        items.append((label[:60], str(report.id)))

    return text, kb.paginate(items, page, "report", per_page=8)


@dp.message(F.text == kb.BTN_LABS)
async def on_labs(message: Message) -> None:
    text, markup = await _render_reports(message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@dp.callback_query(F.data.startswith("reportpage:"))
async def on_reports_page(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    text, markup = await _render_reports(callback.from_user.id, page)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    await callback.answer()


@dp.callback_query(F.data.startswith("report:"))
async def on_report_open(callback: CallbackQuery) -> None:
    report_id = int(callback.data.split(":", 1)[1])
    async with session_scope() as session:
        report = await session.get(LabReport, report_id)
        if report is None or report.user_id != callback.from_user.id:
            await callback.answer("Бланк не найден")
            return
        results = await queries.report_results(session, report_id)

    date = report.collected_at or report.created_at
    lines = [f"<b>{report.lab_name or 'Бланк'}</b> · {date:%d.%m.%Y}", ""]
    for row in results:
        mark = "⚠️" if row.needs_review else "·"
        value = row.value_raw or row.value_text or "—"
        unit = f" {row.unit_raw}" if row.unit_raw else ""
        lines.append(f"{mark} {row.name_raw}: <b>{value}</b>{unit}")

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3900] + "\n<i>…обрезано</i>"

    markup = (
        kb.confirm_report(report_id)
        if report.status == ReportStatus.PARSED
        else kb.back_to("reportpage:0")
    )
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    await callback.answer()


# --------------------------------------------------------------------------
# Раздел: Показатели
# --------------------------------------------------------------------------


async def _render_markers(user_id: int, page: int = 0) -> tuple[str, object]:
    async with session_scope() as session:
        markers = await queries.list_markers(session, user_id)

    if not markers:
        return (
            "Показателей пока нет.\n\n"
            "Они появятся, когда подтвердишь разобранный бланк.",
            None,
        )

    text = f"<b>Показатели</b>\nВ архиве: {len(markers)}. Выбери, чтобы увидеть динамику."
    items = [
        (f"{m.name[:34]} · {m.count}× · {m.last_date_text}", m.key) for m in markers
    ]
    return text, kb.paginate(items, page, "marker", per_page=8)


@dp.message(F.text == kb.BTN_MARKERS)
async def on_markers(message: Message) -> None:
    text, markup = await _render_markers(message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@dp.callback_query(F.data.startswith("markerpage:"))
async def on_markers_page(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    text, markup = await _render_markers(callback.from_user.id, page)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    await callback.answer()


def _verdict_text(history: queries.MarkerHistory) -> str:
    """Словами: значимо изменение или это шум."""
    a = history.assessment
    if a is None:
        return "\n<i>Одно измерение — сравнивать не с чем.</i>"

    change = f"{a.change_pct:+.1f}%" if a.change_pct is not None else "—"

    if a.verdict is Verdict.UNKNOWN:
        return (
            f"\nИзменение: <b>{change}</b>\n"
            "<i>Порог значимости неизвестен: нет данных о биологической "
            "вариабельности этого показателя.</i>"
        )

    bounds = a.bounds.as_text if a.bounds else "—"
    if a.verdict is Verdict.NOISE:
        return (
            f"\nИзменение: <b>{change}</b> — это <b>шум</b>.\n"
            f"<i>Значимым считается сдвиг от {bounds}. "
            "Колебание в этих пределах ничего не означает.</i>"
        )
    direction = "рост" if a.verdict is Verdict.RISE else "снижение"
    return (
        f"\nИзменение: <b>{change}</b> — значимое {direction}. ⚠️\n"
        f"<i>Порог значимости: {bounds}.</i>"
    )


@dp.callback_query(F.data.startswith("marker:"))
async def on_marker_open(callback: CallbackQuery) -> None:
    key = callback.data.split(":", 1)[1]
    await callback.answer()

    async with session_scope() as session:
        history = await queries.marker_history(session, callback.from_user.id, key)

    if history is None:
        await callback.message.answer("Данных не нашёл.")
        return

    lines = [f"<b>{history.name}</b>", ""]
    for point in history.points[-10:]:
        date = point.at.strftime("%d.%m.%Y") if point.at else "—"
        value = f"{point.value:g}" if point.value is not None else (point.value_text or "—")
        unit = f" {point.unit}" if point.unit else ""
        lines.append(f"{date}  <b>{value}</b>{unit}")

    if history.baseline is not None:
        lines.append(f"\nТвоя базовая линия: <b>{history.baseline:g}</b>")

    lines.append(_verdict_text(history))

    image = marker_chart(history)
    text = "\n".join(lines)
    markup = kb.back_to("markerpage:0", "‹ К показателям")

    if image:
        await callback.message.answer_photo(
            BufferedInputFile(image, filename="chart.png"),
            caption=text,
            parse_mode="HTML",
            reply_markup=markup,
        )
    else:
        await callback.message.answer(text, parse_mode="HTML", reply_markup=markup)


# --------------------------------------------------------------------------
# Раздел: Карта измеренного
# --------------------------------------------------------------------------


@dp.message(F.text == kb.BTN_MAP)
async def on_map(message: Message) -> None:
    async with session_scope() as session:
        buckets = await queries.coverage_map(session, message.from_user.id)

    total = sum(len(v) for v in buckets.values())
    if not total:
        await message.answer(
            "Карта пока пустая — нужны подтверждённые бланки.",
            reply_markup=kb.MAIN_MENU,
        )
        return

    lines = ["<b>Карта измеренного</b>", ""]

    if buckets["fresh"]:
        lines.append(f"🟢 <b>Свежее</b> (до полугода) — {len(buckets['fresh'])}")
        for m in buckets["fresh"][:12]:
            lines.append(f"   {m.name[:38]} · {m.last_date_text}")
        lines.append("")

    if buckets["aging"]:
        lines.append(f"🟡 <b>Стареет</b> (полгода–полтора) — {len(buckets['aging'])}")
        for m in buckets["aging"][:12]:
            lines.append(f"   {m.name[:38]} · {m.last_date_text}")
        lines.append("")

    if buckets["stale"]:
        lines.append(f"🔴 <b>Давно не мерил</b> (больше полутора лет) — {len(buckets['stale'])}")
        for m in buckets["stale"][:15]:
            lines.append(f"   {m.name[:38]} · {m.last_date_text}")
        lines.append("")
        lines.append("<i>Это и есть пробелы: показатель может быть в норме, "
                     "но проверялся давно.</i>")

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3900] + "\n<i>…обрезано</i>"
    await message.answer(text, parse_mode="HTML")


# --------------------------------------------------------------------------
# Раздел: Сон и восстановление (данные Whoop)
# --------------------------------------------------------------------------


@dp.message(F.text == kb.BTN_BODY)
async def on_body(message: Message) -> None:
    async with session_scope() as session:
        overview = await queries.wearable_overview(session, message.from_user.id, days=30)

    if not overview:
        await message.answer(
            "Данных с устройств пока нет.\n\n"
            "Запусти синхронизацию: <code>python scripts/whoop_sync.py</code>",
            parse_mode="HTML",
        )
        return

    lines = ["<b>Сон и восстановление</b>", "<i>за последние 30 дней</i>", ""]
    for series in overview:
        median = series.median
        last = series.last
        if median is None:
            continue
        unit = f" {series.unit}" if series.unit else ""
        lines.append(
            f"{series.label}: <b>{median:.1f}</b>{unit} "
            f"<i>(последнее {last:.1f})</i>"
        )

    items = [(s.label, s.metric) for s in overview]
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=kb.paginate(items, 0, "wmetric", per_page=8, columns=2),
    )


@dp.callback_query(F.data.startswith("wmetricpage:"))
async def on_body_page(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    async with session_scope() as session:
        overview = await queries.wearable_overview(session, callback.from_user.id, days=30)
    items = [(s.label, s.metric) for s in overview]
    with suppress(Exception):
        await callback.message.edit_reply_markup(
            reply_markup=kb.paginate(items, page, "wmetric", per_page=8, columns=2)
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("wmetric:"))
async def on_body_metric(callback: CallbackQuery) -> None:
    metric = callback.data.split(":", 1)[1]
    await callback.answer()

    async with session_scope() as session:
        series = await queries.metric_series(session, callback.from_user.id, metric, days=90)

    if not series.points:
        await callback.message.answer("Данных нет.")
        return

    unit = f" {series.unit}" if series.unit else ""
    text = (
        f"<b>{series.label}</b>\n"
        f"Медиана за 90 дней: <b>{series.median:.1f}</b>{unit}\n"
        f"Последнее: <b>{series.last:.1f}</b>{unit}\n"
        f"<i>{series.coverage_note}</i>"
    )

    image = metric_chart(series)
    if image:
        await callback.message.answer_photo(
            BufferedInputFile(image, filename=f"{metric}.png"),
            caption=text,
            parse_mode="HTML",
        )
    else:
        await callback.message.answer(text, parse_mode="HTML")


# --------------------------------------------------------------------------
# Раздел: Вес
# --------------------------------------------------------------------------


@dp.message(F.text == kb.BTN_WEIGHT)
async def on_weight(message: Message) -> None:
    async with session_scope() as session:
        points = await queries.weight_history(session, message.from_user.id)

    if points:
        last = points[-1]
        text = (
            f"<b>Вес</b>\nПоследний: <b>{last.value:g} кг</b> "
            f"({last.ts:%d.%m.%Y})\nЗамеров: {len(points)}"
        )
    else:
        text = "<b>Вес</b>\nЗаписей пока нет."

    await message.answer(
        text, parse_mode="HTML", reply_markup=kb.weight_menu(bool(points))
    )


@dp.callback_query(F.data == "weight:add")
async def on_weight_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(WeightInput.waiting)
    await callback.message.answer("Напиши вес числом, например <code>82.4</code>", parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "weight:history")
async def on_weight_history(callback: CallbackQuery) -> None:
    await callback.answer()
    async with session_scope() as session:
        points = await queries.weight_history(session, callback.from_user.id)

    image = weight_chart([(p.ts, p.value) for p in points])
    if image:
        await callback.message.answer_photo(
            BufferedInputFile(image, filename="weight.png")
        )
    else:
        await callback.message.answer("Для графика нужно хотя бы два замера.")


async def _save_weight(message: Message, value: float) -> None:
    ts = utcnow().replace(second=0, microsecond=0)
    async with session_scope() as session:
        existing = await session.scalar(
            select(MetricPoint).where(
                MetricPoint.user_id == message.from_user.id,
                MetricPoint.source == MetricSource.MANUAL,
                MetricPoint.metric == "body_weight",
                MetricPoint.ts == ts,
            )
        )
        if existing:
            existing.value = value
        else:
            session.add(
                MetricPoint(
                    user_id=message.from_user.id,
                    source=MetricSource.MANUAL,
                    metric="body_weight",
                    ts=ts,
                    value=value,
                    unit="kg",
                )
            )
    await message.answer(f"Записал: <b>{value:g} кг</b>", parse_mode="HTML")


def _parse_weight(text: str) -> float | None:
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        return None
    return value if 20.0 <= value <= 400.0 else None


@dp.message(WeightInput.waiting, F.text)
async def on_weight_value(message: Message, state: FSMContext) -> None:
    value = _parse_weight(message.text)
    if value is None:
        await message.answer("Не похоже на вес. Пример: <code>82.4</code>", parse_mode="HTML")
        return
    await state.clear()
    await _save_weight(message, value)


@dp.message(Command("weight"))
async def cmd_weight(message: Message) -> None:
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Формат: <code>/weight 82.4</code>", parse_mode="HTML")
        return
    value = _parse_weight(parts[1])
    if value is None:
        await message.answer("Не похоже на вес. Пример: <code>/weight 82.4</code>", parse_mode="HTML")
        return
    await _save_weight(message, value)


# --------------------------------------------------------------------------
# Приём и разбор бланков
# --------------------------------------------------------------------------


async def _store_upload(bot: Bot, file_id: str, filename: str) -> tuple[Path, str]:
    """Скачать файл и положить в хранилище под именем-хэшем."""
    buf = await bot.download(file_id)
    data = buf.read()
    digest = hashlib.sha256(data).hexdigest()

    day_dir = settings.storage_dir / "labs" / dt.date.today().isoformat()
    day_dir.mkdir(parents=True, exist_ok=True)

    suffix = Path(filename).suffix or ".bin"
    path = day_dir / f"{digest[:16]}{suffix}"
    path.write_bytes(data)
    return path, digest


def _format_rows(result) -> str:
    lines: list[str] = []
    for row in result.rows:
        mark = "⚠️" if row.needs_review else ("🔴" if row.abnormal else "·")
        value = row.value_raw or row.value_text or "—"
        unit = f" {row.unit_raw}" if row.unit_raw else ""
        ref = ""
        if row.ref_low is not None or row.ref_high is not None:
            ref = f"  <i>({row.ref_low_raw or '?'}–{row.ref_high_raw or '?'})</i>"
        lines.append(f"{mark} {row.name_raw}: <b>{value}</b>{unit}{ref}")
    return "\n".join(lines)


async def _parse_and_show(message: Message, report_id: int, path: Path) -> None:
    status = await message.answer("Разбираю бланк… это займёт до минуты.")

    try:
        images = to_images(path)
        result = await extract(images, passes=2)
    except Exception as exc:  # разбор не должен ронять бота
        log.exception("Разбор не удался: %s", path)
        async with session_scope() as session:
            report = await session.get(LabReport, report_id)
            if report:
                report.status = ReportStatus.FAILED
                report.parse_error = str(exc)[:1000]
        await status.edit_text(
            f"Не смог разобрать бланк.\n<code>{str(exc)[:300]}</code>\n\n"
            "Файл сохранён — попробуй прислать фото получше.",
            parse_mode="HTML",
        )
        return

    if not result.rows:
        await status.edit_text("Бланк разобран, но показателей не найдено.")
        return

    async with session_scope() as session:
        report = await session.get(LabReport, report_id)
        if report is None:
            return
        report.lab_name = result.lab_name
        report.status = ReportStatus.PARSED
        report.parsed_at = utcnow()
        if result.collected_at:
            with suppress(ValueError):
                report.collected_at = dt.datetime.fromisoformat(result.collected_at)

        for row in result.rows:
            session.add(
                LabResult(
                    report_id=report_id,
                    collected_at=report.collected_at,
                    name_raw=row.name_raw,
                    value_raw=row.value_raw,
                    unit_raw=row.unit_raw,
                    ref_raw=(
                        f"{row.ref_low_raw or ''}-{row.ref_high_raw or ''}".strip("-") or None
                    ),
                    value=row.value,
                    value_text=row.value_text,
                    ref_low=row.ref_low,
                    ref_high=row.ref_high,
                    needs_review=row.needs_review,
                    review_reason=row.review_reason,
                )
            )
        collected = report.collected_at

    header = f"<b>{result.lab_name or 'Бланк'}</b>"
    if collected:
        header += f" · <i>{collected:%d.%m.%Y}</i>"

    tail = (
        f"\n\n⚠️ <b>Сверь с бланком ({len(result.needs_review)}):</b>\n"
        + "\n".join(f"• {r.name_raw} — {r.review_reason}" for r in result.needs_review)
        if result.needs_review
        else "\n\n✅ Оба прогона сошлись на всех строках."
    )

    text = f"{header}\n\n{_format_rows(result)}{tail}"
    if len(text) > 3900:
        text = text[:3900] + "\n<i>…список обрезан</i>"

    await status.edit_text(
        text, parse_mode="HTML", reply_markup=kb.confirm_report(report_id)
    )


async def _register_report(message: Message, path: Path, digest: str, filename: str) -> None:
    async with session_scope() as session:
        duplicate = await session.scalar(
            select(LabReport).where(LabReport.file_sha256 == digest)
        )
        if duplicate:
            await message.answer(
                f"Этот файл уже в архиве (загружен {duplicate.created_at:%d.%m.%Y})."
            )
            return

        report = LabReport(
            user_id=message.from_user.id,
            file_path=str(path),
            file_sha256=digest,
            original_filename=filename,
            status=ReportStatus.UPLOADED,
        )
        session.add(report)
        await session.flush()
        report_id = report.id

    await _parse_and_show(message, report_id, path)


# --------------------------------------------------------------------------
# Свободный вопрос агенту
#
# Регистрируется ПОСЛЕ всех кнопок меню и состояний: сюда попадает только
# то, что не является командой, кнопкой или ожидаемым вводом.
# --------------------------------------------------------------------------


MENU_LABELS = {kb.BTN_LABS, kb.BTN_MARKERS, kb.BTN_MAP, kb.BTN_WEIGHT, kb.BTN_BODY}


@dp.message(F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_LABELS))
async def on_question(message: Message) -> None:
    thinking = await message.answer("Смотрю архив…")
    try:
        answer = await agent.ask(message.text, message.from_user.id)
    except Exception as exc:
        log.exception("Агент не ответил")
        await thinking.edit_text(f"Не смог ответить: {str(exc)[:200]}")
        return

    with suppress(Exception):
        await thinking.edit_text(answer)


@dp.message(F.document)
async def on_document(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    doc: Document = message.document
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await message.answer("Файл больше 20 МБ — Telegram не отдаст его боту.")
        return
    name = doc.file_name or "report.pdf"
    path, digest = await _store_upload(bot, doc.file_id, name)
    await _register_report(message, path, digest, name)


@dp.message(F.photo)
async def on_photo(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    photo: PhotoSize = message.photo[-1]  # самое большое доступное разрешение
    path, digest = await _store_upload(bot, photo.file_id, "photo.jpg")
    await _register_report(message, path, digest, "photo.jpg")


# --------------------------------------------------------------------------
# Правка строк
#
# Экран сверки без возможности исправить бесполезен: если модель ошиблась
# в одной цифре, выбор «принять всё или удалить бланк» — не выбор.
# --------------------------------------------------------------------------


async def _show_edit_list(callback: CallbackQuery, report_id: int, page: int) -> None:
    async with session_scope() as session:
        report = await session.get(LabReport, report_id)
        if report is None or report.user_id != callback.from_user.id:
            await callback.answer("Бланк не найден")
            return
        rows = await queries.report_results(session, report_id)

    if not rows:
        await callback.answer("Строк нет")
        return

    items = []
    for row in rows:
        mark = "⚠️" if row.needs_review else "·"
        value = row.value_raw or row.value_text or "—"
        items.append((f"{mark} {row.name_raw[:26]}: {value}"[:60], str(row.id)))

    with suppress(Exception):
        await callback.message.edit_text(
            "<b>Какую строку исправить?</b>\n<i>⚠️ — расхождение между прогонами</i>",
            parse_mode="HTML",
            reply_markup=kb.paginate(items, page, f"editrow:{report_id}", per_page=8),
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("editlist:"))
async def on_edit_list(callback: CallbackQuery) -> None:
    _, report_id_raw, page_raw = callback.data.split(":")
    await _show_edit_list(callback, int(report_id_raw), int(page_raw))


@dp.callback_query(F.data.regexp(r"^editrow:\d+page:\d+$"))
async def on_edit_list_page(callback: CallbackQuery) -> None:
    """Пагинация внутри списка строк.

    paginate() формирует callback вида "editrow:{report_id}page:{n}", поэтому
    обработчик стоит ДО общего editrow: и разбирает строку сам.
    """
    head, page_raw = callback.data.split("page:")
    await _show_edit_list(callback, int(head.split(":")[1]), int(page_raw))


@dp.callback_query(F.data.startswith("editrow:"))
async def on_edit_row(callback: CallbackQuery) -> None:
    _, report_id_raw, result_id_raw = callback.data.split(":")
    result_id = int(result_id_raw)

    async with session_scope() as session:
        row = await session.get(LabResult, result_id)
        if row is None:
            await callback.answer("Строка не найдена")
            return
        report_id = row.report_id
        text = (
            f"<b>{row.name_raw}</b>\n"
            f"Значение: <b>{row.value_raw or row.value_text or '—'}</b>"
            f"{' ' + row.unit_raw if row.unit_raw else ''}\n"
        )
        if row.review_reason:
            text += f"\n⚠️ <i>{row.review_reason}</i>"

    await callback.message.edit_text(
        text, parse_mode="HTML", reply_markup=kb.edit_row(result_id, report_id)
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("editval:"))
async def on_edit_value(callback: CallbackQuery, state: FSMContext) -> None:
    result_id = int(callback.data.split(":", 1)[1])
    await state.set_state(RowEdit.waiting)
    await state.update_data(result_id=result_id)
    await callback.message.answer(
        "Напиши правильное значение так, как оно на бланке.\n"
        "<i>Например: 4,7 — запятую менять не надо.</i>",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(RowEdit.waiting, F.text)
async def on_row_value(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    result_id = data.get("result_id")
    await state.clear()

    raw = message.text.strip()
    async with session_scope() as session:
        row = await session.get(LabResult, result_id)
        if row is None:
            await message.answer("Строка не найдена.")
            return

        row.value_raw = raw
        row.value = parse_number(raw)
        row.value_text = None if row.value is not None else raw
        # Правка человеком снимает все сомнения по этой строке.
        row.user_edited = True
        row.user_confirmed = True
        row.needs_review = False
        row.review_reason = None
        name, report_id = row.name_raw, row.report_id

    await message.answer(
        f"Исправил: <b>{name}</b> → <b>{raw}</b>",
        parse_mode="HTML",
        reply_markup=kb.confirm_report(report_id),
    )


@dp.callback_query(F.data.startswith("delrow:"))
async def on_delete_row(callback: CallbackQuery) -> None:
    result_id = int(callback.data.split(":", 1)[1])
    async with session_scope() as session:
        row = await session.get(LabResult, result_id)
        if row is None:
            await callback.answer("Уже удалена")
            return
        report_id, name = row.report_id, row.name_raw
        await session.delete(row)

    await callback.message.edit_text(
        f"Удалил строку: <b>{name}</b>",
        parse_mode="HTML",
        reply_markup=kb.confirm_report(report_id),
    )
    await callback.answer("Удалено")


@dp.callback_query(F.data.startswith("confirm:"))
async def on_confirm(callback: CallbackQuery) -> None:
    report_id = int(callback.data.split(":", 1)[1])
    async with session_scope() as session:
        report = await session.get(LabReport, report_id)
        if report is None or report.user_id != callback.from_user.id:
            await callback.answer("Бланк не найден")
            return
        report.status = ReportStatus.CONFIRMED
        report.confirmed_at = utcnow()
        results = await session.scalars(
            select(LabResult).where(LabResult.report_id == report_id)
        )
        count = 0
        for result in results:
            result.user_confirmed = True
            count += 1

    with suppress(Exception):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Подтверждено")

    status = await callback.message.answer(
        f"✅ В архиве: {count} показателей.\nСопоставляю названия со справочником…"
    )
    await _run_mapping(status, callback.from_user.id)


async def _run_mapping(status: Message, user_id: int) -> None:
    """Сопоставить новые названия со справочником и связать результаты.

    Уверенные сопоставления применяются сразу, спорные — уходят на
    подтверждение. Связывание применяется и к ранее залитым бланкам:
    словарь, выросший сегодня, оживляет старый архив.
    """
    async with session_scope() as session:
        names = await mapping.unmapped_names(session, user_id)

    proposals: list[mapping.MappingProposal] = []
    if names:
        try:
            async with session_scope() as session:
                proposals = await mapping.propose(session, names)
        except Exception:
            log.exception("Сопоставление не удалось")

    auto = [p for p in proposals if p.is_confident]
    review = [p for p in proposals if not p.is_confident]

    async with session_scope() as session:
        for proposal in auto:
            await mapping.apply(session, proposal, confirmed=True)
        for proposal in review:
            await mapping.apply(session, proposal, confirmed=False)

    async with session_scope() as session:
        linked = await mapping.link_results(session, user_id)

    lines = [f"Связано показателей: <b>{linked}</b>"]
    if auto:
        lines.append(f"Сопоставлено автоматически: {len(auto)}")
    if review:
        lines.append(f"\n⚠️ <b>Спорных: {len(review)}</b> — стоит взглянуть:")
        for proposal in review[:8]:
            target = proposal.canonical_name or proposal.english_name
            lines.append(f"• <b>{proposal.name_raw}</b> → {target}")
            if proposal.note:
                lines.append(f"  <i>{proposal.note}</i>")
        lines.append("\nОни записаны, но помечены как непроверенные.")
    if not proposals and not linked:
        lines = ["Новых названий для сопоставления нет."]

    with suppress(Exception):
        await status.edit_text(
            "\n".join(lines), parse_mode="HTML"
        )


@dp.callback_query(F.data.startswith("discard:"))
async def on_discard(callback: CallbackQuery) -> None:
    report_id = int(callback.data.split(":", 1)[1])
    async with session_scope() as session:
        report = await session.get(LabReport, report_id)
        if report is not None and report.user_id == callback.from_user.id:
            await session.delete(report)  # результаты уйдут каскадом

    with suppress(Exception):
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer("Удалил. Файл остался в хранилище.")
    await callback.answer("Удалено")


# --------------------------------------------------------------------------


async def _sync_whoop_job() -> None:
    """Фоновая синхронизация Whoop.

    Молча: писать пользователю про каждую успешную синхронизацию — спам.
    Сообщаем только если авторизация отвалилась и нужно вмешательство.
    """
    from medai.whoop import sync as whoop_sync

    user_id = settings.allowed_user_ids[0] if settings.allowed_user_ids else 0
    try:
        async with session_scope() as session:
            added = await whoop_sync.sync(session, user_id=user_id, days=14)
        total = sum(added.values())
        log.info("Whoop: синхронизировано, новых точек %d", total)
    except Exception as exc:
        log.warning("Whoop: синхронизация не удалась: %s", exc)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN не задан. Скопируй .env.example в .env и заполни.")
    if not settings.allowed_user_ids:
        raise SystemExit("ALLOWED_USER_IDS не задан — иначе бот доступен посторонним.")

    await init_db()
    settings.storage_dir.mkdir(parents=True, exist_ok=True)

    # Планировщик в том же процессе: для одного пользователя очередь задач
    # с брокером — лишняя инфраструктура.
    scheduler = AsyncIOScheduler(timezone="UTC")
    if settings.whoop_client_id:
        # Раз в 4 часа: Whoop отдаёт восстановление утром, сон после
        # пробуждения — чаще незачем, реже можно упустить день.
        scheduler.add_job(_sync_whoop_job, "interval", hours=4, id="whoop_sync")
        scheduler.start()
        log.info("Планировщик: синхронизация Whoop каждые 4 часа")
        # Первый прогон сразу, не дожидаясь интервала.
        asyncio.create_task(_sync_whoop_job())

    bot = Bot(token=settings.bot_token)
    log.info("Бот запущен")
    try:
        await dp.start_polling(bot)
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)


if __name__ == "__main__":
    asyncio.run(main())
