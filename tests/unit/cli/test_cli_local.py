from __future__ import annotations

import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from btm_cli import local
from btm_cli import main as cli

runner = CliRunner()


@pytest.fixture(autouse=True)
def no_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BTM_CONFIG_PATH", str(tmp_path / "config.toml"))
    monkeypatch.delenv("BTM_API_URL", raising=False)
    monkeypatch.delenv("BTM_API_TOKEN", raising=False)
    monkeypatch.setattr(cli, "git_head", lambda: "a1b2c3d")


def test_compose_env_offline_and_live(monkeypatch: pytest.MonkeyPatch) -> None:
    env, mode = local.compose_env("a1b2c3d")
    assert env["BTM_API_URL"] == ""
    assert mode.startswith("offline")
    assert env["BTM_GIT_SHA"] == "a1b2c3d"
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.ap-southeast-2.amazonaws.com")
    monkeypatch.setenv("BTM_API_TOKEN", "tok-secret")
    env, mode = local.compose_env(None)
    assert env["BTM_API_TOKEN"] == "tok-secret"
    assert "tok-secret" not in mode
    assert env["BTM_GIT_SHA"] == "unknown"


def test_up_runs_compose_and_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def compose(args: list[str], env: dict[str, str]) -> int:
        calls.append((args, env))
        return 0

    monkeypatch.setattr(local, "compose", compose)
    monkeypatch.setattr(local, "wait_healthy", lambda target, timeout_s=60.0: "a1b2c3d")
    result = runner.invoke(cli.app, ["up"])
    assert result.exit_code == 0, result.output
    assert calls[0][0] == ["up", "-d", "--build"]
    assert calls[0][1]["BTM_GIT_SHA"] == "a1b2c3d"
    assert "healthy" in result.output


def test_up_reports_unhealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local, "compose", lambda args, env: 0)
    monkeypatch.setattr(local, "wait_healthy", lambda target, timeout_s=60.0: None)
    assert runner.invoke(cli.app, ["up", "--no-build"]).exit_code == 7
    monkeypatch.setattr(local, "compose", lambda args, env: 1)
    assert runner.invoke(cli.app, ["up"]).exit_code == 7


def test_dashboard_url_carries_token_in_fragment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert local.dashboard_url(8787) == "http://localhost:8787/"
    monkeypatch.setenv("BTM_API_URL", "https://abc.execute-api.ap-southeast-2.amazonaws.com")
    monkeypatch.setenv("BTM_API_TOKEN", "tok/secret")
    url = local.dashboard_url(8787)
    query, fragment = url.split("#", 1)
    assert "api=https%3A%2F%2Fabc.execute-api.ap-southeast-2.amazonaws.com" in query
    assert "tok" not in query
    assert fragment == "token=tok%2Fsecret"


def test_dashboard_server_serves_static_files() -> None:
    server = local.serve_dashboard(0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html", timeout=5) as response:
            body: Any = response.read().decode()
        assert "Bug Time Machine" in body
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_port_matches_the_stack_cors_origins() -> None:
    from btm_cli import local
    from btm_infra.stack import DEFAULT_DASHBOARD_ORIGINS

    assert f"http://localhost:{local.DASHBOARD_PORT}" in DEFAULT_DASHBOARD_ORIGINS
    assert f"http://127.0.0.1:{local.DASHBOARD_PORT}" in DEFAULT_DASHBOARD_ORIGINS


def test_dashboard_busy_port_is_a_clean_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from btm_cli import local
    from btm_cli import main as cli

    def busy(port: int) -> Any:
        raise OSError(98, "Address already in use")

    monkeypatch.setattr(local, "serve_dashboard", busy)
    result = CliRunner().invoke(cli.app, ["dashboard", "--no-open"])
    assert result.exit_code == 2
    assert "port 8787 is busy" in result.output
