"""Shared limit-row helpers used by provider panel_limits methods."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any


def parse_reset_datetime(value: Any) -> time.struct_time | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.timetuple()
    except (ValueError, OverflowError, OSError):
        pass
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        try:
            return time.strptime(raw[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return None


def reset_caption(resets_at: Any) -> str:
    reset = parse_reset_datetime(resets_at)
    if reset is None:
        return ""
    now = time.localtime()
    reset_day = time.mktime(
        (reset.tm_year, reset.tm_mon, reset.tm_mday, 0, 0, 0, 0, 0, -1)
    )
    today = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))
    days_left = int(round((reset_day - today) / 86400))
    # A window that already reset says nothing about the current one.
    if days_left < 0 or (":" in str(resets_at) and time.mktime(reset) <= time.time()):
        return ""
    month_names = (
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sept", "Oct", "Nov", "Dec",
    )
    month = month_names[reset.tm_mon - 1]
    day = str(reset.tm_mday)
    if days_left == 0:
        tail = "resets today"
    elif days_left == 1:
        tail = "1 day left"
    else:
        tail = f"{days_left} days left"
    return f"Resets {day} {month} ({tail})"


def limit_percent(limit: dict) -> float | None:
    try:
        percent = float(limit.get("percent"))
    except (TypeError, ValueError):
        return None
    if percent != percent:
        return None
    if percent > 1:
        percent /= 100.0
    return min(1.0, max(0.0, percent))


def panel_limit(
    label: str,
    percent: float | None,
    *,
    bar_style: str = "accent",
    caption: str = "",
    resets_at: Any = None,
) -> dict:
    entry: dict[str, Any] = {
        "label": label,
        "title": label,
        "barStyle": bar_style,
        "caption": caption,
    }
    if percent is not None:
        entry["percent"] = percent
    reset = str(resets_at or "").strip()
    if reset:
        entry["resetsAt"] = reset
        caption_reset = reset_caption(reset)
        if caption_reset:
            entry["resetCaption"] = caption_reset
    return entry


def pick_limit(limits: list[dict], *needles: str) -> dict | None:
    for entry in limits:
        hay = " ".join(
            str(entry.get(key) or "")
            for key in ("label", "title", "kind", "period")
        ).lower()
        if any(needle in hay for needle in needles):
            return entry
    return None
