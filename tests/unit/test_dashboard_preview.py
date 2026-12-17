from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

import dashboard_preview


@pytest.fixture
def server() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), dashboard_preview.make_handler(dashboard_preview.seeded_store()))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def get(url: str, method: str = "GET") -> tuple[int, Any]:
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"null")


def test_preview_lists_every_state(server: str) -> None:
    status, body = get(f"{server}/api/crashes")
    assert status == 200
    assert {i["status"] for i in body["items"]} == {"RESOLVED", "PII_BLOCKED", "DIAGNOSED", "AWAITING_FIX"}


def test_preview_payload_is_scrubbed_and_canary_is_gone(server: str) -> None:
    items = get(f"{server}/api/crashes")[1]["items"]
    by_scenario = {i["scenario_id"]: i["crash_id"] for i in items}
    status, payload = get(f"{server}/api/crashes/{by_scenario['checkout-gst-decimal']}/payload")
    assert status == 200
    assert payload["request"]["body"]["customer"]["email"] == "[REDACTED:EMAIL]"
    assert get(f"{server}/api/crashes/{by_scenario['pii-canary']}/payload")[0] == 410
    detail = get(f"{server}/api/crashes/{by_scenario['checkout-gst-decimal']}")[1]
    assert detail["diagnosis"]["fix_edits_source"] == "RULES"
    assert "priya.sharma@example.in" in json.dumps(detail["simulated_input"])


def test_preview_trigger_walks_the_pipeline(server: str) -> None:
    status, body = get(f"{server}/api/demo/trigger/refund-rupee-string", method="POST")
    assert (status, body["status"]) == (202, "CAPTURED")
    seen = [get(f"{server}/api/crashes/{body['crash_id']}")[1]["status"] for _ in range(4)]
    assert seen == ["PII_VERIFIED", "DIAGNOSED", "AWAITING_FIX", "AWAITING_FIX"]
    assert get(f"{server}/api/demo/trigger/nope", method="POST")[0] == 404


def test_preview_serves_dashboard(server: str) -> None:
    with urllib.request.urlopen(f"{server}/index.html", timeout=5) as response:
        assert "Bug Time Machine" in response.read().decode()


def test_dashboard_ships_a_strict_content_security_policy() -> None:
    from pathlib import Path

    html = Path("dashboard/index.html").read_text()
    match = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html)
    assert match, "dashboard must declare a CSP"
    policy = match.group(1)
    assert "default-src 'none'" in policy
    sources = policy.replace(";", " ").split()
    for weakness in ("'unsafe-inline'", "'unsafe-eval'", "*"):
        assert weakness not in sources, weakness
    for inline in ("<script>", " style=", " onclick="):
        assert inline not in html, inline
    script = Path("dashboard/app.js").read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in script, sink


def test_preview_filters_by_status_and_reports_time_to_fix(server: str) -> None:
    status, body = get(f"{server}/api/crashes?status=RESOLVED")
    assert status == 200
    (item,) = body["items"]
    detail = get(f"{server}/api/crashes/{item['crash_id']}")[1]
    assert detail["status"] == "RESOLVED"
    assert detail["resolution"]["accepted_at"] > detail["created_at"]


def test_dashboard_never_persists_the_token_or_raw_input() -> None:
    from pathlib import Path

    script = Path("dashboard/app.js").read_text()
    assert 'localStorage.setItem("btm.apiToken"' not in script
    assert "localStorage.setItem(rawInputKey" not in script
    assert 'sessionStorage.setItem("btm.apiToken"' in script


def test_dashboard_can_reach_an_api_in_any_region_and_nothing_else() -> None:
    import re
    from pathlib import Path

    html = Path("dashboard/index.html").read_text()
    connect = re.search(r"connect-src ([^;]+);", html)
    assert connect is not None
    sources = connect.group(1).split()
    remote = [s for s in sources if s.startswith("https://")]
    assert all(re.fullmatch(r"https://\*\.execute-api\.[a-z]{2}-[a-z]+-\d\.amazonaws\.com", s) for s in remote), remote
    for region in ("ap-southeast-2", "ap-south-1", "us-east-1"):
        assert f"https://*.execute-api.{region}.amazonaws.com" in remote
    assert set(sources) - set(remote) == {"'self'", "http://localhost:*", "http://127.0.0.1:*"}


def test_recorded_demo_data_is_current_and_carries_no_real_pii() -> None:
    """dashboard/?demo replays dashboard/demo/data.json; only the synthetic trigger inputs may hold raw PII."""
    import json
    from pathlib import Path

    from build_demo_data import SCENARIOS, SEEDS
    from shared.detector import detect

    data = json.loads(Path("dashboard/demo/data.json").read_text())
    assert [s["steps"][-1]["status"] for s in data["seeds"]] == [final for _, final, _ in SEEDS]
    assert set(data["scenarios"]) == set(SCENARIOS)
    for recording in [*data["seeds"], *data["scenarios"].values()]:
        stored = {k: v for k, v in recording.items() if k != "simulated_input"}
        stored["steps"] = [{k: v for k, v in step.items() if k != "simulated_input"} for step in recording["steps"]]
        if recording["steps"][-1]["status"] == "PII_BLOCKED":
            assert recording["snapshot"] is None  # blocked crashes have nothing stored to show
            continue
        assert detect(stored) == [], recording["crash_id"]
