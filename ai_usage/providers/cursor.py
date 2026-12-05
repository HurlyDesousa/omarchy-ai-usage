"""Cursor provider adapter — collection + panel presentation."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from ai_usage.limits import limit_percent, panel_limit, pick_limit
from ai_usage.providers.base import UsageProvider
from ai_usage.support import (
    APP_VERSION,
    add_tokens,
    fraction_from_percent_value,
    jwt_is_expired,
    make_base_record,
    now_iso,
    number,
    today,
    urlopen,
)

CURSOR_RENEW_HELP = "Cursor's sign-in expired. Open Cursor to renew it, then refresh."
CURSOR_DASHBOARD_USAGE_URL = (
    "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
)
CURSOR_PLAN_INFO_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetPlanInfo"
CURSOR_SAND_USAGE_URL = (
    "https://api2.cursor.sh/aiserver.v1.DashboardService/GetSandUsageStatus"
)
CURSOR_ACCESS_TOKEN_KEY = "cursorAuth/accessToken"
CURSOR_DASHBOARD_USER_AGENT = f"omarchy-ai-usage/{APP_VERSION}"
CURSOR_TIER_LABELS = {
    "pro+": "Pro+",
    "pro_plus": "Pro+",
    "pro-plus": "Pro+",
    "proplus": "Pro+",
    "pro": "Pro",
    "ultra": "Ultra",
    "free": "Free",
    "hobby": "Hobby",
    "business": "Business",
    "team": "Team",
    "enterprise": "Enterprise",
}

def _usage_read_cursor_item(key: str) -> str:
    for db in _usage_cursor_vscdb_paths():
        try:
            import sqlite3

            conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True, timeout=3)
            conn.execute("PRAGMA query_only = ON")
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key = ? LIMIT 1",
                (key,),
            ).fetchone()
            conn.close()
        except Exception:
            continue
        if not row or row[0] is None:
            continue
        value = row[0]
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace")
        token = str(value).strip()
        if token:
            return token
    return ""


def _usage_read_cursor_access_token() -> str:
    return _usage_read_cursor_item(CURSOR_ACCESS_TOKEN_KEY)


_CURSOR_BEARER: str | None = None


def _usage_cursor_bearer() -> str:
    """Cursor's own access token while it is valid, else "".

    Never minted from Cursor's refresh token: if the server rotates refresh
    tokens, the copy Cursor holds would stop working and sign Cursor out.
    Cursor renews its token itself whenever it runs."""
    global _CURSOR_BEARER
    if _CURSOR_BEARER is None:
        token = _usage_read_cursor_access_token()
        _CURSOR_BEARER = token if token and not jwt_is_expired(token) else ""
    return _CURSOR_BEARER


def _usage_cursor_http_json(url: str, token: str) -> dict | None:
    if not token:
        return None
    request = urllib.request.Request(
        url,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connect-Protocol-Version": "1",
            "User-Agent": CURSOR_DASHBOARD_USER_AGENT,
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None
    return payload if isinstance(payload, dict) else None


def _usage_cursor_any_to_iso(value: Any) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, dict):
        seconds = value.get("seconds")
        if seconds is None:
            seconds = value.get("val")
        if seconds is None:
            return ""
        value = seconds
    # Cursor sends epoch milliseconds as a string.
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1_000_000_000_000:
            ts /= 1000.0
        try:
            return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        except (OverflowError, OSError, ValueError):
            return ""
    raw = str(value).strip()
    if "T" in raw or (len(raw) >= 10 and raw[4] == "-" and raw[7] == "-"):
        return raw
    return ""



def _usage_cursor_settings_percent(value: Any) -> float | None:
    """Parse Cursor Settings percent fields (1 == 1% used)."""
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    if percent != percent or percent < 0:
        return None
    if percent == 0:
        return 0.0
    # Integer 1–100 from Plan & Usage, or already a 0–1 fraction.
    if percent > 1:
        percent /= 100.0
    elif percent == 1:
        percent = 0.01
    return min(1.0, max(0.0, percent))


def _usage_cursor_spend_fractions(plan: dict) -> tuple[float | None, float | None]:
    auto_frac: float | None = None
    api_frac: float | None = None
    try:
        limit = float(plan.get("limit") or 0)
    except (TypeError, ValueError):
        limit = 0.0
    if limit <= 0:
        return None, None
    try:
        included = float(plan.get("includedSpend") or plan.get("included_spend") or 0)
        if included >= 0:
            auto_frac = min(1.0, max(0.0, included / limit))
    except (TypeError, ValueError):
        pass
    try:
        total = float(plan.get("totalSpend") or plan.get("total_spend") or 0)
        included = float(plan.get("includedSpend") or plan.get("included_spend") or 0)
        api_spend = max(0.0, total - included)
        api_frac = min(1.0, max(0.0, api_spend / limit))
    except (TypeError, ValueError):
        pass
    return auto_frac, api_frac


def _usage_cursor_message_percent(text: Any) -> float | None:
    found = re.findall(r"(\d+(?:\.\d+)?)%", str(text or ""))
    if not found:
        return None
    return _usage_cursor_settings_percent(found[0])


def _usage_cursor_plan_fractions(plan: dict) -> tuple[float | None, float | None]:
    """Fallback percents from planUsage when display messages are absent."""
    auto_frac = _usage_cursor_settings_percent(
        plan.get("autoPercentUsed", plan.get("auto_percent_used"))
    )
    api_frac = _usage_cursor_settings_percent(
        plan.get("apiPercentUsed", plan.get("api_percent_used"))
    )
    return auto_frac, api_frac


def _usage_cursor_tier_label(*candidates: Any) -> str:
    for raw in candidates:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.lower().replace(" ", "_")
        if key in CURSOR_TIER_LABELS:
            return CURSOR_TIER_LABELS[key]
        for needle, label in CURSOR_TIER_LABELS.items():
            if needle in key:
                return label
        if text[0].isupper():
            return text
    return ""


def _usage_fetch_cursor_dashboard(token: str) -> dict | None:
    request = urllib.request.Request(
        CURSOR_DASHBOARD_USAGE_URL,
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connect-Protocol-Version": "1",
            "User-Agent": CURSOR_DASHBOARD_USER_AGENT,
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(payload, dict):
        return None

    body = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    plan = body.get("planUsage") if isinstance(body.get("planUsage"), dict) else None
    if not isinstance(plan, dict):
        return None

    auto_frac = _usage_cursor_message_percent(
        body.get("autoModelSelectedDisplayMessage")
    )
    if auto_frac is None:
        auto_frac = _usage_cursor_message_percent(body.get("displayMessage"))
    api_frac = _usage_cursor_message_percent(
        body.get("namedModelSelectedDisplayMessage")
    )
    plan_auto, plan_api = _usage_cursor_plan_fractions(plan)
    if auto_frac is None:
        auto_frac = plan_auto
    if api_frac is None:
        api_frac = plan_api
    reset_iso = _usage_cursor_any_to_iso(body.get("billingCycleEnd", body.get("billing_cycle_end")))

    limits: list[dict] = []
    if auto_frac is not None:
        limits.append(
            {
                "label": "Cursor Models",
                "title": "Cursor Models",
                "percent": auto_frac,
                "resetsAt": reset_iso,
            }
        )
    if api_frac is not None:
        limits.append(
            {
                "label": "Other Models",
                "title": "Other Models",
                "percent": api_frac,
                "resetsAt": reset_iso,
            }
        )
    if not limits:
        return None

    tier = _usage_cursor_tier_label(
        body.get("membershipType"),
        body.get("membership_type"),
        plan.get("membershipType"),
        plan.get("membership_type"),
    )
    info_payload = _usage_cursor_http_json(CURSOR_PLAN_INFO_URL, token)
    if isinstance(info_payload, dict):
        info_body = (
            info_payload.get("result")
            if isinstance(info_payload.get("result"), dict)
            else info_payload
        )
        info = info_body.get("planInfo") if isinstance(info_body.get("planInfo"), dict) else info_body
        if isinstance(info, dict):
            tier = _usage_cursor_tier_label(
                info.get("planName"),
                info.get("plan_name"),
                info.get("membershipType"),
                info.get("membership_type"),
                tier,
            ) or tier
            if not reset_iso:
                reset_iso = _usage_cursor_any_to_iso(
                    info.get("billingCycleEnd", info.get("billing_cycle_end"))
                )
    record = make_base_record("cursor")
    record.update(
        {
            "ready": True,
            "hasLocalStats": False,
            "usageStatusText": "",
            "authHelpText": "Live Cursor dashboard quota",
            "limits": limits,
            "tierLabel": tier,
            "updatedAt": now_iso(),
        }
    )
    return record


def _usage_fetch_cursor_live() -> dict | None:
    token = _usage_cursor_bearer()
    if not token:
        return None
    return _usage_fetch_cursor_dashboard(token)


def _usage_cursor_sand_usage() -> dict | None:
    payload = _usage_cursor_http_json(CURSOR_SAND_USAGE_URL, _usage_cursor_bearer())
    if not isinstance(payload, dict):
        return None
    body = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    if not isinstance(body, dict):
        return None
    percent = None
    for key in (
        "usagePercent",
        "usage_percent",
        "percentUsed",
        "percent_used",
        "includedUsagePercent",
        "included_usage_percent",
        "percent",
    ):
        percent = fraction_from_percent_value(body.get(key))
        if percent is not None:
            break
    if percent is None:
        return None
    resets = ""
    for key in (
        "nextResetTimestampUtc",
        "next_reset_timestamp_utc",
        "nextResetAt",
        "next_reset_at",
        "resetAt",
        "reset_at",
    ):
        resets = _usage_cursor_any_to_iso(body.get(key))
        if resets:
            break
    return {"percent": percent, "resets_at": resets}


def _usage_cursor_vscdb_paths() -> list[Path]:
    home = Path.home()
    candidates: list[Path] = [
        home / ".config/Cursor/User/globalStorage/state.vscdb",
        home / ".config/cursor/User/globalStorage/state.vscdb",
        home / ".cursor/User/globalStorage/state.vscdb",
        home / "snap/cursor/current/.config/Cursor/User/globalStorage/state.vscdb",
    ]
    for pattern in (
        ".config/*/User/globalStorage/state.vscdb",
        ".var/app/*/config/Cursor/User/globalStorage/state.vscdb",
        "snap/cursor/*/.config/Cursor/User/globalStorage/state.vscdb",
    ):
        for path in home.glob(pattern):
            if "ursor" in str(path).lower():
                candidates.append(path)
    seen: set[str] = set()
    found: list[Path] = []
    for path in candidates:
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            continue
        seen.add(key)
        if path.is_file():
            found.append(path)
    return found


def _usage_scan_cursor_vscdb(db: Path, today: str) -> tuple[int, int, int, dict]:
    today_tokens = 0
    total_tokens = 0
    prompts = 0
    model_usage: dict = {}
    import sqlite3

    conn = sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True, timeout=3)
    conn.execute("PRAGMA query_only = ON")
    rows = conn.execute("SELECT key, value FROM ItemTable").fetchall()
    conn.close()

    token_key_re = re.compile(r"token|usage|composer", re.IGNORECASE)
    for key, value in rows:
        if value is None:
            continue
        key_s = str(key or "")
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)
        if not token_key_re.search(key_s) and "composer" not in text[:200].lower():
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue

        candidates = [payload]
        if isinstance(payload.get("composerData"), dict):
            candidates.append(payload["composerData"])

        for item in candidates:
            breakdown = item.get("promptTokenBreakdown") or item.get("tokenBreakdown") or {}
            if isinstance(breakdown, dict):
                tokens = sum(number(v) for v in breakdown.values())
            else:
                tokens = number(item.get("totalTokens") or item.get("tokens"))
            if tokens <= 0:
                usage = item.get("usage") or {}
                tokens = number(usage.get("totalTokens") or usage.get("total_tokens"))
            if tokens <= 0:
                continue
            prompts += 1
            model = str(item.get("model") or item.get("modelName") or "cursor")
            today_tokens, total_tokens = add_tokens(
                today,
                model,
                tokens,
                today=today,
                today_tokens=today_tokens,
                total_tokens=total_tokens,
                model_usage=model_usage,
            )
    return today_tokens, total_tokens, prompts, model_usage

def _usage_collect_cursor_local() -> dict:
    record = make_base_record("cursor")
    dbs = _usage_cursor_vscdb_paths()
    if not dbs:
        record["usageStatusText"] = "Cursor database not found"
        record["authHelpText"] = (
            "Sign in to Cursor on this machine. "
            "Looked under ~/.config/Cursor, ~/.config/cursor, ~/.cursor, and snap paths."
        )
        return record

    day_key = today()
    today_tokens = 0
    total_tokens = 0
    prompts = 0
    model_usage: dict = {}
    errors: list[str] = []

    for db in dbs:
        try:
            t_day, t_total, t_prompts, t_models = _usage_scan_cursor_vscdb(db, day_key)
        except Exception as exc:
            errors.append(f"{db.name}: {exc}")
            continue
        today_tokens += t_day
        total_tokens += t_total
        prompts += t_prompts
        for model, bucket in t_models.items():
            merged = model_usage.setdefault(
                model,
                {
                    "inputTokens": 0,
                    "outputTokens": 0,
                    "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 0,
                },
            )
            for field in merged:
                merged[field] += number(bucket.get(field))

    if total_tokens > 0:
        record.update(
            {
                "ready": True,
                "hasLocalStats": True,
                "usageStatusText": "Estimated from Cursor local state",
                "authHelpText": f"Read {len(dbs)} local DB(s); see Cursor admin console for billing.",
                "todayTotalTokens": today_tokens,
                "todayPrompts": prompts,
                "modelUsage": model_usage,
            }
        )
    elif dbs:
        record.update(
            {
                "ready": True,
                "hasLocalStats": True,
                "usageStatusText": "Signed in — no token totals in local state yet",
                "authHelpText": (
                    "Cursor local DB found; send a chat in the IDE, then refresh."
                ),
            }
        )
    else:
        record["usageStatusText"] = "No Cursor token data in local state"
        record["authHelpText"] = (
            "Sign in to Cursor on this machine and use the editor, then refresh."
            + (f" ({errors[-1]})" if errors else "")
        )
    return record

def _usage_collect_cursor() -> dict:
    record = _usage_collect_cursor_local()
    live = _usage_fetch_cursor_live()
    live_limits = live.get("limits") if isinstance(live, dict) and isinstance(live.get("limits"), list) else []
    if live_limits:
        record.update(
            {
                "limits": live_limits,
                "ready": True,
                "authHelpText": live.get("authHelpText") or "",
                "updatedAt": live.get("updatedAt") or record.get("updatedAt"),
            }
        )
        if live.get("tierLabel"):
            record["tierLabel"] = live["tierLabel"]
    elif not _usage_cursor_bearer():
        record["authHelpText"] = CURSOR_RENEW_HELP
    return record


CURSOR_AUTH_INITIALIZE_HELP = "Sign in to Cursor on this machine, then refresh."


class CursorProvider(UsageProvider):
    id = "cursor"
    name = "Cursor"
    missing_help = (
        "No Cursor usage data yet",
        "Sign in to Cursor on this machine, then refresh.",
    )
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
        return _usage_collect_cursor()

    def normalize_auth_help(self, record: dict) -> tuple[str, str]:
        usage_status = str(record.get("usageStatusText") or "").strip()
        auth_help = str(record.get("authHelpText") or "").strip()
        if auth_help.lower() == "initialize":
            auth_help = CURSOR_AUTH_INITIALIZE_HELP
        return usage_status, auth_help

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
