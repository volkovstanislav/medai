"""Тесты сопоставления и единиц. Без обращений к модели."""

import pytest

from medai.labs.mapping import MappingProposal, detect_collisions
from medai.labs.units import convert, normalize_unit


def proposal(name: str, canonical: str | None = None, english: str = "X") -> MappingProposal:
    return MappingProposal(
        name_raw=name,
        english_name=english,
        canonical_name=canonical,
        loinc_code=None,
        canonical_unit=None,
        category=None,
        confidence=0.95,
    )


# --- коллизии сопоставления ---


def test_absolute_and_percentage_collision_is_caught():
    """Регрессия: модель сводит «Нейтрофилы» и «Нейтрофилы %» к одному Neutrophils.

    Склейка абсолютного количества с долей даёт бессмысленный ряд, поэтому
    оба предложения должны уйти на подтверждение человеком.
    """
    proposals = detect_collisions(
        [
            proposal("Нейтрофилы", "Neutrophils"),
            proposal("Нейтрофилы %", "Neutrophils"),
        ]
    )
    assert all(p.note is not None for p in proposals)
    assert all(not p.is_confident for p in proposals)
    assert "Нейтрофилы %" in proposals[0].note
    assert "Нейтрофилы" in proposals[1].note


def test_distinct_targets_are_left_alone():
    proposals = detect_collisions(
        [
            proposal("Гемоглобин", "Haemoglobin (Hb)"),
            proposal("Ферритин", "Ferritin"),
        ]
    )
    assert all(p.note is None for p in proposals)
    assert all(p.is_confident for p in proposals)


def test_collision_detected_for_markers_absent_from_dictionary():
    """Коллизия ловится и когда сопоставление идёт по английскому названию."""
    proposals = detect_collisions(
        [
            proposal("СОЭ", None, english="Erythrocyte sedimentation rate"),
            proposal("СОЭ по Вестергрену", None, english="Erythrocyte sedimentation rate"),
        ]
    )
    assert all(p.note is not None for p in proposals)


def test_low_confidence_is_not_confident():
    p = proposal("Что-то непонятное", "Ferritin")
    p.confidence = 0.6
    assert not p.is_confident


# --- нормализация единиц ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("г/л", "g/L"),
        ("ммоль/л", "mmol/L"),
        ("мкмоль/л", "umol/L"),
        ("МЕ/л", "[IU]/L"),
        ("10*9/л", "10*9/L"),
        ("10^12/л", "10*12/L"),
        ("мм/час", "mm/h"),
        ("%", "%"),
        ("  Г/Л  ", "g/L"),
        (None, None),
    ],
)
def test_normalize_unit(raw, expected):
    assert normalize_unit(raw) == expected


def test_unknown_unit_is_preserved_not_dropped():
    assert normalize_unit("попугаев/л") == "попугаев/л"


# --- пересчёт значений ---


def test_same_unit_needs_no_conversion():
    c = convert(5.0, "ммоль/л", "ммоль/л")
    assert c.value == 5.0
    assert not c.converted
    assert c.comparable


def test_scale_conversion_is_applied():
    c = convert(140.0, "г/л", "г/дл")
    assert c.value == pytest.approx(14.0)
    assert c.converted


def test_molar_conversion_uses_biomarker_table():
    """Глюкоза 90 мг/дл ≈ 5.0 ммоль/л."""
    c = convert(90.0, "мг/дл", "ммоль/л", biomarker="glucose")
    assert c.value == pytest.approx(4.995, abs=0.01)
    assert c.converted


def test_molar_conversion_without_biomarker_is_refused_not_guessed():
    """Без вещества коэффициент масса→моли неизвестен. Гадать нельзя."""
    c = convert(90.0, "мг/дл", "ммоль/л")
    assert c.value == 90.0
    assert not c.converted
    assert not c.comparable
    assert "нет коэффициента" in c.note


def test_unknown_conversion_marks_incomparable_and_keeps_value():
    c = convert(10.0, "попугаев/л", "г/л")
    assert c.value == 10.0
    assert not c.comparable


def test_numerically_equal_units_are_comparable():
    assert convert(45.0, "нг/мл", "мкг/л").value == pytest.approx(45.0)
    assert convert(4.5, "10*9/л", "10*3/мкл").value == pytest.approx(4.5)
