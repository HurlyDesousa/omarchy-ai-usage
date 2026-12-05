"""Collect → record tests that exercise provider fetch helpers with no network."""

from __future__ import annotations

from ai_usage.providers.cursor import CursorProvider, _usage_collect_cursor_local
from ai_usage.providers.grok import GrokProvider, _usage_collect_grok_local
from ai_usage.providers.grokbot import GrokBotProvider, _usage_collect_grokbot_local
from ai_usage.support import make_base_record


def test_cursor_collect_local_no_db(monkeypatch):
    monkeypatch.setattr(
        "ai_usage.providers.cursor._usage_cursor_vscdb_paths",
        lambda: [],
    )
    record = _usage_collect_cursor_local()
    assert record["id"] == "cursor"
    assert "database not found" in record["usageStatusText"].lower()
    assert "Sign in to Cursor" in record["authHelpText"]


def test_cursor_collect_merges_live_limits(monkeypatch):
    local = make_base_record("cursor")
    local.update({"ready": True, "hasLocalStats": True, "usageStatusText": "local"})
    live = make_base_record("cursor")
    live.update(
        {
            "ready": True,
            "limits": [
                {"label": "Cursor Models", "percent": 0.1},
                {"label": "Other Models", "percent": 0.2},
            ],
            "tierLabel": "Pro",
            "authHelpText": "Live Cursor dashboard quota",
        }
    )
    monkeypatch.setattr(
        "ai_usage.providers.cursor._usage_collect_cursor_local", lambda: dict(local)
    )
    monkeypatch.setattr(
        "ai_usage.providers.cursor._usage_fetch_cursor_live", lambda: dict(live)
    )
    record = CursorProvider().collect()
    assert record["tierLabel"] == "Pro"
    assert len(record["limits"]) == 2
    assert record["authHelpText"] == "Live Cursor dashboard quota"


def test_cursor_collect_sets_renew_help_without_bearer(monkeypatch):
    local = make_base_record("cursor")
    monkeypatch.setattr(
        "ai_usage.providers.cursor._usage_collect_cursor_local", lambda: dict(local)
    )
    monkeypatch.setattr(
        "ai_usage.providers.cursor._usage_fetch_cursor_live", lambda: None
    )
    monkeypatch.setattr("ai_usage.providers.cursor._usage_cursor_bearer", lambda: "")
    record = CursorProvider().collect()
    assert "sign-in expired" in record["authHelpText"].lower()


def test_grokbot_collect_from_sand(monkeypatch):
    monkeypatch.setattr(
        "ai_usage.providers.grokbot._usage_cursor_sand_usage",
        lambda: {"percent": 0.55, "resets_at": "2026-12-12T00:00:00Z"},
    )
    record = _usage_collect_grokbot_local()
    assert record["ready"] is True
    assert record["limits"][0]["percent"] == 0.55
    assert record["limits"][0]["resetsAt"] == "2026-12-12T00:00:00Z"


def test_grokbot_collect_renew_when_no_limits_no_bearer(monkeypatch):
    monkeypatch.setattr(
        "ai_usage.providers.grokbot._usage_cursor_sand_usage", lambda: None
    )
    monkeypatch.setattr("ai_usage.providers.grokbot._usage_cursor_bearer", lambda: "")
    record = GrokBotProvider().collect()
    assert "sign-in expired" in record["authHelpText"].lower()


def test_grok_collect_signed_out_empty_home(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "ai_usage.providers.grok._usage_grok_home", lambda: tmp_path / "missing"
    )
    monkeypatch.setattr(
        "ai_usage.providers.grok._usage_grok_billing_snapshot",
        lambda: {"signed_in": False, "percent": None, "resets_at": "", "tier": "SuperGrok"},
    )
    record = _usage_collect_grok_local()
    assert record["id"] == "grok"
    assert "not loaded" in record["usageStatusText"].lower()
    assert "grok login" in record["authHelpText"]


def test_grok_collect_with_billing_percent(monkeypatch, tmp_path):
    monkeypatch.setattr("ai_usage.providers.grok._usage_grok_home", lambda: tmp_path)
    monkeypatch.setattr(
        "ai_usage.providers.grok._usage_grok_billing_snapshot",
        lambda: {
            "signed_in": True,
            "percent": 0.33,
            "resets_at": "2026-12-20T00:00:00Z",
            "tier": "SuperGrok",
            "unified": True,
            "planShares": [{"id": "chat", "label": "Chat", "percent": 0.1, "barStyle": "muted"}],
        },
    )
    record = GrokProvider().collect()
    assert record["ready"] is True
    assert record["limits"][0]["percent"] == 0.33
    assert record["unifiedBilling"] is True
    assert record["planShares"][0]["id"] == "chat"


def test_providers_own_distinct_renew_help():
    cursor = CursorProvider()
    grok = GrokProvider()
    grokbot = GrokBotProvider()
    assert "Cursor" in cursor.renew_help
    assert "grok login" in grok.renew_help.lower() or "grok CLI" in grok.renew_help
    # Grok Bot is Cursor-auth gated; renew copy is intentionally the Cursor path.
    assert grokbot.renew_help == cursor.renew_help
    assert grok.renew_help != cursor.renew_help


def test_grok_home_uses_os_environ(monkeypatch, tmp_path):
    """Regression: _usage_grok_home reads GROK_HOME via os.environ (needs import os)."""
    from ai_usage.providers import grok as grok_mod

    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok-home"))
    home = grok_mod._usage_grok_home()
    assert home == tmp_path / "grok-home"

    # Collect must not NameError on os before reading sessions/billing.
    monkeypatch.setattr(
        grok_mod,
        "_usage_grok_billing_snapshot",
        lambda: {"signed_in": False, "percent": None, "resets_at": "", "tier": "SuperGrok"},
    )
    record = grok_mod._usage_collect_grok_local()
    assert record["id"] == "grok"
    assert "not loaded" in record["usageStatusText"].lower()
