"""Synthetic workloads only. No account reads, live probes or GUI windows."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import widget
from codex_limits import empty_limits, record_limit, valid_limits
from daily_summary import summarize_day
from usage_math import codex_sample

NOW = datetime(2026, 12, 30, 10, 0, tzinfo=timezone.utc)


def event(n, usage=None, **limits):
    payload = {"type": "token_count", "rate_limits": limits}
    if usage is not None:
        payload["info"] = {"total_token_usage": usage}
    return {"type": "event_msg", "timestamp": (NOW + timedelta(seconds=n)).isoformat(),
            "payload": payload}


def claude(mid, amount):
    return {"timestamp": NOW.isoformat(), "message": {
        "id": mid, "model": "claude-opus-5-6",
        "usage": {"input_tokens": amount, "output_tokens": 1},
    }}


def dump(*entries):
    return b"".join((json.dumps(obj) + "\n").encode() for obj in entries)


def collector(root, cache=None):
    return widget.UsageCollector(root / "messages", root, cache, root / "no-plan")


def test_reader_yields_before_reading_a_second_message():
    stream = io.BytesIO(dump(claude("first", 9), claude("next", 11)))
    stats = {"bytes_read": 0, "lines_scanned": 0, "lines_json_parsed": 0, "malformed_lines": 0}
    rows = widget._iter_records_from_fh(stream, 0, (b'"usage"',), stats)
    assert next(rows)["message"]["id"] == "first"
    assert stream.tell() == stats["bytes_read"] == len(dump(claude("first", 9)))
    assert stats["lines_scanned"] == 1
    assert [row["message"]["id"] for row in rows] == ["next"]


def test_resume_before_keyword_and_retry_after_restart(tmp_path):
    path = tmp_path / "rollout-test.jsonl"
    cache = tmp_path / "cache.sqlite3"
    prefix = dump(event(0, {"input_tokens": 10, "output_tokens": 2}))
    second = dump(event(1, {"input_tokens": 21, "output_tokens": 3}))
    cut = second.index(b"token_count") + 4
    path.write_bytes(prefix + second[:cut])
    first = collector(tmp_path, cache)
    assert first.scan_codex(NOW)["totals"]["tokens"] == 12
    assert first._codex_files[str(path)]["offset"] == len(prefix)
    with path.open("ab") as stream:
        stream.write(second[cut:])
    again = collector(tmp_path, cache)
    assert again.scan_codex(NOW)["totals"]["tokens"] == 24
    assert again.last_stats["cache_loaded"]
    assert again.last_stats["files_incremental"] == 1
    assert again.scan_codex(NOW)["totals"]["tokens"] == 24
    assert again.last_stats["bytes_read"] == 0


def test_malformed_messages_do_not_hide_later_records(tmp_path, monkeypatch):
    messages = tmp_path / "messages"
    messages.mkdir()
    bad = b'{"usage":' + b"[" * 3000 + b"1" + b"]" * 3000 + b"}\n"
    path = messages / "one.jsonl"
    path.write_bytes(bad + dump(claude("long", 10**400), claude("negative", -5), claude("ok", 8)))
    got = collector(tmp_path).scan_claude(NOW)
    assert got["totals"]["input"] == 8
    assert got["totals"]["output"] == 3
    monkeypatch.setattr(widget, "CLAUDE_PROJECTS", messages)
    assert widget.claude_window_tokens(5, now=NOW) == 11


def test_failed_stream_does_not_claim_ids_from_a_later_file(tmp_path, monkeypatch):
    root = tmp_path / "messages"
    root.mkdir()
    (root / "a.jsonl").write_bytes(dump(claude("a", 1), claude("b", 2)))
    (root / "b.jsonl").write_bytes(dump(claude("a", 10), claude("b", 20)))
    monkeypatch.setattr(widget, "CLAUDE_PROJECTS", root)
    original = widget._iter_records_from_fh

    def fail_one(stream, *args):
        records = original(stream, *args)
        yield next(records)
        if str(stream.name).endswith("a.jsonl"):
            raise OSError("busy")
        yield from records

    monkeypatch.setattr(widget, "_iter_records_from_fh", fail_one)
    assert widget.claude_window_tokens(5, NOW) == 32


@pytest.mark.parametrize("cache_name", ["summary.json", "summary.sqlite3"])
def test_independent_peaks_across_files_append_restart_and_remove(tmp_path, cache_name):
    cache = tmp_path / cache_name
    older = tmp_path / "rollout-z.jsonl"
    newer = tmp_path / "rollout-a.jsonl"
    older.write_bytes(dump(
        event(0, primary={"resets_at": 99, "used_percent": 99}),
        event(1, primary={"resets_at": 100, "used_percent": 72},
              secondary={"resets_at": 200, "used_percent": 7}),
    ))
    newer.write_bytes(dump(
        event(2, primary={"resets_at": "100", "used_percent": 42},
              secondary={"resets_at": 200, "used_percent": 45}),
        event(3, primary={"resets_at": 100, "used_percent": "NaN"}, plan_type="example"),
    ))
    expected = {"primary": {"resets_at": 100, "used_percent": 72},
                "secondary": {"resets_at": 200, "used_percent": 45}, "plan_type": "example"}
    result = collector(tmp_path, cache).scan_codex(NOW)
    assert result["rate_limits"] == expected
    assert result["totals"]["sessions"] == 0
    reader = collector(tmp_path, cache)
    assert reader.scan_codex(NOW) == result
    assert reader.last_stats["bytes_read"] == 0
    older.unlink()
    expected["primary"]["used_percent"] = 42
    assert reader.scan_codex(NOW)["rate_limits"] == expected
    with newer.open("ab") as out:
        out.write(dump(event(4, primary={"resets_at": 300, "used_percent": 1})))
    assert reader.scan_codex(NOW)["rate_limits"]["primary"] == {"resets_at": 300, "used_percent": 1}
    assert reader.last_stats["files_incremental"] == 1
    assert collector(tmp_path, cache).scan_codex(NOW) == reader.scan_codex(NOW)


@pytest.mark.parametrize("percent", [None, -1, 101, True, "NaN", "inf", {}, []])
def test_invalid_percent_with_unknown_reset_cannot_look_full(percent):
    got, at = widget.merge_codex_rate_limits([
        (NOW, {"primary": {"used_percent": 93}}),
        (NOW + timedelta(seconds=1), {"primary": {"resets_at": False, "used_percent": percent}}),
    ])
    assert at == NOW + timedelta(seconds=1)
    assert got["primary"] == {}


def test_compact_limit_summary_retains_one_peak_per_window_and_rejects_damage():
    limits = empty_limits()
    for i in range(500):
        record_limit(limits, i, {"primary": {"used_percent": i % 98, "resets_at": 9000}})
    assert limits["peaks"] == {"primary:9000": 97}
    assert set(limits["latest"]) == {"plan", "primary"}
    assert valid_limits(limits)
    assert not valid_limits({"latest": {"plan": [10**400, {}]}, "peaks": {}})
    del limits["latest"]["plan"]
    assert not valid_limits(limits)


@pytest.mark.parametrize("invalid", [
    {}, {"input_tokens": 5}, {"input_tokens": 5, "total_tokens": 7}, {"total_tokens": 4},
    {"input_tokens": 3, "output_tokens": 2, "cached_input_tokens": 4},
    {"input_tokens": 3, "output_tokens": 2, "reasoning_output_tokens": 3},
    {"input_tokens": 3, "output_tokens": -1}, {"input_tokens": 3, "output_tokens": True},
])
def test_incomplete_counters_do_not_reset_totals_in_either_report(tmp_path, invalid):
    assert codex_sample(invalid) is None
    items = [event(0, {"input_tokens": 30, "total_tokens": 30}),
             event(1, invalid, primary={"used_percent": 15}),
             event(2, {"input_tokens": 50, "output_tokens": 5}),
             event(3, {"input_tokens": 2, "output_tokens": 1})]
    (tmp_path / "rollout-test.jsonl").write_bytes(dump(*items))
    data = collector(tmp_path).scan_codex(NOW)
    assert data["totals"]["tokens"] == 58
    assert data["rate_limits"]["primary"]["used_percent"] == 15
    result = summarize_day(NOW.date(), [[(NOW.date(), item) for item in items]])
    assert result["total_tokens"] == 58
    assert result["invalid_rows_in_files"] == 1


def test_partial_plan_read_retries_even_when_stat_is_unchanged(tmp_path, monkeypatch):
    cache = tmp_path / "no-plan"
    cache.write_text('{"anthropic-ratelimit-unified-5h-utilization": "0.25", "other": 1}')
    source = collector(tmp_path)
    original = Path.read_text
    reads = []

    def intermittent(path, *args, **kwargs):
        if path == cache:
            reads.append(path)
            if len(reads) == 1:
                return '{"unfinished":'
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", intermittent)
    assert source.collect(NOW)["windows"]["claude_plan"] == {}
    for _ in range(2):
        assert source.collect(NOW)["windows"]["claude_plan"] == {"5h-utilization": "0.25"}
    assert len(reads) == 2
