"""Post-mortem Markdown, built only from DynamoDB fields, never from the S3 snapshot."""

from __future__ import annotations

from typing import Any


def _bullet_history(history: list[dict[str, Any]]) -> str:
    return "\n".join(f"- {h.get('at', '?')} {h.get('status', '?')} ({h.get('actor', '?')})" for h in history)


def render_postmortem(item: dict[str, Any], resolution: dict[str, Any], resolved_at: str) -> str:
    crash_id = item["crash_id"]
    diagnosis: dict[str, Any] = item.get("diagnosis") or {}
    replay: dict[str, Any] = resolution.get("replay") or {}
    citations = diagnosis.get("citations") or []
    runbooks = ", ".join(diagnosis.get("runbook_ids") or []) or "none"
    cited = "\n".join(f"- {c.get('runbook_id') or c.get('title')}: {c.get('s3_uri')}" for c in citations)
    history = _bullet_history(
        [*item.get("history", []), {"at": resolved_at, "status": "RESOLVED", "actor": "btm-sync-postmortem"}]
    )
    patch = diagnosis.get("fix_patch") or ""
    lines = [
        f"# Post-mortem {crash_id}: {item.get('exception_type', 'Exception')} on {item.get('route', '?')}",
        "",
        f"**Crash ID:** {crash_id} · **Service:** {item.get('service_name', '?')} · "
        f"**Fingerprint:** {item.get('fingerprint', '?')} · **Resolved:** {resolved_at}",
        "",
        "## Error signature",
        "",
        "```",
        f"{item.get('exception_type', '')}: {item.get('exception_message', '')}",
        f"  in {diagnosis.get('suspected_function', '?')} ({diagnosis.get('suspected_file', '?')})",
        "```",
        "",
        "## Root cause",
        "",
        str(diagnosis.get("root_cause", "Not diagnosed.")),
        "",
        f"Category: {diagnosis.get('category', 'UNKNOWN')} · Diagnosis source: "
        f"{item.get('diagnosis_source', 'unknown')} · Confidence: {diagnosis.get('confidence', 0)}",
        "",
        "## Resolution",
        "",
        f"Fix commit `{resolution.get('fix_commit', 'unknown')}`: {resolution.get('fix_summary', '')}",
        "",
        # The developer's local replay target (e.g. http://127.0.0.1:8101) is not knowledge, and an IP
        # literal would trip the PII detector and block the whole post-mortem: leave it out.
        "Verified by replaying the captured request against the fixed build: "
        f"status {replay.get('before_status', '?')} before the fix, {replay.get('after_status', '?')} after "
        f"({replay.get('duration_ms', '?')} ms).",
        "",
    ]
    if patch:
        lines += ["## Fix", "", "```diff", patch.rstrip("\n"), "```", ""]
    lines += [
        "## Related runbooks",
        "",
        f"Runbook ids: {runbooks}",
        cited,
        "",
        "## Timeline (UTC)",
        "",
        history,
        "",
    ]
    return "\n".join(lines)
