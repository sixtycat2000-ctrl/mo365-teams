from __future__ import annotations

import base64
import binascii
import hashlib
import json
from typing import Any

MAX_CURSOR_LEN = 8192
MAX_SQLITE_INT64 = (1 << 63) - 1
COLUMNS = [
    "chat_index",
    "id",
    "sent_at",
    "sender",
    "mentions_me",
    "attachment_count",
    "truncated",
    "text",
]


def freshness(last: dict | None, age: int | None, max_age: int) -> str:
    if not last:
        return "unknown"
    if last.get("status") != "ok" or not last.get("finished_at"):
        return "unhealthy"
    if age is None or isinstance(age, bool) or age < 0:
        return "unknown"
    if age > max_age:
        return "stale"
    return "fresh"


def compact(payload: dict) -> dict:
    out: dict[str, Any] = {k: v for k, v in payload.items() if k != "messages"}
    chats: list[list[Any]] = []
    chat_map: dict[Any, int] = {}
    rows: list[list[Any]] = []
    for msg in payload.get("messages") or []:
        chat = msg.get("chat")
        title = msg.get("chat_title")
        idx = chat_map.get(chat)
        if idx is None:
            idx = len(chats)
            chat_map[chat] = idx
            chats.append([chat, title])
        elif chats[idx][1] is None and title is not None:
            chats[idx][1] = title
        rows.append([
            idx,
            msg.get("id"),
            msg.get("sent_at"),
            msg.get("sender"),
            msg.get("mentions_me"),
            msg.get("attachment_count"),
            msg.get("truncated"),
            msg.get("text"),
        ])
    out["chats"] = chats
    out["columns"] = list(COLUMNS)
    out["rows"] = rows
    return out


def _validate_cursor_parts(ts_ms: Any, chat: Any, msg_id: Any) -> tuple[int, str, str]:
    if type(ts_ms) is not int or ts_ms < 0 or ts_ms > MAX_SQLITE_INT64:
        raise ValueError("invalid ts_ms")
    if type(chat) is not str or not chat:
        raise ValueError("invalid chat")
    if type(msg_id) is not str or not msg_id:
        raise ValueError("invalid id")
    chat.encode('utf-8')
    msg_id.encode('utf-8')
    return ts_ms, chat, msg_id


def encode_cursor(row: dict) -> str:
    if not isinstance(row, dict):
        raise ValueError("invalid row")
    parts = _validate_cursor_parts(row.get("ts_ms"), row.get("chat"), row.get("id"))
    raw = json.dumps(list(parts), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii")
    if len(token) > MAX_CURSOR_LEN:
        raise ValueError("cursor too large")
    return token


def decode_cursor(token: str) -> tuple[int, str, str]:
    if type(token) is not str or not token or len(token) > MAX_CURSOR_LEN:
        raise ValueError("invalid token")
    try:
        raw = base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True)
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeEncodeError, UnicodeDecodeError, binascii.Error, ValueError) as exc:
        raise ValueError("malformed cursor") from exc
    if not isinstance(data, list) or len(data) != 3:
        raise ValueError("invalid cursor payload")
    return _validate_cursor_parts(data[0], data[1], data[2])


_HASH_KEYS = ("messages", "has_more", "next_cursor")


def conditional(payload: dict, previous: str | None) -> dict:
    """Apply conditional read semantics using a canonical blake2b ETag.

    Withheld payloads return a copy without an ETag. Otherwise, canonical
    UTF-8 JSON of messages, has_more, and next_cursor is hashed with
    blake2b (16 bytes, unpadded base64url). Exact matches return a compact
    unchanged envelope; misses return the full payload with etag and
    unchanged=False. Does not mutate payload.
    """
    if payload.get("withheld"):
        return {k: v for k, v in payload.items() if k != "etag"}

    subset = {k: payload.get(k) for k in _HASH_KEYS}
    raw = json.dumps(subset, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    etag = "r1." + base64.urlsafe_b64encode(hashlib.blake2b(raw, digest_size=16).digest()).rstrip(b"=").decode("ascii")

    if previous == etag:
        return {
            "unchanged": True,
            "etag": etag,
            "freshness": payload.get("freshness"),
            "poll_age_sec": payload.get("poll_age_sec"),
            "api_calls": 0,
            "withheld": False,
        }
    return {**payload, "etag": etag, "unchanged": False}
