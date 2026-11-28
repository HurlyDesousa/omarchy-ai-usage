"""AI Usage backend for the Omarchy bar panel.

`read` prints one SpaceXAI plan view built from Cursor, Grok Bot, and
SuperGrok state files; `update` refreshes those files; `consent` records
whether this tool may renew the grok CLI sign-in when it lapses.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import json
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_usage.providers import LIVE_PROVIDERS, PROVIDERS_BY_ID, provider_for
from ai_usage.record import (
    AGENT_USAGE_IDS,
    AGENT_USAGE_NAMES,
    base_usage_record,
    normalize_usage_record,
)

APP_VERSION = "0.7.1"


# ── AI agent usage (Cursor / Grok Bot / SuperGrok / Claude) ─────────────────
# Live sources live in LIVE_PROVIDERS (ai_usage.providers). Claude helpers
# remain below but are not registered — deletion is a follow-up issue.
STATE_HOME = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state"))
# Shared with Omarchy's own agent-usage collectors, which write here too.
USAGE_STATE_DIR = STATE_HOME / "omarchy" / "agents" / "usage"
CONSENT_FILE = STATE_HOME / "omarchy" / "ai-usage" / "consent.json"
RENEWABLE_SIGN_INS = ("grok",)
USAGE_STALE_SECONDS = 300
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
USAGE_MISSING_HELP: dict[str, tuple[str, str]] = {
    p.id: p.missing_help for p in LIVE_PROVIDERS
}


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """urllib keeps Authorization (and resends bodies) across redirects, even to
    another host. Every request here carries a token, so no redirect is followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_USAGE_OPENER = urllib.request.build_opener(_RefuseRedirects)
# Real responses are a few KB; a hostile endpoint must not fill memory.
USAGE_MAX_RESPONSE_BYTES = 1 << 20
# Whole-update budget; per-socket timeouts do not bound a chain of requests.
USAGE_UPDATE_DEADLINE_SECONDS = 90


class _CappedResponse:
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._response.close()

    def __getattr__(self, name):
        return getattr(self._response, name)

    def read(self, *_args) -> bytes:
        length = str(self._response.headers.get("Content-Length") or "").strip()
        if length.isdigit() and int(length) > USAGE_MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        data = self._response.read(USAGE_MAX_RESPONSE_BYTES + 1)
        if len(data) > USAGE_MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
        return data


def _usage_urlopen(request: urllib.request.Request, timeout: float):
    return _CappedResponse(_USAGE_OPENER.open(request, timeout=timeout))


class _UsageDeadline(Exception):
    pass


@contextlib.contextmanager
def _usage_hold_signals():
    """A token refresh rotates the refresh token on the server: dying between
    the POST and saving the new pair would sign that app out. Termination and
    the update deadline wait until the block ends."""
    held = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, held)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextlib.contextmanager
def _usage_renewal_lock(name: str, wait_seconds: float = 10.0):
    """Yield True while holding this sign-in's renewal lock, False if busy."""
    lock_dir = STATE_HOME / "omarchy" / "ai-usage" / "locks"
    fd = -1
    try:
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(
            lock_dir / f"{name}.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError:
        yield False
        return
    try:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.2)
        yield True
    finally:
        os.close(fd)


def _usage_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _usage_today() -> str:
    return time.strftime("%Y-%m-%d")


def _usage_number(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _usage_base_record(agent_id: str) -> dict:
    return base_usage_record(agent_id, now_iso=_usage_now_iso())


def _usage_record_score(record: dict | None) -> int:
    if not record:
        return 0
    score = 0
    limits = record.get("limits") if isinstance(record.get("limits"), list) else []
    if limits:
        score += 10 + len(limits)
    if record.get("ready") is True:
        score += 4
    if record.get("hasLocalStats") is True:
        score += 2
    if _usage_number(record.get("todayTotalTokens")) > 0:
        score += 1
    if str(record.get("tierLabel") or "").strip():
        score += 1
    status = str(record.get("usageStatusText") or "").lower()
    if "unavailable" in status or "not loaded" in status or status == "unavailable":
        score -= 6
    return score


def _usage_load_state_file(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _usage_read_record(agent_id: str) -> dict | None:
    record = _usage_load_state_file(USAGE_STATE_DIR / f"{agent_id}.json")
    return _usage_normalize_record(agent_id, record) if record is not None else None


def _usage_normalize_record(agent_id: str, record: dict) -> dict:
    return normalize_usage_record(agent_id, record)


def _usage_write_record(agent_id: str, record: dict) -> None:
    try:
        USAGE_STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = USAGE_STATE_DIR / f".{agent_id}.{os.getpid()}.tmp"
        payload = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
        tmp.write_text(payload + "\n", encoding="utf-8")
        tmp.replace(USAGE_STATE_DIR / f"{agent_id}.json")
    except Exception:
        pass


def _usage_claude_collector() -> Path:
    # Omarchy's own collector, by absolute path: a PATH search would let any
    # file in ~/.local/bin stand in for it.
    return Path(os.environ.get("OMARCHY_PATH") or "/usr/share/omarchy") / "bin" / "omarchy-agent-usage-claude"


def _usage_run_claude_collector(*args: str) -> tuple[bool, str]:
    collector = _usage_claude_collector()
    if not collector.is_file():
        return False, f"{collector} not found"
    try:
        proc = subprocess.run(
            [str(collector), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception as exc:
        return False, f"{collector.name}: {exc}"
    record = (proc.stdout or "").strip()
    if proc.returncode != 0 or not record:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return False, f"{collector.name}: {detail[-1] if detail else f'exit {proc.returncode}'}"
    try:
        parsed = json.loads(record)
    except json.JSONDecodeError as exc:
        return False, f"{collector.name}: invalid JSON ({exc})"
    if not isinstance(parsed, dict):
        return False, f"{collector.name}: unexpected record type"
    _usage_write_record("claude", _usage_normalize_record("claude", parsed))
    return True, ""


def _usage_parse_updated_at(value: Any) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _usage_record_is_stale(record: dict | None) -> bool:
    if not record:
        return True
    updated = _usage_parse_updated_at(record.get("updatedAt"))
    if updated is None:
        return True
    return (time.time() - updated) > USAGE_STALE_SECONDS


def _usage_jwt_is_expired(token: str) -> bool:
    parts = str(token or "").split(".")
    if len(parts) < 2:
        return True
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        exp = payload.get("exp")
        if exp is None:
            return False
        return float(exp) <= time.time()
    except Exception:
        return False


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
        _CURSOR_BEARER = token if token and not _usage_jwt_is_expired(token) else ""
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
        with _usage_urlopen(request, timeout=20) as response:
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


def _usage_fraction_from_percent_value(value: Any) -> float | None:
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    if percent != percent:
        return None
    if percent > 1:
        percent /= 100.0
    return min(1.0, max(0.0, percent))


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
        with _usage_urlopen(request, timeout=20) as response:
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
    record = _usage_base_record("cursor")
    record.update(
        {
            "ready": True,
            "hasLocalStats": False,
            "usageStatusText": "",
            "authHelpText": "Live Cursor dashboard quota",
            "limits": limits,
            "tierLabel": tier,
            "updatedAt": _usage_now_iso(),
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
        percent = _usage_fraction_from_percent_value(body.get(key))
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


def _usage_collect_grokbot_local() -> dict:
    record = _usage_base_record("grokbot")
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


def _usage_merge_model_usage(left: dict, right: dict) -> dict:
    merged = {key: dict(value) for key, value in left.items() if isinstance(value, dict)}
    for model, bucket in right.items():
        if not isinstance(bucket, dict):
            continue
        target = merged.setdefault(
            model,
            {
                "inputTokens": 0,
                "outputTokens": 0,
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
            },
        )
        for field in target:
            target[field] = _usage_number(target.get(field)) + _usage_number(bucket.get(field))
    return merged


def _usage_merge_records(
    primary: dict | None,
    secondary: dict | None,
    *,
    agent_id: str,
) -> dict:
    if primary is None and secondary is None:
        return _usage_base_record(agent_id)
    if primary is None:
        return dict(secondary or _usage_base_record(agent_id))
    if secondary is None:
        return dict(primary)

    merged = dict(primary)
    primary_limits = primary.get("limits") if isinstance(primary.get("limits"), list) else []
    secondary_limits = secondary.get("limits") if isinstance(secondary.get("limits"), list) else []
    if secondary_limits and (not primary_limits or _usage_record_score(secondary) > _usage_record_score(primary)):
        merged["limits"] = secondary_limits
    elif primary_limits:
        merged["limits"] = primary_limits

    for field in ("tierLabel", "usageStatusText", "authHelpText"):
        if not str(merged.get(field) or "").strip() and str(secondary.get(field) or "").strip():
            merged[field] = secondary[field]

    for field in ("todayTotalTokens", "todayPrompts", "todaySessions"):
        merged[field] = max(_usage_number(merged.get(field)), _usage_number(secondary.get(field)))

    left_models = merged.get("modelUsage") if isinstance(merged.get("modelUsage"), dict) else {}
    right_models = secondary.get("modelUsage") if isinstance(secondary.get("modelUsage"), dict) else {}
    if right_models:
        merged["modelUsage"] = _usage_merge_model_usage(left_models, right_models)

    merged["ready"] = bool(merged.get("ready")) or bool(secondary.get("ready"))
    merged["hasLocalStats"] = bool(merged.get("hasLocalStats")) or bool(secondary.get("hasLocalStats"))

    primary_updated = _usage_parse_updated_at(primary.get("updatedAt"))
    secondary_updated = _usage_parse_updated_at(secondary.get("updatedAt"))
    if secondary_updated is not None and (primary_updated is None or secondary_updated > primary_updated):
        merged["updatedAt"] = secondary.get("updatedAt")
    return merged


def _usage_add_tokens(
    day: str,
    model: str,
    tokens: int,
    *,
    today: str,
    today_tokens: int,
    total_tokens: int,
    model_usage: dict,
) -> tuple[int, int]:
    if tokens <= 0:
        return today_tokens, total_tokens
    total_tokens += tokens
    if day == today:
        today_tokens += tokens
    bucket = model_usage.setdefault(
        model,
        {
            "inputTokens": 0,
            "outputTokens": 0,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0,
        },
    )
    bucket["outputTokens"] = _usage_number(bucket.get("outputTokens")) + tokens
    return today_tokens, total_tokens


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
                tokens = sum(_usage_number(v) for v in breakdown.values())
            else:
                tokens = _usage_number(item.get("totalTokens") or item.get("tokens"))
            if tokens <= 0:
                usage = item.get("usage") or {}
                tokens = _usage_number(usage.get("totalTokens") or usage.get("total_tokens"))
            if tokens <= 0:
                continue
            prompts += 1
            model = str(item.get("model") or item.get("modelName") or "cursor")
            today_tokens, total_tokens = _usage_add_tokens(
                today,
                model,
                tokens,
                today=today,
                today_tokens=today_tokens,
                total_tokens=total_tokens,
                model_usage=model_usage,
            )
    return today_tokens, total_tokens, prompts, model_usage


GROK_PROXY_BASE = "https://cli-chat-proxy.grok.com/v1"
GROK_TOKEN_AUTH = "xai-grok-cli"
GROK_TOKEN_ENDPOINT = "https://auth.x.ai/oauth2/token"
GROK_CREDITS_URL = "https://grok.com/grok_api_v2.GrokBuildBilling/GetGrokCreditsConfig"


def _usage_grok_home() -> Path:
    return Path(os.environ.get("GROK_HOME", str(Path.home() / ".grok")))


def _usage_field(data: dict, *names: str):
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    return None


def _usage_grok_auth_data() -> dict:
    path = _usage_grok_home() / "auth.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _usage_grok_auth_creds() -> tuple[str, str]:
    ranked: list[tuple[int, int, str, str]] = []
    for issuer, entry in _usage_grok_auth_data().items():
        if not isinstance(entry, dict):
            continue
        token = str(entry.get("key") or "").strip()
        if not token:
            continue
        user_id = str(entry.get("user_id") or "").strip()
        expired = 1 if _usage_jwt_is_expired(token) else 0
        preferred = 0 if str(issuer).startswith("https://auth.x.ai") else 1
        ranked.append((expired, preferred, token, user_id))
    if not ranked:
        return "", ""
    ranked.sort()
    return ranked[0][2], ranked[0][3]


def _usage_grok_write_auth(data: dict) -> None:
    path = _usage_grok_home() / "auth.json"
    _usage_write_private_json(path, data, indent=2)


def _usage_write_private_json(path: Path, data: dict, indent: int | None = None) -> None:
    """Atomically replace a credential file, keeping it owner-only (0600).

    The temp file is new (mkstemp: O_EXCL, 0600) and synced before the rename,
    so a crash or power cut leaves the old file or the new one, never a
    truncated or world-readable one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=indent) + ("\n" if indent else ""))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _usage_load_consent() -> dict:
    try:
        renew = json.loads(CONSENT_FILE.read_text(encoding="utf-8")).get("renew")
    except Exception:
        return {}
    return renew if isinstance(renew, dict) else {}


def _usage_consented(provider: str) -> bool:
    """Renewing a sign-in rewrites another app's credential file: only with consent."""
    return _usage_load_consent().get(provider) is True


def _usage_grok_refresh_auth() -> bool:
    """Silently refresh grok login via OIDC. Never logs tokens.

    Only xAI-issued entries are touched, and the file is re-read under a lock
    after the network call: a grok login that happened meanwhile is kept.
    """
    if not _usage_consented("grok"):
        return False
    needs_refresh = False
    for issuer, entry in _usage_grok_auth_data().items():
        if not isinstance(entry, dict) or not str(issuer).startswith("https://auth.x.ai"):
            continue
        token = str(entry.get("key") or "").strip()
        if not token or _usage_jwt_is_expired(token):
            needs_refresh = True
            break
    if not needs_refresh:
        return False

    with _usage_renewal_lock("grok") as held:
        if not held:
            return False
        data = _usage_grok_auth_data()
        if not data:
            return False
        refreshed: dict[str, dict] = {}
        for issuer, entry in data.items():
            if not isinstance(entry, dict) or not str(issuer).startswith("https://auth.x.ai"):
                continue
            token = str(entry.get("key") or "").strip()
            if token and not _usage_jwt_is_expired(token):
                continue
            refresh = str(entry.get("refresh_token") or "").strip()
            client_id = str(entry.get("oidc_client_id") or entry.get("client_id") or "").strip()
            if not client_id and "::" in str(issuer):
                client_id = str(issuer).split("::", 1)[1].strip()
            if not refresh or not client_id:
                continue
            body = urllib.parse.urlencode(
                {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id}
            ).encode("utf-8")
            req = urllib.request.Request(
                GROK_TOKEN_ENDPOINT,
                data=body,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            )
            with _usage_hold_signals():
                try:
                    with _usage_urlopen(req, timeout=20) as resp:
                        payload = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                except Exception:
                    continue
                if not isinstance(payload, dict):
                    continue
                new_token = str(payload.get("access_token") or "").strip()
                if not new_token:
                    continue
                refreshed[str(issuer)] = payload

        if not refreshed:
            return False
        # A grok login during the request holds the newer pair; keep it.
        current = _usage_grok_auth_data()
        changed = False
        for issuer, payload in refreshed.items():
            entry = current.get(issuer)
            if not isinstance(entry, dict) or entry.get("refresh_token") != data[issuer].get("refresh_token"):
                continue
            entry["key"] = str(payload.get("access_token") or "")
            new_refresh = str(payload.get("refresh_token") or "").strip()
            if new_refresh:
                entry["refresh_token"] = new_refresh
            try:
                expires_in = float(payload.get("expires_in") or 0)
            except (TypeError, ValueError):
                expires_in = 0.0
            if expires_in > 0:
                entry["expires_at"] = int(time.time()) + int(expires_in)
            changed = True
        if not changed:
            return False
        try:
            _usage_grok_write_auth(current)
        except OSError:
            return False
        return True


def _usage_grok_client_version() -> str:
    path = _usage_grok_home() / "version.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("version") or data.get("clientVersion") or "").strip()


def _usage_grok_proxy_json(
    path: str,
    surface: str = "interactive",
    *,
    _retried: bool = False,
) -> dict | None:
    token, user_id = _usage_grok_auth_creds()
    if not token:
        return None
    if _usage_jwt_is_expired(token) and not _retried:
        if _usage_grok_refresh_auth():
            return _usage_grok_proxy_json(path, surface, _retried=True)
    version = _usage_grok_client_version() or "1.0.13"
    headers = {
        "Authorization": f"Bearer {token}",
        "X-XAI-Token-Auth": GROK_TOKEN_AUTH,
        "Accept": "application/json",
        "User-Agent": f"grok/{version}",
        "x-grok-client-version": version,
        "x-grok-client-mode": surface if surface in ("interactive", "headless") else "interactive",
    }
    if user_id:
        headers["x-userid"] = user_id
    req = urllib.request.Request(
        f"{GROK_PROXY_BASE}{path}",
        method="GET",
        headers=headers,
    )
    try:
        with _usage_urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and not _retried and _usage_grok_refresh_auth():
            return _usage_grok_proxy_json(path, surface, _retried=True)
        return None
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _usage_supergrok_percent_value(value: Any) -> float | None:
    """SuperGrok billing percents are 0–100 (1 == 1% used)."""
    return _usage_cursor_settings_percent(value)


def _usage_supergrok_product_kind(name: str) -> str:
    key = str(name or "").lower().replace("_", "").replace(" ", "")
    if "build" in key:
        return "build"
    if "chat" in key:
        return "chat"
    if key in ("api", "productapi"):
        return "chat"
    return "other"


def _usage_supergrok_weekly_parts(config: dict) -> dict[str, float | None]:
    """Weekly SuperGrok parts: Chat + Grok Build. Not Cursor Grok."""
    credit = _usage_supergrok_percent_value(
        _usage_field(config, "creditUsagePercent", "credit_usage_percent")
    )
    chat: float | None = None
    build: float | None = None
    others: list[float] = []
    products = _usage_field(config, "productUsage", "product_usage")
    if isinstance(products, list):
        for item in products:
            if not isinstance(item, dict):
                continue
            frac = _usage_supergrok_percent_value(
                _usage_field(item, "usagePercent", "usage_percent", "percent")
            )
            if frac is None:
                continue
            kind = _usage_supergrok_product_kind(
                str(_usage_field(item, "product", "name", "label") or "")
            )
            if kind == "build":
                build = frac if build is None else min(1.0, build + frac)
            elif kind == "chat":
                chat = frac if chat is None else min(1.0, chat + frac)
            else:
                others.append(frac)
    combined: float | None = None
    if chat is not None and build is not None:
        combined = min(1.0, max(0.0, chat + build))
    elif others and (chat is not None or build is not None):
        combined = min(1.0, max(0.0, sum(others) + (chat or 0.0) + (build or 0.0)))
    return {
        "credit": credit,
        "chat": chat,
        "build": build,
        "combined": combined,
    }


def _usage_supergrok_weekly_fraction(config: dict) -> float | None:
    parts = _usage_supergrok_weekly_parts(config)
    combined = parts.get("combined")
    credit = parts.get("credit")
    if combined is not None and credit is not None:
        return max(float(combined), float(credit))
    if combined is not None:
        return float(combined)
    if credit is not None:
        return float(credit)
    chat = parts.get("chat")
    if chat is not None:
        return float(chat)
    build = parts.get("build")
    if build is not None:
        return float(build)
    return None


def _usage_plan_share_meta(product: str) -> tuple[str, str, str]:
    """Map billing product ids onto dashboard labels and bar styles."""
    key = str(product or "").lower().replace("_", "").replace(" ", "").replace("-", "")
    if key in ("cursor", "productcursor"):
        return "cursor", "Cursor", "accent"
    if key in ("grokbot", "bot", "sand"):
        return "grokbot", "Grok Bot", "grokbot"
    if key in ("grokchat", "chat", "productapi", "api"):
        return "chat", "Chat", "muted"
    if "build" in key:
        return "build", "Build", "grokbot"
    label = str(product or "Other").strip() or "Other"
    return key or "other", label, "muted"


def _usage_plan_shares_from_config(config: dict) -> list[dict[str, Any]]:
    """Absolute weekly-pool shares from unified SpaceXAI productUsage."""
    products = _usage_field(config, "productUsage", "product_usage")
    if not isinstance(products, list):
        return []
    shares: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in products:
        if not isinstance(item, dict):
            continue
        percent = _usage_supergrok_percent_value(
            _usage_field(item, "usagePercent", "usage_percent", "percent")
        )
        if percent is None:
            continue
        share_id, label, bar_style = _usage_plan_share_meta(
            str(_usage_field(item, "product", "name", "label") or "")
        )
        if share_id in seen:
            for existing in shares:
                if existing["id"] == share_id:
                    existing["percent"] = max(float(existing["percent"]), float(percent))
                    break
            continue
        seen.add(share_id)
        shares.append(
            {
                "id": share_id,
                "label": label,
                "percent": float(percent),
                "barStyle": bar_style,
            }
        )
    order = {"cursor": 0, "grokbot": 1, "chat": 2, "build": 3}
    shares.sort(key=lambda row: (order.get(str(row["id"]), 50), str(row["label"])))
    return shares


def _usage_proto_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while pos < len(data):
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7
        if shift > 70:
            break
    return value, pos


def _usage_proto_fields(data: bytes):
    pos = 0
    while pos < len(data):
        key, pos = _usage_proto_varint(data, pos)
        number = key >> 3
        wire = key & 0x07
        if wire == 0:
            value, pos = _usage_proto_varint(data, pos)
            yield number, wire, value
        elif wire == 1:
            if pos + 8 > len(data):
                return
            yield number, wire, data[pos : pos + 8]
            pos += 8
        elif wire == 2:
            length, pos = _usage_proto_varint(data, pos)
            if pos + length > len(data):
                return
            yield number, wire, data[pos : pos + length]
            pos += length
        elif wire == 5:
            if pos + 4 > len(data):
                return
            yield number, wire, data[pos : pos + 4]
            pos += 4
        else:
            return


def _usage_grpc_web_payloads(data: bytes) -> list[bytes]:
    payloads: list[bytes] = []
    index = 0
    while index + 5 <= len(data):
        flags = data[index]
        length = int.from_bytes(data[index + 1 : index + 5], "big")
        start = index + 5
        end = start + length
        if end > len(data):
            break
        chunk = data[start:end]
        index = end
        if flags & 0x80:
            continue
        payloads.append(chunk)
    if not payloads and data:
        payloads = [data]
    return payloads


def _usage_grok_web_credits(token: str) -> tuple[float | None, str]:
    """Settings → Usage weekly SuperGrok percent from grok.com."""
    if not token:
        return None, ""
    req = urllib.request.Request(
        GROK_CREDITS_URL,
        data=b"\x00\x00\x00\x00\x00",
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "X-XAI-Token-Auth": GROK_TOKEN_AUTH,
            "Content-Type": "application/grpc-web+proto",
            "Accept": "application/grpc-web+proto",
            "X-Grpc-Web": "1",
            "Origin": "https://grok.com",
            "Referer": "https://grok.com/",
        },
    )
    try:
        with _usage_urlopen(req, timeout=20) as resp:
            raw = resp.read()
    except Exception:
        return None, ""
    percent: float | None = None
    resets = ""
    for payload in _usage_grpc_web_payloads(raw):
        config = None
        for number, wire, value in _usage_proto_fields(payload):
            if number == 1 and wire == 2 and isinstance(value, (bytes, bytearray)):
                config = bytes(value)
                break
        if config is None:
            config = payload
        for number, wire, value in _usage_proto_fields(config):
            if number == 1 and wire == 5 and isinstance(value, (bytes, bytearray)) and len(value) == 4:
                parsed = struct.unpack("<f", value)[0]
                if parsed == parsed and 0.0 <= parsed <= 100.0:
                    percent = _usage_supergrok_percent_value(parsed)
            elif number in (5, 8) and wire == 2 and isinstance(value, (bytes, bytearray)):
                period = bytes(value)
                for pnum, pwire, pval in _usage_proto_fields(period):
                    if pnum == 2 and pwire == 2 and isinstance(pval, (bytes, bytearray)):
                        text = bytes(pval).decode("utf-8", errors="replace").strip()
                        if text:
                            resets = resets or text
    return percent, resets


def _usage_grok_billing_snapshot() -> dict:
    snap = {
        "signed_in": bool(_usage_grok_auth_creds()[0]),
        "percent": None,
        "resets_at": "",
        "tier": "SuperGrok",
    }
    token, _user_id = _usage_grok_auth_creds()
    if token and _usage_jwt_is_expired(token):
        _usage_grok_refresh_auth()
        token, _user_id = _usage_grok_auth_creds()
    snap["signed_in"] = bool(token)

    billing = None
    product_total: float | None = None
    credit: float | None = None
    plan_shares: list[dict[str, Any]] = []
    unified_billing = False
    resets = ""
    for surface in ("interactive", "headless"):
        payload = _usage_grok_proxy_json("/billing?format=credits", surface=surface)
        if not isinstance(payload, dict):
            continue
        if billing is None:
            billing = payload
        cfg = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        if not isinstance(cfg, dict):
            continue
        shares = _usage_plan_shares_from_config(cfg)
        if shares and (not plan_shares or len(shares) >= len(plan_shares)):
            plan_shares = shares
        if cfg.get("isUnifiedBillingUser") is True or cfg.get("is_unified_billing_user") is True:
            unified_billing = True
        parts = _usage_supergrok_weekly_parts(cfg)
        if parts.get("combined") is not None:
            product_total = (
                float(parts["combined"])
                if product_total is None
                else max(product_total, float(parts["combined"]))
            )
        if parts.get("credit") is not None:
            credit = (
                float(parts["credit"]) if credit is None else max(credit, float(parts["credit"]))
            )
        period = _usage_field(cfg, "currentPeriod", "current_period")
        period = period if isinstance(period, dict) else {}
        resets = resets or str(
            _usage_field(period, "end")
            or _usage_field(cfg, "billingPeriodEnd", "billing_period_end")
            or ""
        )

    web_percent, web_resets = _usage_grok_web_credits(token)
    resets = resets or web_resets

    if unified_billing and credit is not None:
        percent = credit
        if web_percent is not None:
            percent = max(percent, web_percent)
    elif product_total is not None:
        percent = product_total
        if web_percent is not None:
            percent = max(percent, web_percent)
        if credit is not None:
            percent = max(percent, credit)
    elif web_percent is not None:
        percent = web_percent
    else:
        percent = credit

    if percent is None and billing is None and web_percent is None and not plan_shares:
        return snap

    tier = "SuperGrok"
    if isinstance(billing, dict):
        tier = str(
            _usage_field(billing, "subscriptionTier", "subscription_tier") or ""
        ).strip() or tier
    settings = _usage_grok_proxy_json("/settings")
    if isinstance(settings, dict):
        display = str(
            _usage_field(settings, "subscription_tier_display", "subscriptionTierDisplay")
            or ""
        ).strip()
        if display:
            tier = display
    snap["percent"] = percent
    snap["resets_at"] = str(resets or "")
    snap["tier"] = tier or "SuperGrok"
    snap["unified"] = unified_billing
    if plan_shares:
        snap["planShares"] = plan_shares
    return snap


def _usage_collect_grok_local() -> dict:
    record = _usage_base_record("grok")
    grok_home = _usage_grok_home()
    today = _usage_today()
    today_tokens = 0
    total_tokens = 0
    model_usage: dict = {}
    sessions = 0

    if grok_home.is_dir():
        for path in grok_home.glob("sessions/**/updates.jsonl"):
            sessions += 1
            try:
                with path.open(encoding="utf-8", errors="replace") as handle:
                    for raw in handle:
                        raw = raw.strip()
                        if not raw:
                            continue
                        try:
                            entry = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if entry.get("type") != "turn_completed":
                            continue
                        usage = entry.get("usage") or {}
                        tokens = _usage_number(usage.get("total_tokens"))
                        if not tokens:
                            tokens = (
                                _usage_number(usage.get("input_tokens"))
                                + _usage_number(usage.get("output_tokens"))
                                + _usage_number(usage.get("cache_read_input_tokens"))
                                + _usage_number(usage.get("cache_creation_input_tokens"))
                            )
                        if tokens <= 0:
                            continue
                        ts = entry.get("timestamp") or entry.get("created_at") or path.stat().st_mtime
                        if isinstance(ts, (int, float)):
                            if ts > 10_000_000_000:
                                ts = ts / 1000
                            day = time.strftime("%Y-%m-%d", time.localtime(ts))
                        else:
                            day = str(ts)[:10] if ts else today
                        model = str(entry.get("model") or usage.get("model") or "grok")
                        today_tokens, total_tokens = _usage_add_tokens(
                            day,
                            model,
                            tokens,
                            today=today,
                            today_tokens=today_tokens,
                            total_tokens=total_tokens,
                            model_usage=model_usage,
                        )
            except OSError:
                continue

    record["todayTotalTokens"] = today_tokens
    record["todayPrompts"] = today_tokens
    record["todaySessions"] = sessions
    record["modelUsage"] = model_usage

    snap = _usage_grok_billing_snapshot()
    if snap.get("tier"):
        record["tierLabel"] = str(snap.get("tier") or "SuperGrok")
    if snap.get("unified") is True:
        record["unifiedBilling"] = True
    shares = snap.get("planShares")
    if isinstance(shares, list) and shares:
        record["planShares"] = shares
    percent = snap.get("percent")
    if percent is not None:
        limit = {
            "label": "Usage",
            "title": "Usage",
            "percent": percent,
        }
        resets = str(snap.get("resets_at") or "").strip()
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

    if snap.get("signed_in"):
        record["ready"] = True
        record["hasLocalStats"] = True
        record["usageStatusText"] = "Signed in — SuperGrok weekly quota not loaded yet"
        record["authHelpText"] = "Run `grok login`, then refresh."
        return record
    if total_tokens > 0:
        record.update(
            {
                "ready": True,
                "hasLocalStats": True,
                "usageStatusText": "Estimated from local Grok sessions",
                "authHelpText": "Quota bar needs `grok login` for SuperGrok Chat + Grok Build.",
            }
        )
        return record
    record["usageStatusText"] = "SuperGrok usage not loaded"
    record["authHelpText"] = (
        "Run `grok login` on this machine, then refresh SuperGrok usage."
    )
    return record


def _usage_collect_cursor_local() -> dict:
    record = _usage_base_record("cursor")
    dbs = _usage_cursor_vscdb_paths()
    if not dbs:
        record["usageStatusText"] = "Cursor database not found"
        record["authHelpText"] = (
            "Sign in to Cursor on this machine. "
            "Looked under ~/.config/Cursor, ~/.config/cursor, ~/.cursor, and snap paths."
        )
        return record

    today = _usage_today()
    today_tokens = 0
    total_tokens = 0
    prompts = 0
    model_usage: dict = {}
    errors: list[str] = []

    for db in dbs:
        try:
            t_day, t_total, t_prompts, t_models = _usage_scan_cursor_vscdb(db, today)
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
                merged[field] += _usage_number(bucket.get(field))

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


def _usage_parse_reset_datetime(value: Any) -> time.struct_time | None:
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


def _usage_reset_caption(resets_at: Any) -> str:
    reset = _usage_parse_reset_datetime(resets_at)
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


def _usage_limit_percent(limit: dict) -> float | None:
    try:
        percent = float(limit.get("percent"))
    except (TypeError, ValueError):
        return None
    if percent != percent:
        return None
    if percent > 1:
        percent /= 100.0
    return min(1.0, max(0.0, percent))


def _usage_panel_limit(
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
        reset_caption = _usage_reset_caption(reset)
        if reset_caption:
            entry["resetCaption"] = reset_caption
    return entry


def _usage_pick_limit(limits: list[dict], *needles: str) -> dict | None:
    for entry in limits:
        hay = " ".join(
            str(entry.get(key) or "")
            for key in ("label", "title", "kind", "period")
        ).lower()
        if any(needle in hay for needle in needles):
            return entry
    return None


CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_REFRESH_MARGIN_MS = 5 * 60 * 1000
# Cloudflare in front of the token endpoint bans Python's default User-Agent (error 1010).
CLAUDE_USER_AGENT = f"omarchy-ai-usage/{APP_VERSION}"


def _usage_claude_credentials_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    return Path(os.path.expanduser(base)) / ".credentials.json"


def _usage_claude_refresh_login() -> bool:
    """Renew Claude Code's sign-in the way Claude Code does. Never logs tokens.

    Claude Code only refreshes while it runs, so a panel that just watches
    usage would find the token lapsed within hours and stop updating.
    """
    if not _usage_consented("claude"):
        return False
    path = _usage_claude_credentials_path()
    with _usage_renewal_lock("claude") as held:
        if not held:
            return False
        try:
            login = json.loads(path.read_text(encoding="utf-8")).get("claudeAiOauth")
        except Exception:
            return False
        if not isinstance(login, dict):
            return False
        refresh = str(login.get("refreshToken") or "").strip()
        if not refresh or _usage_number(login.get("expiresAt")) - CLAUDE_REFRESH_MARGIN_MS > time.time() * 1000:
            return False

        body = {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": CLAUDE_OAUTH_CLIENT_ID}
        scopes = login.get("scopes")
        if isinstance(scopes, list) and scopes:
            body["scope"] = " ".join(str(scope) for scope in scopes)
        request = urllib.request.Request(
            CLAUDE_TOKEN_URL,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": CLAUDE_USER_AGENT,
            },
        )
        with _usage_hold_signals():
            try:
                with _usage_urlopen(request, timeout=30) as response:
                    payload = json.loads(response.read().decode("utf-8", errors="replace") or "{}")
            except Exception:
                return False
        if not isinstance(payload, dict):
            return False
        access = str(payload.get("access_token") or "").strip()
        try:
            expires_in = float(payload.get("expires_in") or 0)
        except (TypeError, ValueError):
            expires_in = 0.0
        if not access or expires_in <= 0:
            return False

        # A Claude Code that renewed meanwhile holds the newer pair; keep it.
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return False
        current = data.get("claudeAiOauth") if isinstance(data, dict) else None
        if not isinstance(current, dict) or current.get("refreshToken") != refresh:
            return False
        now_ms = time.time() * 1000
        current["accessToken"] = access
        current["refreshToken"] = str(payload.get("refresh_token") or refresh)
        current["expiresAt"] = int(now_ms + expires_in * 1000)
        refresh_life = _usage_number(payload.get("refresh_token_expires_in"))
        if refresh_life > 0:
            current["refreshTokenExpiresAt"] = int(now_ms + refresh_life * 1000)
        scope = payload.get("scope")
        if isinstance(scope, str) and scope.strip():
            current["scopes"] = scope.split()

        try:
            _usage_write_private_json(path, data)
        except OSError:
            return False
        return True


CLAUDE_SCOPED_WINDOWS = (
    (" Session", "Current session"),
    (" Weekly", "Current week"),
    (" Monthly", "Current month"),
)


def _usage_claude_reset_caption(resets_at: Any) -> str:
    """Windows closing within a day read better as a clock time than a date."""
    reset_ts = _usage_parse_updated_at(resets_at)
    if reset_ts is None:
        return ""
    seconds_left = reset_ts - time.time()
    if seconds_left <= 0:
        return ""
    if seconds_left >= 86400:
        return _usage_reset_caption(resets_at)
    reset_local = time.localtime(reset_ts)
    clock = time.strftime("%H:%M", reset_local)
    if reset_local[:3] != time.localtime()[:3]:
        clock = "tomorrow " + clock
    minutes = int(seconds_left // 60)
    if minutes < 1:
        return f"Resets {clock}"
    if minutes < 60:
        return f"Resets {clock} ({minutes} min left)"
    return f"Resets {clock} ({minutes // 60} h {minutes % 60} min left)"


def _usage_claude_panel_limits(limits: list[dict]) -> list[dict]:
    """Map omarchy-agent-usage-claude windows onto claude.ai's usage wording."""
    rows: list[dict] = []
    for entry in limits:
        percent = _usage_limit_percent(entry)
        if percent is None:
            continue
        label = str(entry.get("title") or entry.get("label") or "").strip()
        bar_style = "accent"
        if label.startswith("Session ("):
            label = "Current session"
        elif label.startswith("Weekly ("):
            label = "Current week · All models"
        else:
            # Model-scoped windows arrive as "<model> <Window>", e.g. "Opus 5 Weekly".
            for suffix, window in CLAUDE_SCOPED_WINDOWS:
                if label.endswith(suffix) and len(label) > len(suffix):
                    label = f"{window} · {label[: -len(suffix)].strip()}"
                    break
            bar_style = "muted"
        resets_at = entry.get("resetsAt")
        rows.append(
            _usage_panel_limit(
                label or "Usage",
                percent,
                bar_style=bar_style,
                caption=_usage_claude_reset_caption(resets_at),
                resets_at=resets_at,
            )
        )
    return rows


def _usage_claude_checked_ago() -> str:
    cache = (
        Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
        / "omarchy" / "agent-usage" / "claude-limits.json"
    )
    try:
        fetched = float(json.loads(cache.read_text(encoding="utf-8")).get("fetchedAtMs") or 0) / 1000
    except Exception:
        return ""
    if fetched <= 0:
        return ""
    minutes = max(0, int((time.time() - fetched) // 60))
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} days ago"


def _usage_claude_notice(usage_status: str, panel_limits: list[dict]) -> str:
    """The collector keeps its last numbers once the sign-in lapses; say so."""
    if not panel_limits or usage_status.lower() != "sign-in expired":
        return ""
    ago = _usage_claude_checked_ago()
    checked = f"Last checked {ago}" if ago else "Last known numbers"
    return f"{checked}: Claude Code's sign-in expired. Start Claude Code or run `claude auth login` to refresh."


def _usage_grok_sign_in_lapsed() -> bool:
    token, _user_id = _usage_grok_auth_creds()
    return bool(token) and _usage_jwt_is_expired(token)


def _usage_ago(timestamp: float) -> str:
    minutes = max(0, int((time.time() - timestamp) // 60))
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} days ago"


def _usage_configure_providers() -> None:
    """Wire shared notice helpers onto each live provider once."""
    for provider in LIVE_PROVIDERS:
        provider.parse_updated_at = _usage_parse_updated_at
        provider.ago = _usage_ago
        provider.stale_seconds = USAGE_STALE_SECONDS
        provider.renew_help = CURSOR_RENEW_HELP


def _usage_panel_agent(agent_id: str, record: dict | None) -> dict:
    provider = provider_for(agent_id)
    if record is None:
        if provider is not None:
            status, help_text = provider.missing_help
            name = provider.name
        else:
            status, help_text = USAGE_MISSING_HELP.get(
                agent_id, ("No usage data yet", "Open the panel again to collect usage.")
            )
            name = AGENT_USAGE_NAMES.get(agent_id, agent_id)
        return {
            "id": agent_id,
            "name": name,
            "available": False,
            "ready": False,
            "tierLabel": "",
            "usageStatusText": status,
            "authHelpText": help_text,
            "todayTotalTokens": 0,
            "todayPrompts": 0,
            "limits": [],
            "notice": "",
            "renewOffered": False,
            "updatedAt": _usage_now_iso(),
        }

    limits = record.get("limits") if isinstance(record.get("limits"), list) else []
    raw_limits = [limit for limit in limits if isinstance(limit, dict)]
    if provider is not None:
        panel_limits = provider.panel_limits(raw_limits)
        usage_status, auth_help = provider.normalize_auth_help(record)
        notice = provider.notice(usage_status, panel_limits, record)
        renew_offered = (
            provider.renewable
            and not _usage_consented(agent_id)
            and provider.sign_in_lapsed(usage_status)
        )
        display_name = str(record.get("name") or provider.name)
    else:
        # Dormant paths (e.g. Claude) keep their dedicated helpers until the follow-up deletion.
        panel_limits = _usage_claude_panel_limits(raw_limits) if agent_id == "claude" else raw_limits
        usage_status = str(record.get("usageStatusText") or "").strip()
        auth_help = str(record.get("authHelpText") or "").strip()
        if agent_id == "claude":
            auth_help = auth_help.replace(" Local Claude Code stats are still shown.", "")
            if usage_status.lower() == "waiting for auth":
                auth_help = "Start Claude Code or run `claude auth login`."
            notice = _usage_claude_notice(usage_status, panel_limits)
            renew_offered = (
                agent_id in RENEWABLE_SIGN_INS
                and not _usage_consented(agent_id)
                and usage_status.lower() == "sign-in expired"
            )
        else:
            notice = ""
            renew_offered = False
        display_name = str(record.get("name") or AGENT_USAGE_NAMES.get(agent_id, agent_id))
    ready = record.get("ready") is True
    has_stats = record.get("hasLocalStats") is True or bool(record.get("modelUsage"))
    has_tokens = _usage_number(record.get("todayTotalTokens")) > 0
    has_prompts = _usage_number(record.get("todayPrompts")) > 0
    has_limits = bool(panel_limits)
    has_tier = bool(str(record.get("tierLabel") or "").strip())
    available = ready or has_stats or has_limits or has_tier or has_tokens or has_prompts
    payload = {
        "id": agent_id,
        "name": display_name,
        "available": available,
        "ready": ready,
        "tierLabel": str(record.get("tierLabel") or ""),
        "usageStatusText": usage_status,
        "authHelpText": auth_help,
        "todayTotalTokens": _usage_number(record.get("todayTotalTokens")),
        "todayPrompts": _usage_number(record.get("todayPrompts")),
        "limits": panel_limits,
        "notice": notice,
        # Offered only while a sign-in has lapsed and nobody has said yes yet.
        "renewOffered": renew_offered,
        "updatedAt": str(record.get("updatedAt") or _usage_now_iso()),
    }
    shares = record.get("planShares")
    if isinstance(shares, list) and shares:
        payload["planShares"] = shares
    if record.get("unifiedBilling") is True:
        payload["unifiedBilling"] = True
    return payload


def _usage_limit_entry_percent(limit: dict | None) -> float | None:
    if not isinstance(limit, dict):
        return None
    value = limit.get("percent")
    if value is None:
        return None
    try:
        percent = float(value)
    except (TypeError, ValueError):
        return None
    if not (percent == percent):  # NaN
        return None
    if percent > 1:
        percent /= 100.0
    return min(1.0, max(0.0, percent))


def _usage_spacexai_panel_agent(providers: dict[str, dict]) -> dict:
    """One SpaceXAI plan meter plus Cursor / Grok Bot / Chat pool shares."""
    cursor = providers.get("cursor") or {}
    grokbot = providers.get("grokbot") or {}
    grok = providers.get("grok") or {}

    cursor_limits = [limit for limit in (cursor.get("limits") or []) if isinstance(limit, dict)]
    cursor_main = cursor_limits[0] if cursor_limits else None
    bot = next((limit for limit in (grokbot.get("limits") or []) if isinstance(limit, dict)), None)
    build = next((limit for limit in (grok.get("limits") or []) if isinstance(limit, dict)), None)

    shared = []
    for limit in (cursor_main, bot, build):
        percent = _usage_limit_entry_percent(limit)
        if percent is not None:
            shared.append((percent, limit))
    unified = max((item[0] for item in shared), default=None)
    reset_source = next((item[1] for item in shared), {}) or {}

    breakdown: list[dict[str, Any]] = []
    plan_shares = grok.get("planShares") if isinstance(grok.get("planShares"), list) else []
    if plan_shares:
        for share in plan_shares:
            if not isinstance(share, dict):
                continue
            percent = _usage_limit_entry_percent(share)
            if percent is None:
                continue
            breakdown.append(
                {
                    "id": str(share.get("id") or share.get("label") or "share"),
                    "label": str(share.get("label") or share.get("id") or "Usage"),
                    "detail": "",
                    "percent": percent,
                    "barStyle": str(share.get("barStyle") or "accent"),
                }
            )
        share_total = sum(float(row["percent"]) for row in breakdown)
        if share_total > 0:
            unified = max(unified or 0.0, min(1.0, share_total))
    else:
        if cursor_main is not None and _usage_limit_entry_percent(cursor_main) is not None:
            breakdown.append(
                {
                    "id": "cursor",
                    "label": "Cursor",
                    "detail": "",
                    "percent": _usage_limit_entry_percent(cursor_main),
                    "barStyle": "accent",
                }
            )
        if bot is not None and _usage_limit_entry_percent(bot) is not None:
            breakdown.append(
                {
                    "id": "grokbot",
                    "label": "Grok Bot",
                    "detail": "",
                    "percent": _usage_limit_entry_percent(bot),
                    "barStyle": "grokbot",
                }
            )
        if build is not None and _usage_limit_entry_percent(build) is not None:
            breakdown.append(
                {
                    "id": "chat",
                    "label": "Chat",
                    "detail": "",
                    "percent": _usage_limit_entry_percent(build),
                    "barStyle": "muted",
                }
            )

    available = any(bool(agent.get("available")) for agent in (cursor, grokbot, grok))
    ready = any(bool(agent.get("ready")) for agent in (cursor, grokbot, grok))
    status_parts = [
        str(agent.get("usageStatusText") or "").strip()
        for agent in (cursor, grokbot, grok)
        if str(agent.get("usageStatusText") or "").strip()
    ]
    help_parts = [
        str(agent.get("authHelpText") or "").strip()
        for agent in (cursor, grokbot, grok)
        if str(agent.get("authHelpText") or "").strip()
    ]
    # Prefer Cursor's live-dashboard note; fall back to the first useful line.
    auth_help = ""
    for text_help in help_parts:
        if "Live Cursor" in text_help or "dashboard" in text_help.lower():
            auth_help = text_help
            break
    if not auth_help and help_parts:
        auth_help = help_parts[0]
    usage_status = status_parts[0] if status_parts else ""
    if available and breakdown:
        usage_status = ""
        auth_help = auth_help if "expired" in auth_help.lower() or "sign" in auth_help.lower() else ""

    tier = str(cursor.get("tierLabel") or "").strip()
    if not tier:
        tier = str(grok.get("tierLabel") or "").strip()
    if not tier:
        tier = "SpaceXAI Plan"

    updated_candidates = [
        str(agent.get("updatedAt") or "")
        for agent in (cursor, grokbot, grok)
        if agent.get("updatedAt")
    ]
    updated_at = max(updated_candidates) if updated_candidates else _usage_now_iso()

    limits = []
    if unified is not None:
        limits.append(
            _usage_panel_limit(
                "Usage",
                unified,
                bar_style="accent",
                caption=(
                    "Shared SpaceXAI weekly allowance. Breakdown is each product's share of that pool."
                ),
                resets_at=reset_source.get("resetsAt"),
            )
        )

    return {
        "id": "spacexai",
        "name": "SpaceXAI",
        "available": available,
        "ready": ready,
        "tierLabel": tier,
        "usageStatusText": usage_status,
        "authHelpText": auth_help,
        "todayTotalTokens": 0,
        "todayPrompts": 0,
        "limits": limits,
        "breakdown": breakdown,
        "notice": str(grok.get("notice") or ""),
        "renewOffered": bool(grok.get("renewOffered")),
        "updatedAt": updated_at,
    }


def cmd_ai_usage(refresh: bool = False) -> int:
    _usage_configure_providers()
    missing = any(_usage_read_record(p.id) is None for p in LIVE_PROVIDERS)
    stale = any(_usage_record_is_stale(_usage_read_record(p.id)) for p in LIVE_PROVIDERS)
    if refresh:
        cmd_ai_usage_update()
        missing = any(_usage_read_record(p.id) is None for p in LIVE_PROVIDERS)
        stale = any(_usage_record_is_stale(_usage_read_record(p.id)) for p in LIVE_PROVIDERS)
    providers = {
        p.id: _usage_panel_agent(p.id, _usage_read_record(p.id))
        for p in LIVE_PROVIDERS
    }
    agents = [_usage_spacexai_panel_agent(providers)]
    print(json.dumps(
        {
            "agents": agents,
            "updatedAt": _usage_now_iso(),
            "stale": bool(missing or stale),
        },
        separators=(",", ":"),
    ))
    return 0



def _usage_carry_limits(previous: dict | None, record: dict) -> dict:
    """No live numbers this run: keep the last ones with the time they were
    fetched, so the panel marks them stale instead of passing them off as new.
    Windows that have reset since are dropped; their numbers no longer apply."""
    old = previous.get("limits") if isinstance(previous, dict) and isinstance(previous.get("limits"), list) else []
    now = time.time()
    kept = []
    for limit in old:
        if not isinstance(limit, dict):
            continue
        reset = _usage_parse_updated_at(limit.get("resetsAt"))
        if reset is not None and reset <= now:
            continue
        kept.append(limit)
    if not kept:
        return record
    fetched = previous.get("limitsFetchedAt") or previous.get("updatedAt") or record.get("updatedAt")
    carried = dict(record)
    carried.update({"limits": kept, "ready": True, "limitsFetchedAt": fetched, "updatedAt": fetched})
    if not carried.get("tierLabel") and previous.get("tierLabel"):
        carried["tierLabel"] = previous["tierLabel"]
    return carried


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


def _usage_collect_grokbot() -> dict:
    record = _usage_collect_grokbot_local()
    if not record.get("limits") and not _usage_cursor_bearer():
        record["authHelpText"] = CURSOR_RENEW_HELP
    return record


def _usage_update_provider(agent_id: str, collect) -> None:
    # Built from this run only: merging the previous file kept old numbers
    # under a fresh timestamp, and summed counters on every update.
    previous = _usage_read_record(agent_id)
    record = collect()
    if isinstance(record.get("limits"), list) and record["limits"]:
        record["limitsFetchedAt"] = record.get("updatedAt") or _usage_now_iso()
    else:
        record = _usage_carry_limits(previous, record)
    _usage_write_record(agent_id, record)


def _usage_deadline(_signum, _frame):
    raise _UsageDeadline("update exceeded its time limit")


def cmd_ai_usage_update() -> int:
    _usage_configure_providers()
    USAGE_STATE_DIR.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGALRM, _usage_deadline)
    signal.alarm(USAGE_UPDATE_DEADLINE_SECONDS)
    failed: list[str] = []

    # One provider's bad data must not stop the others.
    for provider in LIVE_PROVIDERS:
        try:
            _usage_update_provider(provider.id, provider.collect)
        except _UsageDeadline:
            raise
        except Exception as exc:
            failed.append(f"{provider.id}: {type(exc).__name__}")

    for line in failed:
        print(f"update {line}", file=sys.stderr)
    return 1 if failed else 0


def cmd_consent(provider: str, value: str | None) -> int:
    renew = _usage_load_consent()
    if value is None:
        print("on" if renew.get(provider) is True else "off")
        return 0
    renew[provider] = value == "on"
    CONSENT_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONSENT_FILE.with_name(f".{CONSENT_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"renew": renew}, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONSENT_FILE)
    print(f"{provider} sign-in renewal: {value}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Usage backend for the Omarchy bar panel")
    parser.add_argument("--version", action="version", version=APP_VERSION)
    sub = parser.add_subparsers(dest="command")

    read = sub.add_parser("read", help="Print the panel JSON for the shared SpaceXAI plan")
    read.add_argument("--refresh", action="store_true", help="Run update before reading the state files")
    sub.add_parser("update", help="Refresh the usage state files")
    consent = sub.add_parser(
        "consent",
        help="Allow or forbid renewing a lapsed sign-in (rewrites that app's credential file)",
    )
    consent.add_argument("provider", choices=RENEWABLE_SIGN_INS)
    consent.add_argument("value", nargs="?", choices=("on", "off"), help="Omit to print the current setting")

    args = parser.parse_args(argv)
    if args.command == "read":
        return cmd_ai_usage(refresh=args.refresh)
    if args.command == "update":
        return cmd_ai_usage_update()
    if args.command == "consent":
        return cmd_consent(args.provider, args.value)
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())


