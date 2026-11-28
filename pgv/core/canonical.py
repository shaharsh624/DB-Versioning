"""Canonical JSON for stored objects (manifest, commit, schema).

Canonical = one content, one byte sequence: keys sorted, no spaces, ASCII
only, integers only (float text is ambiguous: 0.1 can print several ways).
Because object names are hashes of bytes, canonical bytes are what make "same
content => same name" true.

Decoding is strict: duplicate keys, floats, NaN, non-ASCII bytes and any
non-canonical spelling are refused, so a damaged or hand-edited object is
never half-understood.  The small field helpers below give every decoder the
same clear error messages.
"""
from __future__ import annotations

import json
from typing import Any

from pgv.errors import ManifestFormatError
from pgv.storage.object_store import is_object_hash


def canonical_json(value: Any) -> bytes:
    _no_floats(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _no_floats(value: Any) -> None:
    if isinstance(value, float):
        raise ManifestFormatError(f"floating-point value {value!r} is not allowed in canonical JSON")
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ManifestFormatError(f"JSON object key {k!r} is not a string")
            _no_floats(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _no_floats(v)


def _refuse_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ManifestFormatError(f"duplicate JSON key {k!r}")
        out[k] = v
    return out


def _bad_number(text: str) -> Any:
    raise ManifestFormatError(f"non-integer number {text!r} is not allowed")


def parse_canonical(blob: bytes, what: str) -> dict[str, Any]:
    try:
        value = json.loads(blob.decode("ascii"), object_pairs_hook=_refuse_dupes,
                           parse_float=_bad_number, parse_constant=_bad_number)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestFormatError(f"{what} is not valid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise ManifestFormatError(f"{what} must be a JSON object")
    if canonical_json(value) != blob:
        raise ManifestFormatError(f"{what} is not in canonical form (was it edited by hand?)")
    return value


def require_fields(obj: Any, expected: set[str], what: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ManifestFormatError(f"{what} must be a JSON object")
    missing, extra = expected - obj.keys(), obj.keys() - expected
    if missing or extra:
        raise ManifestFormatError(f"{what}: missing fields {sorted(missing)}, unexpected fields {sorted(extra)}")
    return obj


def req_int(v: Any, what: str, minimum: int | None = None) -> int:
    if type(v) is not int:           # bool is a subclass of int: refuse it
        raise ManifestFormatError(f"{what} must be an integer, got {v!r}")
    if minimum is not None and v < minimum:
        raise ManifestFormatError(f"{what} must be >= {minimum}, got {v}")
    return v


def req_str(v: Any, what: str) -> str:
    if not isinstance(v, str):
        raise ManifestFormatError(f"{what} must be a string, got {v!r}")
    return v


def req_bool(v: Any, what: str) -> bool:
    if type(v) is not bool:
        raise ManifestFormatError(f"{what} must be true/false, got {v!r}")
    return v


def req_list(v: Any, what: str) -> list[Any]:
    if not isinstance(v, list):
        raise ManifestFormatError(f"{what} must be a list, got {v!r}")
    return v


def req_hash(v: Any, what: str) -> str:
    if not is_object_hash(v):
        raise ManifestFormatError(f"{what} is not an object hash: {v!r}")
    return v
