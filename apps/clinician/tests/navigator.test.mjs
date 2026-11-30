import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { test } from "node:test";
import ts from "typescript";
import registry from "../../../hilum/protocol/v1/roles.json" with { type: "json" };

globalThis.window = {
  __OPENPACS_CLINICIAN_CONFIG__: {
    APP_PROFILE: "demo",
    DEMO_MODE: "live",
    PUBLIC_PATIENT_BASE_URL: "http://127.0.0.1:3200",
  },
  location: new URL("http://127.0.0.1:3100/"),
};
const src = new URL("../src/", import.meta.url).href;
const shared = new URL("../../shared/", import.meta.url).href;
const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    const parent = context.parentURL;
    if (parent?.startsWith(src) || parent?.startsWith(shared)) {
      if (parent.startsWith(shared) && (specifier === "react" || specifier === "react/jsx-runtime")) {
        return nextResolve(specifier, { ...context, parentURL: import.meta.url });
      }
      if (specifier.startsWith(".")) {
        for (const suffix of [".ts", ".tsx", "/index.ts"]) {
          const candidate = new URL(specifier + suffix, parent);
          if (existsSync(candidate)) return nextResolve(candidate.href, context);
        }
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url === src + "api.ts" || ((url.startsWith(src) || url.startsWith(shared)) && url.endsWith(".tsx"))) {
      const { outputText } = ts.transpileModule(readFileSync(new URL(url), "utf8"), {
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
const { acceptHandoff, canReceive, patientName, personas, postMilestone } = await import("../src/api.ts");
const { loadArsenal, launchSandbox } = await import("../src/DirectoryView.tsx");
const { loadQueue, normalizeChecklist } = await import("../src/NavigatorView.tsx");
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

test("queue normalizes dict and array checklists and falls back cleanly when :8160 is offline", async (t) => {
  const normalized = normalizeChecklist({ transport: "Arrange pickup", arrival: "Confirm slot" });
  assert.equal(normalized.length, 2);
  assert.match(normalized[0].label, /transport: Arrange pickup/i);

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
