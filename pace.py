"""Even usage targets. No settings, account reads or background tasks."""

from __future__ import annotations

from dataclasses import dataclass
import math


def _finite(value) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def measured_percent(value, *, fraction: bool = False) -> float | None:
    number = _finite(value)
    if number is None:
        return None
    percent = number * 100 if fraction else number
    return percent if 0 <= percent <= 100 else None


@dataclass(frozen=True)
class SessionPace:
    points: float
    seconds: float
    reaches_reset: bool

    @property
    def label(self) -> str:
        if self.points == 0:
            return "0"
        if self.points < 0.01:
            return "<0.01"
        return f"{self.points:.2f}" if self.points < 1 else f"{self.points:.1f}"


def session_pace(used_percent, seconds_to_reset, minutes: int = 60) -> SessionPace | None:
    used = measured_percent(used_percent)
    remaining = _finite(seconds_to_reset)
    if used is None or remaining is None or remaining <= 0:
        return None
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        return None
    length = minutes * 60
    available = 100 - used
    if remaining <= length:
        return SessionPace(available, remaining, True)
    return SessionPace(available * length / remaining, length, False)


def reset_label(reset_unix, now: float, used_percent=None) -> str:
    reset = _finite(reset_unix)
    if reset is None or reset <= 0:
        return ""
    seconds = reset - now
    if seconds <= 0:
        return "reset due"
    minutes = int(seconds // 60)
    if minutes < 1:
        delay = "<1m"
    elif minutes < 60:
        delay = f"{minutes}m"
    elif minutes < 1440:
        delay = f"{minutes // 60}h {minutes % 60}m"
    else:
        delay = f"{minutes // 1440}d {minutes // 60 % 24}h"
    text = f"resets in {delay}"
    pace = session_pace(used_percent, seconds)
    if pace is None:
        return text
    window = "to reset" if pace.reaches_reset else "next hour"
    return f"{text}  ·  {window} {pace.label} pts"
