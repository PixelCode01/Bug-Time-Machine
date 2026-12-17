# RB-001 — Money arithmetic must use Decimal (checkout pricing)

**Doc ID:** RB-001 · **Service:** checkout-orders · **Component:** pricing (`demo_app/pricing.py`) · **Owner:** Payments-Pricing team · **On-call channel:** #pricing-oncall · **Last reviewed:** 2025-11-04

## 1. Scope

This runbook covers every calculation of a rupee amount in checkout: cart subtotal, coupon discount, GST, and order total. It applies to `price_cart()`, `apply_coupon()` and any helper that multiplies or divides money.

## 2. Error signature

```
TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'
```

Typical stack: `checkout` → `price_cart` → `apply_coupon`, failing on a line like `return subtotal * rate`. The request is a `POST /checkout` with a non-null `coupon_code` (for example `WINTER10` or `NEWYEAR15`; historically `DIWALI15`). Checkouts without a coupon succeed, which makes the bug look intermittent.

## 3. Rules (non-negotiable)

1. **All money is `decimal.Decimal`, never float.** Catalog prices are stored as `Decimal("799.00")`.
2. **Rates from config are converted with `Decimal(str(x))`.** YAML/JSON loaders return floats such as `0.1`. Never pass a float directly into money arithmetic, and never write `Decimal(0.1)`, which captures binary float error.
3. **Quantize to `Decimal('0.01')` with `ROUND_HALF_UP` after every multiplication.** The tax authority rounds half-up at the paisa level, and banker's rounding causes ₹0.01 invoice mismatches.
4. **The GST rate constant is `GST_RATE = Decimal('0.18')`.** It lives in `data.py` and must not be re-declared elsewhere.
5. Serialise money to clients as a string with exactly two decimal places (`"2068.25"`), never as a JSON number.

## 4. Diagnosis steps

1. Find the innermost frame in `pricing.py`. If the failing expression multiplies a Decimal by a value that came from `COUPON_RATES` or another config map, it's this runbook.
2. Check the config type: `COUPON_RATES` was historically declared as `dict[str, float]`.
3. Reproduce with a coupon: `btm replay <crash_id>`. A 500 with the same TypeError confirms it.

## 5. Remediation

The minimal, approved fix inside `apply_coupon`:

```diff
-    rate = COUPON_RATES[code]
-    return subtotal * rate
+    rate = Decimal(str(COUPON_RATES[code]))
+    return (subtotal * rate).quantize(PAISA, rounding=ROUND_HALF_UP)
```

Expected result for the reference cart (2 × TSHIRT-BLK-M at ₹799.00 + 1 × MUG-STEEL at ₹349.50, coupon WINTER10): subtotal ₹1947.50, discount ₹194.75, GST ₹315.50, total ₹2068.25.

## 6. Prevention

- Lint rule (action item from PM-2025-031): forbid float literals in `pricing.py` and `refunds.py`.
- Unit-test every coupon in `COUPON_RATES`, not just the no-coupon path.

## 7. Related

- **PM-2025-031** — Diwali sale coupon TypeError outage (same signature).
- **RB-003** — parsing client-formatted INR amounts (also Decimal rules).
