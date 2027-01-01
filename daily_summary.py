"""One offline, aggregate-only report from an explicit directory of sanitized fixtures."""

from __future__ import annotations

import argparse
import json
import os
import stat
from datetime import date, datetime
from pathlib import Path
from typing import Iterable

from usage_math import (
    CLAUDE_PRICES, CODEX_PRICES, claude_estimated_cost,
    codex_estimated_cost, codex_usage_delta, codex_usage_totals,
)

# A stream represents one file. Date conversion happens at the input boundary.
Row = tuple[date | None, dict]
BASE = ("input_tokens", "output_tokens")
CLAUDE = BASE + ("cache_creation_input_tokens", "cache_read_input_tokens")
CODEX = BASE + ("cached_input_tokens", "reasoning_output_tokens", "total_tokens")


def _valid(usage, keys) -> bool:
    if not isinstance(usage, dict) or not all(k in usage for k in BASE):
        return False
    for key in keys:
        value = usage.get(key, 0)
        if type(value) is not int or not 0 <= value < 2**63:
            return False
    return keys != CODEX or usage.get("cached_input_tokens", 0) <= usage["input_tokens"]


def _text(value) -> str:
    return value.lower() if isinstance(value, str) else ""


def _usage_for_day(day: date, rows: Iterable[Row], seen: set[str]):
    """Yield provider, input, output and optional estimate, or None for a bad row."""
    previous = price = None
    for when, rec in rows:
        kind = rec.get("type")
        if not rec:
            yield None
        elif kind == "assistant":
            msg = rec.get("message")
            usage = msg.get("usage") if isinstance(msg, dict) else None
            if when is None or not _valid(usage, CLAUDE):
                yield None
                continue
            mid = msg.get("id")
            if isinstance(mid, str) and mid:
                if mid in seen:
                    continue
                seen.add(mid)
            if when != day:
                continue
            inp, out, write, read = (usage.get(k, 0) for k in CLAUDE)
            parts = _text(msg.get("model")).split("-")
            rate = next((v for k, v in CLAUDE_PRICES.items() if k in parts), None)
            cost = claude_estimated_cost(inp, out, write, read, rate) if rate else None
            yield "claude", inp + write + read, out, cost
        elif kind == "turn_context":
            payload = rec.get("payload")
            model = payload.get("model") if isinstance(payload, dict) else None
            price = CODEX_PRICES.get(_text(model))
        elif kind == "event_msg":
            payload = rec.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            info = payload.get("info")
            usage = info.get("total_token_usage") if isinstance(info, dict) else None
            if usage is None and isinstance(payload.get("rate_limits"), dict):
                continue
            if when is None or not _valid(usage, CODEX):
                yield None
                continue
            # Advance even before midnight so only the day's increase is counted.
            current = codex_usage_totals(usage)
            delta = codex_usage_delta(current, previous)
            previous = current
            if when == day and (delta["input"] or delta["output"]):
                cost = codex_estimated_cost(delta, price) if price else None
                yield "codex", delta["input"], delta["output"], cost


def summarize_day(day: date, streams: Iterable[Iterable[Row]]) -> dict:
    """Aggregate local-dated fixtures without modifying them or retaining event content."""
    seen = set()
    messages = sessions = invalid = unpriced = 0
    claude_in = claude_out = codex_in = codex_out = 0
    estimate = 0.0
    for rows in streams:
        active_session = False
        for usage in _usage_for_day(day, rows, seen):
            if usage is None:
                invalid += 1
                continue
            provider, inp, out, cost = usage
            if provider == "claude":
                messages += 1
                claude_in += inp
                claude_out += out
            else:
                active_session = True
                codex_in += inp
                codex_out += out
            if cost is None:
                unpriced += 1
            else:
                estimate += cost
        sessions += int(active_session)

    return {
        "local_date": day.isoformat(),
        "claude": {"messages": messages, "input_tokens": claude_in, "output_tokens": claude_out},
        "codex": {"sessions": sessions, "input_tokens": codex_in, "output_tokens": codex_out},
        "total_tokens": claude_in + claude_out + codex_in + codex_out,
        "estimated_api_value_usd": None if unpriced else round(estimate, 9),
        "unpriced_usage_records": unpriced,
        "actual_billed_usd": None,
        "invalid_rows_in_files": invalid,
    }


def _rows(path: Path) -> Iterable[Row]:
    with path.open("rb") as source:
        for line in source:
            if not line.strip():
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
            except (ValueError, RecursionError):
                rec = None
            if not isinstance(rec, dict):
                yield None, {}
                continue
            try:
                stamp = datetime.fromisoformat(rec.get("timestamp"))
                when = stamp.astimezone().date() if stamp.tzinfo else stamp.date()
            except (TypeError, ValueError, OverflowError, OSError):
                when = None
            yield when, rec


def _plain_stat(path: Path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError
    return info


def fixture_streams(directory: str) -> Iterable[Iterable[Row]]:
    """Read flat fixtures only. Never resolve links, scan profiles or use default roots."""
    if not directory.strip() or directory.startswith(("\\\\", "//")):
        raise ValueError
    path = Path(directory)
    if ".." in path.parts or (path.drive and not path.is_absolute()):
        raise ValueError
    root = path.absolute()
    if not root.name or any(p.lower().rstrip(" .") in {".claude", ".codex"} for p in root.parts):
        raise ValueError
    if os.name == "nt":
        import ctypes
        # Reject UNC paths and mapped network drives before touching the directory.
        if root.drive.startswith("\\") or ctypes.windll.kernel32.GetDriveTypeW(root.anchor) == 4:
            raise ValueError
    for parent in reversed(root.parents):
        _plain_stat(parent)
    if not stat.S_ISDIR(_plain_stat(root).st_mode):
        raise ValueError
    files = sorted(p for p in root.iterdir() if p.suffix.lower() == ".jsonl")
    if not files:
        raise ValueError
    for file in files:
        info = _plain_stat(file)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError
        yield _rows(file)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes the offending input, which can contain personal paths.
        super().error("provide --date YYYY-MM-DD and --fixture-dir with local sanitized JSONL files")


def main(argv=None) -> int:
    parser = _Parser(
        prog="daily_summary.py", description=__doc__, allow_abbrev=False,
        epilog="USD estimates use bundled rates. Actual billing is unavailable (null).",
    )
    parser.add_argument("--date", required=True, help="Local calendar day (YYYY-MM-DD)")
    parser.add_argument("--fixture-dir", required=True, help="Flat directory of sanitized *.jsonl files")
    args = parser.parse_args(argv)
    try:
        day = date.fromisoformat(args.date)
        if day.isoformat() != args.date:
            raise ValueError
    except ValueError:
        parser.exit(2, "Use a valid calendar date in YYYY-MM-DD format.\n")
    try:
        result = summarize_day(day, fixture_streams(args.fixture_dir))
    except (ValueError, OSError):
        parser.exit(2, "Choose a local fixture directory with readable, unlinked JSONL files.\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
