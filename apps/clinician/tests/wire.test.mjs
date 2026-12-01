import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { flushSync } from "react-dom";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { Simulate } from "react-dom/test-utils";
import { registerAppHooks } from "./app-hooks.mjs";

globalThis.location = window.location;
window.matchMedia ??= () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
window.addEventListener ??= () => {};
window.removeEventListener ??= () => {};
window.setTimeout ??= setTimeout;
window.clearTimeout ??= clearTimeout;
window.setInterval ??= setInterval;
window.clearInterval ??= clearInterval;

const hooks = registerAppHooks({ "./sync": import.meta.resolve("./wire-feed.mjs") });
const { Snapshot } = await import("./wire-feed.mjs");
const { computeSubjectHash } = await import("../../shared/index.ts");
const { AgentWire } = await import("../src/AgentWire.tsx");
const { chooseOption } = await import("../src/OptionCards.tsx");
const { ReadbackCard } = await import("../src/ReadbackCard.tsx");
const { StageView, stageThreadParticipants, trustedLocalOrigin } = await import("../src/StageView.tsx");
const { REFERRER_OUTCOMES, TimeWarpBar } = await import("../src/TimeWarpBar.tsx");
const { engineLabel, engineOf, laneOf, loadTraces, optionsOf } = await import("../src/wire.ts");
hooks.deregister();

const threadId = "synthetic-wire-thread";
const sender = (role, actor_type = "agent") => ({ role, actor_type, participant_id: `synthetic-${role}` });
const address = (role) => ({ label: `to:${role}`, fhir_refs: [] });

for (const [lane, left, right] of [
  ["rad-tech", "radiologist", "technologist"],
  ["rad-provider", "radiologist", "ordering_provider"],
  ["rad-provider", "radiologist", "covering_provider"],
  ["provider-scheduler", "ordering_provider", "scheduler"],
  ["provider-scheduler", "covering_provider", "care_navigator"],
  ["clinician-patient", "ordering_provider", "patient"],
  ["clinician-patient", "radiologist", "patient_gateway"],
]) {
  test(`${left} and ${right} use ${lane} in both directions, by address or by reply`, () => {
    for (const [from, to] of [[left, right], [right, left]]) {
      const message = { type: "question", sender: sender(from), body: { text: "Confirm?" } };
      const addressed = { ...message, body: { ...message.body, context_items: [address(to)] } };
      assert.equal(laneOf(addressed, new Map()), lane);
      const parent = { message_id: "original", sender: sender(to) };
      const reply = { ...message, in_reply_to: parent.message_id };
      assert.equal(laneOf(reply, new Map([[parent.message_id, parent]])), lane);
    }
  });
}

test("the first address outranks the reply parent; an orphan does not invent a lane", () => {
  const parent = { message_id: "parent", sender: sender("ordering_provider") };
  const parents = new Map([[parent.message_id, parent]]);
  const reply = { type: "question", sender: sender("radiologist"), in_reply_to: parent.message_id };
  const body = { text: "Confirm?", context_items: [address("technologist"), address("patient")] };
  assert.equal(laneOf({ ...reply, body }, parents), "rad-tech");
  const unaddressed = { ...reply, body: { text: "Confirm?" } };
  assert.equal(laneOf(unaddressed, parents), "rad-provider");
  assert.equal(laneOf(unaddressed, new Map()), undefined);
});

function proposal(id, to = "radiologist") {
  return {
    message_id: id,
    thread_id: threadId,
    type: "proposal",
    sender: sender("technologist"),
    body: {
      proposal_type: "coordination",
      summary: `Review ${id}`,
      context_items: [address(to)],
      details: { option_a: `Confirm ${id}`, option_b: `Review ${id} with team`, recommended: "a" },
    },
  };
}

test("choosing an OptionCard posts only the human's chosen label in the answer body", async (t) => {
  const card = proposal("timing");
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({
      path, method: init.method, authorization: new Headers(init.headers).get("Authorization"),
      action: JSON.parse(init.body),
    });
    return Response.json({ message_id: "answer" });
  });
  await chooseOption({
    threadId, proposal: card, option: optionsOf(card)[1],
    answerToken: "synthetic-human", providerToken: "synthetic-provider",
  });
  assert.deepEqual(calls, [{
    path: "/v1/human/actions",
    method: "POST",
    authorization: "Bearer synthetic-human",
    action: {
      thread_id: threadId, action: "post", type: "answer",
      in_reply_to: card.message_id, visibility: { scope: "clinical_only" },
      body: { text: "Review timing with team" },
      idempotency_key: `wire-answer:${card.message_id}`,
    },
  }]);
});

function renderFeed(category, messages, mode = "reading") {
  const snapshot = {
    thread: { thread_id: threadId, category, open_gates: [] },
    messages, verified: {}, traces: new Map(), orderHashes: {},
  };
  const wire = createElement(AgentWire, { threadId, mode, token: "synthetic", display: "inline", casesRead: 3, exchanges: 4 });
  return renderToStaticMarkup(createElement(Snapshot.Provider, { value: snapshot }, wire));
}

for (const category of [2, 3]) {
  test(`Cat ${category} counts only open radiology choices and releases them Between Studies`, () => {
    const positioning = proposal("positioning");
    const scanner = proposal("scanner");
    const scheduling = proposal("scheduling", "ordering_provider");
    const events = [positioning, scheduling, scanner];
    assert.match(renderFeed(category, [positioning]), /1 radiology choice held/);

    const reading = renderFeed(category, events);
    assert.match(reading, /2 radiology choices held/);
    assert.doesNotMatch(reading, /Confirm positioning|Confirm scanner|between-studies-reveal|role="alert"/);
    assert.match(reading, /Confirm scheduling/);

    const between = renderFeed(category, events, "between");
    assert.doesNotMatch(between, /choices? held|role="alert"/);
    const [reveal, timeline] = between.split("<ol ");
    assert.match(reveal, /data-testid="between-studies-reveal"/);
    assert.match(reveal, /2 clicks needed/);
    assert.match(reveal, /Confirm positioning/);
    assert.match(reveal, /Confirm scanner/);
    assert.doesNotMatch(reveal, /Confirm scheduling/);
    assert.doesNotMatch(timeline, /Confirm positioning|Confirm scanner/);
    assert.match(timeline, /Confirm scheduling/);

    const answer = {
      type: "answer", message_id: "human-answer", sender: sender("radiologist", "human"),
      in_reply_to: positioning.message_id, body: { text: "Confirm positioning" },
    };
    assert.match(renderFeed(category, [...events, answer]), /1 radiology choice held/);
  });
}

test("Cat 1 findings and safety nets alert immediately without releasing unrelated choices", () => {
  const pending = proposal("scanner");
  const finding = {
    type: "finding", message_id: "finding", sender: sender("radiologist"),
    body: { category: 1, summary: "Critical finding" },
  };
  const safetyNet = {
    type: "safety_net", message_id: "safety", sender: sender("patient_gateway", "system"),
    body: { escalated_to_category: 1 },
  };
  for (const [event, expected] of [[finding, "Critical finding"], [safetyNet, "Safety net"]]) {
    const html = renderFeed(2, [pending, event]);
    const alert = html.match(/role="alert">([^]*?)<\/div>/)?.[1];
    assert.ok(alert?.includes(expected), `Expected immediate alert for ${event.type}`);
    assert.match(html, /1 radiology choice held/);
    assert.doesNotMatch(html, /Confirm scanner|between-studies-reveal/);
  }

  const criticalThread = renderFeed(1, [pending, finding]);
  assert.match(criticalThread, /role="alert"/);
  assert.match(criticalThread, /Confirm scanner/);
  assert.doesNotMatch(criticalThread, /choices? held|between-studies-reveal/);
});

// Minimal synthetic DOM host so React hooks, effects, clicks and form submits run in-process.
class DomElement extends EventTarget {
  nodeType = 1;
  children = [];
  attributes = new Map();
  textContent = "";
  style = {};
  value = "";
  disabled = false;
  scrollHeight = 0;
  scrollTop = 0;

  constructor(doc, tag) {
    super();
    this.ownerDocument = doc;
    this.nodeName = this.tagName = tag.toUpperCase();
  }
  get text() {
    if (this.children.length === 0) return this.textContent;
    return this.children.map((c) => (c.nodeType === 3 ? c.nodeValue : c.text)).join("");
  }
  appendChild(child) {
    this.insertBefore(child, null);
  }
  insertBefore(child, sibling) {
    child.parentNode?.removeChild(child);
    const idx = sibling === null ? this.children.length : this.children.indexOf(sibling);
    assert.notEqual(idx, -1);
    this.children.splice(idx, 0, child);
    child.parentNode = this;
  }
  removeChild(child) {
    const idx = this.children.indexOf(child);
    assert.notEqual(idx, -1);
    this.children.splice(idx, 1);
    child.parentNode = null;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    if (name === "disabled") this.disabled = true;
    if (name === "value") this.value = String(value);
  }
  removeAttribute(name) {
    this.attributes.delete(name);
    if (name === "disabled") this.disabled = false;
  }
  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }
  hasAttribute(name) {
    return this.attributes.has(name);
  }
  *descendants() {
    for (const child of this.children) {
      if (child instanceof DomElement) {
        yield child;
        yield* child.descendants();
      }
    }
  }
}

function mount(element) {
  const prevDoc = globalThis.document;
  const prevHtmlEl = globalThis.HTMLElement;
  const prevIframe = window.HTMLIFrameElement;
  window.HTMLIFrameElement = class {};
  globalThis.HTMLElement = DomElement;
  const doc = new EventTarget();
  doc.activeElement = null;
  doc.createElement = (tag) => new DomElement(doc, tag);
  doc.createElementNS = (_ns, tag) => new DomElement(doc, tag);
  doc.createTextNode = (nodeValue) => ({ nodeType: 3, nodeValue, parentNode: null });
  globalThis.document = doc;
  const container = doc.createElement("div");
  const root = createRoot(container);
  const render = (next) => flushSync(() => root.render(next));
  render(element);
  return {
    container,
    render,
    all: (pred) => [...container.descendants()].filter(pred),
    find: (pred) => [...container.descendants()].find(pred),
    byTestId: (id) => [...container.descendants()].find((n) => n.getAttribute("data-testid") === id),
    button: (label) => {
      const node =
        [...container.descendants()].find((n) => n.tagName === "BUTTON" && n.text.trim() === label) ??
        [...container.descendants()].find((n) => n.tagName === "BUTTON" && n.text.includes(label));
      assert.ok(node, "Expected button: " + label);
      return node;
    },
    unmount() {
      flushSync(() => root.unmount());
      globalThis.document = prevDoc;
      globalThis.HTMLElement = prevHtmlEl;
      window.HTMLIFrameElement = prevIframe;
    },
  };
}

const flush = () => new Promise((r) => setTimeout(r, 15));

test("wire engineOf and engineLabel enforce positive model families, omit 0ms, and surface replay", () => {
  const agentMsg = { type: "proposal", sender: sender("radiologist", "agent"), body: {} };
  const row = (overrides) => ({
    trace_id: "tr-1",
    message_id: "m-1",
    runtime: "native",
    model: "gpt-6.2-sol",
    tool_name: "grounding_gate",
    duration_ms: 412,
    status: "UNLOCKED",
    ...overrides,
  });

  // 1. "policy" marker -> Deterministic policy (never "policy · 0ms")
  assert.equal(engineLabel(engineOf(agentMsg, [row({ model: "policy", duration_ms: 0 })])), "Deterministic policy");
  // 2. "a2a-chart-qa" tool marker -> Deterministic policy
  assert.equal(
    engineLabel(engineOf(agentMsg, [row({ model: "a2a-chart-qa", duration_ms: 50 })])),
    "Deterministic policy",
  );
  // 3. REFUSED / DENIED rows never earn an LLM label even with a real model family
  assert.equal(
    engineLabel(engineOf(agentMsg, [row({ model: "gpt-6.2-sol", status: "REFUSED", duration_ms: 90 })])),
    "Deterministic policy",
  );
  assert.equal(
    engineLabel(engineOf(agentMsg, [row({ model: "claude-sonnet-4-6", status: "DENIED", duration_ms: 90 })])),
    "Deterministic policy",
  );
  // 4. 0ms omitted on live model
  assert.equal(
    engineLabel(engineOf(agentMsg, [row({ model: "gpt-6.2-sol", duration_ms: 0 })])),
    "gpt-6.2-sol",
  );
  // 5. UNLOCKED grounding_gate model wins over an earlier LLM tool row
  assert.equal(
    engineLabel(
      engineOf(agentMsg, [
        row({ trace_id: "t1", model: "gpt-6.1-terra", tool_name: "read_chart", duration_ms: 100, status: "OK" }),
        row({ trace_id: "t2", model: "gpt-6.2-sol", tool_name: "grounding_gate", duration_ms: 312, status: "UNLOCKED" }),
      ]),
    ),
    "gpt-6.2-sol · 412ms",
  );
  // 6. row.runtime === "replay" adds Replay prefix even if demoMode is "live"
  assert.equal(
    engineLabel(engineOf(agentMsg, [row({ runtime: "replay", model: "gpt-6.2-sol", duration_ms: 7 })]), "live"),
    "Replay · gpt-6.2-sol · 7ms",
  );
});

test("loadTraces dedupes shared Postgres trace_ids across 3 backends and surfaces non-404 navigator errors", async (t) => {
  const sharedRow = {
    trace_id: "shared-pg-trace-1",
    message_id: "msg-42",
    runtime: "native",
    model: "gpt-6.2-sol",
    tool_name: "grounding_gate",
    duration_ms: 412,
    status: "UNLOCKED",
  };
  let navStatus = 200;
  t.mock.method(globalThis, "fetch", async (path) => {
    if (String(path).startsWith("/n/v1/") && navStatus !== 200) {
      return new Response(JSON.stringify({ detail: "err" }), { status: navStatus });
    }
    return Response.json({ traces: [sharedRow] });
  });

  const ctl = new AbortController();
  const deduped = await loadTraces(threadId, "tok", ctl.signal);
  assert.equal(deduped.traceError, undefined);
  assert.equal(deduped.traces.get("msg-42")?.length, 1);
  const agentMsg = { type: "proposal", sender: sender("radiologist", "agent"), body: {} };
  assert.equal(engineLabel(engineOf(agentMsg, deduped.traces.get("msg-42"))), "gpt-6.2-sol · 412ms");

  // 404 on older navigator reads as empty with no error
  navStatus = 404;
  const nav404 = await loadTraces(threadId, "tok", ctl.signal);
  assert.equal(nav404.traceError, undefined);

  // Non-404 (e.g. 503) on navigator is surfaced, never silently swallowed
  navStatus = 503;
  const nav503 = await loadTraces(threadId, "tok", ctl.signal);
  assert.equal(nav503.traceError, "Agent traces unavailable.");
});

test("F-CM1-1: Log a verbal consultation posts radiologist result_communicated without acknowledging or closing", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({
      path,
      auth: new Headers(init.headers).get("Authorization"),
      body: JSON.parse(init.body),
    });
    return Response.json({ message_id: "posted-" + calls.length });
  });
  const docProposal = {
    message_id: "doc-prop-1",
    thread_id: threadId,
    type: "proposal",
    sender: sender("radiologist", "agent"),
    body: {
      proposal_type: "forgotten_doc",
      summary: "No communication documented yet.",
      context_items: [address("radiologist")],
      details: {
        prompt_kind: "forgotten_doc",
        option_a: "Contact the ordering clinician",
        option_b: "Log a verbal consultation",
      },
    },
  };
  const snapshot = {
    thread: { thread_id: threadId, category: 2, state: "DELIVERED", open_gates: [], participants: [] },
    messages: [docProposal],
    verified: {},
    traces: new Map(),
    orderHashes: {},
  };
  const mounted = mount(
    createElement(
      Snapshot.Provider,
      { value: snapshot },
      createElement(AgentWire, {
        threadId,
        caseLabel: "Case B",
        token: "provider-tok",
        tokenFor: async (side) => (side === "rad" ? "rad-tok" : "provider-tok"),
        mode: "between",
        casesRead: 1,
        exchanges: 0,
        display: "inline",
        open: true,
        canDock: true,
        onCollapse: () => {},
        onDock: () => {},
        policy: "ACR",
        onPolicy: () => {},
        onStats: () => {},
        onStatus: () => {},
      }),
    ),
  );
  try {
    flushSync(() => Simulate.click(mounted.button("Log a verbal consultation")));
    await flush();
    assert.equal(calls.length, 2);
    assert.equal(calls[0].auth, "Bearer rad-tok");
    assert.equal(calls[0].body.type, "answer");
    assert.equal(calls[0].body.body.text, "Log a verbal consultation");
    assert.equal(calls[1].path, "/v1/human/actions");
    assert.equal(calls[1].auth, "Bearer rad-tok");
    assert.deepEqual(calls[1].body, {
      thread_id: threadId,
      action: "post",
      type: "status",
      visibility: { scope: "clinical_only" },
      idempotency_key: "verbal-consult:doc-prop-1",
      body: { code: "result_communicated", note: "rad_noted: Verbal consultation logged" },
    });
    assert.equal(
      calls.some((c) => c.body.action === "acknowledge" || c.body.body?.code === "acknowledged" || c.body.type === "close"),
      false,
    );
  } finally {
    mounted.unmount();
  }
});

test("F15: AgentWire reports empty exchangeIds on Cat 1 threads and active breakthroughs, non-empty on Cat 2/3", () => {
  const agentMsg1 = {
    message_id: "ag-1",
    thread_id: threadId,
    type: "question",
    sender: sender("radiologist", "agent"),
    body: { text: "Patient location?", context_items: [address("technologist")] },
  };
  const agentMsg2 = {
    message_id: "ag-2",
    thread_id: threadId,
    type: "answer",
    in_reply_to: "ag-1",
    sender: sender("technologist", "agent"),
    body: { text: "ED CT Bay 2" },
  };
  const safetyNet = {
    message_id: "sn-1",
    thread_id: threadId,
    type: "safety_net",
    sender: sender("patient_gateway", "system"),
    body: { escalated_to_category: 1 },
  };

  function collectStats(category, msgs) {
    const reported = [];
    const snapshot = {
      thread: { thread_id: threadId, category, state: "DELIVERED", open_gates: [], participants: [] },
      messages: msgs,
      verified: {},
      traces: new Map(),
      orderHashes: {},
    };
    const mounted = mount(
      createElement(
        Snapshot.Provider,
        { value: snapshot },
        createElement(AgentWire, {
          threadId,
          caseLabel: "Case B",
          token: "tok",
          tokenFor: async () => "tok",
          mode: "reading",
          casesRead: 1,
          exchanges: 0,
          display: "inline",
          open: true,
          canDock: true,
          onCollapse: () => {},
          onDock: () => {},
          policy: "ACR",
          onPolicy: () => {},
          onStats: (s) => reported.push(s),
          onStatus: () => {},
        }),
      ),
    );
    mounted.unmount();
    return reported.at(-1);
  }

  assert.deepEqual(collectStats(1, [agentMsg1, agentMsg2]).exchangeIds, []);
  assert.deepEqual(collectStats(2, [agentMsg1, agentMsg2, safetyNet]).exchangeIds, []);
  assert.deepEqual(collectStats(2, [agentMsg1, agentMsg2]).exchangeIds, ["ag-1", "ag-2"]);
  assert.deepEqual(collectStats(3, [agentMsg1, agentMsg2]).exchangeIds, ["ag-1", "ag-2"]);
});

test("F16: AgentWire interject note toggles between Provider and Radiologist sender and addressee", async (t) => {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({
      path,
      auth: new Headers(init.headers).get("Authorization"),
      body: JSON.parse(init.body),
    });
    return Response.json({ id: "nm-1", message_id: "msg-" + calls.length });
  });
  const snapshot = {
    thread: { thread_id: threadId, category: 3, state: "DELIVERED", open_gates: [], participants: [] },
    messages: [],
    verified: {},
    traces: new Map(),
    orderHashes: {},
  };
  const mounted = mount(
    createElement(
      Snapshot.Provider,
      { value: snapshot },
      createElement(AgentWire, {
        threadId,
        caseLabel: "Case C",
        token: "provider-tok",
        tokenFor: async (side) => (side === "rad" ? "rad-tok" : "provider-tok"),
        mode: "between",
        casesRead: 1,
        exchanges: 0,
        display: "inline",
        open: true,
        canDock: true,
        onCollapse: () => {},
        onDock: () => {},
        policy: "ACR",
        onPolicy: () => {},
        onStats: () => {},
        onStatus: () => {},
      }),
    ),
  );
  try {
    const providerBtn = mounted.button("Provider");
    const radBtn = mounted.button("Radiologist");
    assert.equal(providerBtn.getAttribute("aria-pressed"), "true");
    assert.equal(radBtn.getAttribute("aria-pressed"), "false");

    const input = mounted.find((n) => n.tagName === "INPUT");
    const form = mounted.find((n) => n.tagName === "FORM");

    // 1. Default Provider note -> provider-tok, to:radiologist, actor_role ordering_provider
    flushSync(() => Simulate.change(input, { target: { value: "Hold contrast due to allergy" } }));
    flushSync(() => Simulate.submit(form));
    await flush();
    assert.equal(calls.length, 2);
    assert.equal(calls[0].auth, "Bearer provider-tok");
    assert.equal(calls[0].body.body.context_items[0].label, "to:radiologist");
    assert.equal(calls[1].path, "/v1/demo/near-misses");
    assert.equal(calls[1].body.actor_role, "ordering_provider");

    // 2. Toggle to Radiologist -> rad-tok, to:ordering_provider, actor_role radiologist
    flushSync(() => Simulate.click(radBtn));
    assert.equal(radBtn.getAttribute("aria-pressed"), "true");
    flushSync(() => Simulate.change(input, { target: { value: "Non-contrast chemical-shift MRI preferred" } }));
    flushSync(() => Simulate.submit(form));
    await flush();
    assert.equal(calls.length, 4);
    assert.equal(calls[2].auth, "Bearer rad-tok");
    assert.equal(calls[2].body.body.context_items[0].label, "to:ordering_provider");
    assert.equal(calls[3].auth, "Bearer rad-tok");
    assert.equal(calls[3].body.actor_role, "radiologist");
  } finally {
    mounted.unmount();
  }
});

test("Seed #1: AgentWire renders verified disclosure gate card and posts subject_hash-bound approval", async (t) => {
  const studyUid = "2.25.339812623941248221255554995207735409444";
  const summary = "Stable known liver lesion compared with outside oncology report; team reviewing next steps.";
  const sourceRefs = ["DiagnosticReport/syn-dr-d-outside-onc"];
  const subjectHash = await computeSubjectHash({
    version: 1,
    study_instance_uid: studyUid,
    text: summary,
    source_refs: sourceRefs,
  });
  const targetId = "disclosure:" + studyUid;
  const gate = { gate_type: "disclosure", target_id: targetId, subject_hash: subjectHash };
  const reqMsg = {
    message_id: "disc-req-1",
    thread_id: threadId,
    type: "approval_request",
    sender: sender("radiologist", "human"),
    body: { gate_type: "disclosure", target_id: targetId, subject_hash: subjectHash, summary },
  };
  const companion = {
    message_id: "disc-q-1",
    thread_id: threadId,
    type: "question",
    sender: sender("radiologist", "human"),
    body: { text: summary, context_items: [{ label: "to:ordering_provider", fhir_refs: sourceRefs }] },
  };

  // Unverified approval_request never renders a disclosure approval card
  const unverifiedHtml = renderToStaticMarkup(
    createElement(
      Snapshot.Provider,
      {
        value: {
          thread: { thread_id: threadId, category: 2, state: "DELIVERED", open_gates: [gate], participants: [] },
          messages: [reqMsg, companion],
          verified: { "disc-req-1": false },
          traces: new Map(),
          orderHashes: {},
        },
      },
      createElement(AgentWire, {
        threadId,
        caseLabel: "Case D",
        token: "provider-tok",
        tokenFor: async () => "provider-tok",
        mode: "between",
        casesRead: 1,
        exchanges: 0,
        display: "inline",
        open: true,
        canDock: true,
        onCollapse: () => {},
        onDock: () => {},
        policy: "ACR",
        onPolicy: () => {},
        onStats: () => {},
        onStatus: () => {},
      }),
    ),
  );
  assert.doesNotMatch(unverifiedHtml, /data-testid="disclosure-gate"/);

  // Verified approval_request renders verbatim summary + digest badge and approves exact hash
  const posted = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    posted.push({ path, body: JSON.parse(init.body) });
    return Response.json({ message_id: "disc-approved-1" });
  });
  const mounted = mount(
    createElement(
      Snapshot.Provider,
      {
        value: {
          thread: { thread_id: threadId, category: 2, state: "DELIVERED", open_gates: [gate], participants: [] },
          messages: [reqMsg, companion],
          verified: { "disc-req-1": true, "disc-q-1": true },
          traces: new Map(),
          orderHashes: {},
        },
      },
      createElement(AgentWire, {
        threadId,
        caseLabel: "Case D",
        token: "provider-tok",
        tokenFor: async () => "provider-tok",
        mode: "between",
        casesRead: 1,
        exchanges: 0,
        display: "inline",
        open: true,
        canDock: true,
        onCollapse: () => {},
        onDock: () => {},
        policy: "ACR",
        onPolicy: () => {},
        onStats: () => {},
        onStatus: () => {},
      }),
    ),
  );
  try {
    const card = mounted.byTestId("disclosure-gate");
    assert.ok(card);
    assert.ok(card.text.includes(summary));
    assert.ok(card.text.includes("Digest " + subjectHash.slice(0, 12)));
    flushSync(() => Simulate.click(mounted.byTestId("approve-disclosure")));
    await flush();
    assert.deepEqual(posted, [
      {
        path: "/v1/human/actions",
        body: {
          action: "approve",
          gate_type: "disclosure",
          target_id: targetId,
          subject_hash: subjectHash,
          thread_id: threadId,
          idempotency_key: `disclosure:${targetId}:${subjectHash.slice(0, 24)}:approve`,
        },
      },
    ]);
  } finally {
    mounted.unmount();
  }
});

test("F7: trustedLocalOrigin allows loopback or page host and rejects foreign or non-http origins", () => {
  assert.equal(trustedLocalOrigin("http://localhost:3000/openpacs"), "http://localhost:3000");
  assert.equal(trustedLocalOrigin("http://127.0.0.1:3000"), "http://127.0.0.1:3000");
  assert.equal(trustedLocalOrigin("http://[::1]:3000"), "http://[::1]:3000");
  assert.equal(trustedLocalOrigin("https://evil.example:3000"), null);
  assert.equal(trustedLocalOrigin("http://localhost.evil.example:3000"), null);
  assert.equal(trustedLocalOrigin("javascript:alert(1)"), null);
});

test("StageView preserves Reading Study across case switch (F13), disables Patient link on clinical-only B/C/D (N1), disables policy on closed Case C (N7), creates Case D as Cat 2 without study_instance_uid, and guards ?viewer= (F7)", async (t) => {
  const prevLoc = globalThis.location;
  const evilLoc = new URL("http://127.0.0.1:3100/stage?viewer=https%3A%2F%2Fevil.example%3A3000");
  globalThis.location = evilLoc;
  window.location = evilLoc;

  const createdThreads = [];
  const postedActions = [];
  let wireState = "DELIVERED";
  let currentThreadId = "case-a-thread";

  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p === "/v1/dev/login") return Response.json({ token: "stage-tok" });
    if (p === "/v1/demo/mode") return Response.json({ mode: "live" });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
    if (p.startsWith("/v1/threads?accession=")) return Response.json({ threads: [] });
    if (p === "/v1/threads" && init?.method === "POST") {
      const body = JSON.parse(init.body);
      createdThreads.push(body);
      currentThreadId = body.thread_id;
      return Response.json({ ...body, state: wireState, open_gates: [], updated_at: "2026-12-01T01:00:00Z" });
    }
    if (p === "/v1/human/actions" && init?.method === "POST") {
      const body = JSON.parse(init.body);
      postedActions.push(body);
      return Response.json({ message_id: "finding-" + postedActions.length });
    }
    return Response.json({});
  });

  const closedCaseCSnapshot = {
    thread: {
      thread_id: "closed-c",
      accession: "SYN-ACC-C001",
      category: 3,
      state: "CLOSED",
      open_gates: [],
      participants: [{ participant_id: "demo-provider", role: "ordering_provider", actor_type: "human" }],
    },
    messages: [],
    verified: {},
    traces: new Map(),
    orderHashes: {},
  };

  let mounted;
  try {
    mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
    await flush();

    // F7: ?viewer=https://evil.example:3000 is rejected; iframe uses loopback :3000
    const viewerIframe = mounted.find((n) => n.tagName === "IFRAME" && n.getAttribute("title") === "OpenPACS Viewer");
    assert.ok(viewerIframe);
    assert.ok(viewerIframe.getAttribute("src").startsWith("http://127.0.0.1:3000/openpacs?"));
    assert.ok(!viewerIframe.getAttribute("src").includes("evil.example"));

    // Case A starts in Reading Study and has an enabled <a> Patient link
    assert.equal(mounted.button("Reading Study").getAttribute("aria-pressed"), "true");
    assert.ok(mounted.find((n) => n.tagName === "A" && n.text.trim() === "Patient"));

    // F13 + N1: switch to Case C; Reading Study stays active and Patient link is disabled span
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-c")));
    await flush();
    assert.equal(mounted.button("Reading Study").getAttribute("aria-pressed"), "true");
    assert.equal(mounted.button("Between Studies").getAttribute("aria-pressed"), "false");
    const disabledPatient = mounted.find(
      (n) => n.tagName === "SPAN" && n.text.trim() === "Patient" && n.getAttribute("aria-disabled") === "true",
    );
    assert.ok(disabledPatient, "Expected disabled Patient control on clinical-only Case C");
    assert.equal(mounted.find((n) => n.tagName === "A" && n.text.trim() === "Patient"), undefined);

    // N7: when Case C thread is CLOSED, policy preset pills are disabled
    closedCaseCSnapshot.thread.thread_id = currentThreadId;
    mounted.render(createElement(Snapshot.Provider, { value: closedCaseCSnapshot }, createElement(StageView)));
    await flush();
    for (const label of [
      "ACR Default (Referrer Receipt)",
      "Dual-Notice Safety-Net (Illustrative)",
      "Referrer-Led Follow-Up (Illustrative)",
    ]) {
      assert.equal(mounted.button(label).disabled, true, `Expected ${label} preset disabled on CLOSED thread`);
    }

    // Seed #2 + R5: switch to Case D creates category 2 thread WITHOUT study_instance_uid on POST /v1/threads
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-d")));
    await flush();
    const caseDCreate = createdThreads.find((body) => body.accession === "SYN-ACC-D002");
    assert.ok(caseDCreate);
    assert.equal(caseDCreate.category, 2);
    assert.equal("study_instance_uid" in caseDCreate, false);
    const caseDFinding = postedActions.find((a) => a.type === "finding" && a.body?.accession === "SYN-ACC-D002");
    assert.ok(caseDFinding);
    assert.equal(caseDFinding.body.category, 2);
    assert.ok(caseDFinding.body.study_instance_uid);
  } finally {
    mounted?.unmount();
    globalThis.location = prevLoc;
    window.location = prevLoc;
  }
});

test("B4-02 + B4-08a: StageView shows Replay AI in replay mode, rolls back failed choosePolicy, skips mismatched reuse, and disables closed AgentWire controls", async (t) => {
  let policyFails = true;
  const createdThreads = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p === "/v1/dev/login") return Response.json({ token: "stage-tok" });
    if (p === "/v1/demo/mode") return Response.json({ mode: "replay" });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
    if (p.startsWith("/v1/threads?accession=SYN-ACC-C001")) {
      // Mismatched patient_ref thread must NOT be reused!
      return Response.json({
        threads: [
          {
            thread_id: "wrong-patient-thread",
            accession: "SYN-ACC-C001",
            scenario_id: "followup.incidental",
            patient_ref: "Patient/syn-patient-other",
            category: 3,
            state: "DELIVERED",
            open_gates: [],
            updated_at: "2026-12-01T02:00:00Z",
          },
        ],
      });
    }
    if (p.startsWith("/v1/threads?accession=")) return Response.json({ threads: [] });
    if (p === "/v1/threads" && init?.method === "POST") {
      const body = JSON.parse(init.body);
      createdThreads.push(body);
      return Response.json({ ...body, state: "DELIVERED", open_gates: [], updated_at: "2026-12-01T02:01:00Z" });
    }
    if (p === "/v1/human/actions") return Response.json({ message_id: "act-1" });
    if (p === "/r/v1/demo/scenario-variant") {
      if (policyFails) return Response.json({ error: { code: "THREAD_CLOSED", message: "Closed" } }, { status: 409 });
      return Response.json({ ok: true });
    }
    return Response.json({});
  });

  const schedulerProposal = {
    message_id: "sched-1",
    thread_id: "t-c",
    type: "proposal",
    sender: sender("care_navigator", "agent"),
    body: {
      proposal_type: "scheduling_readiness",
      summary: "Slots ready for review.",
      details: { prompt_kind: "scheduler_slot_preauth", option_a: "Hold Thu 9:30 AM", policy_preset: "ACR" },
    },
  };
  let mounted;
  try {
    mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
    await flush();
    // B4-02: replay mode shows "Replay AI", NOT "Live AI"
    assert.ok(mounted.button("Replay AI"), "Expected Replay AI button in replay mode");
    assert.equal(mounted.find((n) => n.tagName === "BUTTON" && n.text.trim() === "Live AI"), undefined);

    // Switch to Case C -> must create a fresh thread instead of reusing wrong-patient-thread
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-c")));
    await flush();
    assert.equal(createdThreads.length, 1, "Expected new thread when existing thread patient_ref differs");
    const cid = createdThreads[0].thread_id;

    // Open thread: failed choosePolicy must roll back policy preset from NY back to ACR
    const openSnap = {
      thread: { thread_id: cid, accession: "SYN-ACC-C001", category: 3, state: "DELIVERED", open_gates: [], participants: [] },
      messages: [{ ...schedulerProposal, thread_id: cid }],
      verified: {},
      traces: new Map(),
      orderHashes: {},
    };
    mounted.render(createElement(Snapshot.Provider, { value: openSnap }, createElement(StageView)));
    await flush();
    flushSync(() => Simulate.click(mounted.button("Dual-Notice Safety-Net (Illustrative)")));
    await flush();
    assert.equal(
      mounted.button("ACR Default (Referrer Receipt)").getAttribute("aria-pressed"),
      "true",
      "Failed choosePolicy must roll back to ACR",
    );
    assert.equal(mounted.button("Dual-Notice Safety-Net (Illustrative)").getAttribute("aria-pressed"), "false");

    // Closed thread: scheduler OptionCard policy pills, option buttons, and interject input/Send must all be disabled
    const closedSnap = { ...openSnap, thread: { ...openSnap.thread, state: "CLOSED" } };
    mounted.render(createElement(Snapshot.Provider, { value: closedSnap }, createElement(StageView)));
    await flush();
    const schedCard = mounted.byTestId("scheduler-preauth-card");
    const cardPolicyBtns = [...schedCard.descendants()].filter((n) => n.tagName === "BUTTON");
    assert.equal(cardPolicyBtns.length, 3);
    for (const btn of cardPolicyBtns) assert.equal(btn.disabled, true, `Card policy ${btn.text} must be disabled when CLOSED`);
    const optionBtn = mounted.button("Hold Thu 9:30 AM");
    assert.equal(optionBtn.disabled, true, "OptionCard button must be disabled when CLOSED");
    const noteInput = mounted.find((n) => n.tagName === "INPUT" && n.getAttribute("aria-label") === "Direct note to thread");
    assert.equal(noteInput.disabled, true, "Interject input must be disabled when CLOSED");
    assert.equal(mounted.button("Send").disabled, true, "Interject Send button must be disabled when CLOSED");
  } finally {
    mounted?.unmount();
  }
});

test("B4-08a TimeWarpBar: available_now uses +3h, guards thread switch across await, and resets available after 404", async (t) => {
  const avail = REFERRER_OUTCOMES.find((o) => o.id === "available_now");
  assert.equal(avail?.milestone, "+3h");

  const warpDeferred = Promise.withResolvers();
  let mode = "404";
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p.startsWith("/v1/demo/time-warp/t-404") && mode === "404") {
      return Response.json({ error: { code: "NOT_FOUND", message: "Not found" } }, { status: 404 });
    }
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
    if (p === "/v1/demo/time-warp" && init?.method === "POST") {
      return warpDeferred.promise;
    }
    return Response.json({});
  });

  const statuses = [];
  const getToken = async () => "tok";
  let mounted;
  try {
    mounted = mount(createElement(TimeWarpBar, { threadId: "t-404", getToken, outcomes: true, onStatus: (s) => statuses.push(s) }));
    await flush();
    assert.equal(mounted.find((n) => n.getAttribute("data-testid") === "time-warp-bar"), undefined);

    // Switching to a new thread resets available=true and renders the bar again
    mode = "ok";
    mounted.render(createElement(TimeWarpBar, { threadId: "t-1", getToken, outcomes: true, onStatus: (s) => statuses.push(s) }));
    await flush();
    assert.ok(mounted.byTestId("time-warp-bar"), "TimeWarpBar must reset available on new threadId");

    // Start warp on t-1, switch to t-2 before warp resolves -> stale t-1 response must not badge t-2
    flushSync(() => Simulate.click(mounted.button("+3h")));
    mounted.render(createElement(TimeWarpBar, { threadId: "t-2", getToken, outcomes: true, onStatus: (s) => statuses.push(s) }));
    await flush();
    warpDeferred.resolve(Response.json({ thread_id: "t-1", milestone: "+3h", simulated_elapsed_label: "+3 hours", milestones: [] }));
    await flush();
    assert.equal(mounted.byTestId("simulated-elapsed").text.trim(), "Real time");
    assert.deepEqual(statuses, []);
  } finally {
    mounted?.unmount();
  }
});

test("G4-3 ReadbackCard: empty HAPI searchset Bundle stays awaiting, bounds retries to 10, then exposes Retry", async (t) => {
  const prevSetTimeout = window.setTimeout;
  const prevClearTimeout = window.clearTimeout;
  const scheduled = [];
  window.setTimeout = (fn, ms) => {
    const id = scheduled.length + 1;
    scheduled.push({ id, fn, ms, cleared: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const item = scheduled.find((s) => s.id === id);
    if (item) item.cleared = true;
  };
  let fetches = 0;
  t.mock.method(globalThis, "fetch", async () => {
    fetches += 1;
    return Response.json({ resourceType: "Bundle", type: "searchset", total: 0 });
  });

  let mounted;
  try {
    mounted = mount(
      createElement(ReadbackCard, {
        draftRef: "ServiceRequest/syn-sr-1/_history/1",
        display: "MR Abdomen",
        signed: true,
        patient: "Patient/syn-patient-casec",
        open: () => {},
      }),
    );
    await flush();
    assert.equal(fetches, 1);
    assert.ok(
      mounted.container.text.includes("Awaiting active order confirmation from the EHR."),
      "Empty Bundle without entry must not render mismatch",
    );
    assert.ok(!mounted.container.text.includes("could not be matched"));

    // Drain up to 10 scheduled 3s retries -> 11th empty response must stop polling and expose Retry readback
    for (let i = 0; i < 10; i += 1) {
      const next = scheduled.find((s) => !s.cleared && !s.ran);
      assert.ok(next, `Expected retry timer #${i + 1}`);
      assert.equal(next.ms, 3000);
      next.ran = true;
      flushSync(() => next.fn());
      await flush();
    }
    assert.equal(fetches, 11);
    assert.equal(scheduled.filter((s) => !s.cleared && !s.ran).length, 0, "Polling must stop after 10 retries");
    assert.ok(mounted.container.text.includes("EHR readback unavailable."));
    assert.ok(mounted.button("Retry readback"), "Retry readback button must appear after bounded retries");
  } finally {
    mounted?.unmount();
    window.setTimeout = prevSetTimeout;
    window.clearTimeout = prevClearTimeout;
  }
});

test("StageView Reset participants: Case A enrolls unique per-thread patient party while B/C/D remain clinical-only", () => {
  const tid = "87654321-abcd-4ef0-9123-456789abcdef";
  const caseA = stageThreadParticipants("a", tid);
  const patientParties = caseA.filter((p) => p.role === "patient");
  assert.deepEqual(patientParties, [
    { participant_id: "demo-patient-87654321", role: "patient", actor_type: "human" },
  ]);
  for (const cid of ["b", "c", "d"]) {
    const clinicalOnly = stageThreadParticipants(cid, tid);
    assert.equal(
      clinicalOnly.filter((p) => p.role === "patient").length,
      0,
      `Case ${cid} must remain clinical-only with zero enrolled patient party`,
    );
  }
});

test("Phase-4 StageView: 3A -> 3B variant toggle auto-rotates to a clean Case D thread without remounting PACS iframe", async (t) => {
  const createdThreads = [];
  const variantPosts = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p === "/v1/dev/login") return Response.json({ token: "stage-tok" });
    if (p === "/v1/demo/mode") return Response.json({ mode: "live" });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
    if (p.startsWith("/v1/threads?accession=")) return Response.json({ threads: [] });
    if (p === "/v1/threads" && init?.method === "POST") {
      const body = JSON.parse(init.body);
      createdThreads.push(body);
      return Response.json({ ...body, state: "DELIVERED", open_gates: [], updated_at: "2026-12-01T08:40:00Z" });
    }
    if (p === "/v1/human/actions") return Response.json({ message_id: "act-d" });
    if (p === "/r/v1/demo/scenario-variant" || p === "/pr/v1/demo/scenario-variant") {
      const body = JSON.parse(init.body);
      variantPosts.push({ url: p, body });
      return Response.json({ ok: true });
    }
    return Response.json({});
  });

  let mounted;
  try {
    mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
    await flush();
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-d")));
    await flush();
    const initialTid = createdThreads.find((b) => b.accession === "SYN-ACC-D002")?.thread_id;
    assert.ok(initialTid);
    const pacsBefore = mounted.find((n) => n.tagName === "IFRAME" && n.getAttribute("title") === "OpenPACS Viewer");
    const initialViewerSrc = pacsBefore.getAttribute("src");

    // First click (3A) reuses initialTid without creating another thread
    flushSync(() => Simulate.click(mounted.button("3A: Known Outside Mets")));
    await flush();
    assert.equal(variantPosts.filter((v) => v.url === "/r/v1/demo/scenario-variant").at(-1)?.body.thread_id, initialTid);

    // Switching 3A -> 3B creates a brand-new clean Case D thread while keeping OpenPACS Viewer src stable
    flushSync(() => Simulate.click(mounted.button("3B: New First-Time Cancer")));
    await flush();
    const switchedTid = variantPosts.filter((v) => v.url === "/r/v1/demo/scenario-variant").at(-1)?.body.thread_id;
    assert.ok(switchedTid && switchedTid !== initialTid, "Expected fresh thread_id on 3A -> 3B switch");
    const pacsAfter = mounted.find((n) => n.tagName === "IFRAME" && n.getAttribute("title") === "OpenPACS Viewer");
    assert.equal(pacsAfter.getAttribute("src"), initialViewerSrc, "PACS iframe src must stay stable across 3A -> 3B");
  } finally {
    mounted?.unmount();
  }
});
