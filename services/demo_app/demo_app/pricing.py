from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_serializer

from demo_app.data import CATALOG, COUPON_RATES, GST_RATE

PAISA = Decimal("0.01")


class CartItem(BaseModel):
    sku: str
    qty: int = Field(ge=1, le=10)


class Quote(BaseModel):
    subtotal: Decimal
    discount: Decimal
    gst: Decimal
    total: Decimal
    currency: str = "INR"

    @field_serializer("subtotal", "discount", "gst", "total")
    def _money(self, value: Decimal) -> str:
        return f"{value:.2f}"


def apply_coupon(subtotal: Decimal, code: str | None) -> Decimal:
    if code is None:
        return Decimal("0.00")
    if code not in COUPON_RATES:
        raise HTTPException(status_code=422, detail="unknown coupon")
    rate = COUPON_RATES[code]
    return subtotal * rate


def price_cart(items: list[CartItem], coupon_code: str | None) -> Quote:
    subtotal = Decimal("0.00")
    for item in items:
        if item.sku not in CATALOG:
            raise HTTPException(status_code=422, detail=f"unknown sku {item.sku}")
        subtotal += CATALOG[item.sku] * item.qty
    discount = apply_coupon(subtotal, coupon_code)
    taxable = subtotal - discount
    gst = (taxable * GST_RATE).quantize(PAISA, rounding=ROUND_HALF_UP)
    return Quote(subtotal=subtotal, discount=discount, gst=gst, total=taxable + gst)
