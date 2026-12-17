from __future__ import annotations

from decimal import Decimal
from typing import Any

CATALOG: dict[str, Decimal] = {
    "TSHIRT-BLK-M": Decimal("799.00"),
    "MUG-STEEL": Decimal("349.50"),
    "HOODIE-GRY-L": Decimal("1499.00"),
}

# Winter Sale coupons, loaded from campaign config as floats.
COUPON_RATES: dict[str, float] = {"WINTER10": 0.10, "NEWYEAR15": 0.15}

GST_RATE = Decimal("0.18")

ORDERS: dict[str, dict[str, Any]] = {
    "ORD-2026-000417": {
        "order_id": "ORD-2026-000417",
        "status": "READY_FOR_PICKUP",
        "fulfilment_type": "STORE_PICKUP",
        "store_code": "BLR-INDIRANAGAR",
        "shipping_address": None,
        "total": Decimal("1299.00"),
        "customer": {"name": "Rahul Verma", "phone": "+91 91234 56780"},
    },
    "ORD-2026-000418": {
        "order_id": "ORD-2026-000418",
        "status": "SHIPPED",
        "fulfilment_type": "HOME_DELIVERY",
        "store_code": None,
        "shipping_address": {
            "line1": "Flat 4B, Sea View Apartments",
            "city": "Mumbai",
            "state": "MH",
            "pincode": "400011",
        },
        "total": Decimal("2499.00"),
        "customer": {"name": "Priya Sharma", "phone": "+91 98765 43210"},
    },
}
