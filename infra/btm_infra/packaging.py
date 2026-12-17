"""Lambda asset staging shared by the CDK stack and scripts/build_lambdas.py.

Each function's asset is a directory holding its own package plus ``shared/``.
``scripts/build_lambdas.py`` adds the pip dependencies (arm64 wheels) and drops
a marker; without the marker the stack stages source only, which synthesizes
offline but is not deployable.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LAMBDAS_DIR = REPO_ROOT / "lambdas"
BUILD_DIR = REPO_ROOT / "build" / "lambdas"
SOURCE_ONLY_DIR = REPO_ROOT / "build" / "lambdas-src"
DEPS_MARKER = ".btm-deps-installed"

FUNCTIONS: dict[str, str] = {
    "ingest": "requirements-core.txt",
    "verify_pii": "requirements-core.txt",
    "diagnose_agent": "requirements-agent.txt",
    "sync_postmortem": "requirements-core.txt",
}

_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "capture.py")


def stage_sources(name: str, destination: Path) -> Path:
    """Copy one Lambda package and ``shared/`` into ``destination/<name>``."""
    target = destination / name
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    shutil.copytree(LAMBDAS_DIR / name, target / name, ignore=_IGNORE)
    shutil.copytree(REPO_ROOT / "shared", target / "shared", ignore=_IGNORE)
    return target


def asset_dir(name: str) -> tuple[Path, bool]:
    """Return the asset directory for ``name`` and whether dependencies are bundled."""
    built = BUILD_DIR / name
    if os.environ.get("BTM_SOURCE_ONLY_ASSETS") != "1" and (built / DEPS_MARKER).exists():
        return built, True
    return stage_sources(name, SOURCE_ONLY_DIR), False
