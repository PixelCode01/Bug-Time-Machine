from __future__ import annotations

import struct
from pathlib import Path

import check_bundles


def elf(machine: int) -> bytes:
    header = bytearray(64)
    header[:4] = b"\x7fELF"
    header[4] = 2  # 64-bit
    header[5] = 1  # little endian
    header[18:20] = struct.pack("<H", machine)
    return bytes(header)


def make_bundle(root: Path, *, machine: int = check_bundles.EM_AARCH64, with_pydantic: bool = True) -> Path:
    bundle = root / "verify_pii"
    (bundle / "verify_pii").mkdir(parents=True)
    (bundle / "verify_pii" / "handler.py").write_text("import json\nfrom pydantic import BaseModel\n")
    (bundle / "shared").mkdir()
    (bundle / "shared" / "x.py").write_text("from shared import y\n")
    (bundle / "aws_xray_sdk").mkdir()
    if with_pydantic:
        (bundle / "pydantic").mkdir()
    (bundle / "pydantic_core").mkdir()
    (bundle / "pydantic_core" / "_pydantic_core.cpython-312-aarch64-linux-gnu.so").write_bytes(elf(machine))
    return bundle


def test_clean_bundle_passes(tmp_path: Path) -> None:
    assert check_bundles.check_bundle(make_bundle(tmp_path), "verify_pii") == []
    assert check_bundles.main([str(tmp_path)]) == 0


def test_x86_extension_is_caught(tmp_path: Path) -> None:
    problems = check_bundles.check_bundle(make_bundle(tmp_path, machine=62), "verify_pii")
    assert any("not aarch64 (ELF machine 62)" in p for p in problems)


def test_missing_dependency_is_caught(tmp_path: Path) -> None:
    problems = check_bundles.check_bundle(make_bundle(tmp_path, with_pydantic=False), "verify_pii")
    assert problems == ["import 'pydantic' does not resolve in the bundle"]
    assert check_bundles.main([str(tmp_path)]) == 1


def test_no_bundles_is_an_error(tmp_path: Path) -> None:
    assert check_bundles.main([str(tmp_path / "missing")]) == 1


def test_ingest_bundle_must_carry_every_scenario_fixture(tmp_path: Path) -> None:
    from shared.constants import ScenarioId

    assert {f.split("/")[-1].removesuffix(".json") for f in check_bundles.REQUIRED_FILES["ingest"]} == {
        s.value for s in ScenarioId
    }
    bundle = tmp_path / "ingest"
    (bundle / "ingest").mkdir(parents=True)
    (bundle / "ingest" / "handler.py").write_text("import json\n")
    (bundle / "aws_xray_sdk").mkdir()
    problems = check_bundles.check_bundle(bundle, "ingest")
    assert "missing data file ingest/fixtures/pii-canary.json" in problems
