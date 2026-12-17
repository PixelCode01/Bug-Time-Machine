"""Layer 1 PII scrubber.

Runs inside the demo service before any crash data leaves the process. It is
deterministic and idempotent: redaction tokens contain only ``[A-Z_:]`` so no
pattern can match inside one, and scrubbing twice gives the same result.
"""

from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import cast
from urllib.parse import unquote, unquote_plus

from pydantic import JsonValue

from shared.constants import (
    MAX_DEPTH,
    MAX_EXC_MESSAGE,
    MAX_LEDGER,
    MAX_TEXT_BODY_CHARS,
    MAX_TRACEBACK_CHARS,
    PERSON_PARENT_KEYS,
    REQUEST_BODY_ROOT,
    SCRUBBER_VERSION,
    RedactionKind,
    redaction_token,
)
from shared.models import JsonDict, Redaction

K = RedactionKind

# Order matters: earlier patterns consume text that later ones would split or
# misclassify (e.g. a JWT inside "Bearer ...", a VPA that starts with a phone).
_PATTERNS: tuple[tuple[RedactionKind, re.Pattern[str]], ...] = (
    (K.JWT, re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")),
    (K.BEARER, re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")),
    (K.UPI, re.compile(r"(?<![\w.+-])[\w.-]{2,256}@[A-Za-z]{2,64}\b(?!\.[A-Za-z])")),
    (
        K.EMAIL,
        re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,24}\b"),
    ),
    (K.CARD, re.compile(r"(?<![\w-])(?:[2-6]\d{3}|8[12]\d{2})(?:[ -]?\d){9,15}(?![\w-])")),
    (K.AADHAAR, re.compile(r"(?<![\w+-])[2-9]\d{3}([ -]?)\d{4}\1\d{4}(?![\w-])")),
    (
        K.PHONE_IN,
        re.compile(r"(?<![A-Za-z0-9/_-])(?:(?:\+|00)91[ -]?|0)?[6-9]\d{4}[ -]?\d{5}(?![\w-])"),
    ),
    (K.PAN, re.compile(r"(?i)(?<![A-Za-z0-9])[A-Z]{5}\d{4}[A-Z](?![A-Za-z0-9])")),
    (
        K.IP,
        re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])"),
    ),
    (
        K.IP,
        re.compile(
            r"(?i)(?<![\w:])(?:(?:[0-9a-f]{1,4}:){5,7}[0-9a-f]{1,4}"
            r"|(?:[0-9a-f]{1,4}:){1,6}:(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,5})?)(?![\w:])"
        ),
    ),
)

_KEY_RULES: dict[str, RedactionKind] = {
    **dict.fromkeys(
        [
            "password",
            "passwd",
            "pwd",
            "secret",
            "clientsecret",
            "token",
            "accesstoken",
            "refreshtoken",
            "idtoken",
            "apikey",
            "otp",
            "cvv",
            "cvc",
            "pin",
            "mpin",
            "authorization",
            "sessionid",
            "signature",
            "webhooksecret",
        ],
        K.SECRET_KEY,
    ),
    **dict.fromkeys(["email", "emailaddress", "notifyemail"], K.EMAIL),
    **dict.fromkeys(
        ["phone", "mobile", "phonenumber", "mobilenumber", "customerphone", "altphone", "contactnumber"],
        K.PHONE_IN,
    ),
    **dict.fromkeys(["pan", "pannumber"], K.PAN),
    **dict.fromkeys(["aadhaar", "aadhar", "aadhaarnumber", "uidai"], K.AADHAAR),
    **dict.fromkeys(["cardnumber", "cardno"], K.CARD),
    **dict.fromkeys(["upiid", "upi", "vpa"], K.UPI),
    **dict.fromkeys(["address", "line1", "line2", "addressline1", "addressline2", "street", "landmark"], K.ADDRESS),
    **dict.fromkeys(
        ["fullname", "customername", "firstname", "lastname", "recipientname", "accountholdername"], K.NAME
    ),
    **dict.fromkeys(["ip", "clientip", "ipaddress", "remoteaddr"], K.IP),
}

KEEP_HEADERS = frozenset({"content-type", "accept", "user-agent", "content-length", "host", "x-request-id"})
SECRET_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-btm-token",
        "x-auth-token",
        "x-csrf-token",
    }
)
_SECRET_HEADER_HINT = re.compile(r"token|secret|session|key|signature")
_TOKEN_KIND_RE = re.compile(r"\[REDACTED:(" + "|".join(kind.value for kind in RedactionKind) + r")\]")


def norm(key: str) -> str:
    return re.sub(r"[-_\s]", "", key.lower())


class ScrubLedger:
    """Records where redactions happened; never records the values."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, RedactionKind]] = set()
        self._items: list[Redaction] = []

    def add(self, path: str, kind: RedactionKind) -> None:
        entry = (path, kind)
        if entry in self._seen:
            return
        self._seen.add(entry)
        if len(self._items) < MAX_LEDGER:
            self._items.append(Redaction(path=path, kind=kind))

    @property
    def count(self) -> int:
        return len(self._seen)

    @property
    def items(self) -> list[Redaction]:
        return list(self._items)


# A run of URL-ish characters that holds at least one percent-escape, e.g. the
# value in a form body ``email=priya%40example.in`` or a ``%2B91`` phone.
# Form encoding also turns spaces into ``+``, so ``2345+6789+0123`` counts too.
_ENCODED_RUN_RE = re.compile(r"[^\s&=?#;,\"'<>]*(?:%[0-9A-Fa-f]{2}|\d\+\d)[^\s&=?#;,\"'<>]*")


def _plain_patterns(text: str) -> str:
    for kind, pattern in _PATTERNS:
        text = pattern.sub(redaction_token(kind), text)
    return text


def _scrub_encoded_run(match: re.Match[str]) -> str:
    run = match.group()
    for decode in (unquote, unquote_plus):
        decoded = decode(run)
        scrubbed = _plain_patterns(decoded)
        if scrubbed != decoded:
            # Replace the whole run: keeping the undecoded rest could leak part of
            # the value (``priya+tag%40…`` decodes around the ``+``).
            kinds = list(dict.fromkeys(m.group(1) for m in _TOKEN_KIND_RE.finditer(scrubbed)))
            return "".join(redaction_token(RedactionKind(kind)) for kind in kinds)
    return run


def _scrub_patterns(text: str) -> str:
    if "%" in text or "+" in text:
        text = _ENCODED_RUN_RE.sub(_scrub_encoded_run, text)
    return _plain_patterns(text)


def _fold_unicode(text: str) -> str:
    """NFKC (full-width digits, no-break spaces), drop invisible format characters (zero-width
    space, soft hyphen, bidi marks) and map other-script decimal digits (Devanagari ९८७…) to ASCII."""
    out: list[str] = []
    for ch in unicodedata.normalize("NFKC", text):
        if unicodedata.category(ch) == "Cf":
            continue
        digit = None if ch.isascii() else unicodedata.decimal(ch, None)
        out.append(str(digit) if digit is not None else ch)
    return "".join(out)


def scrub_text(text: str, path: str, ledger: ScrubLedger) -> str:
    text = _scrub_patterns(text)
    if not text.isascii():
        # PII typed with full-width or Devanagari digits, no-break spaces or zero-width characters.
        # The folded form is kept only when it reveals something to redact.
        folded = _fold_unicode(text)
        if folded != text:
            scrubbed = _scrub_patterns(folded)
            if scrubbed != folded:
                text = scrubbed
    # Record every token in the result, including ones from an earlier pass, so
    # the ledger of a re-scrubbed report matches the original.
    for match in _TOKEN_KIND_RE.finditer(text):
        ledger.add(path, RedactionKind(match.group(1)))
    return text


def _key_rule(key: str | None, parent_key: str | None) -> RedactionKind | None:
    if key is None:
        return None
    normalised = norm(key)
    if normalised == "name" and parent_key is not None and norm(parent_key) in PERSON_PARENT_KEYS:
        return K.NAME
    return _KEY_RULES.get(normalised)


def _scrub_int(value: int, path: str, ledger: ScrubLedger) -> JsonValue:
    text = str(value)
    if len(text.lstrip("-")) < 10:
        return value
    for kind, pattern in _PATTERNS:
        if pattern.search(text):
            ledger.add(path, kind)
            return redaction_token(kind)
    return value


def scrub_value(
    value: JsonValue,
    path: str,
    ledger: ScrubLedger,
    *,
    key: str | None = None,
    parent_key: str | None = None,
    depth: int = 0,
) -> JsonValue:
    if depth >= MAX_DEPTH:
        ledger.add(path, K.DEPTH_LIMIT)
        return redaction_token(K.DEPTH_LIMIT)
    if isinstance(value, dict):
        return {
            k: scrub_value(v, f"{path}.{k}", ledger, key=k, parent_key=key, depth=depth + 1) for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            scrub_value(v, f"{path}[{i}]", ledger, key=key, parent_key=parent_key, depth=depth + 1)
            for i, v in enumerate(value)
        ]
    if value is None or isinstance(value, bool):
        return value
    kind = _key_rule(key, parent_key)
    if kind is not None:
        ledger.add(path, kind)
        return redaction_token(kind)
    if isinstance(value, str):
        return scrub_text(value, path, ledger)
    if isinstance(value, int):
        return _scrub_int(value, path, ledger)
    return value


def scrub_headers(headers: Mapping[str, str], ledger: ScrubLedger) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        key = raw_key.lower()
        path = f"$.request.headers.{key}"
        if key in KEEP_HEADERS:
            result[key] = scrub_text(raw_value, path, ledger)
        elif key in SECRET_HEADERS or _SECRET_HEADER_HINT.search(key):
            ledger.add(path, K.SECRET_HEADER)
            result[key] = redaction_token(K.SECRET_HEADER)
    return result


def scrub_query(query: Mapping[str, str | Sequence[str]], ledger: ScrubLedger) -> dict[str, str | list[str]]:
    result: dict[str, str | list[str]] = {}
    for key, raw in query.items():
        path = f"$.request.query.{key}"
        if isinstance(raw, str):
            scrubbed = scrub_value(raw, path, ledger, key=key)
            result[key] = scrubbed if isinstance(scrubbed, str) else str(scrubbed)
        else:
            values = [scrub_value(v, f"{path}[{i}]", ledger, key=key) for i, v in enumerate(raw)]
            result[key] = [v if isinstance(v, str) else str(v) for v in values]
    return result


def _scrub_text_body(text: str, ledger: ScrubLedger) -> str:
    path = "$.request.body"
    marker = f" {redaction_token(K.TRUNCATED)}"
    already_capped = text.endswith(marker) and len(text) <= MAX_TEXT_BODY_CHARS + len(marker)
    if len(text) <= MAX_TEXT_BODY_CHARS or already_capped:
        return scrub_text(text, path, ledger)
    ledger.add(path, K.TRUNCATED)
    head = scrub_text(text[:MAX_TEXT_BODY_CHARS], path, ledger)
    return f"{head} {redaction_token(K.TRUNCATED)}"


def _scrub_frames(frames: list[JsonValue], ledger: ScrubLedger) -> list[JsonValue]:
    result: list[JsonValue] = []
    for i, frame in enumerate(frames):
        if not isinstance(frame, dict):
            result.append(frame)
            continue
        out = dict(frame)
        base = f"$.exception.frames[{i}]"
        code = out.get("code")
        if isinstance(code, str):
            out["code"] = scrub_text(code, f"{base}.code", ledger)
        for field in ("context_before", "context_after"):
            lines = out.get(field)
            if isinstance(lines, list):
                out[field] = [
                    scrub_text(line, f"{base}.{field}[{j}]", ledger) if isinstance(line, str) else line
                    for j, line in enumerate(lines)
                ]
        result.append(out)
    return result


def scrub_report(report: Mapping[str, JsonValue]) -> JsonDict:
    """Return a scrubbed deep copy of a raw crash report. Never mutates the input."""
    out: JsonDict = copy.deepcopy(dict(report))
    ledger = ScrubLedger()

    request = out.get("request")
    if isinstance(request, dict):
        path = request.get("path")
        if isinstance(path, str):
            request["path"] = scrub_text(path, "$.request.path", ledger)
        query = request.get("query")
        if isinstance(query, dict):
            request["query"] = cast(
                JsonValue,
                scrub_query(
                    {k: v for k, v in query.items() if isinstance(v, str | list)},  # type: ignore[misc]
                    ledger,
                ),
            )
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = cast(JsonValue, scrub_headers({k: str(v) for k, v in headers.items()}, ledger))
        body = request.get("body")
        if request.get("body_encoding") == "text" and isinstance(body, str):
            request["body"] = _scrub_text_body(body, ledger)
        else:
            request["body"] = scrub_value(body, "$.request.body", ledger, key=REQUEST_BODY_ROOT)
        ledger.add("$.request.client_ip", K.IP)
        request["client_ip"] = redaction_token(K.IP)

    exception = out.get("exception")
    if isinstance(exception, dict):
        message = exception.get("message")
        if isinstance(message, str):
            exception["message"] = scrub_text(message, "$.exception.message", ledger)[:MAX_EXC_MESSAGE]
        tb = exception.get("traceback_text")
        if isinstance(tb, str):
            exception["traceback_text"] = scrub_text(tb, "$.exception.traceback_text", ledger)[-MAX_TRACEBACK_CHARS:]
        frames = exception.get("frames")
        if isinstance(frames, list):
            exception["frames"] = _scrub_frames(frames, ledger)

    out["scrub"] = {
        "scrubber_version": SCRUBBER_VERSION,
        "redaction_count": ledger.count,
        "redactions": [r.model_dump(mode="json") for r in ledger.items],
    }
    return out
