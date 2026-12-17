"""Bounded stdin requests for offline recent-message batches."""
from __future__ import annotations

import json
from typing import Any

MAX_INPUT_BYTES = 65536
MAX_ITEMS = 32
DEFAULT_LIMIT = 20
DEFAULT_CHARS = 180
MAX_TOTAL_LIMIT = 500
MAX_TOTAL_CHARS = 150000
MAX_INT32 = 2147483647

_STR_FIELDS: dict[str, tuple[int, bool]] = {
    "since": (64, True),
    "chat": (1024, False),
    "cursor": (8192, False),
    "if_none_match": (64, False),
}

_INT_FIELDS: dict[str, tuple[int, int]] = {
    "limit": (1, 200),
    "chars": (1, 2000),
    "max_age_sec": (0, MAX_INT32),
}

_ALLOWED_FIELDS = frozenset(_STR_FIELDS) | frozenset(_INT_FIELDS) | {"mentions"}


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate object key")
        obj[key] = value
    return obj


def _reject_constant(_: str) -> Any:
    raise ValueError("invalid JSON constant")


def _validate_str(value: Any, max_len: int, nonempty: bool, idx: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"item {idx}: invalid string field")
    if nonempty and not value.strip():
        raise ValueError(f"item {idx}: string field must be nonempty")
    if len(value) > max_len:
        raise ValueError(f"item {idx}: string field exceeds maximum length")
    if "\x00" in value:
        raise ValueError(f"item {idx}: string field contains NUL")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"item {idx}: string field contains lone surrogate") from exc
    return value


def _validate_int(value: Any, min_val: int, max_val: int, idx: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"item {idx}: invalid integer field")
    if value < min_val or value > max_val:
        raise ValueError(f"item {idx}: integer field out of range")
    return value


def _validate_item(item: Any, idx: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError(f"item {idx}: must be an object")

    validated: dict[str, Any] = {}
    for key, value in item.items():
        if key not in _ALLOWED_FIELDS:
            raise ValueError(f"item {idx}: unknown field")
        if key in _STR_FIELDS:
            max_len, nonempty = _STR_FIELDS[key]
            validated[key] = _validate_str(value, max_len, nonempty, idx)
        elif key in _INT_FIELDS:
            min_val, max_val = _INT_FIELDS[key]
            validated[key] = _validate_int(value, min_val, max_val, idx)
        else:
            if not isinstance(value, bool):
                raise ValueError(f"item {idx}: invalid boolean field")
            validated[key] = value
    return validated


def parse_batch(raw: bytes) -> list[dict[str, Any]]:
    if not isinstance(raw, bytes):
        raise ValueError("input must be bytes")
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("input exceeds maximum byte length")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("input must be valid UTF-8") from exc

    if "\x00" in text:
        raise ValueError("input contains NUL")

    try:
        data = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("invalid JSON") from exc

    if not isinstance(data, list) or not data:
        raise ValueError("batch must be a nonempty JSON array")
    if len(data) > MAX_ITEMS:
        raise ValueError("batch exceeds maximum item count")

    result: list[dict[str, Any]] = []
    total_limit = 0
    total_chars = 0

    for idx, item in enumerate(data):
        validated = _validate_item(item, idx)
        item_limit = validated.get("limit", DEFAULT_LIMIT)
        item_chars = validated.get("chars", DEFAULT_CHARS)
        total_limit += item_limit
        total_chars += item_limit * item_chars
        if total_limit > MAX_TOTAL_LIMIT:
            raise ValueError("batch exceeds maximum total limit")
        if total_chars > MAX_TOTAL_CHARS:
            raise ValueError("batch exceeds maximum total chars")
        result.append(validated)

    return result
