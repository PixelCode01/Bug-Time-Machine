"""Search-and-replace fix edits: validated against captured source, then rendered as a diff."""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence

from shared.models import FixEdit, Frame

MAX_EDIT_CHARS = 600
MAX_ADDED_LINES = 4

# Capabilities a crash fix never needs. An edit may keep one that is already in
# ``old``, but it must not introduce one: that blocks a prompt-injected request
# body from turning a "fix" into code execution, I/O or exfiltration.
UNSAFE_CONSTRUCTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("import", re.compile(r"\bimport\b|__import__")),
    ("dynamic code", re.compile(r"\b(?:eval|exec|compile)\s*\(")),
    ("process", re.compile(r"\bsubprocess\b|\bos\.(?:system|popen|exec\w*|spawn\w*|fork)\b|\bpty\b")),
    ("file access", re.compile(r"\bopen\s*\(|\bPath\s*\(|\bshutil\b|\bos\.(?:remove|unlink|rmdir|rename)\b")),
    ("network", re.compile(r"\b(?:socket|urllib|requests|httpx|aiohttp|http\.client|ftplib|smtplib)\b")),
    ("deserialization", re.compile(r"\b(?:pickle|marshal|shelve|yaml\.load)\b")),
    ("reflection", re.compile(r"\b(?:getattr|setattr|delattr|globals|locals|vars)\s*\(|__\w+__|\bbuiltins\b")),
    ("environment", re.compile(r"\bos\.(?:environ|getenv|putenv)\b")),
)


def unsafe_construct(edit: FixEdit) -> str | None:
    """Name of the first capability ``new`` introduces that ``old`` did not have."""
    for name, pattern in UNSAFE_CONSTRUCTS:
        if pattern.search(edit.new) and not pattern.search(edit.old):
            return name
    return None


class EditNotApplicableError(Exception):
    pass


def frame_window(frame: Frame) -> str:
    return "\n".join([*frame.context_before, frame.code, *frame.context_after])


def _windows_for(file: str, frames: Sequence[Frame]) -> list[str]:
    """Windows of the in-app frames in ``file``, innermost first."""
    return [frame_window(f) for f in reversed(frames) if f.in_app and f.file == file]


def matching_window(edit: FixEdit, frames: Sequence[Frame]) -> str | None:
    for window in _windows_for(edit.file, frames):
        if window.count(edit.old) == 1:
            return window
    return None


def validate_edit(edit: FixEdit, frames: Sequence[Frame]) -> str | None:
    windows = _windows_for(edit.file, frames)
    if not windows:
        return "file not an in-app frame"
    if edit.old == edit.new:
        return "no-op"
    if len(edit.new) > MAX_EDIT_CHARS:
        return "too long"
    if edit.new.count("\n") - edit.old.count("\n") > MAX_ADDED_LINES:
        return "too many added lines"
    unsafe = unsafe_construct(edit)
    if unsafe is not None:
        return f"unsafe: introduces {unsafe}"
    if matching_window(edit, frames) is not None:
        return None
    if any(edit.old in window for window in windows):
        return "old ambiguous"
    return "old not found"


def apply_edit(text: str, edit: FixEdit) -> str:
    if text.count(edit.old) != 1:
        raise EditNotApplicableError(f"expected exactly one match in {edit.file}")
    return text.replace(edit.old, edit.new, 1)


_HUNK_RE = re.compile(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@")


def render_diff(before: str, after: str, path: str, first_line: int = 1) -> str:
    """Unified diff; ``first_line`` is the file line number of ``before``'s first line, so a
    diff of a captured source window carries the real line numbers of the file."""
    lines = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        n=2,
    )
    offset = first_line - 1
    out: list[str] = []
    for line in lines:
        if offset and (match := _HUNK_RE.match(line)):
            old_start, old_len, new_start, new_len = match.groups()
            line = (
                f"@@ -{int(old_start) + offset}{old_len or ''} +{int(new_start) + offset}{new_len or ''} @@"
                + line[match.end() :]
            )
        out.append(line if line.endswith("\n") else line + "\n")
    return "".join(out)


def _matching_frame(edit: FixEdit, frames: Sequence[Frame]) -> Frame | None:
    for frame in reversed(frames):
        if frame.in_app and frame.file == edit.file and frame_window(frame).count(edit.old) == 1:
            return frame
    return None


def render_edits(edits: Sequence[FixEdit], frames: Sequence[Frame]) -> str:
    patches: list[str] = []
    for edit in edits:
        frame = _matching_frame(edit, frames)
        if frame is None:
            continue
        window = frame_window(frame)
        first_line = max(1, frame.line - len(frame.context_before))
        patches.append(render_diff(window, apply_edit(window, edit), edit.file, first_line))
    return "".join(patches)
