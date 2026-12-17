// Bug Time Machine dashboard: static, no build step. Talks to the BTM HTTP API with x-btm-token.

// The API URL names its region (https://<id>.execute-api.<region>.amazonaws.com).
import { verifyMatrix, recorded } from "./matrix.js";
import { demoApi, saleRush, checkoutImpact } from "./demo.js";

let REGION = "ap-southeast-2";
const LIST_POLL_MS = 5000;
const DETAIL_POLL_MS = 2000;
const FINAL_STATUSES = new Set(["RESOLVED", "PII_BLOCKED"]);
const STATUSES = ["CAPTURED", "PII_VERIFIED", "PII_BLOCKED", "DIAGNOSED", "AWAITING_FIX", "RESOLVED"];

const $ = (id) => document.getElementById(id);
const state = { apiUrl: "", token: "", selected: null, crash: null, listTimer: null, detailTimer: null };

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

const STATUS_LABELS = {
  CAPTURED: "Captured",
  PII_VERIFIED: "Checked",
  PII_BLOCKED: "Blocked",
  DIAGNOSED: "Diagnosed",
  AWAITING_FIX: "Awaiting fix",
  RESOLVED: "Resolved",
};

function statusPill(status) {
  const pill = el("span", STATUS_LABELS[status] || status, "pill");
  pill.title = status;
  pill.dataset.status = STATUSES.includes(status) ? status : "UNKNOWN";
  return pill;
}

function since(ms) {
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
  return `${(s / 3600).toFixed(1)} h`;
}

function age(iso) {
  if (!iso) return "—";
  const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(iso)) / 1000));
  if (seconds >= 86400) return `${Math.floor(seconds / 86400)}d`;
  if (seconds >= 3600) return `${Math.floor(seconds / 3600)}h`;
  if (seconds >= 60) return `${Math.floor(seconds / 60)}m`;
  return `${seconds}s`;
}

// 429/503 come from API Gateway when the account's Lambda concurrency is exhausted: the Lambda
// never ran, so a short jittered retry is safe even for POST.
const BUSY = new Set([429, 503]);

async function api(path, options = {}) {
  if (state.demo) return demoApi(path, options);
  let response;
  for (let attempt = 0; ; attempt++) {
    response = await fetch(`${state.apiUrl}${path}`, {
      ...options,
      headers: { "x-btm-token": state.token, "content-type": "application/json", ...(options.headers || {}) },
    });
    if (!BUSY.has(response.status) || attempt === 2) break;
    await new Promise((resolve) => setTimeout(resolve, 400 * (attempt + 1) + Math.random() * 400));
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = body.error || {};
    throw new Error(`${response.status} ${error.code || ""} ${error.message || ""}`.trim());
  }
  return body;
}

function s3ConsoleUrl(uri) {
  const match = /^s3:\/\/([^/]+)\/(.+)$/.exec(uri || "");
  if (!match) return null;
  const [, bucket, key] = match;
  return `https://${REGION}.console.aws.amazon.com/s3/object/${encodeURIComponent(bucket)}?region=${REGION}&prefix=${encodeURIComponent(key)}`;
}

function rawInputKey(crashId) {
  return `btm.raw.${crashId}`;
}

// ---------- list ----------

// What to fix, in words: the raw fetch/HTTP error is kept as a tooltip.
function connectionProblem(err) {
  $("conn").title = err.message;
  const status = Number.parseInt(err.message, 10);
  if (status === 401 || status === 403) return "wrong token: run btm dashboard to open this page already connected";
  if (status === 404) return "no BTM API at this URL: use the ApiUrl output of BtmStack";
  if (status >= 500) return "the API is having trouble; try again in a moment";
  return "can't reach the API: check the URL (btm doctor helps)";
}

async function refreshList() {
  // A background tab doesn't need live updates; on a small account every poll is a Lambda invocation.
  if (!state.apiUrl || document.hidden) return;
  try {
    const data = await api("/crashes?limit=500");
    renderList(data.items || []);
    $("conn").textContent = `connected · ${state.where || REGION}`;
    $("conn").dataset.ok = "true";
    $("config").classList.add("is-connected");
    $("change-conn").hidden = false;
  } catch (err) {
    $("conn").textContent = connectionProblem(err);
    $("conn").dataset.ok = "false";
    // Show the form again so the URL or token can be fixed.
    $("config").classList.remove("is-connected");
    $("change-conn").hidden = true;
  }
}

// One row per problem: identical crashes (same fingerprint and status) collapse into one row with a count,
// so a crash storm reads as one bug, not 20 lines of ids. The row opens the most recent crash.
function groupCrashes(items) {
  const groups = new Map();
  for (const item of items) {
    const key = `${item.fingerprint || item.crash_id}|${item.status}`;
    const group = groups.get(key);
    if (group) group.count += 1;
    else groups.set(key, { latest: item, count: 1, ids: new Set() });
    groups.get(key).ids.add(item.crash_id);
  }
  return [...groups.values()];
}

function renderList(items) {
  const rows = $("crash-rows");
  rows.replaceChildren();
  if (!items.length) {
    const tr = el("tr");
    const td = el("td", "No crashes yet. Send a test crash above.", "muted");
    td.colSpan = 3;
    tr.append(td);
    rows.append(tr);
  }
  const impact = checkoutImpact(items);
  $("impact").hidden = !impact.failures;
  for (const [key, count] of Object.entries(impact)) $(key).textContent = String(count);
  const groups = groupCrashes(items);
  for (const { latest: item, count, ids } of groups) {
    const tr = el("tr");
    tr.tabIndex = 0;
    tr.dataset.id = item.crash_id;
    tr.dataset.ids = [...ids].join(" ");
    const isSelected = ids.has(state.selected);
    tr.classList.toggle("selected", isSelected);
    tr.setAttribute("aria-selected", String(isSelected));
    const problem = el("td");
    const title = el("strong", item.exception_type || "Unhandled exception");
    if (count > 1) title.append(" ", el("span", `×${count}`, "count"));
    problem.append(title, el("div", item.route || "", "muted small"));
    const statusCell = el("td");
    statusCell.append(statusPill(item.status));
    tr.append(problem, statusCell, el("td", `${age(item.created_at)} ago`, "muted"));
    tr.addEventListener("click", () => select(item.crash_id));
    tr.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        select(item.crash_id);
      }
    });
    rows.append(tr);
  }
  const problems = groups.length === 1 ? "1 problem" : `${groups.length} problems`;
  $("list-meta").textContent = `${items.length} crashes · ${problems}`;
}

// ---------- detail ----------

function select(crashId) {
  state.selected = crashId;
  state.payloadShownFor = null;
  // Keep the selection in the address bar, so refresh, back and shared links land on the same crash.
  const url = new URL(location.href);
  url.searchParams.set("crash", crashId);
  url.searchParams.delete("view");
  history.replaceState(null, "", url);
  for (const row of document.querySelectorAll("#crash-rows tr")) {
    const hit = (row.dataset.ids || "").split(" ").includes(crashId);
    row.classList.toggle("selected", hit);
    if (row.dataset.id) row.setAttribute("aria-selected", String(hit));
  }
  $("diff").hidden = true;
  $("diff-note").textContent = "";
  clearInterval(state.detailTimer);
  refreshDetail();
  state.detailTimer = setInterval(refreshDetail, DETAIL_POLL_MS);
}

async function refreshDetail() {
  const crashId = state.selected;
  if (!crashId || document.hidden) return;
  try {
    const crash = await api(`/crashes/${encodeURIComponent(crashId)}`);
    if (crashId === state.selected) {
      state.crash = crash;
      renderDetail(crash);
      // Resolved and blocked crashes never change again: stop asking the API about them.
      if (FINAL_STATUSES.has(crash.status)) clearInterval(state.detailTimer);
    }
  } catch (err) {
    $("detail-title").textContent = `${crashId}: ${err.message}`;
  }
}

// The most useful next CLI step for this crash, shown with a copy button.
function nextCommand(crash) {
  if (crash.status === "PII_BLOCKED") return "";
  if (state.demo) return "make demo-offline  # from the project folder after make install";
  if (crash.status === "RESOLVED") return `btm pin ${crash.crash_id} --dir regressions   # keep it as a CI regression test`;
  return `btm replay ${crash.crash_id} --target http://localhost:8000`;
}

function timeToFix(startIso, endIso) {
  const ms = Date.parse(endIso) - Date.parse(startIso);
  if (!Number.isFinite(ms) || ms < 0) return null;
  const total = Math.floor(ms / 1000);
  if (total < 60) return `${total}s`;
  const minutes = Math.floor(total / 60);
  if (minutes < 60) return `${minutes}m ${String(total % 60).padStart(2, "0")}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function renderDetail(crash) {
  $("detail").hidden = false;
  $("intro").hidden = true;
  $("detail-title").textContent = crash.exception_type
    ? `${crash.exception_type} in ${crash.route || "an unknown route"}`
    : crash.crash_id;
  $("detail-id").textContent = crash.crash_id;
  $("detail-status").replaceChildren(statusPill(crash.status));
  renderStages(crash.status, crash.diagnosis);

  const facts = $("facts");
  facts.replaceChildren();
  const rows = [
    ["Message", crash.exception_message],
    ["Source", crash.scenario_id ? `test crash (${crash.scenario_id})` : "captured from the service"],
    ["Fingerprint", crash.fingerprint ? `${crash.fingerprint} · the same bug always gets the same one` : "—"],
    ["Personal data", { CLEAN: "none found in the stored copy", BLOCKED: "found, so the stored copy was deleted" }[crash.pii_verdict]
      || "not checked yet"], ["Post-mortem", crash.postmortem_s3_uri || "—"],
  ];
  const resolution = crash.resolution;
  if (resolution) {
    const commit = /^0*$/.test(resolution.fix_commit || "") ? "" : ` (${resolution.fix_commit})`;
    rows.push(["Fix", `${resolution.fix_summary}${commit}`]);
    const ttr = timeToFix(crash.created_at, resolution.accepted_at);
    if (ttr) rows.push(["Time to fix", `${ttr}, crash to replay-verified fix`]);
  }
  for (const [label, value] of rows) {
    const dd = el("dd");
    const href = label === "Post-mortem" ? s3ConsoleUrl(value) : null;
    if (href) {
      // The post-mortem key is the useful part; the bucket name is noise.
      const a = el("a", `open ${String(value).split("/").pop()} in the S3 console`);
      a.href = href;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.title = value;
      dd.append(a);
    } else {
      dd.textContent = value ?? "—";
    }
    facts.append(el("dt", label), dd);
  }

  const command = nextCommand(crash);
  $("replay-cmd").textContent = command || "Nothing to replay: the stored copy was deleted.";
  $("replay-cmd").classList.toggle("muted", !command);
  $("copy-cmd").hidden = !command;
  renderDiagnosis(crash.diagnosis);
  renderSeenBanner(crash);

  const timeline = $("timeline");
  timeline.replaceChildren();
  // Time since capture says more than raw timestamps: how long each stage of the pipeline took.
  const start = Date.parse((crash.history || [])[0]?.at || "");
  for (const step of crash.history || []) {
    const li = el("li");
    const offset = Date.parse(step.at) - start;
    const when = Number.isFinite(offset) && offset > 0 ? `+${since(offset)}` : step.at.slice(11, 19) + " UTC";
    const time = el("span", ` ${when} · ${step.actor}`, "muted");
    time.title = step.at;
    li.append(statusPill(step.status), time);
    timeline.append(li);
  }
  const payloadReady = crash.status !== "CAPTURED" && crash.status !== "PII_BLOCKED";
  $("load-payload").disabled = !payloadReady;
  // Show the scrubbed copy straight away: it's the point of the page, and it never changes.
  if (payloadReady && state.payloadShownFor !== crash.crash_id) {
    state.payloadShownFor = crash.crash_id;
    loadPayload();
  }
  if (crash.status === "PII_BLOCKED") {
    $("diff-note").textContent = "Layer 2 blocked this payload and deleted it from S3. There is nothing to show, by design.";
  }
}

const STAGES = [
  ["CAPTURED", "Captured", "scrubbed inside the service"],
  ["PII_VERIFIED", "Checked", "second scan found no personal data"],
  ["DIAGNOSED", "Diagnosed", "Bedrock agent + runbooks"],
  ["AWAITING_FIX", "Awaiting fix", "waits for a passing replay"],
  ["RESOLVED", "Resolved", "replay passed, post-mortem written"],
];

const DIAGNOSIS_HINTS = {
  AGENT: "Bedrock agent + runbooks",
  FALLBACK_RULES: "rule-based (model unavailable)",
};

function renderStages(status, diagnosis) {
  const list = $("stages");
  list.replaceChildren();
  const blocked = status === "PII_BLOCKED";
  const reached = blocked ? 0 : STAGES.findIndex(([key]) => key === status);
  STAGES.forEach(([key, label, hint], index) => {
    const li = el("li");
    const source = key === "DIAGNOSED" && diagnosis
      ? (diagnosis.reused_from
        ? "reused from the first crash of the storm"
        : state.demo && diagnosis.diagnosis_source === "FALLBACK_RULES"
          ? "rule-based (recorded demo)"
          : DIAGNOSIS_HINTS[diagnosis.diagnosis_source])
      : null;
    li.append(el("strong", label), el("span", source || hint, "muted small"));
    if (blocked && index === 1) {
      li.className = "stage blocked";
      li.firstChild.textContent = "PII blocked";
      li.lastChild.textContent = "personal data found; stored copy deleted";
    } else if (blocked && index > 1) {
      li.className = "stage skipped";
    } else {
      li.className = index < reached ? "stage done" : index === reached ? "stage current" : "stage";
    }
    list.append(li);
  });
}

// A repeat of a bug that was already fixed is the moment the knowledge base pays off: say it up top.
function renderSeenBanner(crash) {
  const banner = $("seen-banner");
  const prior = (crash.diagnosis && crash.diagnosis.prior_incidents) || [];
  const latest = prior[0];
  banner.hidden = !latest || crash.status === "RESOLVED";
  if (banner.hidden) return;
  const when = `${age(latest.resolved_at)} ago ("${latest.fix_summary}")`;
  banner.replaceChildren(
    el("strong", "Seen before: "),
    prior.length > 1
      ? `this bug has been fixed ${prior.length} times, most recently ${when}. `
      : `this bug was fixed ${when}. `,
  );
  const open = el("button", "Open that crash", "link-button");
  open.type = "button";
  open.addEventListener("click", () => select(latest.crash_id));
  banner.append(open);
}

function renderDiagnosis(diagnosis) {
  const card = $("diagnosis-card");
  if (!diagnosis) { card.hidden = true; return; }
  card.hidden = false;
  const sourceLabel = { AGENT: "Bedrock agent", FALLBACK_RULES: "rule-based" }[diagnosis.diagnosis_source]
    || diagnosis.diagnosis_source;
  $("diag-source").textContent = diagnosis.reused_from
    ? `${sourceLabel} · reused from ${diagnosis.reused_from}`
    : sourceLabel;
  $("diag-source").title = diagnosis.diagnosis_source;
  $("diag-source").dataset.source = diagnosis.diagnosis_source;
  $("diag-summary").textContent = diagnosis.summary;
  $("diag-root").textContent = diagnosis.root_cause;
  const confidence = Number(diagnosis.confidence || 0);
  $("diag-bar").style.width = `${Math.round(confidence * 100)}%`;
  $("diag-conf").textContent = confidence.toFixed(2);
  $("diag-where").textContent = `${diagnosis.suspected_file}:${diagnosis.suspected_line} in ${diagnosis.suspected_function}`;
  $("diag-fix").textContent = diagnosis.suggested_fix;
  $("diag-replay").textContent = diagnosis.replay_notes || "—";
  const fromRules = diagnosis.diagnosis_source === "FALLBACK_RULES";
  $("diag-title").textContent = !fromRules
    ? "Diagnosis from the Bedrock agent, using your runbooks"
    : state.demo
      ? "Diagnosis from rules (the recorded demo doesn't call Bedrock)"
      : "Diagnosis from rules (the model was unavailable)";
  const link = $("diag-runbook");
  const uri = diagnosis.matched_runbook_uri;
  const ids = (diagnosis.runbook_ids || []).join(", ");
  link.textContent = uri || (ids ? `${ids} (by id; no retrieval in rule mode)` : "none above the relevance floor");
  const href = s3ConsoleUrl(uri);
  if (href) link.href = href; else link.removeAttribute("href");
  link.classList.toggle("muted", !href);
  const origin = { AGENT: "written by the agent", RULES: "from the matching rule" }[diagnosis.fix_edits_source];
  const patch = diagnosis.fix_patch
    ? `# suggested edit${origin ? `, ${origin}` : ""} · review and apply: btm fix ${state.selected}\n${diagnosis.fix_patch}`
    : "(no edit suggested: fix by hand, then btm resolve)";

  if ($("diag-patch").textContent !== patch) {
    $("diag-patch").replaceChildren(...patch.split("\n").map((line, index) =>
      el("span", (index ? "\n" : "") + line, line.startsWith("+") ? "pass" : line.startsWith("-") ? "hold" : "")));
  }
  const citations = $("citations");
  citations.replaceChildren();
  for (const c of diagnosis.citations || []) {
    const li = el("li");
    const a = el("a", c.s3_uri, "mono");
    const consoleHref = s3ConsoleUrl(c.s3_uri);
    if (consoleHref) { a.href = consoleHref; a.target = "_blank"; a.rel = "noopener noreferrer"; }
    li.append(el("strong", `${c.runbook_id || c.title} `), el("span", `score ${Number(c.score).toFixed(2)} `, "muted"), a,
      el("p", c.excerpt, "excerpt"));
    citations.append(li);
  }
  const none = !(diagnosis.citations || []).length;
  // A rule-based diagnosis never searches the knowledge base; "Matched runbook" above already says which applies.
  $("citations-block").hidden = none && diagnosis.diagnosis_source === "FALLBACK_RULES";
  citations.hidden = none;
  $("no-citations").hidden = !none;
  $("no-citations").textContent = "None: no runbook scored above the relevance floor.";
}

// ---------- stored payload (and what the trigger sent) ----------

function flatten(value, path, out) {
  if (value !== null && typeof value === "object") {
    const entries = Array.isArray(value) ? value.map((v, i) => [`[${i}]`, v]) : Object.entries(value).map(([k, v]) => [`.${k}`, v]);
    if (!entries.length) out.set(path, JSON.stringify(value));
    for (const [suffix, child] of entries) flatten(child, `${path}${suffix}`, out);
  } else {
    out.set(path, value === undefined ? "" : JSON.stringify(value));
  }
  return out;
}

async function loadPayload() {
  const crashId = state.selected;
  if (!crashId) return;
  $("diff-note").textContent = "Loading scrubbed payload from S3…";
  try {
    const snapshot = await api(`/crashes/${encodeURIComponent(crashId)}/payload`);
    const stored = sessionStorage.getItem(rawInputKey(crashId));
    // The real API never returns raw input; only the offline preview server supplies it.
    const preview = state.crash && state.crash.crash_id === crashId ? state.crash.simulated_input : null;
    const raw = stored ? JSON.parse(stored) : preview || null;
    renderDiff(raw, snapshot.request);
    const count = snapshot.scrub.redaction_count;
    $("payload-title").textContent = raw ? "Sent vs stored" : "Stored payload";
    $("diff-note").textContent = raw
      ? `${count} redactions. The left column is the synthetic request this browser fired; it was scrubbed before storage.`
      : `${count} redactions, made inside the service. The original request never left it, so this scrubbed copy is all that exists.`;
  } catch (err) {
    $("diff-note").textContent = `Payload unavailable: ${err.message}`;
  }
}

function renderDiff(raw, scrubbed) {
  const left = raw ? flatten(raw, "request", new Map()) : new Map();
  const right = flatten(scrubbed, "request", new Map());
  const rows = [...new Set([...left.keys(), ...right.keys()])].map((path) => {
    const a = left.has(path) ? left.get(path) : "";
    const b = right.has(path) ? right.get(path) : "(dropped)";
    const redacted = typeof b === "string" && b.includes("[REDACTED:");
    const kind = raw ? (a === b ? "same" : b === "(dropped)" ? "dropped" : "changed") : redacted ? "changed" : "same";
    return { path, a, b, kind };
  });
  // Redactions first, then dropped headers, then everything that passed through unchanged.
  const order = { changed: 0, dropped: 1, same: 2 };
  rows.sort((x, y) => order[x.kind] - order[y.kind] || x.path.localeCompare(y.path));
  const body = $("diff-rows");
  body.replaceChildren();
  for (const row of rows) {
    const tr = el("tr");
    tr.className = row.kind;
    tr.append(el("td", row.path, "mono"));
    if (raw) tr.append(el("td", row.a, "mono"));
    tr.append(el("td", row.b, "mono"));
    body.append(tr);
  }
  const unchanged = rows.filter((r) => r.kind === "same").length;
  const toggle = $("toggle-same");
  $("raw-col").hidden = !raw;
  $("diff").classList.toggle("no-raw", !raw);
  toggle.hidden = unchanged === 0;
  toggle.dataset.label = raw ? `${unchanged} unchanged fields` : `${unchanged} other fields`;
  toggle.textContent = `Show ${toggle.dataset.label}`;
  toggle.setAttribute("aria-expanded", "false");
  $("diff").classList.add("hide-same");
  $("diff").hidden = false;
}

// ---------- test-crash buttons ----------

async function trigger(scenario, button) {
  button.disabled = true;
  const name = button.querySelector("strong")?.textContent || scenario;
  $("trigger-status").textContent = `Sending: ${name}…`;
  try {
    const result = await api(`/demo/trigger/${encodeURIComponent(scenario)}`, { method: "POST" });
    sessionStorage.setItem(rawInputKey(result.crash_id), JSON.stringify(result.simulated_input));
    $("trigger-status").textContent = `Sent: ${name} → ${result.crash_id}. It is selected below; watch the stages fill in.`;
    // Open the new crash straight away; the list catches up on its own (it can be slow during a storm).
    select(result.crash_id);
    refreshList();
  } catch (err) {
    $("trigger-status").textContent = `Couldn't send ${name}: ${err.message}`;
  } finally {
    button.disabled = false;
  }
}

// ---------- wiring ----------

function connect(apiUrl, token) {
  state.apiUrl = apiUrl.replace(/\/+$/, "");
  const host = /execute-api\.([a-z0-9-]+)\.amazonaws\.com/.exec(state.apiUrl);
  if (host) REGION = host[1];
  // A local API (make preview) runs without AWS: say so instead of naming a region.
  state.where = host ? REGION : "offline preview";
  // The region already shows in the connection status; the subtitle names the service.
  $("region-label").textContent = "checkout-orders";
  state.token = token;
  localStorage.setItem("btm.apiUrl", state.apiUrl);
  // The token lives only as long as the tab: never persisted to disk.
  sessionStorage.setItem("btm.apiToken", state.token);
  clearInterval(state.listTimer);
  refreshList();
  state.listTimer = setInterval(refreshList, LIST_POLL_MS);
}

// dashboard/?demo: recorded data replayed in the browser, for anyone without AWS or a checkout.
function setupSaleReport() {
  const dialog = $("checks");
  const report = $("check-report");
  const modes = ["original", "bypass", "patched"];
  function render(data, mode) {
    const patched = mode === "patched";
    const control = data.control;
    for (const key of modes) $(key).setAttribute("aria-pressed", String(mode === key));
    if (mode === "bypass") {
      const money = amount => Number(amount).toLocaleString("en-IN", {style:"currency", currency:"INR"});
      const summary = el("div", null, "price-test");
      summary.append(el("p", "WINTER10 · Checkout only", "eyebrow"),
        el("h3", money(control.overcharge) + " too high", "hold"),
        el("p", "Skipping the coupon stops the crash. The shopper loses the discount and pays extra tax."));
      const price = el("table", null, "prices");
      const labels = el("tr");
      labels.append(el("th", "Quote"), el("th", "Expected"), el("th", "Returned"));
      price.append(labels);
      for (const key of ["discount", "total"]) {
        const line = el("tr");
        line.append(el("th", key === "total" ? "Total" : "Discount"),
          el("td", money(control.expected[key])), el("td", money(control[key]), "hold"));
        price.append(line);
      }
      summary.append(price);
      report.replaceChildren(el("h3", `Hold release · HTTP ${control.status} · ${control.verdict}`, "hold"),
        el("pre", '− rate = COUPON_RATES[code]\n+ rate = Decimal("0.00")', "patch compare-code"), summary);
      return;
    }
    const passed = data.cases.filter(row => patched && row.passed).length;
    const ready = passed === data.cases.length && passed > 0 && data.canary_blocked;
    report.replaceChildren(el("h3", (ready ? "Checks passed" : "Hold release") +
      ` · ${passed}/${data.cases.length} replays passed`, ready ? "pass" : "hold"));
    if (patched) {
      report.append(el("pre", '− rate = COUPON_RATES[code]\n+ rate = Decimal(str(COUPON_RATES[code]))', "patch compare-code"),
        el("p", "The rate stays in decimal arithmetic. The discount is rounded to the nearest paisa.", "muted small"));
    }
    for (const row of data.cases) {
      const ok = patched && row.passed;
      const line = el("div", null, "check-row");
      line.append(el("strong", row.name), el("span", ok ? row.detail :
        (patched ? "Expected response missing" : "Failure reproduced"), "muted"),
        el("code", `HTTP ${patched ? row.after : row.before}`, ok ? "pass" : "hold"));
      report.append(line);
    }
    if (patched && control.newYear) report.append(el("p","Next promotion · NEWYEAR15 on one mug · ₹"+control.newYear.discount+" off · ₹"+control.newYear.total+" total"));
    report.append(el("p", data.canary_blocked ? "✓ Privacy check passed · Synthetic email blocked" :
      "Privacy check failed", data.canary_blocked ? "pass" : "hold"));
  }
  const loadResults = async () => {
    const response = await fetch("demo/sale-check.json");
    if (!response.ok) throw new Error();
    const data = await response.json();
    const c = data.control;
    if (c.newYear?.currency !== "INR" || c.newYear.discount !== "52.43" || c.newYear.total !== "350.54" ||
        data.canary_blocked !== true || c.coupon !== "WINTER10" ||
        data.cases[0].before !== 500 || c.expected.total !== "2068.25" ||
        c.expected.discount !== "194.75" || c.expected.gst !== "315.50" ||
        c.expected.currency !== "INR" || c.fixed.currency !== "INR" ||
        c.discount !== "0.00" || c.gst !== "350.55" || c.total !== "2298.05" ||
        data.cases.length !== 4 || c.status !== 200 || c.verdict !== "MISMATCH" ||
        !data.cases[0].passed || data.cases[0].after !== 200 ||
        !["gst","total","discount"].every(key => [c,c.expected,c.fixed].every(row =>
          /^\d+\.\d{2}$/.test(row[key])) && c.fixed[key] === c.expected[key]) ||
        !(Number(c.total) > Number(c.fixed.total)) ||
        (Number(c.total)-Number(c.fixed.total)).toFixed(2) !== c.overcharge) throw new Error();
    return data;
  };
  const guide = $("guide");
  const money = x => Number(x).toLocaleString("en-IN", {style:"currency",currency:"INR"});
  function start({control:c}, recording, matrix) {
    const body = recording.scenarios["checkout-gst-decimal"].snapshot.request.body;
    const valid = body.coupon_code === c.coupon && body.items.length === 2 &&
      body.items[0].sku === "TSHIRT-BLK-M" && body.items[0].qty === 2 &&
      body.items[1].sku === "MUG-STEEL" && body.items[1].qty === 1 &&
      body.customer.email === "[REDACTED:EMAIL]" && body.payment.card_number === "[REDACTED:CARD]";
    if (!valid) throw new Error();
    function show(step, title, copy, bill = null) {
      $("stepper").textContent = ["Checkout", "Capture", "Replay", "Verify"].map((s,i) =>
        (i+1 === step ? "● " : "") + s).join("   /   ");
      const heading = el("h2",title);
      heading.tabIndex = -1;
      guide.replaceChildren(heading,el("p",copy));
      if ($("bill")) $("bill").replaceChildren();
      if (bill) {
        for (const [label,amount] of [["Discount",(Number(bill.discount)?"−":"")+money(bill.discount)],["GST",money(bill.gst)],["Total",money(bill.total)]]) {
          const row=el("div",label,"sum");
          row.append(el("b",amount));
          $("bill").append(row);
        }
      }
      if (step !== 1) heading.focus({preventScroll:true});
    }
    function action(id,label,fn,secondary=false) {
      const btn=el("button",label,secondary?"secondary":"primary");
      btn.id=id;
      btn.onclick=fn;
      guide.append(btn);
    }
    const basket = $("basket");
    const originalBasket = [...basket.children];
    function begin() {
      basket.replaceChildren(...originalBasket);
      show(1,"Which fix survives New Year?","You’re on call at Kurta & Co. Two holiday offers share one checkout. Start with a shopper’s winter order.");
      action("apply","Apply WINTER10 →",inspect);
      action("skip","See release results",results,true);
    }
    function inspect() {
      show(2,"Checkout crashed.","The service mixed a decimal price with a floating-point discount. Skipping the coupon stops the crash but adds ₹229.80 to this order.");
      guide.append(el("pre", "HTTP 500   POST /checkout   ·   "+body.coupon_code+"\n2 × TSHIRT-BLK-M   1 × MUG-STEEL\nEmail  "+body.customer.email+"\nCard   "+body.payment.card_number));
      action("choose","Replay the scrubbed cart →",choose);
    }
    function choose() {
      show(3,"Both builds pass.","Two decimal fixes give the promised winter price. They round discounts differently. Will they agree on the New Year offer?",c.expected);
      const panel=el("div",null,"offers");
      for(const build of ["A","B"]) {
        const row=el("div",null,"sum");
        const receipt=matrix.original[build];
        row.append(el("strong","Build "+build),el("span","HTTP "+receipt.status),el("b","✓ "+money(receipt.actual.total)));
        panel.append(row);
      }
      guide.append(panel);
      action("compare","Compare 100 recorded cases →",results);
    }
    function title(text,tag) {
      const header=el("div",text,"store");
      header.append(el("small",tag));
      basket.replaceChildren(header);
    }
    let revision = 0;
    function results() { render(matrix); }
    async function loadReport(file) {
      const ticket = ++revision;
      title("Checking receipts", "INR · v1");
      show(4,"Checking evidence…","Recalculating prices for every cart.");
      try {
        if (file && file.size > 512000) throw new Error();
        const data = file ? verifyMatrix(JSON.parse(await file.text())) :
          recorded(await (await fetch("demo/hoodie.json")).json(),"hoodie");
        if (ticket === revision) render(data, Boolean(file));
      } catch {
        if (ticket !== revision) return;
        title("No decision", "UNVERIFIED");
        show(4,"Release unverified.","Use a complete matrix.json or hoodie.json from make sale-check. Missing, inconsistent or unsupported evidence clears the decision.");
        action("restore","Restore original results",results);
        picker();
      }
    }
    function picker() {
      const input=el("input");
      input.type="file"; input.accept=".json,application/json"; input.hidden=true;
      input.onchange=()=>{ if(input.files.length) loadReport(input.files[0]); };
      guide.append(input);
      action("import-report","Open local JSON",()=>input.click(),true);
      guide.append(el("small","Synthetic reports from make sale-check stay in this browser.","local-hint"));
    }
    function render(data, imported=false) {
      ++revision;
      const {rows, failures, stats, suite, verdict}=data;
      const hoodie=suite==="hoodie";
      const scope=hoodie?"1 hoodie · WINTER10":"50 carts × 2 offers";
      const source=imported?"Local file":"Recorded test";
      const copy=imported?"Recalculated from file contents. The source of the observations is unverified.":
        hoodie?"Separate test. We changed B to tax the full price before discount. A passing this cart leaves its 15 earlier failures open.":
        "Every request returned HTTP 200. Only receipts matching the approved discount, tax and total pass.";
      show(4,verdict,copy);
      title(source,scope);
      for (const build of ["A","B"]) {
        const block=el("div",null,"result-block");
        const row=el("div",null,"sum");
        const score=stats[build];
        row.append(el("strong",hoodie && !imported && build==="B"?"Changed B":"Build "+build),el("span",score.http+" HTTP 200"),el("b",score.verified+" / "+rows.length+" verified"));
        const grid=el("div",null,"case-grid");
        grid.setAttribute("aria-hidden","true");
        for(const r of rows) grid.append(el("i",null,r[build].verified?"hit":"miss"));
        block.append(row,grid);
        basket.append(block);
      }
      basket.append(el("small","Each square is one receipt. Orange marks a mismatch."));
      const panel=el("div",null,"offers");
      const diffs=failures.flatMap(r=>[r.A,r.B].filter(x=>!x.verified).map(x=>Number(x.difference)));
      const coupons=[...new Set(failures.map(r=>r.coupon))].join(" + ");
      panel.append(el("strong",diffs.length ? coupons+" · "+diffs.length+" mismatch"+(diffs.length===1?"":"es") : "All receipts match policy"));
      if(diffs.length) {
        const lo=Math.min(...diffs), hi=Math.max(...diffs);
        panel.append(el("small",(lo>0?"Extra per affected order":"Actual minus approved")+" · "+money(lo)+(lo===hi?"":" to "+money(hi))));
      }
      guide.append(panel);
      if(failures.length) action("inspect-case","Inspect "+(failures.length>1?"first ":"")+"mismatch →",()=>detail(0,data,imported));
      if(!hoodie && !imported) action("try-tax","Change B · test a hoodie",()=>loadReport(),true);
      else action("restore","Original 100 cases",results,true);
      if(!imported) {
        const download=el("a","Report ↓","secondary");
        download.href="demo/"+suite+".json"; download.download=suite+".json"; guide.append(download);
      }
      picker();
    }
    function detail(index,data,imported) {
      const row=data.failures[index], [s,m,h]=row.counts;
      const gross=s*79900+m*34950+h*149900;
      const hoodie=data.suite==="hoodie";
      const wrong=["A","B"].filter(b=>!row[b].verified);
      const delta=Number(row[wrong[0]].difference);
      const heading=wrong.length>1?"Both receipts differ":delta===0?"Receipt differs":money(Math.abs(delta))+(delta>0?" too high":" too low");
      let copy=wrong.map(b=>"Build "+b+" differs on "+["discount","gst","total"].filter(k=>row[b].actual[k]!==row.expected[k]).join(", ")+".").join(" ");
      if(!imported) copy=hoodie?
        "Changed B taxed ₹1,499.00. The store applies 18% GST after the discount, on ₹1,349.10. A matches this single receipt.":
        "15% of "+money(gross/100)+" is ₹"+(gross*15/10000).toFixed(3)+". A rounds ties to even. B gives the shopper the extra paisa promised by half-up rounding.";
      show(4,heading,copy);
      title("Receipt "+(index+1)+" of "+data.failures.length,row.coupon);
      const items=[[s,"shirt"],[m,"mug"],[h,"hoodie"]].filter(([n])=>n).map(([n,label])=>n+" "+label+(n>1?"s":"")).join(" + ");
      basket.append(el("p",items+" · "+money(gross/100),"cart-line"));
      const table=el("table",null,"audit");
      for(const [label,key] of [["",""],["Discount","discount"],["GST","gst"],["Total","total"]]){
        const line=el("tr");
        line.append(el("th",label));
        for(const b of ["A","B","expected"]) {
          const value=b==="expected"?row.expected:row[b].actual;
          const name=b==="expected"?"Policy":b==="B" && hoodie && !imported?"B*":b;
          line.append(el(key?"td":"th",key?money(value[key]):name,key && value[key]!==row.expected[key]?"wrong":""));
        }
        table.append(line);
      }
      basket.append(table,el("small",(hoodie && !imported?"* Changed B · ":"")+"Approved total "+money(row.expected.total)+" · 18% demo GST"));
      if(data.failures.length>1) action("next-case","Next mismatch →",()=>detail((index+1)%data.failures.length,data,imported),true);
      action("back-results","All results",()=>render(data,imported),true);
      if(!imported && index===0){
        const link=el("a","Download this test · ZIP ↓","primary");
        link.id="download-case"; link.href=hoodie?"demo/hoodie.zip":"demo/newyear15.zip"; link.download=link.href.split("/").pop();
        guide.append(el("br"),link);
      } else if(!imported) action("first-case","First test & download",()=>detail(0,data,imported));
    }
    $("reset-tour").onclick=()=>{++revision;begin();$("apply").focus();};
    begin();
  }
  Promise.all([loadResults(),fetch("demo/data.json").then(r=>r.json()),
    fetch("demo/matrix.json").then(r=>r.json()).then(report=>recorded(report,"matrix"))])
    .then(args=>start(...args)).catch(()=>{
      guide.textContent="Checkout evidence unavailable. Release unverified. Check the recorded sale reports.";
      $("reset-tour").disabled=true;
    });
  async function openChecks() {
    dialog.showModal();
    for (const key of modes) $(key).disabled = true;
    report.textContent = "Loading recorded results…";
    try {
      const data = await loadResults();
      $("check-date").textContent = "Recorded local tests · " + data.checked.slice(0, 10) + " · Synthetic data";
      if (!data.control || data.control.verdict !== "MISMATCH" || data.cases.length !== 4) throw new Error();
      for (const key of modes) {
        $(key).disabled = false;
        $(key).onclick = () => render(data, key);
      }
      render(data, "bypass");
    } catch {
      report.textContent = "Results unavailable. Run make sale-check locally.";
    }
  }
  $("view-checks").onclick = $("review-checks").onclick = openChecks;
  $("close-checks").onclick = () => dialog.close();
}

function startDemo() {
  setupSaleReport();
  state.demo = true;
  state.apiUrl = "demo";
  state.where = "recorded demo, no AWS";
  $("region-label").textContent = "checkout-orders · recorded demo";
  $("rush-box").hidden=false;
  $("demo-note").hidden = false;
  $("proof").hidden = false;
  $("intro").lastElementChild.textContent = "Choose the winter sale simulation to group repeated crashes, then open the checkout fix to see the local replay results.";
  $("rush").onclick = async () => {
    $("rush").disabled = true;
    try {
      const batch = await saleRush();
      const latest = batch.at(-1);
      sessionStorage.setItem(rawInputKey(latest.crash_id), JSON.stringify(latest.simulated_input));
      select(latest.crash_id);
      await refreshList();
      const { failures, fingerprints } = checkoutImpact(batch);
      $("rush-result").textContent = `+${failures} new failures · ${fingerprints} shared error`;
      $("rush").textContent = "View checkout fix";
      $("rush").disabled = false;
      $("rush").onclick = () => {
        $("proof").open = true;
        $("proof").scrollIntoView({ block: "center" });
        $("proof").querySelector("summary").focus({preventScroll: true});
      };
    } catch (err) {
      $("rush-result").textContent = err.message;
      $("rush").disabled = false;
    }
  };
  $("config").hidden = true;
  refreshList();
  state.listTimer = setInterval(refreshList, LIST_POLL_MS);
}

function init() {
  const params = new URLSearchParams(location.search);
  // A hosted copy (GitHub Pages, CloudFront) with no API configured opens the recorded demo straight away.
  const hosted = !["localhost", "127.0.0.1"].includes(location.hostname) && location.protocol === "https:";
  const configured = params.get("api") || localStorage.getItem("btm.apiUrl");
  if (params.has("demo") || (hosted && !configured)) {
    wire();
    startDemo();
    return;
  }
  const fragment = new URLSearchParams(location.hash.slice(1));
  const apiUrl = params.get("api") || localStorage.getItem("btm.apiUrl") || "";
  // `btm dashboard` passes the token in the fragment (never sent to a server); drop it from the address bar.
  localStorage.removeItem("btm.apiToken"); // left behind by older versions
  const token = fragment.get("token") || sessionStorage.getItem("btm.apiToken") || "";
  if (fragment.has("token")) history.replaceState(null, "", location.pathname + location.search);
  $("api-url").value = apiUrl;
  $("api-token").value = token;
  wire();
  if (apiUrl && token) connect(apiUrl, token);
  // ?crash=<id> opens a crash directly (handy for links in chat or the README).
  const crash = params.get("crash");
  if (apiUrl && token && /^crs_\d{8}T\d{6}Z_[0-9a-f]{8}$/.test(crash || "")) {
    select(crash);
    if (params.get("view") === "payload") loadPayload();
  }
}

function wire() {
  $("config").addEventListener("submit", (event) => {
    event.preventDefault();
    connect($("api-url").value.trim(), $("api-token").value.trim());
  });
  for (const button of document.querySelectorAll(".trigger")) {
    button.addEventListener("click", () => trigger(button.dataset.scenario, button));
  }
  $("load-payload").addEventListener("click", loadPayload);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    refreshList();
    if (state.crash && !FINAL_STATUSES.has(state.crash.status)) refreshDetail();
  });
  $("change-conn").addEventListener("click", () => {
    $("config").classList.remove("is-connected");
    $("change-conn").hidden = true;
    $("api-url").focus();
  });
  $("toggle-same").addEventListener("click", () => {
    const hidden = $("diff").classList.toggle("hide-same");
    const label = $("toggle-same").dataset.label || "unchanged fields";
    $("toggle-same").textContent = `${hidden ? "Show" : "Hide"} ${label}`;
    $("toggle-same").setAttribute("aria-expanded", String(!hidden));
  });
  $("copy-cmd").addEventListener("click", async () => {
    const button = $("copy-cmd");
    try {
      await navigator.clipboard.writeText($("replay-cmd").textContent);
      button.textContent = "Copied";
    } catch {
      button.textContent = "Select & copy";
    }
    setTimeout(() => { button.textContent = "Copy"; }, 1500);
  });
}

init();
