# RB-004 — PII handling, redaction tokens and crash-capture policy

**Doc ID:** RB-004 · **Service:** all (platform policy) · **Owner:** Platform Security · **Channel:** #sec-privacy · **Last reviewed:** 2025-12-10

## 1. Why

Under India's Digital Personal Data Protection (DPDP) Act 2023, we process personal data only for the purpose it was collected for (purpose limitation) and keep only what is necessary (data minimisation). Debugging is **not** a purpose customers consented to, so crash data must be de-identified before it leaves the service process.

## 2. Never log or export

**Never log PAN, Aadhaar, phone, email, card, UPI ID**, full name, street address, IP address, session cookies, API keys, OTPs, or bearer/JWT tokens. That applies to application logs, crash reports, analytics events, and LLM prompts.

## 3. Redaction token format

Sensitive values are replaced with `[REDACTED:<KIND>]`. The kinds are `EMAIL`, `PHONE_IN`, `PAN`, `AADHAAR`, `CARD`, `JWT`, `BEARER`, `UPI`, `IP`, `SECRET_HEADER`, `SECRET_KEY`, `NAME`, `ADDRESS`, `DEPTH_LIMIT`, `TRUNCATED`. Order ids (`ORD-2026-000417`), SKUs, coupon codes, PIN codes, GSTINs, and rupee amounts such as `₹1,299.00` are **not** PII and must survive redaction, because replay depends on them.

## 4. Two-layer model (Bug Time Machine)

- **Layer 1, in-process scrub:** the capture middleware redacts before any network call. If scrubbing fails, nothing is sent.
- **Layer 2, verify at rest:** an independent detector re-scans the stored snapshot. **Layer 2 is fail-closed, and any finding or error means `PII_BLOCKED`.** The snapshot is deleted and never diagnosed.
- Post-mortems are written only from already-scrubbed fields and are re-scanned before they reach the knowledge base.

## 5. Replay substitution

When a redacted request is replayed locally, tokens are replaced with fixed synthetic values: **`replay.user@example.com`, `+919000000000`**, PAN `AAAAA0000A`, card `4000000000000002`, UPI `replay.user@okaxis`, name `Replay User`. Secret headers are dropped. Replays carry `x-btm-replay: 1` and are never captured again.

## 6. If PII leaks

1. Treat it as a SEV-2 security incident and page #sec-privacy.
2. Purge the object and its derived logs, and record the deletion.
3. Add the leaked format as a new false-negative test case to the scrubber matrix before closing the incident.
