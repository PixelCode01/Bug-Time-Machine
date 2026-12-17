# PM-2025-031 — Diwali sale checkout outage: coupon TypeError (Decimal × float)

**Doc ID:** PM-2025-031 · **Severity:** SEV-2 · **Date:** 2025-10-20 (Diwali sale) · **Duration:** 23 minutes (20:07–20:30 IST) · **Service:** checkout-orders · **Author:** Payments-Pricing on-call

## Summary

At the start of the Diwali sale, every checkout that used the coupon `DIWALI15` failed with HTTP 500. **1,184 failed checkouts** were recorded before the hotfix. Checkouts without a coupon kept working, which delayed detection by about 9 minutes because the overall error rate looked moderate.

## Error signature

```
TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'
  in apply_coupon (pricing.py): return subtotal * rate
```

## Root cause

The coupon rate was loaded from YAML as a float. The sale campaign added `DIWALI15: 0.15` to `coupons.yaml`, and the loader produced `float`. `apply_coupon()` multiplied the `Decimal` subtotal by that float, and Python refuses to mix the two types. Our unit tests only covered the no-coupon path.

## Timeline (IST)

- 20:00 Sale opens; the `DIWALI15` banner goes live.
- 20:07 First 500s on `POST /checkout`.
- 20:16 On-call paged via the checkout error-rate alarm.
- 20:24 Root cause identified from the traceback.
- 20:28 Hotfix deployed: **fix commit `7f3e9a1`**, which converts the rate with `Decimal(str(rate))` and quantizes with `ROUND_HALF_UP` (see RB-001 §5).
- 20:30 Error rate back to baseline.

## Resolution

Fix commit `7f3e9a1`. It was verified by replaying three captured failing requests, all of which returned 200 with the correct GST.

## Action items

1. **Add a Decimal-only lint rule** for pricing and refunds code (owner: Payments-Pricing). *Status: open.*
2. Test every coupon in `COUPON_RATES` in CI. *Status: done.*
3. Alert on per-route error rate, not only the global rate. *Status: done.*

## Related

RB-001 (money must use Decimal).
