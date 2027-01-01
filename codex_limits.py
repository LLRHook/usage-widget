"""Latest Codex limit windows and their independent high-water marks."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Iterable

from pace import measured_percent

WINDOWS = ("primary", "secondary")


def _reset(raw) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (0 < value <= 253402300799 and value.is_integer()):
        return None
    return int(value)


def empty_limits() -> dict:
    return {"latest": {}, "peaks": {}}


def record_limit(limits: dict, at: float, sample: dict) -> None:
    """A sample may update one window, both, or just the plan metadata."""
    latest = limits["latest"]
    peaks = limits["peaks"]
    if "plan" not in latest or at >= latest["plan"][0]:
        latest["plan"] = [at, {k: v for k, v in sample.items() if k not in WINDOWS}]
    for key in WINDOWS:
        raw = sample.get(key)
        if not isinstance(raw, dict):
            continue
        reset = _reset(raw.get("resets_at"))
        percent = measured_percent(raw.get("used_percent"))
        if reset is not None and percent is not None:
            window = f"{key}:{reset}"
            if percent > peaks.get(window, -1):
                peaks[window] = percent
        if key in latest and at < latest[key][0]:
            continue
        bucket = dict(raw)
        if percent is None:
            bucket.pop("used_percent", None)
        else:
            bucket["used_percent"] = percent
        if reset is None:
            bucket.pop("resets_at", None)
        else:
            bucket["resets_at"] = reset
        latest[key] = [at, bucket]


def merge_limits(summaries: list[dict]) -> tuple[dict | None, datetime | None]:
    """Only probe each file's peak for the winning windows, never its entire history."""
    latest = {}
    for summary in summaries:
        for key, pair in summary["latest"].items():
            if key not in latest or pair[0] >= latest[key][0]:
                latest[key] = pair
    if not latest:
        return None, None

    stamp, metadata = latest["plan"]
    result = dict(metadata)
    for key in WINDOWS:
        if key not in latest:
            continue
        bucket = dict(latest[key][1])
        reset = bucket.get("resets_at")
        if reset is not None:
            window = f"{key}:{reset}"
            peak = max(summary["peaks"].get(window, -1) for summary in summaries)
            if peak >= 0:
                bucket["used_percent"] = peak
        result[key] = bucket
    return result, datetime.fromtimestamp(stamp, tz=timezone.utc)


def merge_codex_rate_limits(candidates: Iterable[tuple[datetime, dict]]):
    limits = empty_limits()
    for at, data in candidates:
        if isinstance(data, dict):
            record_limit(limits, at.timestamp(), data)
    return merge_limits([limits])


def valid_limits(limits) -> bool:
    """A stale or damaged summary is a cache miss, never a percentage reading."""
    if not isinstance(limits, dict):
        return False
    latest, peaks = limits.get("latest"), limits.get("peaks")
    if not isinstance(latest, dict) or not isinstance(peaks, dict):
        return False
    if latest and "plan" not in latest:
        return False
    for key, pair in latest.items():
        if key not in (*WINDOWS, "plan") or not isinstance(pair, list) or len(pair) != 2:
            return False
        at, data = pair
        if type(at) not in (int, float) or not isinstance(data, dict):
            return False
        try:
            if not math.isfinite(at):
                return False
            datetime.fromtimestamp(at, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return False
        if key == "plan":
            if any(bucket in data for bucket in WINDOWS):
                return False
        else:
            if "resets_at" in data and _reset(data["resets_at"]) is None:
                return False
            if "used_percent" in data and measured_percent(data["used_percent"]) is None:
                return False
    return all(
        isinstance(key, str) and type(value) in (int, float) and 0 <= value <= 100
        for key, value in peaks.items()
    )
