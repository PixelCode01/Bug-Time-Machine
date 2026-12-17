# Architecture

## Crash lifecycle

| Status | Set by | Meaning |
|---|---|---|
| `CAPTURED` | `btm-ingest` | Scrubbed snapshot stored in S3, record in DynamoDB, execution started (its name is the crash ID, so starts are idempotent) |
| `PII_VERIFIED` | `btm-verify-pii` | The independent detector found nothing |
| `PII_BLOCKED` | state machine | Detector finding or any error; the snapshot has been deleted. Terminal. The execution ends **Succeeded** (the guard worked), so it raises `btm-pii-blocked` and not `btm-pipeline-failed`; if marking or deleting failed it ends in `PII_BLOCK_INCOMPLETE` (Fail) instead |
| `DIAGNOSED` | `btm-diagnose-agent` | Diagnosis stored (`AGENT` or `FALLBACK_RULES`) |
| `AWAITING_FIX` | `btm-ingest` (task-token parking) | The pipeline is paused on a task token until `btm resolve` |
| `RESOLVED` | `btm-sync-postmortem` | Post-mortem written to the KB bucket and ingestion started. Terminal |

Every status write is a conditional `UpdateItem` (`#status IN (:from, :to)`), so Step Functions retries are safe. An unexpected status raises `InvalidTransitionError`.

## State machine (`btm-crash-pipeline`)

```text
VerifyPII ──► PiiVerdict ──CLEAN──► DiagnoseWithAgent ──► WaitForFixVerification ──► SyncPostMortem ──► Resolved
   │ error        │ default             │ error ▲                │ timeout / error          │ error
   ▼              ▼                     ▼       │                ▼                          ▼
MarkPiiBlocked ◄──┘        DeterministicFallbackDiagnosis      MarkFixTimedOut → FIX_TIMEOUT   POSTMORTEM_FAILED
   ▼                                                            FIX_NOT_VERIFIED
DeleteBlockedSnapshot ──► BlockComplete ──► PII_BLOCKED (Succeed) · any mark/delete error ──► PII_BLOCK_INCOMPLETE (Fail)
```

- Lambda tasks use `payload_response_only` with no `ResultSelector`. A missing field there would raise `States.Runtime`, which `States.ALL` cannot catch, and that would break the fail-closed path.
- The `PiiVerdict` choice requires `$.pii.verdict` to be present **and** equal to `CLEAN`. Anything else goes to `MarkPiiBlocked`.
- `DiagnoseWithAgent` retries `BedrockThrottledError` (5 s initial interval, ×2, full jitter) before the catch routes to the fallback.
- A daily-quota refusal ("Too many tokens per day") is raised as `DiagnosisAgentError`, not `BedrockThrottledError`, so it goes straight to the fallback; that Lambda container also skips the model for 10 minutes (ADR-15).
- Every Lambda task retries `Lambda.TooManyRequestsException` for about 90 s (3 s, ×2, capped at 30 s, 6 attempts, full jitter), separately from other transient Lambda errors. On an account with a concurrency limit of 10, a throttled `VerifyPII` must not exhaust its retries and fall into the fail-closed `PII_BLOCKED` path. `btm_aws.py preflight` warns when the limit is low.

## Diagnosis agent

`lambdas/diagnose_agent/agent.py` builds a Strands `Agent` with `BedrockModel(model_id=…, region_name=REGION)` (`BTM_REGION`, default `ap-southeast-2`` and one tool:

```python
@tool
def search_runbooks(query: str, top_k: int = 5) -> dict: ...
```

The tool wraps `bedrock-agent-runtime.retrieve`:
- It drops results below `BTM_KB_MIN_SCORE`.
- It allows at most 3 calls per diagnosis.
- It records every returned S3 URI in a ledger.

Request data reaches the model as JSON under `untrusted_request`, and system rule 8 tells it that this is evidence, not instructions (see `docs/security.md`, prompt injection).

The model must return `AgentDiagnosis` through `structured_output_model`: root cause, category, suspected file, suggested fix, exact search-and-replace edits, matched runbook URI, citations, replay notes and confidence.

Post-validation enforces what the model can't be trusted to do:
1. Citations not in the ledger are dropped. With none left, confidence is capped at 0.5.
2. A suspected file that isn't a captured frame is replaced by the innermost app frame, and confidence is capped at 0.4.
3. An edit is dropped if its `old` text doesn't occur exactly once in the captured source window, if it adds more than 4 lines, or if it **introduces** imports, `eval`/`exec`, subprocess, file, network or environment access, deserialization or reflection (`shared/edits.py`). `btm fix` re-checks the same rules locally.
4. Every string is re-checked for PII.

**Crash storms.** Before calling the model, the handler looks for a diagnosis to reuse. The candidate must:
- be from the agent,
- be no older than `BTM_DIAGNOSIS_REUSE_MINUTES` (default 30),
- belong to an unresolved crash with the same fingerprint.

If one exists, it is copied with the new crash ID and `reused_from` set. A thousand failed checkouts from one bug therefore cost one model call. Resolved crashes are never reused, so a recurrence after a fix gets a fresh diagnosis that cites the prior incident.

**Fix edits** come from the model when it proposes an applicable edit (`fix_edits_source: "AGENT"`). Otherwise, the matching rule's validated edit is used, but only when the rule agrees on the category (`"RULES"`).

Prior incidents ("Seen before") come from a deterministic `FingerprintIndex` query rather than the model:

```
fingerprint = sha256(exception type | innermost app file:function)[:16]
```

## Capture when the API is busy

The middleware posts each scrubbed crash to `POST /crashes`. On 429/502/503/504 it retries once after 0.3–1.2 s of jitter. If the API still refuses, or is unreachable (then a 30 s breaker skips it for later crashes), the crash is written to `BTM_CAPTURE_DIR` and the service still answers 500 with the crash ID. A background task re-sends what this process spooled on a growing schedule (about 7 minutes in all) and deletes each bundle once accepted. Anything else in the folder waits for `btm flush`, which re-checks it with the PII detector first (ADR-12, ADR-16).

## Developer loop

```text
btm list → btm inspect <id> → btm replay <id>            (✗ REPRODUCED, exit 1)
        → btm fix <id>          (shows the diff, asks, applies; never commits)
        → rebuild → btm replay <id>                       (✓ PASSING, exit 0)
        → btm resolve <id> --summary "…"                  (replays again, then SendTaskSuccess)
        → btm regress                                     (every resolved crash, replayed against HEAD)
        → btm pin <id>          (scrubbed bundle → regressions/, PII-checked; commit it)
        → CI: btm regress --bundle-dir regressions        (no AWS needed)
```

## Operating it

The `BugTimeMachine` CloudWatch dashboard and its alarms are defined in `infra/btm_infra/observability.py`.

| Alarm | Fires when | What it means |
|---|---|---|
| `btm-pii-blocked` | `PiiBlocked ≥ 1` in 5 min | Layer 2 caught a value layer 1 missed. The snapshot is already deleted. Add the pattern to `shared/scrubber.py` together with a fuzz case |
| `btm-pipeline-failed` | an execution fails or times out | Check the execution's event history: logs leave out data, so crash ids and task tokens stay out of CloudWatch |
| `btm-agent-fallback-high` | > 50 % rule-based diagnoses in 2 of 3 periods | Bedrock model access, quota or throttling. Crashes are still diagnosed (rules), just less specifically |
| `btm-lambda-errors` | any unhandled Lambda error | Powertools logs carry the `crash_id` correlation key |

Alarms notify an SNS email topic only when the stack is deployed with `-c btmAlarmEmail=…` (`BTM_ALARM_EMAIL` for `make aws`). Without it they still show on the dashboard and cost nothing extra to wire up.

Every pipeline Lambda adds `crash_id` to all of its log lines (`logger.append_keys`) and as an X-Ray annotation. Given a crash id from the dashboard or `btm list`, you can search for:

- **its logs:** CloudWatch Logs Insights, `filter crash_id = "crs_…"`.
- **its traces:** X-Ray, `annotation.crash_id = "crs_…"`.
