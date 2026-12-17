"""`btm fix`: apply the diagnosis's search-and-replace edits to a local checkout, with consent."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from shared.edits import MAX_EDIT_CHARS, apply_edit, render_diff, unsafe_construct
from shared.models import FixEdit

SKIP_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "build", "cdk.out", "__pycache__", ".btm", ".pytest_cache", ".mypy_cache"}
)


class FixNotApplicableError(Exception):
    pass


@dataclass(frozen=True)
class PlannedEdit:
    path: Path
    before: str
    after: str
    diff: str


def find_git_root(start: Path) -> Path | None:
    for directory in (start.resolve(), *start.resolve().parents):
        if (directory / ".git").exists():
            return directory
    return None


def _tracked_files(repo: Path) -> list[Path] | None:
    """Files git tracks under ``repo``, or None when ``repo`` is not a git checkout."""
    root = find_git_root(repo)
    if root is None:
        return None
    try:
        result = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return [Path(p) for p in result.stdout.decode().split("\0") if p]


def _walk(repo: Path) -> list[Path]:
    found: list[Path] = []
    for directory, dirnames, filenames in os.walk(repo):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        base = Path(directory).relative_to(repo)
        found.extend(base / name for name in filenames)
    return found


def locate(repo: Path, file: str) -> Path:
    """The single file in ``repo`` whose path is ``file`` or ends with ``/file``."""
    files = _tracked_files(repo)
    candidates = [
        p
        for p in (files if files is not None else _walk(repo))
        if p.as_posix() == file or p.as_posix().endswith(f"/{file}")
    ]
    if not candidates:
        raise FixNotApplicableError(f"no file in {repo} matches {file}")
    if len(candidates) > 1:
        names = ", ".join(sorted(c.as_posix() for c in candidates))
        raise FixNotApplicableError(f"{file} is ambiguous: {names}")
    return repo / candidates[0]


def plan_edits(repo: Path, edits: list[FixEdit]) -> list[PlannedEdit]:
    if not edits:
        raise FixNotApplicableError("the diagnosis has no applicable edits")
    current: dict[Path, str] = {}
    originals: dict[Path, str] = {}
    for edit in edits:
        # Re-checked here: the CLI does not trust the API to have validated the edit.
        unsafe = unsafe_construct(edit)
        if unsafe is not None:
            raise FixNotApplicableError(f"{edit.file}: refused, the edit introduces {unsafe}")
        if len(edit.new) > MAX_EDIT_CHARS:
            raise FixNotApplicableError(f"{edit.file}: refused, the edit is too long")
        path = locate(repo, edit.file)
        text = current.get(path)
        if text is None:
            text = path.read_text(encoding="utf-8")
            originals[path] = text
        if text.count(edit.old) != 1:
            raise FixNotApplicableError(
                f"{edit.file}: the line to replace no longer appears exactly once (repo changed since the crash?)"
            )
        current[path] = apply_edit(text, edit)
    return [
        PlannedEdit(
            path, originals[path], after, render_diff(originals[path], after, path.relative_to(repo).as_posix())
        )
        for path, after in current.items()
    ]


def write(planned: list[PlannedEdit]) -> None:
    for item in planned:
        item.path.write_text(item.after, encoding="utf-8")
