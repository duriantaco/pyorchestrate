"""Project native provider usage reports without estimating costs or credit balances."""

from collections.abc import Iterable
from datetime import datetime, timezone
from math import isfinite
import re
import time


_CODEX_TOKENS = {
    "total_tokens": "totalTokens",
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cached_input_tokens": "cachedInputTokens",
    "cache_write_input_tokens": "cacheWriteInputTokens",
    "reasoning_output_tokens": "reasoningOutputTokens",
}
_CLAUDE_TOKENS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cached_input_tokens": "cache_read_input_tokens",
    "cache_write_input_tokens": "cache_creation_input_tokens",
}
_GEMINI_TOKENS = {
    "total_tokens": "total_tokens",
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cached_input_tokens": "cached",
}
_CLAUDE_WINDOWS = {
    "five_hour": "5-hour limit",
    "seven_day": "7-day limit",
    "seven_day_opus": "7-day Opus limit",
    "seven_day_sonnet": "7-day Sonnet limit",
    "overage": "Extra usage",
}
_CLAUDE_LIMIT_STATUSES = ("allowed", "allowed_warning", "rejected")
_TOKEN_LABELS = {
    "total_tokens": "total", "input_tokens": "input", "output_tokens": "output",
    "cached_input_tokens": "cache read", "cache_write_input_tokens": "cache write",
    "reasoning_output_tokens": "reasoning output",
}
_LIMIT_LABELS = {"allowed": "within limit", "allowed_warning": "near limit", "rejected": "limit reached"}


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _number(value: object) -> int | float | None:
    if type(value) is int:
        return _count(value)
    return value if type(value) is float and isfinite(value) and value >= 0 else None


def _token_counts(data: object, fields: dict[str, str]) -> dict:
    data = _object(data)
    return {name: count for name, key in fields.items() if (count := _count(data.get(key))) is not None}


def role_usage_update(provider: str, params: dict) -> dict | None:
    """Convert a Codex token notification or a Claude result into a durable payload."""
    if provider == "codex":
        report = _object(params.get("tokenUsage"))
        payload = {
            "totals": _token_counts(report.get("total"), _CODEX_TOKENS),
            "last": _token_counts(report.get("last"), _CODEX_TOKENS),
            "context_window": _count(report.get("modelContextWindow")),
        }
        return payload if any(payload.values()) else None
    if provider == "claude":
        usage = _token_counts(params.get("usage"), _CLAUDE_TOKENS)
        if len(usage) == len(_CLAUDE_TOKENS):
            usage["total_tokens"] = sum(usage.values())
        model_usage = _object(params.get("modelUsage"))
        context = None
        if len(model_usage) == 1:
            context = _count(_object(next(iter(model_usage.values()))).get("contextWindow"))
        cost = _number(params.get("total_cost_usd"))
        if usage or context or cost is not None:
            return {"last": usage, "context_window": context, "cost_usd": cost}
    if provider == "gemini":
        stats = _object(params.get("stats"))
        usage = _token_counts(stats, _GEMINI_TOKENS)
        if "total_tokens" not in usage and "input_tokens" in usage and "output_tokens" in usage:
            usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
        if usage:
            return {"last": usage, "context_window": None, "cost_usd": None}
    return None


def summarize_role(provider: str, events: Iterable[dict]) -> dict:
    """Summarize a single native session's ordered usage events."""
    summary = {
        "available": False, "provider": provider, "as_of": None, "totals": {}, "last": {},
        "context_window": None, "cost_usd": None, "observed_turns": None,
    }
    latest = None
    by_turn = {}
    for event in events:
        if event.get("event") != "usage.role" or not (payload := _object(event.get("payload"))):
            continue
        turn_id = event.get("turn_id")
        if provider in ("claude", "gemini") and not turn_id:
            continue
        latest = event
        if provider in ("claude", "gemini"):
            by_turn[turn_id] = payload
    if latest is None:
        return summary
    report = latest["payload"]
    summary.update(
        available=True, as_of=latest.get("timestamp"), last=report.get("last", {}),
        context_window=report.get("context_window"),
    )
    if provider == "codex":
        summary["totals"] = report.get("totals", {})
    elif provider in ("claude", "gemini"):
        per_turn = [payload.get("last", {}) for payload in by_turn.values()]
        summary["totals"] = {
            key: sum(counts[key] for counts in per_turn)
            for key in per_turn[0] if all(key in counts for counts in per_turn)
        }
        costs = [payload.get("cost_usd") for payload in by_turn.values()]
        if all(cost is not None for cost in costs):
            summary["cost_usd"] = _number(sum(costs))
        summary["observed_turns"] = len(by_turn)
    return summary


def _quota_window(
    identifier: str, name: str, *, used_percent: float | None = None, duration: int | None = None,
    resets_at: int | None = None, status: str | None = None,
) -> dict:
    return {
        "id": identifier, "name": name, "used_percent": used_percent, "duration_minutes": duration,
        "resets_at": resets_at, "status": status,
    }


def _codex_account(params: dict) -> dict | None:
    snapshot = _object(params.get("rateLimits"))
    identifier = snapshot.get("limitId")
    bucket = identifier if isinstance(identifier, str) and len(identifier) <= 100 and identifier.isprintable() else "codex"
    name = snapshot.get("limitName")
    name = name[:100] if isinstance(name, str) and name.isprintable() else bucket
    windows = []
    for key in ("primary", "secondary"):
        window = _object(snapshot.get(key))
        used = _number(window.get("usedPercent"))
        duration = _count(window.get("windowDurationMins"))
        reset = _count(window.get("resetsAt"))
        if used is not None or reset is not None:
            windows.append(_quota_window(f"{bucket}/{key}", name, used_percent=used, duration=duration, resets_at=reset))
    raw_credits = _object(snapshot.get("credits"))
    credits = None
    if type(raw_credits.get("hasCredits")) is bool and type(raw_credits.get("unlimited")) is bool:
        balance = raw_credits.get("balance")
        credits = {
            "has_credits": raw_credits["hasCredits"], "unlimited": raw_credits["unlimited"],
            "balance": balance if isinstance(balance, str) and re.fullmatch(r"-?\d{1,20}(?:\.\d{1,10})?", balance) else None,
        }
    return {"windows": windows, "credits": credits} if windows or credits else None


def _claude_account(params: dict) -> dict | None:
    info = _object(params.get("rate_limit_info"))
    identifier = info.get("rateLimitType")
    if not isinstance(identifier, str) or identifier not in _CLAUDE_WINDOWS:
        identifier = "reported"
    utilization = _number(info.get("utilization"))
    used = 100 * utilization if utilization is not None and utilization <= 1 else None
    status = info.get("status")
    if status not in _CLAUDE_LIMIT_STATUSES:
        status = None
    reset = _count(info.get("resetsAt"))
    windows = []
    if used is not None or reset is not None or status:
        windows.append(_quota_window(
            identifier, _CLAUDE_WINDOWS.get(identifier, "Reported limit"), used_percent=used, resets_at=reset, status=status,
        ))
    overage_status = info.get("overageStatus")
    if overage_status not in _CLAUDE_LIMIT_STATUSES:
        overage_status = None
    overage_reset = _count(info.get("overageResetsAt"))
    if identifier != "overage" and (overage_status or overage_reset is not None):
        windows.append(_quota_window("overage", _CLAUDE_WINDOWS["overage"], resets_at=overage_reset, status=overage_status))
    return {"windows": windows, "credits": None} if windows else None


def account_usage_update(provider: str, params: dict) -> dict | None:
    """Keep only account-level quota fields sent by the native provider."""
    if provider == "codex":
        return _codex_account(params)
    if provider == "claude":
        return _claude_account(params)
    return None


def summarize_account(provider: str, events: Iterable[dict], *, now: float | None = None) -> dict:
    """Project reported allowance for one provider configuration from ordered events."""
    now = time.time() if now is None else now
    windows = {}
    credits = None
    credits_timestamp = None
    timestamp = None
    for event in events:
        if event.get("event") != "usage.account" or not (report := _object(event.get("payload"))):
            continue
        timestamp = event.get("timestamp")
        for window in report.get("windows", ()):
            used = window["used_percent"]
            reset = window["resets_at"]
            expired = reset is not None and reset <= now
            windows[window["id"]] = {
                **window, "as_of": timestamp, "expired": expired,
                "remaining_percent": max(0, 100 - used) if used is not None and not expired else None,
            }
        if report.get("credits") is not None:
            credits = report["credits"]
            credits_timestamp = timestamp
    return {
        "available": bool(windows or credits), "provider": provider, "as_of": timestamp,
        "windows": list(windows.values()), "credits": credits, "credits_as_of": credits_timestamp,
    }


def _display_time(value: str | int | None) -> str | None:
    try:
        if isinstance(value, str):
            instant = datetime.fromisoformat(value).astimezone(timezone.utc)
        elif isinstance(value, int):
            instant = datetime.fromtimestamp(value, timezone.utc)
        else:
            return None
    except (ValueError, OverflowError, OSError):
        return None
    return instant.strftime("%Y-%m-%d %H:%M:%S UTC")


def _window_summary(window: dict) -> str:
    parts = [window["name"]]
    minutes = window["duration_minutes"]
    if minutes:
        if minutes % 1440 == 0:
            parts[0] += f" {minutes // 1440}-day window"
        elif minutes % 60 == 0:
            parts[0] += f" {minutes // 60}-hour window"
        else:
            parts[0] += f" {minutes}-minute window"
    remaining = window["remaining_percent"]
    if window["expired"]:
        parts.append("awaiting provider refresh")
    else:
        parts.append(f"{remaining:.1f}% remaining" if remaining is not None else "remaining unavailable")
        status = _LIMIT_LABELS.get(window["status"])
        if status:
            parts.append(status)
    reset = _display_time(window["resets_at"])
    parts.append(f"{'reset was' if window['expired'] else 'resets'} {reset}" if reset else "reset time unavailable")
    stamp = _display_time(window["as_of"])
    if stamp:
        parts.append(f"reported {stamp}")
    return " · ".join(parts)


def usage_summary(result: dict) -> list[str]:
    """Format provider-reported role usage and account allowance for terminal surfaces."""
    role = result["role"]
    account = result["account"]
    lines = []
    if role["available"]:
        counts = role["totals"] or role["last"]
        scope = "Latest report" if not role["totals"] and role["last"] else "Native session"
        if role["observed_turns"] is not None and role["totals"]:
            scope = f"Observed turns ({role['observed_turns']})"
        tokens = " · ".join(f"{counts[key]:,} {label}" for key, label in _TOKEN_LABELS.items() if key in counts)
        lines.append(f"{scope} tokens · {tokens}" if tokens else "Role token counts unavailable")
        if role["context_window"]:
            lines.append(f"Context window capacity {role['context_window']:,} tokens")
        if role["cost_usd"] is not None:
            lines.append(f"Reported cost estimate ${role['cost_usd']:.4f} USD")
        stamp = _display_time(role["as_of"])
        if stamp:
            lines.append(f"Role usage reported {stamp}")
    else:
        lines.append("Role usage unavailable")

    if not account["available"]:
        lines.append("Account allowance unavailable")
        return lines
    lines.append("Account allowance shared by roles signed in to the same account")
    lines.extend(_window_summary(window) for window in account["windows"])
    credits = account["credits"]
    if credits is None or (not credits["unlimited"] and credits["balance"] is None):
        lines.append("Credit balance unavailable")
    else:
        stamp = _display_time(account.get("credits_as_of"))
        detail = f" · reported {stamp}" if stamp else ""
        balance = "unlimited" if credits["unlimited"] else credits["balance"]
        lines.append(f"Credit balance {balance}{detail}")
    return lines
