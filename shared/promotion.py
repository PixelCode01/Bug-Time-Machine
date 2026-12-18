"""Independent store policy. All calculations use integer paise."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.models import CrashReport, PriceEvidence

Percent = Annotated[int, Field(ge=0, le=100)]


class Policy(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    revision: str = Field(pattern=r"^v[1-9][0-9]*$")
    currency: Literal["INR"]
    prices_paise: dict[str, Annotated[int, Field(gt=0)]]
    discount_percent: dict[str, Percent]
    tax_percent: Percent
    rounding: Literal["HALF_UP"]


POLICY = Policy.model_validate_json(Path(__file__).with_name("promotions.json").read_bytes())


def price_required(report: CrashReport) -> bool:
    req = report.request
    return report.service.name == "checkout-orders" and req.method == "POST" and req.path == "/checkout"


def money(paise: int) -> str:
    return f"{paise // 100}.{paise % 100:02d}"


def approved_receipt(report: CrashReport) -> PriceEvidence | None:
    body = report.request.body
    if not price_required(report) or not isinstance(body, dict) or body.get("currency", "INR") != POLICY.currency:
        return None
    coupon = body.get("coupon_code")
    items = body.get("items")
    if not isinstance(coupon, str) or coupon not in POLICY.discount_percent or not isinstance(items, list) or not items:
        return None
    subtotal = 0
    for item in items:
        if not isinstance(item, dict) or set(item) != {"sku", "qty"}:
            return None
        sku, qty = item["sku"], item["qty"]
        if not isinstance(sku, str) or sku not in POLICY.prices_paise or type(qty) is not int or not 1 <= qty <= 10:
            return None
        subtotal += POLICY.prices_paise[sku] * qty
    discount = (subtotal * POLICY.discount_percent[coupon] + 50) // 100
    taxable = subtotal - discount
    gst = (taxable * POLICY.tax_percent + 50) // 100
    return PriceEvidence(
        version=f"{coupon}-{POLICY.currency}-{POLICY.revision}",
        currency=POLICY.currency,
        discount=money(discount),
        gst=money(gst),
        total=money(taxable + gst),
    )
