# Bug Time Machine

Imagine you’re buying two shirts and a mug during a winter sale. You apply a coupon and checkout crashes. A developer gets the page working again, but now the discount is gone. You’re about to pay **₹229.80 more** than the store promised.

**Bug Time Machine lets developers replay a crash and check whether the fix actually solved the customer’s problem.** It saves the details needed to recreate the problem, such as the items in your cart and the coupon you used. It removes sensitive details like your email and card number before sending the report to AWS.

In this example, replaying the crash means trying the same order on a test version of the shop. Bug Time Machine checks the new receipt against the store’s pricing rules. If the total is wrong, the bug stays open. The developer can save that order as a test for every future update.

The demo uses a fictional shop called Kurta & Co. All orders are simulated. No one was charged.

**[How I built Bug Time Machine on AWS](https://builder.aws.com/content/3NgWlGFnmnwzDM9X8uNnONJtjSt/how-i-built-bug-time-machine-on-aws-to-catch-bugs-that-developers-think-theyve-fixed)** · Read the story on AWS Builder Center.

[Watch the demo on YouTube (2:43)](https://youtu.be/IOodzMTelwE) · [Try the recorded checkout](https://d3mmqpd155h0c0.cloudfront.net/)

[Download MP4](https://raw.githubusercontent.com/PixelCode01/Bug-Time-Machine/main/docs/winter-hacks-charon.mp4) · [Captions](docs/winter-hacks-charon.srt) · [Inspect all 100 cases](dashboard/demo/matrix.json) · [Download the first failing case](https://d3mmqpd155h0c0.cloudfront.net/demo/newyear15.zip)

<details>
<summary>Find a section in this README</summary>

- [Try it](#try-it-in-2-minutes)
- [Why](#why-this-matters-during-the-winter-sale)
- [Evidence](#evidence)
- [Architecture](#architecture)
- [PII protection](#two-layers-of-pii-protection)
- [Quick start](#quick-start-local-no-aws)
- [Planted bugs](#planted-bugs)
- [Bedrock access](#checking-bedrock-access)
- [Deploy](#deploy-to-aws)
- [CLI](#cli)
- [CI regressions](#production-crashes-as-ci-regression-tests)
- [HTTP API](#http-api)
- [Dashboard](#dashboard)
- [Repository layout](#repository-layout)
- [Testing](#testing)

</details>

## Which fix would you ship?

I tried two fixes. Both brought the winter order back to **₹2,068.25**. But the New Year offer was about to go live. Would both fixes still charge the right price when the discount changed?

I ran 50 sample baskets through both offers on each version of the checkout service. Both versions reported success on all 100 orders. **Build A got 15 receipts wrong. Build B got all 100 right.**

I ran both builds locally. An independent [store policy](shared/promotions.json) calculates the expected receipt in whole paise. Both builds use `Decimal`. They differ only in how they round a discount that falls exactly halfway between two paise amounts.

| Measured local result | Build A (half-even) | Build B (half-up) |
|---|---:|---:|
| HTTP 200 (request succeeded) | 100/100 | 100/100 |
| Receipts matching the policy | 85/100 | 100/100 |
| WINTER10 · two shirts and a mug | ₹2,068.25 | ₹2,068.25 |
| NEWYEAR15 · one mug | ₹350.55 | ₹350.54 |
| Exit code for the downloaded mug regression test | 1 (failed) | 0 (passed) |

One mug explains the difference. It costs ₹349.50, so 15% off comes to ₹52.425. The store rounds a half paisa up, giving the shopper ₹52.43 off. Build A rounds to the nearest even last digit, so the discount comes to ₹52.42. The shopper pays one paisa extra. In 3 of the 15 failing baskets, the tax also shifted by one paisa.

### Try changing the winning build

Open the [dashboard](https://d3mmqpd155h0c0.cloudfront.net/), select *See release results*, then *Change B · test a hoodie*.

For this control test, I changed a disposable copy of B to calculate GST before applying the discount. I left the verifier alone. A got the hoodie price right at ₹1,591.94. The changed B returned ₹1,618.92, an extra ₹26.98. A still failed 15 of the original cases.

You can [inspect the control results](dashboard/demo/hoodie.json) or [download the hoodie test](https://d3mmqpd155h0c0.cloudfront.net/demo/hoodie.zip).

### Repeat the comparison locally

From the repository root, run `make install && make sale-check` with Python 3.12. The dashboard tests also need Node.js. The command exits with code `0` only when it catches the intentional bugs and the fixed build passes. See [Try the download](#try-the-download) for manual replay steps.

In the dashboard, choose *Open local JSON* and select the generated `matrix.json` or `hoodie.json`. The browser checks the full set of cart IDs, the policy revision, independently calculated prices, receipt arithmetic and summaries. Either build can pass, both can pass, or both can fail. An invalid file clears the verdict.

The browser supports only these two synthetic test suites and can’t verify who produced the file. Use a trusted runner for real release decisions.

### What happened on AWS

On December 18, I recorded a fresh incident with the New Year mug. The command-line tool (CLI) rejected Build A. I then tried to close the incident by sending only a success status to the API. It returned HTTP 422 and left the incident open.

Build B reported the correct receipt. The same Step Functions execution resumed, and I verified that the incident report was saved in S3. The [execution timeline](docs/evidence.md#new-year-release-check) includes the limits of this check.

The recording below shows a test crash moving through the live dashboard. The dashboard also flags that someone fixed the same bug before.

![Recorded from the live deployment: a test crash is sent, scrubbed, checked, diagnosed and parked for a fix within seconds, and the dashboard notes that the same bug was fixed earlier](docs/img/dashboard-live.gif)

## How it works in 4 steps

When a FastAPI service raises an unhandled exception, Bug Time Machine’s middleware removes sensitive values from the request and traceback **inside the app process**. It sends the cleaned bundle to the capture API, which stores it in S3 and starts an AWS Step Functions workflow.

1. **Check the stored copy.** A second, independent detector scans the snapshot for personally identifiable information (PII). If it finds any, the workflow deletes the snapshot.
2. **Find the likely cause.** A Strands agent uses Amazon Bedrock to search your runbooks, the guides your team uses to troubleshoot failures. A Knowledge Base backed by S3 Vectors indexes those guides. If quotas block inference, deterministic rules take over. The live AWS runs below used those rules.
3. **Test the fix.** The workflow pauses while you run `btm replay <crash-id>` against your local service. Replay substitutes synthetic values for redacted fields. Patch the bug and run `btm resolve`. It replays the request again and resumes the workflow only if the checks pass.
4. **Save the incident report.** The workflow writes a Markdown post-mortem to S3 and queues it for ingestion into the Knowledge Base. Future diagnoses can retrieve it once ingestion succeeds and model quotas allow it.

### AWS services

The AWS Cloud Development Kit (CDK) manages the stack. Amazon Bedrock provides the Strands agent’s model and the Knowledge Base on S3 Vectors with Titan embeddings. The stack also uses Step Functions, Lambda (arm64), API Gateway, DynamoDB, S3, Secrets Manager, CloudWatch, X-Ray and CloudFront.

The stack defaults to Sydney (`ap-southeast-2`). Set `BTM_REGION` to choose another region. The app scrubs the same fields before upload whichever region you choose.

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

Full-price orders keep working during the year-end sale at Kurta & Co. Only shoppers who use a coupon see the crash. The developer on call needs a way to spot what those failed orders have in common.

The scrubbed request keeps the coupon code and item quantities. Replaying it reveals that Python tried to multiply a `Decimal` price by a `float` discount rate. The fix uses `Decimal` arithmetic throughout and rounds to the nearest paisa. Saving the checkout as a regression test lets continuous integration (CI) check for the same bug on every change.

## Winter sale readiness

After `make install`, run `make sale-check`. A successful run means the checks caught the deliberate mistakes and the corrected service passed.

1. The script starts temporary services on local loopback ports `8100–8106`. It captures synthetic failures, independently verifies the scrubbed bundles and replays them against the original and patched services.
2. It tests deliberately flawed versions of checkout. The fifth service skips the coupon. The sixth uses half-even rounding only for discounts. Each control must return HTTP 200 and fail its expected price check. A separate version changes the order of the tax calculation for the hoodie test.
3. It inserts a synthetic email into an in-memory copy to confirm the detector catches it.

The script prints the JSON report path when it finishes. Any unexpected result gives a nonzero exit code.

| Recorded local case | Original → patched | Response checks |
|---|---|---|
| WINTER10 | 500 → 200 | ₹194.75 discount, ₹2,068.25 total, INR |
| NEWYEAR15 · one mug | 200 on both candidates | ₹52.425 rounds to ₹52.43 off; only half-up returns ₹350.54 |
| Payment verification | 500 → 200 | Exact challenge echoed back |
| Festive refund | 500 → 200 | ₹1,299.00 initiated via UPI |
| [Gift desk](scripts/gift_service.py) | 500 → 200 | 1,200 gifts require 2,400 sheets |

The gift desk is a second FastAPI app with no matching diagnosis rule, showing that capture and replay work across services (it doesn't test automatic diagnosis or real payments). See the [recorded results](dashboard/demo/sale-check.json).

## Evidence

I measured the following results on the live Sydney stack (`ap-southeast-2`) on December 17, 2026. Bedrock model quotas were pending approval, so these runs used rule-based diagnosis.

| Metric | Result |
|---|---|
| Crash → replay-verified fix | 12 s, 18 s, 27 s, and 41 s across four end-to-end runs |
| PII left in the stored copy of a real crash | 0 raw values (6 redacted) |
| Devanagari-digit phone sent straight to the API | Blocked by Layer 2, snapshot deleted |
| Crash storms (Lambda concurrency limit 10) | 100 crashes in 4 bursts of 25: all 100 delivered, 0 lost ([details](docs/evidence.md)) |
| First request after a cold start | 2.6 s (down from 4.3 s at 256 MB) |

The offline suite covers the following claims. It includes 515 Python tests and 27 JavaScript tests. The live AWS evaluation runs separately.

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

The app captures the failure. AWS stores the scrubbed request and tracks the incident. The developer runs the replay locally. In the diagram, follow `VerifyPII` to see where an unsafe snapshot gets deleted, or `WaitForFixVerification` to see where a clean one waits up to 48 hours for a fix.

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

### Monitoring

CloudWatch tracks the time from a crash to a replay-verified fix. You can see that metric in `btm resolve` and the dashboard. To receive email notifications, export `BTM_ALARM_EMAIL` before running `make aws`.

| Alarm | What happened |
|---|---|
| `btm-pii-blocked` | The second privacy check blocked a snapshot |
| `btm-pipeline-failed` | A workflow failed |
| `btm-agent-fallback-high` | Diagnoses are falling back to rules more often, which can indicate degraded Bedrock access |
| `btm-lambda-errors` | A Lambda function reported errors |

![Live CloudWatch widgets from the deployed stack: crash funnel, pipeline executions and diagnosis source as totals over 12 hours](docs/img/cloudwatch-live.png)

I pulled these widgets from the live `BugTimeMachine` dashboard with `aws cloudwatch get-metric-widget-image`. All diagnoses in this window used rules while Bedrock access was pending. Executions still in progress were waiting for a fix on `waitForTaskToken`.

## Two layers of PII protection

The first layer removes sensitive data. The second checks the saved copy independently and blocks it if the detector can’t establish that it’s safe to process.

1. **Layer 1 runs inside the app.** The scrubber in `shared/scrubber.py` runs before anything leaves your app. It’s deterministic and idempotent, so running it twice gives the same result as running it once. It handles the following data.
   - Emails, Indian and international phone numbers (`+91 98765 43210`, `09876543210`, `0091…`), JWTs, and bearer tokens.
   - PAN, Aadhaar-like 12-digit numbers, card numbers (13–19 digits, no Luhn check so it intentionally over-redacts), UPI IDs, and IPv4/IPv6 addresses.
   - Sensitive query params and body keys (`password`, `token`, `otp`, and similar).
   - Disguised variants: percent- or `+`-encoded values (form bodies, redirect URLs), full-width or Devanagari digits, no-break spaces, and zero-width characters.
   - Headers via an **allowlist**: a small safe set is kept, `authorization`/`cookie`/`x-api-key` and similar are redacted, and everything else is dropped.

   Order IDs, SKUs, coupon codes, timestamps, PIN codes, GSTINs, and rupee amounts like `₹1,299.00` are intentionally preserved so replays still reproduce the bug.
2. **Layer 2 checks the stored snapshot.** The `btm-verify-pii` Lambda runs a separately written detector in `shared/detector.py`. It checks broader patterns, including dictionary keys. Any match, parse failure, schema mismatch or size violation sets `PII_BLOCKED` and deletes the S3 object.

   To test this path, click *Crash with personal data*. This scenario (`pii-canary`) deliberately skips Layer 1 and sends synthetic personal data.

During capture, the scrubber replaces sensitive values with typed placeholders such as `[REDACTED:EMAIL]`. During replay, each placeholder gets a fixed synthetic value such as `replay.user@example.com` or `+919000000000` so the request stays valid.

Post-mortems use only DynamoDB fields. The workflow scans them again before adding them to the Knowledge Base.

Hooking capture into a FastAPI app takes two lines:

```python
from shared.capture import BtmCaptureMiddleware

app.add_middleware(BtmCaptureMiddleware, **BtmCaptureMiddleware.settings_from_env())
```

## Quick start: local, no AWS

To see the whole loop on your machine, run this from the repository root.

```bash
make install && make demo-offline
```

The demo starts the buggy service and triggers all three crashes. You should see each scrubbed request fail with HTTP 500 on the first `btm` replay. The script applies the two-line patches to a temporary copy and replays the requests again. This time all three return HTTP 200. Your repository files stay untouched.

### Run each step yourself

Use Python 3.12 or later. Docker is optional.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

ruff check .
pytest -v
```

Leave `BTM_API_URL` unset to use **offline file mode**. The app saves scrubbed bundles to `.btm/crashes/`. Choose one of the two startup commands below. If you start Uvicorn directly, run the `curl` request in a second terminal.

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

After a live crash, run `btm replay` to reproduce the failure. Run `btm fix`, review the diff and press `y` to accept it. Rebuild the service and run `btm replay` again. Once it passes, run `btm resolve`. The resolved crash automatically joins the set of cases that `btm regress` checks.

## Checking Bedrock access

After deployment, run `make bedrock-probe` to see which parts of diagnosis are available. It uses your configured AWS profile to read the deployed model, send a small inference prompt, request an embedding and query the checkout runbook. These calls may incur a small AWS charge. The probe makes no changes and returns a nonzero exit code if any check is pending.

When inference is throttled, the pipeline falls back to rules. Once Titan embeddings are enabled, run `.venv/bin/python scripts/btm_aws.py seed` to ingest the runbooks, re-run the probe, and verify live diagnosis sources and citations before depending on them.

## Deploy to AWS

You’ll need AWS credentials, Docker and Node.js. The default region is `ap-southeast-2`. Set `BTM_REGION` to change it.

For runbook search and model-based diagnosis, enable **Titan Text Embeddings V2** and a Claude Sonnet model in that region. Nova Pro is the backup. You can deploy with rule-based diagnosis while you wait for model access.

```bash
npm install -g aws-cdk@2.1150.0
make aws                    # runs python scripts/btm_aws.py all
make up                     # starts demo service on :8000 wired to the live API
source .venv/bin/activate   # puts `btm` on your PATH
btm doctor && btm dashboard
```

`make aws` runs `scripts/btm_aws.py all`. The five steps below run in order. You can also run one step with `python scripts/btm_aws.py <step>`. If a step fails, the script prints a one-line fix.

| Step | What it does |
|---|---|
| `preflight` | Checks AWS credentials, model access, and CDK bootstrap; picks the first responding Claude profile (falls back to Nova Pro) |
| `deploy` | Builds arm64 Lambda bundles, smoke-imports them (`scripts/check_bundles.py`), and deploys `BtmStack` |
| `seed` | Uploads `runbooks/`, indexes them, and tunes the relevance threshold so each planted bug finds its runbook |
| `configure` | Writes `btm` CLI config from the stack outputs |
| `smoke` | Confirms the PII canary is blocked/deleted and a real bug gets diagnosed |

The following commands run separately. **Reset and teardown delete data.** Neither runs as part of `make aws`.

| Optional command | What it does |
|---|---|
| `report` | Read-only summary of measured numbers saved to `.btm/event-report.md` |
| `reset --yes` | Clears crash history before a demo while keeping the stack, runbooks, and seeded post-mortems |
| `teardown --yes` | Deletes everything (`RemovalPolicy.DESTROY` on all buckets, tables, indices, and log groups) |

Even without Bedrock access, `make aws` still deploys cleanly — diagnoses simply use rules with no runbook citations. Use `make aws-access` to check what's still pending at AWS, and `make aws-upgrade` to wait for approval, re-run the rollout, and confirm diagnoses switch over to the agent.

Every `cdk synth` runs cdk-nag `AwsSolutions` checks. Intentional exceptions are documented in `infra/btm_infra/nag.py`, and any new finding breaks the deploy.

To deploy manually, run `python scripts/build_lambdas.py && cdk deploy BtmStack --outputs-file cdk-outputs.json`, then sync `runbooks/` to the docs bucket and trigger a Knowledge Base ingestion job.

## CLI

The command-line interface (CLI) lets you inspect a crash, replay it and verify a fix. Start with `btm list` to find a crash ID, then use `btm inspect <crash-id>` to see the details.

`make install` puts `btm` in `.venv/bin`. Run `source .venv/bin/activate` once per shell to use the commands below.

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

A successful HTTP response tells you the service handled the request. To check what the customer actually received, you also need an expected result.

- `btm replay`, `resolve` and `regress` require HTTP 2xx for a successful fix. Redirects and client errors fail.
- For `POST /checkout` on `checkout-orders`, the CLI requires HTTP 200 and checks `discount`, `gst`, `currency` and `total` against the [versioned store policy](shared/promotions.json).
- The policy covers INR, three catalog items, quantities of 1–10 per line and the `WINTER10` or `NEWYEAR15` coupon. Unsupported checkouts fail as unverified. Other services keep their own response checks.

Conflicting flags cause the command to fail before replay starts.

The updated API saves the expected receipt and policy version when it captures a crash. For price evidence, `resolve` sends only the four observed pricing fields and the version. The API checks them before it sends the Step Functions callback.

Deploy the updated handler and CLI together. Older captures have no saved approval, so capture a fresh crash to test protected resolution.

You can also pass explicit assertions using the shell vars printed by the offline demo (with the patched service running locally):

```bash
btm replay "$CRASH_ID" --target http://127.0.0.1:8000 --bundle-dir "$WORK/crashes" \
  --expect-status 200 --expect-json '{"discount":"194.75","total":"2068.25","currency":"INR"}'
```

`--expect-json` checks exact top-level fields and types while ignoring extra fields. `--expect-failure` expects a 5xx when reproducing a crash. The API rejects any passing claim backed by a non-2xx status.

**What the API can verify**

The API trusts the authenticated CLI's reported values and can't attest which local binary generated them.

Replay targets must use a loopback address. A local process can still call external services, so connect your payment and notification integrations to sandboxes before replaying a request.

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

On the New Year mug, half-even exits `1` and half-up exits `0` (exit `7` means nothing is listening on that port).

The coupon-bypass control runs from `$WORK/control`, and the changed B build runs on port `8106`. Pass `BTM_HOODIE_DIR` pointing at the extracted `hoodie.zip` cases folder to verify A exits `0` and changed B exits `1`.

`make sale-check` also writes `boundaries.json` (16 receipts per original build plus 5 policy rejection checks), `policy.sha256`, `builds.sha256`, `matrix.json`, and the New Year ZIP inside the work directory. The dashboard serves reviewed copies from `dashboard/demo/`.

### Production crashes as CI regression tests

A regression test checks that an old bug stays fixed. Keep the expected result independent of the build under test. The [WINTER10 expectation](shared/winter10.json) applies only to that cart. For your own case, use the same crash ID and reviewed fields in both `resolve` and `pin`.

```bash
expected=$(cat shared/winter10.json)
btm pin "$CRASH_ID" --dir regressions --expect-status 200 --expect-json "$expected"
btm regress --bundle-dir regressions --require-expectations --target http://localhost:8000
```

For an offline capture, add `--from-bundle "captures/$CRASH_ID.json"` to `btm pin`. Keep the scrubbed JSON alongside its versioned `.expect` file (which stores the snapshot SHA-256). Both files are scanned for PII on save and load — still give them a quick review before committing or sharing.

Use `--require-expectations` in CI when a missing or invalid expectation or a modified snapshot should fail the run.

Without strict mode, `btm regress --bundle-dir` uses saved `.expect` files when available. Outside the protected checkout, cases without additional assertions rely on HTTP success alone. This includes older bundles without expectations and API-only regression checks.

## HTTP API

Use these routes to connect another client to the workflow. All requests need the `x-btm-token` header. Start with `POST /crashes` and use the returned `crash_id` to follow the incident.

| Route | Purpose |
|---|---|
| `POST /crashes` | Ingest a scrubbed `CrashReport` → `202 {crash_id, execution_arn}` |
| `GET /crashes?status=&limit=` | List crashes (GSI queries, never a table scan) |
| `GET /crashes/{crash_id}` | Fetch record, diagnosis, and history (task token omitted) |
| `GET /crashes/{crash_id}/payload` | Fetch scrubbed snapshot after Layer 2 passes, SHA-256 checked |
| `POST /crashes/{crash_id}/resolve` | Submit replay evidence + fix commit → `SendTaskSuccess`; `202` returns `time_to_resolve_seconds` |
| `POST /demo/trigger/{scenario_id}` | Send a recorded demo scenario through the pipeline |

## Dashboard

Use `btm dashboard` to follow live incidents. Choose `make preview` if you want to explore recorded examples without connecting to AWS.

```bash
btm dashboard        # serves dashboard/ on :8787 and opens it connected (token passed via URL fragment)
make preview         # offline: real scrubbed fixtures + rule-based diagnoses, no AWS needed
```

Deep links: `?crash=<id>` jumps straight to an incident, and `&view=payload` opens the raw-vs-scrubbed comparison.

### How the recorded demo works

Add `?demo` to run the dashboard entirely in your browser. This mode also starts automatically when no API is configured. The dashboard works on any static host.

`dashboard/demo.js` reads `dashboard/demo/data.json` and advances one workflow stage per poll. Run `make demo-data` to regenerate the file with the same scrubber and rules that `make preview` uses.

The [hosted demo](https://d3mmqpd155h0c0.cloudfront.net/) runs on private S3 behind CloudFront. Deploy the `BtmDemoSite` stack with `python scripts/btm_aws.py demo-site`. You can also publish manually to GitHub Pages with `.github/workflows/pages.yml`.

### Reading the dashboard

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

Start with `make test` for Python and `make test-js` for the dashboard. Both run offline. The separate `make eval` command uses your deployed AWS stack.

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

The offline suite checks the following parts of the system.

- **Scrubber & detector:** matrix cases, false-positive guards, idempotence, and property-based fuzzing.
- **Demo app:** every planted bug fails before patching and passes after.
- **Lambda handlers:** S3, DynamoDB, and Secrets Manager run under `moto`; Step Functions and Bedrock are faked.
- **CLI:** exit-code contracts for `replay`, `resolve`, `fix`, `regress`, and `doctor` via `respx`.
- **CDK assertions:** IAM, S3 Vectors, state machine, alarms, and a check that every dashboard metric is actually emitted by a Lambda.
- **Pipeline contract:** all four Lambdas chained through the synthesized state machine's `Parameters` and `ResultPath`.
- **Agent safety:** prompt-injected edits, hallucinated citations, and PII echoed by the model are dropped or redacted.
- **Dashboard demo backend:** `node --test tests/js/*.test.mjs` verifies `?demo` matches the real API (status progression, payloads, refusals).

More background: [docs/architecture.md](docs/architecture.md), [docs/security.md](docs/security.md), and [docs/decisions.md](docs/decisions.md).

## License

MIT — see [LICENSE](LICENSE).
