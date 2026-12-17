"""`btm doctor`: check config, region, API auth, pipeline and agent health, replay target and container freshness."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from btm_cli import config as cfg
from btm_cli.client import ApiError, BtmClient
from shared.ids import is_crash_id


@dataclass(frozen=True)
class Check:
    name: str
    state: str  # "ok" | "warn" | "fail"
    detail: str
    hint: str = ""
    exit_code: int = 0


RECENT_WINDOW = 20
STUCK_AFTER = timedelta(minutes=5)


def _parse(stamp: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return moment if moment.tzinfo else None


def pipeline_checks(items: list[dict[str, Any]], now: datetime) -> list[Check]:
    """Health of the cloud pipeline, judged from the most recent crashes alone."""
    if not items:
        return [Check("pipeline", "ok", "no crashes yet; try `btm trigger checkout-gst-decimal`")]
    checks: list[Check] = []
    stuck = [
        i["crash_id"]
        for i in items
        if i.get("status") == "CAPTURED" and (created := _parse(i.get("created_at"))) and now - created > STUCK_AFTER
    ]
    if stuck:
        checks.append(
            Check(
                "pipeline",
                "warn",
                f"{len(stuck)} crash(es) stuck in CAPTURED for over 5 min, e.g. {stuck[0]}",
                "open Step Functions → btm-crash-pipeline and check the failed execution",
            )
        )
    else:
        checks.append(Check("pipeline", "ok", f"{len(items)} recent crash(es), none stuck"))

    sources = [i.get("diagnosis_source") for i in items if i.get("diagnosis_source")]
    if not sources:
        return checks
    latest = sources[0]
    agent_share = sources.count("AGENT") / len(sources)
    if latest == "AGENT":
        checks.append(Check("agent", "ok", f"latest diagnosis by the Bedrock agent ({agent_share:.0%} of recent)"))
    else:
        checks.append(
            Check(
                "agent",
                "warn",
                f"Bedrock isn't answering, so diagnoses come from rules ({agent_share:.0%} of recent by the agent)",
                "everything else works; `make aws-access` lists what AWS still has to grant, "
                "and `btm inspect <id>` shows the model's error",
            )
        )
    return checks


# Where `btm up` mounts the demo service's spool, whatever directory doctor runs from.
SPOOL_DIR = Path(__file__).resolve().parents[2] / ".btm" / "crashes"


def spool_check(spool: Path, now: datetime) -> Check:
    """Crashes the service could not upload (API down or throttled) wait here, invisible to AWS."""
    bundles = [p for p in spool.glob("crs_*.json") if is_crash_id(p.stem)] if spool.is_dir() else []
    if not bundles:
        return Check("spool", "ok", f"{spool}: nothing waiting to upload")
    oldest = min(p.stat().st_mtime for p in bundles)
    age = now - datetime.fromtimestamp(oldest, UTC)
    hours = int(age.total_seconds() // 3600)
    return Check(
        "spool",
        "warn",
        f"{len(bundles)} crash(es) saved locally, not in AWS yet (oldest {hours} h)",
        f"btm flush --dir {spool} --dry-run, then btm flush (it uploads everything there)",
    )


def run_checks(target_flag: str | None, git_head: Callable[[], str | None]) -> list[Check]:
    checks: list[Check] = []
    try:
        conf = cfg.load()
    except cfg.ConfigError as err:
        checks.append(Check("config", "fail", str(err), "btm configure --api-url <ApiUrl> --api-token <token>", 3))
        return checks
    checks.append(Check("config", "ok", f"{conf.api_url} · token {cfg.mask(conf.api_token)}"))

    if f".{conf.region}." in conf.api_url or "localhost" in conf.api_url:
        checks.append(Check("region", "ok", conf.region))
    else:
        checks.append(
            Check(
                "region",
                "fail",
                f"API URL is not in {conf.region}",
                "use the ApiUrl output of BtmStack, or set BTM_REGION to the region you deployed to",
                3,
            )
        )
        return checks

    client = BtmClient(conf.api_url, conf.api_token, timeout=10.0)
    try:
        recent = list(client.list_crashes(None, RECENT_WINDOW).get("items", []))
        checks.append(Check("api", "ok", "GET /crashes → 200"))
        checks.extend(pipeline_checks(recent, datetime.now(UTC)))
        checks.append(spool_check(SPOOL_DIR, datetime.now(UTC)))
    except ApiError as err:
        if err.status in (401, 403):
            checks.append(Check("api", "fail", f"{err.status} {err.code}", "token mismatch: re-run btm configure", 3))
        else:
            checks.append(Check("api", "fail", str(err), "check the stack is deployed: cdk deploy BtmStack", 6))
        return checks
    finally:
        client.close()

    target = cfg.resolve_replay_target(target_flag)
    try:
        health = httpx.get(f"{target.rstrip('/')}/healthz", timeout=5.0)
        health.raise_for_status()
        container_sha = str(health.json().get("git_sha", "unknown"))
    except (httpx.HTTPError, ValueError) as err:
        checks.append(
            Check(
                "replay target",
                "fail",
                f"{target}: {err}",
                "btm up   (starts the demo service, wired to the configured API)",
                7,
            )
        )
        return checks
    checks.append(Check("replay target", "ok", f"{target}/healthz → 200"))

    head = git_head()
    if head is None:
        checks.append(
            Check(
                "container",
                "warn",
                f"container {container_sha}; not in a git checkout",
                "run btm doctor from the repo root",
            )
        )
    elif container_sha == "unknown":
        checks.append(
            Check(
                "container",
                "warn",
                "container built without BTM_GIT_SHA",
                "BTM_GIT_SHA=$(git rev-parse --short HEAD) docker compose ... up --build -d",
            )
        )
    elif not head.startswith(container_sha) and not container_sha.startswith(head):
        checks.append(
            Check("container", "warn", f"container {container_sha} ≠ HEAD {head}", "container is stale: rebuild")
        )
    else:
        checks.append(Check("container", "ok", f"container at HEAD {head}"))
    return checks
