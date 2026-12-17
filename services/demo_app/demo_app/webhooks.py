from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException

from demo_app.data import ORDERS

SIGNATURE_HEADER = "x-pg-signature"


def _secret() -> bytes:
    return os.environ.get("PG_WEBHOOK_SECRET", "whsec_local_demo_only").encode()


def sign(raw_body: bytes) -> str:
    return hmac.new(_secret(), raw_body, hashlib.sha256).hexdigest()


def handle_payment_webhook(headers: Mapping[str, str], raw_body: bytes) -> dict[str, Any]:
    try:
        event = json.loads(raw_body)
    except json.JSONDecodeError as err:
        raise HTTPException(status_code=400, detail="webhook body must be JSON") from err
    signature = headers[SIGNATURE_HEADER]
    if not hmac.compare_digest(signature, sign(raw_body)):
        raise HTTPException(status_code=401, detail="bad webhook signature")
    if event.get("event") == "payment.captured":
        order = ORDERS.get(event.get("order_id", ""))
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        return {"status": "processed", "order_id": order["order_id"]}
    return {"status": "ignored", "event": event.get("event")}
