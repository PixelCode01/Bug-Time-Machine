# PM-2025-044 — Payment webhooks paused after secret rotation: KeyError on unsigned ping

**Doc ID:** PM-2025-044 · **Severity:** SEV-2 · **Date:** 2025-12-02 · **Duration:** 3 hours 12 minutes of paused webhook delivery · **Service:** checkout-orders · **Author:** Payments-Pricing on-call

## Summary

After a scheduled webhook-secret rotation, the payment gateway sent its unsigned `webhook.verify` ping to `POST /webhooks/payments`. The endpoint returned HTTP 500 three times, and the gateway **paused webhook delivery**. For 3 hours 12 minutes, **2,406 captured payments** stayed `PENDING` in order views and 214 customers contacted support asking whether they had been charged.

## Error signature

```
KeyError: 'x-pg-signature'
  in handle_payment_webhook (webhooks.py): signature = headers[SIGNATURE_HEADER]
```

## Root cause

`handle_payment_webhook()` read the `x-pg-signature` header with `headers[...]` before looking at the event type. Signed events always carry the header, so normal traffic was fine. The verification ping is unsigned by design (RB-002 §2), and nothing had exercised that path since the endpoint was first registered.

## Timeline (IST)

- 14:00 Secret rotated; gateway sends `webhook.verify`.
- 14:00–14:12 Three pings fail with 500; delivery paused at 14:12.
- 16:40 Support escalates a spike in "payment pending" tickets.
- 17:02 Root cause found by replaying the captured ping request.
- 17:12 **Fix commit `c41d2b8`** deployed: answer `webhook.verify` with its challenge before reading the signature. Delivery resumed and the gateway re-sent the queued events.

## Action items

1. Contract test: every gateway event type, including `webhook.verify`, with and without a signature. *Status: done.*
2. Alert on the gateway's "delivery paused" notification, not only on our 5xx rate. *Status: done.*
3. Rotate the webhook secret in staging first. *Status: in progress.*
4. Return 401 instead of 500 when any other event arrives without a signature. *Status: open.*

## Related

RB-002 (payment webhook signatures and unsigned pings).
