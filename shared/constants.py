from __future__ import annotations

import os
import re
from enum import StrEnum

SCHEMA_VERSION = "1.0"
SCRUBBER_VERSION = "1.2.0"
# One region for everything. Override with BTM_REGION (the stack passes it to every Lambda).
DEFAULT_REGION = "ap-southeast-2"
REGION = os.environ.get("BTM_REGION") or DEFAULT_REGION

CRASH_ID_RE = re.compile(r"^crs_\d{8}T\d{6}Z_[0-9a-f]{8}$")
REDACTION_TOKEN_RE = re.compile(r"\[REDACTED:[A-Z_]+\]")

HEADER_TOKEN = "x-btm-token"
HEADER_REPLAY = "x-btm-replay"
HEADER_CRASH_ID = "x-btm-crash-id"

SNAPSHOT_MAX_BYTES = 262_144
MAX_DEPTH = 32
MAX_TEXT_BODY_CHARS = 16_384
MAX_LEDGER = 200
MAX_EXC_MESSAGE = 500
MAX_TRACEBACK_CHARS = 8_192
MAX_FRAMES = 20
MAX_CONTEXT_LINES = 6
MAX_CONTEXT_LINE_CHARS = 200

# A `name` key under one of these parents is a person. REQUEST_BODY_ROOT is the
# parent of top-level body fields: a root `name` in a checkout or callback form
# is the payer, while product names live deeper (items[].name).
REQUEST_BODY_ROOT = "requestbodyroot"
PERSON_PARENT_KEYS = frozenset(
    {"customer", "recipient", "user", "billing", "shipping", "contact", "accountholder", REQUEST_BODY_ROOT}
)

DEFAULT_REPLAY_TARGET = "http://localhost:8000"


class Status(StrEnum):
    CAPTURED = "CAPTURED"
    PII_VERIFIED = "PII_VERIFIED"
    PII_BLOCKED = "PII_BLOCKED"
    DIAGNOSED = "DIAGNOSED"
    AWAITING_FIX = "AWAITING_FIX"
    RESOLVED = "RESOLVED"


class RedactionKind(StrEnum):
    EMAIL = "EMAIL"
    PHONE_IN = "PHONE_IN"
    PAN = "PAN"
    AADHAAR = "AADHAAR"
    CARD = "CARD"
    JWT = "JWT"
    BEARER = "BEARER"
    UPI = "UPI"
    IP = "IP"
    SECRET_HEADER = "SECRET_HEADER"
    SECRET_KEY = "SECRET_KEY"
    NAME = "NAME"
    ADDRESS = "ADDRESS"
    DEPTH_LIMIT = "DEPTH_LIMIT"
    TRUNCATED = "TRUNCATED"


class ScenarioId(StrEnum):
    CHECKOUT_GST_DECIMAL = "checkout-gst-decimal"
    PAYMENT_WEBHOOK_UNSIGNED_PING = "payment-webhook-unsigned-ping"
    REFUND_RUPEE_STRING = "refund-rupee-string"
    PII_CANARY = "pii-canary"


class DiagnosisSource(StrEnum):
    AGENT = "AGENT"
    FALLBACK_RULES = "FALLBACK_RULES"


class Category(StrEnum):
    TYPE_MISMATCH = "TYPE_MISMATCH"
    NULL_REFERENCE = "NULL_REFERENCE"
    INPUT_PARSING = "INPUT_PARSING"
    MISSING_KEY = "MISSING_KEY"
    CONFIG = "CONFIG"
    DEPENDENCY = "DEPENDENCY"
    UNKNOWN = "UNKNOWN"


def redaction_token(kind: RedactionKind | str) -> str:
    return f"[REDACTED:{kind}]"
