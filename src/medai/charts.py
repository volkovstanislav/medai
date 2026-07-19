"""Графики динамики показателей.

PNG в чат, а не Mini App: закрывает почти всю потребность «покажи динамику»
и не требует отдельного фронтенда. Mini App имеет смысл, когда понадобится
интерактивность, а не раньше.
"""

from __future__ import annotations

import io

import matplotlib

matplotlib.use("Agg")  # без GUI: бот работает на сервере

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

from medai.analytics import compute_rcv  # noqa: E402
from medai.queries import MarkerHistory  # noqa: E402

# Спокойная палитра: линия данных, полоса шума, референс лаборатории.
COLOR_LINE = "#2563eb"
COLOR_POINT = "#1d4ed8"
COLOR_BASELINE = "#64748b"
COLOR_RCV = "#93c5fd"
COLOR_REF = "#d1d5db"
COLOR_ALERT = "#dc2626"


def marker_chart(history: MarkerHistory) -> bytes | None:
    """График истории показателя с полосой значимого изменения.

    Полоса RCV вокруг базовой линии — главное отличие от обычного трекера:
    видно, какие колебания вообще не стоит принимать всерьёз.
    """
    points = [p for p in history.points if p.value is not None and p.at is not None]
    if len(points) < 2:
        return None

    xs = [p.at for p in points]
    ys = [p.value for p in points]

    fig, ax = plt.subplots(figsize=(9, 4.6), dpi=140)

    # Референсный интервал лаборатории — фоном.
    last = points[-1]
    if last.ref_low is not None and last.ref_high is not None:
        ax.axhspan(last.ref_low, last.ref_high, color=COLOR_REF, alpha=0.45, zorder=0)
        ax.text(
            xs[0], last.ref_high, " референс лаборатории",
            color="#6b7280", fontsize=8, va="bottom", zorder=1,
        )

    # Полоса «изменение в пределах шума» вокруг личной базовой линии.
    if history.baseline is not None and history.cvi:
        bounds = compute_rcv(history.cvi)
        low = history.baseline * (1 + bounds.fall_pct / 100.0)
        high = history.baseline * (1 + bounds.rise_pct / 100.0)
        ax.axhspan(low, high, color=COLOR_RCV, alpha=0.30, zorder=1)
        ax.axhline(
            history.baseline, color=COLOR_BASELINE, linestyle="--", linewidth=1.1, zorder=2
        )
        ax.text(
            xs[0], history.baseline, " твоя базовая линия",
            color=COLOR_BASELINE, fontsize=8, va="bottom", zorder=3,
        )

    ax.plot(xs, ys, color=COLOR_LINE, linewidth=1.8, zorder=4)
    ax.scatter(xs, ys, color=COLOR_POINT, s=38, zorder=5)

    # Последняя точка выделяется, если изменение признано значимым.
    significant = history.assessment is not None and history.assessment.is_significant
    ax.scatter(
        [xs[-1]], [ys[-1]],
        color=COLOR_ALERT if significant else COLOR_POINT,
        s=110, zorder=6, edgecolors="white", linewidths=1.6,
    )
    ax.annotate(
        f"{ys[-1]:g}",
        (xs[-1], ys[-1]),
        textcoords="offset points", xytext=(0, 12),
        ha="center", fontsize=10, fontweight="bold",
        color=COLOR_ALERT if significant else COLOR_POINT,
    )

    title = history.name
    if history.unit:
        title += f", {history.unit}"
    ax.set_title(title, fontsize=12, fontweight="bold", loc="left")

    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#d1d5db")
    ax.tick_params(labelsize=9, colors="#4b5563")

    span_days = (xs[-1] - xs[0]).days
    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%m.%y" if span_days > 400 else "%d.%m")
    )
    fig.autofmt_xdate(rotation=0, ha="center")
    fig.tight_layout()

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return buffer.getvalue()


def metric_chart(series, rolling: int = 7) -> bytes | None:
    """График метрики с устройства: точки + скользящая медиана.

    Скользящая медиана, а не среднее: данные с носимых устройств шумные и
    в них полно выбросов от неполных ночей. Медиана их переживает.
    """
    if len(series.points) < 3:
        return None

    xs = [p[0] for p in series.points]
    ys = [p[1] for p in series.points]

    fig, ax = plt.subplots(figsize=(9, 4.2), dpi=140)

    ax.scatter(xs, ys, color=COLOR_POINT, s=22, alpha=0.55, zorder=3)

    if len(ys) >= rolling:
        smoothed = []
        for index in range(len(ys)):
            start = max(0, index - rolling + 1)
            window = sorted(ys[start : index + 1])
            mid = len(window) // 2
            smoothed.append(
                window[mid] if len(window) % 2 else (window[mid - 1] + window[mid]) / 2
            )
        ax.plot(xs, smoothed, color=COLOR_LINE, linewidth=2.2, zorder=4)

    title = series.label + (f", {series.unit}" if series.unit else "")
    ax.set_title(title, fontsize=12, fontweight="bold", loc="left")
    if series.coverage_note:
        ax.text(
            0, 1.02, series.coverage_note, transform=ax.transAxes,
            fontsize=8.5, color="#6b7280",
        )

    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#d1d5db")
    ax.tick_params(labelsize=9, colors="#4b5563")

    span_days = (xs[-1] - xs[0]).days
    ax.xaxis.set_major_formatter(
        mdates.DateFormatter("%m.%y" if span_days > 200 else "%d.%m")
    )
    fig.autofmt_xdate(rotation=0, ha="center")
    fig.tight_layout()

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return buffer.getvalue()


def weight_chart(points: list[tuple]) -> bytes | None:
    """График веса: (datetime, value)."""
    if len(points) < 2:
        return None

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]

    fig, ax = plt.subplots(figsize=(9, 4.0), dpi=140)
    ax.plot(xs, ys, color=COLOR_LINE, linewidth=1.8)
    ax.scatter(xs, ys, color=COLOR_POINT, s=28)
    ax.annotate(
        f"{ys[-1]:g} кг",
        (xs[-1], ys[-1]),
        textcoords="offset points", xytext=(0, 12),
        ha="center", fontsize=10, fontweight="bold", color=COLOR_POINT,
    )

    ax.set_title("Вес, кг", fontsize=12, fontweight="bold", loc="left")
    ax.grid(axis="y", color="#e5e7eb", linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color("#d1d5db")
    ax.tick_params(labelsize=9, colors="#4b5563")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d.%m"))
    fig.autofmt_xdate(rotation=0, ha="center")
    fig.tight_layout()

    buffer = io.BytesIO()
    fig.savefig(buffer, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return buffer.getvalue()
