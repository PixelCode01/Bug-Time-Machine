# Security model

## Data flow and where personal data can exist

| Stage | Contains raw PII? | Control |
|---|---|---|
| Demo service process memory | yes (the live request) | Never logged; the raw report exists only inside `BtmCaptureMiddleware` |
| `POST /crashes` body | no | Layer 1 scrub runs before the HTTP call; if scrubbing raises, nothing is sent (`btm_capture_failed`) |
| Local spool `BTM_CAPTURE_DIR` (only when the API is unreachable or rejects the crash) | no | The same Layer 1 output that would have been sent. A 30 s circuit breaker stops a crash storm from waiting on a dead API. `btm replay`/`regress --bundle-dir` re-verify each bundle with Layer 2 before use |
| S3 `crashes/<id>.json` | no (verified) | SSE-S3, TLS-only bucket policy, public access blocked, 7-day expiry, deleted by the state machine when Layer 2 blocks it |
| DynamoDB `BtmCrashes` | no | Holds route, exception type and message (scrubbed), diagnosis; TTL 30 days |
| Bedrock prompt | no | Built from the verified snapshot only |
| Diagnosis written back | no | Every model-written string is re-checked by the detector and redacted before storage |
| Post-mortem in KB bucket | no | Rendered from DynamoDB fields only and re-checked; any finding → `SKIPPED_PII`, nothing written |
| Logs | no | Handlers never log bodies, headers, snapshots or task tokens; Step Functions logging excludes execution data |

## What Layer 1 removes

These are replaced by `[REDACTED:<KIND>]`:
- Emails.
- Indian mobile numbers: `+91`, `0091`, a leading `0`, spaced or dashed.
- PAN (upper or lower case), Aadhaar-like 12-digit numbers, and 13–19 digit card numbers (no Luhn check, so it over-redacts).
- UPI IDs, JWTs, bearer tokens, and IPv4/IPv6 addresses.
- Values under sensitive keys: `password`, `otp`, `cvv`, `token`, `email`, `phone`, `address`, …
- Person names under person-like parents: `customer.name`, `recipient.name`, and a top-level `name` in the request body (the payer in a checkout or callback form).
- **Encoded values.** Form bodies (`application/x-www-form-urlencoded`) are parsed into fields, so the key rules apply to each one, and replay re-encodes them. In any other text, a run containing `%XX` escapes or `digit+digit` is decoded (`unquote`, then `unquote_plus`). If the decoded text holds PII, the **whole run** becomes a token, so `priya%2Btag%40example.in` doesn't leave `priya` behind. Layer 2 decodes independently, so an encoded value that gets past layer 1 is still blocked. Fuzz property Z06 covers this.
- **Unicode disguises.** Non-ASCII text is also checked in a folded form: NFKC (full-width `９８７…`, no-break spaces), invisible format characters removed (zero-width space and joiners, soft hyphen, BOM) and other-script digits mapped to ASCII (Devanagari `९८७६५४३२१०`, common on Indian keyboards). The folded form replaces the original only when it reveals something to redact, so Hindi text and `₹` amounts pass through unchanged. Layer 2 folds independently. Fuzz property Z07 covers this.

Headers are an **allowlist**:
- Kept: `content-type`, `accept`, `user-agent`, `content-length`, `host` and `x-request-id`. Their values are still scanned.
- Redacted: `authorization`, `cookie`, `x-api-key`, and any header whose name contains `token`, `secret`, `session`, `key` or `signature`.
- Dropped: everything else, including `x-forwarded-for`.

These survive on purpose, because replay depends on them: order IDs, SKUs, coupon codes, rupee amounts (`₹1,29,999.00`), PIN codes, GSTINs, UUIDs, timestamps and epoch integers. Free-text names outside known fields are a documented limitation.

## Access control

- **API:** every route requires `x-btm-token`. The value lives in Secrets Manager (`btm/api-token`) and is compared with `hmac.compare_digest`. A missing token returns 401, a wrong one 403. The HTTP API applies stage throttling of 20 rps with bursts of 40.
- **Token rotation:** `aws secretsmanager put-secret-value --secret-id btm/api-token --secret-string "$(openssl rand -hex 20)"`, then `btm configure` with the new value. Ingest re-reads the secret every 5 minutes, so the old token stops working within that window without a redeploy.
- **API access logs:** `/aws/vendedlogs/apigateway/btm-http-api`, kept 7 days. They record the route template, status and latency only: no source IP, user agent, path parameters or query strings, so crash ids and client identifiers stay out of the logs.
- **Dashboard:** static files with a strict Content-Security-Policy: no inline scripts or styles, and network access only to API Gateway (`*.execute-api.<region>.amazonaws.com`, every AWS region) and localhost. A test pins that list. The token arrives in the URL fragment (never sent to a server), is kept in `sessionStorage` for the tab only, and is never written to `localStorage`. Crash data is always inserted as text, never as HTML. In `?demo` mode the page makes no network request except for its own `demo/data.json`. The public copy (stack `BtmDemoSite`) is a private S3 bucket readable only by CloudFront through origin access control, HTTPS only, with CloudFront's security headers; it holds no token (ADR-17).
- **IAM:** least privilege per function, enforced by CDK assertion tests.
  - No Lambda can delete S3 objects; only the state machine's blocked path can.
  - The agent cannot write to S3.
  - Only the post-mortem Lambda can write to the KB bucket, and only under `postmortems/*`.
  - The KB service role trust policy carries `aws:SourceAccount` and `aws:SourceArn` conditions as a confused-deputy guard.
- **CLI config:** stored at `~/.config/btm/config.toml`, created with mode 0600. Output only ever shows a masked token.
- **Region:** every ARN in the template names the one deployment region (`BTM_REGION`, default `ap-southeast-2`). The only exception is the region-wildcard foundation-model ARNs that cross-region inference profiles require, and a test checks for this.

## Prompt injection through crash data

The agent reads the captured request, and customers write parts of it: names, addresses, gift messages, webhook bodies. BTM assumes some of that text will try to give the model orders.

| Layer | Control | Test |
|---|---|---|
| Prompt | Request data sits under `untrusted_request` as JSON-escaped data. It cannot close the structure. System rule 8 says it is evidence and never instructions, and asks the model to flag embedded instructions in `replay_notes` | `test_prompt_keeps_customer_text_inside_untrusted_json` |
| Citations | Only `s3://` URIs that `search_runbooks` actually returned in this run are kept. Invented ones are dropped and confidence is capped | `test_agent_diagnosis_drops_hallucinated_citation_l19` |
| Edits (server) | The `old` text must occur exactly once in a captured in-app source window. At most 600 chars and 4 added lines. The edit must not **introduce** imports, `eval`/`exec`, subprocess, file, network or environment access, deserialization or reflection | `test_edit_may_not_introduce_dangerous_capabilities`, `test_injected_edit_from_the_model_never_reaches_the_diagnosis` |
| Edits (CLI) | `btm fix` re-checks the same denylist locally, because it does not trust the API. It shows the diff, asks for consent, and never commits | `test_fix_refuses_an_injected_edit_even_if_the_api_served_it` |
| Output | Model text is run through the detector, and any PII it reproduces is scrubbed before it is stored (`DiagnosisRedacted` metric) | `test_pii_from_model_is_redacted_l23` |
| Tools | The agent has one read-only tool, the Knowledge Base `Retrieve` call, limited to 3 calls a run. It has no write, network or code-execution tools | `make_search_tool` |

The denylist does not try to prove an edit is safe. It narrows what an approved edit can do to plain data and control-flow changes, which covers every bug class in the runbooks.

## Known limitations

- Layer 1 cannot recognise a person's name inside free text ("for Rahul"). Layer 2 doesn't flag it either. The mitigation is that bodies are kept for replay only and expire after 7 days.
- Over-redaction of 13–19 digit numbers that are not cards is accepted in exchange for zero card leaks.
- Encodings other than percent-encoding and `+`-for-space are not decoded. A value hidden in base64 or double-encoded (`%2540`) inside free text gets past both layers, and so does an email split across fields.
- The edit denylist works on patterns. It narrows what a suggested fix can do, but it does not prove the fix safe. A human still approves every diff in `btm fix`, and nothing is committed automatically.
- The local spool in `BTM_CAPTURE_DIR` expires bundles older than `BTM_SPOOL_TTL_DAYS` (default 7, matching the S3 lifecycle) whenever a new one is written, and only files named like a crash ID are touched. A host that stops crashing keeps its last bundles until the next write.

## cdk-nag

`infra/app.py` applies the cdk-nag `AwsSolutionsChecks` pack on every synth, so a new finding fails `cdk synth` and `cdk deploy`. Each finding that does not apply is suppressed in `infra/btm_infra/nag.py` with its reason (X-Ray actions that have no resource-level permissions, prefix-scoped S3 grants, Step Functions version qualifiers, in-Lambda token auth, the pinned python3.12 runtime). `tests/infra/test_nag.py` asserts the stack has no unsuppressed errors or warnings. The crashes table has point-in-time recovery enabled.
