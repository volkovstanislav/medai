"""Проверка движка RCV на реальных значениях CVI из базы EFLM."""

import math

import pytest

from medai.analytics.rcv import (
    Verdict,
    assess_change,
    compute_rcv,
    index_of_individuality,
    personal_baseline,
)

# CVI из https://biologicalvariation.eu (медианы мета-анализа, снимок 19.07.2026)
CVI_CREATININE = 4.39
CVI_GLUCOSE = 4.67
CVI_FERRITIN = 12.87
CVI_CRP = 34.68


def test_low_variability_marker_uses_symmetric_formula():
    b = compute_rcv(CVI_CREATININE)
    assert b.symmetric
    # √2 × 1.96 × √(2.195² + 4.39²) ≈ 13.6%
    assert b.rise_pct == pytest.approx(13.6, abs=0.3)
    assert b.fall_pct == pytest.approx(-13.6, abs=0.3)


def test_high_variability_marker_switches_to_lognormal_and_is_asymmetric():
    b = compute_rcv(CVI_CRP)
    assert not b.symmetric
    # Падение не может быть меньше -100%, симметричная формула это нарушала бы.
    assert b.fall_pct > -100.0
    assert b.rise_pct > abs(b.fall_pct)


def test_ferritin_drop_that_looks_alarming_is_actually_noise():
    """80 → 65 это -19%, при RCV ферритина около 40% — шум, не падение."""
    a = assess_change(previous=80.0, current=65.0, cvi=CVI_FERRITIN)
    assert a.verdict is Verdict.NOISE
    assert a.change_pct == pytest.approx(-18.75, abs=0.01)


def test_ferritin_real_collapse_is_flagged():
    a = assess_change(previous=80.0, current=30.0, cvi=CVI_FERRITIN)
    assert a.verdict is Verdict.FALL
    assert a.is_significant


def test_small_creatinine_shift_is_significant_because_marker_is_stable():
    """Тот же -19% на креатинине — уже сигнал: у него узкий RCV."""
    a = assess_change(previous=100.0, current=81.0, cvi=CVI_CREATININE)
    assert a.verdict is Verdict.FALL


def test_glucose_rise_within_noise():
    a = assess_change(previous=5.0, current=5.4, cvi=CVI_GLUCOSE)
    assert a.verdict is Verdict.NOISE


def test_missing_cvi_returns_unknown_not_a_guess():
    a = assess_change(previous=10.0, current=20.0, cvi=None)
    assert a.verdict is Verdict.UNKNOWN
    assert a.bounds is None
    assert a.change_pct == pytest.approx(100.0)


def test_no_previous_measurement_returns_unknown():
    a = assess_change(previous=None, current=42.0, cvi=CVI_FERRITIN)
    assert a.verdict is Verdict.UNKNOWN


def test_lab_supplied_cva_narrows_the_threshold():
    """Лаборатория с хорошим CVA даёт более чувствительный порог."""
    default = compute_rcv(CVI_FERRITIN)
    precise = compute_rcv(CVI_FERRITIN, cva=1.0)
    assert precise.rise_pct < default.rise_pct


def test_index_of_individuality():
    # Низкий II означает, что популяционный референс для человека мало что говорит.
    assert index_of_individuality(cvi=4.0, cvg=20.0) == pytest.approx(0.2)


def test_personal_baseline_is_median_not_mean():
    # Выброс 500 не должен утащить базовую линию.
    assert personal_baseline([40.0, 45.0, 50.0, 500.0]) == pytest.approx(47.5)
    assert personal_baseline([10.0, 20.0, 30.0]) == pytest.approx(20.0)
    assert personal_baseline([]) is None


def test_rcv_rejects_invalid_cvi():
    with pytest.raises(ValueError):
        compute_rcv(0.0)


def test_lognormal_bounds_are_mathematically_consistent():
    """Проверяем саму логнормальную арифметику независимо от реализации."""
    cvi = 20.0
    b = compute_rcv(cvi, cva=10.0)
    cv_total = math.hypot(10.0, 20.0) / 100.0
    sigma = math.sqrt(math.log(1 + cv_total**2))
    expected_rise = (math.exp(math.sqrt(2) * 1.96 * sigma) - 1) * 100
    assert b.rise_pct == pytest.approx(expected_rise, rel=1e-9)
