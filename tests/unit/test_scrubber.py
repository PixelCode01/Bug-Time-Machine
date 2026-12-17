from __future__ import annotations

import json
from typing import Any

import pytest

from shared.constants import MAX_DEPTH, MAX_TEXT_BODY_CHARS, RedactionKind
from shared.models import CrashReport
from shared.scrubber import ScrubLedger, scrub_headers, scrub_query, scrub_report, scrub_value
from tests.conftest import raw_report


def T(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def scrub_at(path: str, value: Any) -> tuple[Any, set[str]]:
    """Scrub a single value as if it sat at `path` inside a report."""
    ledger = ScrubLedger()
    parts = path.removeprefix("$.").split(".")
    key = parts[-1].split("[")[0]
    parent = parts[-2].split("[")[0] if len(parts) > 1 else None
    out = scrub_value(value, path, ledger, key=key, parent_key=parent)
    return out, {r.kind.value for r in ledger.items}


POSITIVE = [
    pytest.param("$.request.body.customer.email", "priya.sharma@example.in", T("EMAIL"), {"EMAIL"}, id="P01"),
    pytest.param(
        "$.request.body.note",
        "Call me at +91 98765 43210 after 6pm",
        f"Call me at {T('PHONE_IN')} after 6pm",
        {"PHONE_IN"},
        id="P02",
    ),
    pytest.param("$.request.body.note", "+919876543210", T("PHONE_IN"), {"PHONE_IN"}, id="P03"),
    pytest.param("$.request.body.note", "alt: 09876543210", f"alt: {T('PHONE_IN')}", {"PHONE_IN"}, id="P04"),
    pytest.param("$.request.body.note", "98765-43210", T("PHONE_IN"), {"PHONE_IN"}, id="P05"),
    pytest.param("$.request.body.customer_phone", "+91-98765-43210", T("PHONE_IN"), {"PHONE_IN"}, id="P06"),
    pytest.param(
        "$.request.body.note",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MTIzIn0.sIgN4tUrE_x-y",
        f"jwt {T('JWT')}",
        {"JWT"},
        id="P07",
    ),
    pytest.param("$.request.body.customer.pan", "ABCDE1234F", T("PAN"), {"PAN"}, id="P12"),
    pytest.param("$.request.body.note", "PAN: abcde1234f", f"PAN: {T('PAN')}", {"PAN"}, id="P13"),
    pytest.param("$.request.body.note", "aadhaar 2345 6789 0123", f"aadhaar {T('AADHAAR')}", {"AADHAAR"}, id="P14"),
    pytest.param("$.request.body.kyc_ref", "234567890123", T("AADHAAR"), {"AADHAAR"}, id="P15"),
    pytest.param("$.request.body.note", "2345-6789-0123", T("AADHAAR"), {"AADHAAR"}, id="P16"),
    pytest.param("$.request.body.payment.card_number", "4111 1111 1111 1111", T("CARD"), {"CARD"}, id="P17"),
    pytest.param(
        "$.request.body.note",
        "card 4111-1111-1111-1111 exp 12/29",
        f"card {T('CARD')} exp 12/29",
        {"CARD"},
        id="P18",
    ),
    pytest.param("$.request.body.note", "5500005555555559", T("CARD"), {"CARD"}, id="P19"),
    pytest.param("$.request.body.note", "4111111111111112", T("CARD"), {"CARD"}, id="P20-no-luhn"),
    pytest.param("$.request.body.refund_to.upi_id", "priya.sharma@okhdfcbank", T("UPI"), {"UPI"}, id="P21"),
    pytest.param("$.request.body.note", "pay to 9876543210@ybl", f"pay to {T('UPI')}", {"UPI"}, id="P22"),
    pytest.param("$.request.body.password", "hunter2", T("SECRET_KEY"), {"SECRET_KEY"}, id="P25"),
    pytest.param("$.request.body.Pass_Word", "hunter2", T("SECRET_KEY"), {"SECRET_KEY"}, id="P25-normalised"),
    pytest.param(
        "$.request.body.items[1].gift_message",
        "For Rahul, ph 9123456780",
        f"For Rahul, ph {T('PHONE_IN')}",
        {"PHONE_IN"},
        id="P26",
    ),
    pytest.param("$.request.body.customer.name", "Priya Sharma", T("NAME"), {"NAME"}, id="P27"),
    pytest.param("$.request.client_ip", "49.36.12.7", T("IP"), {"IP"}, id="P29-v4"),
    pytest.param("$.request.body.note", "from 2401:4900:1c2a::5 ok", f"from {T('IP')} ok", {"IP"}, id="P29-v6"),
    pytest.param("$.request.body.customer.alt_phone", 9876543210, T("PHONE_IN"), {"PHONE_IN"}, id="P31-int"),
    pytest.param(
        "$.request.body.note",
        "a@b.co, +919876543210, ABCDE1234F",
        f"{T('EMAIL')}, {T('PHONE_IN')}, {T('PAN')}",
        {"EMAIL", "PHONE_IN", "PAN"},
        id="P34",
    ),
    pytest.param("$.request.body.note", "Bearer abc.def-ghi_jkl", T("BEARER"), {"BEARER"}, id="P35"),
    pytest.param("$.request.body.note", "0091 9876543210", T("PHONE_IN"), {"PHONE_IN"}, id="P-0091-prefix"),
    pytest.param("$.request.body.note", "+91 9876543210", T("PHONE_IN"), {"PHONE_IN"}, id="P-plus91-10digit"),
]


@pytest.mark.parametrize(("path", "value", "expected", "kinds"), POSITIVE)
def test_positive(path: str, value: Any, expected: str, kinds: set[str]) -> None:
    out, recorded = scrub_at(path, value)
    assert out == expected
    assert recorded == kinds


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param(
            {"authorization": "Bearer eyJhbGciOi.eyJzdWIi.sig"}, {"authorization": T("SECRET_HEADER")}, id="P08"
        ),
        pytest.param({"cookie": "session=s%3Aabc123; csrftoken=Zx9Q"}, {"cookie": T("SECRET_HEADER")}, id="P09"),
        pytest.param({"x-api-key": "sk_live_demo_51HxYzNotReal"}, {"x-api-key": T("SECRET_HEADER")}, id="P10"),
        pytest.param({"AUTHORIZATION": "Basic dXNlcjpwYXNz"}, {"authorization": T("SECRET_HEADER")}, id="P11"),
        pytest.param({"x-forwarded-for": "49.36.12.7"}, {}, id="P37-dropped"),
        pytest.param({"x-pg-signature": "9f2c1e"}, {"x-pg-signature": T("SECRET_HEADER")}, id="signature-header"),
        pytest.param(
            {"user-agent": "bot contact ops@example.in"},
            {"user-agent": f"bot contact {T('EMAIL')}"},
            id="kept-scrubbed",
        ),
        pytest.param({"Content-Type": "application/json"}, {"content-type": "application/json"}, id="kept-as-is"),
    ],
)
def test_headers(headers: dict[str, str], expected: dict[str, str]) -> None:
    assert scrub_headers(headers, ScrubLedger()) == expected


def test_query_url_decoded_email_and_secret_key() -> None:
    ledger = ScrubLedger()
    out = scrub_query({"contact": "priya.sharma@example.in", "token": "abc123", "page": "2"}, ledger)
    assert out == {"contact": T("EMAIL"), "token": T("SECRET_KEY"), "page": "2"}  # P23, P24
    assert {r.path for r in ledger.items} == {"$.request.query.contact", "$.request.query.token"}


def test_address_keys_only_p28() -> None:
    value = {"line1": "Flat 4B, Sea View Apartments", "city": "Mumbai", "pincode": "400011"}
    out, kinds = scrub_at("$.request.body.shipping_address", value)
    assert out == {"line1": T("ADDRESS"), "city": "Mumbai", "pincode": "400011"}
    assert kinds == {"ADDRESS"}


def test_depth_limit_p30() -> None:
    nested: dict[str, Any] = {"leaf": "x"}
    for _ in range(40):
        nested = {"n": nested}
    ledger = ScrubLedger()
    out = scrub_value(nested, "$.request.body", ledger)
    depth = 0
    while isinstance(out, dict):
        out = out["n"]
        depth += 1
    assert out == T("DEPTH_LIMIT")
    assert depth == MAX_DEPTH


def test_product_name_not_redacted_p39() -> None:
    out, kinds = scrub_at("$.request.body.items", [{"name": "Black Tee", "sku": "TSHIRT-BLK-M"}])
    assert out == [{"name": "Black Tee", "sku": "TSHIRT-BLK-M"}]
    assert kinds == set()


def test_text_body_truncated_p36() -> None:
    report = raw_report()
    report["request"]["body"] = "x" * 20_000
    report["request"]["body_encoding"] = "text"
    out = scrub_report(report)
    body = out["request"]["body"]
    assert isinstance(body, str)
    assert body.endswith(T("TRUNCATED"))
    assert len(body) == MAX_TEXT_BODY_CHARS + len(" " + T("TRUNCATED"))


def test_exception_and_frames_scrubbed_p32_p38() -> None:
    report = raw_report()
    report["exception"]["message"] = "ValueError: user priya@example.in not found"
    report["exception"]["frames"][-1]["code"] = 'send_otp("+919876543210")'
    out = scrub_report(report)
    assert out["exception"]["message"] == f"ValueError: user {T('EMAIL')} not found"
    assert out["exception"]["frames"][-1]["code"] == f'send_otp("{T("PHONE_IN")}")'


def test_s1_ledger_p40() -> None:
    out = scrub_report(raw_report())
    CrashReport.model_validate(out)
    paths = {(r["path"], r["kind"]) for r in out["scrub"]["redactions"]}
    assert paths == {
        ("$.request.headers.authorization", "SECRET_HEADER"),
        ("$.request.body.customer.name", "NAME"),
        ("$.request.body.customer.email", "EMAIL"),
        ("$.request.body.customer.phone", "PHONE_IN"),
        ("$.request.body.customer.pan", "PAN"),
        ("$.request.body.payment.card_number", "CARD"),
        ("$.request.client_ip", "IP"),
    }
    assert out["scrub"]["redaction_count"] == 7
    ledger_text = json.dumps(out["scrub"])
    for raw in ("priya.sharma@example.in", "ABCDE1234F", "4111 1111 1111 1111", "Priya Sharma"):
        assert raw not in ledger_text


@pytest.mark.parametrize("name", ["checkout-gst-decimal", "payment-webhook-unsigned-ping", "refund-rupee-string"])
def test_idempotent_p33(name: str) -> None:
    once = scrub_report(raw_report(name))
    assert scrub_report(once) == once


def test_scrub_does_not_mutate_input() -> None:
    report = raw_report()
    before = json.dumps(report, sort_keys=True)
    scrub_report(report)
    assert json.dumps(report, sort_keys=True) == before


SAFE = [
    pytest.param("$.request.body.order_id", "ORD-2026-000417", id="F01"),
    pytest.param("$.request.body.ref", "crs_20261218T101502Z_9f3a1c2b", id="F02"),
    pytest.param("$.request.body.at", "2026-12-18T10:15:02.123+05:30", id="F03"),
    pytest.param("$.request.body.ts", 1766052902, id="F04"),
    pytest.param("$.request.body.ts_ms", 1766052902123, id="F05"),
    pytest.param("$.request.body.amount", "₹1,299.00", id="F06"),
    pytest.param("$.request.body.amount", "₹1,29,999.00", id="F07"),
    pytest.param("$.request.body.total", "2068.25", id="F08-str"),
    pytest.param("$.request.body.paise", 206825, id="F08-int"),
    pytest.param("$.request.body.items", [{"sku": "TSHIRT-BLK-M", "qty": 2}], id="F09"),
    pytest.param("$.request.body.shipping_address.pincode", "400011", id="F10"),
    pytest.param("$.request.body.gstin", "27ABCDE1234F1Z5", id="F11"),
    pytest.param("$.request.body.idempotency", "3f2b8c1e-9d4a-4b7e-8f21-6a5c0e9d1b23", id="F12"),
    pytest.param("$.service.version", "3.13.1", id="F13-version"),
    pytest.param("$.service.git_sha", "a1b2c3d", id="F13-sha"),
    pytest.param("$.exception.frames.line", 500, id="F14"),
    pytest.param("$.request.body.invoice", "INV-2026-9876543210", id="F15"),
    pytest.param("$.request.body.note", "[REDACTED:EMAIL]", id="F16"),
    pytest.param("$.request.body.host", "api.example.in", id="F17"),
    pytest.param("$.request.body.store_code", "BLR-INDIRANAGAR", id="F18"),
    pytest.param("$.request.body.coupon_code", "NEWYEAR15", id="F19"),
    pytest.param("$.request.body.reason", "Size exchange — ordered M, need L", id="F20"),
    pytest.param("$.request.body.expiry", "12/29", id="F21"),
    pytest.param("$.request.body.challenge", "chl_4f9c2e7a1b", id="F-webhook-challenge"),
]


@pytest.mark.parametrize(("path", "value"), SAFE)
def test_false_positive_guards(path: str, value: Any) -> None:
    out, kinds = scrub_at(path, value)
    assert out == value
    assert kinds <= {"EMAIL"} if value == "[REDACTED:EMAIL]" else kinds == set()


def test_private_cidr_is_redacted_f22() -> None:
    out, _ = scrub_at("$.request.body.note", "10.0.0.0/8 in cidr")
    assert out == f"{T('IP')}/8 in cidr"


def test_refund_amount_survives_whole_report() -> None:
    out = scrub_report(raw_report("refund-rupee-string"))
    body = out["request"]["body"]
    assert body["amount"] == "₹1,299.00"
    assert body["refund_to"]["upi_id"] == T("UPI")
    assert body["customer_phone"] == T("PHONE_IN")
    assert out["request"]["headers"]["cookie"] == T("SECRET_HEADER")
    assert out["request"]["path"] == "/orders/ORD-2026-000418/refund"


def test_int_pattern_without_key_rule() -> None:
    ledger = ScrubLedger()
    assert scrub_value(9876543210, "$.request.body.ref", ledger, key="ref") == T("PHONE_IN")
    assert scrub_value(1234567890123, "$.request.body.ref", ledger, key="ref") == 1234567890123
    assert scrub_value(9876543210, "$", ScrubLedger()) == T("PHONE_IN")


def test_floats_and_bools_untouched() -> None:
    ledger = ScrubLedger()
    assert scrub_value(9876543210.5, "$.x", ledger, key="x") == 9876543210.5
    assert scrub_value(True, "$.phone", ledger, key="phone") is True
    assert scrub_value(None, "$.email", ledger, key="email") is None
    assert ledger.count == 0


def test_ledger_dedupes_and_caps() -> None:
    from shared.constants import MAX_LEDGER

    ledger = ScrubLedger()
    ledger.add("$.a", RedactionKind.EMAIL)
    ledger.add("$.a", RedactionKind.EMAIL)
    assert ledger.count == 1
    for i in range(MAX_LEDGER + 10):
        ledger.add(f"$.n{i}", RedactionKind.PHONE_IN)
    assert len(ledger.items) == MAX_LEDGER
    assert ledger.count == MAX_LEDGER + 11


def test_query_lists_scrubbed_per_value() -> None:
    ledger = ScrubLedger()
    out = scrub_query({"contact": ["a@b.co", "page"], "otp": ["123456"]}, ledger)
    assert out == {"contact": [T("EMAIL"), "page"], "otp": [T("SECRET_KEY")]}


def test_already_truncated_body_and_odd_frames_are_stable() -> None:
    report = raw_report()
    report["request"]["body"] = "x" * 20_000
    report["request"]["body_encoding"] = "text"
    once = scrub_report(report)
    assert scrub_report(once)["request"]["body"] == once["request"]["body"]
    odd = raw_report()
    odd["exception"]["frames"].append("not a frame")
    assert scrub_report(odd)["exception"]["frames"][-1] == "not a frame"


UNICODE_DISGUISED = [
    pytest.param("ravi​@gmail.com", "EMAIL", id="U01-zero-width-space"),
    pytest.param("９８７６５４３２１０", "PHONE_IN", id="U02-full-width"),
    pytest.param("98765 43210", "PHONE_IN", id="U03-no-break-space"),
    pytest.param("call ९८७६५४३२१० now", "PHONE_IN", id="U04-devanagari"),
    pytest.param("ABCPK­1234F", "PAN", id="U05-soft-hyphen"),
    pytest.param("4111⁠1111⁠11111111", "CARD", id="U06-word-joiner"),
]


@pytest.mark.parametrize(("value", "kind"), UNICODE_DISGUISED)
def test_unicode_disguised_pii_is_redacted(value: str, kind: str) -> None:
    out, kinds = scrub_at("$.request.body.note", value)
    assert T(kind) in out
    assert kinds == {kind}


@pytest.mark.parametrize("value", ["नमस्ते, order ₹१२९९", "price ₹1,299", "Ｏｒｄｅｒ ORD-2026-000123"])
def test_non_ascii_text_without_pii_is_kept_verbatim(value: str) -> None:
    assert scrub_at("$.request.body.note", value) == (value, set())
