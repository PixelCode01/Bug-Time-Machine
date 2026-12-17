"""ASGI middleware that captures unhandled exceptions as scrubbed crash reports.

Pure ASGI rather than ``BaseHTTPMiddleware`` so the request body can be teed
while the app reads it; by the time an exception handler runs it is gone.

Integration is two lines:

    from shared.capture import BtmCaptureMiddleware
    app.add_middleware(BtmCaptureMiddleware, **BtmCaptureMiddleware.settings_from_env())
"""

from __future__ import annotations

import asyncio
import json
import linecache
import logging
import os
import platform
import random
import time
import traceback
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
from pydantic import JsonValue

from shared.constants import (
    HEADER_CRASH_ID,
    HEADER_REPLAY,
    HEADER_TOKEN,
    MAX_CONTEXT_LINE_CHARS,
    MAX_CONTEXT_LINES,
    MAX_FRAMES,
    SCHEMA_VERSION,
    SCRUBBER_VERSION,
)
from shared.ids import fingerprint, is_crash_id, new_crash_id, utc_now_iso
from shared.models import CrashReport, CrashSnapshot
from shared.scrubber import scrub_report

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

logger = logging.getLogger("btm.capture")

MAX_BODY_BYTES = 65_536
API_BREAKER_S = 30.0
# API Gateway answers 503 when the account's Lambda concurrency is exhausted (seen live: 15 of a
# 25-crash burst on a limit-10 account). One jittered retry spreads a storm; the rest is spooled
# for `btm flush`.
THROTTLED_STATUSES = frozenset({429, 502, 503, 504})
RETRY_DELAY_S = (0.3, 1.2)
# Crashes spooled while the API was busy are re-sent in the background on this schedule (about 7 minutes in
# all). Seen live: 4 bursts of 25 crashes on a concurrency-10 account left 85 spooled until a manual flush.
# Only crashes this process spooled are re-sent; anything else in the folder is left for `btm flush`.
REDELIVER_DELAYS_S = (5.0, 10.0, 20.0, 30.0, 60.0, 60.0, 120.0, 120.0)
SERVICE_VERSION = "0.1.0"


def _relative_frame(filename: str, app_root: Path, in_app_packages: frozenset[str]) -> tuple[str, bool]:
    if "/site-packages/" in filename:
        return "<lib>/" + filename.split("/site-packages/", 1)[1], False
    try:
        relative = Path(filename).resolve().relative_to(app_root)
    except ValueError:
        return "<lib>/" + Path(filename).name, False
    in_app = bool(relative.parts) and relative.parts[0] in in_app_packages
    return relative.as_posix(), in_app


def _context(filename: str, line: int) -> tuple[list[str], list[str]]:
    def grab(numbers: range) -> list[str]:
        lines = [linecache.getline(filename, n).rstrip("\n") for n in numbers if n >= 1]
        return [text[:MAX_CONTEXT_LINE_CHARS] for text in lines]

    before = grab(range(line - MAX_CONTEXT_LINES, line))
    after = grab(range(line + 1, line + 1 + MAX_CONTEXT_LINES))
    while after and after[-1] == "":
        after.pop()
    return before, after


def _exception_type(exc: BaseException) -> str:
    cls = type(exc)
    if cls.__module__ == "builtins":
        return cls.__qualname__
    return f"{cls.__module__}.{cls.__qualname__}"


def _parse_body(raw: bytes, content_type: str) -> tuple[JsonValue, str]:
    if not raw:
        return None, "none"
    text = raw.decode("utf-8", errors="replace")
    if "application/x-www-form-urlencoded" in content_type.lower():
        # Parsed so the key rules (name, email, phone, ...) see each field.
        fields = parse_qs(text, keep_blank_values=True)
        form: dict[str, JsonValue] = {k: v[0] if len(v) == 1 else list(v) for k, v in fields.items()}
        return form, "form"
    if "json" in content_type:
        try:
            parsed: JsonValue = json.loads(text)
        except json.JSONDecodeError:
            return text, "text"
        return parsed, "json"
    return text, "text"


def build_report(
    scope: Scope,
    body: bytes,
    exc: BaseException,
    *,
    service_name: str,
    git_sha: str,
    app_root: Path,
    in_app_packages: frozenset[str] = frozenset({"demo_app"}),
) -> dict[str, JsonValue]:
    """Raw, unscrubbed report. Never send this anywhere before ``scrub_report``."""
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    parsed_query = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
    query: dict[str, JsonValue] = {k: v[0] if len(v) == 1 else list(v) for k, v in parsed_query.items()}
    route = scope.get("route")
    route_template = getattr(route, "path", None) or scope.get("path", "/")
    parsed_body, encoding = _parse_body(body, headers.get("content-type", ""))
    client = scope.get("client") or ("unknown", 0)

    frames: list[JsonValue] = []
    for summary in traceback.extract_tb(exc.__traceback__)[-MAX_FRAMES:]:
        file, in_app = _relative_frame(summary.filename, app_root, in_app_packages)
        line = summary.lineno or 0
        before, after = _context(summary.filename, line) if in_app else ([], [])
        # Keep indentation for app frames so suggested edits match the file byte for byte.
        source = linecache.getline(summary.filename, line).rstrip("\n") if in_app else ""
        frames.append(
            {
                "file": file,
                "line": line,
                "function": summary.name,
                "code": (source or summary.line or "")[:MAX_CONTEXT_LINE_CHARS],
                "in_app": in_app,
                "context_before": list(before),
                "context_after": list(after),
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "captured_at": utc_now_iso(),
        "service": {
            "name": service_name,
            "version": SERVICE_VERSION,
            "git_sha": git_sha,
            "environment": "local-docker" if Path("/.dockerenv").exists() else "local",
            "python_version": platform.python_version(),
        },
        "request": {
            "method": scope.get("method", "GET"),
            "path": scope.get("path", "/"),
            "route_template": route_template,
            "query": query,
            "headers": dict(headers),
            "body": parsed_body,
            "body_encoding": encoding,
            "client_ip": str(client[0]),
        },
        "response": {"status_code": 500},
        "exception": {
            "type": _exception_type(exc),
            "message": str(exc),
            "traceback_text": "".join(traceback.format_exception(exc)),
            "frames": frames,
        },
        "scrub": {"scrubber_version": SCRUBBER_VERSION, "redaction_count": 0, "redactions": []},
    }


def write_local_bundle(report: CrashReport, directory: Path) -> str:
    """Offline mode: store the scrubbed snapshot on disk the way ingest would in S3."""
    crash_id = new_crash_id()
    snapshot = CrashSnapshot(
        **report.model_dump(),
        crash_id=crash_id,
        ingested_at=utc_now_iso(),
        fingerprint=fingerprint(report.exception.type, report.exception.frames),
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{crash_id}.json").write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
    return crash_id


def prune_expired(directory: Path, ttl_days: float, now: float | None = None) -> int:
    """Delete local bundles older than ``ttl_days`` (0 disables), matching the S3 7-day expiry.

    Only files named like a crash id (``crs_…json``) are considered; nothing else is touched.
    """
    if ttl_days <= 0 or not directory.is_dir():
        return 0
    cutoff = (now if now is not None else time.time()) - ttl_days * 86_400
    removed = 0
    for path in directory.glob("crs_*.json"):
        if not is_crash_id(path.stem):
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


class BtmCaptureMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        api_url: str = "",
        api_token: str = "",
        service_name: str = "checkout-orders",
        git_sha: str = "unknown",
        capture_dir: str = ".btm/crashes",
        app_root: str | None = None,
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        spool_ttl_days: float = 7.0,
        retry_delay_s: tuple[float, float] = RETRY_DELAY_S,
        redeliver_delays_s: tuple[float, ...] | None = None,
    ) -> None:
        self.app = app
        self.api_url = api_url.rstrip("/")
        self.api_token = api_token
        self.service_name = service_name
        self.git_sha = git_sha
        self.capture_dir = Path(capture_dir)
        self.app_root = Path(app_root or os.getcwd()).resolve()
        self.timeout_s = timeout_s
        self.transport = transport
        self.spool_ttl_days = spool_ttl_days
        self.retry_delay_s = retry_delay_s
        self.redeliver_delays_s = REDELIVER_DELAYS_S if redeliver_delays_s is None else redeliver_delays_s
        self._pending: dict[str, CrashReport] = {}
        self._redeliver_task: asyncio.Task[None] | None = None
        # While the API is unreachable, spool straight to disk instead of making
        # every crashing request in a storm wait for the timeout again.
        self._api_down_until = 0.0

    @staticmethod
    def settings_from_env() -> dict[str, Any]:
        return {
            "api_url": os.environ.get("BTM_API_URL", ""),
            "api_token": os.environ.get("BTM_API_TOKEN", ""),
            "service_name": os.environ.get("BTM_SERVICE_NAME", "checkout-orders"),
            "git_sha": os.environ.get("BTM_GIT_SHA", "unknown"),
            "capture_dir": os.environ.get("BTM_CAPTURE_DIR", ".btm/crashes"),
            "spool_ttl_days": float(os.environ.get("BTM_SPOOL_TTL_DAYS", "7") or 0),
            # Only crashing requests wait on this. 10 s covers a cold ingest Lambda in a far region
            # (seen live: India → Sydney took over 3 s); the breaker still protects a crash storm.
            "timeout_s": float(os.environ.get("BTM_CAPTURE_TIMEOUT_S", "10") or 10),
        }

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        size = 0
        started = False

        async def tee_receive() -> Message:
            nonlocal size
            message = await receive()
            if message["type"] == "http.request" and size < MAX_BODY_BYTES:
                chunk = message.get("body", b"")[: MAX_BODY_BYTES - size]
                chunks.append(chunk)
                size += len(chunk)
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, tee_receive, tracking_send)
        except Exception as exc:
            if started:
                raise
            crash_id = None
            if not self._is_replay(scope):
                crash_id = await self._capture(scope, b"".join(chunks), exc)
            await self._send_500(send, crash_id)

    @staticmethod
    def _is_replay(scope: Scope) -> bool:
        return any(k.decode("latin-1").lower() == HEADER_REPLAY and v == b"1" for k, v in scope.get("headers", []))

    async def _capture(self, scope: Scope, body: bytes, exc: BaseException) -> str | None:
        try:
            raw = build_report(
                scope,
                body,
                exc,
                service_name=self.service_name,
                git_sha=self.git_sha,
                app_root=self.app_root,
            )
            report = CrashReport.model_validate(scrub_report(raw))
        except Exception:
            logger.warning("btm_capture_failed")
            return None
        if not self.api_url:
            return self._to_disk(report)
        if time.monotonic() < self._api_down_until:
            return self._spool(report)
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                for attempt in range(2):
                    response = await client.post(
                        f"{self.api_url}/crashes",
                        content=report.model_dump_json(),
                        headers={"content-type": "application/json", HEADER_TOKEN: self.api_token},
                    )
                    if response.status_code not in THROTTLED_STATUSES or attempt:
                        break
                    await asyncio.sleep(random.uniform(*self.retry_delay_s))  # noqa: S311 - jitter, not crypto
            if response.status_code == 202:
                crash_id = response.json().get("crash_id")
                return crash_id if isinstance(crash_id, str) else None
            logger.warning("btm_capture_rejected status=%s", response.status_code)
        except httpx.HTTPError:
            logger.warning("btm_capture_unreachable")
            self._api_down_until = time.monotonic() + API_BREAKER_S
        return self._spool(report)

    def _spool(self, report: CrashReport) -> str | None:
        """The API did not take it: keep the (already scrubbed) bundle locally so the crash is not lost."""
        crash_id = self._to_disk(report)
        if crash_id:
            logger.warning("btm_capture_spooled crash_id=%s dir=%s", crash_id, self.capture_dir)
            self._pending[crash_id] = report
            if self._redeliver_task is None or self._redeliver_task.done():
                self._redeliver_task = asyncio.get_running_loop().create_task(self._redeliver())
        return crash_id

    async def _redeliver(self) -> None:
        """Re-send what this process spooled once the API has room again; delete each bundle once accepted."""
        for delay in self.redeliver_delays_s:
            await asyncio.sleep(delay)
            if time.monotonic() < self._api_down_until:
                continue
            for local_id, report in list(self._pending.items()):
                try:
                    async with httpx.AsyncClient(timeout=self.timeout_s, transport=self.transport) as client:
                        response = await client.post(
                            f"{self.api_url}/crashes",
                            content=report.model_dump_json(),
                            headers={"content-type": "application/json", HEADER_TOKEN: self.api_token},
                        )
                except httpx.HTTPError:
                    break  # still unreachable: try the rest next round
                if response.status_code in THROTTLED_STATUSES:
                    break
                del self._pending[local_id]
                if response.status_code == 202:
                    (self.capture_dir / f"{local_id}.json").unlink(missing_ok=True)
                    logger.warning(
                        "btm_capture_redelivered local_id=%s crash_id=%s", local_id, response.json().get("crash_id")
                    )
                else:  # refused for good: keep the bundle for a human (`btm flush --dry-run`)
                    logger.warning(
                        "btm_capture_redelivery_refused local_id=%s status=%s", local_id, response.status_code
                    )
            if not self._pending:
                return

    def _to_disk(self, report: CrashReport) -> str | None:
        try:
            crash_id = write_local_bundle(report, self.capture_dir)
            prune_expired(self.capture_dir, self.spool_ttl_days)
            return crash_id
        except OSError:
            logger.warning("btm_capture_write_failed")
            return None

    @staticmethod
    async def _send_500(send: Send, crash_id: str | None) -> None:
        body = json.dumps({"error": "internal_error", "crash_id": crash_id}).encode()
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
        if crash_id:
            headers.append((HEADER_CRASH_ID.encode(), crash_id.encode()))
        await send({"type": "http.response.start", "status": 500, "headers": headers})
        await send({"type": "http.response.body", "body": body})
