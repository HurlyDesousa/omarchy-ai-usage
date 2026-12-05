"""SuperGrok (grok CLI) provider adapter — collection + panel presentation."""

from __future__ import annotations

import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ai_usage.limits import limit_percent, panel_limit, pick_limit
from ai_usage.providers.base import UsageProvider
from ai_usage.support import (
    add_tokens,
    consented,
    field,
    hold_signals,
    jwt_is_expired,
    make_base_record,
    number,
    renewal_lock,
    today,
    urlopen,
    write_private_json,
)

GROK_RENEW_HELP = "The grok CLI's sign-in expired. Run `grok login` to refresh it."

GROK_PROXY_BASE = "https://cli-chat-proxy.grok.com/v1"
GROK_TOKEN_AUTH = "xai-grok-cli"
GROK_TOKEN_ENDPOINT = "https://auth.x.ai/oauth2/token"
GROK_CREDITS_URL = "https://grok.com/grok_api_v2.GrokBuildBilling/GetGrokCreditsConfig"

def _usage_grok_home() -> Path:
    return Path(os.environ.get("GROK_HOME", str(Path.home() / ".grok")))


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
        expired = 1 if jwt_is_expired(token) else 0
        preferred = 0 if str(issuer).startswith("https://auth.x.ai") else 1
        ranked.append((expired, preferred, token, user_id))
    if not ranked:
        return "", ""
    ranked.sort()
    return ranked[0][2], ranked[0][3]


def _usage_grok_write_auth(data: dict) -> None:
    path = _usage_grok_home() / "auth.json"
    write_private_json(path, data, indent=2)

def _usage_grok_refresh_auth() -> bool:
    """Silently refresh grok login via OIDC. Never logs tokens.

    Only xAI-issued entries are touched, and the file is re-read under a lock
    after the network call: a grok login that happened meanwhile is kept.
    """
    if not consented("grok"):
        return False
    needs_refresh = False
    for issuer, entry in _usage_grok_auth_data().items():
        if not isinstance(entry, dict) or not str(issuer).startswith("https://auth.x.ai"):
            continue
        token = str(entry.get("key") or "").strip()
        if not token or jwt_is_expired(token):
            needs_refresh = True
            break
    if not needs_refresh:
        return False

    with renewal_lock("grok") as held:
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
            if token and not jwt_is_expired(token):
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
            with hold_signals():
                try:
                    with urlopen(req, timeout=20) as resp:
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
    if jwt_is_expired(token) and not _retried:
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
        with urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403) and not _retried and _usage_grok_refresh_auth():
            return _usage_grok_proxy_json(path, surface, _retried=True)
        return None
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None

def settings_percent(value: Any) -> float | None:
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

def _usage_supergrok_percent_value(value: Any) -> float | None:
    """SuperGrok billing percents are 0–100 (1 == 1% used)."""
    return settings_percent(value)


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
        field(config, "creditUsagePercent", "credit_usage_percent")
    )
    chat: float | None = None
    build: float | None = None
    others: list[float] = []
    products = field(config, "productUsage", "product_usage")
    if isinstance(products, list):
        for item in products:
            if not isinstance(item, dict):
                continue
            frac = _usage_supergrok_percent_value(
                field(item, "usagePercent", "usage_percent", "percent")
            )
            if frac is None:
                continue
            kind = _usage_supergrok_product_kind(
                str(field(item, "product", "name", "label") or "")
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
    products = field(config, "productUsage", "product_usage")
    if not isinstance(products, list):
        return []
    shares: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in products:
        if not isinstance(item, dict):
            continue
        percent = _usage_supergrok_percent_value(
            field(item, "usagePercent", "usage_percent", "percent")
        )
        if percent is None:
            continue
        share_id, label, bar_style = _usage_plan_share_meta(
            str(field(item, "product", "name", "label") or "")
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
        with urlopen(req, timeout=20) as resp:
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
    if token and jwt_is_expired(token):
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
        period = field(cfg, "currentPeriod", "current_period")
        period = period if isinstance(period, dict) else {}
        resets = resets or str(
            field(period, "end")
            or field(cfg, "billingPeriodEnd", "billing_period_end")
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
            field(billing, "subscriptionTier", "subscription_tier") or ""
        ).strip() or tier
    settings = _usage_grok_proxy_json("/settings")
    if isinstance(settings, dict):
        display = str(
            field(settings, "subscription_tier_display", "subscriptionTierDisplay")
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
    record = make_base_record("grok")
    grok_home = _usage_grok_home()
    day_key = today()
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
                        tokens = number(usage.get("total_tokens"))
                        if not tokens:
                            tokens = (
                                number(usage.get("input_tokens"))
                                + number(usage.get("output_tokens"))
                                + number(usage.get("cache_read_input_tokens"))
                                + number(usage.get("cache_creation_input_tokens"))
                            )
                        if tokens <= 0:
                            continue
                        ts = entry.get("timestamp") or entry.get("created_at") or path.stat().st_mtime
                        if isinstance(ts, (int, float)):
                            if ts > 10_000_000_000:
                                ts = ts / 1000
                            day = time.strftime("%Y-%m-%d", time.localtime(ts))
                        else:
                            day = str(ts)[:10] if ts else day_key
                        model = str(entry.get("model") or usage.get("model") or "grok")
                        today_tokens, total_tokens = add_tokens(
                            day,
                            model,
                            tokens,
                            today=day_key,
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

def _usage_grok_sign_in_lapsed() -> bool:
    token, _user_id = _usage_grok_auth_creds()
    return bool(token) and jwt_is_expired(token)



class GrokProvider(UsageProvider):
    id = "grok"
    name = "SuperGrok"
    renewable = True
    missing_help = (
        "SuperGrok usage not loaded",
        "Run `grok login` on this machine, then refresh. "
        "Reads SuperGrok weekly Chat + Grok Build usage from grok login.",
    )
    renew_help = GROK_RENEW_HELP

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
        return _usage_collect_grok_local()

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
        return _usage_grok_sign_in_lapsed()

    def notice(self, usage_status: str, panel_limits: list[dict], record: dict) -> str:
        if self.sign_in_lapsed(usage_status):
            return GROK_RENEW_HELP
        return super().notice(usage_status, panel_limits, record)
