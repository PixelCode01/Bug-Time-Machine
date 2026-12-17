#!/usr/bin/env python3
"""Measure what BtmCaptureMiddleware costs, in process (no network, no Docker).

    python scripts/bench_capture.py [-n 3000]

* success path: POST /checkout without a coupon (200), with and without the middleware
* crash path:   POST /checkout with WINTER10 (500); capture = build report + Layer 1 scrub
                + write the offline bundle to a temporary directory
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "services" / "demo_app")]

import httpx  # noqa: E402

BODY: dict[str, Any] = {
    "customer": {
        "name": "Priya Sharma",
        "email": "priya.sharma@example.in",
        "phone": "+91 98765 43210",
        "pan": "ABCDE1234F",
    },
    "items": [{"sku": "TSHIRT-BLK-M", "qty": 2}, {"sku": "MUG-STEEL", "qty": 1}],
    "coupon_code": None,
    "payment": {"method": "CARD", "card_number": "4111 1111 1111 1111", "upi_id": None},
}


async def _timings(app: Any, body: dict[str, Any], n: int, expect: int) -> list[float]:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
        for _ in range(min(200, n)):
            await client.post("/checkout", json=body)
        out: list[float] = []
        for _ in range(n):
            started = time.perf_counter()
            response = await client.post("/checkout", json=body)
            out.append((time.perf_counter() - started) * 1e6)
            if response.status_code != expect:
                raise SystemExit(f"expected {expect}, got {response.status_code}")
    return sorted(out)


def _row(label: str, values: list[float]) -> str:
    p99 = values[int(len(values) * 0.99) - 1]
    return f"| {label} | {statistics.median(values):,.0f} µs | {p99:,.0f} µs |"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-n", type=int, default=3000, help="requests per measurement")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="btm-bench-") as spool:
        os.environ.update(BTM_API_URL="", BTM_CAPTURE_DIR=spool)
        # Imported dynamically: the demo app holds a deliberate type bug (planted bug 1),
        # and the type checker should not follow into it from here.
        create_app = importlib.import_module("demo_app.main").create_app
        middleware_cls: object = importlib.import_module("shared.capture").BtmCaptureMiddleware

        captured = create_app()
        plain = create_app()
        plain.user_middleware = [m for m in plain.user_middleware if m.cls is not middleware_cls]

        ok_with = asyncio.run(_timings(captured, BODY, args.n, 200))
        ok_without = asyncio.run(_timings(plain, BODY, args.n, 200))
        crash_body = {**BODY, "coupon_code": "WINTER10"}
        crash_n = max(50, args.n // 10)
        crash_with = asyncio.run(_timings(captured, crash_body, crash_n, 500))
        crash_without = asyncio.run(_timings(plain, crash_body, crash_n, 500))
        bundles = len(list(Path(spool).glob("crs_*.json")))

    print(f"Python {sys.version.split()[0]} · {args.n} success / {crash_n} crash requests each\n")
    print("| Path | median | p99 |\n|---|---|---|")
    print(_row("200, without capture", ok_without))
    print(_row("200, with capture", ok_with))
    print(_row("500, without capture", crash_without))
    print(_row("500, with capture (scrub + bundle write)", crash_with))
    overhead = statistics.median(ok_with) - statistics.median(ok_without)
    print(f"\nsuccess-path overhead (median): {overhead:+,.0f} µs · bundles written: {bundles}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
