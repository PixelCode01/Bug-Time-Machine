from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from shared.constants import DEFAULT_REPLAY_TARGET, REGION


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    api_url: str
    api_token: str
    replay_target: str
    # The deployment region: BTM_REGION, else the one saved by `btm configure`, else the default.
    region: str = REGION


def config_path() -> Path:
    override = os.environ.get("BTM_CONFIG_PATH")
    if override:
        return Path(override).expanduser()
    return Path("~/.config/btm/config.toml").expanduser()


def _read_file() -> dict[str, str]:
    path = config_path()
    if not path.exists():
        return {}
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    section = data.get("default", {})
    return {k: str(v) for k, v in section.items() if isinstance(v, str)}


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def region_of(api_url: str) -> str:
    """The region an API Gateway URL lives in; the default region for anything else (e.g. localhost)."""
    match = re.search(r"\.execute-api\.([a-z0-9-]+)\.amazonaws\.com", api_url)
    return match.group(1) if match else REGION


def save(api_url: str, api_token: str, replay_target: str) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "[default]\n"
        f"api_url = {_quote(api_url.rstrip('/'))}\n"
        f"api_token = {_quote(api_token)}\n"
        f"region = {_quote(region_of(api_url))}\n"
        f"replay_target = {_quote(replay_target)}\n"
    )
    # Create with 0600 from the start so the token is never world-readable.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)
    path.chmod(0o600)
    return path


def resolve_replay_target(flag: str | None) -> str:
    return flag or os.environ.get("BTM_REPLAY_TARGET") or _read_file().get("replay_target") or DEFAULT_REPLAY_TARGET


def load(api_url: str | None = None, api_token: str | None = None) -> Config:
    stored = _read_file()
    url = api_url or os.environ.get("BTM_API_URL") or stored.get("api_url")
    token = api_token or os.environ.get("BTM_API_TOKEN") or stored.get("api_token")
    if not url or not token:
        raise ConfigError("no API URL/token configured: run `btm configure --api-url <url>`")
    region = os.environ.get("BTM_REGION") or stored.get("region") or REGION
    return Config(url.rstrip("/"), token, resolve_replay_target(None), region)


def mask(token: str) -> str:
    return token[:4] + "…" + token[-2:] if len(token) > 8 else "****"
