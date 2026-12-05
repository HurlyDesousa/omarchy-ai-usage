from __future__ import annotations

from ai_usage.providers.cursor import CursorProvider
from ai_usage.record import base_usage_record


def test_panel_limits_captions(load_fixture):
    provider = CursorProvider()
    rows = provider.panel_limits(load_fixture("cursor_limits.json"))
    assert len(rows) == 2
    assert rows[0]["label"] == "Cursor Models · Includes Cursor Grok and Composer"
    assert "Other Models quota" in rows[0]["caption"]
    assert rows[0]["percent"] == 0.42
    assert rows[1]["label"] == "Other Models"
    assert rows[1]["barStyle"] == "muted"


def test_normalize_auth_help_initialize():
    provider = CursorProvider()
    status, help_text = provider.normalize_auth_help(
        {"usageStatusText": "waiting", "authHelpText": "Initialize"}
    )
    assert status == "waiting"
    assert help_text == "Sign in to Cursor on this machine, then refresh."


def test_sign_in_lapsed_never():
    provider = CursorProvider()
    assert provider.sign_in_lapsed("anything") is False


def test_notice_stale_with_renew_help(monkeypatch):
    provider = CursorProvider()
    provider.stale_seconds = 1
    provider.renew_help = "Cursor's sign-in expired. Open Cursor to renew it, then refresh."
    provider.parse_updated_at = lambda _v: 1.0
    provider.ago = lambda _ts: "10 min ago"
    monkeypatch.setattr("ai_usage.providers.base.time.time", lambda: 100.0)
    notice = provider.notice(
        "",
        [{"percent": 0.1}],
        {"limitsFetchedAt": "old", "authHelpText": provider.renew_help},
    )
    assert notice.startswith("Last checked 10 min ago.")
    assert "Cursor's sign-in expired" in notice


def test_collect_to_record(monkeypatch, load_fixture):
    provider = CursorProvider()
    expected = load_fixture("cursor_record.json")

    def fake_collect():
        return dict(expected)

    monkeypatch.setattr("ai_usage.providers.cursor._usage_collect_cursor", fake_collect)
    record = provider.collect()
    assert record["id"] == "cursor"
    assert record["ready"] is True
    assert len(record["limits"]) == 2
    assert record["tierLabel"] == "Pro"


def test_base_usage_record_seam():
    record = base_usage_record("cursor", now_iso="2026-11-28T00:00:00Z")
    assert record["schemaVersion"] == 1
    assert record["id"] == "cursor"
    assert record["name"] == "Cursor"
    assert record["limits"] == []
