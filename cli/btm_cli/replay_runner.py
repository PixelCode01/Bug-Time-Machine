from __future__ import annotations

import difflib
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from shared.models import CrashSnapshot
from shared.replay import ReplayRequest, build_replay_request, count_substitutions


class UnsafeReplayError(ValueError):
    pass


def validate_destination(target: str, path: str) -> None:
    # Only accept local origins. A malformed path must never extend the authority.
    if not re.fullmatch(r"https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::[0-9]{1,5})?/?", target):
        raise UnsafeReplayError("Use a loopback origin such as http://127.0.0.1:8000 with sandbox dependencies")
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        raise UnsafeReplayError("Invalid replay path")
    try:
        port = httpx.URL(target).port
        if port is not None and not 1 <= port <= 65535:
            raise UnsafeReplayError("Invalid local port")
    except httpx.InvalidURL as err:
        raise UnsafeReplayError("Invalid local origin") from err


class TargetUnreachableError(Exception):
    pass


@dataclass(frozen=True)
class ReplayOutcome:
    crash_id: str
    request: ReplayRequest
    captured_status: int
    status: int
    duration_ms: int
    response_text: str
    substitutions: dict[str, int]
    replayed_at: str
    target: str
    expected_status: int | None = None
    expected_fields: dict[str, Any] | None = None

    @property
    def mismatch(self) -> str | None:
        if not 200 <= self.status < 300:
            return "Expected a successful 2xx response"
        if self.expected_status is not None and self.status != self.expected_status:
            return f"Expected HTTP {self.expected_status}"
        if self.expected_fields:
            try:
                body = json.loads(self.response_text)
            except ValueError:
                return "Expected a JSON response"
            for field, value in self.expected_fields.items():
                if (
                    not isinstance(body, dict)
                    or field not in body
                    or json.dumps(body[field], sort_keys=True) != json.dumps(value, sort_keys=True)
                ):
                    return f"Response mismatch for field {field}"
        return None

    @property
    def passed(self) -> bool:
        return self.mismatch is None

    @property
    def reproduced(self) -> bool:
        return self.status >= 500

    @property
    def verdict(self) -> str:
        return "REPRODUCED" if self.reproduced else ("PASSING" if self.passed else "MISMATCH")

    def as_json(self) -> dict[str, Any]:
        return {
            "crash_id": self.crash_id,
            "verdict": self.verdict,
            "mismatch": self.mismatch,
            "method": self.request.method,
            "url": self.request.url,
            "captured_status": self.captured_status,
            "status": self.status,
            "duration_ms": self.duration_ms,
            "substitutions": self.substitutions,
            "replayed_at": self.replayed_at,
            "response": self.response_text[:2000],
        }


def replay(
    snapshot: CrashSnapshot,
    target: str,
    *,
    timeout: float = 10.0,
    expected_status: int | None = None,
    expected_fields: dict[str, Any] | None = None,
) -> ReplayOutcome:
    validate_destination(target, snapshot.request.path)
    request = build_replay_request(snapshot, target)
    kwargs: dict[str, Any] = {"headers": request.headers}
    if request.has_json_body:
        kwargs["content"] = json.dumps(request.json_body, ensure_ascii=False).encode()
        kwargs["headers"] = {**request.headers, "content-type": "application/json"}
    elif request.text_body is not None:
        kwargs["content"] = request.text_body.encode()
    started = time.perf_counter()
    try:
        response = httpx.request(
            request.method, request.url, timeout=timeout, follow_redirects=False, trust_env=False, **kwargs
        )
    except (httpx.HTTPError, httpx.InvalidURL) as err:
        raise TargetUnreachableError(f"{target}: {err}") from err
    duration_ms = int((time.perf_counter() - started) * 1000)
    return ReplayOutcome(
        crash_id=snapshot.crash_id,
        request=request,
        captured_status=snapshot.response.status_code,
        status=response.status_code,
        duration_ms=duration_ms,
        response_text=response.text,
        substitutions=dict(count_substitutions(snapshot)),
        replayed_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
        target=target,
        expected_status=expected_status,
        expected_fields=expected_fields,
    )


def request_diff(snapshot: CrashSnapshot, outcome: ReplayOutcome) -> str:
    """Unified diff of the captured (scrubbed) body against what was actually replayed."""
    captured = json.dumps(snapshot.request.body, indent=2, ensure_ascii=False, sort_keys=True)
    sent = json.dumps(
        outcome.request.json_body if outcome.request.has_json_body else outcome.request.text_body,
        indent=2,
        ensure_ascii=False,
        sort_keys=True,
    )
    lines = difflib.unified_diff(
        captured.splitlines(), sent.splitlines(), "captured (scrubbed)", "replayed", n=1, lineterm=""
    )
    return "\n".join(lines)
