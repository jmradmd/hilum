import assert from "node:assert/strict";
import { generateKeyPairSync, sign } from "node:crypto";
import { canonicalizeJcs, computeSubjectHash } from "../../shared/jcs.ts";
import { test } from "node:test";
import { createElement } from "react";
import { flushSync } from "react-dom";
import { Simulate } from "react-dom/test-utils";
import { registerAppHooks } from "./app-hooks.mjs";
import { mount, flush } from "./dom.mjs";

const hooks = registerAppHooks();
const { default: App } = await import("../src/App.tsx");
const { CaseView } = await import("../src/CaseView.tsx");
const { AgentWire } = await import("../src/AgentWire.tsx");
const { ClinicianChat } = await import("../src/ClinicianChat.tsx");
const { CASE_BY_ID } = await import("../src/cases.ts");
const { indexSessions, caseResolver } = await import("../src/inbox.ts");
const { isCat1Thread, isTerminalClosed, personas } = await import("../src/api.ts");
hooks.deregister();

globalThis.location = window.location;
window.parent = window;
window.setTimeout = setTimeout;
window.clearTimeout = clearTimeout;
const storage = new Map();
globalThis.sessionStorage = {
  getItem: key => storage.get(key) ?? null,
  setItem: (key, value) => storage.set(key, value),
  removeItem: key => storage.delete(key),
};
globalThis.WebSocket = class { close() {} };
const click = element => flushSync(() => Simulate.click(element));
const thread = (id, fields = {}) => {
  const spec = CASE_BY_ID[id];
  return { accession: spec.accession, patient_ref: spec.patientRef, scenario_id: spec.scenarioId,
    category: spec.category, state: "DELIVERED", thread_id: "thread-" + id, participants: [], open_gates: [],
    updated_at: "2026-12-01T10:00:00Z", ...fields };
};

function backend(t, initial) {
  const threads = [...initial], posts = [], events = [];
  const finding = row => ({
    message_id: "finding-" + row.thread_id, thread_id: row.thread_id, type: "finding",
    sender: { role: "radiologist", actor_type: "human" }, body: { summary: "Synthetic finding" },
  });
  events.push(...threads.map(finding));
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const url = new URL(path, window.location);
    const body = init.body && JSON.parse(init.body);
    if (init.method === "POST") posts.push({ path: url.pathname, body });
    if (path === "/v1/dev/login") return Response.json({ token: body.participant_id });
    if (url.pathname === "/v1/threads") {
      if (body) {
        const row = { ...thread("a"), ...body };
        threads.push(row);
        return Response.json(row);
      }
      const accession = url.searchParams.get("accession");
      return Response.json({ threads: threads.filter(row => !accession || row.accession === accession) });
    }
    if (path === "/v1/human/actions") {
      events.push({ ...body, message_id: "post-" + posts.length, sender: { role: "ordering_provider" } });
      return Response.json({ message_id: events.at(-1).message_id });
    }
    const row = threads.find(row => url.pathname.split("/").includes(row.thread_id));
    if (url.pathname.endsWith("/messages")) return Response.json(events.filter(event => event.thread_id === row?.thread_id));
    if (row && path === "/v1/threads/" + row.thread_id) return Response.json(row);
    if (url.pathname.endsWith("/ask")) return Response.json({ answer: "See **comparison**.", cited_refs: [] });
    if (path === "/pr/v1/inbox") return Response.json({ threads: [] });
    return Response.json({});
  });
  return { posts, threads, events };
}

async function render(t, search = "") {
  storage.clear();
  globalThis.location = window.location = new URL("http://127.0.0.1:3100/" + search);
  const view = mount(createElement(App));
  t.after(() => view.unmount());
  await flush();
  return view;
}

test("Clinical Inbox indexes four synthetic charts, opens each and reuses the active episode", async t => {
  const { posts, threads } = backend(t, [thread("c")]);
  const view = await render(t);
  const rows = view.all(n => n.getAttribute("data-testid")?.startsWith("inbox-row-"));
  assert.deepEqual(rows.map(n => n.getAttribute("data-testid")), ["c", "a", "b", "d"].map(id => "inbox-row-" + id));
  for (const [index, pattern] of [/Corinne.*Follow-up needed/, /Maribel.*In review/, /Desmond.*In review/, /Leonard.*In review/].entries())
    assert.match(rows[index].text, pattern);
  // Active finding leads with its colored Cat badge; unstarted placeholders stay neutral with no Cat badge or preview.
  assert.doesNotMatch(rows[0].getAttribute("class"), /\burgent\b/);
  assert.ok([...rows[0].descendants()].some(n => n.getAttribute("class") === "category cat3" && n.text.trim() === "Cat 3"));
  for (const placeholder of rows.slice(1)) {
    assert.doesNotMatch(placeholder.getAttribute("class"), /\burgent\b/);
    assert.equal([...placeholder.descendants()].some(n => n.getAttribute("class")?.includes("category")), false);
    assert.doesNotMatch(placeholder.text, /Pending radiology read|Cat [123]/);
  }
  assert.equal(rows[2].text.includes(CASE_BY_ID.b.summary), false);

  for (const key of ["c", "d", "a", "b"]) {
    click(view.byTestId("inbox-row-" + key));
    await flush();
    assert.ok(view.find(n => n.getAttribute("class") === "patient-header"), "opened " + key);
    assert.match(view.container.text, new RegExp(CASE_BY_ID[key].accession));
    click(view.button("← All Cases"));
    await flush();
  }
  assert.equal(posts.filter(p => p.path === "/v1/threads").length, 3);
  for (const row of threads.filter(t => t.thread_id !== "thread-c")) {
    const creation = posts.find(p => p.path === "/v1/threads" && p.body.thread_id === row.thread_id);
    const finding = posts.find(p => p.body.type === "finding" && p.body.thread_id === row.thread_id);
    assert.ok(!("study_instance_uid" in creation.body));
    assert.equal(finding.body.body.study_instance_uid, CASE_BY_ID[row.patient_ref.at(-1)].studyUid);
  }
});

test("urgency outranks recency, newer equal-priority episodes lead, and closed episodes sort last", () => {
  const rows = [thread("a", { category: 1 }), thread("b", { updated_at: "2026-12-01T11:00:00Z" }),
    thread("c", { state: "CLOSED" }), thread("d", { open_gates: [{ gate_type: "finding_ack" }] }),
    thread("b", { thread_id: "older", state: "EXPIRED" }),
    thread("a", { thread_id: "newer-routine", updated_at: "2026-12-01T14:00:00Z" })];
  const index = indexSessions(rows);
  assert.deepEqual(index.sessions.map(s => s.key), ["b", "a", "d", "c"]);
  assert.equal(index.sessions[1].thread.thread_id, "thread-a");
  assert.deepEqual(index.earlier.map(s => s.thread.thread_id), ["newer-routine", "older"]);
});

test("a failed initial finding retries on the original thread, including concurrent opens", async t => {
  const spec = CASE_BY_ID.d;
  let creates = 0;
  const keys = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    if (path.includes("?accession=")) return Response.json([]);
    if (path === "/v1/dev/login") return Response.json({ token: "rad" });
    if (path === "/v1/threads") { creates++; return Response.json(thread("d")); }
    keys.push(JSON.parse(init.body).idempotency_key);
    return Response.json({}, { status: keys.length === 1 ? 503 : 200 });
  });
  const resolve = caseResolver("provider", personas[0], () => {});
  const row = indexSessions([]).sessions.find(s => s.spec === spec);
  const first = resolve(row);
  assert.equal(resolve(row), first);
  await assert.rejects(first, /503/);
  await resolve({ ...row, thread: thread("d") });
  assert.equal(creates, 1);
  assert.deepEqual(keys, ["stage-finding:thread-d", "stage-finding:thread-d"]);
});

test("urgent inbox chat selects, posts and opens a chart with unique controls", async t => {
  const { posts } = backend(t, [thread("b")]);
  const view = await render(t);
  const launcher = view.byTestId("clinician-chat-launcher");
  const drawer = view.byTestId("clinician-chat-drawer");
  assert.equal(drawer.getAttribute("role"), "region");
  assert.equal(drawer.getAttribute("aria-label"), "Hilum clinical chat");
  assert.match(launcher.getAttribute("class"), /is-urgent/);
  assert.equal(launcher.getAttribute("aria-expanded"), "true");
  assert.ok([...launcher.descendants()].some(n => n.getAttribute("class") === "chat-dot"));
  assert.equal(view.button("DesmondUrgent").getAttribute("aria-pressed"), "true");
  click(view.button("LeonardIn review"));
  const note = view.find(n => n.getAttribute("aria-label") === "Message care team");
  flushSync(() => Simulate.change(note, { target: { value: "Please review the comparison." } }));
  flushSync(() => Simulate.submit(note.parentNode));
  await flush();
  const creation = posts.find(p => p.path === "/v1/threads");
  const sent = posts.find(p => p.body.type === "question");
  assert.equal(creation.body.accession, CASE_BY_ID.d.accession);
  assert.equal(sent.body.thread_id, creation.body.thread_id);
  assert.equal(sent.body.body.text, "Please review the comparison.");
  assert.match(drawer.text, /Please review the comparison/);
  click(view.button("Open full chart"));
  await flush();
  assert.equal(launcher.getAttribute("aria-expanded"), "false");
  assert.equal(document.activeElement?.getAttribute("aria-label"), "Custom clinical question");
  click(launcher);
  assert.equal(view.all(n => n.tagName === "INPUT" && /question|ask/i.test(n.getAttribute("aria-label"))).length, 1);
  assert.equal(view.all(n => n.tagName === "BUTTON" && /^(ask|send)( question)?$/i.test(n.text)).length, 1);
  assert.equal(view.all(n => n.tagName === "BUTTON" && /agent activity/i.test(n.text)).length, 1);
  assert.equal(view.all(n => n.getAttribute("role") === "dialog").length, 0);
  click(launcher);
  await flush();
  assert.equal(launcher.getAttribute("aria-expanded"), "false");
});

test("Phase-5 1.1: embedded /?embed=1 ClinicianChat allows active threads without radiology impersonation on unstarted cases", async t => {
  const { posts } = backend(t, [thread("b")]);
  const view = await render(t, "?embed=1");
  const launcher = view.byTestId("clinician-chat-launcher");
  const drawer = view.byTestId("clinician-chat-drawer");
  assert.equal(launcher.getAttribute("aria-expanded"), "false");
  click(launcher);
  assert.equal(view.button("DesmondUrgent").getAttribute("aria-pressed"), "true");

  // Active thread (Desmond) allows clinician messaging and opening full chart.
  const activeInput = view.find(n => n.getAttribute("aria-label") === "Message care team");
  assert.equal(activeInput.disabled, false);
  flushSync(() => Simulate.change(activeInput, { target: { value: "Checking CTPA status." } }));
  flushSync(() => Simulate.submit(activeInput.parentNode));
  await flush();
  assert.ok(posts.some(p => p.path === "/v1/human/actions" && p.body.body?.text === "Checking CTPA status."));

  // Unstarted case (Leonard) disables posting and refuses radiology impersonation on Open full chart.
  click(view.button("LeonardIn review"));
  const waitingInput = view.find(n => n.getAttribute("aria-label") === "Message care team");
  assert.equal(waitingInput.disabled, true);
  assert.match(drawer.text, /Not started yet\./);
  const countBefore = posts.length;
  click(view.button("Open full chart"));
  await flush();
  assert.match(drawer.text, /starts when Radiology sends the finding from OpenPACS/i);
  assert.equal(posts.length, countBefore);
  assert.equal(posts.some(p => p.path === "/v1/threads"), false);
  assert.equal(posts.some(p => p.path === "/v1/dev/login" && p.body?.role === "radiologist"), false);

  // Active thread still opens full chart cleanly.
  click(view.button("DesmondUrgent"));
  click(view.button("Open full chart"));
  await flush();
  assert.equal(launcher.getAttribute("aria-expanded"), "false");
  assert.equal(document.activeElement?.getAttribute("aria-label"), "Custom clinical question");
});

test("Phase-5 1.1 + 1.6: embedded unstarted case writes nothing, hides Agents tab (?dev=1 overrides), and resets persona on fresh episode", async t => {
  const seenUrls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const url = new URL(path, window.location);
    seenUrls.push(`${init?.method ?? "GET"} ${url.pathname}`);
    const body = init?.body && JSON.parse(init.body);
    if (url.pathname === "/v1/dev/login") return Response.json({ token: body.participant_id });
    return Response.json({});
  });

  const personaLabel = (v) => v.find(n => n.getAttribute("class") === "persona-pill-label")?.text.trim();
  const personaSelect = (v) => v.find(n => n.tagName === "SELECT" && n.getAttribute("aria-label") === "Clinical persona");

  // 1. Fresh unstarted Case A episode: single clean patient list (no duplicate UnstartedCase banner),
  // zero thread fetches/writes, Agents tab hidden, persona = Dr. Rostova.
  storage.clear();
  globalThis.location = window.location = new URL("http://127.0.0.1:3100/?embed=1&unstarted=a&episode=101");
  const view1 = mount(createElement(App));
  try {
    await flush();
    assert.equal(view1.byTestId("unstarted-case"), undefined);
    for (const spec of Object.values(CASE_BY_ID)) {
      const card = view1.byTestId("inbox-row-" + spec.id);
      assert.match(card.text, /In review/);
      assert.equal([...card.descendants()].some(n => n.getAttribute("class")?.includes("category")), false);
      assert.doesNotMatch(card.text, /Pending radiology read|Cat [123]/);
      assert.equal(card.text.includes(spec.summary), false);
    }
    assert.equal(seenUrls.some(u => u.includes("/v1/threads") || u.includes("/v1/human/actions")), false);
    const navLabels1 = view1.all(n => n.tagName === "A" && n.getAttribute("href")).map(n => n.text.trim());
    assert.equal(navLabels1.includes("Agents"), false);
    assert.equal(personaLabel(view1), "Dr. Rostova ▾");

    // 2. Switch persona mid-case to Taylor Brooks -> preserved when navigating to Navigator in same case.
    flushSync(() => Simulate.change(personaSelect(view1), { target: { value: "demo-navigator" } }));
    assert.equal(storage.get("daylight.persona"), "demo-navigator");
    assert.equal(personaLabel(view1), "Care Nav ▾");
  } finally {
    view1.unmount();
  }

  globalThis.location = window.location = new URL("http://127.0.0.1:3100/?embed=1&view=navigator");
  const navView = mount(createElement(App));
  try {
    await flush();
    assert.equal(personaLabel(navView), "Care Nav ▾");
  } finally {
    navView.unmount();
  }

  // 3. Fresh episode nonce (e.g. /stage reload or Reset) auto-defaults back to Dr. Elena Rostova.
  globalThis.location = window.location = new URL("http://127.0.0.1:3100/?embed=1&unstarted=a&episode=102&dev=1");
  const view2 = mount(createElement(App));
  try {
    await flush();
    assert.equal(personaLabel(view2), "Dr. Rostova ▾");
    const navLabels2 = view2.all(n => n.tagName === "A" && n.getAttribute("href")).map(n => n.text.trim());
    assert.equal(navLabels2.includes("Agents"), true, "Expected ?dev=1 to reveal Agents tab");
  } finally {
    view2.unmount();
  }
});

test("active Cat 2 ranks below Cat 1 and above a newer non-urgent open gate", () => {
  const rows = indexSessions([
    thread("a", { category: 2, updated_at: "2026-11-01T00:00:00Z" }),
    thread("b", { category: 1 }),
    thread("c", { category: 3, open_gates: [{ gate_type: "order_draft" }] }),
    thread("d", { category: 3 }),
  ]).sessions;
  assert.deepEqual(rows.map(row => row.key), ["b", "a", "c", "d"]);
  assert.deepEqual(rows.slice(0, 2).map(row => row.rank), [0, 1]);
  assert.ok(rows.slice(2).every(row => row.rank > 1));
});

test("chart chat ignores a stale inbox selection, new urgent threads and missing chart IDs", async t => {
  storage.clear();
  const active = thread("c");
  const other = thread("d");
  const { posts, events } = backend(t, [active, other]);
  const event = (type, body, sender) => ({ type, body, sender, thread_id: active.thread_id });
  const agent = { actor_type: "agent", role: "ordering_provider" };
  events.push(event("answer", { text: "Review **comparison**" }, agent));
  for (const code of ["timer_fired", "reminder", "escalated"]) {
    events.push(event("status", { code, note: "Internal timer " + code }, { actor_type: "system", role: "system" }));
  }
  events.forEach((m, i) => { m.message_id ??= "note-" + i; });
  const resolve = t.mock.fn(async row => row.thread);
  const markRead = t.mock.fn();
  const openChart = t.mock.fn();
  const chat = (threads, activeId) => createElement(ClinicianChat, {
    ...indexSessions(threads), activeId, autoExpand: true, token: "provider", personaId: "provider",
    unread: row => row.thread === other, resolve, markRead, openChart,
  });
  const view = mount(chat([active, other]));
  t.after(() => view.unmount());
  const launcher = view.byTestId("clinician-chat-launcher");
  const drawer = view.byTestId("clinician-chat-drawer");
  assert.equal(launcher.text.trim(), "");
  assert.equal(launcher.getAttribute("aria-label"), "Hilum Chat");
  assert.ok([...launcher.descendants()].some(n => n.tagName === "IMG"));
  assert.ok([...launcher.descendants()].some(n => n.getAttribute("class") === "chat-dot"));
  click(launcher);
  click(view.button("LeonardUrgent"));
  assert.match(drawer.text, /Leonard/);

  view.render(chat([active, other], active.thread_id));
  await flush();
  const log = view.find(n => n.getAttribute("role") === "log");
  assert.match(drawer.text, /Corinne/);
  assert.ok([...log.descendants()].some(n => n.tagName === "STRONG" && n.text === "comparison"));
  assert.doesNotMatch(drawer.text, /Leonard|Open full chart|Internal timer|relay|\*\*|Deterministic policy|gpt-6\.2-sol/i);
  assert.equal(view.find(n => n.getAttribute("aria-label") === "Clinical conversations"), undefined);
  click(launcher);
  const arrivals = [thread("b"), active, other];
  view.render(chat(arrivals, active.thread_id));
  await flush();
  assert.equal(launcher.getAttribute("aria-expanded"), "false");
  assert.equal(launcher.getAttribute("data-badge"), null);
  click(launcher);
  assert.doesNotMatch(drawer.text, /Desmond|Leonard/);
  const input = view.find(n => n.getAttribute("aria-label") === "Message care team");
  flushSync(() => Simulate.change(input, { target: { value: "Review comparison." } }));
  flushSync(() => Simulate.submit(input.parentNode));
  await flush();
  assert.deepEqual(resolve.mock.calls.map(c => c.arguments[0].thread.thread_id), [active.thread_id]);
  assert.deepEqual(posts.map(p => [p.path, p.body.thread_id]), [["/v1/human/actions", active.thread_id]]);
  assert.equal(markRead.mock.calls.at(-1).arguments[0].thread_id, active.thread_id);

  const reads = markRead.mock.callCount();
  view.render(chat(arrivals, "missing-thread"));
  assert.match(view.byTestId("chat-no-thread").text, /No active radiology thread/);
  assert.doesNotMatch(drawer.text, /Desmond|Corinne|Leonard|Open full chart/);
  assert.deepEqual([...drawer.descendants()].filter(n => ["FORM", "INPUT", "BUTTON"].includes(n.tagName)), []);
  click(launcher);
  click(launcher);
  await flush();
  assert.equal(resolve.mock.callCount(), 1);
  assert.equal(markRead.mock.callCount(), reads);
  assert.equal(openChart.mock.callCount(), 0);
  assert.equal(posts.length, 1);
});

test("deep-linked chart hides patient selection and fills quick asks only on Assistant", async t => {
  const { posts } = backend(t, [thread("b"), thread("c")]);
  const view = await render(t, "?thread_id=thread-c");
  const launcher = view.byTestId("clinician-chat-launcher");
  assert.equal(launcher.getAttribute("aria-expanded"), "false");
  click(launcher);
  const drawer = view.byTestId("clinician-chat-drawer");
  assert.match(drawer.text, /Corinne/);
  assert.doesNotMatch(drawer.text, /Desmond|Open full chart/);
  assert.equal(view.find(n => n.getAttribute("aria-label") === "Clinical conversations"), undefined);
  click(launcher);


  const prompts = [
    ["Medication", "Why is metformin on hold?"],
    ["Labs", "What is her latest eGFR?"],
    ["Imaging", "Which CT series shows the right adrenal nodule?"],
  ];
  for (const [label] of prompts) assert.equal(view.find(n => n.tagName === "BUTTON" && n.text === label), undefined);
  click(view.button("Assistant"));
  const input = view.find(n => n.getAttribute("aria-label") === "Custom clinical question");
  const before = posts.length;
  for (const [label, question] of prompts) {
    click(view.button(label));
    await flush();
    assert.equal(input.value, question);
    assert.equal(posts.length, before);
  }
  const ask = view.button("Ask");
  assert.equal(ask.disabled, false);
  assert.equal(ask.getAttribute("type") ?? "submit", "submit");
  click(ask);
  // The synthetic DOM does not perform the native submit-button default action.
  flushSync(() => Simulate.submit(ask.parentNode));
  await flush();
  assert.deepEqual(posts.slice(before).map(p => [p.path, p.body.question]), [
    ["/pr/v1/threads/thread-c/ask", prompts[2][1]],
  ]);
  assert.ok(view.find(n => n.tagName === "STRONG" && n.text === "comparison"));
  assert.doesNotMatch(view.container.text, /\*\*/);
});

test("Alert omits the check-in link even for an enrolled patient", async t => {
  backend(t, [thread("a", { participants: [{ role: "patient", actor_type: "human", participant_id: "demo-patient" }] })]);
  const view = await render(t, "?thread_id=thread-a");
  assert.equal(view.button("Alert").getAttribute("aria-selected"), "true");
  assert.doesNotMatch(view.container.text, /Patient QR & check-in link/i);
});

function testSigner(kid) {
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const header = Buffer.from(canonicalizeJcs({ alg: "EdDSA", kid })).toString("base64url");
  return {
    jwk: { ...publicKey.export({ format: "jwk" }), kid },
    envelope(message) {
      const payload = Buffer.from(canonicalizeJcs(message)).toString("base64url");
      const signature = sign(null, Buffer.from(header + "." + payload), privateKey).toString("base64url");
      return { ...message, signature: { alg: "EdDSA", kid, jws: header + ".." + signature } };
    },
  };
}

test("feed signing retains the EHR receipt; verified revisions refresh the chart and appear on both tabs", async t => {
  const row = thread("c");
  const id = row.thread_id;
  const key = "adrenal_mri_or_ct_followup";
  const clinician = { participant_id: "demo-provider", actor_type: "human", role: "ordering_provider" };
  const agent = { ...clinician, participant_id: "demo-provider-agent", actor_type: "agent" };
  const author = testSigner("synthetic-order-agent");
  const approver = testSigner("synthetic-order-clinician");
  const message = (message_id, type, sender, body) => ({ message_id, thread_id: id, type, sender, body });
  async function revision(number) {
    const ref = "ServiceRequest/syn-proposal/_history/" + number;
    const resourceType = ref.split("/")[0];
    const body = { order_key: key, fhir_draft_ref: ref, display: "Synthetic follow-up " + number,
      status: "draft", intent: "proposal", resource_type: resourceType, cautions: [] };
    const gate = { gate_type: "order_draft", target_id: key, subject_hash: await computeSubjectHash(body) };
    const readback = { source: "Synthetic EHR", resource: {
      resourceType, id: "syn-active", meta: { versionId: String(number) },
      status: "active", intent: "order", basedOn: [{ reference: ref }], subject: { reference: row.patient_ref },
    } };
    return {
      gate, ref, readback, display: body.display,
      draft: author.envelope(message("draft-" + number, "order_draft", agent, body)),
      approval: approver.envelope(message("approval-" + number, "approval", clinician,
        { ...gate, decision: "approved", fhir_version_ref: ref })),
    };
  }
  const first = await revision(1);
  const second = await revision(2);
  const kind = "provider_sign_recommended_order";
  const events = [
    message("finding", "finding", { role: "radiologist", actor_type: "human" }, { summary: "Review **comparison**." }),
    message("ack", "status", clinician, { code: "acknowledged", target_message_id: "finding" }),
    first.draft,
    message("recommend", "proposal", agent, { proposal_type: kind, summary: "Review proposal",
      details: { ...first.gate, prompt_kind: kind, option_a: "Sign Order", order_key_a: key,
        recommended_order_key: key, fhir_draft_ref: first.ref } }),
  ];
  row.open_gates = [first.gate];
  const ackReceipt = approver.envelope({
    ack_id: "ack",
    thread_id: id,
    category: row.category,
    actor_display: personas[0].name,
    actor_role: personas[0].role,
    actor_credential: personas[0].credential,
    acknowledged_at: "2026-11-17T12:00:00Z",
    message_id: "ack",
  });
  const actions = [], statuses = [], sockets = [];
  let chartReads = 0, ehr;
  t.mock.method(globalThis, "WebSocket", class {
    constructor() { sockets.push(this); }
    close() {}
  });
  const notify = () => sockets.forEach(ws => ws.onmessage({ data: JSON.stringify({ type: "message" }) }));
  t.mock.method(globalThis, "fetch", async (path, init) => {
    if (init.method === "POST") {
      actions.push({ path, body: JSON.parse(init.body) });
      return Response.json({ ehr_readback: first.readback, fhir_version_ref: "ServiceRequest/syn-active/_history/1" });
    }
    if (path === "/v1/jwks") return Response.json({ keys: [approver.jwk] });
    if (path === "/v1/directory/agents") return Response.json({ agents: [{ public_jwk: author.jwk }] });
    if (path === "/v1/threads/" + id) return Response.json(row);
    if (path === "/v1/threads/" + id + "/messages") return Response.json(events);
    if (path === "/ext/openpacs/v1/threads/" + id + "/acknowledgment-identity/ack") return Response.json(ackReceipt);
    if (path === "/pr/v1/threads/" + id + "/context") {
      chartReads++;
      return Response.json({ ehr_readback: ehr });
    }
    return Response.json({});
  });
  const shared = { token: "signed-order-test" };
  const view = mount(createElement("div", null,
    createElement(AgentWire, { ...shared, threadId: id, display: "inline", mode: "between",
      onStats() {}, onStatus: text => statuses.push(text) }),
    createElement(CaseView, { ...shared, id, persona: personas[0], onProvenance() {} }),
  ));
  t.after(() => view.unmount());
  const wire = view.byTestId("stage-wire");
  const receipt = node => [...node.descendants()].find(n => n.getAttribute("data-testid") === "order-signed");
  const wireSign = () => [...wire.descendants()].find(n => n.tagName === "BUTTON" && n.text === "Sign order");
  await t.waitFor(() => assert.equal(wireSign()?.disabled, false));
  assert.equal(receipt(view.container), undefined);
  click(wireSign());
  await t.waitFor(() => assert.equal(statuses.length, 1));
  assert.deepEqual(actions, [{ path: "/v1/human/actions", body: {
    ...first.gate, action: "approve", thread_id: id, body: { fhir_version_ref: first.ref },
    idempotency_key: "sign:" + first.gate.subject_hash,
  } }]);
  assert.doesNotMatch(statuses[0], /Order Signed/i);
  assert.equal(receipt(view.container), undefined, "The activation response alone cannot mark the order signed");

  async function checkPanels(rev) {
    for (const tab of ["Alert", "Action"]) {
      click(view.button(tab));
      const panel = view.find(n => n.getAttribute("id") === "case-panel-" + tab.toLowerCase());
      assert.equal(panel.hasAttribute("hidden"), false);
      await t.waitFor(() => {
        const signed = receipt(panel);
        assert.ok(signed);
        assert.deepEqual([...signed.descendants()].filter(n => n.getAttribute("data-order-key") === key).map(n =>
          [...n.descendants()].find(child => child.tagName === "STRONG")?.text), [rev.display]);
        assert.match(signed.text, /Order Signed/);
        assert.match(signed.text, /EHR order active/);
      });
    }
  }

  // A closed gate and a matching body with the wrong signature cannot label any card signed.
  const readsBeforeGateClosed = chartReads;
  row.open_gates = [];
  events.push({ ...first.approval, signature: first.draft.signature });
  notify();
  await t.waitFor(() => assert.ok(chartReads > readsBeforeGateClosed));
  assert.doesNotMatch(view.container.text, /Order Signed|Signed order/i);

  events[events.length - 1] = first.approval;
  ehr = first.readback;
  notify();
  await checkPanels(first);
  // The feed has no chart context. Its active status must come from the retained POST response.
  await t.waitFor(() => assert.match(receipt(wire)?.text ?? "", /Order SignedSynthetic follow-up 1EHR order active/));
  const alert = view.find(n => n.getAttribute("id") === "case-panel-alert");
  assert.ok([...alert.descendants()].some(n => n.tagName === "STRONG" && n.text === "comparison"));
  assert.doesNotMatch(alert.text, /\*\*/);
  const firstReads = chartReads;

  // A second approval changes the signed revision while the category, gate count and order key stay fixed.
  events.push(second.draft, second.approval);
  ehr = second.readback;
  notify();
  await checkPanels(second);
  assert.ok(chartReads > firstReads);
  assert.equal(actions.length, 1);
});

test("Phase-7 3A+3B: embedded dispatch stays on Inbox with Maribel Urgent at top, renders structured Modality/Finding on click, and honors focus=assistant", async t => {
  // Real Relay wire omits finding_ack from public open_gates; unacknowledged Cat 2 arrives as state=DELIVERED, open_gates=[].
  const maribel = thread("a", { state: "DELIVERED", open_gates: [] });
  const ackedMaribel = indexSessions([thread("a", { state: "ACKNOWLEDGED", open_gates: [] })]).sessions[0];
  assert.equal(ackedMaribel.status, "Active");
  assert.equal(ackedMaribel.rank, 1);
  const events = [{
    message_id: "finding-thread-a",
    thread_id: maribel.thread_id,
    type: "finding",
    sender: { role: "radiologist", actor_type: "human" },
    body: {
      summary: "Acute occlusive DVT in the **right common femoral vein**.",
      study_description: "US Lower Extremity Venous Duplex",
      modality: "US",
    },
  }];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const url = new URL(path, window.location);
    const body = init?.body && JSON.parse(init.body);
    if (url.pathname === "/v1/dev/login") return Response.json({ token: body.participant_id });
    // Simulate /v1/threads not yet listing the newly dispatched thread; load() must merge /v1/threads/<requested>.
    if (url.pathname === "/v1/threads") return Response.json({ threads: [] });
    if (url.pathname === "/v1/threads/" + maribel.thread_id) return Response.json(maribel);
    if (url.pathname === "/v1/threads/" + maribel.thread_id + "/messages") return Response.json(events);
    if (url.pathname === "/pr/v1/inbox") return Response.json({ threads: [] });
    return Response.json({});
  });

  // 1. Inside /stage on dispatch (?thread_id=...&embed=1): stays on Clinical Inbox with Maribel Urgent at index 0.
  storage.clear();
  globalThis.location = window.location = new URL("http://127.0.0.1:3100/?thread_id=" + maribel.thread_id + "&embed=1");
  const view = mount(createElement(App));
  try {
    await flush();
    assert.equal(view.find(n => n.getAttribute("class") === "patient-header"), undefined, "embed=1 must not auto-open detail");
    assert.match(view.byTestId("page-shell").getAttribute("class"), /\bembedded\b/);
    assert.ok(view.byTestId("badge-synthetic"));
    const rows = view.all(n => n.getAttribute("data-testid")?.startsWith("inbox-row-"));
    assert.deepEqual(rows.map(n => n.getAttribute("data-testid")), ["a", "b", "c", "d"].map(id => "inbox-row-" + id));
    assert.match(rows[0].getAttribute("class"), /\burgent\b/);
    assert.match(rows[0].text, /Maribel.*Urgent/);
    assert.ok([...rows[0].descendants()].some(n => n.getAttribute("class") === "category cat2" && n.text.trim() === "Cat 2"));
    assert.doesNotMatch(rows[1].getAttribute("class"), /\burgent\b/);
    assert.match(rows[1].text, /Desmond.*In review/);
    assert.equal([...rows[1].descendants()].some(n => n.getAttribute("class")?.includes("category")), false);

    // 2. Clicking Maribel's row opens CaseView with structured Modality and Finding rows.
    click(rows[0]);
    await flush();
    assert.ok(view.find(n => n.getAttribute("class") === "patient-header"));
    const findingCard = view.find(n => n.getAttribute("class")?.includes("finding-card"));
    assert.ok(findingCard);
    assert.match(findingCard.text, /Urgent imaging finding/);
    const dts = [...findingCard.descendants()].filter(n => n.tagName === "DT").map(n => n.text.trim());
    const dds = [...findingCard.descendants()].filter(n => n.tagName === "DD").map(n => n.text.trim());
    assert.deepEqual(dts, ["Modality", "Finding"]);
    assert.equal(dds[0], "US Lower Extremity Venous Duplex");
    assert.match(dds[1], /Acute occlusive DVT in the right common femoral vein\./);
  } finally {
    view.unmount();
  }

  // 3. Explicit ClinicianChat "Open full chart" (?thread_id=...&focus=assistant&embed=1) opens CaseView cleanly.
  storage.clear();
  globalThis.location = window.location = new URL("http://127.0.0.1:3100/?thread_id=" + maribel.thread_id + "&focus=assistant&embed=1");
  const chartView = mount(createElement(App));
  try {
    await flush();
    assert.ok(chartView.find(n => n.getAttribute("class") === "patient-header"));
  } finally {
    chartView.unmount();
  }

  // 4. Once ACKNOWLEDGED with open_gates: [], Cat 2 Maribel drops cleanly from "Urgent" (.urgent) to "Active" (no .urgent).
  maribel.state = "ACKNOWLEDGED";
  const ackView = await render(t, "?thread_id=" + maribel.thread_id + "&embed=1");
  const ackRow = ackView.byTestId("inbox-row-a");
  assert.match(ackRow.text, /Maribel.*Active/);
  assert.doesNotMatch(ackRow.getAttribute("class"), /\burgent\b/);
});

test("Phase-7 3A: requested stage thread_id pins its case lead above stale Cat 1 episodes of the same patient without outranking active Cat 1 on another case", async t => {
  const staleCat1 = thread("a", {
    thread_id: "tid-stale-cat1",
    category: 1,
    open_gates: [{ gate_type: "safety_net_ack", category: 1, target_id: "safety-1" }],
    updated_at: "2026-12-01T09:00:00Z",
  });
  const freshCat2 = thread("a", {
    thread_id: "tid-fresh-cat2",
    category: 2,
    state: "DELIVERED",
    open_gates: [],
    updated_at: "2026-12-01T12:00:00Z",
  });
  const activeCaseB = thread("b", {
    thread_id: "tid-case-b-cat1",
    category: 1,
    state: "DELIVERED",
    open_gates: [],
    updated_at: "2026-12-01T11:00:00Z",
  });
  // Direct unit check on indexSessions: pinned tid-fresh-cat2 leads Case A as Urgent (even with open_gates=[]),
  // tid-stale-cat1 moves to earlier, while active Cat 1 Case B still ranks above Cat 2 Case A globally.
  const indexed = indexSessions([staleCat1, freshCat2, activeCaseB], undefined, freshCat2.thread_id);
  assert.deepEqual(indexed.sessions.map(s => s.key), ["b", "a", "c", "d"]);
  assert.equal(indexed.sessions[1].thread.thread_id, freshCat2.thread_id);
  assert.equal(indexed.sessions[1].status, "Urgent");
  assert.deepEqual(indexed.earlier.map(s => s.thread.thread_id), [staleCat1.thread_id]);

  // End-to-end App check: ?thread_id=tid-fresh-cat2&embed=1 keeps Case B at index 0, Case A at index 1,
  // moves tid-stale-cat1 into Earlier episodes, and clicking inbox-row-a opens tid-fresh-cat2.
  const fetchedThreads = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const url = new URL(path, window.location);
    const body = init?.body && JSON.parse(init.body);
    if (url.pathname === "/v1/dev/login") return Response.json({ token: body.participant_id });
    if (url.pathname === "/v1/threads") return Response.json({ threads: [staleCat1, freshCat2, activeCaseB] });
    if (url.pathname === "/v1/threads/" + freshCat2.thread_id) {
      fetchedThreads.push(freshCat2.thread_id);
      return Response.json(freshCat2);
    }
    if (url.pathname === "/v1/threads/" + freshCat2.thread_id + "/messages") {
      return Response.json([{
        message_id: "finding-fresh",
        thread_id: freshCat2.thread_id,
        type: "finding",
        sender: { role: "radiologist", actor_type: "human" },
        body: { summary: "Fresh Case A DVT finding" },
      }]);
    }
    if (url.pathname === "/pr/v1/inbox") return Response.json({ threads: [] });
    return Response.json({});
  });

  const view = await render(t, "?thread_id=" + freshCat2.thread_id + "&embed=1");
  const primaryList = view.find(n => n.getAttribute("aria-label") === "Active clinical messages");
  const rows = [...primaryList.descendants()].filter(n => n.getAttribute("data-testid")?.startsWith("inbox-row-"));
  assert.deepEqual(rows.map(n => n.getAttribute("data-testid")), ["inbox-row-b", "inbox-row-a", "inbox-row-c", "inbox-row-d"]);
  assert.ok(view.byTestId("inbox-row-" + staleCat1.thread_id), "stale Cat 1 Case A thread must move to Earlier episodes");

  click(rows[1]);
  await flush();
  assert.ok(view.find(n => n.getAttribute("class") === "patient-header"));
  assert.ok(fetchedThreads.includes(freshCat2.thread_id));
  assert.match(view.container.text, /Fresh Case A DVT finding/);
});

test("expired Category 1 threads stay Urgent in inbox when sole episode, while newer open episodes still lead", () => {
  const expiredCat1 = thread("b", { thread_id: "exp-cat1", category: 1, state: "EXPIRED", open_gates: [] });
  const expiredSafetyNet = thread("a", {
    thread_id: "exp-sn",
    category: 2,
    state: "EXPIRED",
    open_gates: [{ gate_type: "safety_net_ack", target_id: "sn-1", category: 1 }],
  });
  const createdCat1 = thread("d", { thread_id: "created-cat1", category: 1, state: "CREATED", open_gates: [] });
  const expiredCat2 = thread("c", { thread_id: "exp-cat2", category: 2, state: "EXPIRED", open_gates: [] });
  const closedCat1 = thread("b", { thread_id: "closed-cat1", category: 1, state: "CLOSED", open_gates: [] });

  assert.equal(isCat1Thread(expiredCat1), true);
  assert.equal(isTerminalClosed(expiredCat1), false);
  assert.equal(isCat1Thread(expiredSafetyNet), true);
  assert.equal(isTerminalClosed(expiredSafetyNet), false);
  assert.equal(isCat1Thread(expiredCat2), false);
  assert.equal(isTerminalClosed(expiredCat2), true);
  assert.equal(isTerminalClosed(closedCat1), true);

  const sole = indexSessions([expiredCat1, expiredSafetyNet, createdCat1, expiredCat2]);
  const byKey = Object.fromEntries(sole.sessions.map((s) => [s.key, s]));
  assert.equal(byKey.b.status, "Urgent");
  assert.equal(byKey.b.rank, 0);
  assert.equal(byKey.a.status, "Urgent");
  assert.equal(byKey.a.rank, 0);
  assert.equal(byKey.d.status, "Urgent");
  assert.equal(byKey.d.rank, 0);
  assert.equal(byKey.c.status, "Expired");
  assert.equal(byKey.c.rank, 5);

  // When a newer active non-expired Cat 1 episode exists for the same accession, it still leads
  // and the older EXPIRED Cat 1 episode collapses into earlier.
  const activeCat1 = thread("b", {
    thread_id: "active-cat1",
    category: 1,
    state: "DELIVERED",
    updated_at: "2026-12-01T11:00:00Z",
  });
  const dual = indexSessions([expiredCat1, activeCat1]);
  const leadB = dual.sessions.find((s) => s.key === "b");
  assert.equal(leadB.thread.thread_id, "active-cat1");
  assert.deepEqual(dual.earlier.map((s) => s.thread.thread_id), ["exp-cat1"]);
});
