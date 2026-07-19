"""Клавиатуры бота.

Постоянное нижнее меню для основных разделов + инлайн-кнопки для навигации
внутри раздела. С телефона так заметно удобнее, чем набирать команды.
"""

from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

# Подписи нижнего меню. Хендлеры ловят события по этим строкам,
# поэтому менять их надо здесь и только здесь.
BTN_LABS = "📄 Анализы"
BTN_MARKERS = "📊 Показатели"
BTN_MAP = "🗺 Карта"
BTN_WEIGHT = "⚖️ Вес"
BTN_BODY = "💤 Сон и восстановление"

MAIN_MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_LABS), KeyboardButton(text=BTN_MARKERS)],
        [KeyboardButton(text=BTN_MAP), KeyboardButton(text=BTN_WEIGHT)],
        [KeyboardButton(text=BTN_BODY)],
    ],
    resize_keyboard=True,
    input_field_placeholder="Пришли бланк или выбери раздел",
)


def confirm_report(report_id: int) -> InlineKeyboardMarkup:
    """Кнопки под разобранным бланком."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Исправить строку", callback_data=f"editlist:{report_id}:0")],
            [
                InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"confirm:{report_id}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"discard:{report_id}"),
            ],
        ]
    )


def edit_row(result_id: int, report_id: int) -> InlineKeyboardMarkup:
    """Что можно сделать с одной строкой."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Изменить значение", callback_data=f"editval:{result_id}")],
            [InlineKeyboardButton(text="🗑 Удалить строку", callback_data=f"delrow:{result_id}")],
            [InlineKeyboardButton(text="‹ К списку", callback_data=f"editlist:{report_id}:0")],
        ]
    )


def weight_menu(has_history: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="➕ Записать вес", callback_data="weight:add")]]
    if has_history:
        rows.append(
            [InlineKeyboardButton(text="📈 История", callback_data="weight:history")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def paginate(
    items: list[tuple[str, str]],
    page: int,
    prefix: str,
    per_page: int = 8,
    columns: int = 1,
) -> InlineKeyboardMarkup:
    """Страничный список кнопок.

    items: список (подпись, значение для callback_data)
    prefix: префикс callback_data, например "marker"
    """
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = max(0, min(page, total_pages - 1))
    chunk = items[page * per_page : (page + 1) * per_page]

    rows: list[list[InlineKeyboardButton]] = []
    for index in range(0, len(chunk), columns):
        rows.append(
            [
                InlineKeyboardButton(text=label, callback_data=f"{prefix}:{value}")
                for label, value in chunk[index : index + columns]
            ]
        )

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(text="‹", callback_data=f"{prefix}page:{page - 1}")
            )
        nav.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}", callback_data="noop"
            )
        )
        if page < total_pages - 1:
            nav.append(
                InlineKeyboardButton(text="›", callback_data=f"{prefix}page:{page + 1}")
            )
        rows.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to(prefix: str, label: str = "‹ Назад") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=prefix)]]
    )
