from __future__ import annotations

import ast
from pathlib import Path

from ai_usage.providers import LIVE_PROVIDERS, PROVIDERS_BY_ID
from ai_usage.record import AGENT_USAGE_IDS


def test_live_providers_match_usage_ids():
    assert set(AGENT_USAGE_IDS) == set(PROVIDERS_BY_ID)
    assert "claude" not in PROVIDERS_BY_ID
    assert "claude" not in AGENT_USAGE_IDS


def test_update_order_matches_prior_loop():
    assert [p.id for p in LIVE_PROVIDERS] == ["grokbot", "cursor", "grok"]


def test_claude_not_a_registered_or_collected_provider():
    """Claude is not a live usage source; dormant adapter symbols must stay gone."""
    assert all(p.id != "claude" for p in LIVE_PROVIDERS)
    assert PROVIDERS_BY_ID.get("claude") is None

    engine_path = Path(__file__).resolve().parents[1] / "ai_usage" / "engine.py"
    source = engine_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    for symbol in (
        "_usage_claude_collector",
        "_usage_run_claude_collector",
        "_usage_claude_credentials_path",
        "_usage_claude_refresh_login",
        "_usage_claude_panel_limits",
        "_usage_claude_notice",
        "_usage_claude_checked_ago",
        "_usage_claude_reset_caption",
    ):
        assert symbol not in names, f"unexpected Claude helper still defined: {symbol}"
    for constant in (
        "CLAUDE_TOKEN_URL",
        "CLAUDE_OAUTH_CLIENT_ID",
        "CLAUDE_REFRESH_MARGIN_MS",
        "CLAUDE_USER_AGENT",
        "CLAUDE_SCOPED_WINDOWS",
    ):
        assert constant not in source
