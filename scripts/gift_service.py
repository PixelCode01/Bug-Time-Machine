"""Independent FastAPI example with no checkout imports, diagnosis rules or runbooks."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI

from shared.capture import BtmCaptureMiddleware

app = FastAPI(title="Gift desk")
app.add_middleware(
    BtmCaptureMiddleware,
    service_name="gift-desk",
    capture_dir=os.environ.get("BTM_CAPTURE_DIR", ".btm/gift-crashes"),
    app_root=str(Path(__file__).parent),
)


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/gift-wrap")
def wrap(request: dict[str, str]) -> dict[str, int]:
    # The holiday catalogue now sends formatted quantities such as "1,200".
    quantity = request["quantity"]
    if os.environ.get("GIFT_BUILD") == "patched":
        quantity = quantity.replace(",", "")
    return {"sheets": 2 * int(quantity)}
