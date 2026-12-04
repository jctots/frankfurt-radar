"""Which Gemini model each LLM job runs on, and what it costs.

City Pulse and the daily summary switch between two tiers with one setting,
``pulse.model_tier`` in config.yaml:

- ``quality``: Gemini 3.8 Flash, thinking ``low``. Best synthesis (names root
  causes, gives specific advice).
- ``economy``: Gemini 3.5 Flash-Lite, thinking ``low``. About a fifth of the
  input price; more generic on quiet days.

``pulse.model_tiers`` in config.yaml may override either tier's model or
thinking level. With no ``model_tier`` set, the prompt file's frontmatter
decides. The other jobs (strike/police extraction, review) take their model
from their prompt file only.

No imports from the rest of the app, so both the poller image and the
notifier image (which copies only a few modules) can use it.
"""

import logging

log = logging.getLogger(__name__)

QUALITY_MODEL = "gemini-3.8-flash"
ECONOMY_MODEL = "gemini-3.5-flash-lite"

DEFAULT_MODEL_TIERS = {
    "quality": {"model": QUALITY_MODEL, "thinking_level": "low"},
    "economy": {"model": ECONOMY_MODEL, "thinking_level": "low"},
}

# USD per 1M tokens (input, output) when config.yaml's cost.gemini omits a
# model. Thinking tokens are billed at the output rate. 3.8 Flash is at its
# list price from 2027-01-01 (introductory $0.75/$3.75 until 2026-12-31).
DEFAULT_PRICES = {
    QUALITY_MODEL: (1.50, 7.50),
    ECONOMY_MODEL: (0.30, 2.50),
}

# Models of the jobs that don't follow the pulse tier; keep in step with the
# `model:` line of their prompts/*.md frontmatter.
FIXED_SERVICE_MODELS = {
    "gemini_extraction": ECONOMY_MODEL,
    "gemini_review": QUALITY_MODEL,
}


def pulse_model_tier(config: dict | None) -> dict:
    """``{"model": ..., "thinking_level": ...}`` for City Pulse and the daily
    summary, or ``{}`` when no tier is configured (prompt frontmatter decides)."""
    pulse_cfg = (config or {}).get("pulse") or {}
    name = pulse_cfg.get("model_tier")
    if not name:
        return {}
    tiers = {k: dict(v) for k, v in DEFAULT_MODEL_TIERS.items()}
    for k, v in (pulse_cfg.get("model_tiers") or {}).items():
        tiers.setdefault(k, {}).update(v or {})
    if name not in tiers:
        log.warning("Unknown pulse.model_tier %r; using the prompt files' models", name)
        return {}
    return tiers[name]


def service_models(config: dict | None) -> dict[str, str]:
    """The model each Gemini cost-tracking service runs on."""
    pulse_model = pulse_model_tier(config).get("model", QUALITY_MODEL)
    return {
        "gemini_pulse": pulse_model,
        "gemini_daily": pulse_model,
        **FIXED_SERVICE_MODELS,
    }


def model_price(config: dict | None, model: str) -> dict:
    """USD per 1M tokens for ``model``: config.yaml's cost.gemini.<model>,
    falling back to DEFAULT_PRICES (unknown models priced as 3.8 Flash)."""
    gemini_cfg = ((config or {}).get("cost") or {}).get("gemini") or {}
    cfg = gemini_cfg.get(model)
    cfg = cfg if isinstance(cfg, dict) else {}
    inp, out = DEFAULT_PRICES.get(model, DEFAULT_PRICES[QUALITY_MODEL])
    out = cfg.get("output_per_million", out)
    return {
        "input_per_m": cfg.get("input_per_million", inp),
        "output_per_m": out,
        "thinking_per_m": cfg.get("thinking_per_million", out),
    }
