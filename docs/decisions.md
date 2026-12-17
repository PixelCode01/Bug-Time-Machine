# Design decisions

Short records of the choices that shape BTM. Each one states the alternative we rejected.

## ADR-1: S3 Vectors for the Knowledge Base, not OpenSearch Serverless

**Context.** A Bedrock Knowledge Base needs a vector store. The common default is an OpenSearch Serverless collection.

**Decision.** Use native S3 Vectors (`AWS::S3Vectors::VectorBucket` + `AWS::S3Vectors::Index`, float32, 1024 dimensions, cosine) as the KB storage.

**Why.**
- OpenSearch Serverless bills a minimum of OCUs around the clock, even when the index sits idle between incidents.
- S3 Vectors costs storage plus queries, which fits a corpus of a few dozen runbooks and post-mortems.
- `cdk destroy` removes it cleanly.

**Consequences.**
- Search is semantic only (no hybrid). The agent compensates by querying with the exact error signature.
- The Bedrock chunk text and metadata exceed the 2 KB filterable-metadata limit, so they are declared non-filterable on the index. A CDK assertion test guards this.

## ADR-2: Two independent PII layers, the second one fail-closed

**Context.** Crash payloads contain customer data, such as checkout bodies with names, phones, PAN and card numbers. India's DPDP Act 2023 limits processing to the purpose it was collected for.

**Decision.**
- Layer 1 scrubs inside the service process, before any network call.
- Layer 2 (`btm-verify-pii`) re-scans the stored object with a separately written detector. Any finding, parse error, schema mismatch, size violation or exception routes to `PII_BLOCKED` and deletes the object.

**Why.** A single regex set has blind spots. Writing the detector independently, with broader patterns, means a Layer 1 gap is unlikely to be repeated in Layer 2. Failing closed means a bug in BTM costs a diagnosis, never a leak.

**Evidence.**
- 10,000 Hypothesis-generated reports with Indian PII injected at random paths: zero detector findings after Layer 1.
- A PII canary scenario that skips Layer 1 on purpose and must end `PII_BLOCKED`.

## ADR-3: Step Functions task token as the "fix verified" gate

**Context.** An incident should close only when the fix is proven, not when someone clicks "resolve".

**Decision.**
- The pipeline parks at `WaitForFixVerification` (`lambda:invoke.waitForTaskToken`, 48 h timeout).
- `btm resolve` first replays the exact captured request against the fixed build. It sends `SendTaskSuccess` only if the replay returns a status below 500. The API rejects resolutions whose evidence says otherwise.

**Why.**
- The human-in-the-loop step lives in the orchestration, so it can't be skipped by a UI.
- The pipeline pays nothing while it waits.
- A timeout leads to a defined failure state (`FIX_TIMEOUT`).

## ADR-4: A deterministic fallback for diagnosis

**Context.** Bedrock calls can be throttled, or the model may be unavailable in the region.

**Decision.**
- `DiagnoseWithAgent` retries `BedrockThrottledError` with backoff, then falls through to `DeterministicFallbackDiagnosis`. That is the same Lambda in `fallback` mode, with rule-based matching on the exception signature.
- The fallback never constructs a Bedrock client.
- The fallback rules carry the same validated fix edits as the shipped patches.

**Why.** A diagnosis pipeline that fails when the model is busy is worse than no pipeline. The fallback is honest about it: `diagnosis_source = FALLBACK_RULES`, confidence 0.6 for a matched rule and 0.2 for the default.

## ADR-5: Replay the request instead of searching logs

**Context.** The usual workflow is to grep the logs, guess the input, and try to reproduce it.

**Decision.** Capture the request itself (scrubbed), and replay it with deterministic substitutes for redacted values: `replay.user@example.com`, `+919000000000`, and so on. Replays carry `x-btm-replay: 1`, so they are never captured again.

**Why.**
- Reproduction becomes one command with an exit code.
- A resolved crash becomes a regression test for free (`btm regress`).

**Trade-off.** Bugs that depend on the exact value of a redacted field won't reproduce. Amounts, IDs, SKUs and coupon codes are kept on purpose for this reason, and false-positive tests protect them.

## ADR-6: No Luhn or Verhoeff checks in the scrubber

**Context.** Card numbers carry a Luhn check digit and Aadhaar numbers a Verhoeff check digit. Validating them would cut false positives.

**Decision.** Layer 1 redacts anything with the right shape and does not validate checksums.

**Why.**
- The two kinds of error do not cost the same. A false positive costs a replay a little fidelity, and the replay then uses a synthetic value. A false negative puts a customer's data in S3 and in the model's context.
- A mistyped card number is still the customer's data.
- Precision is protected another way. The fuzz suite holds 10,000 safe values that must come out byte-identical, among them order IDs, `₹` amounts, GSTINs, PIN codes and epoch timestamps. Values in `amount`, `order_id`, `sku` and `coupon_code` must survive unchanged (false-positive tests F01–F19 plus the fuzz suite).

## ADR-7: Reuse a diagnosis during a crash storm

**Context.** A flash-sale bug can crash thousands of requests within minutes. One model call per crash costs money, hits Bedrock quotas, and produces the same answer each time.

**Decision.** Before calling the agent, `btm-diagnose-agent` queries `FingerprintIndex`. It reuses an agent diagnosis when another crash with the same fingerprint was diagnosed within `BTM_DIAGNOSIS_REUSE_MINUTES` (default 30) and is still unresolved. The result records `reused_from`, and the dashboard and CLI say so.

**Why not reuse after a fix?** A crash that comes back once its fingerprint is resolved is a regression or an incomplete fix. That deserves a fresh diagnosis, and the resolved incident shows up in it as "seen before".

## ADR-8: Alarm when the safety net catches something

**Context.** If layer 2 never fires, nobody notices when layer 1 drifts.

**Decision.** `PiiBlocked ≥ 1` raises the `btm-pii-blocked` alarm. A blocked snapshot means the scrubber missed a pattern. The response is to add that pattern and a fuzz case. Agent health gets the same treatment. When over half of diagnoses fall back to rules, `btm-agent-fallback-high` fires, so a revoked model grant can't quietly turn the AI off.

## ADR-9: Fail fast inside the Lambda and let Step Functions do the waiting

**Context.** Strands' default model retry backs off 4+8+16+32+64 s (about 124 s) on throttling. The diagnose Lambda times out at 120 s, so a throttled run would hit its timeout before failing. That wastes two minutes per crash and skips the state machine's own throttle retry. Strands also wraps model errors raised inside its event loop in `EventLoopException`, so an `except ClientError` around the agent call never sees them.

**Decision.**
- `ModelRetryStrategy(max_attempts=3, initial_delay=2, max_delay=8)`: about 6 s of in-Lambda backoff. After that, `BedrockThrottledError` goes to the state machine's jittered retry and then the rule-based fallback.
- Errors are classified by walking `__cause__`/`__context__`. Throttling becomes `BedrockThrottledError`. Other Bedrock errors become `DiagnosisAgentError("ClientError: <code>")`, so `agent_error` names the real cause (for example `AccessDeniedException` means model access).
- Strands offers the output model as a tool with `auto` choice first, and escalates to a forced tool or native output only if the model answers in prose. If Bedrock rejects that strict request (`ValidationException`), the run is retried once with strict mechanisms disabled, so the agent stays in the loop.

- Per-diagnosis caps through Strands `limits`: 8 turns, 80k total tokens, 2 failed structured-output attempts. Without a cap Strands retries invalid structured output indefinitely, and a tool-happy model runs until the Lambda timeout. A capped run raises `DiagnosisAgentError (limit_…)` and then falls back to rules.

**Evidence.** `tests/unit/lambdas/test_agent_strands_integration.py` runs the **real** Strands `Agent` and `BedrockModel`; only `converse_stream` is scripted. It covers the tool loop, the prose → strict escalation, a strict-output rejection, a model that never complies, throttling surfacing within 15 s, an endless tool loop stopping at the turn cap, and repeated invalid output stopping at the attempt cap.

## ADR-10: A PII block is a successful execution

**Context.** `PII_BLOCKED` used to be a Step Functions `Fail` state. On the live stack, every canary therefore raised two alarms: `btm-pii-blocked` (correct) and `btm-pipeline-failed` (wrong; nothing was broken). A paging system that cries wolf on its own safety net trains people to ignore it.

**Decision.** A clean block ends in a `Succeed` state named `PII_BLOCKED`, after a `BlockComplete` choice. If marking the crash or deleting its snapshot recorded an error (`$.mark_error`/`$.delete_error`), the execution ends in `PII_BLOCK_INCOMPLETE` (`Fail`) instead, because scrubbed-but-flagged data may still be in S3.

**Evidence.** `test_choice_fails_closed`; live after redeploy: canary execution `SUCCEEDED`, `btm-pii-blocked` ALARM, `btm-pipeline-failed` OK.

## ADR-11: Alarm on rates over enough data

**Context.** `btm-agent-fallback-high` was a 2-of-3 alarm on 5-minute periods. Crashes are sparse, so it stayed OK through a full day of 100 % fallback on the live stack.

**Decision.** One evaluation period of one hour. The rate counts only once the hour holds at least 2 diagnoses, and the alarm fires above 50 %. One fallback in a quiet hour does not page; a Bedrock outage during real traffic does.

**Evidence.** `test_fallback_alarm_can_fire_on_sparse_traffic`; live: ALARM within minutes of redeploying while Bedrock access was pending.

## ADR-12: Never drop a crash during a storm

**Context.** A live burst of 25 simultaneous crashes on an account with a Lambda concurrency limit of 10 got **15 HTTP 503s** from API Gateway. The middleware spooled them to disk, but nothing ever uploaded them.

**Decision.**
- The middleware retries 429/502/503/504 **once**, after 0.3–1.2 s of jitter. One retry spreads a burst without amplifying it.
- What still fails is spooled, already scrubbed, to `BTM_CAPTURE_DIR`. `btm flush` uploads the spool later. It re-checks every bundle with the Layer 2 detector, stops while the API is still busy, keeps refused bundles, and has `--dry-run`. `btm doctor` warns while bundles are waiting.
- The dashboard retries 429/503 twice. The Lambda never ran, so retrying a POST is safe.

**Evidence.** `test_throttled_capture_is_retried_once_then_delivered`, `test_still_throttled_capture_is_spooled_for_flush`, `test_flush_*`. Live through the container: 25 simultaneous crashes → 23 delivered directly, 2 spooled → `btm flush` → all in AWS.

## ADR-13: Buy CPU for cold starts

**Context.** Lambda CPU scales with memory. At 256 MB, the first test-crash click in the dashboard took 4.3 s (ingest: 1.5 s init + 2.5 s first run).

**Decision.** 512 MB for ingest, verify-pii and sync-postmortem (diagnose stays at 1024 MB). Warm invocations are tens of milliseconds, so the cost difference is negligible.

**Evidence.** `test_small_functions_get_enough_cpu_for_fast_cold_starts`; live: ingest cold 4.0 → 2.26 s, first trigger 4.3 → 2.6 s.

## ADR-14: Fold Unicode before matching PII, in both layers, independently

**Context.** Probing found PII that neither layer saw: a zero-width space inside an email, full-width digits, a no-break space inside a phone number, and **Devanagari digits** (`९८७६५४३२१०`), which Indian keyboards and autofill produce.

**Decision.** Non-ASCII text is also checked in a folded form: NFKC, then invisible format characters (Unicode category Cf) removed, then other-script decimal digits mapped to ASCII. The scrubber keeps the folded form only when it reveals something to redact, so Hindi text and `₹` amounts pass through byte-identical. Each layer has its own copy of the fold, so one bug cannot blind both.

**Evidence.** U01–U06 in `test_scrubber.py` and `test_detector.py`; fuzz property Z07 (10,000 cases); folding adds no measurable time to `scrub_report`. Live: a Devanagari-digit phone number posted directly to the API → `PII_BLOCKED`, snapshot deleted.

## ADR-15: A daily quota is not a throttle

**Context.** On a new account every Bedrock quota starts at 0, and calls fail with "Too many tokens per day". The agent treated that as a burst: Strands retried for several seconds, then Step Functions retried the whole step. Measured live, diagnose ran 13 s on average (up to 25 s) per call, roughly 40 s of Lambda time per crash. On an account with 10 concurrent Lambdas, that starved ingest during a storm.

**Decision.** An error that mentions a daily quota becomes `DiagnosisAgentError`, which Step Functions does not retry: the crash goes straight to the rule-based diagnosis. The container also skips the model for 10 minutes, so the rest of a burst doesn't pay for the same refusal.

**Evidence.** `test_daily_quota_fails_fast_and_skips_the_model_for_a_while`. Live: mean diagnose time 13 s → 2.6 s; the same 100-crash storm went from 15 delivered directly (85 spooled) to all 100 delivered directly.

## ADR-16: Re-send spooled crashes without a human

**Context.** When the API is busy, the capture middleware keeps the scrubbed crash on disk. Until now only `btm flush` uploaded it, so a storm could leave dozens of crashes invisible to AWS until someone noticed.

**Decision.** The middleware re-sends what it spooled in the background, waiting 5 s, then 10, 20, 30, 60, 60, 120 and 120 s (about 7 minutes in all), and deletes each bundle once the API accepts it. It only re-sends crashes this process spooled; anything else in the folder (older runs, other hosts) is left for `btm flush`, which checks it with the PII detector first. `btm flush` itself now waits out a busy API (2, 5 and 10 s) before giving up.

**Evidence.** `test_spooled_crash_is_redelivered_in_the_background`, `test_redelivery_never_touches_bundles_it_did_not_spool`, `test_flush_waits_out_a_briefly_busy_api`.

## ADR-17: The public demo is recorded, not connected to the live API

**Context.** Judges and readers should be able to try BTM in a browser without an install or an AWS account. Exposing the live API publicly would mean publishing a token. Anyone could then send crashes, run up Lambda and Bedrock costs, and read scrubbed payloads.

**Decision.** The public demo (stack `BtmDemoSite`, a private S3 bucket behind CloudFront) serves the static dashboard only. With no API configured, the dashboard replays `dashboard/demo/data.json` in the browser (`dashboard/demo.js`). That data is real output of the scrubber and the rule-based diagnosis, recorded by `scripts/build_demo_data.py`. Crashes move one pipeline step per poll, the test buttons work, and a repeat of a fixed bug shows "Seen before", like the live system. The page holds no token and can't reach the API.

**Evidence.** `tests/infra/test_demo_site.py` (private bucket, HTTPS, no API URL or token in the stack), `tests/js/demo.test.mjs` (the in-browser API behaves like the real one), and an axe-core audit with 0 violations on the hosted page.
