from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import urlencode

from pydantic import JsonValue

from shared.constants import HEADER_REPLAY, REDACTION_TOKEN_RE, RedactionKind
from shared.models import CrashSnapshot

K = RedactionKind

REPLAY_SUBSTITUTIONS: dict[RedactionKind, str | None] = {
    K.EMAIL: "replay.user@example.com",
    K.PHONE_IN: "+919000000000",
    K.PAN: "AAAAA0000A",
    K.AADHAAR: "999999999999",
    K.CARD: "4000000000000002",
    K.JWT: "replay-token",
    K.BEARER: "replay-token",
    K.UPI: "replay.user@okaxis",
    K.IP: "127.0.0.1",
    K.NAME: "Replay User",
    K.ADDRESS: "221B Replay Street",
    K.SECRET_KEY: "replay-secret",
    K.SECRET_HEADER: None,
    K.DEPTH_LIMIT: None,
    K.TRUNCATED: None,
}

_TOKEN = re.compile(r"\[REDACTED:([A-Z_]+)\]")
_FORWARDED_HEADERS = ("content-type", "accept")


def _kind(name: str) -> RedactionKind | None:
    try:
        return RedactionKind(name)
    except ValueError:
        return None


def _replacement(match: re.Match[str]) -> str:
    kind = _kind(match.group(1))
    value = REPLAY_SUBSTITUTIONS.get(kind) if kind else None
    return value or ""


def substitute(value: JsonValue) -> JsonValue:
    """Swap redaction tokens for deterministic synthetic values."""
    if isinstance(value, dict):
        return {k: substitute(v) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v) for v in value]
    if isinstance(value, str):
        whole = _TOKEN.fullmatch(value)
        if whole:
            kind = _kind(whole.group(1))
            return REPLAY_SUBSTITUTIONS.get(kind) if kind else None
        return _TOKEN.sub(_replacement, value)
    return value


def _substitute_str(value: str) -> str:
    result = substitute(value)
    return result if isinstance(result, str) else ""


@dataclass(frozen=True)
class ReplayRequest:
    method: str
    url: str
    headers: dict[str, str]
    json_body: JsonValue | None
    text_body: str | None
    has_json_body: bool


def build_replay_request(snapshot: CrashSnapshot, target: str) -> ReplayRequest:
    request = snapshot.request
    url = target.rstrip("/") + _substitute_str(request.path)
    query: list[tuple[str, str]] = []
    for key, raw in request.query.items():
        values = [raw] if isinstance(raw, str) else raw
        query.extend((key, _substitute_str(v)) for v in values)
    if query:
        url = f"{url}?{urlencode(query)}"

    headers = {
        name: request.headers[name]
        for name in _FORWARDED_HEADERS
        if name in request.headers and not REDACTION_TOKEN_RE.search(request.headers[name])
    }
    headers["user-agent"] = "btm-replay/1.0"
    headers[HEADER_REPLAY] = "1"

    if request.body_encoding == "json":
        return ReplayRequest(request.method, url, headers, substitute(request.body), None, True)
    if request.body_encoding == "form" and isinstance(request.body, dict):
        fields: list[tuple[str, str]] = []
        for name, field_value in request.body.items():
            for value in field_value if isinstance(field_value, list) else [field_value]:
                fields.append((name, _substitute_str(str(value)) if value is not None else ""))
        return ReplayRequest(request.method, url, headers, None, urlencode(fields), False)
    if request.body_encoding == "text" and isinstance(request.body, str):
        return ReplayRequest(request.method, url, headers, None, _substitute_str(request.body), False)
    return ReplayRequest(request.method, url, headers, None, None, False)


def count_substitutions(snapshot: CrashSnapshot) -> Counter[str]:
    request = snapshot.request.model_dump(mode="json")
    request.pop("client_ip", None)
    request.pop("headers", None)
    found: Counter[str] = Counter()
    for match in _TOKEN.finditer(str(request)):
        found[match.group(1)] += 1
    return found
