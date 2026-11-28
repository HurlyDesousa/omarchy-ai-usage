"""Grok Bot provider adapter."""

from __future__ import annotations

from typing import Any

from ai_usage.limits import limit_percent, panel_limit, pick_limit
from ai_usage.providers.base import UsageProvider


class GrokBotProvider(UsageProvider):
    id = "grokbot"
    name = "Grok Bot"
    missing_help = (
        "Grok Bot usage not loaded",
        "Sign in to Cursor on this machine, then refresh. "
        "Grok Bot's weekly allowance comes from Cursor's usage dashboard.",
    )

    def collect(self) -> dict[str, Any]:
        from ai_usage import engine

        return engine._usage_collect_grokbot()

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
        usage_status, auth_help = super().normalize_auth_help(record)
        if "limits unavailable" in usage_status.lower():
            if not auth_help or auth_help.lower() == "initialize":
                auth_help = "Sign in to Cursor to refresh Grok Bot's weekly limit."
        return usage_status, auth_help
