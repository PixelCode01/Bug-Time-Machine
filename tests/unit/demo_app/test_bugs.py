from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shared.detector import verify_snapshot_bytes
from tests.conftest import REPO

API = "https://btm.example.test"
JWT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c3JfMTAyNCJ9.dGVzdC1zaWduYXR1cmU"
S1: dict[str, Any] = {
    "customer": {
        "name": "Priya Sharma",
        "email": "priya.sharma@example.in",
        "phone": "+91 98765 43210",
        "pan": "ABCDE1234F",
    },
    "items": [{"sku": "TSHIRT-BLK-M", "qty": 2}, {"sku": "MUG-STEEL", "qty": 1}],
    "coupon_code": "WINTER10",
    "payment": {"method": "CARD", "card_number": "4111 1111 1111 1111", "upi_id": None},
}
PING = {"event": "webhook.verify", "challenge": "chl_4f9c2e7a1b", "account_id": "acc_kurtaco_live"}


def refund(amount: str) -> dict[str, Any]:
    return {
        "amount": amount,
        "reason": "Size exchange — ordered M, need L",
        "refund_to": {"method": "UPI", "upi_id": "priya.sharma@okhdfcbank"},
        "customer_phone": "+91-98765-43210",
    }


def with_coupon(code: str | None) -> dict[str, Any]:
    return {**S1, "coupon_code": code}


@pytest.fixture(autouse=True)
def isolated_capture_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Spooled bundles must never land in the repo's .btm/ during tests."""
    monkeypatch.setenv("BTM_CAPTURE_DIR", str(tmp_path / "spool"))


def build_app(monkeypatch: pytest.MonkeyPatch, *, api_url: str = API, capture_dir: Path | None = None) -> FastAPI:
    monkeypatch.setenv("BTM_API_URL", api_url)
    monkeypatch.setenv("BTM_API_TOKEN", "tok")
    if capture_dir is not None:
        monkeypatch.setenv("BTM_CAPTURE_DIR", str(capture_dir))
    from demo_app.main import create_app

    return create_app()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    return TestClient(build_app(monkeypatch), raise_server_exceptions=False)


@pytest.fixture
def btm_api() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{API}/crashes").mock(
            return_value=httpx.Response(202, json={"crash_id": "crs_20261218T101502Z_9f3a1c2b", "status": "CAPTURED"})
        )
        yield router


def captured(router: respx.MockRouter) -> dict[str, Any]:
    call = router.calls.last
    assert call.request.headers["x-btm-token"] == "tok"
    return dict(json.loads(call.request.content))


CRASHES = [
    pytest.param("post", "/checkout", S1, "TypeError", "demo_app/pricing.py", id="D01-coupon-decimal"),
    pytest.param("post", "/checkout", with_coupon("NEWYEAR15"), "TypeError", "demo_app/pricing.py", id="D03"),
    pytest.param("post", "/webhooks/payments", PING, "KeyError", "demo_app/webhooks.py", id="D05-unsigned-ping"),
    pytest.param(
        "post",
        "/orders/ORD-2026-000418/refund",
        refund("₹1,299.00"),
        "decimal.InvalidOperation",
        "demo_app/refunds.py",
        id="D09-rupee",
    ),
    pytest.param(
        "post",
        "/orders/ORD-2026-000418/refund",
        refund("Rs. 2,499.00"),
        "decimal.InvalidOperation",
        "demo_app/refunds.py",
        id="D11-rs",
    ),
]


@pytest.mark.parametrize(("method", "path", "body", "exc_type", "file"), CRASHES)
def test_planted_bug_500_and_scrubbed_capture(
    client: TestClient, btm_api: respx.MockRouter, method: str, path: str, body: Any, exc_type: str, file: str
) -> None:
    response = client.request(method.upper(), path, json=body, headers={"authorization": f"Bearer {JWT}"})
    assert response.status_code == 500
    assert response.headers["x-btm-crash-id"] == "crs_20261218T101502Z_9f3a1c2b"
    assert response.json() == {"error": "internal_error", "crash_id": "crs_20261218T101502Z_9f3a1c2b"}
    report = captured(btm_api)
    assert report["exception"]["type"] == exc_type
    app_frames = [f for f in report["exception"]["frames"] if f["in_app"]]
    assert app_frames[-1]["file"] == file
    assert report["request"]["headers"]["authorization"] == "[REDACTED:SECRET_HEADER]"
    raw = json.dumps(report)
    for secret in ("priya.sharma@example.in", "ABCDE1234F", "4111 1111 1111 1111", "98765 43210", JWT):
        assert secret not in raw
    snapshot = {**report, "crash_id": "crs_20261218T101502Z_9f3a1c2b", "ingested_at": "x", "fingerprint": "0" * 16}
    assert verify_snapshot_bytes(json.dumps(snapshot).encode(), max_bytes=262_144).verdict == "CLEAN"


def test_rupee_amount_survives_capture(client: TestClient, btm_api: respx.MockRouter) -> None:
    client.post("/orders/ORD-2026-000418/refund", json=refund("₹1,299.00"))
    assert captured(btm_api)["request"]["body"]["amount"] == "₹1,299.00"


def test_source_context_captured_d16(client: TestClient, btm_api: respx.MockRouter) -> None:
    client.post("/checkout", json=S1)
    frames = captured(btm_api)["exception"]["frames"]
    inner = frames[-1]
    assert inner["code"] == "    return subtotal * rate"
    assert "    rate = COUPON_RATES[code]" in inner["context_before"]
    assert 0 < len(inner["context_before"]) <= 6
    assert all(f["context_before"] == [] for f in frames if not f["in_app"])


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        pytest.param("post", "/checkout", with_coupon(None), 200, id="D02-no-coupon"),
        pytest.param("post", "/checkout", with_coupon("NOPE"), 422, id="D04-unknown-coupon"),
        pytest.param("get", "/orders/ORD-2026-000417", None, 200, id="order-view"),
        pytest.param("get", "/orders/ORD-9999-000000", None, 404, id="D08-unknown-order"),
        pytest.param("post", "/orders/ORD-2026-000418/refund", refund("1299.00"), 200, id="D10-plain-amount"),
        pytest.param("get", "/healthz", None, 200, id="healthz"),
    ],
)
def test_controls_not_captured(
    client: TestClient, btm_api: respx.MockRouter, method: str, path: str, body: Any, status: int
) -> None:
    response = client.request(method.upper(), path, json=body)
    assert response.status_code == status
    assert btm_api.calls.call_count == 0


def test_no_coupon_totals(client: TestClient) -> None:
    assert client.post("/checkout", json=with_coupon(None)).json() == {
        "subtotal": "1947.50",
        "discount": "0.00",
        "gst": "350.55",
        "total": "2298.05",
        "currency": "INR",
    }


def test_signed_webhook_processed_before_fix(client: TestClient) -> None:
    from demo_app.webhooks import sign

    body = json.dumps({"event": "payment.captured", "order_id": "ORD-2026-000418"}).encode()
    ok = client.post("/webhooks/payments", content=body, headers={"x-pg-signature": sign(body)})
    assert ok.status_code == 200
    assert ok.json() == {"status": "processed", "order_id": "ORD-2026-000418"}
    bad = client.post("/webhooks/payments", content=body, headers={"x-pg-signature": "00"})
    assert bad.status_code == 401


def test_replay_header_suppresses_capture_d13(client: TestClient, btm_api: respx.MockRouter) -> None:
    response = client.post("/checkout", json=S1, headers={"x-btm-replay": "1"})
    assert response.status_code == 500
    assert "x-btm-crash-id" not in response.headers
    assert btm_api.calls.call_count == 0


def test_api_down_still_500_and_spools_locally_d14(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = TestClient(build_app(monkeypatch, capture_dir=tmp_path), raise_server_exceptions=False)
    with respx.mock() as router:
        api = router.post(f"{API}/crashes").mock(side_effect=httpx.ConnectError("down"))
        first = client.post("/checkout", json=S1)
        second = client.post("/checkout", json=with_coupon("NEWYEAR15"))
    assert first.status_code == second.status_code == 500
    assert api.call_count == 1, "the circuit breaker should skip the API for the second crash"
    for response in (first, second):
        crash_id = response.json()["crash_id"]
        assert response.headers["x-btm-crash-id"] == crash_id
        bundle = tmp_path / f"{crash_id}.json"
        assert verify_snapshot_bytes(bundle.read_bytes(), max_bytes=262_144).verdict == "CLEAN"


def test_api_rejection_spools_without_tripping_the_breaker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = TestClient(build_app(monkeypatch, capture_dir=tmp_path), raise_server_exceptions=False)
    with respx.mock() as router:
        api = router.post(f"{API}/crashes").mock(return_value=httpx.Response(403, json={}))
        client.post("/checkout", json=S1)
        client.post("/checkout", json=S1)
    assert api.call_count == 2
    assert len(list(tmp_path.glob("crs_*.json"))) == 2


def test_throttled_capture_is_retried_once_then_delivered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Seen live: API Gateway answers 503 when a burst exhausts the account's Lambda concurrency."""
    import shared.capture

    monkeypatch.setattr(shared.capture.random, "uniform", lambda a, b: 0.0)
    client = TestClient(build_app(monkeypatch, capture_dir=tmp_path), raise_server_exceptions=False)
    with respx.mock() as router:
        api = router.post(f"{API}/crashes").mock(
            side_effect=[
                httpx.Response(503, json={"message": "Service Unavailable"}),
                httpx.Response(202, json={"crash_id": "crs_20261218T101502Z_9f3a1c2b", "status": "CAPTURED"}),
            ]
        )
        response = client.post("/checkout", json=S1)
    assert api.call_count == 2
    assert response.headers["x-btm-crash-id"] == "crs_20261218T101502Z_9f3a1c2b"
    assert list(tmp_path.glob("crs_*.json")) == []


def test_still_throttled_capture_is_spooled_for_flush(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import shared.capture

    monkeypatch.setattr(shared.capture.random, "uniform", lambda a, b: 0.0)
    client = TestClient(build_app(monkeypatch, capture_dir=tmp_path), raise_server_exceptions=False)
    with respx.mock() as router:
        api = router.post(f"{API}/crashes").mock(return_value=httpx.Response(503, json={}))
        response = client.post("/checkout", json=S1)
    assert api.call_count == 2, "exactly one retry, so a storm is not amplified"
    assert (tmp_path / f"{response.headers['x-btm-crash-id']}.json").exists()


def test_spooled_crash_is_redelivered_in_the_background(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Seen live: after 4 bursts of 25, 85 crashes waited on disk for a manual flush."""
    import time

    import shared.capture

    monkeypatch.setattr(shared.capture.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(shared.capture, "REDELIVER_DELAYS_S", (0.05, 0.05))
    accepted = {"crash_id": "crs_20261218T101502Z_9f3a1c2b", "status": "CAPTURED"}
    with respx.mock() as router:
        api = router.post(f"{API}/crashes").mock(
            side_effect=[httpx.Response(503, json={}), httpx.Response(503, json={}), httpx.Response(202, json=accepted)]
        )
        with TestClient(build_app(monkeypatch, capture_dir=tmp_path), raise_server_exceptions=False) as client:
            local_id = client.post("/checkout", json=S1).headers["x-btm-crash-id"]
            assert (tmp_path / f"{local_id}.json").exists(), "spooled first"
            for _ in range(40):
                if not (tmp_path / f"{local_id}.json").exists():
                    break
                time.sleep(0.05)
    assert api.call_count == 3
    assert not (tmp_path / f"{local_id}.json").exists(), "deleted once the API accepted it"


def test_redelivery_never_touches_bundles_it_did_not_spool(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import time

    import shared.capture

    monkeypatch.setattr(shared.capture.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(shared.capture, "REDELIVER_DELAYS_S", (0.05,))
    other = tmp_path / "crs_20261218T090000Z_0a1b2c3d.json"
    other.write_text("{}")  # a bundle from some other run: only `btm flush` may send it
    with respx.mock() as router:
        api = router.post(f"{API}/crashes").mock(
            side_effect=[
                httpx.Response(503, json={}),
                httpx.Response(503, json={}),
                httpx.Response(202, json={"crash_id": "crs_20261218T101502Z_9f3a1c2b"}),
            ]
        )
        with TestClient(build_app(monkeypatch, capture_dir=tmp_path), raise_server_exceptions=False) as client:
            client.post("/checkout", json=S1)
            time.sleep(0.4)
    assert api.call_count == 3, "only the crash this process spooled is re-sent"
    assert other.exists()


def test_scrubber_failure_sends_nothing_d15(
    client: TestClient, btm_api: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shared.capture

    def boom(_: Any) -> Any:
        raise RuntimeError("scrubber broke")

    monkeypatch.setattr(shared.capture, "scrub_report", boom)
    response = client.post("/checkout", json=S1)
    assert response.status_code == 500
    assert btm_api.calls.call_count == 0


def test_offline_file_mode_writes_scrubbed_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app = build_app(monkeypatch, api_url="", capture_dir=tmp_path)
    response = TestClient(app, raise_server_exceptions=False).post("/checkout", json=S1)
    crash_id = response.headers["x-btm-crash-id"]
    bundle = tmp_path / f"{crash_id}.json"
    assert bundle.exists()
    assert verify_snapshot_bytes(bundle.read_bytes(), max_bytes=262_144).verdict == "CLEAN"


@pytest.fixture
def patched_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Apply every fix patch to a copy of the demo app and import that copy."""
    if shutil.which("patch") is None:
        pytest.skip("patch(1) not installed")
    target = tmp_path / "services" / "demo_app" / "demo_app"
    shutil.copytree(REPO / "services/demo_app/demo_app", target, ignore=shutil.ignore_patterns("__pycache__"))
    for fix in sorted((REPO / "services/demo_app/fixes").glob("*.patch")):
        subprocess.run(["patch", "-p1", "-s", "-d", str(tmp_path), "-i", str(fix)], check=True)
    saved = {k: v for k, v in sys.modules.items() if k == "demo_app" or k.startswith("demo_app.")}
    for name in saved:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(target.parent))
    monkeypatch.setenv("BTM_API_URL", API)
    try:
        module = importlib.import_module("demo_app.main")
        assert str(tmp_path) in str(module.__file__)
        yield TestClient(module.create_app(), raise_server_exceptions=False)
    finally:
        for name in [k for k in sys.modules if k == "demo_app" or k.startswith("demo_app.")]:
            del sys.modules[name]
        sys.modules.update(saved)


def test_after_fix_checkout_d01(patched_app: TestClient, btm_api: respx.MockRouter) -> None:
    response = patched_app.post("/checkout", json=S1)
    assert response.status_code == 200
    assert response.json() == {
        "subtotal": "1947.50",
        "discount": "194.75",
        "gst": "315.50",
        "total": "2068.25",
        "currency": "INR",
    }
    assert btm_api.calls.call_count == 0


def test_after_fix_newyear_d03(patched_app: TestClient) -> None:
    body = patched_app.post("/checkout", json=with_coupon("NEWYEAR15")).json()
    assert body["discount"] == "292.13"
    assert body["gst"] == "297.97"
    assert body["total"] == "1953.34"


def test_after_fix_webhook_ping(patched_app: TestClient) -> None:
    response = patched_app.post("/webhooks/payments", json=PING)
    assert response.status_code == 200
    assert response.json() == {"challenge": "chl_4f9c2e7a1b"}
    unsigned_capture = patched_app.post("/webhooks/payments", json={"event": "payment.captured"})
    assert unsigned_capture.status_code != 200


def test_after_fix_refunds_d09_d11_d12(patched_app: TestClient) -> None:
    ok = patched_app.post("/orders/ORD-2026-000418/refund", json=refund("₹1,299.00"))
    assert ok.status_code == 200
    assert ok.json() == {
        "refund_id": "RFD-ORD-2026-000418-129900",
        "order_id": "ORD-2026-000418",
        "amount": "1299.00",
        "status": "INITIATED",
        "refund_to": "UPI",
    }
    assert patched_app.post("/orders/ORD-2026-000418/refund", json=refund("Rs. 2,499.00")).json()["amount"] == "2499.00"
    too_much = patched_app.post("/orders/ORD-2026-000418/refund", json=refund("₹2,500.00"))
    assert too_much.status_code == 422
    assert too_much.json() == {"detail": "refund exceeds order total"}


def test_spool_prunes_only_expired_crash_bundles(tmp_path: Path) -> None:
    import os
    import time

    from shared.capture import prune_expired

    now = time.time()
    old = tmp_path / "crs_20261219T101502Z_0b1c2d3e.json"
    fresh = tmp_path / "crs_20261218T101502Z_9f3a1c2b.json"
    unrelated = tmp_path / "notes.json"
    lookalike = tmp_path / "crs_not-an-id.json"
    for path in (old, fresh, unrelated, lookalike):
        path.write_text("{}")
        os.utime(path, (now - 8 * 86_400, now - 8 * 86_400))
    os.utime(fresh, (now, now))
    assert prune_expired(tmp_path, 7, now) == 1
    assert not old.exists()
    for kept in (fresh, unrelated, lookalike):
        assert kept.exists(), kept
    assert prune_expired(tmp_path, 0, now) == 0
    assert prune_expired(tmp_path / "missing", 7, now) == 0
