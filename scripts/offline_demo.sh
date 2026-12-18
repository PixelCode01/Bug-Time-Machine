#!/usr/bin/env bash
# Offline Bug Time Machine loop, no AWS needed:
#   1. start the buggy checkout-orders service with capture in file mode
#   2. trigger the three planted bugs (scrubbed bundles land in a temp dir)
#   3. btm replay each one: 500 reproduced, exit 1
#   4. start a patched copy (repo files untouched) and replay again: 200, exit 0
# The work directory is left in place for inspection; its path is printed at the end.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-$ROOT/.venv/bin/python}"
BTM="${BTM:-$ROOT/.venv/bin/btm}"
BUGGY_PORT="${BUGGY_PORT:-8100}"
FIXED_PORT="${FIXED_PORT:-8101}"
WORK="${BTM_DEMO_DIR:-$(mktemp -d -t btm-offline-demo.XXXXXX)}"
PIDS=()

stop_servers() {
  for pid in "${PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
}
trap stop_servers EXIT

start() {  # start <port> <app dir> <capture dir>
  if curl --noproxy '*' -s --max-time 1 "http://127.0.0.1:$1/healthz" >/dev/null; then
    echo "Port $1 is already in use. Choose an unused demo port." >&2
    exit 1
  fi
  BTM_CAPTURE_ENABLED=true BTM_API_URL="" BTM_CAPTURE_DIR="$3" PYTHONPATH="$ROOT:$2" \
    "$PY" -m uvicorn "${4:-demo_app.main:app}" --port "$1" --log-level warning >"$WORK/server-$1.log" 2>&1 &
  PIDS+=("$!")
  for _ in $(seq 1 60); do
    kill -0 "${PIDS[-1]}" 2>/dev/null || break
    curl --noproxy '*' -sf "http://127.0.0.1:$1/healthz" >/dev/null && return 0
    sleep 0.25
  done
  echo "server on :$1 did not start" >&2
  cat "$WORK/server-$1.log" >&2
  exit 1
}

crash_id() {  # crash_id <curl args...>  → prints the x-btm-crash-id header
  curl --noproxy '*' -s -o /dev/null -D - "$@" | awk 'tolower($1)=="x-btm-crash-id:" {print $2}' | tr -d '\r'
}

replay() {  # replay <id> <port>  → prints btm's exit code
  set +e
  "$BTM" replay "$1" --bundle-dir "$WORK/crashes" --target "http://127.0.0.1:$2" >>"$WORK/replay.log" 2>&1
  local code=$?
  set -e
  echo "$code"
}

echo "▶ starting buggy service on :$BUGGY_PORT (capture → $WORK/crashes)"
start "$BUGGY_PORT" "$ROOT/services/demo_app" "$WORK/crashes"
BASE="http://127.0.0.1:$BUGGY_PORT"

declare -A IDS
IDS[checkout-gst-decimal]=$(crash_id -X POST "$BASE/checkout" -H 'content-type: application/json' \
  -H 'authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c3JfMTAyNCJ9.c2lnbmF0dXJl' \
  -d '{"customer":{"name":"Priya Sharma","email":"priya.sharma@example.in","phone":"+91 98765 43210","pan":"ABCDE1234F"},
       "items":[{"sku":"TSHIRT-BLK-M","qty":2},{"sku":"MUG-STEEL","qty":1}],"coupon_code":"WINTER10",
       "payment":{"method":"CARD","card_number":"4111 1111 1111 1111","upi_id":null}}')
IDS[payment-webhook-unsigned-ping]=$(crash_id -X POST "$BASE/webhooks/payments" -H 'content-type: application/json' \
  -d '{"event":"webhook.verify","challenge":"chl_4f9c2e7a1b","account_id":"acc_kurtaco_live"}')
IDS[refund-rupee-string]=$(crash_id -X POST "$BASE/orders/ORD-2026-000418/refund" -H 'content-type: application/json' \
  -d '{"amount":"₹1,299.00","reason":"Size exchange","refund_to":{"method":"UPI","upi_id":"priya.sharma@okhdfcbank"},
       "customer_phone":"+91-98765-43210"}')

LEAKS=$(grep -l -E 'priya\.sharma@|ABCDE1234F|4111 1111|98765 43210|okhdfcbank|eyJhbGci' "$WORK"/crashes/*.json || true)
echo "▶ captured ${#IDS[@]} crashes; raw PII found in bundles: ${LEAKS:-none}"
[ -z "$LEAKS" ] || exit 1

echo "▶ preparing a patched copy (repo files are not modified)"
mkdir -p "$WORK/fixed/services/demo_app"
cp -r "$ROOT/services/demo_app/demo_app" "$WORK/fixed/services/demo_app/"
for p in "$ROOT"/services/demo_app/fixes/*.patch; do patch -p1 -s -d "$WORK/fixed" -i "$p"; done
start "$FIXED_PORT" "$WORK/fixed/services/demo_app" "$WORK/crashes-fixed"

printf '\n%-32s %-32s %-16s %-16s\n' "scenario" "crash id" "buggy build" "fixed build"
FAIL=0
for scenario in checkout-gst-decimal payment-webhook-unsigned-ping refund-rupee-string; do
  id="${IDS[$scenario]}"
  before=$(replay "$id" "$BUGGY_PORT")
  after=$(replay "$id" "$FIXED_PORT")
  b="exit $before"
  a="exit $after"
  [ "$before" = 1 ] && b="✗ 500 (exit 1)"
  [ "$after" = 0 ] && a="✓ 200 (exit 0)"
  printf '%-32s %-32s %-16s %-16s\n' "$scenario" "$id" "$b" "$a"
  if [ "$before" != 1 ] || [ "$after" != 0 ]; then FAIL=1; fi
done
echo
echo "work dir (bundles, logs): $WORK"
if [ "$FAIL" != 0 ]; then
  echo "✗ unexpected replay result; see $WORK/replay.log"
  exit 1
fi
echo "✓ all three bugs reproduced from scrubbed bundles and pass after their 2-line fixes"

echo "▶ regression suite: every bundle, re-verified by the PII detector, against both builds"
set +e
"$BTM" regress --bundle-dir "$WORK/crashes" --target "http://127.0.0.1:$BUGGY_PORT" >>"$WORK/replay.log" 2>&1
buggy_regress=$?
"$BTM" regress --bundle-dir "$WORK/crashes" --target "http://127.0.0.1:$FIXED_PORT" >>"$WORK/replay.log" 2>&1
fixed_regress=$?
set -e
if [ "$buggy_regress" = 1 ] && [ "$fixed_regress" = 0 ]; then
  echo "✓ btm regress --bundle-dir: buggy build FAIL (exit 1), fixed build ${#IDS[@]}/${#IDS[@]} PASS (exit 0)"
else
  echo "✗ regress gave buggy=$buggy_regress fixed=$fixed_regress; see $WORK/replay.log"
  exit 1
fi

if [[ "${1:-}" == "--sale-check" ]]; then
  echo "▶ winter sale readiness · local builds and synthetic data"
  # Negative control in a disposable build. Skipping discounts masks the crash.
  CONTROL_PORT="${CONTROL_PORT:-8104}"
  mkdir -p "$WORK/control"
  cp -r "$ROOT/services/demo_app/demo_app" "$WORK/control/"
  "$PY" - "$WORK/control/demo_app/pricing.py" <<'PYCONTROL'
from pathlib import Path
import sys
path = Path(sys.argv[1])
source = path.read_text()
if source.count("rate = COUPON_RATES[code]") != 1:
    raise SystemExit("Unexpected coupon implementation")
path.write_text(source.replace("rate = COUPON_RATES[code]", 'rate = Decimal("0.00")'))
PYCONTROL
  start "$CONTROL_PORT" "$WORK/control" "$WORK/control-crashes"
  GIFT_PORT="${GIFT_PORT:-8102}"
  PATCHED_GIFT_PORT="${PATCHED_GIFT_PORT:-8103}"
  GIFT_BUILD=original start "$GIFT_PORT" "$ROOT/scripts" "$WORK/gifts" gift_service:app
  GIFT_BUILD=patched start "$PATCHED_GIFT_PORT" "$ROOT/scripts" "$WORK/gifts-fixed" gift_service:app
  gift_id=$(crash_id -X POST "http://127.0.0.1:$GIFT_PORT/gift-wrap" -H 'content-type: application/json' \
    -d '{"quantity":"1,200","email":"gift@example.org"}')
  PYTHONPATH="$ROOT:$ROOT/cli" "$PY" "$ROOT/scripts/sale_check.py" "$WORK" "$BUGGY_PORT" "$FIXED_PORT" \
    "$GIFT_PORT" "$PATCHED_GIFT_PORT" "$CONTROL_PORT" "${IDS[checkout-gst-decimal]}" "${IDS[payment-webhook-unsigned-ping]}" \
    "${IDS[refund-rupee-string]}" "$gift_id"
  cid=${IDS[checkout-gst-decimal]}
  "$BTM" pin "$cid" --from-bundle "$WORK/crashes/$cid.json" --dir "$WORK/pinned" --expect-status 200 \
    --expect-json "$(cat "$ROOT/shared/winter10.json")"
  for port in "$BUGGY_PORT" "$CONTROL_PORT" "$FIXED_PORT"; do
    expected=1
    if [[ $port == "$FIXED_PORT" ]]; then expected=0; fi
    code=0
    "$BTM" regress --bundle-dir "$WORK/pinned" --require-expectations --target "http://127.0.0.1:$port" || code=$?
    echo "Port $port · exit $code"
    [[ $code == "$expected" ]] || exit 1
  done
  EVEN_PORT="${EVEN_PORT:-8105}"
  mkdir -p "$WORK/even"
  cp -r "$WORK/fixed/services/demo_app/demo_app" "$WORK/even/"
  "$PY" - "$WORK/even/demo_app/pricing.py" <<'PYROUND'
from pathlib import Path
import sys
path = Path(sys.argv[1])
source = path.read_text()
needle = "(subtotal * rate).quantize(PAISA, rounding=ROUND_HALF_UP)"
if source.count(needle) != 1:
    raise SystemExit("Unexpected discount implementation")
source = source.replace("from decimal import ", "from decimal import ROUND_HALF_EVEN, ", 1)
path.write_text(source.replace(needle, needle.replace("ROUND_HALF_UP", "ROUND_HALF_EVEN")))
PYROUND
  start "$EVEN_PORT" "$WORK/even" "$WORK/even-crashes"
  TAX_PORT="${TAX_PORT:-8106}"
  cd "$ROOT"
  sha256sum shared/promotion.py shared/promotions.json dashboard/matrix.js scripts/sale_matrix.py > "$WORK/policy.sha256"
  cp -r "$WORK/fixed/services/demo_app" "$WORK/tax"
  grep -Fq '(taxable * GST_RATE)' "$WORK/tax/demo_app/pricing.py"
  sed -i 's/(taxable \* GST_RATE)/(subtotal * GST_RATE)/' "$WORK/tax/demo_app/pricing.py"
  start "$TAX_PORT" "$WORK/tax" "$WORK/tax-crashes"
  (cd "$WORK" && sha256sum {even,fixed/services/demo_app,tax}/demo_app/pricing.py > builds.sha256)
  echo "▶ 50 baskets × 2 promotions · half-even vs half-up discounts"
  PYTHONPATH="$ROOT:$ROOT/cli" "$PY" "$ROOT/scripts/sale_matrix.py" "$WORK" "$EVEN_PORT" "$FIXED_PORT" "$TAX_PORT"
  for port in "$EVEN_PORT" "$FIXED_PORT"; do
    expected=1
    if [[ $port == "$FIXED_PORT" ]]; then expected=0; fi
    code=0
    "$BTM" regress --bundle-dir "${BTM_CASE_DIR:-$WORK/cases}" --require-expectations \
      --target "http://127.0.0.1:$port" || code=$?
    echo "New Year · port $port · exit $code"
    [[ $code == "$expected" ]] || exit 1
  done
  for port in "$EVEN_PORT" "$TAX_PORT"; do
    expected=1
    if [[ $port == "$EVEN_PORT" ]]; then expected=0; fi
    code=0
    "$BTM" regress --bundle-dir "${BTM_HOODIE_DIR:-$WORK/hoodie-cases}" --require-expectations \
      --target "http://127.0.0.1:$port" || code=$?
    echo "Hoodie · port $port · exit $code"
    [[ $code == "$expected" ]] || exit 1
  done
  sha256sum -c "$WORK/policy.sha256"
  echo "Reports: $WORK/hoodie.json  $WORK/hoodie.zip  $WORK/boundaries.json"
  echo "Reports: $WORK/sale-check.json  $WORK/matrix.json  $WORK/newyear15.zip"
fi
