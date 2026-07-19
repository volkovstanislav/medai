"""Нормализация единиц измерения.

Разделение ответственности здесь принципиальное:

    LLM  — сопоставляет НАЗВАНИЯ (синонимы, сокращения, латиница/кириллица)
    код  — пересчитывает ЗНАЧЕНИЯ по таблице

Модели нельзя доверять коэффициенты пересчёта: выдуманный множитель тихо
исказит значение, и обнаружится это через годы по кривому тренду. Поэтому
пересчёт возможен только там, где коэффициент известен явно. Во всех
остальных случаях значение остаётся как есть, а единицы помечаются как
несопоставимые — лучше два графика, чем один неверный.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --------------------------------------------------------------------------
# Написания единиц на русских бланках → UCUM
# --------------------------------------------------------------------------

RU_UNIT_TO_UCUM: dict[str, str] = {
    # масса / объём
    "г/л": "g/L",
    "г/дл": "g/dL",
    "мг/л": "mg/L",
    "мг/дл": "mg/dL",
    "мкг/л": "ug/L",
    "мкг/дл": "ug/dL",
    "нг/мл": "ng/mL",
    "нг/л": "ng/L",
    "пг/мл": "pg/mL",
    "мкг/мл": "ug/mL",
    # молярные
    "моль/л": "mol/L",
    "ммоль/л": "mmol/L",
    "мкмоль/л": "umol/L",
    "нмоль/л": "nmol/L",
    "пмоль/л": "pmol/L",
    # активность
    "ед/л": "U/L",
    "u/l": "U/L",
    "ме/л": "[IU]/L",
    "ме/мл": "[IU]/mL",
    "мед/л": "m[IU]/L",
    "мме/л": "m[IU]/L",
    "мкме/мл": "u[IU]/mL",
    "мед/мл": "m[IU]/mL",
    # клетки
    "10*9/л": "10*9/L",
    "10^9/л": "10*9/L",
    "10*12/л": "10*12/L",
    "10^12/л": "10*12/L",
    "10*3/мкл": "10*3/uL",
    "клеток/мкл": "/uL",
    # прочее
    "%": "%",
    "фл": "fL",
    "пг": "pg",
    "пг/кл": "pg",
    "мм/час": "mm/h",
    "мм/ч": "mm/h",
    "сек": "s",
    "с": "s",
    "мл/мин": "mL/min",
    "мл/мин/1.73м2": "mL/min/{1.73_m2}",
    "кг": "kg",
    "г": "g",
    "ед": "U",
}


def normalize_unit(raw: str | None) -> str | None:
    """Строка единицы с бланка → код UCUM.

    Неизвестные единицы возвращаются как есть: лучше сохранить исходное
    написание, чем потерять информацию.
    """
    if not raw:
        return None
    cleaned = re.sub(r"\s+", "", str(raw).strip().lower())
    cleaned = cleaned.replace("×", "*").replace("·", "*")
    return RU_UNIT_TO_UCUM.get(cleaned, str(raw).strip())


# --------------------------------------------------------------------------
# Пересчёт значений
# --------------------------------------------------------------------------

# Чисто масштабные коэффициенты: не зависят от вещества, безопасны всегда.
SCALE_FACTORS: dict[tuple[str, str], float] = {
    ("g/L", "g/dL"): 0.1,
    ("g/dL", "g/L"): 10.0,
    ("mg/L", "mg/dL"): 0.1,
    ("mg/dL", "mg/L"): 10.0,
    ("ug/L", "ng/mL"): 1.0,     # численно совпадают
    ("ng/mL", "ug/L"): 1.0,
    ("ng/L", "pg/mL"): 1.0,
    ("pg/mL", "ng/L"): 1.0,
    ("mol/L", "mmol/L"): 1000.0,
    ("mmol/L", "mol/L"): 0.001,
    ("mmol/L", "umol/L"): 1000.0,
    ("umol/L", "mmol/L"): 0.001,
    ("umol/L", "nmol/L"): 1000.0,
    ("nmol/L", "umol/L"): 0.001,
    ("nmol/L", "pmol/L"): 1000.0,
    ("pmol/L", "nmol/L"): 0.001,
    ("10*9/L", "10*3/uL"): 1.0,
    ("10*3/uL", "10*9/L"): 1.0,
}

# Пересчёт масса ↔ моли требует молярной массы вещества, поэтому таблица
# ведётся ПО БИОМАРКЕРУ. Значения — общепринятые клинические коэффициенты.
# Каждая строка добавляется осознанно; догадки сюда не попадают.
MOLAR_FACTORS: dict[tuple[str, str, str], float] = {
    ("glucose", "mg/dL", "mmol/L"): 0.0555,
    ("glucose", "mmol/L", "mg/dL"): 18.0182,
    ("cholesterol", "mg/dL", "mmol/L"): 0.02586,
    ("cholesterol", "mmol/L", "mg/dL"): 38.67,
    ("ldl cholesterol", "mg/dL", "mmol/L"): 0.02586,
    ("ldl cholesterol", "mmol/L", "mg/dL"): 38.67,
    ("hdl cholesterol", "mg/dL", "mmol/L"): 0.02586,
    ("hdl cholesterol", "mmol/L", "mg/dL"): 38.67,
    ("triglycerides", "mg/dL", "mmol/L"): 0.01129,
    ("triglycerides", "mmol/L", "mg/dL"): 88.57,
    ("creatinine", "mg/dL", "umol/L"): 88.4,
    ("creatinine", "umol/L", "mg/dL"): 0.0113,
    ("urea", "mg/dL", "mmol/L"): 0.1665,
    ("urea", "mmol/L", "mg/dL"): 6.006,
    ("bilirubin", "mg/dL", "umol/L"): 17.104,
    ("bilirubin", "umol/L", "mg/dL"): 0.0585,
    ("urate", "mg/dL", "umol/L"): 59.48,
    ("urate", "umol/L", "mg/dL"): 0.0168,
    ("iron", "ug/dL", "umol/L"): 0.1791,
    ("iron", "umol/L", "ug/dL"): 5.5837,
    ("calcium", "mg/dL", "mmol/L"): 0.2495,
    ("calcium", "mmol/L", "mg/dL"): 4.008,
    ("25-hydroxy vitamin d3", "ng/mL", "nmol/L"): 2.496,
    ("25-hydroxy vitamin d3", "nmol/L", "ng/mL"): 0.4006,
}


@dataclass(frozen=True)
class Conversion:
    value: float
    unit: str
    converted: bool
    comparable: bool
    note: str | None = None


def convert(
    value: float | None,
    from_unit: str | None,
    to_unit: str | None,
    biomarker: str | None = None,
) -> Conversion | None:
    """Привести значение к канонической единице.

    Возвращает comparable=False, если коэффициент неизвестен — такие точки
    нельзя класть на один график с остальными.
    """
    if value is None:
        return None

    source = normalize_unit(from_unit)
    target = normalize_unit(to_unit)

    if not target or not source:
        return Conversion(value, source or target or "", False, True)

    if source == target:
        return Conversion(value, target, False, True)

    factor = SCALE_FACTORS.get((source, target))
    if factor is None and biomarker:
        factor = MOLAR_FACTORS.get((biomarker.strip().lower(), source, target))

    if factor is None:
        return Conversion(
            value,
            source,
            converted=False,
            comparable=False,
            note=f"нет коэффициента {source} → {target}",
        )

    return Conversion(value * factor, target, converted=True, comparable=True)
