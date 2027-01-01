"""Synthetic Standard requests. No account, prompts or live price lookups."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from daily_summary import summarize_day
from usage_math import claude_value
import widget
from test_usage_polling import claude_usage_line

NOW = datetime(2026, 12, 31, 16, tzinfo=timezone.utc).astimezone()


@pytest.mark.parametrize("model, rates", [
    ("claude-opus-5-6", (4, 20, 5, 0.20)),
    ("claude-opus-5-5", (4, 20, 5, 0.20)),
    ("CLAUDE-OPUS-4-6-20261001", (5, 25, 6.25, 0.50)),
    ("claude-opus-4-1", (15, 75, 18.75, 1.50)),
    ("claude-sonnet-5.6", (2, 10, 2.50, 0.10)),
    ("claude-sonnet-5", (2, 10, 2.50, 0.20)),
    ("claude-sonnet-4-6", (3, 15, 3.75, 0.30)),
    ("claude-haiku-4-5", (1, 5, 1.25, 0.10)),
    ("claude-fable-5-2", (8, 40, 10, 0.20)),
])
def test_versioned_rates(model, rates):
    for index, expected in enumerate(rates):
        usage = [0, 0, 0, 0]
        usage[index] = 1_000_000
        assert claude_value(model, *usage)[1] == pytest.approx(expected)


def test_prompt_threshold_includes_cache_without_output():
    model = "claude-haiku-5-5"
    assert claude_value(model, 90000, 9000, 3000, 7000)[1] == pytest.approx(
        (90000 * 0.1 + 9000 * 0.5 + 3000 * 0.125 + 7000 * 0.01) / 1e6
    )
    assert claude_value(model, 90000, 9000, 3000, 7001)[1] == pytest.approx(
        (90000 * 0.5 + 9000 * 2.5 + 3000 * 0.625 + 7001 * 0.05) / 1e6
    )


def test_split_duration_and_daily_report_match():
    creation = {"ephemeral_1h_input_tokens": 600, "ephemeral_5m_input_tokens": 100}
    amount = (600 * 8 + 100 * 5 + 30 * 4 + 10 * 20 + 50 * 0.2) / 1e6
    assert claude_value("claude-opus-5-6", 30, 10, 700, 50, creation)[1] == pytest.approx(amount)
    row = json.loads(claude_usage_line(NOW, "m", "claude-opus-5-6", 30, 10, 700, 50))
    row["message"]["usage"]["cache_creation"] = creation
    report = summarize_day(NOW.date(), [[(NOW.date(), row)]])
    assert report["estimated_api_value_usd"] == pytest.approx(amount)
    assert report["actual_billed_usd"] is None
    creation["ephemeral_1h_input_tokens"] = 701
    report = summarize_day(NOW.date(), [[(NOW.date(), row)]])
    assert report["estimated_api_value_usd"] is None


@pytest.mark.parametrize("model", [None, "fictional-sonnet", "claude-other", "claude-opus-99", "claude-sonnet-5-6-beta"])
def test_do_not_guess_a_rate(model):
    assert claude_value(model, 10, 3, 2, 1)[1] is None


def test_unknown_is_distinct_from_zero_across_restarts(tmp_path):
    source = tmp_path / "sample" / "fictional"
    source.mkdir(parents=True)
    log = source / "messages.jsonl"
    known = claude_usage_line(NOW, "1", "claude-opus-5-6", 1000, 200, 100, 4000)
    other = claude_usage_line(NOW, "2", "claude-future", 600, 50, 0, 0)
    log.write_text(known + "\n" + other + "\n", encoding="utf-8")
    for _ in range(2):
        reader = widget.UsageCollector(
            claude_projects=source.parent, codex_sessions=tmp_path / "empty",
            cache_path=tmp_path / "data.sqlite3", ratelimit_cache_path=tmp_path / "none.json",
        )
        report = reader.collect(now=NOW)["claude"]
        assert report["today"]["tokens"] == 5950
        assert report["today"]["cost"] == pytest.approx(0.0093)
        assert widget.api_value_label(report["today"]) == "Partial"
        assert report["week_unpriced_tokens"] == 650
        assert report["daily"][-1]["unpriced_tokens"] == 650
        assert report["burn"]["unpriced_tokens"] == 650
        assert report["totals"]["unpriced_tokens"] == 650
        assert report["by_model"]["other"]["unpriced_tokens"] == 650
    assert widget.api_value_label({"unpriced_tokens": 77, "tokens": 77}) == "No rate"


def test_calendar_week_uses_only_the_seven_displayed_dates():
    rows = {(NOW.date() - timedelta(days=i)).isoformat(): {"cost": 2, "tokens": 3}
            for i in range(-1, 8)}
    claude = {"by_day": rows, "totals": {}, "found": True,
              "windows": {"claude_5h_tokens": 0, "claude_week_tokens": 0}}
    codex = {"by_day": rows, "totals": {}, "found": True}
    result = widget.build_view(claude, codex, now=NOW, claude_plan={})
    assert result["codex"]["week_tokens"] == 21
    assert result["claude"]["week_cost"] == result["codex"]["week_cost"] == 14
