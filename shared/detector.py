"""Layer 2 PII detector.

Deliberately independent of ``shared.scrubber``: different, broader patterns
written separately, so a blind spot in Layer 1 is unlikely to be repeated here.
It reports where a finding is and what kind it is, never the value.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote, unquote_plus

from pydantic import JsonValue, ValidationError

from shared.constants import REDACTION_TOKEN_RE
from shared.models import CrashSnapshot

_JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.")
_BEARER = re.compile(r"(?i)\bbearer\s+\S{6,}")
_HANDLE_AT = re.compile(r"[\w.+%-]+@[A-Za-z][\w-]*")
_DIGIT_RUN = re.compile(r"(?<![\w-])\+?\d(?:[ -]?\d){9,18}(?![\w-])")
_PAN = re.compile(r"(?i)(?<![a-z0-9])[a-z]{5}[0-9]{4}[a-z](?![a-z0-9])")
_IPV4 = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
_IPV6 = re.compile(r"(?i)(?<![\w:])[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,7}::?[0-9a-f]{0,4}(?![\w:])")

_SENSITIVE_KEYS: dict[str, str] = {
    "email": "EMAIL",
    "emailaddress": "EMAIL",
    "phone": "PHONE_IN",
    "mobile": "PHONE_IN",
    "phonenumber": "PHONE_IN",
    "mobilenumber": "PHONE_IN",
    "customerphone": "PHONE_IN",
    "altphone": "PHONE_IN",
    "pan": "PAN",
    "aadhaar": "AADHAAR",
    "aadhar": "AADHAAR",
    "cardnumber": "CARD",
    "cardno": "CARD",
    "upiid": "UPI",
    "vpa": "UPI",
    "password": "SECRET_KEY",
    "secret": "SECRET_KEY",
    "token": "SECRET_KEY",
    "apikey": "SECRET_KEY",
    "otp": "SECRET_KEY",
    "cvv": "SECRET_KEY",
    "line1": "ADDRESS",
    "line2": "ADDRESS",
    "street": "ADDRESS",
    "fullname": "NAME",
    "customername": "NAME",
    "clientip": "IP",
}
_SECRET_HEADER_NAMES = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "x-auth-token"}
)
_SECRET_HEADER_HINT = re.compile(r"token|secret|session|key|signature|auth|cookie")


@dataclass(frozen=True)
class Finding:
    path: str
    kind: str


@dataclass(frozen=True)
class VerifyResult:
    verdict: Literal["CLEAN", "BLOCKED"]
    findings: list[Finding]


def _norm(key: str) -> str:
    return re.sub(r"[-_\s]", "", key.lower())


def _classify_digits(digits: str) -> str | None:
    n = len(digits)
    if n == 10 and digits[0] in "6789":
        return "PHONE_IN"
    if n == 11 and digits[0] == "0" and digits[1] in "6789":
        return "PHONE_IN"
    if n == 12 and digits[:2] == "91" and digits[2] in "6789":
        return "PHONE_IN"
    if n == 12 and digits[0] in "23456789":
        return "AADHAAR"
    if 13 <= n <= 19 and (digits[0] in "23456" or digits[:2] in ("81", "82")):
        return "CARD"
    if n == 14 and digits[:4] == "0091" and digits[4] in "6789":
        return "PHONE_IN"
    return None


def detect_text(text: str) -> set[str]:
    kinds = _detect_decoded(text)
    if not text.isascii():
        folded = _fold_unicode(text)
        if folded != text:
            kinds |= _detect_decoded(folded)
    return kinds


def _detect_decoded(text: str) -> set[str]:
    kinds = _detect_plain(text)
    if "%" in text or "+" in text:
        # Form bodies and query strings hide values behind percent-escapes and +-for-space.
        for decoded in {unquote(text), unquote_plus(text)} - {text}:
            kinds |= _detect_plain(decoded)
    return kinds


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


def _detect_plain(text: str) -> set[str]:
    text = REDACTION_TOKEN_RE.sub(" ", text)
    kinds: set[str] = set()
    if _JWT.search(text):
        kinds.add("JWT")
    if _BEARER.search(text):
        kinds.add("BEARER")
    if _HANDLE_AT.search(text):
        kinds.add("EMAIL")
    for match in _DIGIT_RUN.finditer(text):
        kind = _classify_digits(re.sub(r"\D", "", match.group()))
        if kind:
            kinds.add(kind)
    if _PAN.search(text):
        kinds.add("PAN")
    if _IPV4.search(text) or _IPV6.search(text):
        kinds.add("IP")
    return kinds


def _is_token(value: JsonValue) -> bool:
    return isinstance(value, str) and REDACTION_TOKEN_RE.fullmatch(value) is not None


def detect(obj: JsonValue, path: str = "$") -> list[Finding]:
    findings: list[Finding] = []
    _walk(obj, path, findings, in_headers=path == "$.request.headers")
    return list(dict.fromkeys(findings))


def _walk(obj: JsonValue, path: str, findings: list[Finding], *, in_headers: bool) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            child = f"{path}.{key}"
            for kind in sorted(detect_text(key)):
                findings.append(Finding(f"{path}.{{{key}}}", kind))
            key_kind = _SENSITIVE_KEYS.get(_norm(key))
            scalar = value is not None and not isinstance(value, dict | list)
            if key_kind and scalar and not _is_token(value):
                findings.append(Finding(child, key_kind))
            lowered = key.lower()
            secret_header = lowered in _SECRET_HEADER_NAMES or _SECRET_HEADER_HINT.search(lowered)
            if in_headers and secret_header and value != "[REDACTED:SECRET_HEADER]":
                findings.append(Finding(child, "SECRET_HEADER"))
            _walk(value, child, findings, in_headers=child == "$.request.headers")
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            _walk(value, f"{path}[{i}]", findings, in_headers=False)
    elif isinstance(obj, str):
        findings.extend(Finding(path, kind) for kind in sorted(detect_text(obj)))
    elif isinstance(obj, int) and not isinstance(obj, bool) and len(str(abs(obj))) >= 10:
        findings.extend(Finding(path, kind) for kind in sorted(detect_text(str(obj))))


def verify_snapshot_bytes(raw: bytes, *, max_bytes: int) -> VerifyResult:
    """Fail-closed verdict for a stored snapshot. Bad input is BLOCKED, never raised."""
    if len(raw) > max_bytes:
        return VerifyResult("BLOCKED", [Finding("$", "SIZE_LIMIT")])
    try:
        parsed = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return VerifyResult("BLOCKED", [Finding("$", "PARSE_ERROR")])
    if not isinstance(parsed, dict) or parsed.get("schema_version") != "1.0":
        return VerifyResult("BLOCKED", [Finding("$.schema_version", "SCHEMA")])
    try:
        CrashSnapshot.model_validate(parsed)
    except ValidationError:
        return VerifyResult("BLOCKED", [Finding("$", "SCHEMA")])
    findings = detect(parsed)
    return VerifyResult("BLOCKED" if findings else "CLEAN", findings)
