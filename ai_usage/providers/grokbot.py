"""Grok Bot provider adapter — collection + panel presentation."""

from __future__ import annotations

from typing import Any

from ai_usage.limits import limit_percent, panel_limit, pick_limit
from ai_usage.providers.base import UsageProvider
from ai_usage.providers.cursor import (
    CURSOR_RENEW_HELP,
    _usage_cursor_bearer,
    _usage_cursor_sand_usage,
)
from ai_usage.support import make_base_record

def _usage_collect_grokbot_local() -> dict:
    record = make_base_record("grokbot")
    sand = _usage_cursor_sand_usage()
    if sand and sand.get("percent") is not None:
        limit = {
            "label": "Weekly usage",
            "title": "Weekly usage",
            "percent": sand["percent"],
        }
        resets = str(sand.get("resets_at") or "").strip()
        if resets:
            limit["resetsAt"] = resets
        record.update(
            {
                "ready": True,
                "hasLocalStats": True,
                "usageStatusText": "",
                "authHelpText": "",
                "limits": [limit],
            }
        )
        return record
    record["usageStatusText"] = "Grok Bot usage unavailable"
    record["authHelpText"] = (
        "Sign in to Cursor on this machine, then refresh. "
        "Grok Bot weekly usage comes from the Cursor spending page."
    )
    return record

def _usage_collect_grokbot() -> dict:
    record = _usage_collect_grokbot_local()
    if not record.get("limits") and not _usage_cursor_bearer():
        record["authHelpText"] = CURSOR_RENEW_HELP
    return record



class GrokBotProvider(UsageProvider):
    id = "grokbot"
    name = "Grok Bot"
    missing_help = (
        "Grok Bot usage not loaded",
        "Sign in to Cursor on this machine, then refresh. "
        "Grok Bot's weekly allowance comes from Cursor's usage dashboard.",
    )
    # Grok Bot weekly allowance is Cursor-auth gated; renew copy matches that path.
    renew_help = CURSOR_RENEW_HELP

    def __init__(
        self,
        *,
        parse_updated_at=None,
        ago=None,
        stale_seconds: int = 300,
        renew_help: str | None = None,
    ):
        if parse_updated_at is not None:
            self.parse_updated_at = parse_updated_at
        if ago is not None:
            self.ago = ago
        self.stale_seconds = stale_seconds
        if renew_help is not None:
            self.renew_help = renew_help

    def collect(self) -> dict[str, Any]:
        return _usage_collect_grokbot()

    def panel_limits(self, limits: list[dict]) -> list[dict]:
        weekly = pick_limit(limits, "week", "bot", "grok bot") or (limits[0] if limits else None)
        if weekly is None:
            return []
        percent = limit_percent(weekly)
        if percent is None:
            return []
        return [
            panel_limit(
                "Weekly usage",
                percent,
                bar_style="accent",
                resets_at=weekly.get("resetsAt"),
            )
        ]

    def normalize_auth_help(self, record: dict) -> tuple[str, str]:
        usage_status = str(record.get("usageStatusText") or "").strip()
        auth_help = str(record.get("authHelpText") or "").strip()
        if auth_help.lower() == "initialize":
            auth_help = "Sign in to Cursor on this machine, then refresh."
        if "limits unavailable" in usage_status.lower():
            if not auth_help or auth_help.lower() == "initialize":
                auth_help = "Sign in to Cursor to refresh Grok Bot's weekly limit."
        return usage_status, auth_help
