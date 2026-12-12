import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { flushSync } from "react-dom";
import { Simulate } from "react-dom/test-utils";
import registry from "../../../hilum/protocol/v1/roles.json" with { type: "json" };
import { registerAppHooks } from "./app-hooks.mjs";
import { flush, mount } from "./dom.mjs";

window.setTimeout ??= setTimeout;
window.clearTimeout ??= clearTimeout;
globalThis.location ??= window.location;

const hooks = registerAppHooks();
const { acceptHandoff, canReceive, patientName, personas, postMilestone } = await import("../src/api.ts");
const { loadArsenal, launchSandbox } = await import("../src/DirectoryView.tsx");
const { loadQueue, NavigatorView, normalizeChecklist } = await import("../src/NavigatorView.tsx");
hooks.deregister();

const token = "synthetic-session";
const signal = new AbortController().signal;
const ids = [
  "radiologist",
  "ordering_provider",
  "np_pa",
  "technologist",
  "scheduler",
  "care_navigator",
  "patient",
];

function mockRequests(t, respond) {
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    assert.equal(new Headers(init.headers).get("Authorization"), "Bearer " + token);
    if (init.method === "POST") assert.equal(new Headers(init.headers).get("Content-Type"), "application/json");
    const call = { path, method: init.method, body: init.body && JSON.parse(init.body) };
    calls.push(call);
    return respond(call);
  });
  return calls;
}

test("offline catalog has exactly seven families, with protocoling inside every radiologist harness", async (t) => {
  mockRequests(t, ({ path }) => {
    assert.equal(path, "/nav/v1/arsenal/roles");
    return new Response(null, { status: 503 });
  });
  const { harnesses, offline } = await loadArsenal(token, signal);
  assert.equal(offline, true);
  assert.deepEqual(
    harnesses.map((h) => h.wireId),
    ids,
  );
  const rad = harnesses[0];
  assert.match(rad.family.scope, /built-in study protocoling/i);
  assert.deepEqual(
    rad.options.map((o) => o.label),
    ["Abdominal", "Chest", "Neuro", "MSK", "IR", "Breast"],
  );
  for (const { family } of harnesses) {
    assert.ok(!family.roles.includes("chest_rad_protocoling"));
    assert.ok(registry.roles.some((r) => r.role === family.roles[0] && r.human_actor_allowed));
  }
});

test("live arsenal parses both dict families (:8160 FAMILIES) and list roles shapes", async (t) => {
  const dictFamilies = Object.fromEntries(
    ids.map((id) => [
      id,
      {
        wire_roles: [id === "np_pa" ? "covering_provider" : id === "scheduler" ? "care_navigator" : id],
        sub_harnesses: id === "radiologist" ? { chest: {}, abdominal: {} } : {},
      },
    ]),
  );
  mockRequests(t, () => Response.json({ families: dictFamilies }));
  const { harnesses, offline } = await loadArsenal(token, signal);
  assert.equal(offline, false);
  assert.deepEqual(
    harnesses.map((h) => h.wireId),
    ids,
  );
  assert.equal(harnesses[0].options.find((o) => o.label === "Chest")?.value, "chest");
});

test("personas retain their order, only named LIPs can receive, and patientName handles FHIR HumanName[]", () => {
  assert.deepEqual(
    personas.map((p) => p.name),
    ["Dr. Elena Rostova", "Dr. Jordan Lee", "Alex Rivera", "Sam Carter", "Taylor Brooks", "Morgan Diaz"],
  );
  assert.equal(personas[0].credential, "MD");
  assert.equal(canReceive(personas[0]), true);
  assert.equal(canReceive(personas[4]), false);
  assert.deepEqual(personas[5], {
    role: "technologist",
    participant_id: "demo-technologist",
    name: "Morgan Diaz",
    may_acknowledge: false,
  });
  assert.equal(canReceive(personas[5]), false);
  assert.equal(patientName("Maribel"), "Maribel");
  assert.equal(patientName([{ given: ["Arthur", "B"], family: "Pendelton" }]), "Arthur B Pendelton");
  assert.equal(patientName([{ text: "SYNTHETIC-CASEB" }]), "SYNTHETIC-CASEB");
  assert.equal(patientName([]), "Patient");
});

test("handoff and every milestone post exact fields and detect both scan_complete_emitted and notice", async (t) => {
  const id = "case/a 1";
  const base = "/nav/v1/threads/case%2Fa%201/";
  const calls = mockRequests(t, ({ body }) =>
    Response.json({
      scan_complete_emitted: body.code === "exam_completed",
      notice: body.code === "exam_completed" ? { item_id: "status.scan_complete" } : null,
    }),
  );
  for (const code of [null, "appointment_booked", "arrived", "exam_started", "exam_completed", "no_show"]) {
    if (code) {
      const result = await postMilestone(token, id, code);
      assert.equal(result.scan_complete_emitted, code === "exam_completed");
    } else {
      await acceptHandoff(token, id);
    }
    assert.equal(calls.length, 1);
    const call = calls.pop();
    const prefix = code ? `status:${id}:${code}:` : `handoff:${id}:`;
    assert.ok(call.body.idempotency_key.startsWith(prefix));
    assert.deepEqual(call, {
      path: base + (code ? "status" : "handoff-accept"),
      method: "POST",
      body: { ...(code && { code }), idempotency_key: call.body.idempotency_key },
    });
  }
});

test("queue normalizes evidenced checklists and falls back cleanly when :8160 is offline", async (t) => {
  const normalized = normalizeChecklist([
    { id: "fasting", label: "Confirm 4-hour fasting", checked: true },
    { id: "arrival", label: "Check-in desk notified", done: false },
  ]);
  assert.deepEqual(normalized, [
    { id: "fasting", label: "Confirm 4-hour fasting", checked: true },
    { id: "arrival", label: "Check-in desk notified", checked: false },
  ]);
  assert.deepEqual(normalizeChecklist(undefined), []);

  const thread = { thread_id: "a", accession: "SYN-A", state: "OPENED", category: 2 };
  const update = { thread_id: "a", status: "arrived", possible_red_flag: true };
  let queue = Response.json({ queue: [update] });
  mockRequests(t, ({ path }) => {
    if (path === "/nav/v1/queue") return queue;
    return Response.json({ threads: [thread, { ...thread, thread_id: "b", state: "CLOSED" }] });
  });
  const live = await loadQueue(token, signal);
  assert.equal(live.offline, false);
  assert.deepEqual(live.cases, [{ ...thread, ...update }]);

  queue = new Response(null, { status: 502 });
  const inbox = await loadQueue(token, signal);
  assert.equal(inbox.offline, true);
  assert.deepEqual(inbox.cases, [thread]);
});

test("Phase-5 1.4: NavigatorView blocks raw proposal.details leak, renders read-only Prepared rows, hides role-mismatched buttons, and keeps last good queue on 502 poll", async (t) => {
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

  let queueFails = false;
  let historyFails = false;
  let patientsFails = false;
  const caseThread = { thread_id: "nav-t1", accession: "SYN-ACC-C001", state: "DELIVERED", category: 3 };
  const queueItem = {
    thread_id: "nav-t1",
    accession: "SYN-ACC-C001",
    status: "appointment_booked",
    checklist: [
      { id: "iv", label: "IV contrast screening verified", checked: true },
      { id: "pending", label: "Arrival check-in", checked: false },
    ],
  };
  const leakyProposal = {
    message_id: "prop-1",
    thread_id: "nav-t1",
    type: "proposal",
    sender: { role: "care_navigator", actor_type: "agent" },
    body: {
      proposal_type: "scheduling_readiness",
      summary: "Slot options prepared",
      details: {
        option_a: "Hold Thu 9:30 AM",
        option_b: "Hold Fri 2:00 PM",
        prompt_kind: "acute_location",
        policy_preset: "ACR",
      },
    },
  };

  const calls = mockRequests(t, ({ path, method }) => {
    if (method === "POST") return Response.json({ ok: true });
    if (path === "/nav/v1/queue") {
      return queueFails ? new Response(null, { status: 502 }) : Response.json({ queue: [queueItem] });
    }
    if (path === "/v1/threads") {
      return queueFails ? new Response(null, { status: 502 }) : Response.json({ threads: [caseThread] });
    }
    if (path === "/pr/v1/inbox") {
      return patientsFails ? new Response(null, { status: 502 }) : Response.json({ threads: [] });
    }
    if (path === "/v1/threads/nav-t1/messages") {
      return historyFails ? new Response(null, { status: 502 }) : Response.json({ messages: [leakyProposal] });
    }
    return Response.json({});
  });

  // 1. Ordering provider (Dr. Elena Rostova) cannot execute navigator buttons -> hidden completely.
  const view = mount(createElement(NavigatorView, { token, persona: personas[0] }));
  t.after(() => view.unmount());
  await flush();

  const checklist = view.byTestId("nav-checklist");
  assert.ok(checklist);
  assert.match(checklist.text, /IV contrast screening verified/);
  assert.match(checklist.text, /Prepared/);
  assert.doesNotMatch(checklist.text, /Arrival check-in/);
  assert.doesNotMatch(checklist.text, /option a:|option b:|prompt kind:|policy preset:|acute_location|Checkmarks are local/i);
  assert.equal(view.all((n) => n.tagName === "INPUT" && n.getAttribute("type") === "checkbox").length, 0);
  assert.equal(view.byTestId("nav-handoff-accept"), undefined);
  assert.equal(view.byTestId("nav-status-appointment_booked"), undefined);

  const scope = view.byTestId("scope-banner");
  assert.ok(scope);
  assert.equal(scope.all ? 0 : [...scope.descendants()].filter((n) => n.tagName === "H2").length, 0);

  // 2. Switching to Care Navigator (Taylor Brooks) reveals enabled milestone controls.
  view.render(createElement(NavigatorView, { token, persona: personas[4] }));
  await flush();
  assert.equal(view.byTestId("nav-handoff-accept")?.disabled, false);
  assert.equal(view.byTestId("nav-status-appointment_booked")?.disabled, false);

  const runPendingTimers = async (ms) => {
    const due = scheduled.filter((s) => !s.cleared && !s.ran && s.ms === ms);
    for (const timer of due) {
      timer.ran = true;
      flushSync(() => timer.fn());
    }
    await flush();
  };
  const postCalls = () => calls.filter((c) => c.method === "POST");

  // 2b. Optional patients demographics failure must NOT disable navigation mutations.
  patientsFails = true;
  await runPendingTimers(30000);
  assert.equal(view.byTestId("nav-handoff-accept")?.disabled, false);
  assert.equal(view.byTestId("nav-status-arrived")?.disabled, false);
  patientsFails = false;

  // 3. Subsequent failed queue poll (502 on both /nav/v1/queue and /v1/threads) retains last good data,
  // shows nav-stale, disables ALL mutation buttons, and fires zero POSTs while stale.
  queueFails = true;
  await runPendingTimers(7000);
  assert.ok(view.byTestId("navigator-case-card"), "Last good queue card must stay visible on 502 poll");
  assert.ok(view.byTestId("nav-stale"), "Expected subtle stale-data indicator on failed poll");
  assert.doesNotMatch(view.container.text, /Queue unavailable\./);
  assert.equal(view.byTestId("nav-handoff-accept")?.disabled, true);
  assert.equal(view.byTestId("nav-status-appointment_booked")?.disabled, true);
  assert.equal(view.byTestId("nav-status-arrived")?.disabled, true);
  flushSync(() => Simulate.click(view.byTestId("nav-handoff-accept")));
  flushSync(() => Simulate.click(view.byTestId("nav-status-arrived")));
  await flush();
  assert.equal(postCalls().length, 0, "Stale queue must block all mutation requests");

  // 4. Queue recovers healthy -> nav-stale clears, buttons re-enable, and mutations succeed again.
  queueFails = false;
  await runPendingTimers(7000);
  assert.equal(view.byTestId("nav-stale"), undefined);
  assert.equal(view.byTestId("nav-handoff-accept")?.disabled, false);
  assert.equal(view.byTestId("nav-status-arrived")?.disabled, false);

  // 5. Thread history feed failure (502 on /messages) also makes CaseCard read-only with zero POSTs.
  historyFails = true;
  await runPendingTimers(7000);
  assert.equal(view.byTestId("nav-handoff-accept")?.disabled, true);
  assert.equal(view.byTestId("nav-status-arrived")?.disabled, true);
  flushSync(() => Simulate.click(view.byTestId("nav-handoff-accept")));
  flushSync(() => Simulate.click(view.byTestId("nav-status-arrived")));
  await flush();
  assert.equal(postCalls().length, 0, "Stale thread history must block all mutation requests");

  // 6. History recovers healthy -> restored actionability sends the mutation POST.
  historyFails = false;
  await runPendingTimers(7000);
  assert.equal(view.byTestId("nav-handoff-accept")?.disabled, false);
  flushSync(() => Simulate.click(view.byTestId("nav-handoff-accept")));
  await flush();
  assert.equal(postCalls().length, 1);
  assert.equal(postCalls()[0].path, "/nav/v1/threads/nav-t1/handoff-accept");
});

test("live launcher posts dict[str, str] sub_harnesses and offline launcher maps canonical roles", async (t) => {
  let online = true;
  const calls = mockRequests(t, ({ path, body }) => {
    if (path === "/nav/v1/arsenal/roles") {
      return Response.json({
        roles: ids.map((id) => ({ id, sub_harnesses: id === "radiologist" ? ["chest"] : [] })),
      });
    }
    if (path === "/nav/v1/arsenal/spawn-sandbox") {
      return online ? Response.json({ thread_id: "launched-live" }) : new Response(null, { status: 503 });
    }
    return Response.json({ thread_id: body.thread_id });
  });
  const { harnesses } = await loadArsenal(token, signal);
  const selected = { radiologist: ["Chest"], np_pa: ["Ortho"], care_navigator: [] };
  assert.equal(await launchSandbox(token, personas[0], harnesses, selected, 1), "launched-live");
  assert.deepEqual(calls.at(-1), {
    path: "/nav/v1/arsenal/spawn-sandbox",
    method: "POST",
    body: {
      roles: ["radiologist", "np_pa", "care_navigator"],
      sub_harnesses: { radiologist: "chest", np_pa: "ortho" },
      category: 1,
      create_relay_thread: true,
    },
  });

  online = false;
  const fallbackId = await launchSandbox(token, personas[0], harnesses, selected, 2);
  assert.ok(fallbackId);
  assert.equal(calls.at(-1).path, "/v1/threads");
});
