# RB-003 — Parsing INR amount strings in refund requests

**Doc ID:** RB-003 · **Service:** checkout-orders · **Component:** refunds (`demo_app/refunds.py`) · **Owner:** Payments-Pricing team · **On-call channel:** #pricing-oncall · **Last reviewed:** 2025-11-18

## 1. Scope

This runbook covers `POST /orders/{order_id}/refund` and the helper `parse_refund_amount()`. Support tools and the mobile app send the refund `amount` as a **string**.

## 2. Domain facts

- **Clients send amounts as display strings like `₹1,29,999.00`.** That's Indian lakh grouping: commas after the first three digits, then every two. Variants seen in production: `₹1,299.00`, `Rs. 2,499.00`, `INR 499`, `1299.00`.
- **Strip `₹`, `Rs.`, `INR`, spaces and commas, then `Decimal`.** Never use `float()` (see RB-001).
- Reject amounts ≤ 0 or **> order total** with HTTP 422 and the detail `refund exceeds order total`.
- The refund id format is `RFD-<order_id>-<amount_in_paise>`, e.g. `RFD-ORD-2026-000418-129900`. It is deterministic, so retries are idempotent.

## 3. Error signature

```
decimal.InvalidOperation: [<class 'decimal.ConversionSyntax'>]
```

Typical stack: `refund_order` → `create_refund` → `parse_refund_amount`, failing on `return Decimal(raw)`. It is triggered by any amount containing `₹`, `Rs.` or grouping commas. A plain `"1299.00"` works, so the bug hides in API tests that use clean numbers.

## 4. Diagnosis steps

1. Look at the scrubbed request body in the crash snapshot. Amounts are **not** PII and are never redacted, so the raw string is visible.
2. If the amount contains a currency symbol or commas, it's this runbook.
3. `btm replay <crash_id>` reproduces it deterministically.

## 5. Remediation

Minimal fix in `parse_refund_amount`:

```diff
-    return Decimal(raw)
+    cleaned = raw.replace("₹", "").replace("Rs.", "").replace(",", "").strip()
+    return Decimal(cleaned)
```

Follow-up (not required for the hotfix): replace it with the shared `parse_inr()` helper, which also strips `INR` and validates two decimal places.

Expected response for `{"amount": "₹1,299.00"}` on `ORD-2026-000418` (total ₹2499.00): HTTP 200, `refund_id` `RFD-ORD-2026-000418-129900`, `amount` `"1299.00"`, `status` `INITIATED`.

## 6. Related

- **RB-001** — Decimal-only money rules and ROUND_HALF_UP quantization.
