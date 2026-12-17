from __future__ import annotations

import json
from typing import Any

import pytest

from shared.detector import detect, detect_text, verify_snapshot_bytes
from tests.conftest import snapshot_dict
from tests.unit.test_scrubber import SAFE, UNICODE_DISGUISED

MAX = 262_144


def verify(snapshot: dict[str, Any]) -> Any:
    return verify_snapshot_bytes(json.dumps(snapshot).encode(), max_bytes=MAX)


@pytest.mark.parametrize("name", ["checkout-gst-decimal", "payment-webhook-unsigned-ping", "refund-rupee-string"])
def test_scrubbed_fixtures_are_clean_ds(name: str) -> None:
    result = verify(snapshot_dict(name))
    assert result.verdict == "CLEAN", result.findings


@pytest.mark.parametrize(("path", "value"), SAFE)
def test_safe_values_clean_df(path: str, value: Any) -> None:
    assert detect({"value": value}) == []


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("priya.sharma@example.in", "EMAIL"),
        ("pay 9876543210@ybl", "EMAIL"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MTIzIn0.sig", "JWT"),
        ("Bearer abcdefgh", "BEARER"),
        ("+91 98765 43210", "PHONE_IN"),
        ("09876543210", "PHONE_IN"),
        ("0091 9876543210", "PHONE_IN"),
        ("2345 6789 0123", "AADHAAR"),
        ("4111 1111 1111 1111", "CARD"),
        ("abcde1234f", "PAN"),
        ("49.36.12.7", "IP"),
        ("2401:4900:1c2a::5", "IP"),
    ],
)
def test_detect_text_kinds(text: str, kind: str) -> None:
    assert kind in detect_text(text)


def test_redaction_tokens_are_ignored() -> None:
    assert detect_text("[REDACTED:EMAIL] [REDACTED:PHONE_IN] [REDACTED:JWT]") == set()


def test_findings_hold_paths_not_values() -> None:
    findings = detect({"request": {"body": {"note": "mail priya.sharma@example.in"}}})
    assert [(f.path, f.kind) for f in findings] == [("$.request.body.note", "EMAIL")]
    assert "priya" not in json.dumps([f.__dict__ for f in findings])


def test_sensitive_key_with_raw_value() -> None:
    findings = detect({"customer": {"cvv": "123"}})
    assert ("$.customer.cvv", "SECRET_KEY") in {(f.path, f.kind) for f in findings}


def test_pii_in_dict_key() -> None:
    findings = detect({"priya@example.in": 1})
    assert ("$.{priya@example.in}", "EMAIL") in {(f.path, f.kind) for f in findings}


def test_long_int_checked() -> None:
    assert {f.kind for f in detect({"n": 9876543210})} == {"PHONE_IN"}
    assert detect({"n": 1766052902123}) == []


def test_size_parse_and_schema_failures() -> None:
    assert verify_snapshot_bytes(b"x" * (MAX + 1), max_bytes=MAX).findings[0].kind == "SIZE_LIMIT"
    assert verify_snapshot_bytes(b"{not json", max_bytes=MAX).findings[0].kind == "PARSE_ERROR"
    assert verify_snapshot_bytes(b"\xff\xfe", max_bytes=MAX).findings[0].kind == "PARSE_ERROR"
    assert verify_snapshot_bytes(b"[1, 2]", max_bytes=MAX).findings[0].kind == "SCHEMA"
    bad = snapshot_dict()
    bad["schema_version"] = "2.0"
    assert verify(bad).findings[0].kind == "SCHEMA"
    missing = snapshot_dict()
    del missing["exception"]
    assert verify(missing).findings[0].kind == "SCHEMA"


def test_secret_header_with_raw_value_v13() -> None:
    snap = snapshot_dict()
    snap["request"]["headers"]["cookie"] = "session=abc"
    result = verify(snap)
    assert result.verdict == "BLOCKED"
    assert "SECRET_HEADER" in {f.kind for f in result.findings}


def test_count_mismatch_is_not_pii_v14() -> None:
    snap = snapshot_dict()
    snap["scrub"]["redaction_count"] = 0
    snap["scrub"]["redactions"] = []
    assert verify(snap).verdict == "CLEAN"


@pytest.mark.parametrize(("value", "kind"), [(p.values[0], p.values[1]) for p in UNICODE_DISGUISED])
def test_detector_sees_through_unicode_disguises_independently(value: str, kind: str) -> None:
    assert kind in detect_text(value)
