from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel

from demo_app.data import ORDERS
from demo_app.orders import order_view
from demo_app.pricing import CartItem, Quote, price_cart
from demo_app.refunds import RefundRequest, create_refund
from demo_app.webhooks import handle_payment_webhook
from shared.capture import BtmCaptureMiddleware

APP_ROOT = Path(__file__).resolve().parent.parent


class Customer(BaseModel):
    name: str
    email: str
    phone: str
    pan: str | None = None


class Payment(BaseModel):
    method: Literal["CARD", "UPI", "COD"]
    card_number: str | None = None
    upi_id: str | None = None


class CheckoutRequest(BaseModel):
    customer: Customer
    items: list[CartItem]
    coupon_code: str | None = None
    payment: Payment


def _get_order(order_id: str) -> dict[str, Any]:
    order = ORDERS.get(order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    return order


def create_app() -> FastAPI:
    app = FastAPI(title="Kurta & Co. checkout-orders", version="0.1.0")
    if os.environ.get("BTM_CAPTURE_ENABLED", "true") == "true":
        settings = BtmCaptureMiddleware.settings_from_env()
        app.add_middleware(BtmCaptureMiddleware, app_root=str(APP_ROOT), **settings)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "git_sha": os.environ.get("BTM_GIT_SHA", "unknown")}

    @app.post("/checkout")
    def checkout(req: CheckoutRequest) -> Quote:
        quote = price_cart(req.items, req.coupon_code)
        return quote

    @app.get("/orders/{order_id}")
    def get_order(order_id: str) -> dict[str, Any]:
        return order_view(_get_order(order_id))

    @app.post("/orders/{order_id}/refund")
    def refund_order(order_id: str, req: RefundRequest) -> dict[str, str]:
        return create_refund(_get_order(order_id), req)

    @app.post("/webhooks/payments")
    async def payment_webhook(request: Request) -> dict[str, Any]:
        return handle_payment_webhook(request.headers, await request.body())

    return app


app = create_app()
