"""
Offline synthetic regression tests for LLRHook/usage-widget.

All tests run exclusively against temporary synthetic JSONL fixtures (never
reading real ~/.claude, ~/.codex, credentials, or network) and never launch
an interactive GUI window or system tray icon.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import widget  # noqa: E402


# ---------- Helpers ----------

class _CountingFile:
    def __init__(self, fh, counts: dict):
        self._fh = fh
        self._counts = counts

    def read(self, n=-1):
        data = self._fh.read(n)
        self._counts["bytes_read"] += len(data) if isinstance(data, (bytes, bytearray)) else len(data.encode("utf-8", errors="replace"))
        return data

    def readline(self, n=-1):
        data = self._fh.readline(n)
        self._counts["bytes_read"] += len(data) if isinstance(data, (bytes, bytearray)) else len(data.encode("utf-8", errors="replace"))
        return data

    def __iter__(self):
        return self

    def __next__(self):
        line = next(self._fh)
        self._counts["bytes_read"] += len(line) if isinstance(line, (bytes, bytearray)) else len(line.encode("utf-8", errors="replace"))
        return line

    def __enter__(self):
        self._fh.__enter__()
        return self

    def __exit__(self, *args):
        return self._fh.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._fh, name)


@contextmanager
def track_io(roots: tuple[Path, ...]):
    """Count opens and bytes read strictly under `roots`, plus json.loads calls."""
    counts = {"files_opened": 0, "bytes_read": 0, "json_loads": 0}
    orig_open = builtins.open
    orig_io_open = io.open
    orig_loads = json.loads
    root_strs = tuple(str(r.resolve()).lower() for r in roots)

    def _under_roots(file) -> bool:
        try:
            s = str(Path(file).resolve()).lower()
            return any(s.startswith(rs) for rs in root_strs)
        except Exception:
            return False

    def wrapped_open(file, *args, **kwargs):
        fh = orig_io_open(file, *args, **kwargs)
        if not isinstance(fh, _CountingFile) and _under_roots(file):
            counts["files_opened"] += 1
            return _CountingFile(fh, counts)
        return fh

    def wrapped_loads(s, *args, **kwargs):
        counts["json_loads"] += 1
        return orig_loads(s, *args, **kwargs)

    builtins.open = wrapped_open
    io.open = wrapped_open
    json.loads = wrapped_loads
    try:
        yield counts
    finally:
        builtins.open = orig_open
        io.open = orig_io_open
        json.loads = orig_loads


def claude_usage_line(
    ts: datetime,
    msg_id: str,
    model: str = "claude-sonnet-4-6",
    inp: int = 1000,
    out: int = 200,
    cw: int = 100,
    cr: int = 4000,
    session_id: str = "sess-1",
    tools: list[str] | None = None,
) -> str:
    content = [{"type": "text", "text": "hello"}]
    for t in (tools or []):
        content.append({"type": "tool_use", "name": t, "input": {}})
    return json.dumps({
        "type": "assistant",
        "timestamp": ts.isoformat(),
        "sessionId": session_id,
        "message": {
            "id": msg_id,
            "model": model,
            "content": content,
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_creation_input_tokens": cw,
                "cache_read_input_tokens": cr,
            },
        },
    })


def codex_turn_line(ts: datetime, model: str = "gpt-5.4") -> str:
    return json.dumps({
        "type": "turn_context",
        "timestamp": ts.isoformat(),
        "payload": {"model": model},
    })


def codex_token_line(
    ts: datetime,
    inp: int,
    out: int,
    rea: int = 50,
    cac: int = 500,
    p_used: float = 20.0,
    s_used: float = 35.0,
    p_reset: int = 1900000000,
    s_reset: int = 1900500000,
    plan: str = "pro",
) -> str:
    return json.dumps({
        "type": "event_msg",
        "timestamp": ts.isoformat(),
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {
                    "input_tokens": inp,
                    "output_tokens": out,
                    "reasoning_output_tokens": rea,
                    "cached_input_tokens": cac,
                    "total_tokens": inp + out,
                }
            },
            "rate_limits": {
                "plan_type": plan,
                "primary": {"used_percent": p_used, "resets_at": p_reset},
                "secondary": {"used_percent": s_used, "resets_at": s_reset},
            },
        },
    })


def normalize_view(view: dict) -> dict:
    def _clean(v):
        if isinstance(v, float):
            return round(v, 6)
        if isinstance(v, dict):
            return {k: _clean(val) for k, val in v.items() if k != "generated_at"}
        if isinstance(v, list):
            return [_clean(x) for x in v]
        return v
    return _clean(view)


def make_fixture_tree(tmp_path: Path, now: datetime) -> dict:
    claude_dir = tmp_path / "claude" / "projects"
    codex_dir = tmp_path / "codex" / "sessions"
    rl_cache = tmp_path / "claude_ratelimits.json"
    cache_file = tmp_path / "collector_cache.json"

    p1 = claude_dir / "C--Users-Synth-proj-alpha"
    p2 = claude_dir / "C--Users-Synth-proj-beta"
    p1.mkdir(parents=True)
    p2.mkdir(parents=True)

    f_c1 = p1 / "s1.jsonl"
    f_c2 = p2 / "s2.jsonl"
    # Include noise lines, streaming duplicate msg_id, and recent + older messages
    f_c1.write_text("\n".join([
        json.dumps({"type": "progress", "payload": "N" * 4000}),
        claude_usage_line(now - timedelta(minutes=15), "m1", "claude-opus-4-6", 1000, 300, 200, 5000, "s1", ["Read"]),
        # Streaming duplicate of m1: tool_use counts, usage is deduped
        claude_usage_line(now - timedelta(minutes=15), "m1", "claude-opus-4-6", 1000, 300, 200, 5000, "s1", ["Edit"]),
        claude_usage_line(now - timedelta(hours=3), "m2", "claude-sonnet-4-6", 500, 100, 0, 1000, "s1", ["Bash"]),
    ]) + "\n", encoding="utf-8")

    f_c2.write_text("\n".join([
        json.dumps({"type": "user", "message": {"content": "plain string content without usage"}}),
        claude_usage_line(now - timedelta(days=2), "m3", "claude-haiku-4-5", 2000, 400, 50, 1000, "s2", ["Grep"]),
        claude_usage_line(now - timedelta(days=10), "m4", "claude-sonnet-4-6", 800, 200, 0, 0, "s2", []),
    ]) + "\n", encoding="utf-8")

    d1 = codex_dir / "2026" / "12" / "31"
    d1.mkdir(parents=True)
    f_x1 = d1 / "rollout-001.jsonl"
    f_x2 = d1 / "rollout-002.jsonl"

    f_x1.write_text("\n".join([
        codex_turn_line(now - timedelta(hours=2), "gpt-5.4"),
        json.dumps({"type": "response_item", "payload": {"text": "Z" * 4000}}),
        codex_token_line(now - timedelta(hours=2), 1000, 200, 40, 400, p_used=18.0, s_used=30.0),
        codex_token_line(now - timedelta(hours=1), 2500, 500, 100, 1200, p_used=27.5, s_used=31.0),
    ]) + "\n", encoding="utf-8")

    f_x2.write_text("\n".join([
        codex_turn_line(now - timedelta(days=1), "gpt-5.2-codex"),
        codex_token_line(now - timedelta(days=1), 3000, 600, 120, 1500, p_used=40.0, s_used=25.0,
                         p_reset=1899900000, s_reset=1900500000),
    ]) + "\n", encoding="utf-8")

    rl_cache.write_text(json.dumps({
        "_fetched_at_unix": time.time(),
        "anthropic-ratelimit-unified-5h-utilization": "0.25",
        "anthropic-ratelimit-unified-7d-utilization": "0.40",
        "anthropic-ratelimit-unified-5h-reset": "1900000000",
        "anthropic-ratelimit-unified-7d-reset": "1900500000",
    }), encoding="utf-8")

    return {
        "claude_dir": claude_dir,
        "codex_dir": codex_dir,
        "rl_cache": rl_cache,
        "cache_file": cache_file,
        "f_c1": f_c1,
        "f_c2": f_c2,
        "f_x1": f_x1,
        "f_x2": f_x2,
    }


def fresh_reference_view(fx: dict, now: datetime) -> dict:
    """Compute a fresh, uncached reference view from byte 0 for parity checks."""
    ref = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=None,
        ratelimit_cache_path=fx["rl_cache"],
    )
    return normalize_view(ref.collect(now=now))


# ---------- 1. Idle polling & persistent cache tests ----------

def test_idle_polling_performs_zero_reads_and_zero_parses(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)
    roots = (fx["claude_dir"], fx["codex_dir"])

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=fx["cache_file"],
        ratelimit_cache_path=fx["rl_cache"],
    )

    with track_io(roots) as cold_io:
        v_cold = collector.collect(now=now)
    assert cold_io["files_opened"] == 4  # 2 Claude + 2 Codex (single pass each!)
    assert collector.last_stats["files_full_rescanned"] == 4
    assert collector.last_stats["cache_saved"] is True
    assert fx["cache_file"].exists()

    # 5 consecutive idle polls: 0 opens, 0 bytes read, 0 JSON parses of logs, 0 cache rewrites
    cache_mtime_before = fx["cache_file"].stat().st_mtime_ns
    with track_io(roots) as idle_io:
        for _ in range(5):
            v_idle = collector.collect(now=now)
            assert collector.last_stats["files_skipped_idle"] == 4
            assert collector.last_stats["files_incremental"] == 0
            assert collector.last_stats["files_full_rescanned"] == 0
            assert collector.last_stats["cache_saved"] is False
    assert idle_io["files_opened"] == 0
    assert idle_io["bytes_read"] == 0
    assert idle_io["json_loads"] == 0
    assert fx["cache_file"].stat().st_mtime_ns == cache_mtime_before
    assert normalize_view(v_idle) == normalize_view(v_cold)

    # Fresh collector loading persistent on-disk cache: 0 log file opens at idle!
    collector2 = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=fx["cache_file"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    with track_io(roots) as warm_io:
        v_warm = collector2.collect(now=now)
    assert warm_io["files_opened"] == 0
    assert warm_io["bytes_read"] == 0
    assert collector2.last_stats["cache_loaded"] is True
    assert normalize_view(v_warm) == normalize_view(v_cold)


def test_sliding_windows_and_heatmap_decay_accurately_while_idle(tmp_path: Path):
    t0 = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, t0)
    roots = (fx["claude_dir"], fx["codex_dir"])

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    v0 = collector.collect(now=t0)
    assert v0["claude"]["burn"]["tokens_last_60min"] == 6500  # m1 only
    assert v0["windows"]["claude_5h_tokens"] == 6500 + 1600  # m1 + m2
    assert v0["windows"]["claude_week_tokens"] == 6500 + 1600 + 3450  # m1 + m2 + m3

    # Advance clock by 4 hours without touching any file on disk
    t1 = t0 + timedelta(hours=4)
    with track_io(roots) as io_counts:
        v1 = collector.collect(now=t1)
    assert io_counts["files_opened"] == 0
    assert v1["claude"]["burn"]["tokens_last_60min"] == 0  # m1 aged out of 60m burn
    assert v1["windows"]["claude_5h_tokens"] == 6500  # m1 still in 5h; m2 aged out (7h old)
    assert v1["windows"]["claude_week_tokens"] == 6500 + 1600 + 3450
    assert normalize_view(v1) == fresh_reference_view(fx, t1)

    # Advance across midnight by 2 days with zero file reads -> heatmap shifts cleanly
    t2 = t0 + timedelta(days=2)
    with track_io(roots) as io_counts:
        v2 = collector.collect(now=t2)
    assert io_counts["files_opened"] == 0
    assert normalize_view(v2) == fresh_reference_view(fx, t2)


# ---------- 2. Incremental growth & partial trailing line tests ----------

def test_incremental_growth_reads_only_appended_delta_and_matches_full_scan(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)
    roots = (fx["claude_dir"], fx["codex_dir"])

    # Pad active files with large initial noise so full-file size >> delta size
    pad_line = json.dumps({"type": "progress", "payload": "P" * 8000}) + "\n"
    with fx["f_c1"].open("a", encoding="utf-8") as fh:
        fh.write(pad_line * 15)
    with fx["f_x1"].open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "response_item", "payload": {"t": "Q" * 8000}}) + "\n" * 15)

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=fx["cache_file"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    collector.collect(now=now)
    c1_size_before = fx["f_c1"].stat().st_size
    x1_size_before = fx["f_x1"].stat().st_size
    assert c1_size_before > 100_000

    # Append small new events to 1 Claude file + 1 Codex file (including duplicate msg_id + model switch)
    time.sleep(0.03)
    c_append = "\n".join([
        claude_usage_line(now - timedelta(minutes=5), "m1", "claude-opus-4-6", 9999, 999, 0, 0, "s1", ["Write"]),  # dupe of m1!
        claude_usage_line(now - timedelta(minutes=4), "m_new", "claude-haiku-4-5", 300, 100, 50, 200, "s1", ["Read"]),
    ]) + "\n"
    x_append = "\n".join([
        codex_turn_line(now - timedelta(minutes=3), "gpt-5.4-mini"),
        codex_token_line(now - timedelta(minutes=2), 4000, 900, 150, 2000, p_used=55.0, s_used=42.0),
    ]) + "\n"

    with fx["f_c1"].open("a", encoding="utf-8") as fh:
        fh.write(c_append)
    with fx["f_x1"].open("a", encoding="utf-8") as fh:
        fh.write(x_append)

    with track_io(roots) as growth_io:
        v_growth = collector.collect(now=now)

    assert growth_io["files_opened"] == 2
    assert collector.last_stats["files_incremental"] == 2
    assert collector.last_stats["files_skipped_idle"] == 2
    assert collector.last_stats["files_full_rescanned"] == 0
    # Must read far less than full files (only prefix/boundary verification + appended bytes)
    expected_upper_bound = len(c_append.encode()) + len(x_append.encode()) + 4096
    assert growth_io["bytes_read"] <= expected_upper_bound
    assert growth_io["bytes_read"] < (c1_size_before + x1_size_before) // 10

    assert normalize_view(v_growth) == fresh_reference_view(fx, now)


def test_partial_unterminated_trailing_line_resumes_cleanly(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)
    roots = (fx["claude_dir"], fx["codex_dir"])

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    v_before = collector.collect(now=now)

    # Simulate concurrent writer flushing only half of a JSONL line (no trailing newline)
    full_line = claude_usage_line(now - timedelta(minutes=1), "m_split", "claude-opus-4-6", 700, 300, 0, 0, "s1", ["Bash"])
    half1, half2 = full_line[:45], full_line[45:] + "\n"

    time.sleep(0.03)
    with fx["f_c1"].open("a", encoding="utf-8") as fh:
        fh.write(half1)

    v_mid = collector.collect(now=now)
    assert normalize_view(v_mid) == normalize_view(v_before)

    # Idle while still partial -> 0 opens (no spin-reading!)
    with track_io(roots) as idle_io:
        collector.collect(now=now)
    assert idle_io["files_opened"] == 0

    # Writer completes the line
    time.sleep(0.03)
    with fx["f_c1"].open("a", encoding="utf-8") as fh:
        fh.write(half2)

    v_after = collector.collect(now=now)
    assert v_after["claude"]["today"]["tokens"] == v_before["claude"]["today"]["tokens"] + 1000
    assert normalize_view(v_after) == fresh_reference_view(fx, now)


# ---------- 3. Truncation, rewrite, rotation, deletion, cross-file dedup ----------

def test_truncation_rewrite_rotation_and_deletion_recover_accurately(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=fx["cache_file"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    v0 = collector.collect(now=now)
    assert v0["claude"]["totals"]["messages"] == 4

    # 1) Truncate Claude file to fewer lines (size < offset)
    time.sleep(0.03)
    fx["f_c1"].write_text(
        claude_usage_line(now - timedelta(minutes=10), "m1", "claude-opus-4-6", 500, 100, 0, 0, "s1") + "\n",
        encoding="utf-8",
    )
    v_trunc = collector.collect(now=now)
    assert collector.last_stats["files_full_rescanned"] == 1
    assert normalize_view(v_trunc) == fresh_reference_view(fx, now)

    # 2) Truncate Codex file to empty (0 bytes)
    time.sleep(0.03)
    fx["f_x1"].write_text("", encoding="utf-8")
    v_empty = collector.collect(now=now)
    assert v_empty["codex"]["totals"]["sessions"] == 1
    assert normalize_view(v_empty) == fresh_reference_view(fx, now)

    # 3) Rotate/rewrite Claude file in-place to a LARGER size with completely different prefix
    time.sleep(0.03)
    fx["f_c1"].write_text("\n".join([
        claude_usage_line(now - timedelta(minutes=8), "m_rot1", "claude-haiku-4-5", 100, 50, 0, 0, "s_rot", ["Glob"]),
        claude_usage_line(now - timedelta(minutes=7), "m_rot2", "claude-haiku-4-5", 200, 50, 0, 0, "s_rot", ["Read"]),
        claude_usage_line(now - timedelta(minutes=6), "m_rot3", "claude-sonnet-4-6", 300, 50, 0, 0, "s_rot", ["Edit"]),
    ]) + "\n", encoding="utf-8")
    v_rot = collector.collect(now=now)
    assert collector.last_stats["files_full_rescanned"] == 1
    assert normalize_view(v_rot) == fresh_reference_view(fx, now)

    # 4) Delete a file -> disappears from totals and cache
    fx["f_c2"].unlink()
    v_del = collector.collect(now=now)
    assert collector.last_stats["files_removed"] == 1
    assert normalize_view(v_del) == fresh_reference_view(fx, now)


def test_cross_file_claude_msg_id_deduplication_and_codex_counter_reset(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)

    # Add a duplicate msg_id "m1" into f_c2 (already present in f_c1)
    with fx["f_c2"].open("a", encoding="utf-8") as fh:
        fh.write(claude_usage_line(now - timedelta(minutes=15), "m1", "claude-opus-4-6", 1000, 300, 200, 5000, "s2", ["Write"]) + "\n")

    # Add a Codex counter reset (cumulative drops from 2500 -> 400) inside f_x1
    with fx["f_x1"].open("a", encoding="utf-8") as fh:
        fh.write(codex_token_line(now - timedelta(minutes=10), 400, 100, 20, 100, p_used=29.0, s_used=32.0) + "\n")

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    v = collector.collect(now=now)
    # m1 is counted only once globally (from f_c1), NOT double-counted from f_c2
    assert v["claude"]["totals"]["messages"] == 4
    # Codex counter reset adds the new 400 input + 100 output instead of negative delta
    assert v["codex"]["totals"]["input"] == 2500 + 400 + 3000
    assert v["codex"]["totals"]["output"] == 500 + 100 + 600


# ---------- 4. Malformed data & corrupt cache resilience ----------

def test_malformed_jsonl_and_corrupt_cache_never_crash(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    claude_dir = tmp_path / "claude" / "projects" / "C--Users-Synth-bad"
    codex_dir = tmp_path / "codex" / "sessions" / "2026" / "12" / "31"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    rl_cache = tmp_path / "rl.json"
    cache_file = tmp_path / "bad_cache.json"

    # Corrupt on-disk cache & corrupt rate-limit cache
    cache_file.write_text("{truncated cache json", encoding="utf-8")
    rl_cache.write_text("not json at all!!!", encoding="utf-8")

    # Claude file packed with malformed lines + invalid UTF-8 + valid lines
    bad_claude = claude_dir / "messy.jsonl"
    raw_lines = [
        b"",
        b"   \n",
        b"{not valid json\n",
        b"null\n",
        b"123\n",
        b'["a", "b"]\n',
        b'"just a string"\n',
        b'{"message": "not-a-dict", "usage": 1}\n',
        b'{"timestamp": 99999, "message": {"usage": {"input_tokens": 100}}}\n',
        b'{"timestamp": "' + now.isoformat().encode() + b'", "message": {"id": ["unhashable"], "model": 42, "content": [{"type": "tool_use", "name": {"bad": 1}}], "usage": {"input_tokens": "NaN", "output_tokens": true, "cache_creation_input_tokens": null, "cache_read_input_tokens": 250}}}\n',
        b'{"timestamp": "' + now.isoformat().encode() + b'", "sessionId": {"bad": 1}, "message": {"usage": "not-a-dict"}}\n',
        b'{"usage": truncated_json\n',
        b'["usage", 123]\n',
        b'{"timestamp": "' + now.isoformat().encode() + b'", "message": {"usage": {"input_tokens": 10}}} \xff\xfe invalid utf8\n',
        claude_usage_line(now - timedelta(minutes=5), "m_good", "claude-sonnet-4-6", 500, 100, 0, 400, "s_good", ["Read"]).encode("utf-8") + b"\n",
    ]
    bad_claude.write_bytes(b"".join(raw_lines))

    # Codex file with malformed structures + naive & aware timestamps mixed + valid line
    bad_codex = codex_dir / "rollout-bad.jsonl"
    naive_ts = now.replace(tzinfo=None).isoformat()
    codex_raw = [
        b"{broken json\n",
        b'{"type": "token_count", broken\n',
        b"42\n",
        b'{"type": "turn_context", "payload": "not-a-dict"}\n',
        b'{"type": "turn_context", "payload": {"model": 12345}}\n',
        b'{"type": "event_msg", "payload": {"type": "token_count", "info": "bad", "rate_limits": "bad"}}\n',
        # Naive timestamp + valid token_count
        json.dumps({
            "type": "event_msg",
            "timestamp": naive_ts,
            "payload": {
                "type": "token_count",
                "info": {"total_token_usage": {"input_tokens": 1000, "output_tokens": 200}},
                "rate_limits": {"plan_type": "plus", "primary": {"used_percent": "bad", "resets_at": 1900000000}},
            },
        }).encode("utf-8") + b"\n",
        # Aware timestamp after naive timestamp -> must not raise TypeError comparing naive vs aware!
        codex_turn_line(now, "gpt-5.4").encode("utf-8") + b"\n",
        codex_token_line(now, 1500, 350, 50, 200, p_used=33.0, s_used=12.0).encode("utf-8") + b"\n",
    ]
    bad_codex.write_bytes(b"".join(codex_raw))

    collector = widget.UsageCollector(
        claude_projects=claude_dir.parent,
        codex_sessions=codex_dir.parents[2],
        cache_path=cache_file,
        ratelimit_cache_path=rl_cache,
    )
    v = collector.collect(now=now)
    assert v["claude"]["found"] is True
    assert v["claude"]["totals"]["input"] == 500
    assert v["claude"]["totals"]["output"] == 100
    assert v["claude"]["totals"]["cache_r"] == 650  # 250 from partial-valid record + 400 from m_good
    assert v["codex"]["found"] is True
    assert v["codex"]["totals"]["input"] == 1500
    assert v["codex"]["totals"]["output"] == 350
    assert v["codex"]["rate_limits"]["primary"]["used_percent"] == 33.0
    assert collector.last_stats["malformed_lines"] >= 3

    # Corrupt versioned cache file is also cleanly discarded
    cache_file.write_text(json.dumps({"version": 999, "claude_files": {}}), encoding="utf-8")
    collector2 = widget.UsageCollector(
        claude_projects=claude_dir.parent,
        codex_sessions=codex_dir.parents[2],
        cache_path=cache_file,
        ratelimit_cache_path=rl_cache,
    )
    v2 = collector2.collect(now=now)
    assert v2["claude"]["totals"]["input"] == 500


# ---------- 5. Tray idle efficiency & headless icon diff tests ----------

def test_tray_stats_in_process_and_icon_diff_skip_idle_work(tmp_path: Path, monkeypatch):
    import tray

    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)

    # Guard against any subprocess spawn during idle polling with fresh rate-limit cache
    def forbid_subprocess(*args, **kwargs):
        raise AssertionError(f"Unexpected subprocess call during idle poll: {args}")

    monkeypatch.setattr(subprocess, "check_output", forbid_subprocess)

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=None,
        ratelimit_cache_path=fx["rl_cache"],
    )
    stats = tray.Stats(collector=collector, ratelimit_cache_path=fx["rl_cache"])
    snap1 = stats.refresh()
    assert snap1["claude_5h"]["left"] == 75.0
    assert snap1["codex_5h"]["used"] == 27.5

    class DummyIcon:
        def __init__(self):
            self.icon_writes = 0
            self.title_writes = 0
            self._icon = None
            self._title = ""

        @property
        def icon(self):
            return self._icon

        @icon.setter
        def icon(self, val):
            self.icon_writes += 1
            self._icon = val

        @property
        def title(self):
            return self._title

        @title.setter
        def title(self, val):
            self.title_writes += 1
            self._title = val

    icons = [DummyIcon() for _ in tray.ICONS]
    last_specs: dict = {}
    render_count = 0

    def counting_render(*args, **kwargs):
        nonlocal render_count
        render_count += 1
        return tray.render_icon(*args, **kwargs)

    # Initial update renders all 4 icons
    updated = tray.apply_icon_updates(icons, snap1, last_specs, render_fn=counting_render)
    assert updated == 4
    assert render_count == 4
    assert all(ic.icon_writes == 1 for ic in icons)

    # 5 idle refreshes: 0 subprocesses, 0 file opens, 0 icon renders, 0 tray writes
    for _ in range(5):
        snap_idle = stats.refresh()
        updated = tray.apply_icon_updates(icons, snap_idle, last_specs, render_fn=counting_render)
        assert updated == 0
    assert render_count == 4
    assert all(ic.icon_writes == 1 for ic in icons)

    # Mutate ONLY codex_5h -> only 1 icon re-renders!
    snap_changed = dict(snap1)
    snap_changed["codex_5h"] = {"used": 50.0, "left": 50.0, "tokens": None, "fallback": False}
    updated = tray.apply_icon_updates(icons, snap_changed, last_specs, render_fn=counting_render)
    assert updated == 1
    assert render_count == 5
    assert icons[2].icon_writes == 2
    assert icons[0].icon_writes == 1

    # Font loader caches repeated sizes
    tray.load_font.cache_clear()
    tray.load_font(26)
    tray.load_font(26)
    assert tray.load_font.cache_info().hits >= 1


def test_tray_stats_preserves_last_good_snapshot_on_collector_error():
    import tray

    class FlakyCollector:
        def __init__(self):
            self.fail = False

        def collect(self):
            if self.fail:
                raise RuntimeError("disk busy")
            return {
                "generated_at": "Thu Dec 31 · 05:30 PM",
                "windows": {"claude_5h_tokens": 1000, "claude_week_tokens": 5000, "claude_plan": {}},
                "codex": {"rate_limits": {"primary": {"used_percent": 15.0}}},
            }

    fc = FlakyCollector()
    stats = tray.Stats(collector=fc, probe_fn=lambda: {})
    s1 = stats.refresh()
    assert s1["codex_5h"]["left"] == 85.0
    assert "error" not in s1

    fc.fail = True
    s2 = stats.refresh()
    assert s2["codex_5h"]["left"] == 85.0
    assert "disk busy" in s2["error"]


# ---------- 6. Dashboard UI responsiveness tests (headless, no Tk window!) ----------

def test_dashboard_refresh_coordinator_is_non_blocking_queues_followup_and_recovers_stale():
    ctk = pytest.importorskip("customtkinter")
    assert ctk is not None
    import widget_native

    main_tid = threading.get_ident()
    fetch_tids: list[int] = []
    started = threading.Event()
    release = threading.Event()
    delivered: list[dict] = []
    all_done = threading.Event()
    call_num = 0

    def fetch():
        nonlocal call_num
        call_num += 1
        n = call_num
        fetch_tids.append(threading.get_ident())
        if n == 1:
            started.set()
            release.wait(timeout=3.0)
        return {"run": n}

    def on_result(data):
        delivered.append(data)
        if len(delivered) >= 2:
            all_done.set()

    coord = widget_native.RefreshCoordinator(
        fetch_fn=fetch,
        on_result=on_result,
        schedule_ui=lambda fn: fn(),
    )

    assert coord.request_refresh() is True
    assert started.wait(timeout=2.0)
    # Burst of requests while first is in flight coalesces into ONE follow-up fetch
    assert coord.request_refresh() is False
    assert coord.request_refresh() is False
    assert coord.request_refresh() is False

    release.set()
    assert all_done.wait(timeout=2.0)
    assert len(fetch_tids) == 2
    assert all(tid != main_tid for tid in fetch_tids)
    assert delivered == [{"run": 1}, {"run": 2}]

    # Stale-timeout recovery: a hung fetch does not permanently block later refreshes
    hung_started = threading.Event()
    hung_release = threading.Event()
    now_t = [100.0]
    stale_delivered: list[dict] = []
    recovered_done = threading.Event()
    attempt = [0]

    def hang_then_ok():
        attempt[0] += 1
        if attempt[0] == 1:
            hung_started.set()
            hung_release.wait(timeout=5.0)
            return {"stale": True}
        return {"recovered": True}

    def on_stale_res(d):
        stale_delivered.append(d)
        if d.get("recovered"):
            recovered_done.set()

    coord2 = widget_native.RefreshCoordinator(
        fetch_fn=hang_then_ok,
        on_result=on_stale_res,
        schedule_ui=lambda fn: fn(),
        stale_timeout=30.0,
        clock=lambda: now_t[0],
    )
    assert coord2.request_refresh() is True
    assert hung_started.wait(timeout=2.0)
    # Before timeout -> coalesced
    now_t[0] = 110.0
    assert coord2.request_refresh() is False
    # Past stale_timeout -> supersedes stuck worker and succeeds
    now_t[0] = 131.0
    assert coord2.request_refresh() is True
    assert recovered_done.wait(timeout=2.0)
    hung_release.set()
    time.sleep(0.05)
    assert stale_delivered == [{"recovered": True}]  # late stale result discarded!

    # After close(), late requests are rejected and callbacks suppressed
    coord.close()
    assert coord.request_refresh() is False


def test_dashboard_render_diff_tracker_skips_unchanged_and_retries_after_error():
    pytest.importorskip("customtkinter")
    import widget_native

    diff = widget_native.RenderDiffTracker()
    assert diff.needs_render("projects", [("alpha", 100)]) is True
    # Simulate a mid-render exception before mark_rendered: next poll must retry!
    assert diff.needs_render("projects", [("alpha", 100)]) is True
    diff.mark_rendered("projects", [("alpha", 100)])
    assert diff.needs_render("projects", [("alpha", 100)]) is False  # idle skip!
    assert diff.needs_render("projects", [("alpha", 200)]) is True   # changed!
    diff.mark_rendered("projects", [("alpha", 200)])
    assert diff.needs_render("projects", [("alpha", 200)]) is False


def test_mid_file_edit_before_offset_triggers_full_rescan(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        ratelimit_cache_path=fx["rl_cache"],
    )
    collector.collect(now=now)

    # Preserve first >512 bytes (prefix hash stays identical), modify last line before
    # old offset AND append extra bytes so file grows while boundary hash mismatches.
    time.sleep(0.03)
    lines = fx["f_c1"].read_text(encoding="utf-8").splitlines()
    assert len(lines[0]) > widget.PREFIX_CHECK_BYTES
    lines[-1] = claude_usage_line(now - timedelta(hours=3), "m2", "claude-sonnet-4-6", 900, 100, 0, 1000, "s1", ["Bash"])
    lines.append(claude_usage_line(now - timedelta(minutes=1), "m_extra", "claude-haiku-4-5", 100, 50, 0, 0, "s1"))
    fx["f_c1"].write_text("\n".join(lines) + "\n", encoding="utf-8")

    v_after = collector.collect(now=now)
    assert collector.last_stats["files_full_rescanned"] == 1
    assert normalize_view(v_after) == fresh_reference_view(fx, now)


def test_cli_json_persistent_cache_and_no_cache_flags(tmp_path: Path):
    now = datetime.now().astimezone().replace(microsecond=0)
    fake_home = tmp_path / "home"
    cdir = fake_home / ".claude" / "projects" / "C--Users-Synth-cli"
    xdir = fake_home / ".codex" / "sessions" / "2026" / "12" / "31"
    tmp_env = tmp_path / "tmp"
    cdir.mkdir(parents=True)
    xdir.mkdir(parents=True)
    tmp_env.mkdir(parents=True)

    (cdir / "s.jsonl").write_text(
        claude_usage_line(now - timedelta(minutes=10), "cli_m1", "claude-opus-4-6", 1200, 300, 0, 500, "s_cli") + "\n",
        encoding="utf-8",
    )
    (xdir / "rollout-cli.jsonl").write_text(
        codex_turn_line(now - timedelta(minutes=10), "gpt-5.4") + "\n"
        + codex_token_line(now - timedelta(minutes=9), 2000, 400, 50, 500) + "\n",
        encoding="utf-8",
    )
    cache_path = tmp_env / "cli_cache.json"
    env = dict(os.environ)
    env["USERPROFILE"] = str(fake_home)
    env["HOME"] = str(fake_home)
    env["TEMP"] = str(tmp_env)
    env["TMP"] = str(tmp_env)

    cmd = [sys.executable, str(REPO_ROOT / "widget.py"), "--json", "--cache-path", str(cache_path)]
    out1 = json.loads(subprocess.check_output(cmd, env=env, encoding="utf-8", timeout=20))
    assert cache_path.exists()
    assert out1["claude"]["totals"]["input"] == 1200
    assert out1["codex"]["totals"]["input"] == 2000

    cache_mtime = cache_path.stat().st_mtime_ns
    out2 = json.loads(subprocess.check_output(cmd, env=env, encoding="utf-8", timeout=20))
    assert cache_path.stat().st_mtime_ns == cache_mtime  # idle CLI did not rewrite cache
    assert normalize_view(out2) == normalize_view(out1)

    no_cache_path = tmp_env / "never_created.json"
    cmd_nc = [sys.executable, str(REPO_ROOT / "widget.py"), "--json", "--no-cache", "--cache-path", str(no_cache_path)]
    out3 = json.loads(subprocess.check_output(cmd_nc, env=env, encoding="utf-8", timeout=20))
    assert not no_cache_path.exists()
    assert normalize_view(out3) == normalize_view(out1)


# ---------- 7. Review regression coverage (R1-R5) ----------

def test_failed_append_does_not_double_count_or_persist_corrupt_state(tmp_path: Path, monkeypatch):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)
    cache_file = fx["cache_file"]

    collector = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=cache_file,
        ratelimit_cache_path=fx["rl_cache"],
    )
    v0 = collector.collect(now=now)
    base_x_tokens = v0["codex"]["totals"]["tokens"]
    base_c_tools = dict((t["name"], t["count"]) for t in v0["claude"]["tools"])

    # Append valid records to both files, then inject one transient OSError during fingerprinting
    time.sleep(0.03)
    with fx["f_c1"].open("a", encoding="utf-8") as fh:
        fh.write(claude_usage_line(now - timedelta(minutes=1), "m_tx", "claude-sonnet-4-6", 400, 100, 0, 0, "s1", ["Bash"]) + "\n")
    with fx["f_x1"].open("a", encoding="utf-8") as fh:
        fh.write(codex_token_line(now - timedelta(minutes=1), 3500, 700, 100, 1200) + "\n")

    real_fp = widget._compute_fingerprints
    fail_count = [0]

    def flaky_fp(*args, **kwargs):
        fail_count[0] += 1
        if fail_count[0] <= 2:
            raise OSError(5, "synthetic transient read failure")
        return real_fp(*args, **kwargs)

    monkeypatch.setattr(widget, "_compute_fingerprints", flaky_fp)
    v_fail = collector.collect(now=now)
    # Failed append must leave prior state intact (no partial mutation)
    assert v_fail["codex"]["totals"]["tokens"] == base_x_tokens
    assert dict((t["name"], t["count"]) for t in v_fail["claude"]["tools"]).get("Bash", 0) == base_c_tools.get("Bash", 0)

    # Next poll succeeds cleanly with exact counts (no double-counting!)
    v_ok1 = collector.collect(now=now)
    v_ok2 = collector.collect(now=now)
    expected = fresh_reference_view(fx, now)
    assert normalize_view(v_ok1) == expected
    assert normalize_view(v_ok2) == expected

    # Reloaded collector from persisted cache must also match exactly
    reloaded = widget.UsageCollector(
        claude_projects=fx["claude_dir"],
        codex_sessions=fx["codex_dir"],
        cache_path=cache_file,
        ratelimit_cache_path=fx["rl_cache"],
    )
    assert normalize_view(reloaded.collect(now=now)) == expected


def test_poison_timestamps_and_non_finite_tokens_never_crash_or_double_count(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    claude_dir = tmp_path / "claude" / "projects" / "C--Users-Synth-p"
    codex_dir = tmp_path / "codex" / "sessions"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    rl_cache = tmp_path / "rl.json"

    c_file = claude_dir / "a.jsonl"
    x_file = codex_dir / "rollout-a.jsonl"
    c_file.write_text(claude_usage_line(now, "m1", inp=100, out=10, cw=0, cr=0, tools=["Bash"]) + "\n", encoding="utf-8")
    x_file.write_text(codex_turn_line(now, "gpt-5.4") + "\n" + codex_token_line(now, 1000, 0, 0, 0) + "\n", encoding="utf-8")

    collector = widget.UsageCollector(claude_dir.parent, codex_dir, ratelimit_cache_path=rl_cache)
    collector.collect(now=now)

    # Append good + year-0001 + 1e999 + good in one batch
    time.sleep(0.03)
    bad_c_ts = claude_usage_line(now, "bad_ts", inp=100, out=10, cw=0, cr=0).replace(now.isoformat(), "0001-01-01T00:00:00+00:00")
    bad_c_inf = claude_usage_line(now, "bad_inf", inp=100, out=10, cw=0, cr=0).replace('"input_tokens": 100', '"input_tokens": 1e999')
    with c_file.open("a", encoding="utf-8") as fh:
        fh.write("\n".join([
            claude_usage_line(now, "m2", inp=100, out=10, cw=0, cr=0, tools=["Bash"]),
            bad_c_ts,
            bad_c_inf,
            claude_usage_line(now, "m3", inp=100, out=10, cw=0, cr=0, tools=["Bash"]),
        ]) + "\n")

    bad_x_ts = codex_token_line(now, 2500, 0, 0, 0).replace(now.isoformat(), "0001-01-01T00:00:00+00:00")
    bad_x_inf = codex_token_line(now, 2500, 0, 0, 0).replace('"input_tokens": 2500', '"input_tokens": 1e999')
    with x_file.open("a", encoding="utf-8") as fh:
        fh.write("\n".join([
            codex_token_line(now, 2000, 0, 0, 0),
            bad_x_ts,
            bad_x_inf,
            codex_token_line(now, 3000, 0, 0, 0),
        ]) + "\n")

    for _ in range(3):
        v = collector.collect(now=now)
        assert v["claude"]["totals"]["input"] == 300
        assert dict((t["name"], t["count"]) for t in v["claude"]["tools"])["Bash"] == 3
        assert v["codex"]["totals"]["tokens"] == 3000


def test_corrupt_persistent_cache_variants_recover_on_first_poll_and_rewrite(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    fx = make_fixture_tree(tmp_path, now)
    cp = fx["cache_file"]
    ref_v = widget.UsageCollector(fx["claude_dir"], fx["codex_dir"], cp, fx["rl_cache"]).collect(now=now)
    good = cp.read_bytes()

    def mutate(fn):
        obj = json.loads(good)
        fn(obj)
        return json.dumps(obj).encode("utf-8")

    variants = [
        b"",
        b"\x00" * 200,
        b"\xff\xfe" + good,
        b"[" * 50000,
        mutate(lambda x: x.update(claude_files=[1, 2])),
        mutate(lambda x: next(iter(x["claude_files"].values())).pop("max_ts")),
        mutate(lambda x: next(iter(x["claude_files"].values())).update(totals={})),
        mutate(lambda x: next(iter(x["codex_files"].values())).pop("last_plan")),
        mutate(lambda x: next(iter(x["codex_files"].values())).pop("previous_usage")),
    ]

    for payload in variants:
        cp.write_bytes(payload)
        c1 = widget.UsageCollector(fx["claude_dir"], fx["codex_dir"], cp, fx["rl_cache"])
        v1 = c1.collect(now=now)
        assert normalize_view(v1) == normalize_view(ref_v)
        # Corrupt cache must be rewritten cleanly on poll 1 so a fresh process loads it cleanly
        c2 = widget.UsageCollector(fx["claude_dir"], fx["codex_dir"], cp, fx["rl_cache"])
        v2 = c2.collect(now=now)
        assert c2.last_stats["cache_loaded"] is True
        assert normalize_view(v2) == normalize_view(ref_v)


def test_equal_length_interior_edit_with_mtime_change_triggers_rescan(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    claude_dir = tmp_path / "claude" / "projects" / "C--Users-Synth-int"
    codex_dir = tmp_path / "codex" / "sessions"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    rl_cache = tmp_path / "rl.json"
    cp = tmp_path / "cache.json"

    f = claude_dir / "a.jsonl"
    lines = [claude_usage_line(now, f"m{i:03d}", inp=100, out=10, cw=0, cr=0) for i in range(20)]
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")

    collector = widget.UsageCollector(claude_dir.parent, codex_dir, cp, rl_cache)
    assert collector.collect(now=now)["claude"]["totals"]["input"] == 2000

    # Equal-length interior mutation (line 10 of 20; prefix & boundary bytes unchanged)
    time.sleep(0.03)
    lines[10] = lines[10].replace('"input_tokens": 100', '"input_tokens": 900')
    f.write_text("\n".join(lines) + "\n", encoding="utf-8")

    v = collector.collect(now=now)
    assert collector.last_stats["files_full_rescanned"] == 1
    assert v["claude"]["totals"]["input"] == 2800


def test_cache_invalidates_on_price_table_or_timezone_change(tmp_path: Path, monkeypatch):
    now_utc = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    event_ts = datetime(2026, 12, 30, 2, 0, 0, tzinfo=timezone.utc)
    claude_dir = tmp_path / "claude" / "projects" / "C--Users-Synth-tz"
    codex_dir = tmp_path / "codex" / "sessions"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    rl_cache = tmp_path / "rl.json"
    cp = tmp_path / "cache.json"

    (claude_dir / "a.jsonl").write_text(
        claude_usage_line(event_ts, "m1", "claude-sonnet-4-6", inp=1_000_000, out=0, cw=0, cr=0) + "\n",
        encoding="utf-8",
    )

    c1 = widget.UsageCollector(claude_dir.parent, codex_dir, cp, rl_cache)
    assert c1.collect(now=now_utc)["claude"]["totals"]["cost"] == pytest.approx(3.0)

    # Price edit invalidates both persistent cache and in-memory collector
    orig_price = widget.CLAUDE_PRICES["sonnet"]["in"]
    monkeypatch.setitem(widget.CLAUDE_PRICES["sonnet"], "in", 6.0)
    assert c1.collect(now=now_utc)["claude"]["totals"]["cost"] == pytest.approx(6.0)
    c2 = widget.UsageCollector(claude_dir.parent, codex_dir, cp, rl_cache)
    assert c2.collect(now=now_utc)["claude"]["totals"]["cost"] == pytest.approx(6.0)
    monkeypatch.setitem(widget.CLAUDE_PRICES["sonnet"], "in", orig_price)

    # Timezone change between runs invalidates persistent cache
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import widget; "
        "from pathlib import Path; from datetime import datetime, timezone; "
        "c = widget.UsageCollector(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5])); "
        "v = c.collect(now=datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)); "
        "print([(d['date'], d['input']) for d in v['claude']['daily'] if d['input']])"
    )
    tz_cache = tmp_path / "tz_cache.json"
    out_utc = subprocess.check_output(
        [sys.executable, "-c", code, str(REPO_ROOT), str(claude_dir.parent), str(codex_dir), str(tz_cache), str(rl_cache)],
        env={**os.environ, "TZ": "UTC0"}, text=True,
    ).strip()
    out_est = subprocess.check_output(
        [sys.executable, "-c", code, str(REPO_ROOT), str(claude_dir.parent), str(codex_dir), str(tz_cache), str(rl_cache)],
        env={**os.environ, "TZ": "EST5"}, text=True,
    ).strip()
    assert out_utc == "[('2026-12-30', 1000000)]"
    assert out_est == "[('2026-12-29', 1000000)]"


def test_shared_msg_ids_across_files_stay_zero_read_at_idle(tmp_path: Path):
    now = datetime(2026, 12, 31, 17, 30, 0, tzinfo=timezone.utc).astimezone()
    claude_dir = tmp_path / "claude" / "projects" / "C--Users-Synth-fork"
    codex_dir = tmp_path / "codex" / "sessions"
    claude_dir.mkdir(parents=True)
    codex_dir.mkdir(parents=True)
    rl_cache = tmp_path / "rl.json"

    shared = "".join(claude_usage_line(now - timedelta(minutes=10), f"shared_{i}", inp=100, out=10, cw=0, cr=0) + "\n" for i in range(200))
    (claude_dir / "a.jsonl").write_text(shared, encoding="utf-8")
    (claude_dir / "b.jsonl").write_text(shared + claude_usage_line(now - timedelta(minutes=5), "own_b", inp=500, out=0, cw=0, cr=0) + "\n", encoding="utf-8")

    collector = widget.UsageCollector(claude_dir.parent, codex_dir, ratelimit_cache_path=rl_cache)
    v0 = collector.collect(now=now)
    assert v0["claude"]["totals"]["input"] == 200 * 100 + 500

    # Idle polls with shared IDs must perform 0 opens, 0 bytes read, 0 json parses
    with track_io((claude_dir.parent, codex_dir)) as io_counts:
        for _ in range(3):
            v_idle = collector.collect(now=now)
            assert collector.last_stats["bytes_read"] == 0
            assert collector.last_stats["lines_json_parsed"] == 0
            assert v_idle["claude"]["totals"]["input"] == 200 * 100 + 500
    assert io_counts["files_opened"] == 0
    assert io_counts["bytes_read"] == 0
    assert io_counts["json_loads"] == 0
