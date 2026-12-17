#!/usr/bin/env python3
"""Check built Lambda bundles before `cdk deploy`, without importing anything from them.

    python scripts/check_bundles.py            # checks every build/lambdas/<name>

A bundle passes when:
* it fits Lambda's 250 MB unzipped limit (with headroom),
* every native extension (.so) is an aarch64 ELF, since the functions run on arm64,
* every top-level module our code imports resolves to a package, module or extension in it.

Problems found here would otherwise surface only at cold start as Runtime.ImportModuleError.
"""

from __future__ import annotations

import ast
import struct
import sys
from pathlib import Path

LAMBDA_UNZIPPED_LIMIT_MB = 250
SIZE_BUDGET_MB = 200  # headroom below the hard limit
EM_AARCH64 = 183

# Imported lazily or by name at runtime, so an AST scan of our code cannot see them.
RUNTIME_IMPORTS = {
    "ingest": {"aws_xray_sdk"},
    "verify_pii": {"aws_xray_sdk"},
    "sync_postmortem": {"aws_xray_sdk"},
    "diagnose_agent": {"aws_xray_sdk", "strands", "opentelemetry"},
}


# Data files the code opens at runtime: the test-crash scenarios replayed by POST /demo/trigger/{id}.
REQUIRED_FILES = {
    "ingest": [
        f"ingest/fixtures/{scenario}.json"
        for scenario in ("checkout-gst-decimal", "payment-webhook-unsigned-ping", "refund-rupee-string", "pii-canary")
    ],
}


def elf_machine(path: Path) -> int | None:
    with path.open("rb") as handle:
        header = handle.read(20)
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return None
    endian = "<" if header[5] == 1 else ">"
    return int(struct.unpack(f"{endian}H", header[18:20])[0])


def our_imports(bundle: Path, package: str) -> set[str]:
    names: set[str] = set()
    for source in [*(bundle / package).rglob("*.py"), *(bundle / "shared").rglob("*.py")]:
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names.add(node.module.split(".")[0])
    return names - set(sys.stdlib_module_names) - {"__future__"}


def resolves(bundle: Path, name: str) -> bool:
    return (
        (bundle / name).is_dir()
        or (bundle / f"{name}.py").is_file()
        or any(bundle.glob(f"{name}.*.so"))
        or any(bundle.glob(f"{name}.so"))
    )


def check_bundle(bundle: Path, package: str) -> list[str]:
    problems: list[str] = []
    size_mb = sum(p.stat().st_size for p in bundle.rglob("*") if p.is_file()) / 1_048_576
    if size_mb > SIZE_BUDGET_MB:
        problems.append(
            f"{size_mb:.0f} MiB unzipped (budget {SIZE_BUDGET_MB}, Lambda limit {LAMBDA_UNZIPPED_LIMIT_MB})"
        )
    for library in bundle.rglob("*.so*"):
        if library.is_file() and (machine := elf_machine(library)) is not None and machine != EM_AARCH64:
            problems.append(f"{library.relative_to(bundle)} is not aarch64 (ELF machine {machine})")
    problems.extend(
        f"missing data file {name}" for name in REQUIRED_FILES.get(package, []) if not (bundle / name).is_file()
    )
    wanted = our_imports(bundle, package) | RUNTIME_IMPORTS.get(package, set())
    problems.extend(
        f"import {name!r} does not resolve in the bundle" for name in sorted(wanted) if not resolves(bundle, name)
    )
    return problems


def main(argv: list[str] | None = None) -> int:
    root = Path(argv[0]) if argv else Path(__file__).resolve().parents[1] / "build" / "lambdas"
    bundles = sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    if not bundles:
        print(f"no bundles in {root}; run scripts/build_lambdas.py first")
        return 1
    failed = False
    for bundle in bundles:
        problems = check_bundle(bundle, bundle.name)
        status = "ok" if not problems else "FAIL"
        print(f"{bundle.name:16} {status}")
        for problem in problems:
            print(f"  - {problem}")
        failed |= bool(problems)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
