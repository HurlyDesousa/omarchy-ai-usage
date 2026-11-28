from __future__ import annotations

from ai_usage.providers import LIVE_PROVIDERS, PROVIDERS_BY_ID
from ai_usage.record import AGENT_USAGE_IDS


def test_live_providers_match_usage_ids():
    assert set(AGENT_USAGE_IDS) == set(PROVIDERS_BY_ID)
    assert "claude" not in PROVIDERS_BY_ID


def test_update_order_matches_prior_loop():
    assert [p.id for p in LIVE_PROVIDERS] == ["grokbot", "cursor", "grok"]
