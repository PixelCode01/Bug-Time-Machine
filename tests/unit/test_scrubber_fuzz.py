"""Property-based checks: Layer 1 output must look clean to the independent Layer 2 detector.

Example count comes from BTM_FUZZ_EXAMPLES (default 500, derandomized so CI is reproducible).
"""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from shared.detector import detect
from shared.scrubber import ScrubLedger, scrub_report, scrub_value
from tests.conftest import raw_report

EXAMPLES = int(os.environ.get("BTM_FUZZ_EXAMPLES", "500"))
FUZZ = settings(
    max_examples=EXAMPLES,
    deadline=None,
    derandomize=os.environ.get("BTM_FUZZ_RANDOM") != "1",
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

digits = st.text(alphabet="0123456789", min_size=1, max_size=1)


def n_digits(n: int) -> st.SearchStrategy[str]:
    return st.text(alphabet="0123456789", min_size=n, max_size=n)


mobile_core = st.builds(lambda first, rest: first + rest, st.sampled_from("6789"), n_digits(9))
phone = st.builds(
    lambda core, fmt: fmt.format(a=core[:5], b=core[5:], c=core),
    mobile_core,
    st.sampled_from(["+91 {a} {b}", "+91{c}", "0{c}", "{a}-{b}", "+91-{a}-{b}", "0091 {c}", "{c}"]),
)
email = st.builds(
    lambda local, domain, tld: f"{local}@{domain}.{tld}",
    st.from_regex(r"[a-z][a-z0-9._]{0,11}", fullmatch=True),
    st.from_regex(r"[a-z]{2,10}", fullmatch=True),
    st.sampled_from(["in", "com", "co.in", "org", "example.in"]),
)
upi = st.one_of(
    st.builds(
        lambda h, b: f"{h}@ok{b}",
        st.from_regex(r"[a-z][a-z0-9.]{1,11}", fullmatch=True),
        st.sampled_from(["hdfcbank", "axis", "icici", "sbi"]),
    ),
    st.builds(lambda core: f"{core}@ybl", mobile_core),
)
pan = st.builds(
    lambda a, d, z, lower: (a + d + z).lower() if lower else a + d + z,
    st.from_regex(r"[A-Z]{5}", fullmatch=True),
    n_digits(4),
    st.from_regex(r"[A-Z]", fullmatch=True),
    st.booleans(),
)
aadhaar = st.builds(
    lambda first, rest, sep: sep.join([(first + rest)[:4], (first + rest)[4:8], (first + rest)[8:]]),
    st.sampled_from("23456789"),
    n_digits(11),
    st.sampled_from(["", " ", "-"]),
)


def _card(iin: str, length: int, body: str, sep: str) -> str:
    number = (iin + body)[:length]
    if not sep:
        return number
    return sep.join(number[i : i + 4] for i in range(0, len(number), 4))


card = st.builds(
    _card,
    st.sampled_from(["4", "5", "6", "2", "81", "82", "3"]),
    st.integers(min_value=13, max_value=19),
    n_digits(19),
    st.sampled_from(["", " ", "-"]),
)
b64 = st.from_regex(r"[A-Za-z0-9_-]{10,30}", fullmatch=True)
jwt = st.builds(lambda a, b, c: f"eyJ{a}.eyJ{b}.{c}", b64, b64, st.from_regex(r"[A-Za-z0-9_-]{0,30}", fullmatch=True))
ipv4 = st.builds(lambda *o: ".".join(str(x) for x in o), *[st.integers(0, 255)] * 4)

pii = st.one_of(phone, email, upi, pan, aadhaar, card, jwt, ipv4)

# Surrounding text is drawn from realistic tokens, so a "leak" means a real scrubber gap,
# not two random strings happening to form something PII-shaped.
filler_word = st.sampled_from(
    [
        "order",
        "please",
        "call",
        "customer",
        "note",
        "refund",
        "Kurta",
        "sale",
        "₹1,299.00",
        "ORD-2026-000417",
        "WINTER10",
        "size",
        "M",
        "L",
        "thanks",
        "—",
        "(",
        ")",
        ":",
        ",",
        "gift",
        "for",
        "Rahul",
        "deliver",
    ]
)
filler = st.lists(filler_word, max_size=6).map(" ".join)
embedded = st.tuples(filler, pii, filler)

FREE_TEXT_PATHS = [
    ("request", "body", "note"),
    ("request", "body", "gift_message"),
    ("request", "body", "items", 0, "gift_message"),
    ("request", "body", "customer", "notes"),
    ("request", "body", "payment", "remarks"),
    ("request", "query", "contact"),
    ("request", "query", "ref"),
    ("request", "headers", "user-agent"),
    ("exception", "message"),
    ("exception", "traceback_text"),
    ("exception", "frames", -1, "code"),
    ("exception", "frames", -1, "context_before", 0),
]
SENSITIVE_KEYS = ["email", "phone", "pan", "aadhaar", "card_number", "upi_id", "password", "otp", "mobile"]


def _set(report: dict[str, Any], path: tuple[Any, ...], value: str) -> None:
    target: Any = report
    for key in path[:-1]:
        target = target[key] if isinstance(key, int) else target.setdefault(key, {})
    last = path[-1]
    if isinstance(target, list):
        if not target:
            target.append(value)
        else:
            target[last] = value
    else:
        target[last] = value


@st.composite
def report_with_pii(draw: st.DrawFn) -> tuple[dict[str, Any], list[str]]:
    report = copy.deepcopy(raw_report())
    report["request"]["body"]["items"][0].setdefault("gift_message", "")
    report["exception"]["frames"][-1]["context_before"] = report["exception"]["frames"][-1]["context_before"] or [""]
    injected: list[str] = []
    for path in draw(st.lists(st.sampled_from(FREE_TEXT_PATHS), min_size=1, max_size=5, unique=True)):
        before, value, after = draw(embedded)
        _set(report, path, f"{before} {value} {after}".strip())
        injected.append(value)
    for key in draw(st.lists(st.sampled_from(SENSITIVE_KEYS), max_size=3, unique=True)):
        value = draw(pii)
        report["request"]["body"]["customer"][key] = value
        injected.append(value)
    if draw(st.booleans()):
        report["request"]["headers"]["cookie"] = f"session={draw(b64)}"
        report["request"]["headers"]["x-forwarded-for"] = draw(ipv4)
    return report, injected


@FUZZ
@given(report_with_pii())
def test_no_leaks_z01(case: tuple[dict[str, Any], list[str]]) -> None:
    report, _ = case
    findings = detect(scrub_report(report))
    assert findings == [], findings


@FUZZ
@given(report_with_pii())
def test_idempotent_z02(case: tuple[dict[str, Any], list[str]]) -> None:
    once = scrub_report(case[0])
    assert scrub_report(once) == once


rupee = st.integers(min_value=0, max_value=99_99_999_99).map(
    lambda paise: "₹" + _indian(paise // 100) + f".{paise % 100:02d}"
)


def _indian(n: int) -> str:
    s = str(n)
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups) + "," + tail


safe_value = st.one_of(
    st.builds(lambda y, n: f"ORD-{y}-{n}", st.integers(2020, 2030), n_digits(6)),
    st.builds(lambda d, h: f"crs_{d}T{h}Z_{h[:2]}ab12cd", st.from_regex(r"2026122[0-8]", fullmatch=True), n_digits(6)),
    st.builds(lambda h, m: f"2026-12-18T{h:02d}:{m:02d}:02.123+05:30", st.integers(0, 23), st.integers(0, 59)),
    st.integers(min_value=1_000_000_000, max_value=1_999_999_999),
    st.integers(min_value=1_000_000_000_000, max_value=1_999_999_999_999),
    rupee,
    st.sampled_from(["TSHIRT-BLK-M", "MUG-STEEL", "HOODIE-GRY-L", "WINTER10", "NEWYEAR15", "BLR-INDIRANAGAR"]),
    st.builds(lambda first, rest: first + rest, st.sampled_from("123456789"), n_digits(5)),
    st.builds(
        lambda state, p, d, z: f"{state}{p}{d}Z{z}",
        st.sampled_from(["27", "29", "07", "33"]),
        st.from_regex(r"[A-Z]{5}[0-9]{4}[A-Z]", fullmatch=True),
        st.sampled_from("123456789"),
        st.from_regex(r"[0-9A-Z]", fullmatch=True),
    ),
)


@FUZZ
@given(safe_value, st.sampled_from(["order_id", "amount", "sku", "coupon_code", "pincode", "gstin", "created", "note"]))
def test_safe_values_survive_z03(value: Any, key: str) -> None:
    ledger = ScrubLedger()
    assert scrub_value(value, f"$.request.body.{key}", ledger, key=key, parent_key="body") == value
    assert ledger.count == 0


@FUZZ
@given(report_with_pii())
def test_ledger_never_holds_values_z04(case: tuple[dict[str, Any], list[str]]) -> None:
    report, injected = case
    ledger_text = json.dumps(scrub_report(report)["scrub"], ensure_ascii=False)
    for value in injected:
        assert value not in ledger_text


def _shape(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _shape(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_shape(v) for v in value]
    return None


@FUZZ
@given(report_with_pii())
def test_shape_preserved_z05(case: tuple[dict[str, Any], list[str]]) -> None:
    report, _ = case
    out = scrub_report(report)
    assert _shape(out["request"]["body"]) == _shape(report["request"]["body"])
    assert set(out["request"]["query"]) == set(report["request"]["query"])
    assert len(out["exception"]["frames"]) == len(report["exception"]["frames"])


@st.composite
def report_with_encoded_pii(draw: st.DrawFn) -> tuple[dict[str, Any], list[str]]:
    """PII hidden behind percent-escapes, as in form bodies, query strings and redirect URLs."""
    from urllib.parse import quote, quote_plus

    report = copy.deepcopy(raw_report())
    encoded: list[str] = []
    fields = []
    for key in draw(st.lists(st.sampled_from(["email", "contact", "ref", "upi", "msg"]), min_size=1, max_size=4)):
        raw = draw(pii)
        value = draw(st.sampled_from([quote, quote_plus]))(raw, safe="")
        if "%" not in value:  # nothing needed escaping: escape the first character anyway
            value = f"%{ord(raw[0]):02X}" + draw(st.sampled_from([quote, quote_plus]))(raw[1:], safe="")
        encoded.append(value)
        fields.append(f"{key}={value}")
    fields.append("amount=%E2%82%B91%2C299.00&coupon=WINTER10")
    report["request"]["headers"]["content-type"] = "text/plain"
    report["request"]["body"] = "&".join(fields)
    report["request"]["body_encoding"] = "text"
    report["exception"]["message"] = f"callback failed: https://pg.example/return?{fields[0]}"
    return report, encoded


@FUZZ
@given(report_with_encoded_pii())
def test_percent_encoded_pii_is_caught_by_both_layers_z06(case: tuple[dict[str, Any], list[str]]) -> None:
    from shared.detector import detect_text

    report, encoded = case
    for value in encoded:
        assert detect_text(value), f"layer 2 must see through percent-encoding: {value!r}"
    scrubbed = scrub_report(report)
    assert detect(scrubbed) == []
    text = json.dumps(scrubbed, ensure_ascii=False)
    for value in encoded:
        assert value not in text
    assert "amount=%E2%82%B91%2C299.00&coupon=WINTER10" in scrubbed["request"]["body"]


INVISIBLE = ["​", "‌", "‍", "⁠", "­", "﻿"]


def _full_width(text: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


def _devanagari_digits(text: str) -> str:
    return "".join(chr(0x0966 + int(c)) if c.isdigit() else c for c in text)


@st.composite
def unicode_disguised_pii(draw: st.DrawFn) -> str:
    value = draw(pii)
    style = draw(st.sampled_from(["full-width", "devanagari", "invisible", "no-break"]))
    if style == "full-width":
        return _full_width(value)
    if style == "devanagari":
        return _devanagari_digits(value)
    if style == "no-break" and re.fullmatch(r"[\d +()-]+", value):  # phones, cards, Aadhaar
        return re.sub(r"(?<=\d)[ -](?=\d)", "\u00a0", value)
    at = draw(st.integers(min_value=1, max_value=max(1, len(value) - 1)))
    return value[:at] + draw(st.sampled_from(INVISIBLE)) + value[at:]


@FUZZ
@given(st.lists(st.tuples(st.sampled_from(FREE_TEXT_PATHS), filler, unicode_disguised_pii()), min_size=1, max_size=4))
def test_unicode_disguised_pii_is_caught_by_both_layers_z07(cases: list[tuple[tuple[Any, ...], str, str]]) -> None:
    """Full-width or Devanagari digits, no-break spaces and zero-width characters hide nothing."""
    from shared.detector import detect_text

    report = copy.deepcopy(raw_report())
    report["request"]["body"]["items"][0].setdefault("gift_message", "")
    report["exception"]["frames"][-1]["context_before"] = report["exception"]["frames"][-1]["context_before"] or [""]
    for path, before, value in cases:
        assert detect_text(value), f"layer 2 must see through the disguise: {value!r}"
        _set(report, path, f"{before} {value}".strip())
    scrubbed = scrub_report(report)
    assert detect(scrubbed) == []
    text = json.dumps(scrubbed, ensure_ascii=False)
    for _, _, value in cases:
        assert value not in text
