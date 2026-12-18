// Recorded demo (dashboard/?demo): the BTM API, replayed in the browser from demo/data.json.
// The data is real output of the scrubber and the rule-based diagnosis (scripts/build_demo_data.py).
// Nothing is sent anywhere. Each crash moves one pipeline step per poll, like the live pipeline does.

const ISO = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z$/;
let data = null;
const crashes = new Map(); // crash_id -> { steps, step, snapshot, simulated_input }
const renamed = new Map(); // recorded seed id -> its id in this session, so "seen before" links still resolve

function pad(n) {
  return String(n).padStart(2, "0");
}

function newId(at) {
  const d = new Date(at);
  const stamp = `${d.getUTCFullYear()}${pad(d.getUTCMonth() + 1)}${pad(d.getUTCDate())}T${pad(d.getUTCHours())}${pad(d.getUTCMinutes())}${pad(d.getUTCSeconds())}Z`;
  const suffix = Array.from(crypto.getRandomValues(new Uint8Array(4)), (b) => b.toString(16).padStart(2, "0")).join("");
  return `crs_${stamp}_${suffix}`;
}

// Re-date a recorded crash so it happened `createdAt`, and give it a fresh id that matches.
function relive(recording, createdAt) {
  const shift = createdAt - Date.parse(recording.steps[0].created_at);
  const id = newId(createdAt);
  let text = JSON.stringify(recording).replaceAll(recording.crash_id, id);
  for (const [from, to] of renamed) text = text.replaceAll(from, to);
  const moved = JSON.parse(text, (_, value) =>
    typeof value === "string" && ISO.test(value) ? new Date(Date.parse(value) + shift).toISOString() : value,
  );
  return { id, ...moved };
}

let loading;
function load() {
  // A button click can arrive while the first list request is still loading.
  return loading ??= loadSeeds().catch(error => {
    loading = undefined;
    throw error;
  });
}

async function loadSeeds() {
  const response = await fetch("demo/data.json");
  data = await response.json();
  const now = Date.now();
  for (const seed of data.seeds) {
    const crash = relive(seed, now - seed.minutes_ago * 60_000);
    renamed.set(seed.crash_id, crash.id);
    crashes.set(crash.id, { ...crash, step: crash.steps.length - 1 });
  }
}

function problem(status, code, message) {
  return new Error(`${status} ${code} ${message}`);
}

function listItem(view) {
  return Object.fromEntries(data.list_keys.map((key) => [key, view[key] ?? null]));
}

export async function demoApi(path, options = {}) {
  await load();
  const method = (options.method || "GET").toUpperCase();
  const [route, query = ""] = path.split("?");
  if (method === "GET" && route === "/crashes") {
    const wanted = new URLSearchParams(query).get("status");
    const items = [...crashes.values()].reverse() // Stable sort keeps the newest insertion first on timestamp ties.
      .map((c) => c.steps[c.step])
      .filter((view) => !wanted || view.status === wanted)
      .sort((a, b) => b.created_at.localeCompare(a.created_at))
      .map(listItem);
    return { items, next_token: null };
  }
  const trigger = /^\/demo\/trigger\/([a-z-]+)$/.exec(route);
  if (method === "POST" && trigger) {
    const recording = data.scenarios[trigger[1]];
    if (!recording) throw problem(404, "UNKNOWN_SCENARIO", "unknown scenario id");
    const crash = relive(recording, Date.now());
    crashes.set(crash.id, { ...crash, step: 0 });
    return { crash_id: crash.id, status: "CAPTURED", scenario_id: trigger[1], simulated_input: crash.simulated_input };
  }
  const detail = /^\/crashes\/(crs_[0-9TZ]+_[0-9a-f]{8})(\/payload)?$/.exec(route);
  const crash = detail && crashes.get(detail[1]);
  if (method === "GET" && crash) {
    if (!detail[2]) {
      const view = crash.steps[crash.step];
      crash.step = Math.min(crash.step + 1, crash.steps.length - 1);
      return view;
    }
    const status = crash.steps[crash.step].status;
    if (status === "PII_BLOCKED") throw problem(410, "PAYLOAD_DELETED", "payload was blocked and deleted");
    if (status === "CAPTURED" || !crash.snapshot) throw problem(409, "PAYLOAD_NOT_VERIFIED", "not verified yet");
    return crash.snapshot;
  }
  if (method === "POST") throw problem(405, "READ_ONLY_DEMO", "resolving needs the real API and btm resolve");
  throw problem(404, "CRASH_NOT_FOUND", "no crash with that id");
}

// Replay a burst locally. Never fan out requests to the connected AWS account.
export async function saleRush() {
  await load();
  const recording = data.scenarios["checkout-gst-decimal"];
  const end = Date.now();
  const batch = [];
  for (let i = 24; i >= 0; i--) {
    const crash = relive(recording, end - i * 100);
    crashes.set(crash.id, { ...crash, step: crash.steps.length - 1 });
    batch.push(crash.steps.at(-1));
  }
  return batch;
}

// Count failures, not people or orders. A fingerprint can span several pipeline states.
export function checkoutImpact(items) {
  const open = items.filter(item => item.route === "POST /checkout" &&
    item.status !== "PII_BLOCKED" && item.status !== "RESOLVED");
  return {
    failures: open.length,
    fingerprints: new Set(open.map(item => item.fingerprint || item.crash_id)).size,
    waiting: open.filter(item => item.status === "AWAITING_FIX").length,
  };
}
