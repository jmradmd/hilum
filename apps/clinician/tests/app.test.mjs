import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { flushSync } from "react-dom";
import { Simulate } from "react-dom/test-utils";
import { registerAppHooks } from "./app-hooks.mjs";
import { mount, flush } from "./dom.mjs";

const hooks = registerAppHooks();
const { default: App } = await import("../src/App.tsx");
const { CASE_BY_ID } = await import("../src/cases.ts");
const { indexSessions, caseResolver } = await import("../src/inbox.ts");
const { personas } = await import("../src/api.ts");
hooks.deregister();

window.parent = window;
window.setTimeout = setTimeout;
window.clearTimeout = clearTimeout;
const storage = new Map();
globalThis.sessionStorage = { getItem: key => storage.get(key) ?? null, setItem: (key, value) => storage.set(key, value) };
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
    if (body) posts.push({ path: url.pathname, body });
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
    if (path === "/pr/v1/inbox") return Response.json({ threads: [] });
    return Response.json({});
  });
  return { posts, threads };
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
  assert.deepEqual(rows.map(n => n.getAttribute("data-testid")), ["b", "c", "a", "d"].map(id => "inbox-row-" + id));
  for (const [index, pattern] of [/Desmond.*Urgent/, /Corinne.*1 click needed/, /Maribel.*Active/, /Leonard.*Draft/].entries())
    assert.match(rows[index].text, pattern);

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

for (const search of ["", "?thread_id=thread-b", "?embed=1"]) {
  test("urgent chat selection, posting, chart focus and unique controls on /" + search, async t => {
    const { posts } = backend(t, [thread("b")]);
    const view = await render(t, search);
    const launcher = view.byTestId("clinician-chat-launcher");
    const drawer = view.byTestId("clinician-chat-drawer");
    assert.equal(drawer.getAttribute("role"), "region");
    assert.equal(drawer.getAttribute("aria-label"), "Hilum clinical chat");
    assert.match(launcher.getAttribute("class"), /is-urgent/);
    assert.equal(launcher.getAttribute("aria-expanded"), search ? "false" : "true");
    if (search) click(launcher);
    assert.equal(view.button("DesmondUrgent").getAttribute("aria-pressed"), "true");
    click(view.button("LeonardDraft"));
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
}
