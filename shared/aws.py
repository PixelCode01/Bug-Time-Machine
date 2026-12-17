"""Lazily created, cached AWS clients pinned to the configured region (shared.constants.REGION)."""

from __future__ import annotations

import os
from functools import cache
from typing import Any

import boto3
from botocore.config import Config

from shared.constants import REGION

_CONFIG = Config(retries={"mode": "standard", "max_attempts": 3})


# Typed as Any: the stubs only accept literal service names, and callers pass them as str.
_boto3: Any = boto3


@cache
def client(service: str) -> Any:
    return _boto3.client(service, region_name=REGION, config=_CONFIG)


@cache
def table() -> Any:
    return _boto3.resource("dynamodb", region_name=REGION).Table(os.environ["BTM_TABLE_NAME"])


def reset() -> None:
    """Drop cached clients (tests start a fresh moto backend per test)."""
    client.cache_clear()
    table.cache_clear()


def error_code(err: Exception) -> str:
    response = getattr(err, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", ""))
    return ""
