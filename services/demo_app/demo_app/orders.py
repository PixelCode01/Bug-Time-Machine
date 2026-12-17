from __future__ import annotations

from typing import Any


def order_view(order: dict[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {
        "order_id": order["order_id"],
        "status": order["status"],
        "fulfilment_type": order["fulfilment_type"],
        "total": f"{order['total']:.2f}",
    }
    if order["store_code"]:
        view["store_code"] = order["store_code"]
    return view
