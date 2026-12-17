from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import UTC, datetime
from decimal import Decimal
from enum import IntEnum
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.tree import Tree

from btm_cli import config as cfg
from btm_cli import local
from btm_cli.client import ApiError, BtmClient
from btm_cli.doctor import run_checks
from btm_cli.fixer import FixNotApplicableError, find_git_root, plan_edits, write
from btm_cli.replay_runner import ReplayOutcome, TargetUnreachableError, UnsafeReplayError, replay, request_diff
from shared.constants import CRASH_ID_RE, SNAPSHOT_MAX_BYTES, ScenarioId, Status
from shared.detector import detect, verify_snapshot_bytes
from shared.ids import is_crash_id
from shared.models import CrashReport, CrashSnapshot, FixEdit
from shared.promotion import approved_receipt, price_required

app = typer.Typer(
    help="Bug Time Machine: replay scrubbed production crashes locally.",
    epilog=(
        "Typical loop: btm up → btm dashboard (or btm trigger <scenario>) → btm inspect <id> → btm replay <id> "
        "→ btm fix <id> → btm up → btm resolve <id> → btm pin <id>. Each command prints the next step. "
        "Stuck? btm doctor."
    ),
    no_args_is_help=True,
)

STATUS_STYLE = {
    "CAPTURED": "yellow",
    "PII_VERIFIED": "blue",
    "PII_BLOCKED": "bold red",
    "DIAGNOSED": "magenta",
    "AWAITING_FIX": "bold yellow",
    "RESOLVED": "bold green",
}
SOURCE_STYLE = {"AGENT": "green", "FALLBACK_RULES": "yellow"}
POLL_INTERVAL_S = 2.0


class ExitCode(IntEnum):
    OK = 0
    REPLAY_FAILED = 1
    USAGE = 2
    CONFIG_OR_AUTH = 3
    NOT_FOUND = 4
    INVALID_STATE = 5
    API_ERROR = 6
    TARGET_UNREACHABLE = 7
    WAIT_TIMEOUT = 8
    PAYLOAD_BLOCKED = 9
    FIX_NOT_APPLICABLE = 10


class _State:
    json_mode = False


def console() -> Console:
    # In --json mode, stdout carries only the JSON document.
    return Console(stderr=_State.json_mode, highlight=False)


def fail(code: ExitCode, message: str) -> NoReturn:
    Console(stderr=True, highlight=False).print(f"[bold red]error:[/] {message}")
    raise typer.Exit(int(code))


def emit_json(payload: Any) -> None:
    typer.echo(json.dumps(payload, ensure_ascii=False, default=str))


def api_exit(err: ApiError) -> NoReturn:
    if err.status in (401, 403):
        fail(ExitCode.CONFIG_OR_AUTH, f"{err.message} (check the token: btm configure)")
    if err.status == 404:
        hints = {
            "CRASH_NOT_FOUND": " (btm list shows recent crashes)",
            "UNKNOWN_SCENARIO": " (use one of: " + ", ".join(s.value for s in ScenarioId) + ")",
        }
        fail(ExitCode.NOT_FOUND, err.message + hints.get(err.code, ""))
    if err.status == 410:
        fail(ExitCode.PAYLOAD_BLOCKED, "payload was blocked by PII verification and deleted")
    if err.status in (409, 422):
        fail(ExitCode.INVALID_STATE, f"{err.code}: {err.message}")
    if err.status == 400:
        fail(ExitCode.USAGE, f"{err.code}: {err.message}")
    fail(ExitCode.API_ERROR, f"BTM API error: {err}")


def make_client() -> BtmClient:
    try:
        conf = cfg.load()
    except cfg.ConfigError as err:
        fail(ExitCode.CONFIG_OR_AUTH, str(err))
    return BtmClient(conf.api_url, conf.api_token)


def check_crash_id(crash_id: str) -> None:
    if not CRASH_ID_RE.fullmatch(crash_id):
        fail(ExitCode.USAGE, f"not a crash id: {crash_id!r} (expected crs_YYYYMMDDTHHMMSSZ_xxxxxxxx)")


def humanize_age(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        then = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso
    seconds = int((datetime.now(UTC) - then).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{seconds // size}{unit}"
    return f"{max(seconds, 0)}s"


@app.callback()
def main(
    json_output: Annotated[bool, typer.Option("--json", help="Print machine-readable JSON only.")] = False,
) -> None:
    _State.json_mode = json_output


@app.command()
def configure(
    api_url: Annotated[str, typer.Option("--api-url", help="ApiUrl output of BtmStack.")],
    api_token: Annotated[str | None, typer.Option("--api-token", help="Value of the btm/api-token secret.")] = None,
    replay_target: Annotated[str, typer.Option("--replay-target")] = "http://localhost:8000",
) -> None:
    """Save the API URL and token to ~/.config/btm/config.toml (mode 0600)."""
    token = api_token or os.environ.get("BTM_API_TOKEN") or getpass.getpass("BTM API token: ")
    if not token:
        fail(ExitCode.USAGE, "an API token is required")
    path = cfg.save(api_url, token, replay_target)
    if _State.json_mode:
        emit_json({"config_path": str(path), "api_url": api_url.rstrip("/"), "token": cfg.mask(token)})
        return
    console().print(f"[green]✓[/] saved {path} · api {api_url.rstrip('/')} · token {cfg.mask(token)}")


@app.command("list")
def list_crashes(
    status: Annotated[str | None, typer.Option("--status", "-s")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=500)] = 20,
    group: Annotated[
        bool, typer.Option("--group", "-g", help="One row per problem (same fingerprint and status), with a count.")
    ] = False,
) -> None:
    """List recent crashes and their pipeline status."""
    if status and status not in Status.__members__:
        fail(ExitCode.USAGE, f"unknown status {status}")
    client = make_client()
    try:
        data = client.list_crashes(status, limit)
    except ApiError as err:
        api_exit(err)
    items = data.get("items", [])
    if _State.json_mode:
        emit_json(data)
        return
    if group:
        _print_problems(items)
        return
    table = Table(
        title="Bug Time Machine — crashes",
        box=box.SIMPLE_HEAVY,
        caption=f"{len(items)} crashes · region {cfg.load().region}",
    )
    for column in ("Crash ID", "Status", "Route", "Exception", "Diagnosis", "Age"):
        table.add_column(column, no_wrap=column == "Crash ID")
    for item in items:
        st = str(item.get("status", ""))
        source = item.get("diagnosis_source")
        table.add_row(
            f"[cyan]{item.get('crash_id')}[/]",
            f"[{STATUS_STYLE.get(st, 'white')}]{st}[/]",
            str(item.get("route", "")),
            f"[red]{item.get('exception_type', '')}[/]",
            f"[{SOURCE_STYLE[source]}]{source}[/]" if source in SOURCE_STYLE else "[dim]—[/]",
            f"[dim]{humanize_age(item.get('created_at'))}[/]",
        )
    console().print(table)


def group_problems(items: list[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
    """Newest crash of each (fingerprint, status) group and the group's size, newest group first."""
    groups: dict[tuple[str, str], tuple[dict[str, Any], int]] = {}
    for item in items:  # the API returns newest first
        key = (str(item.get("fingerprint") or item.get("crash_id")), str(item.get("status")))
        latest, count = groups.get(key, (item, 0))
        groups[key] = (latest, count + 1)
    return list(groups.values())


def _print_problems(items: list[dict[str, Any]]) -> None:
    problems = group_problems(items)
    table = Table(
        title="Bug Time Machine — problems",
        box=box.SIMPLE_HEAVY,
        caption=f"{len(items)} crashes · {len(problems)} problems · region {cfg.load().region}",
    )
    for column in ("Problem", "Status", "Count", "Last seen", "Newest crash"):
        table.add_column(column, no_wrap=column == "Newest crash")
    for item, count in problems:
        st = str(item.get("status", ""))
        table.add_row(
            f"[red]{item.get('exception_type', '')}[/] [dim]{item.get('route', '')}[/]",
            f"[{STATUS_STYLE.get(st, 'white')}]{st}[/]",
            f"×{count}",
            f"[dim]{humanize_age(item.get('created_at'))}[/]",
            f"[cyan]{item.get('crash_id')}[/]",
        )
    console().print(table)


def _parse_iso(stamp: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(stamp))
    except ValueError:
        return None


def render_crash(crash: dict[str, Any]) -> None:
    out = console()
    crash_id, st = crash["crash_id"], crash.get("status", "?")
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="dim")
    grid.add_column()
    for label, key in (
        ("route", "route"),
        ("exception", "exception_type"),
        ("message", "exception_message"),
        ("fingerprint", "fingerprint"),
        ("git sha", "git_sha"),
        ("created", "created_at"),
        ("updated", "updated_at"),
    ):
        grid.add_row(label, str(crash.get(key, "—")))
    out.print(Panel(grid, title=f"{crash_id} · [{STATUS_STYLE.get(st, 'white')}]{st}[/]"))

    diagnosis = crash.get("diagnosis")
    if isinstance(diagnosis, dict):
        prior = diagnosis.get("prior_incidents") or []
        if prior:
            lines = [
                f"{p['crash_id']} · fixed in {p['fix_commit']} · {humanize_age(p.get('resolved_at'))} ago · "
                f'"{p["fix_summary"]}"\n[dim]{p.get("postmortem_s3_uri") or ""}[/]'
                for p in prior
            ]
            out.print(Panel("\n".join(lines), title="Seen before", border_style="green"))
        title = f"Diagnosis ({diagnosis.get('diagnosis_source')} · confidence {diagnosis.get('confidence')})"
        reused = diagnosis.get("reused_from")
        body = (
            (f"[dim]reused from {reused} (same bug, no new model call)[/]\n" if reused else "")
            + f"[bold]{diagnosis.get('summary', '')}[/]\n\n{diagnosis.get('root_cause', '')}\n\n"
            f"[dim]suspected:[/] {diagnosis.get('suspected_file')}:{diagnosis.get('suspected_line')} "
            f"in {diagnosis.get('suspected_function')}\n[dim]fix:[/] {diagnosis.get('suggested_fix', '')}\n"
            f"[dim]runbook:[/] {_runbook_line(diagnosis)}\n"
            f"[dim]replay notes:[/] {diagnosis.get('replay_notes', '')}"
        )
        out.print(Panel(body, title=title))
        if diagnosis.get("fix_patch"):
            out.print(Syntax(diagnosis["fix_patch"], "diff", theme="ansi_dark"))
        citations = diagnosis.get("citations") or []
        if citations:
            table = Table(title="Citations")
            for column in ("#", "Runbook", "Score", "S3 URI"):
                table.add_column(column)
            for i, c in enumerate(citations, 1):
                table.add_row(
                    str(i), str(c.get("runbook_id") or c.get("title")), f"{c.get('score', 0):.2f}", str(c.get("s3_uri"))
                )
            out.print(table)
    history = Tree("History")
    steps = crash.get("history", [])
    start = _parse_iso(steps[0].get("at")) if steps else None
    for i, h in enumerate(steps):
        at = _parse_iso(h.get("at"))
        when = f"+{(at - start).total_seconds():.1f}s" if i and at and start else str(h.get("at"))
        history.add(
            f"{when:>24} [{STATUS_STYLE.get(h.get('status', ''), 'white')}]{h.get('status')}[/] "
            f"[dim]{h.get('actor')}[/]"
        )
    out.print(history)
    if crash.get("postmortem_s3_uri"):
        out.print(f"[green]post-mortem[/] {crash['postmortem_s3_uri']}")
    out.print(f"Next: btm replay {crash_id}")


@app.command()
@app.command("show", hidden=True)
def inspect(crash_id: Annotated[str, typer.Argument()]) -> None:
    """Show a crash: status, diagnosis, citations and history."""
    check_crash_id(crash_id)
    client = make_client()
    try:
        crash = client.get_crash(crash_id)
    except ApiError as err:
        api_exit(err)
    if _State.json_mode:
        emit_json(crash)
        return
    render_crash(crash)


def load_snapshot(crash_id: str, bundle_dir: Path | None) -> CrashSnapshot:
    if bundle_dir is not None:
        path = bundle_dir / f"{crash_id}.json"
        if not path.exists():
            fail(ExitCode.NOT_FOUND, f"no local bundle {path}")
        try:
            return verified_bundle(path)
        except BundleRejectedError as err:
            fail(ExitCode.PAYLOAD_BLOCKED, str(err))
    client = make_client()
    try:
        return CrashSnapshot.model_validate(client.get_payload(crash_id))
    except ApiError as err:
        api_exit(err)


ExpectedStatus = Annotated[
    int | None, typer.Option("--expect-status", min=200, max=299, help="Require this exact successful status.")
]
ExpectedJson = Annotated[
    str | None, typer.Option("--expect-json", help="Require these top-level JSON fields and values.")
]


def run_replay(
    snapshot: CrashSnapshot,
    target: str,
    timeout: float,
    expected_status: int | None = None,
    expected_json: str | None = None,
) -> ReplayOutcome:
    fields = None
    if expected_json is not None:
        try:
            fields = json.loads(expected_json)
        except ValueError:
            fail(ExitCode.USAGE, "--expect-json requires a JSON object")
        if not isinstance(fields, dict) or not fields:
            fail(ExitCode.USAGE, "--expect-json requires a nonempty JSON object")
    approval = approved_receipt(snapshot)
    if price_required(snapshot) and not approval:
        fail(ExitCode.REPLAY_FAILED, "Price unverified. No matching approval for this checkout.")
    if approval:
        required = approval.prices()
        if expected_status not in (None, 200) or any(
            k in required and v != required[k] for k, v in (fields or {}).items()
        ):
            fail(ExitCode.USAGE, "Conflicting override for the approved checkout receipt")
        expected_status = 200
        fields = {**(fields or {}), **required}
    try:
        return replay(snapshot, target, timeout=timeout, expected_status=expected_status, expected_fields=fields)
    except UnsafeReplayError as err:
        fail(ExitCode.USAGE, str(err))
    except TargetUnreachableError as err:
        fail(ExitCode.TARGET_UNREACHABLE, f"replay target unreachable: {err}. Start the demo service with btm up")


def print_replay(snapshot: CrashSnapshot, outcome: ReplayOutcome, *, show_request: bool) -> None:
    out = console()
    subs = ", ".join(f"{k}×{v}" for k, v in sorted(outcome.substitutions.items())) or "none"
    verdict = "[bold red]✗ REPRODUCED[/]" if outcome.reproduced else "[bold green]✓ PASSING[/]"
    if not outcome.passed and not outcome.reproduced:
        verdict = f"[bold red]✗ MISMATCH[/] {regression_detail(outcome)}"
    body = (
        f"→ {outcome.request.method} {outcome.request.url}\n"
        f"substitutions: {sum(outcome.substitutions.values())} ({subs})\n"
        f"status: captured {outcome.captured_status} → replay {outcome.status} in {outcome.duration_ms} ms\n\n"
        f"{verdict}"
    )
    out.print(Panel(body, title=f"Replay {outcome.crash_id}"))
    diff = request_diff(snapshot, outcome)
    if diff:
        out.print(Syntax(diff, "diff", theme="ansi_dark"))
    out.print(f"[dim]response:[/] {outcome.response_text[:500]}")
    if show_request and outcome.request.has_json_body:
        out.print(Syntax(json.dumps(outcome.request.json_body, indent=2, ensure_ascii=False), "json"))


TargetOpt = Annotated[str | None, typer.Option("--target", help="Local service to replay against.")]
BundleOpt = Annotated[
    Path | None,
    typer.Option("--bundle-dir", envvar="BTM_BUNDLE_DIR", help="Read the snapshot from a local capture dir."),
]


@app.command("replay")
def replay_cmd(
    crash_id: Annotated[str, typer.Argument()],
    target: TargetOpt = None,
    bundle_dir: BundleOpt = None,
    expect_status: ExpectedStatus = None,
    expect_json: ExpectedJson = None,
    expect_failure: Annotated[bool, typer.Option("--expect-failure")] = False,
    timeout: Annotated[float, typer.Option("--timeout")] = 10.0,
    show_request: Annotated[bool, typer.Option("--show-request")] = False,
) -> None:
    """Replay the scrubbed request locally. Require 2xx and any requested response checks."""
    check_crash_id(crash_id)
    if expect_failure and (expect_status is not None or expect_json is not None):
        fail(ExitCode.USAGE, "--expect-failure cannot be combined with success checks")
    snapshot = load_snapshot(crash_id, bundle_dir)
    outcome = run_replay(snapshot, cfg.resolve_replay_target(target), timeout, expect_status, expect_json)
    if _State.json_mode:
        emit_json(outcome.as_json())
    else:
        print_replay(snapshot, outcome, show_request=show_request)
        if bundle_dir is None:
            console().print(
                f"Next: btm fix {crash_id}   (or fix it by hand), rebuild with btm up, then replay again"
                if not outcome.passed
                else f'Next: btm resolve {crash_id} --summary "what you changed"'
            )
    failed = not outcome.reproduced if expect_failure else not outcome.passed
    raise typer.Exit(int(ExitCode.REPLAY_FAILED if failed else ExitCode.OK))


def git_head() -> str | None:
    # Only ask git inside a checkout; elsewhere there is no HEAD to report.
    if find_git_root(Path.cwd()) is None:
        return None
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


@app.command()
def resolve(
    crash_id: Annotated[str, typer.Argument()],
    summary: Annotated[str, typer.Option("--summary", help="One line: what the fix changed.")],
    commit: Annotated[str | None, typer.Option("--commit", help="Fix commit (default: git HEAD).")] = None,
    target: TargetOpt = None,
    expect_status: ExpectedStatus = None,
    expect_json: ExpectedJson = None,
    resolved_by: Annotated[str | None, typer.Option("--resolved-by")] = None,
    wait: Annotated[bool, typer.Option("--wait/--no-wait")] = True,
    wait_timeout: Annotated[float, typer.Option("--wait-timeout")] = 120.0,
) -> None:
    """Prove the fix with a passing replay, then release the paused pipeline."""
    check_crash_id(crash_id)
    fix_commit = commit or git_head()
    if not fix_commit:
        fail(ExitCode.USAGE, "could not read git HEAD; pass --commit <sha>")
    client = make_client()
    try:
        snapshot = CrashSnapshot.model_validate(client.get_payload(crash_id))
    except ApiError as err:
        api_exit(err)
    outcome = run_replay(snapshot, cfg.resolve_replay_target(target), 10.0, expect_status, expect_json)
    if not _State.json_mode:
        print_replay(snapshot, outcome, show_request=False)
    if not outcome.passed:
        fail(ExitCode.REPLAY_FAILED, "replay still fails; fix the bug and rebuild the container first")
    approval = approved_receipt(snapshot)
    evidence: dict[str, Any] = {}
    if approval:
        observed = json.loads(outcome.response_text)
        evidence["receipt"] = {"version": approval.version, **{key: observed[key] for key in approval.prices()}}
    body = {
        "fix_commit": fix_commit,
        "fix_summary": summary,
        "resolved_by": resolved_by or os.environ.get("USER", "developer")[:64],
        "replay": {
            **evidence,
            "passed": True,
            "target": outcome.target,
            "before_status": outcome.captured_status,
            "after_status": outcome.status,
            "duration_ms": outcome.duration_ms,
            "replayed_at": outcome.replayed_at,
        },
    }
    try:
        accepted = client.resolve(crash_id, body)
    except ApiError as err:
        api_exit(err)
    result: dict[str, Any] = {**accepted, "replay": outcome.as_json()}
    if wait:
        deadline = time.monotonic() + wait_timeout
        crash: dict[str, Any] = {}
        with console().status("Resuming pipeline…"):
            while time.monotonic() < deadline:
                try:
                    crash = client.get_crash(crash_id)
                except ApiError as err:
                    api_exit(err)
                if crash.get("status") == Status.RESOLVED.value:
                    break
                time.sleep(POLL_INTERVAL_S)
        if crash.get("status") != Status.RESOLVED.value:
            fail(ExitCode.WAIT_TIMEOUT, f"not RESOLVED after {wait_timeout:.0f}s (status {crash.get('status')})")
        result.update(
            status=Status.RESOLVED.value,
            postmortem_s3_uri=crash.get("postmortem_s3_uri"),
            kb_ingestion_job_id=crash.get("kb_ingestion_job_id"),
        )
        if not _State.json_mode:
            console().print(
                Panel(
                    f"[bold green]RESOLVED[/] · post-mortem {crash.get('postmortem_s3_uri') or '(skipped)'} · "
                    f"KB ingestion {crash.get('kb_ingestion_job_id') or 'pending'}"
                    + _ttr_suffix(accepted.get("time_to_resolve_seconds"))
                )
            )
            console().print(f"Next: btm pin {crash_id} --dir regressions   (keep it as a CI regression test)")
    if _State.json_mode:
        emit_json(result)


def _runbook_line(diagnosis: dict[str, Any]) -> str:
    """The matched runbook URI for an agent diagnosis; the rule's runbook ids for a fallback one."""
    uri = diagnosis.get("matched_runbook_uri")
    ids = [str(i) for i in diagnosis.get("runbook_ids") or []]
    if uri:
        return f"{uri} ({', '.join(ids)})" if ids else str(uri)
    if ids:
        return f"{', '.join(ids)} (from the matching rule; no KB search in fallback mode)"
    return "—"


def human_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _ttr_suffix(seconds: object) -> str:
    return f" · crash to verified fix in [bold]{human_duration(seconds)}[/]" if isinstance(seconds, int) else ""


@app.command(
    help=(
        "Send a recorded test crash through the live pipeline. Scenarios: checkout-gst-decimal, "
        "payment-webhook-unsigned-ping, refund-rupee-string, and pii-canary (raw personal data on purpose; "
        "it must end Blocked)."
    )
)
def trigger(scenario_id: Annotated[str, typer.Argument()]) -> None:
    """Send a recorded test crash through the live pipeline."""
    client = make_client()
    try:
        data = client.trigger(scenario_id)
    except ApiError as err:
        api_exit(err)
    if _State.json_mode:
        emit_json({k: v for k, v in data.items() if k != "simulated_input"})
        return
    crash_id = data.get("crash_id")
    console().print(f"[green]✓[/] {crash_id} · {data.get('status')} · scenario {scenario_id}")
    hint = "watch it get blocked" if scenario_id == "pii-canary" else "the diagnosis is usually ready in a few seconds"
    console().print(f"Next: btm inspect {crash_id}   ({hint})")


@app.command()
def fix(
    crash_id: Annotated[str, typer.Argument()],
    repo: Annotated[Path, typer.Option("--repo", help="Checkout to edit.")] = Path("."),
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Apply without asking.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show the diff only.")] = False,
) -> None:
    """Show the suggested edit as a diff and apply it once you approve. Never commits."""
    check_crash_id(crash_id)
    client = make_client()
    try:
        crash = client.get_crash(crash_id)
    except ApiError as err:
        api_exit(err)
    diagnosis = crash.get("diagnosis") or {}
    edits = [FixEdit.model_validate(e) for e in diagnosis.get("fix_edits") or []]
    try:
        planned = plan_edits(repo, edits)
    except FixNotApplicableError as err:
        fail(ExitCode.FIX_NOT_APPLICABLE, str(err))
    out = console()
    source = diagnosis.get("diagnosis_source", "?")
    edit_origin = {"AGENT": "edit written by the agent", "RULES": "edit from a deterministic rule"}.get(
        str(diagnosis.get("fix_edits_source")), "edit"
    )
    out.print(
        f"[bold]Suggested fix[/] for {crash_id} ({source}, confidence {diagnosis.get('confidence')}, {edit_origin})"
    )
    out.print(f"[dim]{diagnosis.get('suggested_fix', '')}[/]")
    for item in planned:
        out.print(Syntax(item.diff, "diff", theme="ansi_dark"))
    result = {"crash_id": crash_id, "files": [str(p.path) for p in planned], "applied": False}
    if dry_run:
        if _State.json_mode:
            emit_json(result)
        return
    if not yes and not typer.confirm("Apply?", default=False):
        out.print("[yellow]not applied[/]")
        raise typer.Exit(int(ExitCode.REPLAY_FAILED))
    write(planned)
    result["applied"] = True
    if _State.json_mode:
        emit_json(result)
        return
    out.print(f"[green]✓[/] applied to {', '.join(str(p.path) for p in planned)}")
    out.print(f"Next: review, git commit, rebuild the container, then btm resolve {crash_id}")


@app.command()
def regress(
    require_expectations: Annotated[bool, typer.Option("--require-expectations")] = False,
    target: TargetOpt = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=100)] = 50,
    bundle_dir: Annotated[
        Path | None,
        typer.Option(
            "--bundle-dir",
            help="Replay pinned bundles (crs_*.json) from this folder instead of asking the API. Works in CI.",
        ),
    ] = None,
) -> None:
    """Replay every resolved crash against the current build, as a regression check."""
    replay_target = cfg.resolve_replay_target(target)
    rows: list[dict[str, Any]] = []
    if bundle_dir is not None:
        rows = _regress_bundles(bundle_dir, replay_target, require_expectations)
        _report_regress(rows, replay_target)
    if require_expectations:
        fail(ExitCode.USAGE, "Strict checks require --bundle-dir")
    client = make_client()
    try:
        resolved = client.list_crashes(Status.RESOLVED.value, limit).get("items", [])
    except ApiError as err:
        api_exit(err)
    for item in resolved:
        crash_id = item["crash_id"]
        row: dict[str, Any] = {"crash_id": crash_id, "route": item.get("route"), "fix_commit": None}
        try:
            detail = client.get_crash(crash_id)
            row["fix_commit"] = (detail.get("resolution") or {}).get("fix_commit")
            snapshot = CrashSnapshot.model_validate(client.get_payload(crash_id))
        except ApiError as err:
            if err.status in (404, 410):
                rows.append({**row, "result": "SKIPPED (expired)", "status": None, "ms": None})
                continue
            api_exit(err)
        if "price_required" in detail or "approved_receipt" in detail:
            approval = approved_receipt(snapshot)
            if (
                not approval
                or detail.get("price_required") is not True
                or detail.get("approved_receipt") != approval.model_dump()
            ):
                rows.append(
                    {
                        **row,
                        "result": "REFUSED",
                        "detail": "Missing or stale price approval",
                        "status": None,
                        "ms": None,
                    }
                )
                continue
        outcome = run_replay(snapshot, replay_target, 10.0)
        rows.append(
            {
                **row,
                "detail": regression_detail(outcome),
                "result": "PASS" if outcome.passed else "FAIL",
                "status": outcome.status,
                "ms": outcome.duration_ms,
            }
        )
    _report_regress(rows, replay_target)


def verified_bundle(path: Path) -> CrashSnapshot:
    """Load a bundle only if the independent Layer 2 detector finds it clean."""
    raw = path.read_bytes()
    verdict = verify_snapshot_bytes(raw, max_bytes=SNAPSHOT_MAX_BYTES)
    if verdict.verdict != "CLEAN":
        kinds = sorted({f.kind for f in verdict.findings})
        raise BundleRejectedError(f"{path.name}: refused by the PII detector ({', '.join(kinds)})")
    return CrashSnapshot.model_validate_json(raw)


class BundleRejectedError(Exception):
    pass


def expectation_bytes(raw: bytes, status: int | None, fields: Any) -> bytes:
    if status is not None and (type(status) is not int or not 200 <= status < 300):
        raise ValueError
    if fields is not None and (
        not isinstance(fields, dict)
        or not fields
        or detect({"body": fields})
        or detect(fields, path="$.request.headers")
    ):
        raise ValueError
    if fields is None and status is None:
        raise ValueError
    return json.dumps(
        dict(version=1, sha256=hashlib.sha256(raw).hexdigest(), status=status, fields=fields),
        sort_keys=True,
        allow_nan=False,
    ).encode()


def regression_detail(outcome: ReplayOutcome) -> str:
    fields = outcome.expected_fields
    if not outcome.mismatch:
        return "Response fields verified" if fields else "Status only"
    if fields and "total" in fields and outcome.status == 200:
        try:
            actual = json.loads(outcome.response_text)["total"]
            expected = fields["total"]
            if (
                all(isinstance(v, str) and re.fullmatch(r"[0-9]{1,7}\.[0-9]{2}", v) for v in (expected, actual))
                and actual != expected
            ):
                delta = Decimal(actual) - Decimal(expected)
                return f"{outcome.mismatch} · expected total {expected}, returned {actual}, difference {delta:+.2f}"
        except (ValueError, KeyError, TypeError):
            return outcome.mismatch
    return outcome.mismatch


def _regress_bundles(bundle_dir: Path, replay_target: str, strict: bool = False) -> list[dict[str, Any]]:
    paths = sorted(p for p in bundle_dir.glob("crs_*.json") if is_crash_id(p.stem))
    if any(p.with_suffix(".json") not in paths for p in bundle_dir.glob("crs_*.expect")):
        fail(ExitCode.REPLAY_FAILED, "Missing snapshot for saved expectations")
    if not paths:
        fail(ExitCode.NOT_FOUND, f"no crs_*.json bundles in {bundle_dir}")
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            snapshot = verified_bundle(path)
        except BundleRejectedError as err:
            rows.append(
                {
                    "crash_id": path.stem,
                    "route": None,
                    "fix_commit": None,
                    "result": "REFUSED",
                    "status": None,
                    "ms": None,
                    "detail": str(err),
                }
            )
            continue
        side = path.with_suffix(".expect")
        status = fields = None
        try:
            if side.exists():
                doc = json.loads(side.read_bytes())
                status, fields = doc["status"], doc["fields"]
                if (
                    json.loads(expectation_bytes(path.read_bytes(), status, fields)) != doc
                    or path.stem != snapshot.crash_id
                ):
                    raise ValueError
            if strict and not fields:
                raise ValueError
        except (ValueError, KeyError, TypeError, OSError):
            rows.append(
                dict(
                    crash_id=path.stem,
                    route=snapshot.request.route_template,
                    fix_commit=None,
                    status=None,
                    ms=None,
                    result="REFUSED",
                    detail="Missing, unsafe or invalid expectations",
                )
            )
            continue
        outcome = run_replay(snapshot, replay_target, 10.0, status, json.dumps(fields) if fields else None)
        rows.append(
            {
                "crash_id": snapshot.crash_id,
                "detail": regression_detail(outcome),
                "route": f"{snapshot.request.method} {snapshot.request.route_template}",
                "fix_commit": None,
                "result": "PASS" if outcome.passed else "FAIL",
                "status": outcome.status,
                "ms": outcome.duration_ms,
            }
        )
    return rows


def _report_regress(rows: list[dict[str, Any]], replay_target: str) -> NoReturn:
    failures = [r for r in rows if r["result"] in ("FAIL", "REFUSED")]
    passed = [r for r in rows if r["result"] == "PASS"]
    if _State.json_mode:
        emit_json({"target": replay_target, "results": rows, "failed": len(failures)})
    else:
        table = Table(title=f"Regression replay — {len(rows)} resolved crashes")
        for column in ("Crash ID", "Route", "Fixed in", "Result", "Status", "ms"):
            table.add_column(column)
        for r in rows:
            style = {"PASS": "green", "FAIL": "bold red", "REFUSED": "bold red"}.get(r["result"], "dim")
            table.add_row(
                r["crash_id"],
                str(r["route"]),
                str(r["fix_commit"] or "—"),
                f"[{style}]{r['result']}[/]",
                str(r["status"] or "—"),
                str(r["ms"] or "—"),
            )
        out = console()
        out.print(table)
        for r in rows:
            if r.get("detail"):
                out.print(str(r["detail"]), markup=False)
        if failures:
            out.print(f"[bold red]{len(failures)} FAIL[/]")
        else:
            skipped = len(rows) - len(passed)
            note = f" · {skipped} skipped (payload expired)" if skipped else ""
            out.print(f"[bold green]{len(passed)}/{len(passed)} PASS[/]{note}")
    raise typer.Exit(int(ExitCode.REPLAY_FAILED if failures else ExitCode.OK))


@app.command()
def pin(
    crash_id: Annotated[str, typer.Argument()],
    expect_status: ExpectedStatus = None,
    expect_json: ExpectedJson = None,
    source: Annotated[Path | None, typer.Option("--from-bundle")] = None,
    to: Annotated[Path, typer.Option("--dir", help="Folder to keep regression bundles in (commit it).")] = Path(
        "regressions"
    ),
) -> None:
    """Keep a crash's scrubbed request as a regression bundle for `btm regress --bundle-dir` in CI."""
    check_crash_id(crash_id)
    if source:
        try:
            saved = verified_bundle(source)
            if saved.crash_id != crash_id:
                raise ValueError
            payload = saved.model_dump(mode="json")
        except (ValueError, OSError, BundleRejectedError):
            fail(ExitCode.PAYLOAD_BLOCKED, "Invalid source bundle")
    else:
        try:
            payload = make_client().get_payload(crash_id)
        except ApiError as err:
            api_exit(err)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    verdict = verify_snapshot_bytes(raw, max_bytes=SNAPSHOT_MAX_BYTES)
    if verdict.verdict != "CLEAN":
        fail(ExitCode.PAYLOAD_BLOCKED, "refused: the PII detector flagged this payload, so it must not be committed")
    to.mkdir(parents=True, exist_ok=True)
    path = to / f"{crash_id}.json"
    side = path.with_suffix(".expect")
    if expect_json is not None or expect_status is not None:
        try:
            checks = expectation_bytes(raw, expect_status, json.loads(expect_json) if expect_json is not None else None)
        except ValueError:
            fail(ExitCode.USAGE, "Invalid or sensitive expectations")
        side.write_bytes(checks)
    elif side.exists():
        fail(ExitCode.USAGE, "Re-pin with explicit expectations")
    path.write_bytes(raw)
    if _State.json_mode:
        emit_json({"crash_id": crash_id, "path": str(path), "verdict": "CLEAN"})
        return
    console().print(f"[green]✓[/] pinned {path} (Layer 2 verdict CLEAN). CI: btm regress --bundle-dir {to}")


RETRY_LATER = frozenset({0, 429, 502, 503, 504})
FLUSH_BACKOFF_S = (2.0, 5.0, 10.0)


@app.command()
def flush(
    spool: Annotated[
        Path, typer.Option("--dir", help="Spool folder the service writes to (BTM_CAPTURE_DIR).")
    ] = local.REPO_ROOT / ".btm" / "crashes",
    keep: Annotated[bool, typer.Option("--keep", help="Keep local bundles after a successful upload.")] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List what would be uploaded; send nothing.")] = False,
) -> None:
    """Upload crashes the service spooled while the API was unreachable or throttled."""
    paths = sorted(p for p in spool.glob("crs_*.json") if is_crash_id(p.stem))
    if not paths:
        if _State.json_mode:
            emit_json({"uploaded": [], "remaining": 0})
        else:
            console().print(f"nothing to flush in {spool}")
        return
    if dry_run:
        _flush_preview(paths)
        return
    client = make_client()
    rows: list[dict[str, Any]] = []
    stopped: ApiError | None = None
    for path in paths:
        try:
            snapshot = verified_bundle(path)
        except (BundleRejectedError, ValueError) as err:
            rows.append({"local_id": path.stem, "crash_id": None, "result": f"REFUSED: {err}"})
            continue
        report = CrashReport.model_validate(snapshot.model_dump(exclude={"crash_id", "ingested_at", "fingerprint"}))
        created, problem = _submit_with_backoff(client, report.model_dump_json())
        if problem is not None and problem.status in RETRY_LATER:
            stopped = problem
            break
        if problem is not None or created is None:
            status, code = (problem.status, problem.code) if problem else (0, "NO_RESPONSE")
            rows.append({"local_id": path.stem, "crash_id": None, "result": f"REJECTED {status} {code}"})
            continue
        rows.append({"local_id": path.stem, "crash_id": created.get("crash_id"), "result": "UPLOADED"})
        if not keep:
            path.unlink()
    remaining = len(paths) - len(rows)
    refused = [r for r in rows if r["result"].startswith("REFUSED")]
    if _State.json_mode:
        emit_json({"uploaded": rows, "remaining": remaining})
    else:
        table = Table(title=f"Flush {spool}")
        for column in ("Local bundle", "Crash ID in AWS", "Result"):
            table.add_column(column)
        for row in rows:
            style = "green" if row["result"] == "UPLOADED" else "red"
            table.add_row(row["local_id"], row["crash_id"] or "—", f"[{style}]{row['result']}[/]")
        console().print(table)
    if stopped is not None:
        fail(ExitCode.API_ERROR, f"API still busy ({stopped.status} {stopped.code}); {remaining} left, re-run later")
    if refused:
        fail(ExitCode.PAYLOAD_BLOCKED, f"{len(refused)} bundle(s) refused by the PII detector and kept on disk")


def _submit_with_backoff(client: BtmClient, body: str) -> tuple[dict[str, Any] | None, ApiError | None]:
    """Upload one bundle, waiting out a busy API (e.g. Lambda concurrency during a storm) a few times."""
    for wait in (*FLUSH_BACKOFF_S, None):
        try:
            return client.submit_crash(body), None
        except ApiError as err:
            if err.status not in RETRY_LATER or wait is None:
                return None, err
            time.sleep(wait)
    return None, None


def _flush_preview(paths: list[Path]) -> None:
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            snap = verified_bundle(path)
            rows.append(
                {
                    "local_id": path.stem,
                    "captured_at": snap.captured_at,
                    "route": f"{snap.request.method} {snap.request.route_template}",
                    "exception": snap.exception.type,
                    "pii": "CLEAN",
                }
            )
        except (BundleRejectedError, ValueError) as err:
            rows.append({"local_id": path.stem, "captured_at": "?", "route": "?", "exception": "?", "pii": str(err)})
    if _State.json_mode:
        emit_json({"would_upload": rows})
        return
    table = Table(title=f"would upload {len(rows)} bundle(s) (dry run)")
    for column in ("Local bundle", "Captured", "Route", "Exception", "PII check"):
        table.add_column(column)
    for row in rows:
        table.add_row(row["local_id"], row["captured_at"], row["route"], row["exception"], row["pii"])
    console().print(table)


@app.command()
def doctor(target: TargetOpt = None) -> None:
    """Check config, token, stuck pipeline, agent vs fallback, replay target and container freshness."""
    checks = run_checks(target, git_head)
    if _State.json_mode:
        emit_json([c.__dict__ for c in checks])
    else:
        table = Table(title="btm doctor", show_header=False, box=box.SIMPLE)
        marks = {"ok": "[green]✓[/]", "warn": "[yellow]⚠[/]", "fail": "[red]✗[/]"}
        for check in checks:
            table.add_row(marks[check.state], check.name, check.detail)
            if check.hint and check.state != "ok":
                table.add_row("", "", f"[dim]{check.hint}[/]")
        console().print(table)
    first_failure = next((c for c in checks if c.state == "fail"), None)
    raise typer.Exit(first_failure.exit_code if first_failure else 0)


@app.command()
def up(
    build: Annotated[bool, typer.Option("--build/--no-build", help="Rebuild the image first.")] = True,
    target: TargetOpt = None,
) -> None:
    """Start the demo service on :8000, wired to the configured BTM API (offline mode otherwise)."""
    env, mode = local.compose_env(git_head())
    # Docker would create a missing bind-mount source as root, and the container could not write bundles.
    (local.REPO_ROOT / ".btm" / "crashes").mkdir(parents=True, exist_ok=True)
    out = console()
    out.print(f"▶ demo service · capture {mode} · git {env['BTM_GIT_SHA']}")
    if local.compose(["up", "-d", *(["--build"] if build else [])], env) != 0:
        fail(ExitCode.TARGET_UNREACHABLE, "docker compose up failed; is Docker running?")
    replay_target = cfg.resolve_replay_target(target)
    sha = local.wait_healthy(replay_target)
    if sha is None:
        fail(ExitCode.TARGET_UNREACHABLE, f"{replay_target}/healthz did not answer within 60 s (docker logs btm-demo)")
    out.print(f"[green]✓[/] {replay_target} healthy (git {sha})")


@app.command()
def down() -> None:
    """Stop the demo service."""
    env, _ = local.compose_env(None)
    raise typer.Exit(0 if local.compose(["down"], env) == 0 else int(ExitCode.TARGET_UNREACHABLE))


@app.command()
def dashboard(
    port: Annotated[int, typer.Option("--port")] = local.DASHBOARD_PORT,
    no_open: Annotated[bool, typer.Option("--no-open", help="Do not open a browser.")] = False,
) -> None:
    """Serve the dashboard on localhost and open it already connected to the API."""
    try:
        server = local.serve_dashboard(port)
    except OSError as err:
        fail(ExitCode.USAGE, f"port {port} is busy ({err.strerror}); stop the other server or pass --port")
    url = local.dashboard_url(port)
    console().print(f"dashboard on http://localhost:{port}/ (Ctrl+C to stop)")
    if port != local.DASHBOARD_PORT:
        console().print(
            f"[yellow]⚠ the API allows browser calls from :{local.DASHBOARD_PORT} only.[/] Redeploy with "
            f"-c btmDashboardOrigins='[\"http://localhost:{port}\"]' or use the default port."
        )
    if not no_open:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    app()
