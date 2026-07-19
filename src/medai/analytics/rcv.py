"""Reference Change Value — отделяем реальный сдвиг от шума.

Зачем
-----
Биомаркер колеблется у здорового человека сам по себе (внутрииндивидуальная
вариабельность, CVI) плюс погрешность лаборатории (аналитическая, CVA).
Пока изменение между двумя замерами не превысило их совместный шум — это не
изменение, а дребезг. Популяционный референсный интервал на этот вопрос не
отвечает вообще: он говорит, где лежат 95% людей, а не насколько может гулять
конкретно твой показатель.

Симметричная формула Фрейзера::

    RCV = √2 × Z × √(CVA² + CVI²)

Она предполагает нормальное распределение разностей. При больших CV
(примерно от 10%) распределение биомаркеров заметно логнормальное, и
симметричный порог начинает врать — особенно на падениях. Для таких случаев
считаем асимметричные границы через логарифмическое преобразование; на это
прямо указывает и сам сайт EFLM.

Практический смысл величин (CVI из базы EFLM):

    креатинин  CVI  4.4%  →  RCV ±14%   — небольшой сдвиг уже значим
    ферритин   CVI 12.9%  →  RCV ±40%   — 80 → 65 это ШУМ
    СРБ        CVI 34.7%  →  RCV ±107%  — должен более чем удвоиться
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

# Порог CV, выше которого симметричная формула считается ненадёжной
# и мы переходим на логнормальную модель.
LOGNORMAL_CV_THRESHOLD = 10.0

# Если лаборатория не сообщает свою аналитическую вариабельность, берём
# общепринятый целевой ориентир: CVA не должна превышать половины CVI.
# Это осознанно консервативно — реальная CVA обычно меньше, значит наш
# порог чуть шире и мы скорее промолчим, чем поднимем ложную тревогу.
DEFAULT_CVA_FRACTION_OF_CVI = 0.5

Z_TWO_SIDED_95 = 1.96
Z_ONE_SIDED_95 = 1.65


class Verdict(StrEnum):
    NOISE = "noise"                  # изменение в пределах биологического шума
    RISE = "rise"                    # значимый рост
    FALL = "fall"                    # значимое снижение
    UNKNOWN = "unknown"              # нет данных CVI — порог неизвестен


@dataclass(frozen=True)
class RCVBounds:
    """Границы значимого изменения, в процентах от предыдущего значения."""

    rise_pct: float          # насколько должен вырасти, чтобы это значило что-то
    fall_pct: float          # насколько должен упасть (отрицательное число)
    symmetric: bool          # использована симметричная формула или логнормальная
    cvi: float
    cva: float
    z: float

    @property
    def as_text(self) -> str:
        if self.symmetric:
            return f"±{self.rise_pct:.0f}%"
        return f"+{self.rise_pct:.0f}% / {self.fall_pct:.0f}%"


@dataclass(frozen=True)
class ChangeAssessment:
    """Результат сравнения двух замеров."""

    verdict: Verdict
    change_pct: float | None
    bounds: RCVBounds | None
    previous: float | None
    current: float

    @property
    def is_significant(self) -> bool:
        return self.verdict in (Verdict.RISE, Verdict.FALL)


def resolve_cva(cvi: float, cva: float | None = None) -> float:
    """Аналитическая вариабельность: из лаборатории либо целевой ориентир."""
    if cva is not None and cva > 0:
        return cva
    return cvi * DEFAULT_CVA_FRACTION_OF_CVI


def compute_rcv(
    cvi: float,
    cva: float | None = None,
    z: float = Z_TWO_SIDED_95,
) -> RCVBounds:
    """Порог значимого изменения для биомаркера.

    Args:
        cvi: внутрииндивидуальная вариабельность, % (из базы EFLM).
        cva: аналитическая вариабельность лаборатории, %. Если не задана —
            берётся целевой ориентир 0.5 × CVI.
        z: 1.96 для двустороннего 95%, 1.65 если следим только за одним
            направлением.

    Returns:
        Границы в процентах от предыдущего значения.
    """
    if cvi <= 0:
        raise ValueError("cvi должна быть положительной")

    cva_used = resolve_cva(cvi, cva)
    cv_total = math.hypot(cva_used, cvi)  # √(CVA² + CVI²)

    if cv_total < LOGNORMAL_CV_THRESHOLD:
        delta = math.sqrt(2) * z * cv_total
        return RCVBounds(
            rise_pct=delta,
            fall_pct=-delta,
            symmetric=True,
            cvi=cvi,
            cva=cva_used,
            z=z,
        )

    # Логнормальная модель: границы асимметричны.
    cv_frac = cv_total / 100.0
    sigma_ln = math.sqrt(math.log(1.0 + cv_frac**2))
    span = math.sqrt(2) * z * sigma_ln
    return RCVBounds(
        rise_pct=(math.exp(span) - 1.0) * 100.0,
        fall_pct=(math.exp(-span) - 1.0) * 100.0,
        symmetric=False,
        cvi=cvi,
        cva=cva_used,
        z=z,
    )


def assess_change(
    previous: float | None,
    current: float,
    cvi: float | None,
    cva: float | None = None,
    z: float = Z_TWO_SIDED_95,
) -> ChangeAssessment:
    """Сравнить новый замер с предыдущим.

    Если CVI неизвестна — честно возвращаем UNKNOWN, а не выдумываем порог.
    Для 135 из 326 аналитов базы EFLM данных нет, и это нормальный ответ.
    """
    if previous is None or previous == 0 or cvi is None or cvi <= 0:
        return ChangeAssessment(
            verdict=Verdict.UNKNOWN,
            change_pct=None if not previous else (current - previous) / previous * 100.0,
            bounds=None,
            previous=previous,
            current=current,
        )

    bounds = compute_rcv(cvi, cva, z)
    change_pct = (current - previous) / previous * 100.0

    if change_pct >= bounds.rise_pct:
        verdict = Verdict.RISE
    elif change_pct <= bounds.fall_pct:
        verdict = Verdict.FALL
    else:
        verdict = Verdict.NOISE

    return ChangeAssessment(
        verdict=verdict,
        change_pct=change_pct,
        bounds=bounds,
        previous=previous,
        current=current,
    )


def index_of_individuality(cvi: float, cvg: float) -> float:
    """II = CVI / CVG.

    При II < 0.6 популяционный референсный интервал для конкретного человека
    почти бесполезен: его личный разброс намного уже общего, и он может уйти
    далеко от своей нормы, оставаясь формально «в референсе». Для таких
    биомаркеров опираемся только на личную динамику.
    """
    if cvg <= 0:
        raise ValueError("cvg должна быть положительной")
    return cvi / cvg


def personal_baseline(values: list[float]) -> float | None:
    """Личная базовая линия — медиана прошлых замеров.

    Медиана, а не среднее: устойчива к единичному выбросу, которых в
    лабораторных данных хватает.
    """
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0
