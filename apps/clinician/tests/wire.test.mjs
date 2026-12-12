import assert from "node:assert/strict";
import { generateKeyPairSync, sign } from "node:crypto";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { test } from "node:test";
import ts from "typescript";
import { createElement } from "react";
import { flushSync } from "react-dom";
import { mount, flush } from "./dom.mjs";
import { renderToStaticMarkup } from "react-dom/server";
import { Simulate } from "react-dom/test-utils";
import { registerAppHooks } from "./app-hooks.mjs";

globalThis.location = window.location;
window.matchMedia ??= () => ({ matches: true, addEventListener() {}, removeEventListener() {} });
const windowEvents = new EventTarget();
window.addEventListener = windowEvents.addEventListener.bind(windowEvents);
window.removeEventListener = windowEvents.removeEventListener.bind(windowEvents);
window.dispatchEvent = windowEvents.dispatchEvent.bind(windowEvents);
window.setTimeout ??= setTimeout;
window.clearTimeout ??= clearTimeout;
window.setInterval ??= setInterval;
window.clearInterval ??= clearInterval;
window.requestAnimationFrame ??= (fn) => setTimeout(fn, 0);

const hooks = registerAppHooks({ "./sync": import.meta.resolve("./wire-feed.mjs") });
const { Snapshot } = await import("./wire-feed.mjs");
const { canonicalizeJcs, computeSubjectHash } = await import("../../shared/index.ts");
const { AgentWire, REVEAL_MS, senderLabel } = await import("../src/AgentWire.tsx");
const { STAGE_CASES } = await import("../src/cases.ts");
const { chooseOption, OptionCard } = await import("../src/OptionCards.tsx");
const { ReadbackCard } = await import("../src/ReadbackCard.tsx");
const { agentRuntimeOf, modesDisagree, StageView, stageThreadParticipants, trustedLocalOrigin } = await import("../src/StageView.tsx");
const { ARSENAL, FALLBACK_RECIPIENTS, FAMILY_FILTER, MODEL_BACKENDS, WIRE_INVARIANTS, WIZARD_TOOLS } = await import("../src/harnessData.ts");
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

function renderFeed(category, messages, mode = "reading", evidence = {}) {
  const snapshot = {
    thread: { thread_id: threadId, category, open_gates: [] },
    messages, verified: {}, traces: new Map(), orderHashes: {}, ...evidence,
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
    const singleBetween = renderFeed(category, [positioning], "between").split("<ol ")[0];
    assert.match(singleBetween, /class="wire-followup">Follow-up needed<\/span>/);
    assert.doesNotMatch(singleBetween, /1 click needed/i);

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

function attachPacsFrame(mounted) {
  const viewerIframe = mounted.find((n) => n.tagName === "IFRAME" && n.getAttribute("title") === "OpenPACS Viewer");
  assert.ok(viewerIframe, "Expected OpenPACS Viewer iframe");
  const outbound = [];
  const fakeWindow = { postMessage: (data, origin) => outbound.push({ data, origin }) };
  viewerIframe.contentWindow = fakeWindow;
  const emitFromPacs = (data, origin = "http://127.0.0.1:3000", source = fakeWindow) => {
    const ev = Object.assign(new Event("message"), { origin, source, data });
    flushSync(() => window.dispatchEvent(ev));
  };
  return { viewerIframe, fakeWindow, outbound, emitFromPacs };
}

test("Phase-5 1.1 + F13 + N1 + N7 + F7: StageView starts unstarted with zero writes across A/B/C/D & Reset, binds on validated hilum:episode-started, preserves Reading Study, disables Patient link on C, disables policy on closed C, and guards ?viewer=", async (t) => {
  const prevLoc = globalThis.location;
  const evilLoc = new URL("http://127.0.0.1:3100/stage?viewer=https%3A%2F%2Fevil.example%3A3000");
  globalThis.location = evilLoc;
  window.location = evilLoc;

  const writes = [];
  const threadLookups = [];

  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p === "/v1/dev/login") return Response.json({ token: "stage-tok" });
    if (p === "/v1/demo/mode") return Response.json({ mode: "live" });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p === "/r/v1/models") return Response.json({ mode: "live", from_replay: false, agent_runtime: "native", models: [] });
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
    if (p.startsWith("/v1/threads")) {
      if (init?.method === "POST") writes.push({ path: p, body: JSON.parse(init.body) });
      else threadLookups.push(p);
      return Response.json({ threads: [] });
    }
    if (p === "/v1/human/actions" && init?.method === "POST") {
      writes.push({ path: p, body: JSON.parse(init.body) });
      return Response.json({ message_id: "unexpected" });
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

    // F7: ?viewer=https://evil.example:3000 is rejected; iframe uses loopback :3000 and unstarted episode URL
    const { viewerIframe, emitFromPacs } = attachPacsFrame(mounted);
    const initialViewerSrc = viewerIframe.getAttribute("src");
    assert.ok(initialViewerSrc.startsWith("http://127.0.0.1:3000/openpacs?"));
    assert.ok(!initialViewerSrc.includes("evil.example"));
    assert.ok(initialViewerSrc.includes("embed=1"));
    assert.ok(initialViewerSrc.includes("stage_origin="));
    assert.ok(initialViewerSrc.includes("episode="));
    assert.equal(initialViewerSrc.includes("thread_id="), false);

    const clinIframe = mounted.find((n) => n.tagName === "IFRAME" && n.getAttribute("title") === "Clinician Mobile EHR");
    assert.ok(clinIframe.getAttribute("src").includes("embed=1&unstarted=a&episode="));
    const patIframe = mounted.find((n) => n.tagName === "IFRAME" && n.getAttribute("title") === "Patient Care Portal");
    assert.ok(patIframe.getAttribute("src").includes("embed=1&unstarted=1&episode="));
    assert.match(mounted.container.text, /Case A ready/);

    const bar = mounted.byTestId("stage-bar");
    const demo = mounted.byTestId("stage-demo-popover");
    const toggle = mounted.byTestId("stage-demo-popover-btn");
    assert.ok([...bar.descendants()].includes(toggle));
    assert.equal(mounted.byTestId("stage-subbar"), undefined);
    assert.ok(demo.hasAttribute("hidden"));
    assert.ok([...demo.descendants()].includes(mounted.byTestId("time-warp-bar")));
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    flushSync(() => Simulate.click(toggle));
    assert.equal(demo.hasAttribute("hidden"), false);
    flushSync(() => Simulate.click(mounted.button("+1 case")));
    assert.equal(mounted.byTestId("stage-counter").getAttribute("data-cases-read"), "1");
    assert.equal(toggle.getAttribute("aria-expanded"), "true");
    flushSync(() => document.dispatchEvent(new Event("pointerdown")));
    assert.ok(demo.hasAttribute("hidden"));

    // Case A starts in Reading Study and has an enabled <a> Patient link
    assert.equal(mounted.button("Reading Study").getAttribute("aria-pressed"), "true");
    assert.ok(mounted.find((n) => n.tagName === "A" && n.text.trim() === "Patient"));

    // Untrusted origin / wrong source hilum:episode-started must be ignored
    emitFromPacs({ type: "hilum:episode-started", caseId: "a", threadId: "spoofed-origin", patientEnrolled: true }, "https://evil.example:3000");
    emitFromPacs({ type: "hilum:episode-started", caseId: "a", threadId: "spoofed-source", patientEnrolled: true }, "http://127.0.0.1:3000", {});
    assert.ok(clinIframe.getAttribute("src").includes("unstarted=a"));

    // Validated hilum:episode-started on Case A with patientEnrolled: false keeps patient portal unstarted
    emitFromPacs({ type: "hilum:episode-started", caseId: "a", threadId: "started-a-clin-only", patientEnrolled: false });
    await flush();
    assert.equal(clinIframe.getAttribute("src"), "http://127.0.0.1:3100/?thread_id=started-a-clin-only&embed=1");
    assert.ok(patIframe.getAttribute("src").includes("unstarted=1"));

    // Reset clears active thread back to unstarted with zero writes
    flushSync(() => Simulate.click(mounted.button("Reset")));
    await flush();
    assert.ok(clinIframe.getAttribute("src").includes("unstarted=a"));

    // Validated hilum:episode-started on Case A with patientEnrolled: true activates patient portal
    emitFromPacs({ type: "hilum:episode-started", caseId: "a", threadId: "started-a-enrolled", patientEnrolled: true });
    await flush();
    assert.equal(patIframe.getAttribute("src"), "http://127.0.0.1:3200/?thread_id=started-a-enrolled&embed=1");

    // F13 + N1: switch to Case C; Reading Study stays active, Patient pane is idle, Patient link is disabled span
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-c")));
    await flush();
    assert.equal(mounted.button("Reading Study").getAttribute("aria-pressed"), "true");
    assert.equal(mounted.button("Between Studies").getAttribute("aria-pressed"), "false");
    assert.ok(mounted.byTestId("stage-patient-idle"));
    assert.match(mounted.byTestId("stage-patient-idle").text, /Patient Portal Idle · Clinical team coordinating first/);
    assert.doesNotMatch(mounted.byTestId("stage-patient-idle").text, /Patient Portal Idle --/);
    const disabledPatient = mounted.find(
      (n) => n.tagName === "SPAN" && n.text.trim() === "Patient" && n.getAttribute("aria-disabled") === "true",
    );
    assert.ok(disabledPatient, "Expected disabled Patient control on clinical-only Case C");
    assert.equal(mounted.find((n) => n.tagName === "A" && n.text.trim() === "Patient"), undefined);

    // N7: bind Case C via validated hilum:episode-started; when thread is CLOSED, policy preset pills are disabled
    const pacsSrcBeforeBind = viewerIframe.getAttribute("src");
    emitFromPacs({ type: "hilum:episode-started", caseId: "c", threadId: "closed-c", patientEnrolled: false });
    await flush();
    assert.equal(viewerIframe.getAttribute("src"), pacsSrcBeforeBind, "Binding episode must NOT reload PACS iframe");
    mounted.render(createElement(Snapshot.Provider, { value: closedCaseCSnapshot }, createElement(StageView)));
    await flush();
    for (const label of [
      "ACR Default (Referrer Receipt)",
      "Dual-Notice Safety-Net (Illustrative)",
      "Referrer-Led Follow-Up (Illustrative)",
    ]) {
      assert.equal(mounted.button(label).disabled, true, `Expected ${label} preset disabled on CLOSED thread`);
    }

    // Switch through Case B and Case D: zero /v1/threads writes or historical lookups across the entire session!
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-b")));
    await flush();
    assert.match(mounted.container.text, /Case B ready/);
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-d")));
    await flush();
    assert.match(mounted.container.text, /Case D ready/);
    assert.deepEqual(writes, [], "StageView must perform ZERO thread/finding writes across select/reset/reload");
    assert.deepEqual(threadLookups, [], "StageView must NEVER reuse historical GET /v1/threads?accession= rows");

    // Distinct episode nonce across fresh /stage mounts (so reload resets embedded persona cleanly)
    const firstEpisode = mounted.byTestId("stage-shell").getAttribute("data-episode");
    mounted.unmount();
    mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
    await flush();
    const secondEpisode = mounted.byTestId("stage-shell").getAttribute("data-episode");
    assert.notEqual(secondEpisode, firstEpisode, "Reloading /stage must seed a fresh episode nonce");
  } finally {
    mounted?.unmount();
    globalThis.location = prevLoc;
    window.location = prevLoc;
  }
});

test("Phase-5 1.2 + B4-02 + B4-08a: StageView reconciles /v1/demo/mode + /r/v1/models every 10s (Mixed / Replay on mismatch), rolls back failed choosePolicy, and disables closed AgentWire controls", async (t) => {
  assert.equal(agentRuntimeOf({ mode: "replay", from_replay: true, agent_runtime: "replay", models: [] }), "replay");
  assert.equal(agentRuntimeOf({ mode: "live", from_replay: false, agent_runtime: "native", models: [] }), "live");
  assert.equal(agentRuntimeOf({ agent_runtime: "replay", models: [] }), "replay");
  assert.equal(agentRuntimeOf({ agent_runtime: "native", models: [] }), "live");
  assert.equal(modesDisagree("live", "replay"), true);
  assert.equal(modesDisagree("live", "unavailable"), true);
  assert.equal(modesDisagree("replay", "live"), true);
  assert.equal(modesDisagree("live", "live"), false);
  assert.equal(modesDisagree("replay", "replay"), false);

  const prevSetInterval = window.setInterval;
  const prevClearInterval = window.clearInterval;
  const intervals = [];
  window.setInterval = (fn, ms) => {
    const id = intervals.length + 1;
    intervals.push({ id, fn, ms, cleared: false });
    return id;
  };
  window.clearInterval = (id) => {
    const item = intervals.find((x) => x.id === id);
    if (item) item.cleared = true;
  };
  t.after(() => {
    window.setInterval = prevSetInterval;
    window.clearInterval = prevClearInterval;
  });

  let relayMode = "replay";
  let modelsReply = () => Response.json({ mode: "replay", from_replay: true, agent_runtime: "replay", models: [] });
  let policyFails = true;
  t.mock.method(globalThis, "fetch", async (path) => {
    const p = String(path);
    if (p === "/v1/dev/login") return Response.json({ token: "stage-tok" });
    if (p === "/v1/demo/mode") return Response.json({ mode: relayMode });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p === "/r/v1/models") return modelsReply();
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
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
    // The accessible mode control carries the sole visible replay indicator.
    assert.equal(mounted.button("Replay AI").text.trim(), "REPLAY");
    assert.equal(mounted.byTestId("stage-replay-badge").text, "REPLAY");
    assert.equal(mounted.container.text.match(/replay/gi)?.length, 1);
    assert.equal(mounted.byTestId("stage-mixed-mode-badge"), undefined);
    assert.equal(mounted.find((n) => n.tagName === "BUTTON" && n.text.trim() === "Live AI"), undefined);

    // 2. 10s interval poll detects relay=live vs agent=replay -> Mixed / Replay warning badge!
    const poll10s = intervals.find((x) => !x.cleared && x.ms === 10_000);
    assert.ok(poll10s, "Expected 10_000ms mode/chaos/models poll interval");
    relayMode = "live";
    modelsReply = () => Response.json({ mode: "replay", from_replay: true, agent_runtime: "replay", models: [] });
    poll10s.fn();
    await flush();
    assert.ok(mounted.byTestId("stage-mixed-mode-badge"), "Expected Mixed / Replay badge when server=live and agent=replay");
    assert.equal(mounted.byTestId("stage-mixed-mode-badge").text.trim(), "Mixed / Replay");

    // 3. /r/v1/models 502 while server=live also shows Mixed / Replay (never false green Live AI!)
    modelsReply = () => new Response(null, { status: 502 });
    poll10s.fn();
    await flush();
    assert.ok(mounted.byTestId("stage-mixed-mode-badge"), "Expected Mixed / Replay badge when /r/v1/models errors under live server");

    // 4. Consistent live restores green Live AI
    modelsReply = () => Response.json({ mode: "live", from_replay: false, agent_runtime: "native", models: [] });
    poll10s.fn();
    await flush();
    assert.equal(mounted.byTestId("stage-mixed-mode-badge"), undefined);
    assert.ok(mounted.button("Live AI"));

    // 5. Switch to Case C -> bind via validated hilum:episode-started -> failed choosePolicy rolls back ACR
    const { emitFromPacs } = attachPacsFrame(mounted);
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-c")));
    await flush();
    const cid = "t-c-started";
    emitFromPacs({ type: "hilum:episode-started", caseId: "c", threadId: cid, patientEnrolled: false });
    await flush();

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

    // 6. Closed thread: scheduler OptionCard policy pills, option buttons, and interject input/Send must all be disabled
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

test("M5 ReadbackCard: versioned readback checks logical head (active, revoked, 404/mismatch) and revalidates on focus and visibilitychange", async (t) => {
  const srType = "Service" + "Request";
  const patient = "Patient/syn-patient-casea";
  const draftRef = `${srType}/syn-draft-m5/_history/1`;
  const version = `${srType}/syn-act-m5/_history/1`;
  const versionUrl = `http://127.0.0.1:8888/fhir/${version}`;
  const headUrl = `http://127.0.0.1:8888/fhir/${srType}/syn-act-m5`;
  const v1 = {
    resourceType: srType,
    id: "syn-act-m5",
    status: "active",
    intent: "order",
    priority: "stat",
    code: { text: "CTA Pulmonary Arteries", coding: [{ system: "http://loinc.org", code: "79077-4" }] },
    subject: { reference: patient },
    meta: { versionId: "1" },
    basedOn: [{ reference: draftRef }],
  };
  let headResponse = () => Response.json({ ...v1, meta: { versionId: "1" } });
  const requested = [];
  t.mock.method(globalThis, "fetch", async (url) => {
    const u = String(url);
    requested.push(u);
    if (u === versionUrl) return Response.json(v1);
    if (u === headUrl) return headResponse();
    return new Response(null, { status: 404 });
  });

  const verifiedEvents = [];
  const props = {
    version,
    draftRef,
    display: "CTA Pulmonary Arteries",
    signed: true,
    patient,
    code: "79077-4",
    system: "http://loinc.org",
    priority: "stat",
    open: () => {},
    onVerified: (ref, ok) => verifiedEvents.push([ref, ok]),
  };

  let mounted;
  try {
    // 1. Version 1 active + logical head active -> confirmed
    mounted = mount(createElement(ReadbackCard, props));
    await flush();
    assert.ok(requested.includes(versionUrl), "Must fetch exact versioned activation receipt");
    assert.ok(requested.includes(headUrl), "Must fetch logical head alongside versioned receipt");
    assert.deepEqual(verifiedEvents.at(-1), [draftRef, true]);
    assert.match(mounted.container.text, /Active order/);
    assert.match(mounted.container.text, /CTA Pulmonary Arteries/);

    // 2. Logical head becomes revoked -> window focus flips onVerified true -> false and drops Active order claim
    headResponse = () => Response.json({ ...v1, status: "revoked", meta: { versionId: "2" } });
    flushSync(() => window.dispatchEvent(new Event("focus")));
    await flush();
    assert.deepEqual(verifiedEvents.at(-1), [draftRef, false]);
    assert.match(mounted.container.text, /Order no longer active in EHR \(revoked\)/);
    assert.doesNotMatch(mounted.container.text, /Active order/);
    assert.match(mounted.container.text, /Historical activation/);
    assert.match(mounted.container.text, /syn-act-m5/);
    assert.match(mounted.container.text, /View original proposal/);

    // 3. visibilitychange respects document.hidden: ignored while hidden, revalidates when visible
    const countBeforeHidden = requested.length;
    document.hidden = true;
    flushSync(() => document.dispatchEvent(new Event("visibilitychange")));
    await flush();
    assert.equal(requested.length, countBeforeHidden, "Must not refetch while tab is hidden");

    headResponse = () => Response.json({ ...v1, status: "active", meta: { versionId: "3" } });
    document.hidden = false;
    flushSync(() => document.dispatchEvent(new Event("visibilitychange")));
    await flush();
    assert.ok(requested.length > countBeforeHidden, "Must revalidate when tab becomes visible");
    assert.deepEqual(verifiedEvents.at(-1), [draftRef, true]);

    // 4. Logical head 404 fails closed and exposes Retry readback
    headResponse = () => new Response(null, { status: 404 });
    flushSync(() => window.dispatchEvent(new Event("focus")));
    await flush();
    assert.deepEqual(verifiedEvents.at(-1), [draftRef, false]);
    assert.match(mounted.container.text, /EHR readback unavailable\./);
    assert.ok(mounted.button("Retry readback"));

    // 5. Logical head active with wrong intent/patient fails closed
    headResponse = () => Response.json({ ...v1, intent: "proposal", meta: { versionId: "4" } });
    flushSync(() => Simulate.click(mounted.button("Retry readback")));
    await flush();
    assert.deepEqual(verifiedEvents.at(-1), [draftRef, false]);
    assert.match(mounted.container.text, /could not be matched to this proposal/);
  } finally {
    mounted?.unmount();
  }

  // 6. Fresh mount with version 1 active + logical head entered-in-error never confirms
  const freshEvents = [];
  headResponse = () => Response.json({ ...v1, status: "entered-in-error", meta: { versionId: "2" } });
  let fresh;
  try {
    fresh = mount(
      createElement(ReadbackCard, {
        ...props,
        onVerified: (ref, ok) => freshEvents.push([ref, ok]),
      }),
    );
    await flush();
    assert.equal(freshEvents.some(([, ok]) => ok), false, "Revoked/entered-in-error head must never confirm");
    assert.deepEqual(freshEvents.at(-1), [draftRef, false]);
    assert.match(fresh.container.text, /Order no longer active in EHR \(entered-in-error\)/);
    assert.doesNotMatch(fresh.container.text, /Active order/);
  } finally {
    fresh?.unmount();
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

test("Phase-5 1.1 + 1.6 StageView: Case D 3A <-> 3B posts accession-only scenario-variant with zero thread writes, keeps PACS iframe stable, and forwards threadId on hilum:episode-started", async (t) => {
  const writes = [];
  const variantPosts = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p === "/v1/dev/login") return Response.json({ token: "stage-tok" });
    if (p === "/v1/demo/mode") return Response.json({ mode: "live" });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p === "/r/v1/models") return Response.json({ mode: "live", from_replay: false, agent_runtime: "native", models: [] });
    if (p.startsWith("/v1/demo/time-warp/")) return Response.json({ milestones: [] });
    if (p === "/v1/threads" && init?.method === "POST") {
      writes.push({ p, body: JSON.parse(init.body) });
      return Response.json({});
    }
    if (p === "/v1/human/actions" && init?.method === "POST") {
      writes.push({ p, body: JSON.parse(init.body) });
      return Response.json({});
    }
    if (p === "/r/v1/demo/scenario-variant" || p === "/pr/v1/demo/scenario-variant") {
      variantPosts.push({ url: p, body: JSON.parse(init.body) });
      return Response.json({ ok: true });
    }
    return Response.json({});
  });

  let mounted;
  try {
    mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
    await flush();
    const { viewerIframe, outbound, emitFromPacs } = attachPacsFrame(mounted);
    flushSync(() => Simulate.click(mounted.byTestId("stage-case-d")));
    await flush();
    const initialViewerSrc = viewerIframe.getAttribute("src");
    assert.equal(writes.length, 0);

    // 1. Click 3A: Known Outside Cancer -> accession-only POSTs to rad & prov, hilum:scenario-variant to PACS, zero thread writes
    flushSync(() => Simulate.click(mounted.button("3A: Known Outside Cancer")));
    await flush();
    assert.equal(writes.length, 0);
    const rad3A = variantPosts.filter((v) => v.url === "/r/v1/demo/scenario-variant").at(-1);
    const prov3A = variantPosts.filter((v) => v.url === "/pr/v1/demo/scenario-variant").at(-1);
    assert.deepEqual(rad3A?.body, { accession: "SYN-ACC-D002", variant: "3A", policy_preset: "ACR" });
    assert.deepEqual(prov3A?.body, { accession: "SYN-ACC-D002", scenario_variant: "3A" });
    assert.deepEqual(outbound.filter((m) => m.data?.type === "hilum:scenario-variant").at(-1)?.data, {
      type: "hilum:scenario-variant",
      variant: "3A",
      threadId: "",
      resetEpisode: true,
    });

    // 2. Click 3B: First-Time Cancer -> clears episode, posts accession-only 3B, keeps PACS iframe src stable
    flushSync(() => Simulate.click(mounted.button("3B: First-Time Cancer")));
    await flush();
    assert.equal(writes.length, 0);
    assert.equal(viewerIframe.getAttribute("src"), initialViewerSrc, "PACS iframe src must stay stable across 3A -> 3B");
    const rad3B = variantPosts.filter((v) => v.url === "/r/v1/demo/scenario-variant").at(-1);
    const prov3B = variantPosts.filter((v) => v.url === "/pr/v1/demo/scenario-variant").at(-1);
    assert.deepEqual(rad3B?.body, { accession: "SYN-ACC-D002", variant: "3B", policy_preset: "ACR" });
    assert.deepEqual(prov3B?.body, { accession: "SYN-ACC-D002", scenario_variant: "3B" });

    // 3. OpenPACS reports hilum:episode-started -> forwards 3B + threadId to rad & prov without reloading PACS
    emitFromPacs({ type: "hilum:episode-started", caseId: "d", threadId: "tid-d-3b-started", patientEnrolled: false });
    await flush();
    assert.equal(viewerIframe.getAttribute("src"), initialViewerSrc);
    assert.deepEqual(variantPosts.filter((v) => v.url === "/r/v1/demo/scenario-variant").at(-1)?.body, {
      thread_id: "tid-d-3b-started",
      accession: "SYN-ACC-D002",
      variant: "3B",
      policy_preset: "ACR",
    });
    assert.deepEqual(variantPosts.filter((v) => v.url === "/pr/v1/demo/scenario-variant").at(-1)?.body, {
      thread_id: "tid-d-3b-started",
      accession: "SYN-ACC-D002",
      scenario_variant: "3B",
    });
  } finally {
    mounted?.unmount();
  }
});

test("Phase-5 1.5: AgentWire named role headers, hidden lane filters (?dev=1 overrides), Critical without duplicate bubble, and ~650ms paced visual reveal", async (t) => {
  assert.equal(REVEAL_MS, 650);
  assert.equal(senderLabel({ sender: sender("radiologist", "agent") }), "Radiologist (Hilum Agent · Dr. Marcus Chen)");
  assert.equal(senderLabel({ sender: sender("technologist", "agent") }), "Technologist (Hilum Agent · Morgan Diaz)");
  assert.equal(senderLabel({ sender: sender("ordering_provider", "agent") }), "Provider (Hilum Agent · Dr. Elena Rostova)");
  assert.equal(senderLabel({ sender: sender("covering_provider", "agent") }), "Provider (Hilum Agent · Dr. Elena Rostova)");
  assert.equal(senderLabel({ sender: sender("care_navigator", "agent") }), "Scheduler (Hilum Agent · Taylor Brooks)");
  assert.equal(senderLabel({ sender: sender("scheduler", "agent") }), "Scheduler (Hilum Agent · Taylor Brooks)");

  const criticalFinding = {
    message_id: "f-crit",
    thread_id: threadId,
    type: "finding",
    sender: sender("radiologist", "human"),
    body: { category: 1, summary: "Acute bilateral central pulmonary embolism" },
  };
  const techMsg = {
    message_id: "m-tech",
    thread_id: threadId,
    type: "answer",
    sender: sender("technologist", "agent"),
    body: { text: "Patient in ED CT Bay 2.", context_items: [address("radiologist")] },
  };
  const html = renderFeed(1, [criticalFinding, techMsg]);
  // Critical banner says "Critical" (NOT "Critical · breaks through reading") and suppresses duplicate finding bubble
  assert.match(html, /<strong>Critical<\/strong>/);
  assert.doesNotMatch(html, /breaks through reading/i);
  assert.equal(html.split("Acute bilateral central pulmonary embolism").length - 1, 1);
  // Lane filter bar hidden by default while data-lane remains on message rows
  assert.match(html, /class="wire-lanes"[^>]*hidden/);
  assert.match(html, /data-lane="rad-tech"/);
  assert.match(html, /Technologist \(Hilum Agent · Morgan Diaz\)/);

  // ?dev=1 reveals the lane filter bar
  const prevLoc = globalThis.location;
  globalThis.location = window.location = new URL("http://127.0.0.1:3100/stage?dev=1");
  try {
    const devHtml = renderFeed(2, [techMsg]);
    assert.doesNotMatch(devHtml, /class="wire-lanes"[^>]*hidden/);
  } finally {
    globalThis.location = window.location = prevLoc;
  }

  // Paced visual reveal: initial snapshot shows immediately; back-to-back arrivals reveal one-by-one at REVEAL_MS
  // while Cat 1 / safety_net reveals immediately and read cursor advances only as each message displays.
  const prevSetTimeout = window.setTimeout;
  const prevClearTimeout = window.clearTimeout;
  const timers = [];
  window.setTimeout = (fn, ms) => {
    const id = timers.length + 1;
    timers.push({ id, fn, ms, cleared: false, ran: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const item = timers.find((x) => x.id === id);
    if (item) item.cleared = true;
  };
  t.after(() => {
    window.setTimeout = prevSetTimeout;
    window.clearTimeout = prevClearTimeout;
  });

  const statsLog = [];
  const makeProps = () => ({
    threadId,
    caseLabel: "Case A",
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
    onStats: (s) => statsLog.push(s),
    onStatus: () => {},
  });
  const m0 = { message_id: "m0", thread_id: threadId, type: "question", sender: sender("radiologist", "agent"), body: { text: "Initial msg", context_items: [address("ordering_provider")] } };
  const m1 = { message_id: "m1", thread_id: threadId, type: "answer", sender: sender("ordering_provider", "agent"), body: { text: "Reply one", context_items: [address("radiologist")] } };
  const m2 = { message_id: "m2", thread_id: threadId, type: "answer", sender: sender("care_navigator", "agent"), body: { text: "Reply two", context_items: [address("ordering_provider")] } };
  const sn = { message_id: "sn-now", thread_id: threadId, type: "safety_net", sender: sender("patient_gateway", "system"), body: { escalated_to_category: 1 } };

  const snap = (messages) => ({
    thread: { thread_id: threadId, category: 2, state: "DELIVERED", open_gates: [], participants: [] },
    messages,
    verified: {},
    traces: new Map(),
    orderHashes: {},
  });
  const mounted = mount(createElement(Snapshot.Provider, { value: snap([m0]) }, createElement(AgentWire, makeProps())));
  t.after(() => mounted.unmount());
  await flush();
  assert.match(mounted.container.text, /Initial msg/);

  // Two back-to-back agent replies arrive together: m1 shows immediately, m2 waits REVEAL_MS (unread=1 until shown!)
  mounted.render(createElement(Snapshot.Provider, { value: snap([m0, m1, m2]) }, createElement(AgentWire, makeProps())));
  await flush();
  assert.match(mounted.container.text, /Reply one/);
  assert.doesNotMatch(mounted.container.text, /Reply two/);
  assert.equal(statsLog.at(-1)?.unread, 1, "Read cursor must not advance past unrevealed message m2");

  // Safety-net breakthrough arrives while m2 is queued -> displays immediately without waiting for REVEAL_MS
  mounted.render(createElement(Snapshot.Provider, { value: snap([m0, m1, m2, sn]) }, createElement(AgentWire, makeProps())));
  await flush();
  assert.match(mounted.container.text, /Safety net/);
  assert.doesNotMatch(mounted.container.text, /Reply two/);

  // Fire the 650ms reveal timer -> m2 displays and unread drops to 0
  const revealTimer = timers.find((x) => !x.cleared && !x.ran && x.ms === REVEAL_MS);
  assert.ok(revealTimer, "Expected 650ms reveal timer for queued message");
  revealTimer.ran = true;
  flushSync(() => revealTimer.fn());
  await flush();
  assert.match(mounted.container.text, /Reply two/);
  assert.equal(statsLog.at(-1)?.unread, 0);
});

test("Stage keeps pane order, captions and branding; only the stage dock toggles the clinical feed", async (t) => {
  assert.deepEqual(
    STAGE_CASES.map((c) => [c.id, c.label]),
    [
      ["a", "Case A · Maribel (Outpt DVT)"],
      ["b", "Case B · Desmond (ED Acute PE)"],
      ["c", "Case C · Corinne (Adrenal Nodule)"],
      ["d", "Case D · Leonard (Suspected Liver Cancer)"],
    ],
  );
  const css = readFileSync(new URL("../src/style.css", import.meta.url), "utf8");
  assert.match(css, /\.stage-grid\s*>\s*\.pane-pacs\s*\{\s*order:\s*1;/);
  assert.match(css, /\.stage-grid\s*>\s*\.stage-wire\s*\{\s*order:\s*2;/);
  assert.match(css, /\.stage-grid\s*>\s*\.pane-patient\s*\{\s*order:\s*3;/);
  assert.match(css, /\.stage-grid\s*>\s*\.pane-clinician\s*\{\s*order:\s*4;/);
  // Bottom-stacked 2-row broadcast feed wraps inline AgentWire onto Row 2 (~256px) while preserving base flex order.
  assert.match(css, /\.stage-grid\.wire-inline\s*\{[\s\S]*?flex-wrap:\s*wrap;/);
  assert.match(css, /\.stage-grid\.wire-inline\s*>\s*\.stage-wire\.is-inline\s*\{[\s\S]*?order:\s*5;[\s\S]*?flex:\s*0 0 100%;/);
  assert.match(css, /--wire-row-h:\s*256px;/);
  assert.match(css, /\.stage-grid\.wire-inline\s*>\s*\.stage-pane:not\(\.is-hidden\)\s*\{\s*height:\s*calc\(100%\s*-\s*var\(--wire-row-h\)\s*-\s*var\(--wire-row-gap\)\);/);
  const stageSrc = readFileSync(new URL("../src/StageView.tsx", import.meta.url), "utf8");
  assert.match(stageSrc, /WIRE_DOCK_QUERY\s*=\s*"\(min-width:\s*1520px\)\s+and\s+\(min-height:\s*680px\)"/);
  const htmlFile = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  assert.match(htmlFile, /<title>Hilum · OpenPACS Demo<\/title>/);
  const favicon = readFileSync(new URL("../public/favicon.svg", import.meta.url), "utf8");
  assert.match(favicon, /<circle cx="48" cy="48" r="46" fill="#FFFFFF"\/>/);

  t.mock.method(globalThis, "fetch", async (path) => {
    const p = String(path);
    if (p === "/v1/demo/mode") return Response.json({ mode: "live" });
    if (p === "/v1/demo/chaos") return Response.json({ llm_chaos_offline: false });
    if (p === "/r/v1/models") return Response.json({ mode: "live", from_replay: false, agent_runtime: "native", models: [] });
    return Response.json({});
  });

  const mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
  t.after(() => mounted.unmount());
  await flush();

  // DOM child order inside .stage-grid keeps AgentWire as 2nd child; captions are OpenPACS (Radiologist) / Clinician / Patient
  const grid = mounted.find((n) => n.getAttribute("class")?.startsWith("stage-grid"));
  assert.equal(grid.children[1].getAttribute("data-testid"), "stage-wire");
  const captions = mounted.all((n) => n.getAttribute("class") === "stage-caption-label").map((n) => n.text.trim());
  assert.deepEqual(captions, ["OpenPACS", "Clinician", "Patient"]);
  assert.equal(mounted.all((n) => n.getAttribute("class") === "stage-role-dot").length, 3);
  assert.equal(mounted.find((n) => n.getAttribute("class") === "stage-caption-role")?.text.trim(), "Radiologist");

  // Single consolidated /stage footer carries SYNTHETIC DATA + regulatory notice alongside the pane dock.
  const footer = mounted.byTestId("stage-footer");
  assert.ok(footer);
  assert.match(mounted.byTestId("stage-synthetic-badge").text, /SYNTHETIC DATA/);
  assert.match(mounted.byTestId("stage-regulatory-notice").text, /Not FDA-cleared — research and evaluation use\./);

  const pill = mounted.byTestId("stage-wire-pill");
  const dock = mounted.find(n => n.tagName === "NAV" && n.getAttribute("aria-label") === "Stage panes");
  for (const id of ["stage-wire-pill", "stage-toggle-pacs", "stage-toggle-clinician", "stage-toggle-patient", "stage-show-all"]) {
    const controls = mounted.all(n => n.getAttribute("data-testid") === id);
    assert.equal(controls.length, 1, id);
    assert.ok([...dock.descendants()].includes(controls[0]), id);
  }
  const wire = mounted.byTestId("stage-wire");
  for (const phone of ["Clinician phone", "Patient phone"]) {
    const pane = mounted.find(n => n.getAttribute("aria-label") === phone);
    assert.ok(pane);
    assert.doesNotMatch(pane.text, /Coordination Feed/i);
    assert.ok(![...pane.descendants()].includes(wire));
  }

  const { emitFromPacs } = attachPacsFrame(mounted);
  assert.match(wire.getAttribute("class"), /is-inline/);
  for (const args of [[], ["https://evil.example:3000"], ["http://127.0.0.1:3000", {}]]) {
    emitFromPacs({ type: "hilum:toggle-wire" }, ...args);
    assert.match(wire.getAttribute("class"), /is-inline/);
    assert.equal(pill.getAttribute("aria-pressed"), "true");
  }
  flushSync(() => Simulate.click(pill));
  assert.equal(pill.getAttribute("aria-pressed"), "false");
  assert.doesNotMatch(wire.getAttribute("class"), /is-open|is-inline/);
  emitFromPacs({ type: "hilum:toggle-wire" });
  assert.equal(pill.getAttribute("aria-pressed"), "false");
  flushSync(() => Simulate.click(pill));
  assert.match(wire.getAttribute("class"), /is-drawer is-open/);
  assert.equal(pill.getAttribute("aria-pressed"), "true");
});

test("Phase-5 2.3: OptionCard Other... submits 'Other: <custom>' on protocol cards without colliding with ask/question locators", async (t) => {
  const protocolCard = {
    message_id: "proto-1",
    thread_id: threadId,
    type: "proposal",
    sender: sender("radiologist", "agent"),
    body: {
      proposal_type: "incidental_rad_protocol",
      summary: "Choose adrenal follow-up protocol.",
      context_items: [address("radiologist")],
      details: {
        prompt_kind: "incidental_rad_protocol",
        option_a: "MRI abdomen without IV contrast, chemical-shift adrenal protocol",
        option_b: "CT adrenal washout protocol",
        recommended: "a",
      },
    },
  };
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({ path, body: JSON.parse(init.body) });
    return Response.json({ message_id: "ans-other" });
  });

  let chosenOption;
  const mounted = mount(
    createElement(OptionCard, {
      proposal: protocolCard,
      busy: false,
      onChoose: (opt) => {
        chosenOption = opt;
      },
    }),
  );
  try {
    const toggle = mounted.byTestId("option-other-toggle");
    assert.ok(toggle);
    assert.equal(toggle.getAttribute("aria-expanded"), "false");
    flushSync(() => Simulate.click(toggle));
    assert.equal(toggle.getAttribute("aria-expanded"), "true");

    const input = mounted.find((n) => n.tagName === "INPUT" && n.getAttribute("aria-label") === "Custom protocol request");
    const submitBtn = mounted.button("Submit protocol");
    assert.ok(input);
    assert.ok(submitBtn);
    assert.equal(submitBtn.disabled, true);
    // Zero locator collisions with /question|ask/i or /^(ask|send)( question)?$/i
    assert.equal(/question|ask/i.test(input.getAttribute("aria-label")), false);
    assert.equal(/^(ask|send)( question)?$/i.test(submitBtn.text.trim()), false);

    flushSync(() => Simulate.change(input, { target: { value: "Non-contrast adrenal MRI in 6 months" } }));
    flushSync(() => Simulate.submit(input.parentNode));
    assert.deepEqual(chosenOption, {
      slot: "other",
      label: "Other: Non-contrast adrenal MRI in 6 months",
      recommended: false,
    });

    await chooseOption({
      threadId,
      proposal: protocolCard,
      option: chosenOption,
      answerToken: "tok-rad",
      providerToken: "tok-prov",
    });
    assert.equal(calls.length, 1);
    assert.equal(calls[0].path, "/v1/human/actions");
    assert.equal(calls[0].body.type, "answer");
    assert.equal(calls[0].body.in_reply_to, "proto-1");
    assert.equal(calls[0].body.body.text, "Other: Non-contrast adrenal MRI in 6 months");
  } finally {
    mounted.unmount();
  }

  // Non-protocol cards (e.g. coordination) must NOT render Other... and use clean clinical wording.
  const nonProtocol = mount(createElement(OptionCard, { proposal: proposal("coord-1"), busy: false, onChoose: () => {} }));
  try {
    assert.equal(nonProtocol.byTestId("option-other-toggle"), undefined);
    assert.match(nonProtocol.container.text, /Recommended action/);
    assert.doesNotMatch(nonProtocol.container.text, /One-click decision/i);
    assert.ok(nonProtocol.find((n) => n.getAttribute("aria-label") === "Recommended actions"));
  } finally {
    nonProtocol.unmount();
  }

  // Case B/C scheduling card renders "Same-Day Scan Consolidation" (no "FOV Exam").
  const schedCard = mount(createElement(OptionCard, {
    proposal: {
      message_id: "sched-1",
      thread_id: threadId,
      type: "proposal",
      sender: sender("ordering_provider", "agent"),
      body: {
        proposal_type: "scheduler_slot_preauth",
        summary: "Confirm follow-up slot.",
        details: { prompt_kind: "scheduler_slot_preauth", option_a: "Confirm slot" },
      },
    },
    busy: false,
    onChoose: () => {},
  }));
  try {
    assert.match(schedCard.container.text, /Future Optimization Roadmap: Same-Day Scan Consolidation/);
    assert.doesNotMatch(schedCard.container.text, /Same-Day FOV Exam Consolidation/);
  } finally {
    schedCard.unmount();
  }
});

test("default feed separates internal timer and engine details from clinical messages", () => {
  const message = (id, type, from, body) => ({ message_id: id, thread_id: threadId, type, sender: from, body });
  const system = sender("system", "system");
  const timers = ["timer_fired", "reminder", "escalated"].map(code =>
    message(code, "status", system, { code, note: "Internal timer note " + code }));
  const update = message("delivery", "status", system, { code: "delivered", note: "Delivery recorded" });
  const note = { ...message("clinical-note", "answer", sender("radiologist"), { text: "Review **comparison**." }),
    signature: { kid: "rad-key-1" } };
  const answer = message("symptom", "answer", sender("patient", "human"), {
    item_id: "pe.symptom_check", selected_option_ids: ["coughing_up_blood"],
  });
  const gate = { gate_type: "patient_instruction", target_id: "instr.go_to_ed_now", subject_hash: "a".repeat(64) };
  const draft = { ...message("instruction", "approval_request", sender("ordering_provider"), {
    ...gate, summary: "Instruction for review",
  }), visibility: { scope: "clinical_only" } };
  const approval = message("approve", "approval", sender("ordering_provider", "human"), { ...gate, decision: "approved" });
  const events = [...timers, update, note, answer, draft, { ...approval, body: { ...approval.body, subject_hash: "b".repeat(64) } }];
  const evidence = {
    verified: { "clinical-note": true, symptom: false },
    traces: new Map([["clinical-note", [{ model: "gpt-6.2-sol", duration_ms: 37 }]], ["instruction", [{ model: "policy" }]]]),
  };
  const html = renderFeed(2, events, "between", evidence);
  // Feed header summarizes signature verification inside the single-row status strip before .wire-list, and groups composer + System Health in .wire-foot.
  assert.match(html.split("<ol ")[0], /class="wire-status-strip"[\s\S]*?data-testid="wire-signature-summary"/);
  assert.match(html.split("</ol>")[1], /class="wire-foot"[\s\S]*?class="wire-interject"[\s\S]*?class="wire-health"/);
  const sigSummary = html.match(/data-testid="wire-signature-summary">([\s\S]*?)<\/p>/)?.[1] ?? "";
  assert.match(html, /class="wire-sig-summary has-failures" data-testid="wire-signature-summary"/);
  assert.match(sigSummary, /1 of 2 signatures verified/);
  assert.match(sigSummary, /1 not verified/);
  const bubbles = html.match(/<ol class="wire-list"[^>]*>([\s\S]*?)<\/ol>/)[1];
  assert.match(bubbles, /Review <strong>comparison<\/strong>/);
  assert.doesNotMatch(bubbles, /\*\*|timer|reminder|escalated|relay|Deterministic policy|gpt-6\.2-sol|wire-engine/i);
  assert.match(bubbles, /Delivery recorded/);
  assert.match(bubbles, /Reported: Coughing up blood/);
  assert.doesNotMatch(bubbles, /Patient: Answer/);
  // Passing signature is tucked into expandable <details> (sr-only label + key detail); failure stays loud on its bubble.
  assert.match(bubbles, /<details class="wire-sig">[\s\S]*?<span class="sr-only">Verified Signature<\/span>[\s\S]*?Ed25519 · key rad-key-1<\/span><\/details>/);
  assert.equal(bubbles.match(/Verified Signature/g)?.length, 1);
  assert.match(bubbles, /class="wire-msg side-patient is-human is-unverified"/);
  assert.match(bubbles, /class="wire-unverified">[\s\S]*?Signature not verified<\/span>/);
  assert.match(bubbles, /<strong[^>]*>Draft Patient Instruction -- Awaiting Clinician Approval<\/strong>/);
  assert.doesNotMatch(renderFeed(2, [...events, approval]), /Draft Patient Instruction -- Awaiting Clinician Approval/);

  const timerHistory = html.match(/data-testid="system-timers">([\s\S]*?)<\/ul>/)[1];
  for (const timer of timers) assert.ok(timerHistory.includes("timer note " + timer.body.code));
  assert.doesNotMatch(html, /\bRelay\b/i);
});

test("Phase-8: StageView Impeccable v4 Role-Harness Wizard overlay (25-role directory, custom workbench, live YAML, 4 invariants, non-destructive close) and mode-toast auto-clear", async (t) => {
  // 1. Mock fetch so /v1/demo/chaos fails once (triggering sticky Mode status unavailable + 2s retry) then succeeds.
  let chaosCalls = 0;
  const scheduled = [];
  const origSetTimeout = window.setTimeout;
  const origClearTimeout = window.clearTimeout;
  window.setTimeout = (fn, ms, ...args) => {
    if (ms === 2000) {
      const id = { fn, ms, cleared: false };
      scheduled.push(id);
      return id;
    }
    return origSetTimeout(fn, ms, ...args);
  };
  window.clearTimeout = (id) => {
    if (id && typeof id === "object" && "cleared" in id) {
      id.cleared = true;
      return;
    }
    return origClearTimeout(id);
  };
  const copied = [];
  const origClipboard = globalThis.navigator?.clipboard;
  Object.defineProperty(globalThis.navigator, "clipboard", {
    configurable: true,
    value: { writeText: async (text) => { copied.push(text); } },
  });
  t.after(() => {
    window.setTimeout = origSetTimeout;
    window.clearTimeout = origClearTimeout;
    Object.defineProperty(globalThis.navigator, "clipboard", { configurable: true, value: origClipboard });
  });

  t.mock.method(globalThis, "fetch", async (path) => {
    const p = String(path);
    if (p === "/v1/demo/mode") return Response.json({ mode: "live" });
    if (p === "/v1/demo/chaos") {
      chaosCalls++;
      if (chaosCalls === 1) return Response.json({ detail: "upstream timeout" }, { status: 503 });
      return Response.json({ llm_chaos_offline: false });
    }
    if (p === "/r/v1/models") return Response.json({ mode: "live", from_replay: false, agent_runtime: "native", models: [] });
    return Response.json({});
  });

  const mounted = mount(createElement(Snapshot.Provider, { value: undefined }, createElement(StageView)));
  t.after(() => mounted.unmount());
  await flush();

  // Mode status unavailable toast appears on initial 503 and schedules 2s retry; firing retry clears it immediately.
  assert.match(mounted.container.text, /Mode status unavailable:/);
  const retryTask = scheduled.find((item) => !item.cleared && item.ms === 2000);
  assert.ok(retryTask, "Expected 2s retry timeout while modeFailing is true");
  retryTask.fn();
  await flush();
  assert.doesNotMatch(mounted.container.text, /Mode status unavailable:/);

  // Capture live iframe nodes & solo PACS before opening modal to assert non-destructive overlay.
  const iframesBefore = mounted.all((n) => n.tagName === "IFRAME");
  assert.equal(iframesBefore.length, 3);
  flushSync(() => Simulate.click(mounted.byTestId("stage-toggle-clinician")));
  assert.equal(mounted.byTestId("stage-toggle-clinician").getAttribute("aria-pressed"), "false");

  // 2. Static CSS cascade/specificity & WCAG AA contract + 25-role ARSENAL clinical policy parity.
  const styleCss = readFileSync(new URL("../src/style.css", import.meta.url), "utf8");
  const hwStart = styleCss.indexOf(".hw-overlay {");
  assert.ok(hwStart > 0, "Expected .hw-overlay block in style.css");
  const hwCss = styleCss.slice(hwStart);
  assert.doesNotMatch(hwCss, /:where\(\.hw-overlay\s+(button|input|select)/, "Zero-specificity :where() loses to global button/input rules");
  assert.match(hwCss, /\.hw-overlay button\s*\{[^}]*color:\s*inherit[^}]*background-color:\s*transparent[^}]*border:\s*0/s);
  for (const btnSel of [
    "\\.hw-overlay \\.hw-back-btn",
    "\\.hw-overlay \\.hw-filter-btn",
    "\\.hw-overlay \\.hw-role",
    "\\.hw-overlay \\.hw-btn-new",
    "\\.hw-overlay \\.hw-seg button",
    "\\.hw-overlay \\.hw-add button",
    "\\.hw-overlay \\.hw-inv-row",
    "\\.hw-overlay \\.hw-copy-btn",
  ]) {
    assert.match(hwCss, new RegExp(`${btnSel}\\b[^}]*\\{`), `Expected .hw-overlay scoped base rule for ${btnSel}`);
    assert.match(hwCss, new RegExp(`${btnSel}:hover`), `Expected (0,3,0)+ :hover rule beating global button:hover:not(:disabled) for ${btnSel}`);
    assert.match(hwCss, new RegExp(`${btnSel}:active`), `Expected (0,3,0)+ :active rule beating global button:active:not(:disabled) for ${btnSel}`);
  }
  assert.match(hwCss, /\.hw-overlay \.hw-inv-row\s*\{[^}]*color:\s*var\(--hw-on-graphite\)[^}]*background-color:\s*transparent/s);
  assert.match(hwCss, /--hw-ink-3:\s*#606A78/);
  assert.match(hwCss, /--hw-on-graphite-3:\s*#828C9C/);
  assert.doesNotMatch(hwCss, /\.hw-yaml-line::before\s*\{[^}]*opacity:\s*0\.6/s, "YAML line-number gutter must not dim with opacity: 0.6");
  assert.match(hwCss, /pre\.hw-yaml \.hw-yaml-line\.is-fresh[^{]*\{[^}]*color:\s*#B8C4D4[^}]*opacity:\s*1/s);
  assert.match(hwCss, /pre\.hw-yaml \.hw-yaml-line\.is-fresh::before[^{]*\{[^}]*color:\s*#B8C4D4[^}]*opacity:\s*1/s);
  assert.match(hwCss, /pre\.hw-yaml \.hw-yaml-line\.is-fresh \.hw-yc[^{]*\{[^}]*color:\s*#B8C4D4[^}]*opacity:\s*1/s);
  assert.doesNotMatch(hwCss, /text-transform:\s*uppercase/i);
  assert.doesNotMatch(hwCss, /linear-gradient|radial-gradient/i);
  assert.doesNotMatch(hwCss, /border-radius:\s*(999|100)px/);
  assert.doesNotMatch(hwCss, /\.hw-(grid|pill)\b/);

  assert.equal(ARSENAL.length, 25);
  assert.equal(new Set(ARSENAL.map((r) => r.id)).size, 25);
  assert.equal(new Set(ARSENAL.map((r) => r.hid)).size, 25);
  const toolIds = new Set(WIZARD_TOOLS.map((tool) => tool.id));
  const recipientSet = new Set(FALLBACK_RECIPIENTS);
  const filterCounts = { radiologist: 0, ordering: 0, nppa: 0, tech: 0, navigation: 0 };
  for (const role of ARSENAL) {
    filterCounts[FAMILY_FILTER[role.family]]++;
    assert.ok(MODEL_BACKENDS[role.model], `Unknown model for ${role.id}`);
    assert.equal(role.esc.length, 3, `Expected 3 escalation rules for ${role.id}`);
    for (const toolId of role.tools) assert.ok(toolIds.has(toolId), `Unknown tool ${toolId} in ${role.id}`);
    for (const [trig, mins, to] of role.esc) {
      assert.ok(mins >= 1, `Escalation timeout must be >= 1 for ${role.id}`);
      assert.ok(recipientSet.has(to), `Unknown fallback recipient ${to} in ${role.id}`);
      assert.doesNotMatch(trig, /\u2014/);
    }
    assert.doesNotMatch(role.name + " " + role.scope, /\u2014/);
    if (role.family === "md-do" || role.family === "np-pa") {
      assert.doesNotMatch(role.scope, /^Acknowledges\b/i, `${role.id} scope must not claim the agent itself acknowledges findings`);
    }
    if (role.family === "radiologist") {
      assert.ok(role.tools.includes("dicomweb") && role.tools.includes("guideline-lookup") && role.tools.includes("draft-report"), `Radiologist parity for ${role.id}`);
      for (const forbidden of ["fhir-read", "hl7-orm", "scheduling", "draft-orders"]) {
        assert.equal(role.tools.includes(forbidden), false, `Radiologist ${role.id} must maintain asymmetric isolation (no ${forbidden})`);
      }
    } else {
      assert.equal(role.tools.includes("draft-report"), false, `Non-radiologist ${role.id} must not enable draft-report`);
      if (role.family === "rad-tech") {
        assert.ok(role.tools.includes("fhir-read"), `Rad-tech ${role.id} must enable fhir-read`);
      } else {
        assert.equal(role.tools.includes("dicomweb"), false, `Clinical/access role ${role.id} must not enable diagnostic dicomweb`);
        if (role.family === "scheduler") {
          assert.equal(role.tools.includes("fhir-read"), false, `Scheduler ${role.id} must not enable fhir-read`);
        }
      }
    }
  }
  assert.deepEqual(filterCounts, { radiologist: 6, ordering: 5, nppa: 5, tech: 4, navigation: 5 });
  assert.equal(WIRE_INVARIANTS.length, 4);
  assert.ok(FALLBACK_RECIPIENTS.includes("Covering Clinician"));
  const rail911 = WIRE_INVARIANTS.find((inv) => inv.id === "zero-ai-911");
  assert.match(`${rail911.noteBefore}${rail911.noteEmphasis}${rail911.noteAfter}`, /Call 911/);

  // 3. Open full-viewport Impeccable v4 Role-Harness Wizard overlay and verify top bar chrome.
  const wizardBtn = mounted.byTestId("stage-harness-wizard-btn");
  assert.ok(wizardBtn);
  flushSync(() => Simulate.click(wizardBtn));
  const modal = mounted.byTestId("harness-wizard-modal");
  assert.ok(modal);
  assert.match(modal.getAttribute("class") ?? "", /\bhw-overlay\b/);
  assert.equal(modal.getAttribute("role"), "dialog");
  assert.equal(modal.getAttribute("aria-modal"), "true");

  const closeBtn = mounted.byTestId("harness-wizard-close");
  assert.ok(closeBtn);
  assert.match(closeBtn.text, /Back to Live Stage/);
  const topBar = mounted.byTestId("hw-top");
  assert.ok(topBar);
  const markImg = [...topBar.descendants()].find((n) => n.tagName === "IMG" && n.getAttribute("src") === "/mark.svg");
  assert.ok(markImg, "Expected /mark.svg inside wizard top bar");
  assert.match(topBar.text, /Hilum/);
  assert.match(topBar.text, /Role-Harness Wizard/);

  // 4. Left Role Directory: 25 built-in roles, family filter (6 -> 25), search ("adrenal" -> empty state -> clear), and selection.
  const roleButtons = () => mounted.all((n) => n.getAttribute("data-testid")?.startsWith("arsenal-role-"));
  const dirCount = mounted.find((n) => n.tagName === "SMALL" && n.getAttribute("aria-live") === "polite");
  assert.ok(dirCount, "Expected aria-live=polite count in Role directory header");
  assert.equal(dirCount.text, "25 built-in");
  assert.equal(roleButtons().length, 25);
  assert.equal(mounted.byTestId("arsenal-role-radiologist.abdominal").getAttribute("aria-current"), "true");

  // Built-in radiologist role must disable forbidden ordering/EHR tools and block toggling them into YAML.
  for (const forbiddenId of ["fhir-read", "hl7-orm", "scheduling", "draft-orders"]) {
    const cb = [...mounted.byTestId("tool-row-" + forbiddenId).descendants()].find((n) => n.tagName === "INPUT");
    assert.ok(cb, `Expected checkbox for ${forbiddenId}`);
    assert.equal(cb.disabled, true, `Radiologist role must disable forbidden tool ${forbiddenId}`);
    flushSync(() => Simulate.change(cb, { target: { checked: true } }));
    assert.equal(cb.checked, false, `Forbidden tool ${forbiddenId} must not become checked on radiologist role`);
  }
  const radYaml = mounted.byTestId("yaml-preview").text;
  for (const forbiddenYaml of ["fhir.r4.read", "hl7v2.orm_oru", "fhir.r4.slot", "order.draft_and_instructions"]) {
    assert.equal(radYaml.includes(forbiddenYaml), false, `Radiologist YAML must never emit ${forbiddenYaml}`);
  }

  flushSync(() => Simulate.click(mounted.byTestId("harness-filter-radiologist")));
  assert.equal(mounted.byTestId("harness-filter-radiologist").getAttribute("aria-pressed"), "true");
  assert.equal(roleButtons().length, 6);
  assert.equal(dirCount.text, "6 built-in");

  flushSync(() => Simulate.click(mounted.byTestId("harness-filter-all")));
  assert.equal(mounted.byTestId("harness-filter-all").getAttribute("aria-pressed"), "true");
  assert.equal(roleButtons().length, 25);

  const search = mounted.byTestId("harness-arsenal-search");
  flushSync(() => Simulate.change(search, { target: { value: "adrenal" } }));
  assert.equal(roleButtons().length, 1);
  assert.ok(mounted.byTestId("arsenal-role-radiologist.abdominal"));

  flushSync(() => Simulate.change(search, { target: { value: "zzzz-nonexistent" } }));
  assert.equal(roleButtons().length, 0);
  assert.equal(dirCount.text, "0 built-in");
  assert.ok(mounted.find((n) => n.getAttribute("class") === "hw-roles-empty"));

  flushSync(() => Simulate.change(search, { target: { value: "" } }));
  assert.equal(roleButtons().length, 25);

  const edRoleBtn = mounted.byTestId("arsenal-role-md-do.ed");
  assert.ok(edRoleBtn);
  flushSync(() => Simulate.click(edRoleBtn));
  assert.equal(edRoleBtn.getAttribute("aria-current"), "true");
  assert.equal(mounted.byTestId("arsenal-role-radiologist.abdominal").getAttribute("aria-current"), "false");
  assert.equal(mounted.byTestId("active-role-title").text, "Physician · Emergency Medicine");
  assert.equal(mounted.byTestId("active-harness-id").text, "ord.ed");
  assert.match(mounted.byTestId("yaml-preview").text, /id: ord\.ed/);
  assert.match(mounted.byTestId("yaml-preview").text, /backend: foundry_commercial/);
  for (const forbiddenId of ["dicomweb", "draft-report"]) {
    const cb = [...mounted.byTestId("tool-row-" + forbiddenId).descendants()].find((n) => n.tagName === "INPUT");
    assert.equal(cb.disabled, true, `Ordering clinician role must disable ${forbiddenId}`);
  }

  // 5. Custom role harness creation: custom · draft, YAML 1.2 escaping, 01 backend, 02 tools/empty/Enter/dedupe, 03 Backspace/clamp, SHA-256 & copy.
  const customBtn = mounted.byTestId("btn-custom-harness");
  assert.equal(customBtn.getAttribute("aria-pressed"), "false");
  flushSync(() => Simulate.click(customBtn));
  assert.equal(customBtn.getAttribute("aria-pressed"), "true");
  const bench = mounted.byTestId("hw-bench");
  assert.ok(bench);
  assert.match(bench.getAttribute("class") ?? "", /\bis-custom\b/);
  assert.match(bench.text, /custom · draft/);
  assert.equal(roleButtons().some((b) => b.getAttribute("aria-current") === "true"), false);

  const nameInput = mounted.byTestId("field-display-name");
  const scopeInput = mounted.byTestId("field-role-scope");
  // Verify YAML 1.2 scalar escaping for quotes and backslashes before setting final custom identity.
  flushSync(() => Simulate.change(nameInput, { target: { value: 'IR "STAT" \\ Liaison' } }));
  assert.ok(mounted.byTestId("yaml-preview").text.includes('role: "IR \\"STAT\\" \\\\ Liaison"'));

  flushSync(() => Simulate.change(nameInput, { target: { value: "Thoracic Nurse Navigator" } }));
  flushSync(() => Simulate.change(scopeInput, { target: { value: "Coordinates lung nodule follow-up and biopsy prep." } }));
  assert.equal(mounted.byTestId("active-harness-id").text, "custom.thoracic_nurse_navigator");

  // 01 Model backend: foundry -> custom + endpoint edit.
  flushSync(() => Simulate.click(mounted.byTestId("model-seg-foundry")));
  assert.equal(mounted.byTestId("model-seg-foundry").getAttribute("aria-pressed"), "true");
  assert.match(mounted.byTestId("yaml-preview").text, /backend: foundry_commercial/);

  flushSync(() => Simulate.click(mounted.byTestId("model-seg-custom")));
  assert.equal(mounted.byTestId("model-seg-custom").getAttribute("aria-pressed"), "true");
  const endpointInput = mounted.byTestId("field-custom-endpoint");
  assert.ok(endpointInput);
  flushSync(() => Simulate.change(endpointInput, { target: { value: "https://vllm.hospital.internal:8443/v1" } }));

  // 02 Capabilities: unchecking all emits typed `tools: []`, checkbox toggles, blank rejection, Enter-to-add & deduplication.
  const fhirCheckbox = [...mounted.byTestId("tool-row-fhir-read").descendants()].find((n) => n.tagName === "INPUT");
  const pagerCheckbox = [...mounted.byTestId("tool-row-pager").descendants()].find((n) => n.tagName === "INPUT");
  assert.ok(fhirCheckbox && pagerCheckbox);
  flushSync(() => Simulate.change(fhirCheckbox, { target: { checked: false } }));
  flushSync(() => Simulate.change(pagerCheckbox, { target: { checked: false } }));
  assert.match(mounted.byTestId("yaml-preview").text, /tools: \[\]/);
  flushSync(() => Simulate.change(fhirCheckbox, { target: { checked: true } }));

  const schedCheckbox = [...mounted.byTestId("tool-row-scheduling").descendants()].find((n) => n.tagName === "INPUT");
  assert.ok(schedCheckbox);
  flushSync(() => Simulate.change(schedCheckbox, { target: { checked: true } }));
  assert.match(mounted.byTestId("yaml-preview").text, /fhir\.r4\.slot/);
  assert.doesNotMatch(mounted.byTestId("yaml-preview").text, /paging\.secure/);

  const customToolInput = mounted.byTestId("custom-tool-input");
  const toolsBeforeBlank = mounted.all((n) => n.getAttribute("data-testid")?.startsWith("tool-row-")).length;
  flushSync(() => Simulate.change(customToolInput, { target: { value: "   " } }));
  flushSync(() => Simulate.click(mounted.byTestId("add-tool-btn")));
  assert.equal(mounted.all((n) => n.getAttribute("data-testid")?.startsWith("tool-row-")).length, toolsBeforeBlank);

  flushSync(() => Simulate.change(customToolInput, { target: { value: "Contrast allergy registry" } }));
  flushSync(() => Simulate.keyDown(customToolInput, { key: "Enter" }));
  assert.ok(mounted.byTestId("tool-row-x-contrast_allergy_registry"));
  assert.equal(customToolInput.value, "");
  // Duplicate submission via button must not duplicate DOM row or YAML entry.
  flushSync(() => Simulate.change(customToolInput, { target: { value: "Contrast allergy registry" } }));
  flushSync(() => Simulate.click(mounted.byTestId("add-tool-btn")));
  assert.equal(mounted.all((n) => n.getAttribute("data-testid") === "tool-row-x-contrast_allergy_registry").length, 1);

  // 03 Escalation: Backspace empty-draft allowed without snap-to-1 trap, YAML clamps safely, blur commits, then valid edit.
  const escMin0 = mounted.byTestId("esc-min-0");
  const escTo0 = mounted.byTestId("esc-to-0");
  flushSync(() => Simulate.change(escMin0, { target: { value: "" } }));
  assert.equal(escMin0.value, "", "Clearing timeout with Backspace must stay empty while typing");
  assert.match(mounted.byTestId("yaml-preview").text, /after_min: 1,/);
  flushSync(() => Simulate.blur(escMin0));
  assert.equal(escMin0.value, "1", "Blurring empty timeout must commit clamped 1");
  flushSync(() => Simulate.change(escMin0, { target: { value: "-5" } }));
  assert.equal(escMin0.value, "1");
  flushSync(() => Simulate.change(escMin0, { target: { value: "45" } }));
  flushSync(() => Simulate.change(escTo0, { target: { value: "On-call Radiologist" } }));

  const yamlEl = mounted.byTestId("yaml-preview");
  assert.equal(yamlEl.getAttribute("aria-live"), null, "35-line YAML preview must not flood screen readers with aria-live");
  const liveYamlText = yamlEl.text;
  assert.match(liveYamlText, /id: custom\.thoracic_nurse_navigator/);
  assert.match(liveYamlText, /role: "Thoracic Nurse Navigator"/);
  assert.match(liveYamlText, /kind: custom/);
  assert.match(liveYamlText, /scope: "Coordinates lung nodule follow-up and biopsy prep\."/);
  assert.match(liveYamlText, /backend: custom_endpoint/);
  assert.match(liveYamlText, /endpoint: "https:\/\/vllm\.hospital\.internal:8443\/v1"/);
  assert.match(liveYamlText, /fhir\.r4\.slot/);
  assert.equal((liveYamlText.match(/custom\.contrast_allergy_registry/g) ?? []).length, 1);
  assert.match(liveYamlText, /"on": task_not_accepted, after_min: 45, to: on_call_radiologist/);
  assert.match(liveYamlText, /wire_invariants:\s+# locked, immutable/);
  assert.match(liveYamlText, /audit: \{ envelopes: ed25519, chain: sha256_append_only \}/);

  flushSync(() => Simulate.click(mounted.byTestId("copy-yaml-btn")));
  await flush();
  assert.equal(copied.length, 1);
  assert.doesNotMatch(copied[0], /^([ ]*)[a-z0-9_]+:[ \t]+[^#\s][^\n]*\n\1  - /m, "YAML key before block sequence must not carry a scalar value");
  const domYamlLines = [...yamlEl.descendants()]
    .filter((n) => (n.getAttribute("class") ?? "").split(/\s+/).includes("hw-yaml-line"))
    .map((n) => n.text);
  assert.equal(domYamlLines.join("\n"), copied[0], "Rendered .hw-yaml-line DOM text must match copied YAML byte-for-byte");
  assert.match(copied[0], /harness:/);
  assert.match(copied[0], /id: custom\.thoracic_nurse_navigator/);
  assert.match(copied[0], /backend: custom_endpoint/);
  assert.match(copied[0], /custom\.contrast_allergy_registry/);
  assert.match(copied[0], /\{ "on": task_not_accepted, after_min: 45, to: on_call_radiologist \}/);
  assert.doesNotMatch(copied[0], /\{ on:/, 'Escalation key "on" must be quoted so YAML 1.1 parsers keep string key');
  assert.match(copied[0], /wire_invariants:\s+# locked, immutable/);
  assert.match(copied[0], /human_click_required/);
  assert.match(copied[0], /zero_raw_result_disclosure/);
  assert.match(copied[0], /ed25519_envelopes_sha256_audit_chain/);
  assert.match(copied[0], /zero_ai_911_rail/);
  assert.match(copied[0], /audit: \{ envelopes: ed25519, chain: sha256_append_only \}/);

  const shaFor = async (text) => {
    const buf = await globalThis.crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
    const hex = Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");
    return `sha256 · ${hex.slice(0, 4)}...${hex.slice(-4)}`;
  };
  const digestBefore = mounted.byTestId("yaml-digest").text;
  assert.equal(digestBefore, await shaFor(copied[0]));

  // Live SHA-256 recalculation on edit + custom->built-in switch isolation (custom capability must not bleed into built-in role).
  flushSync(() => Simulate.change(escMin0, { target: { value: "60" } }));
  await flush();
  const digestAfter = mounted.byTestId("yaml-digest").text;
  assert.notEqual(digestAfter, digestBefore);
  assert.equal(digestAfter, await shaFor(copied[0].replace("after_min: 45", "after_min: 60")));

  flushSync(() => Simulate.click(mounted.byTestId("arsenal-role-radiologist.abdominal")));
  assert.equal(mounted.byTestId("tool-row-x-contrast_allergy_registry"), undefined, "Custom capability must not bleed into built-in role");
  assert.doesNotMatch(mounted.byTestId("yaml-preview").text, /custom\.contrast_allergy_registry/);
  assert.doesNotMatch(mounted.byTestId("yaml-preview").text, /order\.draft_and_instructions/);
  // Adding then unchecking a custom capability on a built-in role must stay unchecked after switching away and returning.
  flushSync(() => Simulate.change(mounted.byTestId("custom-tool-input"), { target: { value: "Tumor board feed" } }));
  flushSync(() => Simulate.click(mounted.byTestId("add-tool-btn")));
  const radExtraCb = [...mounted.byTestId("tool-row-x-tumor_board_feed").descendants()].find((n) => n.tagName === "INPUT");
  assert.equal(radExtraCb.checked, true);
  flushSync(() => Simulate.change(radExtraCb, { target: { checked: false } }));
  assert.equal(radExtraCb.checked, false);
  assert.doesNotMatch(mounted.byTestId("yaml-preview").text, /custom\.tumor_board_feed/);
  flushSync(() => Simulate.click(mounted.byTestId("arsenal-role-md-do.ed")));
  flushSync(() => Simulate.click(mounted.byTestId("arsenal-role-radiologist.abdominal")));
  const radExtraAfter = [...mounted.byTestId("tool-row-x-tumor_board_feed").descendants()].find((n) => n.tagName === "INPUT");
  assert.equal(radExtraAfter.checked, false, "Unchecked custom capability must stay unchecked on role return");
  assert.doesNotMatch(mounted.byTestId("yaml-preview").text, /custom\.tumor_board_feed/);
  flushSync(() => Simulate.click(customBtn));
  assert.ok(mounted.byTestId("tool-row-x-contrast_allergy_registry"), "Returning to custom mode preserves custom-scoped capability");
  const customExtraCb = [...mounted.byTestId("tool-row-x-contrast_allergy_registry").descendants()].find((n) => n.tagName === "INPUT");
  assert.equal(customExtraCb.checked, true);
  flushSync(() => Simulate.change(customExtraCb, { target: { checked: false } }));
  flushSync(() => Simulate.click(mounted.byTestId("arsenal-role-radiologist.abdominal")));
  flushSync(() => Simulate.click(customBtn));
  const customExtraAfter = [...mounted.byTestId("tool-row-x-contrast_allergy_registry").descendants()].find((n) => n.tagName === "INPUT");
  assert.equal(customExtraAfter.checked, false, "Unchecked custom-mode capability must stay unchecked after role round-trip");
  assert.doesNotMatch(mounted.byTestId("yaml-preview").text, /custom\.contrast_allergy_registry/);

  Object.defineProperty(globalThis.navigator, "clipboard", {
    configurable: true,
    value: { writeText: async () => { throw new Error("denied"); } },
  });
  flushSync(() => Simulate.click(mounted.byTestId("copy-yaml-btn")));
  await flush();
  assert.equal(mounted.byTestId("copy-yaml-btn").text, "Copy unavailable");

  // 6. Right rail: 4 Immutable wire invariants expand on click & focus; zero deprecated card-grid/pill/Can-do artifacts.
  const wireRail = mounted.byTestId("hw-wire");
  assert.ok(wireRail);
  const invariantIds = ["human-click", "raw-result", "ed25519", "zero-ai-911"];
  for (const invId of invariantIds) {
    const invBtn = mounted.byTestId("invariant-" + invId);
    assert.ok(invBtn, "Expected invariant-" + invId);
    assert.equal(invBtn.getAttribute("aria-expanded"), "false");
    assert.match(invBtn.text, /Immutable/);
  }
  const firstInv = mounted.byTestId("invariant-human-click");
  flushSync(() => Simulate.click(firstInv));
  assert.equal(firstInv.getAttribute("aria-expanded"), "true");
  flushSync(() => Simulate.click(firstInv));
  assert.equal(firstInv.getAttribute("aria-expanded"), "false");

  const thirdInv = mounted.byTestId("invariant-ed25519");
  flushSync(() => Simulate.focus(thirdInv));
  assert.equal(thirdInv.getAttribute("aria-expanded"), "true");
  flushSync(() => Simulate.blur(thirdInv));
  assert.equal(thirdInv.getAttribute("aria-expanded"), "false");

  assert.doesNotMatch(modal.text, /Can do/i);
  assert.doesNotMatch(modal.text, /Never does/i);
  assert.equal(
    mounted.all((n) => (n.getAttribute("class") ?? "").split(/\s+/).includes("hw-grid")).length,
    0,
    "Deprecated .hw-grid must not exist",
  );
  assert.equal(
    mounted.all((n) => (n.getAttribute("class") ?? "").split(/\s+/).includes("hw-pill")).length,
    0,
    "Deprecated .hw-pill must not exist",
  );

  // 7. StageView digit shortcuts must not leak while wizard is open; close via Back to Live Stage & Escape preserves iframes & solo state.
  for (const k of ["1", "2", "3", "0"]) {
    const ev = new Event("keydown", { cancelable: true });
    ev.key = k;
    ev.code = `Digit${k}`;
    flushSync(() => window.dispatchEvent(ev));
  }
  assert.equal(mounted.byTestId("stage-toggle-clinician").getAttribute("aria-pressed"), "false");

  flushSync(() => Simulate.click(closeBtn));
  assert.equal(mounted.byTestId("harness-wizard-modal"), undefined);
  assert.equal(mounted.byTestId("stage-toggle-clinician").getAttribute("aria-pressed"), "false");
  assert.deepEqual(mounted.all((n) => n.tagName === "IFRAME"), iframesBefore);

  flushSync(() => Simulate.click(wizardBtn));
  assert.ok(mounted.byTestId("harness-wizard-modal"));
  const esc = new Event("keydown", { cancelable: true });
  esc.key = "Escape";
  flushSync(() => window.dispatchEvent(esc));
  assert.equal(mounted.byTestId("harness-wizard-modal"), undefined);
  assert.equal(mounted.byTestId("stage-toggle-clinician").getAttribute("aria-pressed"), "false", "Escape in wizard must not reset solo");
  assert.deepEqual(mounted.all((n) => n.tagName === "IFRAME"), iframesBefore);
});

test("EXPIRED Category 1 threads stay visibly urgent and actionable in AgentWire without rendering Critical · thread closed", () => {
  const cat1Finding = {
    message_id: "f-cat1-exp",
    thread_id: threadId,
    type: "finding",
    sender: sender("radiologist", "human"),
    body: { category: 1, summary: "Massive pulmonary embolism" },
  };
  const openProp = proposal("cat1-prop", "ordering_provider");
  const expiredCat1Thread = {
    thread_id: threadId,
    accession: "SYN-ACC-B001",
    scenario_id: "critical.two-party",
    patient_ref: "Patient/syn-patient-caseb",
    category: 1,
    state: "EXPIRED",
    open_gates: [],
    participants: [],
    updated_at: "2026-12-01T10:00:00Z",
  };
  const reported = [];
  const snapshot = {
    thread: expiredCat1Thread,
    messages: [cat1Finding, openProp],
    verified: {},
    traces: new Map(),
    orderHashes: {},
    signedOrders: [],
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
        onStats: (s) => reported.push(s),
        onStatus: () => {},
      }),
    ),
  );
  try {
    const alert = mounted.find((n) => n.getAttribute("role") === "alert");
    assert.ok(alert, "EXPIRED Cat 1 thread must render urgent role=alert banner");
    assert.match(alert.text, /Critical/);
    assert.match(alert.text, /Massive pulmonary embolism/);
    assert.doesNotMatch(mounted.container.text, /Critical · thread closed/);
    assert.equal(reported.at(-1)?.closed, false);
    assert.equal(reported.at(-1)?.breakthroughId, cat1Finding.message_id);

    const optBtn = mounted.find((n) => n.tagName === "BUTTON" && n.text.includes("Confirm cat1-prop"));
    assert.ok(optBtn);
    assert.equal(optBtn.disabled, false, "OptionCard must remain enabled on EXPIRED Cat 1 thread");
    const noteInput = mounted.find((n) => n.tagName === "INPUT" && n.getAttribute("aria-label") === "Direct note to thread");
    assert.equal(noteInput.disabled, false, "Interject note input must remain enabled on EXPIRED Cat 1 thread");

    // Even when a Cat 1 finding is acknowledged on an EXPIRED Cat 1 thread, another open Cat 1 obligation
    // (symptom_report) keeps it urgently active via receiptGate; once all are acknowledged it shows acknowledged, never closed.
    const ackFinding = {
      message_id: "ack-f1",
      thread_id: threadId,
      type: "status",
      sender: { role: "ordering_provider", actor_type: "human", participant_id: "demo-provider" },
      body: { code: "acknowledged", target_message_id: cat1Finding.message_id },
    };
    const symptom = {
      message_id: "sym-cat1",
      thread_id: threadId,
      type: "symptom_report",
      sender: { role: "patient", actor_type: "human", participant_id: "demo-patient" },
      body: { text: "Chest tightness", possible_red_flag: true },
    };
    const stillPendingHtml = renderToStaticMarkup(
      createElement(
        Snapshot.Provider,
        { value: { ...snapshot, messages: [cat1Finding, ackFinding, symptom] } },
        createElement(AgentWire, {
          threadId,
          caseLabel: "Case B",
          token: "tok",
          tokenFor: async () => "tok",
          mode: "between",
          casesRead: 1,
          exchanges: 0,
          display: "inline",
          open: true,
          canDock: true,
          onCollapse: () => {},
          onDock: () => {},
          policy: "ACR",
          onStats: () => {},
          onStatus: () => {},
        }),
      ),
    );
    assert.match(stillPendingHtml, /role="alert"[^>]*><strong>Critical<\/strong>/);
    assert.doesNotMatch(stillPendingHtml, /Critical · thread closed/);

    const unverifiedAckHtml = renderToStaticMarkup(
      createElement(
        Snapshot.Provider,
        { value: { ...snapshot, messages: [cat1Finding, ackFinding] } },
        createElement(AgentWire, {
          threadId,
          caseLabel: "Case B",
          token: "tok",
          tokenFor: async () => "tok",
          mode: "between",
          casesRead: 1,
          exchanges: 0,
          display: "inline",
          open: true,
          canDock: true,
          onCollapse: () => {},
          onDock: () => {},
          policy: "ACR",
          onStats: () => {},
          onStatus: () => {},
        }),
      ),
    );
    assert.match(unverifiedAckHtml, /Critical · verifying receipt/);
    assert.doesNotMatch(unverifiedAckHtml, /Critical · acknowledged/);
    assert.doesNotMatch(unverifiedAckHtml, /Critical · thread closed/);

    const failedAckHtml = renderToStaticMarkup(
      createElement(
        Snapshot.Provider,
        {
          value: {
            ...snapshot,
            messages: [cat1Finding, ackFinding],
            ack: ackFinding.message_id,
            error: "Receipt could not be verified.",
          },
        },
        createElement(AgentWire, {
          threadId,
          caseLabel: "Case B",
          token: "tok",
          tokenFor: async () => "tok",
          mode: "between",
          casesRead: 1,
          exchanges: 0,
          display: "inline",
          open: true,
          canDock: true,
          onCollapse: () => {},
          onDock: () => {},
          policy: "ACR",
          onStats: () => {},
          onStatus: () => {},
        }),
      ),
    );
    assert.match(failedAckHtml, /Critical · receipt unverified/);
    assert.doesNotMatch(failedAckHtml, /Critical · acknowledged/);

    const ackedHtml = renderToStaticMarkup(
      createElement(
        Snapshot.Provider,
        {
          value: {
            ...snapshot,
            messages: [cat1Finding, ackFinding],
            ack: ackFinding.message_id,
            text: "Cat 1 · Dr. Elena Rostova, MD",
          },
        },
        createElement(AgentWire, {
          threadId,
          caseLabel: "Case B",
          token: "tok",
          tokenFor: async () => "tok",
          mode: "between",
          casesRead: 1,
          exchanges: 0,
          display: "inline",
          open: true,
          canDock: true,
          onCollapse: () => {},
          onDock: () => {},
          policy: "ACR",
          onStats: () => {},
          onStatus: () => {},
        }),
      ),
    );
    assert.match(ackedHtml, /Critical · acknowledged/);
    assert.doesNotMatch(ackedHtml, /Critical · thread closed/);

    // Contrast: a terminally CLOSED Cat 1 thread renders "Critical · thread closed" and disables actions.
    const closedHtml = renderToStaticMarkup(
      createElement(
        Snapshot.Provider,
        { value: { ...snapshot, thread: { ...expiredCat1Thread, state: "CLOSED" } } },
        createElement(AgentWire, {
          threadId,
          caseLabel: "Case B",
          token: "tok",
          tokenFor: async () => "tok",
          mode: "between",
          casesRead: 1,
          exchanges: 0,
          display: "inline",
          open: true,
          canDock: true,
          onCollapse: () => {},
          onDock: () => {},
          policy: "ACR",
          onStats: () => {},
          onStatus: () => {},
        }),
      ),
    );
    assert.match(closedHtml, /Critical · thread closed/);
  } finally {
    mounted.unmount();
  }
});

test("AgentWire stale feed keeps clinical data visible with role=status note, makes all consequential actions read-only, and recovers cleanly", async (t) => {
  // Load AgentWire and receiptVerification against the real sync.ts useFeed so polling failures set feed.error end-to-end.
  const baseHooks = registerAppHooks();
  const realSyncHook = registerHooks({
    resolve(specifier, context, nextResolve) {
      if (context.parentURL?.endsWith("?real-sync") && specifier === "./receiptVerification") {
        return nextResolve(new URL("../src/receiptVerification.ts?real-sync", import.meta.url).href, context);
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.endsWith("AgentWire.tsx?real-sync")) {
        const cleanUrl = url.replace("?real-sync", "");
        const { outputText } = ts.transpileModule(readFileSync(new URL(cleanUrl), "utf8"), {
          compilerOptions: {
            target: ts.ScriptTarget.ES2022,
            module: ts.ModuleKind.ESNext,
            jsx: ts.JsxEmit.ReactJSX,
          },
        });
        return { format: "module", source: outputText, shortCircuit: true };
      }
      return nextLoad(url, context);
    },
  });
  let LiveAgentWire;
  try {
    ({ AgentWire: LiveAgentWire } = await import("../src/AgentWire.tsx?real-sync"));
  } finally {
    realSyncHook.deregister();
    baseHooks.deregister();
  }

  const prevSetTimeout = window.setTimeout;
  const prevClearTimeout = window.clearTimeout;
  const scheduled = [];
  window.setTimeout = (fn, ms) => {
    const id = scheduled.length + 1;
    scheduled.push({ id, fn, ms, cleared: false, ran: false });
    return id;
  };
  window.clearTimeout = (id) => {
    const item = scheduled.find((s) => s.id === id);
    if (item) item.cleared = true;
  };
  t.after(() => {
    window.setTimeout = prevSetTimeout;
    window.clearTimeout = prevClearTimeout;
  });

  const prevWebSocket = globalThis.WebSocket;
  globalThis.WebSocket = class {
    close() {}
  };
  t.after(() => {
    globalThis.WebSocket = prevWebSocket;
  });

  const makeSigner = (kid) => {
    const { privateKey, publicKey } = generateKeyPairSync("ed25519");
    const jwk = { ...publicKey.export({ format: "jwk" }), kid };
    const header = Buffer.from(canonicalizeJcs({ alg: "EdDSA", kid })).toString("base64url");
    return {
      jwk,
      wrap(m) {
        const payload = Buffer.from(canonicalizeJcs(m)).toString("base64url");
        const sig = sign(null, Buffer.from(`${header}.${payload}`), privateKey).toString("base64url");
        return { ...m, signature: { alg: "EdDSA", kid, jws: `${header}..${sig}` } };
      },
    };
  };
  const agentSigner = makeSigner("stale-wire-agent");
  const humanSigner = makeSigner("stale-wire-human");

  const staleTid = "stale-wire-tid";
  const orderKey = "adrenal_mri_or_ct_followup";
  const prepKey = "adrenal_ct_washout";
  const srType = "Service" + "Request";
  const draftRef = `${srType}/syn-stale-order/_history/1`;
  const draftBody = {
    order_key: orderKey,
    fhir_draft_ref: draftRef,
    display: "Adrenal MRI follow-up",
    status: "draft",
    intent: "proposal",
    resource_type: srType,
    cautions: [],
  };
  const orderHash = await computeSubjectHash(draftBody);
  const orderGate = { gate_type: "order_draft", target_id: orderKey, subject_hash: orderHash };

  const studyUid = "2.25.339812623941248221255554995207735409444";
  const discSummary = "Stable incidental nodule; awaiting clinician release.";
  const discRefs = ["DiagnosticReport/syn-dr-c-prior"];
  const discHash = await computeSubjectHash({
    version: 1,
    study_instance_uid: studyUid,
    text: discSummary,
    source_refs: discRefs,
  });
  const discGate = { gate_type: "disclosure", target_id: "disclosure:" + studyUid, subject_hash: discHash };

  const liveThread = {
    thread_id: staleTid,
    accession: "SYN-ACC-C001",
    scenario_id: "followup.incidental",
    patient_ref: "Patient/syn-patient-casec",
    category: 3,
    state: "ACKNOWLEDGED",
    open_gates: [orderGate, discGate],
    participants: [],
    updated_at: "2026-12-01T10:00:00Z",
  };
  const clinicianSender = { role: "ordering_provider", actor_type: "human", participant_id: "demo-provider" };
  const agentSender = { role: "ordering_provider", actor_type: "agent", participant_id: "provider-agent" };
  const radSender = { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" };

  const events = [
    humanSigner.wrap({
      message_id: "st-finding",
      thread_id: staleTid,
      type: "finding",
      sender: radSender,
      body: { category: 3, summary: "Incidental adrenal nodule" },
    }),
    humanSigner.wrap({
      message_id: "st-ack",
      thread_id: staleTid,
      type: "status",
      sender: clinicianSender,
      body: { code: "acknowledged", target_message_id: "st-finding" },
    }),
    agentSigner.wrap({
      message_id: "st-draft",
      thread_id: staleTid,
      type: "order_draft",
      sender: agentSender,
      body: draftBody,
    }),
    agentSigner.wrap({
      message_id: "st-sign-card",
      thread_id: staleTid,
      type: "proposal",
      sender: agentSender,
      body: {
        proposal_type: "provider_sign_recommended_order",
        summary: "Sign recommended MRI",
        details: {
          ...orderGate,
          prompt_kind: "provider_sign_recommended_order",
          option_a: "Sign Order",
          order_key_a: orderKey,
          recommended_order_key: orderKey,
          fhir_draft_ref: draftRef,
        },
      },
    }),
    agentSigner.wrap({
      message_id: "st-option-card",
      thread_id: staleTid,
      type: "proposal",
      sender: sender("technologist", "agent"),
      body: {
        proposal_type: "coordination",
        summary: "Confirm scan slot",
        context_items: [address("ordering_provider")],
        details: { option_a: "Confirm morning slot", option_b: "Defer to afternoon", recommended: "a" },
      },
    }),
    agentSigner.wrap({
      message_id: "st-prep-prop",
      thread_id: staleTid,
      type: "proposal",
      sender: agentSender,
      body: {
        proposal_type: "incidental_provider",
        summary: "Choose protocol",
        details: { prompt_kind: "incidental_provider", option_a: "CT washout", order_key_a: prepKey },
      },
    }),
    humanSigner.wrap({
      message_id: "st-prep-ans",
      thread_id: staleTid,
      type: "answer",
      in_reply_to: "st-prep-prop",
      sender: clinicianSender,
      body: { text: "CT washout" },
    }),
    humanSigner.wrap({
      message_id: "st-disc-req",
      thread_id: staleTid,
      type: "approval_request",
      sender: radSender,
      body: { ...discGate, summary: discSummary },
    }),
    humanSigner.wrap({
      message_id: "st-disc-q",
      thread_id: staleTid,
      type: "question",
      sender: radSender,
      body: { text: discSummary, context_items: [{ label: "to:ordering_provider", fhir_refs: discRefs }] },
    }),
  ];
  const ackReceipt = humanSigner.wrap({
    ack_id: "st-ack",
    thread_id: staleTid,
    category: 3,
    actor_display: "Dr. Elena Rostova",
    actor_role: "ordering_provider",
    actor_credential: "MD",
    acknowledged_at: "2026-12-01T10:01:00Z",
    message_id: "st-ack",
  });

  let feedFails = false;
  const posts = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    if (init?.method === "POST") {
      posts.push({ path, body: init.body && JSON.parse(init.body) });
      return Response.json({ message_id: "post-" + posts.length });
    }
    if (path === "/v1/jwks") return Response.json({ keys: [humanSigner.jwk] });
    if (path === "/v1/directory/agents") return Response.json({ agents: [{ public_jwk: agentSigner.jwk }] });
    if (path === "/v1/threads/" + staleTid) {
      return feedFails ? new Response(null, { status: 502 }) : Response.json(liveThread);
    }
    if (path === "/v1/threads/" + staleTid + "/messages") {
      return feedFails ? new Response(null, { status: 502 }) : Response.json(events);
    }
    if (path === `/ext/openpacs/v1/threads/${staleTid}/acknowledgment-identity/st-ack`) {
      return Response.json(ackReceipt);
    }
    if (path.endsWith("/traces")) return Response.json({ traces: [] });
    return Response.json({});
  });

  const view = mount(
    createElement(LiveAgentWire, {
      threadId: staleTid,
      caseLabel: "Case C",
      token: "stale-wire-token",
      tokenFor: async () => "stale-wire-token",
      mode: "between",
      casesRead: 1,
      exchanges: 1,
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
  );
  t.after(() => view.unmount());
  await flush();
  await flush();

  const findBtn = (label) => view.find((n) => n.tagName === "BUTTON" && n.text.includes(label));
  const noteInput = () => view.find((n) => n.tagName === "INPUT" && n.getAttribute("aria-label") === "Direct note to thread");

  // 1. Healthy state: all consequential controls are enabled and no stale status note appears.
  await t.waitFor(() => assert.equal(findBtn("Sign order")?.disabled, false));
  assert.equal(view.byTestId("wire-stale"), undefined);
  assert.equal(findBtn("Confirm morning slot")?.disabled, false);
  assert.equal(view.byTestId("approve-disclosure")?.disabled, false);
  assert.equal(findBtn("Prepare order proposal")?.disabled, false);
  assert.equal(noteInput()?.disabled, false);
  flushSync(() => Simulate.change(noteInput(), { target: { value: "Follow-up note" } }));
  assert.equal(findBtn("Send")?.disabled, false);

  // 2. Stale state (HTTP 502 poll): clinical info stays visible, quiet role=status stale note appears,
  // every consequential action is disabled AND refuses to fire any POST.
  feedFails = true;
  const runPolls = async () => {
    const due = scheduled.filter((s) => !s.cleared && !s.ran && s.ms === 3000);
    for (const timer of due) {
      timer.ran = true;
      flushSync(() => timer.fn());
    }
    await flush();
    await flush();
  };
  await runPolls();

  const staleNote = view.byTestId("wire-stale");
  assert.ok(staleNote, "Expected quiet stale status note when feed refresh fails");
  assert.equal(staleNote.getAttribute("role"), "status");
  assert.match(staleNote.text, /Showing last update/);
  assert.match(view.container.text, /Incidental adrenal nodule/, "Stale clinical content must remain visible");

  assert.equal(findBtn("Sign order")?.disabled, true);
  assert.equal(findBtn("Confirm morning slot")?.disabled, true);
  assert.equal(view.byTestId("approve-disclosure")?.disabled, true);
  assert.equal(findBtn("Prepare order proposal")?.disabled, true);
  assert.equal(noteInput()?.disabled, true);
  assert.equal(findBtn("Send")?.disabled, true);

  for (const el of [
    findBtn("Sign order"),
    findBtn("Confirm morning slot"),
    view.byTestId("approve-disclosure"),
    findBtn("Prepare order proposal"),
  ]) {
    flushSync(() => Simulate.click(el));
  }
  flushSync(() => Simulate.submit(noteInput().parentNode));
  await flush();
  assert.equal(posts.length, 0, "Stale AgentWire must block all consequential mutation requests");

  // 3. Recovery: next healthy poll clears wire-stale and restores actionability.
  feedFails = false;
  await runPolls();
  assert.equal(view.byTestId("wire-stale"), undefined);
  assert.equal(findBtn("Sign order")?.disabled, false);
  assert.equal(findBtn("Confirm morning slot")?.disabled, false);
  assert.equal(view.byTestId("approve-disclosure")?.disabled, false);
  assert.equal(findBtn("Prepare order proposal")?.disabled, false);
  assert.equal(noteInput()?.disabled, false);
  assert.equal(findBtn("Send")?.disabled, false);

  flushSync(() => Simulate.submit(noteInput().parentNode));
  await flush();
  assert.ok(posts.some((p) => p.path === "/v1/human/actions" && p.body?.body?.text === "Follow-up note"));
});

test("M5 CaseView: signing with version-only receipt confirms via logical head and focus after revocation clears No pending clinician tasks", async (t) => {
  const baseHooks = registerAppHooks();
  const realSyncHook = registerHooks({
    resolve(specifier, context, nextResolve) {
      if (context.parentURL?.endsWith("?real-sync-m5") && specifier === "./receiptVerification") {
        return nextResolve(new URL("../src/receiptVerification.ts?real-sync-m5", import.meta.url).href, context);
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.endsWith("CaseView.tsx?real-sync-m5")) {
        const cleanUrl = url.replace("?real-sync-m5", "");
        const { outputText } = ts.transpileModule(readFileSync(new URL(cleanUrl), "utf8"), {
          compilerOptions: {
            target: ts.ScriptTarget.ES2022,
            module: ts.ModuleKind.ESNext,
            jsx: ts.JsxEmit.ReactJSX,
          },
        });
        return { format: "module", source: outputText, shortCircuit: true };
      }
      return nextLoad(url, context);
    },
  });
  let LiveCaseView, personas, instructionSubject;
  try {
    ({ CaseView: LiveCaseView } = await import("../src/CaseView.tsx?real-sync-m5"));
    ({ personas } = await import("../src/api.ts"));
    ({ instructionSubject } = await import("../src/approvals.ts"));
  } finally {
    realSyncHook.deregister();
    baseHooks.deregister();
  }

  const prevWebSocket = globalThis.WebSocket;
  globalThis.WebSocket = class {
    close() {}
  };
  t.after(() => {
    globalThis.WebSocket = prevWebSocket;
  });

  const makeSigner = (kid) => {
    const { privateKey, publicKey } = generateKeyPairSync("ed25519");
    const jwk = { ...publicKey.export({ format: "jwk" }), kid };
    const header = Buffer.from(canonicalizeJcs({ alg: "EdDSA", kid })).toString("base64url");
    return {
      jwk,
      wrap(m) {
        const payload = Buffer.from(canonicalizeJcs(m)).toString("base64url");
        const sig = sign(null, Buffer.from(`${header}.${payload}`), privateKey).toString("base64url");
        return { ...m, signature: { alg: "EdDSA", kid, jws: `${header}..${sig}` } };
      },
    };
  };
  const agentSigner = makeSigner("m5-case-agent");
  const humanSigner = makeSigner("m5-case-human");

  const tid = "m5-case-tid";
  const srType = "Service" + "Request";
  const patient = "Patient/syn-patient-casea";
  const draftRef = `${srType}/syn-cta-draft-m5/_history/1`;
  const activeVersion = `${srType}/syn-cta-act-m5/_history/1`;
  const versionUrl = `http://127.0.0.1:8888/fhir/${activeVersion}`;
  const headUrl = `http://127.0.0.1:8888/fhir/${srType}/syn-cta-act-m5`;
  const draftBody = {
    order_key: "cta_pe",
    fhir_draft_ref: draftRef,
    display: "CTA Pulmonary Arteries",
    status: "draft",
    intent: "proposal",
    resource_type: srType,
    priority: "stat",
    code: "79077-4",
    system: "http://loinc.org",
    cautions: ["Consider V/Q scan if severe contrast allergy."],
  };
  const orderHash = await computeSubjectHash(draftBody);
  const instructionHash = await computeSubjectHash(instructionSubject);
  const orderGate = { gate_type: "order_draft", target_id: "cta_pe", subject_hash: orderHash };
  const clinicianSender = { role: "ordering_provider", actor_type: "human", participant_id: "demo-provider" };
  const agentSender = { role: "ordering_provider", actor_type: "agent", participant_id: "provider-agent" };
  const systemSender = { role: "system", actor_type: "system", participant_id: "system" };

  let signed = false;
  let headStatus = "active";
  let headVersion = "1";
  const baseEvents = [
    humanSigner.wrap({
      message_id: "m5-safety",
      thread_id: tid,
      type: "safety_net",
      sender: systemSender,
      body: { category: 1, summary: "Red flag dyspnea" },
    }),
    humanSigner.wrap({
      message_id: "m5-ack",
      thread_id: tid,
      type: "status",
      sender: clinicianSender,
      body: { code: "acknowledged", target_message_id: "m5-safety" },
    }),
    humanSigner.wrap({
      message_id: "m5-instr",
      thread_id: tid,
      type: "patient_instruction",
      sender: clinicianSender,
      body: { ...instructionSubject, subject_hash: instructionHash },
    }),
    agentSigner.wrap({
      message_id: "m5-draft",
      thread_id: tid,
      type: "order_draft",
      sender: agentSender,
      body: draftBody,
    }),
  ];
  const approvalEvent = humanSigner.wrap({
    message_id: "m5-approval",
    thread_id: tid,
    type: "approval",
    sender: clinicianSender,
    body: { ...orderGate, decision: "approved", fhir_version_ref: draftRef },
  });
  const ackReceipt = humanSigner.wrap({
    ack_id: "m5-ack",
    thread_id: tid,
    category: 1,
    actor_display: "Dr. Elena Rostova",
    actor_role: "ordering_provider",
    actor_credential: "MD",
    acknowledged_at: "2026-12-01T10:01:00Z",
    message_id: "m5-ack",
  });
  const activeV1 = {
    resourceType: srType,
    id: "syn-cta-act-m5",
    status: "active",
    intent: "order",
    priority: "stat",
    code: { text: "CTA Pulmonary Arteries", coding: [{ system: "http://loinc.org", code: "79077-4" }] },
    subject: { reference: patient },
    meta: { versionId: "1" },
    basedOn: [{ reference: draftRef }],
  };

  t.mock.method(globalThis, "fetch", async (path, init) => {
    const p = String(path);
    if (p === "/v1/jwks") return Response.json({ keys: [humanSigner.jwk] });
    if (p === "/v1/directory/agents") return Response.json({ agents: [{ public_jwk: agentSigner.jwk }] });
    if (p === "/v1/threads/" + tid) {
      return Response.json({
        thread_id: tid,
        accession: "SYN-ACC-A001",
        scenario_id: "hero.dvt-pe",
        patient_ref: patient,
        category: 1,
        state: "ACKNOWLEDGED",
        open_gates: signed ? [] : [orderGate],
        participants: [],
        updated_at: "2026-12-01T10:02:00Z",
      });
    }
    if (p === "/v1/threads/" + tid + "/messages") {
      return Response.json(signed ? [...baseEvents, approvalEvent] : baseEvents);
    }
    if (p === "/pr/v1/threads/" + tid + "/context") {
      return Response.json({});
    }
    if (p === `/ext/openpacs/v1/threads/${tid}/acknowledgment-identity/m5-ack`) {
      return Response.json(ackReceipt);
    }
    if (p === "/v1/human/actions" && init?.method === "POST") {
      signed = true;
      return Response.json({ fhir_version_ref: activeVersion });
    }
    if (p === versionUrl) return Response.json(activeV1);
    if (p === headUrl) return Response.json({ ...activeV1, status: headStatus, meta: { versionId: headVersion } });
    return new Response(null, { status: 404 });
  });

  const view = mount(
    createElement(LiveCaseView, {
      id: tid,
      token: "m5-tok",
      persona: personas[0],
      offline: false,
      onProvenance: () => {},
    }),
  );
  t.after(() => view.unmount());

  // Wait for receipt verification + order gate ready, then sign order with version-only receipt
  await t.waitFor(() => {
    const btn = view.find((n) => n.tagName === "BUTTON" && n.text.trim() === "Sign order");
    assert.ok(btn && btn.disabled === false);
  });
  flushSync(() => Simulate.click(view.button("Sign order")));

  // Version 1 active + logical head active -> CaseView marks episode complete ("No pending clinician tasks")
  await t.waitFor(() => {
    assert.match(view.container.text, /No pending clinician tasks/);
    assert.match(view.container.text, /Active order/);
  });

  // Order is revoked in EHR (version 2) -> returning to tab clears ehrConfirmedRef and "No pending clinician tasks"
  headStatus = "revoked";
  headVersion = "2";
  flushSync(() => window.dispatchEvent(new Event("focus")));
  await t.waitFor(() => {
    assert.doesNotMatch(view.container.text, /No pending clinician tasks/);
    assert.match(view.container.text, /Order no longer active in EHR \(revoked\)/);
  });
});
