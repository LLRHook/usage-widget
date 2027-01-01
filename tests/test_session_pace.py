"""The Windows and macOS dashboards use each window's own remaining points."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pace import measured_percent, reset_label, session_pace


@pytest.mark.parametrize("value", [None, True, "bad", -0.01, 100.01, float("nan"), float("inf")])
def test_invalid_values_stay_unknown(value):
    assert measured_percent(value) is None
    assert session_pace(value, 30) is None


def test_fraction_and_measured_zero():
    assert measured_percent("0.25", fraction=True) == 25
    assert measured_percent(1.1, fraction=True) is None
    assert measured_percent(0) == 0
    assert session_pace(0, 3600).points == 100
    assert session_pace(100, 1200).label == "0"
    assert session_pace(99.9, 7 * 86400).label == "<0.01"


@pytest.mark.parametrize("minutes", [0, -1, 1441, 1.2, True])
def test_invalid_duration(minutes):
    assert session_pace(42, 1000, minutes) is None


def test_one_hour_or_first_reset():
    assert session_pace(62.5, 9000).points == 15
    assert session_pace(60, 360000).points == pytest.approx(0.4)
    assert session_pace(62.5, 9000, 45).points == 11.25
    for seconds in (1, 300, 3600):
        plan = session_pace(57.5, seconds)
        assert plan.reaches_reset
        assert plan.points == 42.5 and plan.seconds == seconds
    assert not session_pace(57.5, 3601).reaches_reset


def test_stale_and_missing_resets_show_no_target():
    for value in (None, 0, -2, "invalid", float("inf"), False):
        assert reset_label(value, 1000, 30) == ""
    assert reset_label(1000, 1000, 30) == "reset due"
    assert reset_label("1001", 1000, 30) == "resets in <1m  ·  to reset 70.0 pts"
    assert reset_label(10000, 1000, 62.5) == "resets in 2h 30m  ·  next hour 15.0 pts"
    assert reset_label(361000, 1000, 60) == "resets in 4d 4h  ·  next hour 0.40 pts"


def test_tray_distinguishes_unknown_measurement_from_unused():
    import tray

    class Sample:
        def collect(self):
            return {"windows": {}, "codex": {"rate_limits": {
                "primary": {"resets_at": 1200},
                "secondary": {"used_percent": 0},
            }}}

    stats = tray.Stats(collector=Sample(), probe_fn=lambda: {})
    report = stats.refresh()
    assert report["codex_5h"]["left"] is None
    assert report["codex_7d"]["left"] == 100
