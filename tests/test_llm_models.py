import pytest

import db
import llm_models


def _cfg(tier=None, **pulse):
    cfg = {"pulse": dict(pulse)}
    if tier:
        cfg["pulse"]["model_tier"] = tier
    return cfg


class TestPulseModelTier:
    def test_unset_tier_leaves_prompt_frontmatter_in_charge(self):
        assert llm_models.pulse_model_tier({}) == {}
        assert llm_models.pulse_model_tier(_cfg()) == {}

    def test_quality(self):
        assert llm_models.pulse_model_tier(_cfg("quality")) == {
            "model": "gemini-3.8-flash", "thinking_level": "low"}

    def test_economy(self):
        assert llm_models.pulse_model_tier(_cfg("economy")) == {
            "model": "gemini-3.5-flash-lite", "thinking_level": "low"}

    def test_config_overrides_one_field_of_a_tier(self):
        cfg = _cfg("economy", model_tiers={"economy": {"thinking_level": "minimal"}})
        assert llm_models.pulse_model_tier(cfg) == {
            "model": "gemini-3.5-flash-lite", "thinking_level": "minimal"}

    def test_unknown_tier_falls_back_to_frontmatter(self):
        assert llm_models.pulse_model_tier(_cfg("premium")) == {}


class TestCostFollowsTier:
    def test_quality_prices_pulse_and_daily_at_3_8_flash(self):
        table = db.cost_pricing(_cfg("quality"))
        assert table["gemini_pulse"]["input_per_m"] == 1.50
        assert table["gemini_daily"]["output_per_m"] == 7.50
        assert table["gemini_extraction"]["input_per_m"] == 0.30
        assert table["gemini_review"]["input_per_m"] == 1.50

    def test_economy_prices_pulse_and_daily_at_flash_lite(self):
        table = db.cost_pricing(_cfg("economy"))
        assert table["gemini_pulse"]["input_per_m"] == 0.30
        assert table["gemini_daily"]["thinking_per_m"] == 2.50
        assert table["gemini_review"]["input_per_m"] == 1.50  # review doesn't follow the tier

    def test_configured_price_overrides_default(self):
        cfg = _cfg("quality")
        cfg["cost"] = {"gemini": {"gemini-3.8-flash": {"input_per_million": 0.75, "output_per_million": 3.75}}}
        p = db.cost_pricing(cfg)["gemini_pulse"]
        assert (p["input_per_m"], p["output_per_m"], p["thinking_per_m"]) == (0.75, 3.75, 3.75)

    def test_old_flat_cost_gemini_block_is_ignored(self):
        """A pre-tier prod config.yaml (cost.gemini.input_per_million: 0.15) must
        not crash or be read as a model's price."""
        cfg = {"cost": {"gemini": {"input_per_million": 0.15, "output_per_million": 0.60}}}
        assert db.cost_pricing(cfg)["gemini_pulse"]["input_per_m"] == 1.50


def test_daily_summary_runs_on_the_configured_tier(mocker):
    """The tier's model and thinking level reach the Gemini call."""
    import pulse
    call = mocker.patch("pulse._call_gemini", return_value=({"summary": "ok"}, {}))
    mocker.patch("pulse.db.get_pulses_for_date", return_value=[
        {"generated_at": "2026-12-04T09:00:00Z", "summary": "S6 delays",
         "categories": {"transport": {"status": "minor", "trend": "stable"}}}])
    mocker.patch("pulse.db.store_daily_summary")

    pulse.generate_daily_summary({"pulse": {"enabled": True, "model_tier": "economy"}}, "2026-12-04")

    prompt_config = call.call_args.args[0]
    assert prompt_config["model"] == "gemini-3.5-flash-lite"
    assert prompt_config["thinking_level"] == "low"
