"""Synthetic counters only. Never inspect an account or make a request."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import daily_summary
import widget
from usage_math import codex_estimated_cost, codex_price_for_model

NOW = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)


def turn(model):
    return {"type": "turn_context", "payload": {"model": model}}


def counter(inp, out, cached):
    return {"type": "event_msg", "timestamp": NOW.isoformat(), "payload": {
        "type": "token_count",
        "info": {"total_token_usage": {
            "input_tokens": inp, "output_tokens": out,
            "cached_input_tokens": cached, "total_tokens": inp + out,
        }},
    }}


def view(root, rows):
    sessions = root / "sessions"
    sessions.mkdir()
    batch = "".join(json.dumps(rec) + "\n" for rec in rows)
    (sessions / "rollout-fiction.jsonl").write_text(batch, encoding="utf-8")
    c = widget.UsageCollector(root / "no-claude", sessions, None, root / "no-plan.json")
    return c.collect(now=NOW)["codex"]


def report(rows):
    day = NOW.astimezone().date()
    return daily_summary.summarize_day(day, [[(day, value) for value in rows]])


@pytest.mark.parametrize("model,short,long", [
    ("gpt-6.3-astra", (8, .40, 40), (16, .80, 60)),
    ("gpt-6.2-astra", (8, .40, 40), (16, .80, 60)),
    ("gpt-6.2-sol", (2, .10, 10), (4, .20, 15)),
    ("gpt-6.1-terra", (1, .05, 5), (2, .1, 7.5)),
    ("gpt-6-luna", (.10, .01, .50), (.20, .02, .75)),
])
def test_standard_rates_apply_to_the_whole_counter_delta(model, short, long):
    label, price = codex_price_for_model(model.upper())
    assert label == model and price
    for inp, rates in [(272_000, short), (272_001, long)]:
        cached = 222_000
        expected = ((inp - cached) * rates[0] + cached * rates[1] + 50 * rates[2]) / 1e6
        value = codex_estimated_cost({"input": inp, "output": 50, "cached": cached}, price)
        assert value == pytest.approx(expected)
        daily = report([turn(model), counter(inp, 50, cached)])
        assert daily["estimated_api_value_usd"] == pytest.approx(expected)
        assert daily["actual_billed_usd"] is None


def test_rate_only_notifications_do_not_reset_a_long_session(tmp_path):
    rows = [
        turn("gpt-6.3-astra"), counter(272000, 100, 260000),
        {"type": "event_msg", "timestamp": NOW.isoformat(),
         "payload": {"type": "token_count", "info": None, "rate_limits": {
             "primary": {"used_percent": 18, "resets_at": 1900000000},
         }}},
        counter(273000, 120, 260000),
    ]
    codex = view(tmp_path, rows)
    assert codex["today"]["input"] == 273000
    assert codex["today"]["cost"] == pytest.approx((13000 * 8 + 260000 * .4 + 120 * 40) / 1e6)
    assert codex["today"]["unpriced_tokens"] == 0
    assert codex["by_model"]["gpt-6.3-astra"]["messages"] == 2
    assert codex["rate_limits"]["primary"]["used_percent"] == 18
    assert report(rows)["invalid_rows_in_files"] == 0
    assert report(rows)["estimated_api_value_usd"] == pytest.approx(codex["today"]["cost"])


def test_unknown_rates_are_distinct_from_a_zero_balance(tmp_path):
    rows = [turn("gpt-6.3-astra-example"), counter(200, 30, 100)]
    missing = view(tmp_path, rows)
    assert missing["today"]["tokens"] == 230
    assert missing["today"]["unpriced_tokens"] == 230
    assert missing["daily"][-1]["unpriced_tokens"] == 230
    assert missing["week_unpriced_tokens"] == 230
    assert widget.codex_value_label(missing["today"]) == "No rate"
    assert report(rows)["estimated_api_value_usd"] is None
    assert widget.codex_value_label({}) == "$0.00"


def test_mixed_pricing_keeps_the_known_subtotal_and_the_full_count(tmp_path):
    rows = [
        turn("gpt-6.3-astra"), counter(5000, 250, 1000),
        turn("unknown-model"), counter(6000, 500, 1200),
    ]
    result = view(tmp_path, rows)
    assert result["today"]["tokens"] == 6500
    assert result["totals"]["unpriced_tokens"] == 1250
    assert result["today"]["cost"] == pytest.approx(.0424)
    assert widget.codex_value_label(result["today"]) == "Partial"
    assert widget.codex_value_label(result["by_model"]["unknown-model"]) == "No rate"
    assert widget.codex_value_label(result["by_model"]["gpt-6.3-astra"]) == "$0.04"
    assert report(rows)["actual_billed_usd"] is None
