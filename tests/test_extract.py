"""Тесты сверки двух прогонов. Без обращений к модели — чистая логика."""

import pytest

from medai.labs.extract import (
    REASON_SINGLE_PASS,
    REASON_VALUE_MISMATCH,
    ExtractedRow,
    normalize_name,
    parse_number,
    reconcile,
)


def row(name: str, value: str, unit: str | None = None, **kw) -> ExtractedRow:
    return ExtractedRow(name_raw=name, value_raw=value, unit_raw=unit, **kw)


# --- разбор чисел с русских бланков ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5,00", 5.0),          # десятичная запятая
        ("140", 140.0),
        ("0,90", 0.9),
        ("<0,5", 0.5),          # знак сравнения отбрасывается
        ("> 1000", 1000.0),
        ("1 250", 1250.0),      # пробел как разделитель разрядов
        ("не обнаружено", None),  # качественный результат
        ("отрицательно", None),
        (None, None),
        ("", None),
    ],
)
def test_parse_number(raw, expected):
    assert parse_number(raw) == expected


def test_qualitative_result_goes_to_text_not_flagged_as_error():
    r = row("HBsAg", "не обнаружено").finalize()
    assert r.value is None
    assert r.value_text == "не обнаружено"
    assert not r.needs_review


# --- сопоставление строк между прогонами ---


def test_identical_passes_produce_no_flags():
    a = [row("Гемоглобин", "140", "г/л"), row("Тромбоциты", "170", "10*9/л")]
    b = [row("Гемоглобин", "140", "г/л"), row("Тромбоциты", "170", "10*9/л")]
    merged = reconcile(a, b)
    assert len(merged) == 2
    assert all(not r.needs_review for r in merged)


def test_value_disagreement_is_flagged():
    merged = reconcile([row("Гемоглобин", "140")], [row("Гемоглобин", "148")])
    assert len(merged) == 1
    assert merged[0].needs_review
    assert REASON_VALUE_MISMATCH in merged[0].review_reason


def test_decimal_separator_difference_is_not_a_disagreement():
    """"5,00" и "5.0" — одно и то же число, а не расхождение."""
    merged = reconcile([row("Эритроциты", "5,00")], [row("Эритроциты", "5.0")])
    assert not merged[0].needs_review


def test_row_missing_from_one_pass_is_flagged():
    a = [row("Гемоглобин", "140"), row("Ферритин", "45")]
    b = [row("Гемоглобин", "140")]
    merged = reconcile(a, b)
    ferritin = next(r for r in merged if "Ферритин" in r.name_raw)
    assert ferritin.needs_review
    assert REASON_SINGLE_PASS in ferritin.review_reason
    assert ferritin.seen_in_passes == 1


def test_abbreviation_variants_are_matched_not_duplicated():
    """Регрессия: прогоны по-разному сокращают название одной строки.

    Точное сравнение имён задваивало такую строку и помечало обе копии
    как «найдена только в одном прогоне».
    """
    a = [row("Относит.ширина распредел.тромбоцитов по объему (PDW)", "15,0", "%")]
    b = [row("Относ.ширина распредел.тромбоцитов по объему (PDW)", "15,0", "%")]
    merged = reconcile(a, b)
    assert len(merged) == 1
    assert not merged[0].needs_review
    assert merged[0].seen_in_passes == 2


def test_similar_names_with_different_values_stay_separate():
    """Похожие имена склеивать нельзя: у «Нейтрофилы» и «Нейтрофилы %» разные значения."""
    a = [row("Нейтрофилы", "2,00", "10*9/л"), row("Нейтрофилы %", "50,00", "%")]
    b = [row("Нейтрофилы", "2,00", "10*9/л"), row("Нейтрофилы %", "50,00", "%")]
    merged = reconcile(a, b)
    assert len(merged) == 2
    assert all(not r.needs_review for r in merged)


def test_unit_disagreement_is_flagged():
    merged = reconcile([row("Глюкоза", "4,7", "ммоль/л")], [row("Глюкоза", "4,7", "мг/дл")])
    assert merged[0].needs_review
    assert "единиц" in merged[0].review_reason


def test_reference_range_is_filled_from_the_other_pass():
    """Если один прогон не увидел графический референс — берём из второго."""
    a = [row("Глюкоза", "4,7", "ммоль/л")]
    b = [ExtractedRow(
        name_raw="Глюкоза", value_raw="4,7", unit_raw="ммоль/л",
        ref_low_raw="4,39", ref_high_raw="5,93",
    )]
    merged = reconcile(a, b)
    assert merged[0].ref_low == pytest.approx(4.39)
    assert merged[0].ref_high == pytest.approx(5.93)
    assert not merged[0].needs_review


def test_abnormal_flag_survives_if_either_pass_saw_it():
    a = [row("Креатинин", "100,9", "мкмоль/л", abnormal=False)]
    b = [row("Креатинин", "100,9", "мкмоль/л", abnormal=True)]
    assert reconcile(a, b)[0].abnormal is True


def test_longer_pass_defines_row_order():
    a = [row("Гемоглобин", "140")]
    b = [row("Гемоглобин", "140"), row("СОЭ", "5"), row("Ферритин", "45")]
    merged = reconcile(a, b)
    assert len(merged) == 3


def test_normalize_name_is_case_and_space_insensitive():
    assert normalize_name("  Гемоглобин  ") == normalize_name("гемоглобин")
    assert normalize_name("Нейтрофилы %") == normalize_name("нейтрофилы %")
