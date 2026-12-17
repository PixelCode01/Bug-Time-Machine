"""Local conveniences: run the demo service and serve the dashboard without remembering flags."""

from __future__ import annotations

import functools
import os
import subprocess
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import httpx

from btm_cli import config as cfg

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = REPO_ROOT / "services" / "demo_app" / "docker-compose.yml"
DASHBOARD_DIR = REPO_ROOT / "dashboard"
# Must match DEFAULT_DASHBOARD_ORIGINS in infra/btm_infra/stack.py (CORS).
DASHBOARD_PORT = 8787


def compose_env(git_sha: str | None) -> tuple[dict[str, str], str]:
    """Environment for docker compose, and the capture mode it implies."""
    env = dict(os.environ)
    env.update(BTM_UID=str(os.getuid()), BTM_GID=str(os.getgid()), BTM_GIT_SHA=git_sha or "unknown")
    try:
        conf = cfg.load()
    except cfg.ConfigError:
        env.update(BTM_API_URL="", BTM_API_TOKEN="")
        return env, "offline (bundles → .btm/crashes)"
    env.update(BTM_API_URL=conf.api_url, BTM_API_TOKEN=conf.api_token)
    return env, f"live → {conf.api_url} (spools to .btm/crashes if unreachable)"


def compose(args: list[str], env: dict[str, str]) -> int:
    command = ["docker", "compose", "-f", str(COMPOSE_FILE), *args]
    return subprocess.run(command, cwd=REPO_ROOT, env=env, check=False).returncode


def wait_healthy(target: str, timeout_s: float = 60.0) -> str | None:
    """The container's git sha once /healthz answers, or None on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{target.rstrip('/')}/healthz", timeout=2.0)
            if response.status_code == 200:
                return str(response.json().get("git_sha", "unknown"))
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    return None


def dashboard_url(port: int) -> str:
    """Local dashboard URL, pre-connected when btm is configured.

    The token travels in the URL fragment, which browsers never send to a server;
    the page stores it and strips it from the address bar.
    """
    url = f"http://localhost:{port}/"
    try:
        conf = cfg.load()
    except cfg.ConfigError:
        return url
    return f"{url}?api={quote(conf.api_url, safe='')}#token={quote(conf.api_token, safe='')}"


def serve_dashboard(port: int) -> ThreadingHTTPServer:
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(DASHBOARD_DIR))
    return ThreadingHTTPServer(("127.0.0.1", port), handler)
