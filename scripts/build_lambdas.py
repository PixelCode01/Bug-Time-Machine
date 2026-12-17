#!/usr/bin/env python3
"""Bundle each Lambda with its arm64 / Python 3.12 dependencies into build/lambdas/<name>.

Run before `cdk deploy`. Uses uv when available, otherwise pip, and only
downloads binary wheels for manylinux2014_aarch64, so no Docker is needed.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_bundles import check_bundle

from btm_infra.packaging import (
    BUILD_DIR,
    DEPS_MARKER,
    FUNCTIONS,
    LAMBDAS_DIR,
    stage_sources,
)

PLATFORM_ARGS_PIP = [
    "--platform",
    "manylinux2014_aarch64",
    "--implementation",
    "cp",
    "--python-version",
    "3.12",
    "--only-binary=:all:",
]


def install(requirements: Path, target: Path) -> None:
    uv = shutil.which("uv")
    if uv:
        command = [
            uv,
            "pip",
            "install",
            "--quiet",
            "--target",
            str(target),
            "--python-platform",
            "aarch64-manylinux2014",
            "--python-version",
            "3.12",
            "--only-binary",
            ":all:",
            "-r",
            str(requirements),
        ]
    else:
        command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--target",
            str(target),
            *PLATFORM_ARGS_PIP,
            "-r",
            str(requirements),
        ]
    subprocess.run(command, check=True)


def main() -> int:
    for name, requirements in FUNCTIONS.items():
        target = stage_sources(name, BUILD_DIR)
        print(f"bundling {name} ...", flush=True)
        install(LAMBDAS_DIR / requirements, target)
        problems = check_bundle(target, name)
        if problems:
            # No deps marker: CDK keeps treating this bundle as unbuilt and warns at synth.
            print(f"  ✗ {name} bundle is not deployable:")
            for problem in problems:
                print(f"    - {problem}")
            return 1
        (target / DEPS_MARKER).write_text("ok\n", encoding="utf-8")
        size_mb = sum(p.stat().st_size for p in target.rglob("*") if p.is_file()) / 1_048_576
        print(f"  {target.relative_to(BUILD_DIR.parents[1])}  {size_mb:.1f} MiB · aarch64 · imports resolve")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
