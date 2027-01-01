"""Shared usage arithmetic and display rates. No collector or filesystem setup."""

from __future__ import annotations

import math

# Per-million-token list prices (USD). Conservative public figures —
# these are display estimates, not billing-grade numbers.
CLAUDE_PRICES = {
    "opus":   {"in": 15.00, "cache_w": 18.75, "cache_r": 1.50, "out": 75.00},
    "sonnet": {"in":  3.00, "cache_w":  3.75, "cache_r": 0.30, "out": 15.00},
    "haiku":  {"in":  0.80, "cache_w":  1.00, "cache_r": 0.08, "out":  4.00},
}

# OpenAI per-million-token list prices (USD). These are API-value display
# estimates, not billing-grade numbers for a ChatGPT/Codex subscription.
# Standard text rates checked 2027-01-01. See the OpenAI pricing and
# GPT-6.2 Astra model pages linked from the README. Keep the threshold with
# the table so any change to the rate calculation invalidates old summaries.
def _standard_text(inp: float, cached: float, out: float) -> dict:
    return {
        "in": inp, "cached": cached, "out": out,
        "long_above": 272_000,
        "long": {"in": 2 * inp, "cached": 2 * cached, "out": 1.5 * out},
    }


CODEX_PRICES = {
    "gpt-6.3-astra": _standard_text(8, 0.40, 40),
    "gpt-6.2-astra": _standard_text(8, 0.40, 40),
    "gpt-6.2-sol": _standard_text(2, 0.10, 10),
    "gpt-6.1-terra": _standard_text(1, 0.05, 5),
    "gpt-6-luna": _standard_text(0.10, 0.01, 0.50),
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


def as_int(v) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, float) and not math.isfinite(v):
        return 0
    try:
        return int(v or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def claude_estimated_cost(inp: int, out: int, cw: int, cr: int, price: dict) -> float:
    return (inp * price["in"] + cw * price["cache_w"] +
            cr * price["cache_r"] + out * price["out"]) / 1_000_000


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
    if name in CODEX_PRICES:
        return name, CODEX_PRICES[name]
    # Only older entries use the legacy dated-alias fallback. A different
    # variant sharing an Astra prefix may have its own rate.
    for key in sorted(CODEX_PRICES, key=len, reverse=True):
        if not key.startswith("gpt-6") and name.startswith(key + "-"):
            return key, CODEX_PRICES[key]
    return name or "unknown", None


def codex_estimated_cost(usage: dict, price: dict | None) -> float:
    if not price:
        return 0.0
    input_tokens = max(as_int(usage.get("input")), 0)
    cached_tokens = min(max(as_int(usage.get("cached")), 0), input_tokens)
    # Compare incremental input including cached tokens. Long pricing
    # applies to the full interval, including output.
    if "long_above" in price and input_tokens > price["long_above"]:
        price = price["long"]
    uncached_input = input_tokens - cached_tokens
    output_tokens = max(as_int(usage.get("output")), 0)
    return (
        uncached_input * price["in"]
        + cached_tokens * price["cached"]
        + output_tokens * price["out"]
    ) / 1_000_000
