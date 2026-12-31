"""
AI Usage data collector.

Reads local Claude Code and Codex CLI telemetry and emits the normalized JSON
consumed by the tray icon and native stats dashboard.

Uses a stat-gated, append-aware incremental collector (with optional persistent
on-disk summary cache) so idle polling performs zero log file reads/parses and
active log growth reads only newly appended bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import gettempdir
from typing import Iterable

HOME = Path.home()
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CODEX_SESSIONS = HOME / ".codex" / "sessions"
DEFAULT_CACHE_PATH = Path(gettempdir()) / "ai_usage_collector_cache_v1.json"

CACHE_VERSION = 1
PREFIX_CHECK_BYTES = 512
BOUNDARY_CHECK_BYTES = 256
RECENT_EVENT_RETENTION_DAYS = 8

_CLAUDE_NEEDLES = (b'"usage"', b'"tool_use"')
_CODEX_NEEDLES = (b'"turn_context"', b'"token_count"')

# Per-million-token list prices (USD). Conservative public figures —
# these are display estimates, not billing-grade numbers.
CLAUDE_PRICES = {
    "opus":   {"in": 15.00, "cache_w": 18.75, "cache_r": 1.50, "out": 75.00},
    "sonnet": {"in":  3.00, "cache_w":  3.75, "cache_r": 0.30, "out": 15.00},
    "haiku":  {"in":  0.80, "cache_w":  1.00, "cache_r": 0.08, "out":  4.00},
}

# OpenAI per-million-token list prices (USD). These are API-value display
# estimates, not billing-grade numbers for a ChatGPT/Codex subscription.
CODEX_PRICES = {
    "gpt-5.5":            {"in": 5.00, "cached": 0.500, "out": 30.00},
    "gpt-5.4-mini":      {"in": 0.75, "cached": 0.075, "out":  4.50},
    "gpt-5.4":           {"in": 2.50, "cached": 0.250, "out": 15.00},
    "gpt-5.2-codex":     {"in": 1.75, "cached": 0.175, "out": 14.00},
    "gpt-5.2":           {"in": 1.75, "cached": 0.175, "out": 14.00},
    "gpt-5.1-codex-max": {"in": 1.25, "cached": 0.125, "out": 10.00},
    "gpt-5.1-codex":     {"in": 1.25, "cached": 0.125, "out": 10.00},
    "gpt-5.1":           {"in": 1.25, "cached": 0.125, "out": 10.00},
    "gpt-5-codex":       {"in": 1.25, "cached": 0.125, "out": 10.00},
    "gpt-5-mini":        {"in": 0.25, "cached": 0.025, "out":  2.00},
    "gpt-5-nano":        {"in": 0.05, "cached": 0.005, "out":  0.40},
    "gpt-5":             {"in": 1.25, "cached": 0.125, "out": 10.00},
    "gpt-4.1-mini":      {"in": 0.40, "cached": 0.100, "out":  1.60},
    "gpt-4.1-nano":      {"in": 0.10, "cached": 0.025, "out":  0.40},
    "gpt-4.1":           {"in": 2.00, "cached": 0.500, "out":  8.00},
    "gpt-4o-mini":       {"in": 0.15, "cached": 0.075, "out":  0.60},
    "gpt-4o":            {"in": 2.50, "cached": 1.250, "out": 10.00},
}


def family(model: str) -> str:
    m = model.lower() if isinstance(model, str) else ""
    if "opus" in m:
        return "opus"
    if "sonnet" in m:
        return "sonnet"
    if "haiku" in m:
        return "haiku"
    return "sonnet"


def parse_ts(s: str) -> datetime | None:
    if not isinstance(s, str) or not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        local = dt.astimezone()
        _ = local.timestamp()
    except (ValueError, OSError, OverflowError):
        return None
    return dt if dt.tzinfo is not None else local


def iter_jsonl(path: Path) -> Iterable[dict]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    yield rec
    except OSError:
        return


def as_int(v) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, float) and not math.isfinite(v):
        return 0
    try:
        return int(v or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _has_non_finite_number(d: dict, keys: tuple[str, ...]) -> bool:
    for k in keys:
        v = d.get(k)
        if isinstance(v, float) and not math.isfinite(v):
            return True
    return False


def _is_nonneg_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_finite_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _prices_signature() -> str:
    raw = json.dumps({"claude": CLAUDE_PRICES, "codex": CODEX_PRICES}, sort_keys=True).encode("utf-8")
    return hashlib.blake2b(raw, digest_size=16).hexdigest()


def _tz_signature(now_local: datetime) -> str:
    offset = now_local.utcoffset()
    off_sec = int(offset.total_seconds()) if offset is not None else 0
    return f"{now_local.tzname() or ''}|{off_sec}"


def _hash_bytes(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=16).hexdigest()


def _iter_matching_files(
    root: Path,
    suffix: str,
    prefix: str = "",
) -> list[tuple[str, int, int]]:
    """Fast recursive file discovery via os.scandir.

    On Windows, DirEntry.stat(follow_symlinks=False) reads WIN32_FIND_DATA
    directly without issuing extra per-file stat() syscalls.
    """
    if not root.exists():
        return []
    found: list[tuple[str, int, int]] = []
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            name = entry.name
                            if name.endswith(suffix) and (not prefix or name.startswith(prefix)):
                                st = entry.stat(follow_symlinks=False)
                                found.append((entry.path, st.st_size, st.st_mtime_ns))
                    except OSError:
                        continue
        except OSError:
            continue
    found.sort(key=lambda item: item[0])
    return found


def _verify_append_safe(
    fh,
    prev_offset: int,
    prefix_len: int,
    prefix_hash: str,
    boundary_len: int,
    boundary_hash: str,
    stats: dict,
) -> bool:
    if prev_offset <= 0:
        return True
    if prefix_len > 0:
        fh.seek(0)
        head = fh.read(prefix_len)
        stats["bytes_read"] += len(head)
        if len(head) != prefix_len or _hash_bytes(head) != prefix_hash:
            return False
    if boundary_len > 0:
        fh.seek(prev_offset - boundary_len)
        tail = fh.read(boundary_len)
        stats["bytes_read"] += len(tail)
        if len(tail) != boundary_len or _hash_bytes(tail) != boundary_hash:
            return False
    return True


def _compute_fingerprints(
    fh,
    offset: int,
    prev_offset: int,
    prev_prefix_len: int,
    prev_prefix_hash: str,
    stats: dict,
) -> tuple[int, str, int, str]:
    if offset <= 0:
        return 0, "", 0, ""

    if (
        prev_offset >= PREFIX_CHECK_BYTES
        and prev_prefix_len == PREFIX_CHECK_BYTES
        and prev_prefix_hash
    ):
        prefix_len = prev_prefix_len
        prefix_hash = prev_prefix_hash
    else:
        p_len = min(offset, PREFIX_CHECK_BYTES)
        fh.seek(0)
        head = fh.read(p_len)
        stats["bytes_read"] += len(head)
        prefix_len = len(head)
        prefix_hash = _hash_bytes(head)

    b_len = min(offset, BOUNDARY_CHECK_BYTES)
    fh.seek(offset - b_len)
    tail = fh.read(b_len)
    stats["bytes_read"] += len(tail)
    return prefix_len, prefix_hash, len(tail), _hash_bytes(tail)


def _iter_records_from_fh(
    fh,
    start_offset: int,
    needles: tuple[bytes, ...],
    stats: dict,
) -> tuple[list[dict], int]:
    """Read JSONL records starting at byte offset `start_offset`.

    Complete newline-terminated lines that cannot contain any target token are
    skipped before UTF-8 decode / JSON parse. Incomplete trailing lines (no
    newline and invalid JSON) leave the returned offset at the line start so
    subsequent polls resume cleanly once the writer finishes flushing.
    """
    fh.seek(start_offset)
    new_offset = start_offset
    records: list[dict] = []

    while True:
        line_start = fh.tell()
        raw = fh.readline()
        if not raw:
            break
        stats["bytes_read"] += len(raw)
        stats["lines_scanned"] += 1
        ends_with_nl = raw.endswith(b"\n")
        stripped = raw.strip()
        if not stripped:
            new_offset = fh.tell()
            continue

        if ends_with_nl:
            new_offset = fh.tell()
            if needles and not any(n in stripped for n in needles):
                continue
            stats["lines_json_parsed"] += 1
            try:
                rec = json.loads(stripped.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                stats["malformed_lines"] += 1
                continue
            if isinstance(rec, dict):
                records.append(rec)
            else:
                stats["malformed_lines"] += 1
        else:
            # Final line without newline: attempt parse before advancing offset
            # so a partial concurrent write isn't skipped permanently.
            stats["lines_json_parsed"] += 1
            try:
                rec = json.loads(stripped.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                stats["malformed_lines"] += 1
                new_offset = line_start
                break
            new_offset = fh.tell()
            if isinstance(rec, dict):
                if not needles or any(n in stripped for n in needles):
                    records.append(rec)
            else:
                stats["malformed_lines"] += 1

    return records, new_offset


# ---------- Claude helpers ----------

def _claude_project_short(path_str: str) -> str:
    parent_name = Path(path_str).parent.name
    project_name = parent_name.replace("C--", "C:/").replace("-", "/")
    return "/".join(project_name.split("/")[-2:]) if "/" in project_name else project_name


def _empty_claude_file_state(path_str: str) -> dict:
    return {
        "size": 0,
        "mtime_ns": 0,
        "offset": 0,
        "prefix_len": 0,
        "prefix_hash": "",
        "boundary_len": 0,
        "boundary_hash": "",
        "project_short": _claude_project_short(path_str),
        "by_day": {},
        "by_model": {},
        "project_totals": {"tokens": 0, "cost": 0.0, "messages": 0},
        "tool_use": {},
        "totals": {"input": 0, "output": 0, "cache_w": 0, "cache_r": 0, "cost": 0.0, "messages": 0},
        "sessions": set(),
        "msg_ids": set(),
        "by_day_hour": {},
        "recent_events": [],
        "max_ts": None,
    }


def _clone_claude_state(st: dict) -> dict:
    return {
        "size": st["size"],
        "mtime_ns": st["mtime_ns"],
        "offset": st["offset"],
        "prefix_len": st["prefix_len"],
        "prefix_hash": st["prefix_hash"],
        "boundary_len": st["boundary_len"],
        "boundary_hash": st["boundary_hash"],
        "project_short": st["project_short"],
        "by_day": {
            d: {**b, "by_model": dict(b["by_model"])}
            for d, b in st["by_day"].items()
        },
        "by_model": {k: dict(v) for k, v in st["by_model"].items()},
        "project_totals": dict(st["project_totals"]),
        "tool_use": dict(st["tool_use"]),
        "totals": dict(st["totals"]),
        "sessions": set(st["sessions"]),
        "msg_ids": set(st["msg_ids"]),
        "by_day_hour": dict(st["by_day_hour"]),
        "recent_events": [list(ev) for ev in st["recent_events"]],
        "max_ts": st["max_ts"],
    }


def _apply_claude_record(
    rec: dict,
    state: dict,
    recent_keep_cut: float,
    external_seen_ids: set[str] | None = None,
    stats: dict | None = None,
) -> None:
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return

    usage = msg.get("usage")
    if isinstance(usage, dict) and _has_non_finite_number(
        usage, ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    ):
        if stats is not None:
            stats["malformed_lines"] += 1
        return

    content = msg.get("content")
    if isinstance(content, list):
        tool_use = state["tool_use"]
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name")
                name = name if isinstance(name, str) and name else "?"
                tool_use[name] = tool_use.get(name, 0) + 1

    if not isinstance(usage, dict) or not usage:
        return

    ts = parse_ts(rec.get("timestamp"))
    if not ts:
        return

    msg_id = msg.get("id")
    if isinstance(msg_id, str) and msg_id:
        if external_seen_ids is not None:
            if msg_id in external_seen_ids:
                return
            external_seen_ids.add(msg_id)
        if msg_id in state["msg_ids"]:
            return
        state["msg_ids"].add(msg_id)

    local = ts.astimezone()
    day = local.strftime("%Y-%m-%d")
    epoch = ts.timestamp()

    inp = as_int(usage.get("input_tokens"))
    out = as_int(usage.get("output_tokens"))
    cw  = as_int(usage.get("cache_creation_input_tokens"))
    cr  = as_int(usage.get("cache_read_input_tokens"))
    tok = inp + out + cw + cr

    fam = family(msg.get("model", ""))
    p = CLAUDE_PRICES[fam]
    cost = (inp * p["in"] + cw * p["cache_w"] +
            cr * p["cache_r"] + out * p["out"]) / 1_000_000

    bucket = state["by_day"].get(day)
    if bucket is None:
        bucket = {
            "input": 0, "output": 0, "cache_w": 0, "cache_r": 0,
            "cost": 0.0, "messages": 0, "by_model": {},
        }
        state["by_day"][day] = bucket
    bucket["input"] += inp
    bucket["output"] += out
    bucket["cache_w"] += cw
    bucket["cache_r"] += cr
    bucket["cost"] += cost
    bucket["messages"] += 1
    bucket["by_model"][fam] = bucket["by_model"].get(fam, 0) + tok

    mb = state["by_model"].get(fam)
    if mb is None:
        mb = {"input": 0, "output": 0, "cache_w": 0, "cache_r": 0, "cost": 0.0, "messages": 0}
        state["by_model"][fam] = mb
    mb["input"] += inp
    mb["output"] += out
    mb["cache_w"] += cw
    mb["cache_r"] += cr
    mb["cost"] += cost
    mb["messages"] += 1

    pt = state["project_totals"]
    pt["tokens"] += tok
    pt["cost"] += cost
    pt["messages"] += 1

    dh_key = f"{day}|{local.hour}"
    state["by_day_hour"][dh_key] = state["by_day_hour"].get(dh_key, 0) + tok

    totals = state["totals"]
    totals["input"] += inp
    totals["output"] += out
    totals["cache_w"] += cw
    totals["cache_r"] += cr
    totals["cost"] += cost
    totals["messages"] += 1

    sid = rec.get("sessionId")
    if isinstance(sid, str) and sid:
        state["sessions"].add(sid)

    if state["max_ts"] is None or epoch > state["max_ts"]:
        state["max_ts"] = epoch
    if epoch >= recent_keep_cut:
        state["recent_events"].append([epoch, tok, cost])


def _finalise_totals(t: dict) -> dict:
    out = dict(t)
    out["sessions"] = len(t["sessions"]) if isinstance(t["sessions"], set) else t["sessions"]
    return out


# ---------- Codex helpers ----------

def codex_usage_totals(total_usage: dict) -> dict:
    if not isinstance(total_usage, dict):
        total_usage = {}
    inp = as_int(total_usage.get("input_tokens"))
    out = as_int(total_usage.get("output_tokens"))
    rea = as_int(total_usage.get("reasoning_output_tokens"))
    cac = as_int(total_usage.get("cached_input_tokens"))
    tokens = as_int(total_usage.get("total_tokens")) or (inp + out)
    return {
        "input": inp,
        "output": out,
        "reasoning": rea,
        "cached": cac,
        "tokens": tokens,
    }


def codex_usage_delta(current: dict, previous: dict | None) -> dict:
    if previous is None:
        return dict(current)
    # Codex reports cumulative counters inside a rollout. If a future CLI
    # resets a counter within one file, count the new counter rather than a
    # negative delta.
    return {
        k: (current[k] - previous[k]) if current[k] >= previous[k] else current[k]
        for k in current
    }


def codex_price_for_model(model: str | None) -> tuple[str, dict | None]:
    name = model.lower() if isinstance(model, str) else ""
    for key in sorted(CODEX_PRICES, key=len, reverse=True):
        if name == key or name.startswith(key + "-"):
            return key, CODEX_PRICES[key]
    return name or "unknown", None


def codex_estimated_cost(usage: dict, price: dict | None) -> float:
    if not price:
        return 0.0
    input_tokens = max(as_int(usage.get("input")), 0)
    cached_tokens = min(max(as_int(usage.get("cached")), 0), input_tokens)
    uncached_input = input_tokens - cached_tokens
    output_tokens = max(as_int(usage.get("output")), 0)
    return (
        uncached_input * price["in"]
        + cached_tokens * price["cached"]
        + output_tokens * price["out"]
    ) / 1_000_000


def merge_codex_rate_limits(candidates: list[tuple[datetime, dict]]) -> tuple[dict | None, datetime | None]:
    if not candidates:
        return None, None

    latest_ts, latest_rate = max(candidates, key=lambda item: item[0])
    merged = dict(latest_rate)

    for bucket in ("primary", "secondary"):
        bucket_candidates = [
            (ts, rate, rate.get(bucket))
            for ts, rate in candidates
            if isinstance(rate.get(bucket), dict)
        ]
        if not bucket_candidates:
            continue

        bucket_ts, _bucket_rate, latest_bucket = max(bucket_candidates, key=lambda item: item[0])
        reset_at = latest_bucket.get("resets_at")
        same_window = [
            b for _ts, _rate, b in bucket_candidates
            if b.get("resets_at") == reset_at
        ]

        out = dict(latest_bucket)
        used_vals = []
        for b in same_window:
            try:
                val = float(b.get("used_percent") or 0)
                if math.isfinite(val):
                    used_vals.append(val)
            except (TypeError, ValueError):
                pass
        if used_vals:
            out["used_percent"] = max(used_vals)
        merged[bucket] = out

        if bucket_ts > latest_ts:
            latest_ts = bucket_ts

    return merged, latest_ts


def _empty_codex_file_state() -> dict:
    return {
        "size": 0,
        "mtime_ns": 0,
        "offset": 0,
        "prefix_len": 0,
        "prefix_hash": "",
        "boundary_len": 0,
        "boundary_hash": "",
        "by_day": {},
        "by_model": {},
        "totals": {
            "input": 0, "output": 0, "reasoning": 0, "cached": 0,
            "tokens": 0, "cost": 0.0, "sessions": 0,
        },
        "previous_usage": None,
        "session_has_usage": False,
        "session_days": set(),
        "session_model": None,
        "last_pricing_model": None,
        "last_plan": None,
        "rate_buckets": {},
    }


def _clone_codex_state(st: dict) -> dict:
    return {
        "size": st["size"],
        "mtime_ns": st["mtime_ns"],
        "offset": st["offset"],
        "prefix_len": st["prefix_len"],
        "prefix_hash": st["prefix_hash"],
        "boundary_len": st["boundary_len"],
        "boundary_hash": st["boundary_hash"],
        "by_day": {d: dict(b) for d, b in st["by_day"].items()},
        "by_model": {k: dict(v) for k, v in st["by_model"].items()},
        "totals": dict(st["totals"]),
        "previous_usage": dict(st["previous_usage"]) if st["previous_usage"] is not None else None,
        "session_has_usage": st["session_has_usage"],
        "session_days": set(st["session_days"]),
        "session_model": st["session_model"],
        "last_pricing_model": st["last_pricing_model"],
        "last_plan": st["last_plan"],
        "rate_buckets": {
            k: [
                v[0],
                {
                    bk: (dict(bv) if isinstance(bv, dict) else bv)
                    for bk, bv in v[1].items()
                },
            ]
            for k, v in st["rate_buckets"].items()
        },
    }


def _record_codex_rate_limit(state: dict, ts_epoch: float, rl: dict) -> None:
    p = rl.get("primary") if isinstance(rl.get("primary"), dict) else None
    s = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else None
    p_key = p.get("resets_at") if p is not None else "__none__"
    s_key = s.get("resets_at") if s is not None else "__none__"
    key = f"{p_key}|{s_key}"

    prev = state["rate_buckets"].get(key)
    if prev is None:
        copied = dict(rl)
        if p is not None:
            copied["primary"] = dict(p)
        if s is not None:
            copied["secondary"] = dict(s)
        state["rate_buckets"][key] = [ts_epoch, copied]
        return

    prev_ts, prev_rl = prev
    if ts_epoch >= prev_ts:
        best_ts = ts_epoch
        merged = dict(rl)
    else:
        best_ts = prev_ts
        merged = dict(prev_rl)

    for bname in ("primary", "secondary"):
        b_prev = prev_rl.get(bname) if isinstance(prev_rl.get(bname), dict) else None
        b_new = rl.get(bname) if isinstance(rl.get(bname), dict) else None
        if b_prev is not None and b_new is not None:
            out_b = dict(b_new if ts_epoch >= prev_ts else b_prev)
            vals = []
            for cand in (b_prev, b_new):
                try:
                    val = float(cand.get("used_percent") or 0)
                    if math.isfinite(val):
                        vals.append(val)
                except (TypeError, ValueError):
                    pass
            if vals:
                out_b["used_percent"] = max(vals)
            merged[bname] = out_b
        elif b_new is not None:
            merged[bname] = dict(b_new)
        elif b_prev is not None:
            merged[bname] = dict(b_prev)

    state["rate_buckets"][key] = [best_ts, merged]


def _apply_codex_record(
    rec: dict,
    state: dict,
    fallback_now: datetime,
    stats: dict | None = None,
) -> None:
    rtype = rec.get("type")
    payload = rec.get("payload")
    if not isinstance(payload, dict):
        return

    if rtype == "turn_context":
        m = payload.get("model")
        if isinstance(m, str) and m:
            state["session_model"] = m
        return

    if rtype == "event_msg" and payload.get("type") == "token_count":
        info = payload.get("info")
        if not isinstance(info, dict):
            info = {}
        ttu = info.get("total_token_usage")
        if isinstance(ttu, dict) and _has_non_finite_number(
            ttu, ("input_tokens", "output_tokens", "reasoning_output_tokens", "cached_input_tokens", "total_tokens")
        ):
            if stats is not None:
                stats["malformed_lines"] += 1
            return
        ts = parse_ts(rec.get("timestamp")) or fallback_now
        current_usage = codex_usage_totals(ttu or {})
        delta = codex_usage_delta(current_usage, state["previous_usage"])
        state["previous_usage"] = current_usage

        price_model, price = codex_price_for_model(state["session_model"])
        cost = codex_estimated_cost(delta, price)

        day = ts.astimezone().strftime("%Y-%m-%d")
        b = state["by_day"].get(day)
        if b is None:
            b = {
                "input": 0, "output": 0, "reasoning": 0, "cached": 0,
                "tokens": 0, "cost": 0.0, "sessions": 0,
            }
            state["by_day"][day] = b

        totals = state["totals"]
        for key in ("input", "output", "reasoning", "cached", "tokens"):
            b[key] += delta[key]
            totals[key] += delta[key]
        b["cost"] += cost
        totals["cost"] += cost
        if price:
            state["last_pricing_model"] = price_model

        if day not in state["session_days"]:
            b["sessions"] += 1
            state["session_days"].add(day)
        if not state["session_has_usage"]:
            totals["sessions"] += 1
            state["session_has_usage"] = True

        mb = state["by_model"].get(price_model)
        if mb is None:
            mb = {
                "input": 0, "output": 0, "reasoning": 0, "cached": 0,
                "tokens": 0, "cost": 0.0, "messages": 0,
            }
            state["by_model"][price_model] = mb
        for key in ("input", "output", "reasoning", "cached", "tokens"):
            mb[key] += delta[key]
        mb["cost"] += cost
        mb["messages"] += 1

        rl = payload.get("rate_limits")
        if isinstance(rl, dict) and rl:
            _record_codex_rate_limit(state, ts.timestamp(), rl)
            plan = rl.get("plan_type")
            if isinstance(plan, str) and plan:
                state["last_plan"] = plan


# ---------- Incremental Collector ----------

def _serialize_claude_state(st: dict) -> dict:
    out = dict(st)
    out["sessions"] = sorted(st["sessions"])
    out["msg_ids"] = sorted(st["msg_ids"])
    return out


def _deserialize_claude_state(raw: dict, path_str: str) -> dict | None:
    if not isinstance(raw, dict):
        return None
    for k in ("size", "mtime_ns", "offset", "prefix_len", "boundary_len"):
        if not _is_nonneg_int(raw.get(k)):
            return None
    for k in ("prefix_hash", "boundary_hash"):
        if not isinstance(raw.get(k), str):
            return None
    if "max_ts" not in raw:
        return None
    max_ts = raw["max_ts"]
    if max_ts is not None and not _is_finite_num(max_ts):
        return None

    totals = raw.get("totals")
    if not isinstance(totals, dict):
        return None
    for k in ("input", "output", "cache_w", "cache_r", "messages"):
        if not _is_nonneg_int(totals.get(k)):
            return None
    if not _is_finite_num(totals.get("cost")):
        return None

    pt = raw.get("project_totals")
    if not isinstance(pt, dict):
        return None
    if not (_is_nonneg_int(pt.get("tokens")) and _is_nonneg_int(pt.get("messages")) and _is_finite_num(pt.get("cost"))):
        return None

    by_day = raw.get("by_day")
    if not isinstance(by_day, dict):
        return None
    for d, b in by_day.items():
        if not isinstance(d, str) or not isinstance(b, dict):
            return None
        for k in ("input", "output", "cache_w", "cache_r", "messages"):
            if not _is_nonneg_int(b.get(k)):
                return None
        if not _is_finite_num(b.get("cost")):
            return None
        bm = b.get("by_model")
        if not isinstance(bm, dict) or not all(isinstance(mk, str) and _is_nonneg_int(mv) for mk, mv in bm.items()):
            return None

    by_model = raw.get("by_model")
    if not isinstance(by_model, dict):
        return None
    for fam, mb in by_model.items():
        if not isinstance(fam, str) or not isinstance(mb, dict):
            return None
        for k in ("input", "output", "cache_w", "cache_r", "messages"):
            if not _is_nonneg_int(mb.get(k)):
                return None
        if not _is_finite_num(mb.get("cost")):
            return None

    tool_use = raw.get("tool_use")
    if not isinstance(tool_use, dict) or not all(isinstance(k, str) and _is_nonneg_int(v) for k, v in tool_use.items()):
        return None

    by_day_hour = raw.get("by_day_hour")
    if not isinstance(by_day_hour, dict):
        return None
    for k, v in by_day_hour.items():
        if not isinstance(k, str) or "|" not in k or not _is_nonneg_int(v):
            return None
        parts = k.split("|", 1)
        try:
            hr = int(parts[1])
        except ValueError:
            return None
        if not (0 <= hr <= 23):
            return None

    sessions = raw.get("sessions")
    msg_ids = raw.get("msg_ids")
    if not isinstance(sessions, list) or not all(isinstance(s, str) for s in sessions):
        return None
    if not isinstance(msg_ids, list) or not all(isinstance(m, str) for m in msg_ids):
        return None

    recent_events = raw.get("recent_events")
    if not isinstance(recent_events, list):
        return None
    for ev in recent_events:
        if not (isinstance(ev, list) and len(ev) == 3 and _is_finite_num(ev[0]) and _is_nonneg_int(ev[1]) and _is_finite_num(ev[2])):
            return None

    project_short = raw.get("project_short")
    if project_short is not None and not isinstance(project_short, str):
        return None

    st = dict(raw)
    st["project_short"] = project_short or _claude_project_short(path_str)
    st["sessions"] = set(sessions)
    st["msg_ids"] = set(msg_ids)
    return st


def _serialize_codex_state(st: dict) -> dict:
    out = dict(st)
    out["session_days"] = sorted(st["session_days"])
    return out


def _deserialize_codex_state(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    for k in ("size", "mtime_ns", "offset", "prefix_len", "boundary_len"):
        if not _is_nonneg_int(raw.get(k)):
            return None
    for k in ("prefix_hash", "boundary_hash"):
        if not isinstance(raw.get(k), str):
            return None

    required_opt = ("previous_usage", "session_has_usage", "session_days", "session_model", "last_pricing_model", "last_plan")
    if not all(k in raw for k in required_opt):
        return None
    if not isinstance(raw["session_has_usage"], bool):
        return None
    for k in ("session_model", "last_pricing_model", "last_plan"):
        if raw[k] is not None and not isinstance(raw[k], str):
            return None

    prev_u = raw["previous_usage"]
    if prev_u is not None:
        if not isinstance(prev_u, dict) or not all(
            _is_nonneg_int(prev_u.get(k)) for k in ("input", "output", "reasoning", "cached", "tokens")
        ):
            return None

    session_days = raw["session_days"]
    if not isinstance(session_days, list) or not all(isinstance(d, str) for d in session_days):
        return None

    totals = raw.get("totals")
    if not isinstance(totals, dict):
        return None
    for k in ("input", "output", "reasoning", "cached", "tokens", "sessions"):
        if not _is_nonneg_int(totals.get(k)):
            return None
    if not _is_finite_num(totals.get("cost")):
        return None

    by_day = raw.get("by_day")
    if not isinstance(by_day, dict):
        return None
    for d, b in by_day.items():
        if not isinstance(d, str) or not isinstance(b, dict):
            return None
        for k in ("input", "output", "reasoning", "cached", "tokens", "sessions"):
            if not _is_nonneg_int(b.get(k)):
                return None
        if not _is_finite_num(b.get("cost")):
            return None

    by_model = raw.get("by_model")
    if not isinstance(by_model, dict):
        return None
    for m, mb in by_model.items():
        if not isinstance(m, str) or not isinstance(mb, dict):
            return None
        for k in ("input", "output", "reasoning", "cached", "tokens", "messages"):
            if not _is_nonneg_int(mb.get(k)):
                return None
        if not _is_finite_num(mb.get("cost")):
            return None

    rate_buckets = raw.get("rate_buckets")
    if not isinstance(rate_buckets, dict):
        return None
    for rk, rv in rate_buckets.items():
        if not (isinstance(rk, str) and isinstance(rv, list) and len(rv) == 2 and _is_finite_num(rv[0]) and isinstance(rv[1], dict)):
            return None
        try:
            datetime.fromtimestamp(rv[0], tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None

    st = dict(raw)
    st["session_days"] = set(session_days)
    return st


class UsageCollector:
    """Stat-gated, append-aware incremental collector for Claude & Codex logs."""

    def __init__(
        self,
        claude_projects: Path | None = None,
        codex_sessions: Path | None = None,
        cache_path: Path | None = None,
        ratelimit_cache_path: Path | None = None,
    ) -> None:
        self._claude_projects = claude_projects
        self._codex_sessions = codex_sessions
        self._cache_path = cache_path
        self._ratelimit_cache_path = ratelimit_cache_path
        self._claude_files: dict[str, dict] = {}
        self._codex_files: dict[str, dict] = {}
        self._claude_generation = 0
        self._claude_dedup_generation = -1
        self._claude_dedup_cache: dict[str, dict] = {}
        self._cache_initialized = False
        self._cache_rewrite_needed = False
        self._env_sig: tuple[str, str] | None = None
        self._rl_stat: tuple[int, int] | None = None
        self._rl_plan: dict = {}
        self.last_stats: dict = {}

    def _roots(self) -> tuple[Path, Path]:
        c_root = self._claude_projects if self._claude_projects is not None else CLAUDE_PROJECTS
        x_root = self._codex_sessions if self._codex_sessions is not None else CODEX_SESSIONS
        return Path(c_root), Path(x_root)

    def _new_stats(self) -> dict:
        return {
            "files_seen": 0,
            "files_skipped_idle": 0,
            "files_incremental": 0,
            "files_full_rescanned": 0,
            "files_removed": 0,
            "bytes_read": 0,
            "lines_scanned": 0,
            "lines_json_parsed": 0,
            "malformed_lines": 0,
            "cache_loaded": False,
            "cache_saved": False,
        }

    def _ensure_env_current(self, now_local: datetime) -> None:
        sig = (_prices_signature(), _tz_signature(now_local))
        if self._env_sig is not None and self._env_sig != sig:
            self._claude_files.clear()
            self._codex_files.clear()
            self._claude_dedup_cache.clear()
            self._claude_generation += 1
            self._claude_dedup_generation = -1
            self._cache_rewrite_needed = self._cache_path is not None
        self._env_sig = sig

    def _maybe_load_cache(self, stats: dict, now_local: datetime) -> None:
        self._ensure_env_current(now_local)
        if self._cache_initialized or self._cache_path is None:
            self._cache_initialized = True
            return
        self._cache_initialized = True
        if not self._cache_path.exists():
            return

        def _reject() -> None:
            self._claude_files.clear()
            self._codex_files.clear()
            self._claude_dedup_cache.clear()
            self._claude_generation += 1
            self._claude_dedup_generation = -1
            self._cache_rewrite_needed = True

        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, RecursionError):
            _reject()
            return
        if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
            _reject()
            return
        c_root, x_root = self._roots()
        prices_hash, tz_sig = self._env_sig or (_prices_signature(), _tz_signature(now_local))
        if (
            data.get("claude_root") != str(c_root)
            or data.get("codex_root") != str(x_root)
            or data.get("prices_hash") != prices_hash
            or data.get("tz_sig") != tz_sig
        ):
            _reject()
            return

        raw_c = data.get("claude_files")
        raw_x = data.get("codex_files")
        if not isinstance(raw_c, dict) or not isinstance(raw_x, dict):
            _reject()
            return

        c_loaded: dict[str, dict] = {}
        for p, raw in raw_c.items():
            if not isinstance(p, str):
                _reject()
                return
            st = _deserialize_claude_state(raw, p)
            if st is None:
                _reject()
                return
            c_loaded[p] = st

        x_loaded: dict[str, dict] = {}
        for p, raw in raw_x.items():
            if not isinstance(p, str):
                _reject()
                return
            st = _deserialize_codex_state(raw)
            if st is None:
                _reject()
                return
            x_loaded[p] = st

        self._claude_files = c_loaded
        self._codex_files = x_loaded
        self._claude_dedup_cache.clear()
        self._claude_generation += 1
        self._claude_dedup_generation = -1
        stats["cache_loaded"] = True

    def _save_cache(self, stats: dict, now_local: datetime) -> None:
        if self._cache_path is None:
            return
        c_root, x_root = self._roots()
        prices_hash, tz_sig = self._env_sig or (_prices_signature(), _tz_signature(now_local))
        payload = {
            "version": CACHE_VERSION,
            "claude_root": str(c_root),
            "codex_root": str(x_root),
            "prices_hash": prices_hash,
            "tz_sig": tz_sig,
            "claude_files": {p: _serialize_claude_state(st) for p, st in self._claude_files.items()},
            "codex_files": {p: _serialize_codex_state(st) for p, st in self._codex_files.items()},
        }
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_name(f".{self._cache_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, self._cache_path)
            self._cache_rewrite_needed = False
            stats["cache_saved"] = True
        except OSError:
            pass

    def _sync_claude_files(self, c_root: Path, now_local: datetime, stats: dict) -> tuple[bool, bool]:
        """Returns (found, dirty)."""
        if not c_root.exists():
            dirty = bool(self._claude_files)
            stats["files_removed"] += len(self._claude_files)
            self._claude_files.clear()
            return False, dirty

        discovered = _iter_matching_files(c_root, suffix=".jsonl")
        seen_paths: set[str] = set()
        dirty = False
        recent_keep_cut = (now_local - timedelta(days=RECENT_EVENT_RETENTION_DAYS)).timestamp()

        for path_str, cur_size, cur_mtime_ns in discovered:
            seen_paths.add(path_str)
            stats["files_seen"] += 1
            prev = self._claude_files.get(path_str)

            if prev is not None and prev["size"] == cur_size and prev["mtime_ns"] == cur_mtime_ns:
                stats["files_skipped_idle"] += 1
                continue

            try:
                with open(path_str, "rb") as fh:
                    # Only append-scan when the file actually grew; an mtime change
                    # with equal or smaller size triggers a full rescan (catches
                    # truncation and equal-length interior edits).
                    can_append = (
                        prev is not None
                        and cur_size > prev["size"]
                        and cur_size >= prev["offset"]
                        and _verify_append_safe(
                            fh,
                            prev["offset"],
                            prev["prefix_len"],
                            prev["prefix_hash"],
                            prev["boundary_len"],
                            prev["boundary_hash"],
                            stats,
                        )
                    )
                    if can_append:
                        state = _clone_claude_state(prev)
                        start_offset = prev["offset"]
                        prev_offset = prev["offset"]
                        prev_plen = prev["prefix_len"]
                        prev_phash = prev["prefix_hash"]
                        was_incremental = True
                    else:
                        state = _empty_claude_file_state(path_str)
                        start_offset = 0
                        prev_offset = 0
                        prev_plen = 0
                        prev_phash = ""
                        was_incremental = False

                    records, new_offset = _iter_records_from_fh(fh, start_offset, _CLAUDE_NEEDLES, stats)
                    for rec in records:
                        _apply_claude_record(rec, state, recent_keep_cut, stats=stats)

                    p_len, p_hash, b_len, b_hash = _compute_fingerprints(
                        fh, new_offset, prev_offset, prev_plen, prev_phash, stats,
                    )
                    state["size"] = cur_size
                    state["mtime_ns"] = cur_mtime_ns
                    state["offset"] = new_offset
                    state["prefix_len"] = p_len
                    state["prefix_hash"] = p_hash
                    state["boundary_len"] = b_len
                    state["boundary_hash"] = b_hash
                    # Commit atomically only after records and fingerprints succeed.
                    self._claude_files[path_str] = state
                    if was_incremental:
                        stats["files_incremental"] += 1
                    else:
                        stats["files_full_rescanned"] += 1
                    dirty = True
            except OSError:
                continue

        removed = [p for p in self._claude_files if p not in seen_paths]
        if removed:
            dirty = True
            stats["files_removed"] += len(removed)
            for p in removed:
                del self._claude_files[p]
                self._claude_dedup_cache.pop(p, None)

        if dirty:
            self._claude_generation += 1

        return True, dirty

    def _aggregate_claude(self, found: bool, now_local: datetime, stats: dict) -> dict:
        totals = {
            "input": 0, "output": 0, "cache_w": 0, "cache_r": 0,
            "cost": 0.0, "messages": 0, "sessions": set(),
        }
        if not found:
            return {
                "by_day": {},
                "totals": _finalise_totals(totals),
                "windows": {"claude_5h_tokens": 0, "claude_week_tokens": 0},
                "found": False,
            }

        by_day: dict[str, dict] = defaultdict(lambda: {
            "input": 0, "output": 0, "cache_w": 0, "cache_r": 0,
            "cost": 0.0, "messages": 0, "by_model": defaultdict(int),
        })
        by_model: dict[str, dict] = defaultdict(lambda: {
            "input": 0, "output": 0, "cache_w": 0, "cache_r": 0, "cost": 0.0, "messages": 0,
        })
        by_project: dict[str, dict] = defaultdict(lambda: {"tokens": 0, "cost": 0.0, "messages": 0})
        heatmap: dict[tuple[int, int], int] = defaultdict(int)
        tool_use: dict[str, int] = defaultdict(int)

        today_date = now_local.date()
        burn_cut_ep = (now_local - timedelta(minutes=60)).timestamp()
        cut_5h_ep = (now_local - timedelta(hours=5)).timestamp()
        cut_7d_ep = (now_local - timedelta(days=7)).timestamp()
        recent_keep_cut = (now_local - timedelta(days=RECENT_EVENT_RETENTION_DAYS)).timestamp()

        burn_tokens = 0
        burn_cost = 0.0
        claude_5h_tokens = 0
        claude_week_tokens = 0

        # Precompute the 7 valid heatmap date strings -> day_offset
        heatmap_days = {
            (today_date - timedelta(days=d)).strftime("%Y-%m-%d"): d
            for d in range(7)
        }

        dedup_fresh = (self._claude_dedup_generation == self._claude_generation)
        new_dedup_cache: dict[str, dict] = {}
        dedup_error = False
        global_seen_ids: set[str] = set()

        for path_str in sorted(self._claude_files):
            st = self._claude_files[path_str]
            if dedup_fresh:
                src = self._claude_dedup_cache.get(path_str, st)
            else:
                file_ids: set[str] = st["msg_ids"]
                if file_ids and not file_ids.isdisjoint(global_seen_ids):
                    dedup_state = _empty_claude_file_state(path_str)
                    trial_seen = set(global_seen_ids)
                    try:
                        with open(path_str, "rb") as fh:
                            records, _ = _iter_records_from_fh(fh, 0, _CLAUDE_NEEDLES, stats)
                        for rec in records:
                            _apply_claude_record(
                                rec, dedup_state, recent_keep_cut,
                                external_seen_ids=trial_seen, stats=stats,
                            )
                        global_seen_ids = trial_seen
                        new_dedup_cache[path_str] = dedup_state
                        src = dedup_state
                    except OSError:
                        dedup_error = True
                        fallback = self._claude_dedup_cache.get(path_str)
                        if fallback is not None:
                            new_dedup_cache[path_str] = fallback
                            src = fallback
                        else:
                            continue
                else:
                    global_seen_ids.update(file_ids)
                    src = st

            for day, b in src["by_day"].items():
                dst = by_day[day]
                dst["input"] += b["input"]
                dst["output"] += b["output"]
                dst["cache_w"] += b["cache_w"]
                dst["cache_r"] += b["cache_r"]
                dst["cost"] += b["cost"]
                dst["messages"] += b["messages"]
                dst_bm = dst["by_model"]
                for fam, tok in b["by_model"].items():
                    dst_bm[fam] += tok

            for fam, mb in src["by_model"].items():
                dst_m = by_model[fam]
                dst_m["input"] += mb["input"]
                dst_m["output"] += mb["output"]
                dst_m["cache_w"] += mb["cache_w"]
                dst_m["cache_r"] += mb["cache_r"]
                dst_m["cost"] += mb["cost"]
                dst_m["messages"] += mb["messages"]

            pt = src["project_totals"]
            if pt["messages"]:
                pb = by_project[src["project_short"]]
                pb["tokens"] += pt["tokens"]
                pb["cost"] += pt["cost"]
                pb["messages"] += pt["messages"]

            for name, cnt in src["tool_use"].items():
                tool_use[name] += cnt

            for dh_key, tok in src["by_day_hour"].items():
                day_str, hour_str = dh_key.split("|", 1)
                day_offset = heatmap_days.get(day_str)
                if day_offset is not None:
                    heatmap[(day_offset, int(hour_str))] += tok

            max_ts = src["max_ts"]
            if max_ts is not None and max_ts >= cut_7d_ep:
                for ep, tok, cost in src["recent_events"]:
                    if ep >= cut_7d_ep:
                        claude_week_tokens += tok
                        if ep >= cut_5h_ep:
                            claude_5h_tokens += tok
                            if ep >= burn_cut_ep:
                                burn_tokens += tok
                                burn_cost += cost

            ft = src["totals"]
            totals["input"] += ft["input"]
            totals["output"] += ft["output"]
            totals["cache_w"] += ft["cache_w"]
            totals["cache_r"] += ft["cache_r"]
            totals["cost"] += ft["cost"]
            totals["messages"] += ft["messages"]
            totals["sessions"].update(src["sessions"])

        if not dedup_fresh and not dedup_error:
            self._claude_dedup_cache = new_dedup_cache
            self._claude_dedup_generation = self._claude_generation

        by_day_out = {
            d: {**{k: v for k, v in b.items() if k != "by_model"},
                "by_model": dict(b["by_model"])}
            for d, b in by_day.items()
        }
        heatmap_grid = [[heatmap.get((d, h), 0) for h in range(24)] for d in range(7)]
        top_projects = sorted(
            ({"name": k, **v} for k, v in by_project.items()),
            key=lambda r: r["tokens"], reverse=True,
        )[:6]
        top_tools = sorted(
            ({"name": k, "count": v} for k, v in tool_use.items()),
            key=lambda r: r["count"], reverse=True,
        )[:8]

        return {
            "by_day":     by_day_out,
            "by_model":   {k: dict(v) for k, v in by_model.items()},
            "projects":   top_projects,
            "heatmap":    heatmap_grid,
            "tools":      top_tools,
            "burn": {"tokens_last_60min": burn_tokens, "cost_last_60min": burn_cost},
            "windows": {
                "claude_5h_tokens": claude_5h_tokens,
                "claude_week_tokens": claude_week_tokens,
            },
            "totals":     _finalise_totals(totals),
            "found":      True,
        }

    def _sync_codex_files(self, x_root: Path, fallback_now: datetime, stats: dict) -> tuple[bool, bool]:
        if not x_root.exists():
            dirty = bool(self._codex_files)
            stats["files_removed"] += len(self._codex_files)
            self._codex_files.clear()
            return False, dirty

        discovered = _iter_matching_files(x_root, suffix=".jsonl", prefix="rollout-")
        seen_paths: set[str] = set()
        dirty = False

        for path_str, cur_size, cur_mtime_ns in discovered:
            seen_paths.add(path_str)
            stats["files_seen"] += 1
            prev = self._codex_files.get(path_str)

            if prev is not None and prev["size"] == cur_size and prev["mtime_ns"] == cur_mtime_ns:
                stats["files_skipped_idle"] += 1
                continue

            try:
                with open(path_str, "rb") as fh:
                    can_append = (
                        prev is not None
                        and cur_size > prev["size"]
                        and cur_size >= prev["offset"]
                        and _verify_append_safe(
                            fh,
                            prev["offset"],
                            prev["prefix_len"],
                            prev["prefix_hash"],
                            prev["boundary_len"],
                            prev["boundary_hash"],
                            stats,
                        )
                    )
                    if can_append:
                        state = _clone_codex_state(prev)
                        start_offset = prev["offset"]
                        prev_offset = prev["offset"]
                        prev_plen = prev["prefix_len"]
                        prev_phash = prev["prefix_hash"]
                        was_incremental = True
                    else:
                        state = _empty_codex_file_state()
                        start_offset = 0
                        prev_offset = 0
                        prev_plen = 0
                        prev_phash = ""
                        was_incremental = False

                    records, new_offset = _iter_records_from_fh(fh, start_offset, _CODEX_NEEDLES, stats)
                    for rec in records:
                        _apply_codex_record(rec, state, fallback_now, stats=stats)

                    p_len, p_hash, b_len, b_hash = _compute_fingerprints(
                        fh, new_offset, prev_offset, prev_plen, prev_phash, stats,
                    )
                    state["size"] = cur_size
                    state["mtime_ns"] = cur_mtime_ns
                    state["offset"] = new_offset
                    state["prefix_len"] = p_len
                    state["prefix_hash"] = p_hash
                    state["boundary_len"] = b_len
                    state["boundary_hash"] = b_hash
                    # Commit atomically only after records and fingerprints succeed.
                    self._codex_files[path_str] = state
                    if was_incremental:
                        stats["files_incremental"] += 1
                    else:
                        stats["files_full_rescanned"] += 1
                    dirty = True
            except OSError:
                continue

        removed = [p for p in self._codex_files if p not in seen_paths]
        if removed:
            dirty = True
            stats["files_removed"] += len(removed)
            for p in removed:
                del self._codex_files[p]

        return True, dirty

    def _aggregate_codex(self, found: bool) -> dict:
        totals = {
            "input": 0, "output": 0, "reasoning": 0, "cached": 0,
            "tokens": 0, "cost": 0.0, "sessions": 0, "plan": None,
            "model": None, "pricing_model": None,
        }
        if not found:
            return {"by_day": {}, "totals": totals, "rate_limits": None, "found": False}

        by_day: dict[str, dict] = defaultdict(lambda: {
            "input": 0, "output": 0, "reasoning": 0, "cached": 0, "tokens": 0,
            "cost": 0.0, "sessions": 0,
        })
        by_model: dict[str, dict] = defaultdict(lambda: {
            "input": 0, "output": 0, "reasoning": 0, "cached": 0, "tokens": 0,
            "cost": 0.0, "messages": 0,
        })
        rate_candidates: list[tuple[datetime, dict]] = []

        for path_str in sorted(self._codex_files):
            st = self._codex_files[path_str]
            for day, b in st["by_day"].items():
                dst = by_day[day]
                for key in ("input", "output", "reasoning", "cached", "tokens", "sessions"):
                    dst[key] += b[key]
                dst["cost"] += b["cost"]

            for model_name, mb in st["by_model"].items():
                dst_m = by_model[model_name]
                for key in ("input", "output", "reasoning", "cached", "tokens", "messages"):
                    dst_m[key] += mb[key]
                dst_m["cost"] += mb["cost"]

            ft = st["totals"]
            for key in ("input", "output", "reasoning", "cached", "tokens", "sessions"):
                totals[key] += ft[key]
            totals["cost"] += ft["cost"]

            if st["last_pricing_model"]:
                totals["pricing_model"] = st["last_pricing_model"]
            if st["last_plan"]:
                totals["plan"] = st["last_plan"]
            if st["session_has_usage"] and st["session_model"]:
                totals["model"] = st["session_model"]

            for ts_ep, rl in st["rate_buckets"].values():
                rate_candidates.append((datetime.fromtimestamp(ts_ep, tz=timezone.utc), rl))

        latest_rate, latest_rate_at = merge_codex_rate_limits(rate_candidates)
        if latest_rate:
            totals["plan"] = latest_rate.get("plan_type") or totals["plan"]

        return {
            "by_day": dict(by_day),
            "by_model": {k: dict(v) for k, v in by_model.items()},
            "totals": totals,
            "rate_limits": latest_rate,
            "rate_limits_at": latest_rate_at.isoformat() if latest_rate_at else None,
            "found": True,
        }

    def scan_claude(self, now: datetime | None = None) -> dict:
        now_local = now.astimezone() if now is not None else datetime.now().astimezone()
        stats = self._new_stats()
        self._maybe_load_cache(stats, now_local)
        c_root, _ = self._roots()
        found, dirty = self._sync_claude_files(c_root, now_local, stats)
        if dirty or self._cache_rewrite_needed:
            self._save_cache(stats, now_local)
        self.last_stats = stats
        return self._aggregate_claude(found, now_local, stats)

    def scan_codex(self, now: datetime | None = None) -> dict:
        now_local = now.astimezone() if now is not None else datetime.now().astimezone()
        fallback_now = now_local.astimezone(timezone.utc)
        stats = self._new_stats()
        self._maybe_load_cache(stats, now_local)
        _, x_root = self._roots()
        found, dirty = self._sync_codex_files(x_root, fallback_now, stats)
        if dirty or self._cache_rewrite_needed:
            self._save_cache(stats, now_local)
        self.last_stats = stats
        return self._aggregate_codex(found)

    def _read_ratelimit_plan(self) -> dict:
        cache = (
            self._ratelimit_cache_path
            if self._ratelimit_cache_path is not None
            else Path(gettempdir()) / "claude_ratelimits.json"
        )
        try:
            st = cache.stat()
        except OSError:
            self._rl_stat = None
            self._rl_plan = {}
            return {}
        sig = (st.st_size, st.st_mtime_ns)
        if self._rl_stat == sig:
            return dict(self._rl_plan)
        plan: dict = {}
        try:
            d = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in (
                    "anthropic-ratelimit-unified-5h-utilization",
                    "anthropic-ratelimit-unified-7d-utilization",
                    "anthropic-ratelimit-unified-5h-reset",
                    "anthropic-ratelimit-unified-7d-reset",
                ):
                    if k in d:
                        plan[k.replace("anthropic-ratelimit-unified-", "")] = d[k]
        except Exception:
            plan = {}
        self._rl_stat = sig
        self._rl_plan = plan
        return dict(plan)

    def collect(self, now: datetime | None = None) -> dict:
        now_local = now.astimezone() if now is not None else datetime.now().astimezone()
        fallback_now = now_local.astimezone(timezone.utc)
        stats = self._new_stats()
        self._maybe_load_cache(stats, now_local)
        c_root, x_root = self._roots()

        c_found, c_dirty = self._sync_claude_files(c_root, now_local, stats)
        x_found, x_dirty = self._sync_codex_files(x_root, fallback_now, stats)
        if c_dirty or x_dirty or self._cache_rewrite_needed:
            self._save_cache(stats, now_local)

        claude = self._aggregate_claude(c_found, now_local, stats)
        codex = self._aggregate_codex(x_found)
        self.last_stats = stats
        return build_view(
            claude,
            codex,
            now=now_local,
            ratelimit_cache_path=self._ratelimit_cache_path,
            claude_plan=self._read_ratelimit_plan(),
        )


# ---------- Backwards-compatible module functions ----------

def scan_claude(now: datetime | None = None) -> dict:
    """Walk ~/.claude/projects/**/*.jsonl, sum usage by day/model/project/hour."""
    collector = UsageCollector(claude_projects=CLAUDE_PROJECTS, codex_sessions=CODEX_SESSIONS)
    return collector.scan_claude(now=now)


def scan_codex(now: datetime | None = None) -> dict:
    """Scan Codex rollout JSONL sessions and compute cumulative usage deltas."""
    collector = UsageCollector(claude_projects=CLAUDE_PROJECTS, codex_sessions=CODEX_SESSIONS)
    return collector.scan_codex(now=now)


# ---------- Render ----------

def fmt_num(n: float) -> str:
    n = float(n)
    if n >= 1_000_000_000:
        return f"{n/1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n/1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n/1_000:.1f}k"
    return f"{n:.0f}"


def fmt_money(n: float) -> str:
    return f"${n:,.2f}"


def claude_window_tokens(hours: float, now: datetime | None = None) -> int:
    """Sum Claude tokens (input+output+cache) over the last N hours from JSONLs."""
    now_local = now.astimezone() if now is not None else datetime.now().astimezone()
    cut = now_local - timedelta(hours=hours)
    total = 0
    seen_ids: set[str] = set()
    if not CLAUDE_PROJECTS.exists():
        return 0
    stats = {"bytes_read": 0, "lines_scanned": 0, "lines_json_parsed": 0, "malformed_lines": 0}
    for path_str, _size, _mtime_ns in _iter_matching_files(CLAUDE_PROJECTS, suffix=".jsonl"):
        try:
            with open(path_str, "rb") as fh:
                records, _ = _iter_records_from_fh(fh, 0, (b'"usage"',), stats)
        except OSError:
            continue
        for rec in records:
            msg = rec.get("message")
            if not isinstance(msg, dict):
                continue
            usage = msg.get("usage")
            if not isinstance(usage, dict) or not usage:
                continue
            ts = parse_ts(rec.get("timestamp"))
            if not ts or ts.astimezone() < cut:
                continue
            mid = msg.get("id")
            if isinstance(mid, str) and mid:
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
            total += (as_int(usage.get("input_tokens"))
                      + as_int(usage.get("output_tokens"))
                      + as_int(usage.get("cache_creation_input_tokens"))
                      + as_int(usage.get("cache_read_input_tokens")))
    return total


def build_view(
    claude: dict,
    codex: dict,
    now: datetime | None = None,
    ratelimit_cache_path: Path | None = None,
    claude_plan: dict | None = None,
) -> dict:
    now_local = now.astimezone() if now is not None else datetime.now().astimezone()
    today = now_local.strftime("%Y-%m-%d")
    week_cut = (now_local - timedelta(days=6)).date()
    days_7 = [(now_local - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]

    c_today = claude["by_day"].get(today, {})
    x_today = codex["by_day"].get(today, {})

    def claude_sum(day_dict: dict, key: str) -> float:
        return float(day_dict.get(key, 0) or 0)

    # 7-day series for sparklines
    def series(by_day: dict, key: str) -> list[float]:
        return [float(by_day.get(d, {}).get(key, 0) or 0) for d in days_7]

    week_claude_cost = sum(
        float(b.get("cost", 0))
        for d, b in claude["by_day"].items()
        if datetime.fromisoformat(d).date() >= week_cut
    )
    week_codex_tokens = sum(
        b.get("tokens", b.get("input", 0) + b.get("output", 0))
        for d, b in codex["by_day"].items()
        if datetime.fromisoformat(d).date() >= week_cut
    )
    week_codex_cost = sum(
        float(b.get("cost", 0))
        for d, b in codex["by_day"].items()
        if datetime.fromisoformat(d).date() >= week_cut
    )

    # Sliding-window usage: reuse single-pass collector results when present to
    # avoid rescanning all Claude JSONLs twice more.
    c_windows = claude.get("windows")
    if isinstance(c_windows, dict) and "claude_5h_tokens" in c_windows and "claude_week_tokens" in c_windows:
        claude_5h = c_windows["claude_5h_tokens"]
        claude_week = c_windows["claude_week_tokens"]
    else:
        claude_5h = claude_window_tokens(5, now=now_local)
        claude_week = claude_window_tokens(24 * 7, now=now_local)

    # Plan-aware %s from probe_claude.py (cached). Best-effort.
    if claude_plan is None:
        claude_plan = {}
        try:
            cache = ratelimit_cache_path if ratelimit_cache_path is not None else (Path(gettempdir()) / "claude_ratelimits.json")
            if cache.exists():
                d = json.loads(cache.read_text(encoding="utf-8"))
                if isinstance(d, dict):
                    for k in ("anthropic-ratelimit-unified-5h-utilization",
                              "anthropic-ratelimit-unified-7d-utilization",
                              "anthropic-ratelimit-unified-5h-reset",
                              "anthropic-ratelimit-unified-7d-reset"):
                        if k in d:
                            claude_plan[k.replace("anthropic-ratelimit-unified-", "")] = d[k]
        except Exception:
            pass

    # Per-day richer rows for the dashboard tables.
    daily_table = []
    codex_daily_table = []
    for d in days_7:
        b = claude["by_day"].get(d, {})
        daily_table.append({
            "date":     d,
            "tokens":   (b.get("input", 0) + b.get("output", 0)
                         + b.get("cache_w", 0) + b.get("cache_r", 0)),
            "input":    b.get("input", 0),
            "output":   b.get("output", 0),
            "cache_r":  b.get("cache_r", 0),
            "cost":     b.get("cost", 0.0),
            "messages": b.get("messages", 0),
        })
        xb = codex["by_day"].get(d, {})
        codex_daily_table.append({
            "date":      d,
            "tokens":    xb.get("tokens", xb.get("input", 0) + xb.get("output", 0)),
            "input":     xb.get("input", 0),
            "output":    xb.get("output", 0),
            "cached":    xb.get("cached", 0),
            "reasoning": xb.get("reasoning", 0),
            "cost":      xb.get("cost", 0.0),
            "sessions":  xb.get("sessions", 0),
        })

    return {
        "generated_at": now_local.strftime("%a %b %d · %I:%M %p"),
        "today_label": today,
        "windows": {
            "claude_5h_tokens":   claude_5h,
            "claude_week_tokens": claude_week,
            "claude_plan":        claude_plan,
        },
        "claude": {
            "found": claude["found"],
            "today": {
                "tokens": claude_sum(c_today, "input") + claude_sum(c_today, "output")
                          + claude_sum(c_today, "cache_w") + claude_sum(c_today, "cache_r"),
                "input": claude_sum(c_today, "input"),
                "output": claude_sum(c_today, "output"),
                "cache_r": claude_sum(c_today, "cache_r"),
                "cache_w": claude_sum(c_today, "cache_w"),
                "cost": claude_sum(c_today, "cost"),
                "messages": int(c_today.get("messages", 0) or 0),
            },
            "totals":      claude["totals"],
            "by_model":    claude.get("by_model", {}),
            "projects":    claude.get("projects", []),
            "heatmap":     claude.get("heatmap", []),
            "tools":       claude.get("tools", []),
            "burn":        claude.get("burn", {}),
            "daily":       daily_table,
            "week_cost":   week_claude_cost,
            "series_cost": series(claude["by_day"], "cost"),
            "series_tokens": [r["tokens"] for r in daily_table],
        },
        "codex": {
            "found": codex["found"],
            "today": {
                "tokens": float(x_today.get("tokens", x_today.get("input", 0) + x_today.get("output", 0))),
                "input": float(x_today.get("input", 0)),
                "output": float(x_today.get("output", 0)),
                "reasoning": float(x_today.get("reasoning", 0)),
                "cached": float(x_today.get("cached", 0)),
                "cost": float(x_today.get("cost", 0)),
                "sessions": int(x_today.get("sessions", 0) or 0),
            },
            "totals": codex["totals"],
            "by_model": codex.get("by_model", {}),
            "rate_limits": codex.get("rate_limits"),
            "rate_limits_at": codex.get("rate_limits_at"),
            "daily": codex_daily_table,
            "week_tokens": week_codex_tokens,
            "week_cost": week_codex_cost,
            "series_tokens": series(codex["by_day"], "tokens"),
            "series_cost": series(codex["by_day"], "cost"),
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true",
                    help="Emit compact machine-readable JSON.")
    ap.add_argument("--summary", action="store_true",
                    help="Print a short human-readable summary.")
    ap.add_argument("--no-cache", action="store_true",
                    help="Disable the persistent incremental file-summary cache.")
    ap.add_argument("--cache-path", type=Path, default=None,
                    help="Override path for the persistent incremental cache.")
    args = ap.parse_args()

    cache_path = None if args.no_cache else (args.cache_path or DEFAULT_CACHE_PATH)
    collector = UsageCollector(
        claude_projects=CLAUDE_PROJECTS,
        codex_sessions=CODEX_SESSIONS,
        cache_path=cache_path,
    )
    view = collector.collect()

    if args.json:
        sys.stdout.write(json.dumps(view, default=str))
        return 0

    if args.summary:
        print(f"  Claude today: {fmt_num(view['claude']['today']['tokens'])} tokens · "
              f"{fmt_money(view['claude']['today']['cost'])}")
        print(f"  Codex today:  {fmt_num(view['codex']['today']['tokens'])} tokens · "
              f"{fmt_money(view['codex']['today']['cost'])} · "
              f"{view['codex']['today']['sessions']} sessions")
    else:
        print(json.dumps(view, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
