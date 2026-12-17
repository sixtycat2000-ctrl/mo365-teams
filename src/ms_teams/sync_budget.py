import hashlib
import json
import math

FOLDER_TTL_SECONDS = 21600.0
PROFILE_RETRY_TTL_SECONDS = 3600.0


def _is_due(timestamp: str, now: float, adaptive: bool, ttl: float) -> bool:
    """Return True if a cached timestamp requires refresh under TTL rules."""
    if not adaptive:
        return True
    try:
        ts = float(timestamp)
    except (TypeError, ValueError):
        return True
    if not math.isfinite(ts) or ts > now:
        return True
    return (now - ts) >= ttl


def folder_due(last_success: str, now: float, adaptive: bool) -> bool:
    """Return True when folder metadata should be refreshed (6-hour TTL)."""
    return _is_due(last_success, now, adaptive, FOLDER_TTL_SECONDS)


def profile_retry_due(last_failure: str, now: float, adaptive: bool) -> bool:
    """Return True when a failed profile lookup should be retried (1-hour TTL)."""
    return _is_due(last_failure, now, adaptive, PROFILE_RETRY_TTL_SECONDS)


def cache_key(kind: str, account: str, subject: str = "") -> str:
    """Build a PII-free SHA-256 cache key prefixed with kind."""
    payload = json.dumps(
        [account.casefold(), subject.casefold()],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    return f"{kind}_{digest}"
