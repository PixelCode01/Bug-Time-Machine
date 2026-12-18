// Only two closed sets of carts are supported. The file cannot choose its own denominator.
function requireValid(condition) {
  if (!condition) throw new Error("Invalid promotion evidence");
}
const fixed = n => (n / 100).toFixed(2);
const fields = ["currency", "discount", "gst", "total"];

export function verifyMatrix(report) {
  const suite = report.suite === undefined ? "matrix" : report.suite; // V6 had no suite field.
  const hoodie = suite === "hoodie";
  const rows = report.cases;
  requireValid((hoodie || suite === "matrix") && Array.isArray(rows) && rows.length === (hoodie ? 1 : 100));
  const ids = new Set();
  const totals = { A: 0, B: 0 };
  for (const row of rows) {
    requireValid(Array.isArray(row.counts) && row.counts.length === 3 && row.counts.every(Number.isInteger));
    const [s, m, h] = row.counts;
    requireValid(["NEWYEAR15", "WINTER10"].includes(row.coupon) &&
      row.id === row.coupon + "-" + row.counts.join("") && !ids.has(row.id) &&
      row.policy === row.coupon + "-INR-v1");
    requireValid(hoodie ? row.id === "WINTER10-001" :
      s >= 0 && s <= 4 && m >= 1 && m <= 5 && h >= 0 && h <= 1);
    ids.add(row.id);
    const gross = s * 79900 + m * 34950 + h * 149900;
    const discount = Math.round(gross * (row.coupon === "WINTER10" ? 10 : 15) / 100);
    const gst = Math.round((gross - discount) * 18 / 100);
    const expected = {currency:"INR", discount:fixed(discount), gst:fixed(gst), total:fixed(gross - discount + gst)};
    requireValid(fields.every(k => row.expected[k] === expected[k]));
    for (const build of ["A", "B"]) {
      const result = row[build], actual = result.actual;
      requireValid(result.status === 200 && actual.currency === "INR" &&
        ["total","gst","discount"].every(k => typeof actual[k] === "string" && /^(0|[1-9]\d{0,7})\.\d{2}$/.test(actual[k])));
      // Verify receipt arithmetic separately from the store's tax and rounding rules.
      const off = Math.round(Number(actual.discount)*100);
      const tax = Math.round(Number(actual.gst)*100);
      requireValid(off <= gross && actual.total === fixed(gross-off+tax) &&
        result.difference === fixed(discount-off+tax-gst));
      const matches = fields.every(k => actual[k] === expected[k]);
      requireValid(result.verified === matches);
      if (matches) totals[build]++;
    }
  }
  for (const build of ["A","B"]) {
    const stats = report.summary[build];
    requireValid(stats.verified === totals[build] && stats.http === rows.length &&
      stats.mismatches === rows.length - totals[build] && stats.unverified === 0);
  }
  const a = totals.A === rows.length, b = totals.B === rows.length;
  const verdict = a ? (b ? "Both pass." : "A passes. Hold B.") : (b ? "Hold A. B passes." : "Block both.");
  const original = rows.find(r => r.id === "WINTER10-210");
  const failures = rows.filter(r => !r.A.verified || !r.B.verified);
  return {suite, rows, failures, original, stats: report.summary, verdict};
}

// Recorded narration and downloadable cases refer to specific fixtures only.
export function recorded(report, suite) {
  const matrix = verifyMatrix(report);
  requireValid(matrix.suite === suite);
  const first = matrix.failures[0];
  if (suite === "matrix") {
    requireValid(matrix.original.A.verified && matrix.stats.B.verified === 100 &&
      matrix.stats.A.verified === 85 && first.id === "NEWYEAR15-010" && first.A.actual.discount === "52.42");
  } else {
    requireValid(first.A.verified && first.B.actual.gst === "269.82" && first.B.difference === "26.98");
  }
  return matrix;
}
