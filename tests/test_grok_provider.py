from __future__ import annotations

from ai_usage.providers.grok import GrokProvider
from ai_usage.record import base_usage_record, normalize_usage_record


def test_panel_limits_usage_label(load_fixture):
    provider = GrokProvider()
    rows = provider.panel_limits(load_fixture("grok_limits.json"))
    assert len(rows) == 1
    assert rows[0]["label"] == "Usage"
    assert rows[0]["percent"] == 0.33


def test_panel_limits_strips_limit_suffix():
    provider = GrokProvider()
    rows = provider.panel_limits(
        [{"label": "Weekly SuperGrok limit", "title": "Weekly SuperGrok limit", "percent": 0.2}]
    )
    assert rows[0]["label"] == "Weekly SuperGrok"


def test_normalize_auth_help_initialize_and_limits():
    provider = GrokProvider()
    status, help_text = provider.normalize_auth_help(
        {"usageStatusText": "limits unavailable", "authHelpText": "initialize"}
    )
    assert status == "limits unavailable"
    # initialize is rewritten first; limits-unavailable override only when still empty/initialize
    assert help_text == "Run `grok login`, then refresh SuperGrok usage."

    status, help_text = provider.normalize_auth_help(
        {"usageStatusText": "limits unavailable", "authHelpText": ""}
    )
    assert help_text == (
        "Run `grok login` to refresh SuperGrok limits; local stats may still apply."
    )


def test_sign_in_lapsed(monkeypatch):
    provider = GrokProvider()
    monkeypatch.setattr("ai_usage.providers.grok._usage_grok_sign_in_lapsed", lambda: True)
    assert provider.sign_in_lapsed("") is True
    monkeypatch.setattr("ai_usage.providers.grok._usage_grok_sign_in_lapsed", lambda: False)
    assert provider.sign_in_lapsed("") is False


def test_notice_when_sign_in_lapsed(monkeypatch):
    provider = GrokProvider()
    monkeypatch.setattr(provider, "sign_in_lapsed", lambda _s: True)
    notice = provider.notice("", [], {})
    assert notice == "The grok CLI's sign-in expired. Run `grok login` to refresh it."


def test_collect_to_record(monkeypatch):
    provider = GrokProvider()
    fake = base_usage_record("grok", now_iso="2026-11-28T09:00:00Z")
    fake.update(
        {
            "ready": True,
            "tierLabel": "SuperGrok",
            "limits": [{"label": "Usage", "percent": 0.33}],
            "planShares": [{"id": "chat", "label": "Chat", "percent": 0.1}],
        }
    )
    monkeypatch.setattr("ai_usage.providers.grok._usage_collect_grok_local", lambda: dict(fake))
    record = provider.collect()
    assert record["id"] == "grok"
    assert record["tierLabel"] == "SuperGrok"
    assert record["planShares"][0]["id"] == "chat"


def test_normalize_usage_record_renames_legacy_grok():
    normalized = normalize_usage_record("grok", {"name": "Grok Build", "limits": []})
    assert normalized["name"] == "SuperGrok"
    assert normalized["id"] == "grok"


def test_provider_is_renewable():
    assert GrokProvider().renewable is True
