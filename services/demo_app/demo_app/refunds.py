from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field


class RefundTarget(BaseModel):
    method: Literal["UPI", "CARD", "WALLET"]
    upi_id: str | None = None


class RefundRequest(BaseModel):
    # A display string on purpose: support tools send what the customer sees.
    amount: str = Field(min_length=1, max_length=32)
    reason: str
    refund_to: RefundTarget
    customer_phone: str | None = None


def parse_refund_amount(raw: str) -> Decimal:
    return Decimal(raw)


def create_refund(order: dict[str, Any], req: RefundRequest) -> dict[str, str]:
    amount = parse_refund_amount(req.amount)
    if amount <= 0 or amount > order["total"]:
        raise HTTPException(status_code=422, detail="refund exceeds order total")
    paise = int(amount * 100)
    return {
        "refund_id": f"RFD-{order['order_id']}-{paise}",
        "order_id": order["order_id"],
        "amount": f"{amount:.2f}",
        "status": "INITIATED",
        "refund_to": req.refund_to.method,
    }
