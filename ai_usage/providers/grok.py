"""SuperGrok (grok CLI) provider adapter."""

from __future__ import annotations

from typing import Any

from ai_usage.limits import limit_percent, panel_limit, pick_limit
from ai_usage.providers.base import UsageProvider


class GrokProvider(UsageProvider):
    id = "grok"
    name = "SuperGrok"
    renewable = True
    missing_help = (
        "SuperGrok usage not loaded",
        "Run `grok login` on this machine, then refresh. "
        "Reads SuperGrok weekly Chat + Grok Build usage from grok login.",
    )

    def collect(self) -> dict[str, Any]:
        from ai_usage import engine

        return engine._usage_collect_grok_local()

    def panel_limits(self, limits: list[dict]) -> list[dict]:
        build = (
            pick_limit(limits, "usage", "week", "super")
            or pick_limit(limits, "grok build", "build")
            or (limits[0] if limits else None)
        )
        if build is None:
            return []
        percent = limit_percent(build)
        if percent is None:
            return []
        label = str(build.get("title") or build.get("label") or "Usage").strip()
        if label.lower().endswith(" limit"):
            label = label[:-6].strip() or "Usage"
        return [
            panel_limit(
                label,
                percent,
                bar_style="accent",
                resets_at=build.get("resetsAt"),
            )
        ]

    def normalize_auth_help(self, record: dict) -> tuple[str, str]:
        usage_status = str(record.get("usageStatusText") or "").strip()
        auth_help = str(record.get("authHelpText") or "").strip()
        if auth_help.lower() == "initialize":
            auth_help = "Run `grok login`, then refresh SuperGrok usage."
        if "limits unavailable" in usage_status.lower():
            if not auth_help or auth_help.lower() == "initialize":
                auth_help = (
                    "Run `grok login` to refresh SuperGrok limits; local stats may still apply."
                )
        return usage_status, auth_help

    def sign_in_lapsed(self, usage_status: str) -> bool:
        from ai_usage import engine

        return engine._usage_grok_sign_in_lapsed()

    def notice(self, usage_status: str, panel_limits: list[dict], record: dict) -> str:
        if self.sign_in_lapsed(usage_status):
            return "The grok CLI's sign-in expired. Run `grok login` to refresh it."
        return super().notice(usage_status, panel_limits, record)
