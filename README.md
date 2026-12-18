# Bug Time Machine

Bug Time Machine captures unhandled FastAPI crashes, strips personal data **inside your app process** before anything is sent to AWS, runs a second PII check at rest, diagnoses the bug from your runbooks (or deterministic rules when Bedrock quotas are blocked), and refuses to close an incident until your local replay actually passes.

**The winter sale story:** at my fictional store (Kurta & Co.), a coupon crashes checkout. Skipping the discount makes the endpoint return HTTP 200 again, except it quietly overcharges shoppers by ₹229.80. Two different decimal fixes both restore the promised ₹2,068.25 winter cart — so are they both safe to ship?

[Try the recorded checkout](https://d3mmqpd155h0c0.cloudfront.net/) · [Inspect all 100 cases](dashboard/demo/matrix.json) · [Download the first failing case](https://d3mmqpd155h0c0.cloudfront.net/demo/newyear15.zip)

I replayed **50 synthetic baskets × 2 holiday offers** against two local builds. An independent [store policy](shared/promotions.json) computes expected receipts in integer paise. Both builds use `Decimal`; the only difference is how they round a discount that lands on exactly half a paisa.

| Measured local result | Build A (half-even) | Build B (half-up) |
|---|---:|---:|
| HTTP 200 | 100/100 | 100/100 |
| Receipts matching the policy | 85/100 | 100/100 |
| WINTER10 · two shirts and a mug | ₹2,068.25 | ₹2,068.25 |
| NEWYEAR15 · one mug | ₹350.55 | ₹350.54 |
| Regression exit for the downloaded mug | 1 | 0 |

Here's why: the mug costs ₹349.50, so a 15% discount is ₹52.425. Store policy promises half-up rounding (₹52.43), while half-even rounds down to ₹52.42. In 3 of the 15 failing baskets, tax also shifted by one paisa. No real customers or payments were involved.

**Swap the build and check again:** in the [dashboard](https://d3mmqpd155h0c0.cloudfront.net/), open *See release results* and click *Change B · test a hoodie*. For this control test I tweaked B in a disposable copy to apply demo GST before the discount. Build A matched ₹1,591.94 on the single hoodie while changed B returned ₹1,618.92 (+₹26.98), and A still failed 15 of the original cases. You can [inspect the control results](dashboard/demo/hoodie.json) or [download the hoodie test](https://d3mmqpd155h0c0.cloudfront.net/demo/hoodie.zip).

**Check your own run:** upload a generated `matrix.json` or `hoodie.json` using *Open local JSON*. The browser verifies the full set of cart IDs, policy revision, independent prices, receipt math, and summaries. It can clear either candidate, both, or neither, and clears the verdict on invalid files. Keep in mind the browser can't verify who produced the file and only supports these two synthetic suites — use a trusted runner for real release decisions.

**Reproduce locally:** with Python 3.12 (plus Node.js for the dashboard tests), run `make install && make sale-check` from the repo root. It exits 0 only if the intentional bugs are caught and the fixed build passes. See [Try the download](#try-the-download) for manual replay steps.

**AWS check (Dec 18):** for a fresh one-mug incident on AWS, the CLI rejected Build A, the API rejected a status-only resolve with HTTP 422, Build B released the same Step Functions execution, and I confirmed the S3 post-mortem was written. Full timeline and limits: [docs/evidence.md](docs/evidence.md#new-year-release-check).

![Recorded from the live deployment: a test crash is sent, scrubbed, checked, diagnosed and parked for a fix within seconds, and the dashboard notes that the same bug was fixed earlier](docs/img/dashboard-live.gif)

### How it works in 4 steps

When a FastAPI service raises an unhandled exception, the middleware scrubs the request and traceback in-process, uploads the scrubbed bundle to S3, and kicks off a Step Functions pipeline:

1. **Second PII check:** an independent detector scans the stored snapshot and deletes it if anything slipped through.
2. **Diagnosis:** with Bedrock model access enabled, a Strands agent diagnoses the crash using a Knowledge Base on S3 Vectors. When quotas block inference, it falls back to deterministic rules (the live AWS runs below used rules).
3. **Replay-gated fix:** the workflow pauses. You run `btm replay <crash-id>` against your local service (redacted fields get synthetic replacements), patch the bug, and run `btm resolve` — which replays again and only releases the pipeline if the replay passes.
4. **Post-mortem:** a markdown post-mortem is written to S3 and queued for KB ingestion (retrieval depends on successful ingestion and model quotas).

**AWS stack:** Amazon Bedrock (Strands agent + Knowledge Base on S3 Vectors with Titan embeddings), Step Functions, Lambda (arm64), API Gateway, DynamoDB, S3, Secrets Manager, CloudWatch, X-Ray, and CloudFront — all managed with CDK. Everything lives in one region (`ap-southeast-2` / Sydney by default; override with `BTM_REGION`). Since personal data is scrubbed inside your app, the region doesn't change what AWS sees.

**Jump to:** [Try it](#try-it-in-2-minutes) · [Why](#why-this-matters-during-the-winter-sale) · [Evidence](#evidence) · [Architecture](#architecture) · [PII protection](#two-layers-of-pii-protection) · [Quick start](#quick-start-local-no-aws) · [Planted bugs](#planted-bugs) · [Deploy](#deploy-to-aws) · [CLI](#cli) · [CI regressions](#production-crashes-as-ci-regression-tests) · [HTTP API](#http-api) · [Dashboard](#dashboard) · [Testing](#testing)

## Try it in 2 minutes

| If you have | Run | What you'll see |
|---|---|---|
| Just a browser | Open **[https://d3mmqpd155h0c0.cloudfront.net/](https://d3mmqpd155h0c0.cloudfront.net/)** (S3 + CloudFront), or run `python3 -m http.server -d dashboard 8790` and visit `http://127.0.0.1:8790/?demo` | The real dashboard replaying recorded, scrubbed crashes locally in your browser. Test-crash buttons work, nothing leaves your machine, and diagnoses are rule-based. |
| Python 3.12 (no AWS or Docker) | `make install && make demo-offline` | Three planted bugs captured with PII scrubbed in-process, replayed (✗ 500), patched in a temp copy, replayed again (✓ 200), then turned into a regression suite. |
| Dashboard without AWS | `make install && make preview`, then open the printed URL | The dashboard wired to a local stand-in API with recorded, scrubbed crashes and rule-based diagnoses. Test-crash buttons work. |
| An AWS account | `make aws && make up && make dashboard` | The live pipeline. Click *Send a test crash*: each bug stops at `AWAITING_FIX` with a diagnosis, and the PII canary ends `PII_BLOCKED` with its snapshot deleted. |
| Ten minutes to read | [Evidence](#evidence) | Every measured number and the exact check behind it. |

Run `make` with no arguments to see a quick list of all main targets.

## Why this matters during the winter sale

In the demo, Kurta & Co. launches a year-end discount. Full-price orders keep working, so only shoppers applying a coupon hit the crash — and on-call just needs to see what failed requests have in common.

Because the scrubbed bundle keeps coupon codes and cart quantities, replaying it locally immediately exposes the bug: multiplying a `Decimal` price by a `float` discount. The fix switches to `Decimal` arithmetic and rounds to the nearest paisa. Once it's fixed, that exact checkout can live in CI as a regression test so the next sale doesn't break the same way.

## Winter sale readiness

After `make install`, run `make sale-check`. It boots original and patched services on loopback ports `8100–8106`, captures synthetic failures, verifies the scrubbed bundles independently, and replays them against both versions. It also spins up a temporary fifth service that skips the coupon and a sixth that uses half-even rounding only for discounts — the check passes only if that control returns HTTP 200 *and* fails the expected price check. As a sanity check, it also injects a synthetic email into an in-memory copy to make sure the detector flags it. It exits nonzero on any failure and prints the path to the JSON report when done.

| Recorded local case | Original → patched | Response checks |
|---|---|---|
| WINTER10 | 500 → 200 | ₹194.75 discount, ₹2,068.25 total, INR |
| NEWYEAR15 · one mug | 200 on both candidates | ₹52.425 rounds to ₹52.43 off; only half-up returns ₹350.54 |
| Payment verification | 500 → 200 | Exact challenge echoed back |
| Festive refund | 500 → 200 | ₹1,299.00 initiated via UPI |
| [Gift desk](scripts/gift_service.py) | 500 → 200 | 1,200 gifts require 2,400 sheets |

The gift desk is a second FastAPI app with no matching diagnosis rule, showing that capture and replay work across services (it doesn't test automatic diagnosis or real payments). See the [recorded results](dashboard/demo/sale-check.json).

## Evidence

Measured against the live stack in `ap-southeast-2` on Dec 17, 2026. Bedrock model quotas were still pending approval, so these runs used rule-based diagnosis:

| Metric | Result |
|---|---|
| Crash → replay-verified fix | 12 s, 18 s, 27 s, and 41 s across four end-to-end runs |
| PII left in the stored copy of a real crash | 0 raw values (6 redacted) |
| Devanagari-digit phone sent straight to the API | Blocked by Layer 2, snapshot deleted |
| Crash storms (Lambda concurrency limit 10) | 100 crashes in 4 bursts of 25: all 100 delivered, 0 lost ([details](docs/evidence.md)) |
| First request after a cold start | 2.6 s (down from 4.3 s at 256 MB) |

Covered by the offline test suite (515 Python tests and 16 JavaScript tests, excluding the live AWS eval):

| Claim | How it's checked |
|---|---|
| Scrubber doesn't leak the PII it targets | `make fuzz`: 7 properties × 10,000 cases, including percent-encoded and Unicode-disguised values. 0 leaks; safe values (`₹` amounts, GSTINs, order IDs) stay untouched |
| Every planted bug fails before patching and passes after | `test_bugs.py`, `make demo-offline` |
| Lambdas and the state machine agree on event shapes | `test_pipeline_contract.py`, built from the synthesized ASL |
| Every AWS API call in code has matching IAM permission | `test_every_aws_call_in_the_code_is_granted` |
| Suggested fixes can't introduce imports, `eval`, subprocess, file, or network access | Validated in the Lambda and again in `btm fix` |
| Agent integration works with the real Strands SDK | `test_agent_strands_integration.py` runs Strands with only the Bedrock stream scripted |

For methodology and remaining checks (coverage, `cdk-nag`, retrieval, benchmarks), see [docs/evidence.md](docs/evidence.md).

## Architecture

![How a crash moves: captured and scrubbed in your app, checked again in AWS, diagnosed from your runbooks on Bedrock, replayed and fixed by you, and closed only when the replay passes](docs/img/flow.png)

In detail:

```mermaid
flowchart LR
    subgraph Local["Developer machine / service host"]
        APP["checkout-orders<br/>FastAPI + BtmCaptureMiddleware<br/>(Layer 1 scrub)"]
        CLI["btm CLI<br/>list · inspect · replay · resolve"]
        DASH["Dashboard<br/>(static HTML)"]
    end

    subgraph AWS["AWS · one region (BTM_REGION) · BtmStack"]
        API["HTTP API<br/>btm-http-api"]
        ING["λ btm-ingest<br/>API + task-token parking"]
        S3C[("S3 crash snapshots<br/>crashes/&lt;id&gt;.json · 7-day expiry")]
        DDB[("DynamoDB BtmCrashes<br/>StatusCreatedIndex · FingerprintIndex")]
        subgraph SFN["Step Functions · btm-crash-pipeline"]
            V["VerifyPII"] --> C{"PiiVerdict"}
            C -- CLEAN --> D["DiagnoseWithAgent"]
            C -- otherwise --> B["MarkPiiBlocked → DeleteBlockedSnapshot → PII_BLOCKED"]
            D -- error --> F["DeterministicFallbackDiagnosis"]
            D --> W["WaitForFixVerification<br/>waitForTaskToken (48 h)"]
            F --> W
            W --> P["SyncPostMortem"]
        end
        VP["λ btm-verify-pii<br/>(Layer 2, fail-closed)"]
        DA["λ btm-diagnose-agent<br/>Strands Agent + search_runbooks tool"]
        SP["λ btm-sync-postmortem"]
        KB["Bedrock Knowledge Base<br/>Titan Embed v2 · 1024-d"]
        VEC[("S3 Vectors<br/>btm-runbooks-index")]
        S3K[("S3 KB docs<br/>runbooks/ · postmortems/")]
        LLM["Bedrock model<br/>(global.anthropic.claude-sonnet-4-6)"]
    end

    APP -- "scrubbed CrashReport" --> API --> ING
    ING --> S3C & DDB
    ING -- StartExecution --> V
    V -.-> VP
    D -.-> DA
    F -.-> DA
    DA -- Retrieve --> KB --> VEC
    DA -- Converse --> LLM
    W -.-> ING
    P -.-> SP
    SP -- "postmortems/&lt;id&gt;.md" --> S3K
    SP -- StartIngestionJob --> KB
    S3K --> KB
    CLI -- "payload / resolve" --> API
    CLI -- "replay (x-btm-replay: 1)" --> APP
    DASH --> API
```

| Part | Service |
|---|---|
| Crash capture API | API Gateway HTTP API → `btm-ingest` (Python 3.12, arm64) |
| Snapshot storage | S3 (SSE-S3, TLS-only, 7-day lifecycle) + DynamoDB (`BtmCrashes`, 30-day TTL) |
| Orchestration | Step Functions Standard, X-Ray tracing, logs without execution data |
| PII Layer 2 | `btm-verify-pii`: independent detector, fail-closed |
| Diagnosis | `btm-diagnose-agent`: Strands `Agent` + `BedrockModel(region_name=BTM_REGION)` + `@tool search_runbooks` wrapping `bedrock-agent-runtime.retrieve` |
| Knowledge Base | Bedrock Knowledge Base on **S3 Vectors** (`float32`, 1024-d, cosine; Bedrock text and metadata marked non-filterable) |
| Learning loop | `btm-sync-postmortem` writes `postmortems/<crash_id>.md` and triggers `StartIngestionJob` |
| Observability | Powertools logs, metrics, and traces; X-Ray; CloudWatch dashboard `BugTimeMachine`; four alarms (below) |

The four alarms are `btm-pii-blocked` (Layer 2 flagged something), `btm-pipeline-failed`, `btm-agent-fallback-high` (Bedrock degraded), and `btm-lambda-errors`. Export `BTM_ALARM_EMAIL` before running `make aws` if you want email notifications. Time from crash to replay-verified fix is also tracked as a metric and shown in both `btm resolve` and the dashboard.

![Live CloudWatch widgets from the deployed stack: crash funnel, pipeline executions and diagnosis source as totals over 12 hours](docs/img/cloudwatch-live.png)

*Pulled from the live `BugTimeMachine` dashboard with `aws cloudwatch get-metric-widget-image`. All diagnoses in this window used rules while Bedrock access was pending; executions that are neither succeeded nor failed are parked on `waitForTaskToken` waiting for a fix.*

## Two layers of PII protection

1. **Layer 1, in-process (`shared/scrubber.py`):** a deterministic, idempotent scrubber that runs before anything leaves your app. It handles:
   - Emails, Indian and international phone numbers (`+91 98765 43210`, `09876543210`, `0091…`), JWTs, and bearer tokens.
   - PAN, Aadhaar-like 12-digit numbers, card numbers (13–19 digits, no Luhn check so it intentionally over-redacts), UPI IDs, and IPv4/IPv6 addresses.
   - Sensitive query params and body keys (`password`, `token`, `otp`, and similar).
   - Disguised variants: percent- or `+`-encoded values (form bodies, redirect URLs), full-width or Devanagari digits, no-break spaces, and zero-width characters.
   - Headers via an **allowlist**: a small safe set is kept, `authorization`/`cookie`/`x-api-key` and similar are redacted, and everything else is dropped.

   Order IDs, SKUs, coupon codes, timestamps, PIN codes, GSTINs, and rupee amounts like `₹1,299.00` are intentionally preserved so replays still reproduce the bug.
2. **Layer 2, at rest (`shared/detector.py` in `btm-verify-pii`):** a separately written detector with broader patterns re-scans every stored snapshot, including dict keys. Any match, parse failure, schema mismatch, or size violation produces `PII_BLOCKED` and deletes the S3 object. The *Crash with personal data* button (scenario `pii-canary`) tests this path by intentionally bypassing Layer 1 and sending raw synthetic PII.

Redacted values are replaced with typed placeholders (`[REDACTED:EMAIL]`). During replay, each placeholder gets swapped for a fixed synthetic value (`replay.user@example.com`, `+919000000000`, etc.) so the request stays valid. Post-mortems are built purely from DynamoDB fields and re-scanned before going into the Knowledge Base.

Hooking capture into a FastAPI app takes two lines:

```python
from shared.capture import BtmCaptureMiddleware

app.add_middleware(BtmCaptureMiddleware, **BtmCaptureMiddleware.settings_from_env())
```

## Quick start: local, no AWS

Fastest way to see the whole loop:

```bash
make install && make demo-offline
```

This starts the buggy service, triggers all three crashes, replays each scrubbed bundle with `btm` (✗ 500), applies the 2-line patches in a temp copy, and replays again (✓ 200). Your repo files aren't touched.

If you'd rather run it step by step (Python 3.12+; Docker is optional):

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

ruff check .
pytest -v
```

With `BTM_API_URL` unset, capture runs in **offline file mode** and saves scrubbed bundles to `.btm/crashes/`:

```bash
docker compose -f services/demo_app/docker-compose.yml up --build -d     # http://localhost:8000
# or without Docker:
PYTHONPATH=.:services/demo_app uvicorn demo_app.main:app --port 8000

curl -s -i -X POST http://localhost:8000/checkout -H 'content-type: application/json' \
  -d '{"customer":{"name":"Priya Sharma","email":"priya.sharma@example.in","phone":"+91 98765 43210","pan":"ABCDE1234F"},
       "items":[{"sku":"TSHIRT-BLK-M","qty":2},{"sku":"MUG-STEEL","qty":1}],"coupon_code":"WINTER10",
       "payment":{"method":"CARD","card_number":"4111 1111 1111 1111","upi_id":null}}'
# HTTP/1.1 500 · x-btm-crash-id: crs_...

btm replay <crash-id> --bundle-dir .btm/crashes --target http://localhost:8000   # ✗ REPRODUCED, exit 1
patch -p1 < services/demo_app/fixes/checkout-gst-decimal.patch                  # apply the 2-line fix
# restart the service (or rebuild the container), then:
btm replay <crash-id> --bundle-dir .btm/crashes --target http://localhost:8000   # ✓ PASSING, exit 0
patch -R -p1 < services/demo_app/fixes/checkout-gst-decimal.patch               # revert for the next run
```

## Planted bugs

The demo app is the checkout/orders API for a fictional Indian apparel store. Each planted bug returns 500 until you apply its 2-line patch from `services/demo_app/fixes/`:

| Scenario id | Request | Exception | Fix | After patching |
|---|---|---|---|---|
| `checkout-gst-decimal` | `POST /checkout` with coupon `WINTER10` / `NEWYEAR15` | `TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'` | `Decimal(str(rate))` + quantize `ROUND_HALF_UP` | `200`, total `2068.25` (winter cart) or `350.54` (New Year mug) |
| `payment-webhook-unsigned-ping` | `POST /webhooks/payments` `{"event":"webhook.verify"}` (no signature) | `KeyError: 'x-pg-signature'` | respond to the verify ping before reading the signature | `200`, challenge echoed |
| `refund-rupee-string` | `POST /orders/ORD-2026-000418/refund` `{"amount":"₹1,299.00"}` | `decimal.InvalidOperation` | strip `₹`, `Rs.`, and commas before calling `Decimal()` | `200`, refund `RFD-ORD-2026-000418-129900` |
| `pii-canary` | Dashboard's *Crash with personal data* button (skips Layer 1 on purpose) | — | — | Ends `PII_BLOCKED`, snapshot deleted |

After a live crash, the normal loop is: `btm replay` (✗) → `btm fix` (review diff, hit `y`) → rebuild → `btm replay` (✓) → `btm resolve`. From there, the resolved crash is automatically part of `btm regress`.

## Checking Bedrock access

Once deployed, run `make bedrock-probe`. It reads the deployed diagnosis model using your configured AWS profile and sends a tiny inference prompt, an embedding call, and a checkout runbook query (may incur a small AWS charge). It makes no changes and exits nonzero if any check is still pending.

When inference is throttled, the pipeline falls back to rules. Once Titan embeddings are enabled, run `.venv/bin/python scripts/btm_aws.py seed` to ingest the runbooks, re-run the probe, and verify live diagnosis sources and citations before depending on them.

## Deploy to AWS

You'll need AWS credentials, Docker, Node.js, and model access in your BTM region (default `ap-southeast-2`; set `BTM_REGION` to override) for **Titan Text Embeddings V2** and a Claude Sonnet model (Nova Pro works as a backup). Then:

```bash
npm install -g aws-cdk@2.1150.0
make aws                    # runs python scripts/btm_aws.py all
make up                     # starts demo service on :8000 wired to the live API
source .venv/bin/activate   # puts `btm` on your PATH
btm doctor && btm dashboard
```

`make aws` runs `scripts/btm_aws.py all`, which executes these steps in order (you can run any step solo with `python scripts/btm_aws.py <step>`, and failures print a one-line fix):

| Step | What it does |
|---|---|
| `preflight` | Checks AWS credentials, model access, and CDK bootstrap; picks the first responding Claude profile (falls back to Nova Pro) |
| `deploy` | Builds arm64 Lambda bundles, smoke-imports them (`scripts/check_bundles.py`), and deploys `BtmStack` |
| `seed` | Uploads `runbooks/`, indexes them, and tunes the relevance threshold so each planted bug finds its runbook |
| `configure` | Writes `btm` CLI config from the stack outputs |
| `smoke` | Confirms the PII canary is blocked/deleted and a real bug gets diagnosed |
| `report` | Read-only summary of measured numbers saved to `.btm/event-report.md` |
| `reset --yes` | Clears crash history before a demo while keeping the stack, runbooks, and seeded post-mortems |
| `teardown --yes` | Deletes everything (`RemovalPolicy.DESTROY` on all buckets, tables, indices, and log groups) |

Even without Bedrock access, `make aws` still deploys cleanly — diagnoses simply use rules with no runbook citations. Use `make aws-access` to check what's still pending at AWS, and `make aws-upgrade` to wait for approval, re-run the rollout, and confirm diagnoses switch over to the agent.

Every `cdk synth` runs cdk-nag `AwsSolutions` checks. Intentional exceptions are documented in `infra/btm_infra/nag.py`, and any new finding breaks the deploy. To deploy manually instead: run `python scripts/build_lambdas.py && cdk deploy BtmStack --outputs-file cdk-outputs.json`, then sync `runbooks/` to the docs bucket and trigger a Knowledge Base ingestion job.

## CLI

`make install` installs `btm` into `.venv/bin`. Run `source .venv/bin/activate` once per shell to invoke it directly:

```text
btm configure --api-url <url> [--api-token <token>]        # ~/.config/btm/config.toml (mode 0600)
btm doctor                                                 # config, region, token, stuck pipeline, agent vs fallback, target, stale container
btm list [--status AWAITING_FIX] [--limit 20] [--group]    # --group collapses repeats into one row per bug
btm inspect <crash-id>                                     # diagnosis, citations, "seen before", history
btm replay <crash-id> [--target http://localhost:8000] [--bundle-dir .btm/crashes] [--expect-failure]
btm fix <crash-id> [--repo .] [--dry-run] [--yes]          # AI suggests, you approve; never commits
btm resolve <crash-id> --summary "..." [--commit <sha>]    # replays first; refuses unless passing
btm regress                                                # replays every resolved crash against current build
btm pin <crash-id> [--dir regressions]                     # saves scrubbed request as a regression bundle (PII-checked)
btm regress --bundle-dir regressions                       # offline/CI: replay all pinned bundles
btm trigger <scenario-id>
btm flush [--dir .btm/crashes] [--dry-run] [--keep]        # uploads crashes spooled while API was down/throttled (PII-checked)
btm up | btm down                                          # manages the demo container wired to the configured API
btm dashboard                                              # serves dashboard/ and opens it connected
```

All commands support `--json`. Exit codes:

| Code | Meaning |
|---|---|
| `0` | OK, or replay passed |
| `1` | Replay still fails (or `btm fix` declined) |
| `2` | Usage error |
| `3` | Config or auth problem |
| `4` | Not found |
| `5` | Invalid state |
| `6` | API error |
| `7` | Replay target unreachable |
| `8` | Wait timeout |
| `9` | Payload blocked by PII verification |
| `10` | Fix not applicable |

### Verify a business result

`btm replay`, `resolve`, and `regress` all require HTTP 2xx to pass — redirects or client errors fail. For `checkout-orders` `POST /checkout`, the CLI also requires HTTP 200 along with `discount`, `gst`, `currency`, and `total` matching the [versioned store policy](shared/promotions.json). That policy covers INR, three catalog items, quantities 1–10 per line, and `WINTER10` or `NEWYEAR15`; unsupported checkouts fail as unverified. Other services keep their own response checks. Passing conflicting flags fails before the replay even runs.

New captures on the updated API save the expected receipt and policy version with the incident. `resolve` sends only the four observed pricing fields plus version as price evidence, and the API checks them before firing the Step Functions callback. Make sure you deploy the updated handler and CLI together — older captures don't have a saved approval, so capture a fresh crash to test protected resolution.

You can also pass explicit assertions using the shell vars printed by the offline demo (with the patched service running locally):

```bash
btm replay "$CRASH_ID" --target http://127.0.0.1:8000 --bundle-dir "$WORK/crashes" \
  --expect-status 200 --expect-json '{"discount":"194.75","total":"2068.25","currency":"INR"}'
```

`--expect-json` checks exact top-level fields and types while ignoring extra fields. `--expect-failure` expects a 5xx when reproducing a crash. The API rejects any passing claim backed by a non-2xx status. Note that the API trusts the authenticated CLI's reported values and can't attest which local binary generated them.

Only loopback origins are allowed for replay targets. Still, wire your local service to sandbox payment and notification backends — a loopback process can make outbound calls.

### Try the download

After `make install`, unzip [newyear15.zip](dashboard/demo/newyear15.zip) into an empty folder and pass the full path to its extracted `cases` directory to test both loopback candidates automatically:

```bash
BTM_CASE_DIR=/path/to/extracted/cases make sale-check
```

That New Year case comes from the scrubbed winter fixture and carries a local sample ID (the live AWS execution has its own). For the earlier coupon-bypass test, grab [winter10.zip](dashboard/demo/winter10.zip).

To replay manually, point the CLI at a compatible disposable local sandbox serving `POST /checkout` (with external integrations disabled), replacing the path and port as needed:

```bash
.venv/bin/btm regress --bundle-dir /path/to/extracted/cases --require-expectations --target http://127.0.0.1:8000
```

Want a ready-made pair of local candidates? Run `make sale-check`, note the work directory it prints (it stops its temp servers afterward), set `WORK` to that path, and start one candidate at a time from the repo root:

```bash
WORK=/path/to/printed/work-directory
BTM_CAPTURE_ENABLED=false PYTHONPATH="$PWD:$WORK/even" .venv/bin/python -m uvicorn demo_app.main:app --host 127.0.0.1 --port 8000
# Stop that server, then try the corrected build:
BTM_CAPTURE_ENABLED=false PYTHONPATH="$PWD:$WORK/fixed/services/demo_app" .venv/bin/python -m uvicorn demo_app.main:app --host 127.0.0.1 --port 8000
```

On the New Year mug, half-even exits `1` and half-up exits `0` (exit `7` means nothing is listening on that port). The coupon-bypass control runs from `$WORK/control`, and the changed B build runs on port `8106`. Pass `BTM_HOODIE_DIR` pointing at the extracted `hoodie.zip` cases folder to verify A exits `0` and changed B exits `1`.

`make sale-check` also writes `boundaries.json` (16 receipts per original build plus 5 policy rejection checks), `policy.sha256`, `builds.sha256`, `matrix.json`, and the New Year ZIP inside the work directory. The dashboard serves reviewed copies from `dashboard/demo/`.

### Production crashes as CI regression tests

Keep expected values independent of the build you're testing. The example [WINTER10 expectation](shared/winter10.json) only applies to that cart, so swap in your own crash ID and reviewed fields for both `resolve` and `pin`:

```bash
expected=$(cat shared/winter10.json)
btm pin "$CRASH_ID" --dir regressions --expect-status 200 --expect-json "$expected"
btm regress --bundle-dir regressions --require-expectations --target http://localhost:8000
```

For an offline capture, add `--from-bundle "captures/$CRASH_ID.json"` to `btm pin`. Keep the scrubbed JSON alongside its versioned `.expect` file (which stores the snapshot SHA-256). Both files are scanned for PII on save and load — still give them a quick review before committing or sharing.

In strict mode (`--require-expectations`), missing/invalid expectations or modified snapshots fail the run. Plain `btm regress --bundle-dir` uses saved `.expect` files when present, and routes outside the protected checkout (plus older bundles without expectations or API-only regression) check HTTP success alone.

## HTTP API

All routes require the `x-btm-token` header.

| Route | Purpose |
|---|---|
| `POST /crashes` | Ingest a scrubbed `CrashReport` → `202 {crash_id, execution_arn}` |
| `GET /crashes?status=&limit=` | List crashes (GSI queries, never a table scan) |
| `GET /crashes/{crash_id}` | Fetch record, diagnosis, and history (task token omitted) |
| `GET /crashes/{crash_id}/payload` | Fetch scrubbed snapshot after Layer 2 passes, SHA-256 checked |
| `POST /crashes/{crash_id}/resolve` | Submit replay evidence + fix commit → `SendTaskSuccess`; `202` returns `time_to_resolve_seconds` |
| `POST /demo/trigger/{scenario_id}` | Send a recorded demo scenario through the pipeline |

## Dashboard

```bash
btm dashboard        # serves dashboard/ on :8787 and opens it connected (token passed via URL fragment)
make preview         # offline: real scrubbed fixtures + rule-based diagnoses, no AWS needed
```

Deep links: `?crash=<id>` jumps straight to an incident, and `&view=payload` opens the raw-vs-scrubbed comparison.

Adding `?demo` runs completely serverless: `dashboard/demo.js` steps through `dashboard/demo/data.json` (generated by `make demo-data` using the same scrubber and rules as `make preview`), advancing one pipeline stage per poll. It works on any static host and enables itself automatically when no API is configured. The hosted copy lives at https://d3mmqpd155h0c0.cloudfront.net/ (deployed via `python scripts/btm_aws.py demo-site` as the `BtmDemoSite` private S3 + CloudFront stack). `.github/workflows/pages.yml` can also publish it to GitHub Pages manually.

What you see:
- **Grouped incidents:** crashes with the same fingerprint and status collapse into a single row with a count, so a storm still looks like one bug.
- **Full context per crash:** pipeline stage, diagnosis, suggested edit, copyable `btm replay` command, and the exact scrubbed payload stored in S3.
- **Test crash buttons:** four buttons that send recorded store crashes through the live pipeline, including the PII canary that has to be blocked.

Screenshots from the live deployment:

![A resolved crash with its post-mortem and the time from crash to verified fix](docs/img/dashboard-resolved.png)

| Refund bug, waiting for a fix | Crash with personal data, blocked |
|---|---|
| ![Refund crash awaiting a fix, with its diagnosis](docs/img/dashboard-awaiting-fix.png) | ![A crash carrying raw personal data, blocked by Layer 2 and its stored copy deleted](docs/img/dashboard-pii-blocked.png) |

## Repository layout

```text
shared/                 scrubber, detector, models, replay, edits, capture middleware
services/demo_app/      FastAPI checkout-orders service, Dockerfile, compose, fixes/*.patch
lambdas/                ingest · verify_pii · diagnose_agent · sync_postmortem
infra/                  CDK app (BtmStack), state machine, IAM helpers, CloudWatch dashboard + alarms
runbooks/               6 seed runbooks and post-mortems + Bedrock metadata sidecars
cli/btm_cli/            btm CLI (Typer + Rich + httpx)
dashboard/              static dashboard
scripts/                btm_aws.py (deploy/seed/smoke/report) · build_lambdas.py (arm64 bundling)
                        offline_demo.sh · dashboard_preview.py · event_report.py
docs/                   architecture, security model, design decisions, evidence
tests/                  scrubber, detector, demo app, Lambdas (moto), CLI (respx), CDK assertions
```

## Testing

```bash
make lint typecheck test     # ruff, mypy --strict, pytest (no AWS)
make fuzz                    # 10,000-example randomized scrubber fuzzing
make synth                   # offline cdk synth with a dummy account
make cfn-lint                # synth + CloudFormation lint
make bench                   # capture middleware overhead, success vs crash path
make all                     # everything CI checks except the offline demo
make demo-offline            # three bugs end to end: capture → scrub → replay 500 → patch → 200 → regress
make eval                    # live diagnosis eval after deploy → .btm/eval-report.md
```

The whole test suite runs offline:
- **Scrubber & detector:** matrix cases, false-positive guards, idempotence, and property-based fuzzing.
- **Demo app:** every planted bug fails before patching and passes after.
- **Lambda handlers:** S3, DynamoDB, and Secrets Manager run under `moto`; Step Functions and Bedrock are faked.
- **CLI:** exit-code contracts for `replay`, `resolve`, `fix`, `regress`, and `doctor` via `respx`.
- **CDK assertions:** IAM, S3 Vectors, state machine, alarms, and a check that every dashboard metric is actually emitted by a Lambda.
- **Pipeline contract:** all four Lambdas chained through the synthesized state machine's `Parameters` and `ResultPath`.
- **Agent safety:** prompt-injected edits, hallucinated citations, and PII echoed by the model are dropped or redacted.
- **Dashboard demo backend:** `node --test tests/js/` verifies `?demo` matches the real API (status progression, payloads, refusals).

More background: [docs/architecture.md](docs/architecture.md), [docs/security.md](docs/security.md), and [docs/decisions.md](docs/decisions.md).

## License

MIT — see [LICENSE](LICENSE).
