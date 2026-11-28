"""Cursor provider adapter."""

from __future__ import annotations

from typing import Any

from ai_usage.limits import limit_percent, panel_limit, pick_limit
from ai_usage.providers.base import UsageProvider


class CursorProvider(UsageProvider):
    id = "cursor"
    name = "Cursor"
    missing_help = (
        "No Cursor usage data yet",
        "Sign in to Cursor on this machine, then refresh.",
    )

    def collect(self) -> dict[str, Any]:
        from ai_usage import engine

        return engine._usage_collect_cursor()

    def panel_limits(self, limits: list[dict]) -> list[dict]:
        cursor_entry = pick_limit(limits, "cursor model", "auto", "included")
        other_entry = pick_limit(limits, "other model", "api")
        if cursor_entry is None and limits:
            cursor_entry = limits[0]
        if other_entry is None and len(limits) > 1:
            other_entry = limits[1]

        rows: list[dict] = []
        cursor_percent = limit_percent(cursor_entry) if cursor_entry else None
        if cursor_entry is not None and cursor_percent is not None:
            rows.append(
                panel_limit(
                    "Cursor Models · Includes Cursor Grok and Composer",
                    cursor_percent,
                    bar_style="accent",
                    caption=(
                        "Additional usage beyond limits consumes Other Models quota "
                        "or on-demand spend."
                    ),
                    resets_at=cursor_entry.get("resetsAt"),
                )
            )
        other_percent = limit_percent(other_entry) if other_entry else None
        if other_entry is not None and other_percent is not None:
            rows.append(
                panel_limit(
                    "Other Models",
                    other_percent,
                    bar_style="muted",
                    caption="Additional usage beyond limits consumes on-demand spend.",
                    resets_at=other_entry.get("resetsAt"),
                )
            )
        return rows
