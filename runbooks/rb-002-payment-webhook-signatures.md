# RB-002 — Payment gateway webhooks: signature header and unsigned verification pings

**Doc ID:** RB-002 · **Service:** checkout-orders · **Component:** webhooks (`demo_app/webhooks.py`) · **Owner:** Payments-Pricing team · **On-call channel:** #payments-oncall · **Last reviewed:** 2025-12-05

## 1. Scope

This runbook covers `POST /webhooks/payments`, the endpoint our payment gateway calls for `payment.captured`, `payment.failed` and `refund.processed` events, and the helper `handle_payment_webhook()`.

## 2. Domain facts

- Signed events carry the header **`x-pg-signature`**: a hex HMAC-SHA256 of the raw request body, keyed with the webhook secret from `PG_WEBHOOK_SECRET`.
- **The gateway's `webhook.verify` ping is unsigned by design.** It is sent when the endpoint is registered, after a secret rotation, and every 6 hours as a health check. The body is `{"event": "webhook.verify", "challenge": "chl_..."}` and the gateway expects HTTP 200 with the same `challenge` echoed back.
- If a ping fails 3 times in a row, the gateway **pauses webhook delivery** for the account. Captured payments then stay `PENDING` in our order view until delivery resumes.
- The signature header is a secret: it is redacted to `[REDACTED:SECRET_HEADER]` in crash captures and dropped on replay.

## 3. Error signature

```
KeyError: 'x-pg-signature'
```

Typical stack: `payment_webhook` → `handle_payment_webhook`, failing on `signature = headers[SIGNATURE_HEADER]` inside Starlette's `Headers.__getitem__`. It happens only for `webhook.verify` pings (no signature header). Signed `payment.captured` events return 200, so the endpoint looks healthy in normal traffic.

## 4. Remediation

Answer the verification ping before reading the signature, and keep verification strict for every other event. Minimal fix in `handle_payment_webhook`:

```diff
+    if event.get("event") == "webhook.verify":
+        return {"challenge": event.get("challenge")}
     signature = headers[SIGNATURE_HEADER]
```

Expected response for `{"event": "webhook.verify", "challenge": "chl_4f9c2e7a1b"}` without a signature header: HTTP 200 with `{"challenge": "chl_4f9c2e7a1b"}`.

Do **not** "fix" this by skipping verification when the header is missing: an unsigned `payment.captured` must never be processed. (Returning 401 for a missing header on other events is tracked separately as action item 4 of PM-2025-044.)

## 5. Diagnosis steps

1. Check the event type in the captured body. `webhook.verify` with no signature header means this runbook.
2. `btm replay <crash_id>` reproduces it exactly, because replays never send the (redacted) signature header.
3. After the fix, check the gateway dashboard: delivery status should return to `ACTIVE` within one ping interval.

## 6. Related

- **PM-2025-044** — webhook delivery paused after secret rotation (same signature).
