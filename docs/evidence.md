# Evidence, in detail

Each claim in the README, how it is checked, and what was measured. The live numbers come from a deployment in ap-southeast-2 on Dec 17, 2026, while Bedrock model access was still pending, so diagnoses in those runs came from the rule-based fallback.

| Claim | How it is checked |
|---|---|
| Layer 1 never leaks the PII it targets | Hypothesis fuzzing, `make fuzz`: **10,000** generated crash reports with Indian PII (mobiles in 7 formats, PAN, Aadhaar, cards, UPI, emails, JWTs, IPs) injected at random paths, then scrubbed. Further properties hide them behind percent- and `+`-encoding, as in form bodies and redirect URLs (Z06), and behind full-width or Devanagari digits, no-break spaces and zero-width characters (Z07). The independent detector found **0** leaks. The same run checked 10,000 safe values (order IDs, `₹` amounts, GSTINs, PIN codes, epoch timestamps), and all came out byte-identical |
| Scrubber and detector are fully exercised | **100 %** line coverage on `shared/scrubber.py` and `shared/detector.py`; 93 % across `shared` and the CLI |
| Capture is free on the happy path | `make bench` runs in process. A successful request costs nothing measurable: the median difference with the middleware was +2 µs, +5 µs and −31 µs in three runs, which is noise. A crash costs **4–8 ms** to build, scrub and spool, depending on the laptop's power state (the request baseline moved from 457 to 880 µs between those runs). Measured on a laptop with Python 3.12; re-run it on yours |
| Every planted bug fails before its fix and passes after | `tests/unit/demo_app/test_bugs.py` applies the shipped `.patch` files to a temporary copy; `make demo-offline` does the same end to end through `btm replay` |
| Infrastructure matches the design | `aws_cdk.assertions` tests: S3 Vectors index settings, no OpenSearch resources, 4 arm64 Lambdas with X-Ray, `waitForTaskToken`, a fail-closed choice state, least-privilege IAM, single-region ARNs |
| It works on a real deployment | `scripts/btm_aws.py smoke` against `BtmStack` in ap-southeast-2: the PII canary ends `PII_BLOCKED` with its S3 object deleted (`/payload` → 410). A real crash from the demo container reached S3 with **0** raw PII values (6 redactions) and still reproduced the 500 under `btm replay`. The full loop (crash → diagnosis → `btm resolve` → post-mortem written) took **18 s** from crash to verified fix; that run used the rule-based fallback diagnosis while Bedrock model access was pending. `btm regress` on the pinned bundles: 2/2 fail on the buggy build, 2/2 pass on the fixed one |
| Infrastructure follows AWS Solutions guidance | Every synth runs cdk-nag `AwsSolutionsChecks`, and any unsuppressed finding fails the deploy. The remaining suppressions each carry a reason (`infra/btm_infra/nag.py`), e.g. X-Ray actions that have no resource-level ARNs. API access logs record route, status and latency only, never IPs or path values |
| A crash storm loses nothing | Live burst of 25 simultaneous crashes on an account with a Lambda concurrency limit of 10: 10 accepted and all settled `AWAITING_FIX` in 22 s with none wrongly blocked; API Gateway answered 503 to the other 15. The middleware now retries a throttled upload once with jitter and spools the rest, already scrubbed, to `BTM_CAPTURE_DIR`; `btm flush` uploads the spool later, re-checking every bundle with the PII detector first (`test_flush_*`, `test_*throttled*`). Re-run live through the demo container: 25 simultaneous checkout crashes → **23 delivered directly**, 2 spooled and uploaded by `btm flush`, **0 lost** (ADR-12). A later run of 4 bursts × 25 first spooled 85 of 100: with Bedrock's daily quota at 0, every diagnose spent ~13 s retrying and held Lambda concurrency. After failing fast on the daily quota (ADR-15) and re-sending spooled crashes in the background (ADR-16), the same 100-crash storm delivered **all 100 directly** |
| A crash storm costs one model call | Identical unresolved crashes (same fingerprint, within `BTM_DIAGNOSIS_REUSE_MINUTES`, default 30) reuse the first agent diagnosis instead of calling Bedrock again. Resolved bugs are never reused, so a regression gets a fresh look (`test_crash_storm_*`) |
| The agent is tested against the real Strands SDK | `test_agent_strands_integration.py` drives the real Strands `Agent` + `BedrockModel` with only the Bedrock HTTP stream scripted. It covers tool calls, structured output, escalation from a prose answer, a rejected strict mode (retried), and throttling surfacing in about 6 s instead of a 2-minute Lambda timeout (ADR-9) |
| No live `AccessDenied` surprises | `test_every_aws_call_in_the_code_is_granted` scans each Lambda (and the `shared` modules it imports) for boto3 calls and checks that each one's IAM action is granted to that function's role in the synthesized template. The Knowledge Base role and its creation order are pinned too |
| The state machine and the Lambdas agree on every event | `tests/unit/test_pipeline_contract.py` runs ingest → verify → diagnose → park → resolve → post-mortem. Each input is built from the **synthesized** ASL `Parameters` and each result is stored at its `ResultPath`. The canary path is checked to reach `MarkPiiBlocked` |
| Crash data cannot steer the agent into harmful fixes | Request data is passed as escaped `untrusted_request` JSON. Edits that would add imports, `eval`/`exec`, subprocess, file, network or env access are rejected by the Lambda **and** again by `btm fix` (`docs/security.md`, prompt injection) |
| Every fixed production crash can guard CI | `btm pin` and then `btm regress --bundle-dir`. Bundles are re-verified by the PII detector on every load, so tampered or leaky bundles are refused with exit 9. The offline demo shows the buggy build failing and the fixed build passing |
| Runbooks are findable for every planted crash | `test_runbook_retrieval.py` is an offline lexical proxy for KB retrieval: TF-IDF over 220-word chunks with 20 % overlap, queried the way the agent is told to search (exception type, message, innermost function). The right runbook or post-mortem must rank first with a 1.2× margin, and the PII runbook must never win |
| The dashboard plots only real metrics | `test_dashboard_plots_only_metrics_the_lambdas_emit` reads every `add_metric` name from the Lambda source and fails if a CloudWatch widget references a metric nobody emits |
| Code quality | CI (`.github/workflows/ci.yml`) runs without AWS credentials: `ruff`, `mypy --strict`, the test suite, `cdk synth`, `cfn-lint` on the template, and the offline end-to-end replay of all three bugs (500 → patch → 200). Locally: `make all` |
| Diagnosis quality | `tests/eval/test_diagnosis_eval.py` (marker `aws`): six crashes, including one no runbook covers, which must stay at confidence ≤ 0.4. It runs against the deployed Knowledge Base |
| The dashboard still shows every problem during a storm | With 249 open repeats of one bug, the newest 100 crashes were all that bug and the list showed "1 problem". The list API now returns up to 500 (`test_list_limit_allows_500_so_a_storm_does_not_hide_other_problems`); live, 264 crashes showed as 5 problems |
| Anyone can try it without installing anything | The recorded demo is live at https://d3mmqpd155h0c0.cloudfront.net/ (stack `BtmDemoSite`: private S3 behind CloudFront, HTTPS only). `tests/infra/test_demo_site.py` checks the bucket stays private and the site holds no API URL or token; `tests/js/demo.test.mjs` checks the in-browser demo behaves like the API |


## Additional verification on December 18

In Sydney, Step Functions execution `crs_20261218T065410Z_af155afc` blocked the synthetic leak. The payload endpoint returned 410 and the smoke test confirmed S3 deletion. The checkout execution `crs_20261218T065416Z_a299947b` took the rule-based fallback and waited for a fix. The NEWYEAR15 request reproduced a 500 locally. A patched service returned 200 with a ₹224.85 discount and ₹1,503.50 total in INR. Resolve rechecked those fields and the state machine reached Resolved after writing the post-mortem. The demo used the first 12 hex digits of the patch SHA-256 as the fix identifier. Knowledge Base ingestion was pending.

The updated API returned 400 for passing evidence with a 422 status on a closed incident. The 200 control reached the state check and returned 409. The separate [sale check](../dashboard/demo/sale-check.json) used WINTER10 and a different cart.


## WINTER10 verification

On December 18, 2026 I submitted a scrubbed synthetic WINTER10 capture to the Sydney stack. Execution `crs_20261218T072655Z_74a03513` recorded the following UTC events. The AWS history contains the workflow states. The response checks ran on the local CLI.

| UTC | Step Functions state |
|---|---|
| 07:26:56 | VerifyPII |
| 07:26:59 | DiagnoseWithAgent |
| 07:27:06 | DeterministicFallbackDiagnosis, WaitForFixVerification |
| 07:27:16 | SyncPostMortem |
| 07:27:25 | Resolved, execution succeeded |

Replay substituted five synthetic fields and reproduced HTTP 500. The coupon bypass returned 200, failed the CLI total check and left the incident awaiting a fix. The decimal patch returned 200 and passed all four fields in shared/winter10.json. The CLI supplied the patch checksum prefix as the fix reference. The workflow wrote an S3 post-mortem. Knowledge Base ingestion was pending.

I pinned the AWS payload and ran strict bundle regression against both local candidates. The bypass exited 1 and the decimal patch exited 0. Independently, make sale-check verifies a NEWYEAR15 mug with a ₹52.43 discount and ₹350.54 total. These are synthetic test observations. No shopper was billed.


## Downloaded checkout case

On December 18 I downloaded the ZIP through the public guided checkout. It matched the generated archive byte for byte. The same strict CLI invocation ran against separately started loopback services. Only the target port changed.

| Candidate | Observed response | CLI exit |
|---|---|---:|
| Original | 500 | 1 |
| Discount skipped | 200 · ₹2,298.05 | 1 |
| Decimal patch | 200 · ₹2,068.25 | 0 |
| Independent one-paisa change | 200 · ₹2,068.26 | 1 |
| No server listening | Connection refused | 7 |

A sensitive expectation, a missing expectation file and a changed snapshot each returned REFUSED with exit 1. Automated browser checks exercised both patch paths, reset, download, comparison, burst simulation and a malformed report at widths of 320, 390 and 1280 pixels. These were automated checks. I have no measured human completion times.

## December 18 · automatic price checks

The recorded Sydney execution above used explicit CLI expectations. The new default check and the API receipt comparison were verified separately in local tests. The API tests use simulated AWS dependencies.

| Experiment | Observation |
|---|---|
| Replay the wrong HTTP 200 without price flags | Before the change the CLI exited 0. The same test now exits 1 with +229.80. |
| Report status alone, a stale version, wrong tax, currency or total | The protected API test rejects each before sending a callback. |
| Remove the saved receipt but keep the protected marker | The API refuses resolution. The cloud regression test reports a failure. |
| Send the approved receipt twice | The first call succeeds and exactly one callback is recorded. The second call receives HTTP 409. |
| Change shirt quantity | The new cart does not inherit the original approval. |
| Test the public ZIP against an extra-paisa build | HTTP 200, total 2068.26, process exit 1. |
| Test the next promotion on one mug | NEWYEAR15 discounts ₹52.43, producing ₹350.54 on the corrected service. |

Run `make all` and `make sale-check`. The receipt tests are in `tests/unit/cli/test_cli.py` and `tests/unit/lambdas/test_ingest.py`. These checks establish how the software handles the synthetic cart. No real payment, sales impact or independent user study is claimed.

## New Year release check

December 18, 2026. This supersedes the earlier single-cart verification for new deployments.

**Local data.** The matrix in `dashboard/demo/matrix.json` covers 0–4 shirts, 1–5 mugs, 0–1 hoodies and the WINTER10 and NEWYEAR15 offers. These are 100 constructed cases per build, not a sample of customer traffic. Every request returned 200. A matched 85 receipts, B matched 100. All 15 discrepancies were NEWYEAR15. Twelve were ₹0.01 and three were ₹0.02. A clean run with the ZIP downloaded from CloudFront reproduced all 100 cases and both summary counts. The V7 generator adds a top-level `suite` field to the recorded format, so the JSON files differ in metadata. The ZIP failed against A and passed against B.

**AWS data.** A fresh local 500 for one NEWYEAR15 mug produced incident `crs_20261218T151035Z_dde252c4`. The CLI used the scrubbed payload with synthetic replacements on two local services. The API compared evidence against the approval saved at capture. This single execution used the Sydney stack and rule-based diagnosis. The 200 matrix requests ran separately on loopback.

| UTC | Observed state |
|---|---|
| 15:10:36 | ExecutionStarted, VerifyPII |
| 15:10:38 | PiiVerdict, DiagnoseWithAgent |
| 15:10:46 | DeterministicFallbackDiagnosis, WaitForFixVerification |
| 15:10:53 | SyncPostMortem |
| 15:11:00 | Resolved, ExecutionSucceeded |

A returned ₹350.55 and the CLI exited 1. The incident stayed in AWAITING_FIX. A separate API call with passing status alone got 422 PRICE_MISMATCH. B returned ₹350.54, CLI exit 0. The stored resolution matched NEWYEAR15-INR-v1 and S3 confirmed a 1,627-byte report. The fix reference was a SHA-256 prefix of the candidate pricing source. AWS verifies the submitted values and trusts the authenticated CLI to report the local build honestly.

**Limits.** Claude inference, Titan embeddings and runbook retrieval returned ThrottlingException. No model diagnosis or successful KB ingestion is claimed. Automated browser tests covered desktop and mobile interactions. Independent human testing remains open.
