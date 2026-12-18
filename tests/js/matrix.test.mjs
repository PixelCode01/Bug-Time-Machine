import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { verifyMatrix } from "../../dashboard/matrix.js";
const load = () => JSON.parse(fs.readFileSync("dashboard/demo/matrix.json","utf8"));
test("same winter price, different New Year receipts", () => {
  const {original, failures} = verifyMatrix(load());
  assert.equal(original.A.actual.total, "2068.25");
  assert.equal(failures.length, 15);
  assert.equal(failures[0].A.actual.total, "350.55");
  assert.equal(failures[0].B.actual.total, "350.54");
});
for (const [name, change] of Object.entries({
  missing: r => r.cases.pop(),
  duplicate: r => r.cases[4] = r.cases[0],
  inconsistent: r => r.summary.A.verified++,
  modified: r => r.cases[1].B.actual.total = "350.55",
  unverified: r => r.cases[0].A.status = 503,
  stale: r => r.cases[1].policy = "expired",
  forged: r => r.cases[1].expected.total = "350.55",
})) test("reject " + name + " report", () => {
  const data = load(); change(data);
  assert.throws(() => verifyMatrix(data));
});

const control = () => JSON.parse(fs.readFileSync("dashboard/demo/hoodie.json","utf8"));
for (const [a,b,verdict] of [
  ["A","B","A passes. Hold B."], ["B","A","Hold A. B passes."],
  ["A","A","Both pass."], ["B","B","Block both."],
]) test("derive verdict from receipt evidence: "+verdict, () => {
  const data = control(), row = data.cases[0];
  [row.A,row.B] = [row[a],row[b]];
  [data.summary.A,data.summary.B] = [data.summary[a],data.summary[b]];
  const result = verifyMatrix(data);
  assert.equal(result.verdict,verdict);
  assert.equal(result.failures.length, a==="A" && b==="A" ? 0 : 1);
});
for (const [name, change] of Object.entries({
  suite: r => r.suite = "unknown",
  truncated: r => r.suite = "matrix",
  missing: r => delete r.cases[0].B,
  flags: r => r.cases[0].B.verified = true,
  gst: r => r.cases[0].B.actual.gst = "242.84",
  difference: r => r.cases[0].B.difference = "0.00",
  currency: r => r.cases[0].B.actual.currency = "USD",
})) test("reject invalid hoodie "+name, () => {
  const data = control(); change(data);
  assert.throws(() => verifyMatrix(data));
});
