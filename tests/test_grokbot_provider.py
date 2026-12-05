from __future__ import annotations

from ai_usage.providers.grokbot import GrokBotProvider
from ai_usage.record import base_usage_record


def test_panel_limits_weekly(load_fixture):
    provider = GrokBotProvider()
    rows = provider.panel_limits(load_fixture("grokbot_limits.json"))
    assert len(rows) == 1
    assert rows[0]["label"] == "Weekly usage"
    assert rows[0]["percent"] == 0.55
    assert rows[0]["barStyle"] == "accent"


def test_normalize_auth_help_limits_unavailable():
    provider = GrokBotProvider()
    status, help_text = provider.normalize_auth_help(
        {"usageStatusText": "Grok Bot limits unavailable", "authHelpText": ""}
    )
    assert "limits unavailable" in status.lower()
    assert help_text == "Sign in to Cursor to refresh Grok Bot's weekly limit."


def test_normalize_auth_help_initialize():
    provider = GrokBotProvider()
    _status, help_text = provider.normalize_auth_help(
        {"usageStatusText": "ok", "authHelpText": "initialize"}
    )
    assert help_text == "Sign in to Cursor on this machine, then refresh."


def test_sign_in_lapsed_never():
    assert GrokBotProvider().sign_in_lapsed("expired") is False


def test_notice_stale_without_renew(monkeypatch):
    provider = GrokBotProvider()
    provider.stale_seconds = 1
    provider.renew_help = "Cursor's sign-in expired. Open Cursor to renew it, then refresh."
    provider.parse_updated_at = lambda _v: 1.0
    provider.ago = lambda _ts: "2 h ago"
    monkeypatch.setattr("ai_usage.providers.base.time.time", lambda: 100.0)
    notice = provider.notice("", [{"percent": 0.2}], {"limitsFetchedAt": "old", "authHelpText": ""})
    assert notice == "Last checked 2 h ago."


def test_collect_to_record(monkeypatch):
    provider = GrokBotProvider()
    fake = base_usage_record("grokbot", now_iso="2026-11-28T09:00:00Z")
    fake.update(
        {
            "ready": True,
            "hasLocalStats": True,
            "usageStatusText": "",
            "limits": [{"label": "Weekly usage", "percent": 0.55}],
        }
    )
    monkeypatch.setattr("ai_usage.providers.grokbot._usage_collect_grokbot", lambda: dict(fake))
    record = provider.collect()
    assert record["id"] == "grokbot"
    assert record["ready"] is True
    assert record["limits"][0]["percent"] == 0.55
