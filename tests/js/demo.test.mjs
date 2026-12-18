// node --test tests/js: the recorded demo backend (dashboard/demo.js) behaves like the BTM API.
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";

globalThis.fetch = async () => ({ json: async () => JSON.parse(fs.readFileSync("dashboard/demo/data.json", "utf8")) });
const { demoApi } = await import("../../dashboard/demo.js");

test("lists the seeded crashes newest first, re-dated to now", async () => {
  const { items } = await demoApi("/crashes?limit=100");
  assert.deepEqual(items.map((i) => i.status), ["AWAITING_FIX", "AWAITING_FIX", "PII_BLOCKED", "RESOLVED"]);
  const newest = Date.parse(items[0].created_at);
  assert.ok(Math.abs(Date.now() - 3 * 60_000 - newest) < 60_000, "seed ages are kept relative to now");
  assert.match(items[0].crash_id, /^crs_\d{8}T\d{6}Z_[0-9a-f]{8}$/);
});

test("a triggered crash walks the pipeline one step per poll", async () => {
  const sent = await demoApi("/demo/trigger/checkout-gst-decimal", { method: "POST" });
  assert.equal(sent.status, "CAPTURED");
  assert.ok(sent.simulated_input, "the raw synthetic request comes back for the Sent vs stored view");
  const seen = [];
  for (let i = 0; i < 5; i++) seen.push((await demoApi(`/crashes/${sent.crash_id}`)).status);
  assert.deepEqual(seen, ["CAPTURED", "PII_VERIFIED", "DIAGNOSED", "AWAITING_FIX", "AWAITING_FIX"]);
  const payload = await demoApi(`/crashes/${sent.crash_id}/payload`);
  assert.equal(payload.crash_id, sent.crash_id, "ids are rewritten everywhere, including the snapshot");
  assert.ok(JSON.stringify(payload.request).includes("[REDACTED:"));
});

test("a blocked crash has no payload, and writes are refused", async () => {
  const sent = await demoApi("/demo/trigger/pii-canary", { method: "POST" });
  await demoApi(`/crashes/${sent.crash_id}`);
  assert.equal((await demoApi(`/crashes/${sent.crash_id}`)).status, "PII_BLOCKED");
  await assert.rejects(demoApi(`/crashes/${sent.crash_id}/payload`), /^Error: 410 PAYLOAD_DELETED/);
  await assert.rejects(demoApi(`/crashes/${sent.crash_id}/resolve`, { method: "POST" }), /405 READ_ONLY_DEMO/);
  await assert.rejects(demoApi("/demo/trigger/nope", { method: "POST" }), /404 UNKNOWN_SCENARIO/);
});

test("a repeat of the resolved refund bug points at that crash as seen before", async () => {
  const { items } = await demoApi("/crashes?limit=100");
  const resolved = items.find((i) => i.status === "RESOLVED");
  const sent = await demoApi("/demo/trigger/refund-rupee-string", { method: "POST" });
  let view;
  for (let i = 0; i < 4; i++) view = await demoApi(`/crashes/${sent.crash_id}`);
  const prior = view.diagnosis.prior_incidents;
  assert.equal(prior.length, 1);
  assert.equal(prior[0].crash_id, resolved.crash_id, "the link uses the seed's id in this session");
  assert.ok(Date.parse(prior[0].resolved_at) < Date.now());
});

test("sale rush replays 25 distinct checkout requests with one fingerprint", async () => {
  const { saleRush, checkoutImpact } = await import("../../dashboard/demo.js");
  const batch = await saleRush();
  assert.equal(new Set(batch.map(c => c.crash_id)).size, 25);
  assert.deepEqual(checkoutImpact(batch), { failures: 25, fingerprints: 1, waiting: 25 });
  const latest = batch.at(-1);
  assert.ok(latest.simulated_input);
  assert.equal((await demoApi("/crashes")).items[0].crash_id, latest.crash_id);
  const payload = await demoApi("/crashes/" + latest.crash_id + "/payload");
  assert.match(payload.request.body.customer.email, /REDACTED/);
  const variants = ["RESOLVED", "PII_BLOCKED", "CAPTURED"].map(status => ({...latest, status}));
  assert.deepEqual(checkoutImpact([...variants, latest, {...latest, route: "GET /other"}]),
    { failures: 2, fingerprints: 1, waiting: 1 });
});

test("clicking the rush during initial load seeds the dashboard only once", async () => {
  const demo = await import("../../dashboard/demo.js?cold");
  await Promise.all([demo.demoApi("/crashes"), demo.saleRush()]);
  const { items } = await demo.demoApi("/crashes");
  assert.equal(items.length, 29);
  assert.equal(demo.checkoutImpact(items).failures, 26);
});

test("the two 200 responses differ by the recorded checkout overcharge", () => {
  const { control, cases } = JSON.parse(fs.readFileSync("dashboard/demo/sale-check.json", "utf8"));
  assert.equal(control.status, 200);
  assert.equal(control.verdict, "MISMATCH");
  assert.equal(control.discount, "0.00");
  assert.equal(control.expected.total, "2068.25");
  assert.equal(control.overcharge, "229.80");
  assert.equal((Number(control.total) - Number(control.expected.total)).toFixed(2), control.overcharge);
  assert.ok(cases.some(row => row.name === "Winter coupon" && row.passed && row.after === 200));
});

test("newest insertion wins when two rushes end in the same millisecond", async (t) => {
  const { saleRush } = await import("../../dashboard/demo.js");
  const now = Date.now() + 1000;
  t.mock.method(Date, "now", () => now);
  const first = (await saleRush()).at(-1);
  const second = (await saleRush()).at(-1);
  assert.equal(first.created_at, second.created_at);
  assert.equal((await demoApi("/crashes")).items[0].crash_id, second.crash_id);
});
