"""List prices of the models connectors reach through an API, in USD per million tokens: input, output and cached input.

Copied from each provider's pricing page on PRICES_AS_OF; `connectors.<provider>.prices` in config.json overrides a
model or adds one (`{"gemini-4-neon": [3.0, 15.0, 0.15]}`). A model with no price has no cost (None), never a guess;
work on a subscription has no cost either: it spends the plan's quota, which `router stats` counts in runs.
"""

from __future__ import annotations

from ..catalog import Usage
from ..paths import read_config

PRICES_AS_OF: dict[str, str] = {"gemini": "2026-11-27", "openai": "2026-11-27"}
PER_MILLION = 1_000_000

# (input, output, cached input). Gemini's Standard tier at prompts up to 200K tokens; gemini-4-carbon and
# gemini-4-argon double on 2026-12-01 and the 3.x Flash models rise on 2027-01-01, so config.json can follow them.
PRICES: dict[str, dict[str, tuple[float, float, float]]] = {
    "gemini": {
        "gemini-4-hydrogen": (1.50, 7.50, 0.075),
        "gemini-4-neon": (3.00, 15.00, 0.15),
        "gemini-4-carbon": (2.00, 10.00, 0.10),
        "gemini-4-argon": (2.00, 10.00, 0.10),
        "gemini-3.8-flash": (0.75, 3.75, 0.075),
        "gemini-3.6-flash": (0.75, 3.75, 0.075),
        "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
        "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
        "gemini-2.5-flash-lite": (0.10, 0.40, 0.01),
    },
    "openai": {
        "gpt-6.2-astra": (8.00, 40.00, 0.40),
        "gpt-6.2-sol": (2.00, 10.00, 0.10),
        "gpt-6.1-sol": (2.00, 10.00, 0.10),
        "gpt-6.1-terra": (1.00, 5.00, 0.05),
        "gpt-6-luna": (0.10, 0.50, 0.01),
        "gpt-5.3-codex": (1.75, 14.00, 0.175),
    },
}


def price(provider: str, model: str) -> tuple[float, float, float] | None:
    """Return (input, output, cached input) for `model`, from config.json first, else the table; None when unknown."""
    override = (((read_config().get("connectors") or {}).get(provider) or {}).get("prices") or {}).get(model)
    if isinstance(override, list | tuple) and len(override) == len(("in", "out", "cached")):
        try:
            return float(override[0]), float(override[1]), float(override[2])
        except (TypeError, ValueError):
            pass
    return PRICES.get(provider, {}).get(model)


def cost(provider: str, model: str, usage: Usage) -> float | None:
    """Return the list-price cost of `usage` on `model`, or None when the model has no known price. Cached input is
    `usage.cache_read_tokens`; `usage.input_tokens` is the uncached rest.
    """
    rates = price(provider, model)
    if rates is None:
        return None
    rate_in, rate_out, rate_cached = rates
    return (usage.input_tokens * rate_in + usage.output_tokens * rate_out + usage.cache_read_tokens * rate_cached) / PER_MILLION
