"""Deterministic diagnosis used when the model is throttled or unavailable."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from shared.constants import Category
from shared.edits import validate_edit
from shared.ids import innermost_app_frame
from shared.models import AgentDiagnosis, CrashSnapshot, FixEdit

RULE_CONFIDENCE = 0.6
DEFAULT_CONFIDENCE = 0.2


@dataclass(frozen=True)
class Rule:
    rule_id: str
    exception_types: tuple[str, ...]
    message: re.Pattern[str]
    category: Category
    runbook_ids: tuple[str, ...]
    summary: str
    root_cause: str
    suggested_fix: str
    replay_notes: str
    edits: tuple[FixEdit, ...] = field(default_factory=tuple)


RULES: tuple[Rule, ...] = (
    Rule(
        rule_id="FR-1",
        exception_types=("TypeError",),
        message=re.compile(r"unsupported operand type\(s\).*'decimal\.Decimal' and 'float'"),
        category=Category.TYPE_MISMATCH,
        runbook_ids=("RB-001", "PM-2025-031"),
        summary="Coupon discount multiplies a Decimal subtotal by a float rate.",
        root_cause=(
            "apply_coupon() multiplies the Decimal cart subtotal by a coupon rate that "
            "COUPON_RATES stores as a float; Python refuses to mix Decimal and float, so every "
            "checkout with a coupon fails while coupon-less checkouts succeed."
        ),
        suggested_fix=(
            "Money math mixed Decimal and float. Convert the rate with Decimal(str(rate)) and "
            "quantize to 0.01 with ROUND_HALF_UP (RB-001 §3)."
        ),
        replay_notes=(
            "Replay POST /checkout with any coupon in COUPON_RATES; redacted customer fields do not affect the failure."
        ),
        edits=(
            FixEdit(
                file="demo_app/pricing.py",
                old="    rate = COUPON_RATES[code]\n    return subtotal * rate",
                new=(
                    "    rate = Decimal(str(COUPON_RATES[code]))\n"
                    "    return (subtotal * rate).quantize(PAISA, rounding=ROUND_HALF_UP)"
                ),
            ),
        ),
    ),
    Rule(
        rule_id="FR-2",
        exception_types=("KeyError",),
        message=re.compile(r"signature", re.IGNORECASE),
        category=Category.MISSING_KEY,
        runbook_ids=("RB-002", "PM-2025-044"),
        summary="Payment webhook reads the signature header before handling unsigned pings.",
        root_cause=(
            "handle_payment_webhook() indexes the x-pg-signature header unconditionally. The "
            "gateway's webhook.verify ping is unsigned by design, so the lookup raises KeyError "
            "and the gateway marks the endpoint unhealthy."
        ),
        suggested_fix=(
            "Answer webhook.verify pings with their challenge before reading the signature; keep "
            "signature verification for every other event (RB-002 §4)."
        ),
        replay_notes=(
            "Replay POST /webhooks/payments; the replay sends no signature header, exactly like "
            "the gateway's verification ping."
        ),
        edits=(
            FixEdit(
                file="demo_app/webhooks.py",
                old="    signature = headers[SIGNATURE_HEADER]",
                new=(
                    '    if event.get("event") == "webhook.verify":\n'
                    '        return {"challenge": event.get("challenge")}\n'
                    "    signature = headers[SIGNATURE_HEADER]"
                ),
            ),
        ),
    ),
    Rule(
        rule_id="FR-3",
        exception_types=("decimal.InvalidOperation",),
        message=re.compile(r".*"),
        category=Category.INPUT_PARSING,
        runbook_ids=("RB-003", "RB-001"),
        summary="Refund amount arrives as a formatted rupee string that Decimal() cannot parse.",
        root_cause=(
            "parse_refund_amount() passes the client's display string (for example '₹1,299.00') "
            "straight to Decimal(), which rejects the currency symbol and grouping commas with "
            "ConversionSyntax."
        ),
        suggested_fix=(
            "A client-formatted INR amount reached Decimal(). Strip '₹', 'Rs.' and grouping "
            "commas before conversion, or use parse_inr() (RB-003 §5)."
        ),
        replay_notes=(
            "Replay POST /orders/{order_id}/refund; amounts are never redacted, so the exact "
            "failing string is replayed."
        ),
        edits=(
            FixEdit(
                file="demo_app/refunds.py",
                old="    return Decimal(raw)",
                new=(
                    '    cleaned = raw.replace("₹", "").replace("Rs.", "").replace(",", "").strip()\n'
                    "    return Decimal(cleaned)"
                ),
            ),
        ),
    ),
    Rule(
        rule_id="FR-4",
        exception_types=("AttributeError",),
        message=re.compile(r"'NoneType' object has no attribute"),
        category=Category.NULL_REFERENCE,
        runbook_ids=(),
        summary="An Optional value was dereferenced without a None check.",
        root_cause="A value that can be None was used as an object in the innermost app frame.",
        suggested_fix="Guard the Optional value before dereferencing it.",
        replay_notes="Replay the captured request to confirm.",
    ),
    Rule(
        rule_id="FR-5",
        exception_types=("KeyError",),
        message=re.compile(r".*"),
        category=Category.CONFIG,
        runbook_ids=(),
        summary="A dictionary lookup failed for a missing key.",
        root_cause="A mapping lookup in the innermost app frame used a key that is not present.",
        suggested_fix="Check config, catalog or header lookups for the key in the message.",
        replay_notes="Replay the captured request to confirm.",
    ),
)


def match_rule(snapshot: CrashSnapshot) -> Rule | None:
    exc = snapshot.exception
    for rule in RULES:
        if exc.type in rule.exception_types and rule.message.search(exc.message):
            return rule
    return None


def rule_edits(snapshot: CrashSnapshot, category: Category) -> list[FixEdit]:
    """Validated canned edits from the matching rule, if that rule agrees on ``category``."""
    rule = match_rule(snapshot)
    if rule is None or rule.category != category:
        return []
    return [e for e in rule.edits if validate_edit(e, snapshot.exception.frames) is None]


def fallback_diagnosis(snapshot: CrashSnapshot) -> AgentDiagnosis:
    frames = snapshot.exception.frames
    frame = innermost_app_frame(frames)
    file = frame.file if frame else "unknown"
    function = frame.function if frame else "unknown"
    line = max(frame.line, 1) if frame else 1
    rule = match_rule(snapshot)
    if rule is None:
        return AgentDiagnosis(
            summary="No deterministic rule matched this crash.",
            root_cause=(
                f"{snapshot.exception.type} raised in {function} ({file}); no deterministic rule covers this signature."
            ),
            category=Category.UNKNOWN,
            confidence=DEFAULT_CONFIDENCE,
            suspected_file=file,
            suspected_function=function,
            suspected_line=line,
            suggested_fix="No deterministic rule matched; inspect the innermost in-app frame.",
            replay_notes="Replay the captured request to confirm the failure locally.",
        )
    edits = [e for e in rule.edits if validate_edit(e, frames) is None]
    return AgentDiagnosis(
        summary=rule.summary,
        root_cause=rule.root_cause,
        category=rule.category,
        confidence=RULE_CONFIDENCE,
        suspected_file=file,
        suspected_function=function,
        suspected_line=line,
        suggested_fix=rule.suggested_fix,
        fix_edits=edits,
        runbook_ids=list(rule.runbook_ids),
        replay_notes=rule.replay_notes,
    )
