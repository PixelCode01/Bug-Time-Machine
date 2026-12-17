from __future__ import annotations

import hashlib
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime

from shared.constants import CRASH_ID_RE
from shared.models import Frame


def utc_now_iso(now: datetime | None = None) -> str:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def new_crash_id(now: datetime | None = None) -> str:
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    return f"crs_{moment:%Y%m%dT%H%M%SZ}_{secrets.token_hex(4)}"


def is_crash_id(value: str) -> bool:
    return CRASH_ID_RE.fullmatch(value) is not None


def innermost_app_frame(frames: Sequence[Frame]) -> Frame | None:
    for frame in reversed(frames):
        if frame.in_app:
            return frame
    return frames[-1] if frames else None


def fingerprint(exc_type: str, frames: Sequence[Frame]) -> str:
    frame = innermost_app_frame(frames)
    file, function = (frame.file, frame.function) if frame else ("?", "?")
    return hashlib.sha256(f"{exc_type}|{file}:{function}".encode()).hexdigest()[:16]
