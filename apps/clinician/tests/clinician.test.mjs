import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import { test } from "node:test";
import QRCode from "qrcode";
import ts from "typescript";
import golden from "../../../hilum/protocol/v1/test-vectors.json" with { type: "json" };
import {
  canonicalizeJcs,
  computeSubjectHash,
  verifyDetachedEd25519Jws,
} from "../../shared/jcs.ts";

const { vectors } = golden;

globalThis.window = {
  __OPENPACS_CLINICIAN_CONFIG__: {
    APP_PROFILE: "demo",
    DEMO_MODE: "live",
    PUBLIC_PATIENT_BASE_URL: "http://127.0.0.1:3200",
  },
  location: new URL("http://127.0.0.1:3100/"),
};

// Resolve the app's bundler-style imports and compile syntax Node cannot strip.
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
    if (url === src + "api.ts" || url === shared + "badges.tsx") {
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

const { canReceive, config, personas, RequestFailure } = await import("../src/api.ts");
const { eligibleDraft, instructionSubject, sendInstruction, signOrder } = await import(
  "../src/approvals.ts"
);
const { receiptGate } = await import("../src/receiptGate.ts");
hooks.deregister();

test("protocol v1 fixture contains all six golden vectors", () => {
  assert.deepEqual(vectors.map(({ id }) => id), [
    "vector-1", "vector-2", "vector-3", "vector-4", "vector-5", "vector-6",
  ]);
});

for (const vector of vectors) {
  test(`${vector.id}: ${vector.description}`, async () => {
    assert.equal(canonicalizeJcs(vector.unsigned_envelope), vector.canonical_jcs_utf8);
    assert.equal(await computeSubjectHash(vector.unsigned_envelope), vector.canonical_jcs_sha256);
    if (vector.subject_object !== undefined) {
      assert.equal(await computeSubjectHash(vector.subject_object), vector.expected_subject_hash);
    }
    assert.equal(
      await verifyDetachedEd25519Jws(vector.signed_envelope, vector.public_jwk),
      vector.valid,
    );
  });
}

test("a valid detached signature fails after a nested payload edit", async () => {
  const { signed_envelope, public_jwk } = vectors[0];
  const tampered = {
    ...signed_envelope,
    body: { ...signed_envelope.body, category: 1 },
  };
  assert.notEqual(tampered.body.category, signed_envelope.body.category);
  assert.equal(await verifyDetachedEd25519Jws(signed_envelope, public_jwk), true);
  assert.equal(await verifyDetachedEd25519Jws(tampered, public_jwk), false);
});

test("accountable receipt requires an authorized named MD, DO, PA or NP", () => {
  const provider = personas.find(({ role }) => role === "ordering_provider");
  const navigator = personas.find(({ role }) => role === "care_navigator");
  assert.ok(provider);
  assert.ok(navigator);
  assert.equal(canReceive(navigator), false);

  for (const role of ["ordering_provider", "covering_provider", "care_navigator"]) {
    for (const credential of ["MD", "DO", "PA", "NP"]) {
      assert.equal(
        canReceive({ ...provider, role, credential }),
        role !== "care_navigator",
        `${role} with ${credential}`,
      );
    }
  }
  assert.equal(canReceive({ ...provider, name: "" }), false);
  assert.equal(canReceive({ ...provider, credential: undefined }), false);
  assert.equal(canReceive({ ...provider, credential: "RN" }), false);
  assert.equal(canReceive({ ...provider, may_acknowledge: false }), false);
});

test("a Cat 1 safety net reopens receipt after Cat 2 and requires its own acknowledgment", () => {
  const finding = vectors[0].signed_envelope;
  const thread = { thread_id: finding.thread_id, category: 2, open_gates: [] };
  const findingGate = { target_id: finding.message_id, gate_type: "finding_ack", category: 2 };
  const cat2Ack = {
    message_id: "cat2-receipt",
    type: "status",
    sender: { ...personas[0], actor_type: "human" },
    body: { code: "acknowledged", target_message_id: finding.message_id },
  };
  const safetyNet = {
    message_id: "cat1-safety-net",
    type: "safety_net",
    sender: { role: "patient", actor_type: "human" },
    body: { category: 1 },
  };
  const safetyNetGate = { target_id: safetyNet.message_id, gate_type: "safety_net_ack", category: 1 };
  const cat1Ack = {
    ...cat2Ack,
    message_id: "cat1-receipt",
    body: { ...cat2Ack.body, target_message_id: safetyNet.message_id },
  };

  assert.deepEqual(receiptGate(thread, [finding]), {
    gate: findingGate, pending: true, ack: undefined,
  });
  assert.deepEqual(receiptGate(thread, [finding, cat2Ack]), {
    gate: findingGate, pending: false, ack: cat2Ack.message_id,
  });
  const escalated = { ...thread, category: 1 };
  const events = [finding, cat2Ack, safetyNet];
  assert.deepEqual(receiptGate(escalated, events), {
    gate: safetyNetGate, pending: true, ack: undefined,
  });
  assert.deepEqual(receiptGate(escalated, [...events, cat1Ack]), {
    gate: safetyNetGate, pending: false, ack: cat1Ack.message_id,
  });

  const symptomReport = {
    message_id: "free-text-red-flag",
    type: "symptom_report",
    sender: { role: "patient", actor_type: "human" },
    body: { text: "my chest hurts", possible_red_flag: true },
  };
  const symptomConfirm = {
    message_id: "confirm-prompt",
    type: "question",
    in_reply_to: symptomReport.message_id,
    sender: { role: "patient_gateway", actor_type: "system" },
    body: { item_id: "pe.symptom_confirm" },
  };
  const freeTextEscalated = [finding, symptomReport, symptomConfirm, safetyNet, cat1Ack];
  assert.deepEqual(receiptGate(escalated, freeTextEscalated), {
    gate: safetyNetGate, pending: false, ack: cat1Ack.message_id,
  });

  const cat1Finding = { ...finding, body: { ...finding.body, category: 1 } };
  const cat1FindingAck = {
    ...cat2Ack,
    message_id: "cat1-finding-receipt",
    body: { ...cat2Ack.body, target_message_id: cat1Finding.message_id },
  };
  assert.deepEqual(
    receiptGate(escalated, [cat1Finding, cat1FindingAck, symptomReport, safetyNet, cat1Ack]),
    {
      gate: { target_id: symptomReport.message_id, gate_type: "symptom_ack", category: 1 },
      pending: true,
      ack: undefined,
    },
  );
});

const orderVector = vectors.find(({ id }) => id === "vector-5");
const { subject_object: draft, expected_subject_hash: draftHash } = orderVector;
const { thread_id: threadId, body: { target_id: orderTarget } } = orderVector.signed_envelope;
const orderGate = { gate_type: "order_draft", target_id: orderTarget, subject_hash: draftHash };
const token = "synthetic-clinician-test";

const draftResourceRef = draft.fhir_draft_ref.split("/_history/")[0];

test("eligibleDraft requires a versioned CTA proposal with a V/Q caution", () => {
  assert.equal(eligibleDraft(draft), true);
  for (const [label, changes] of [
    ["prednisone despite V/Q", { cautions: [...draft.cautions, "Prednisone"] }],
    ["8640 despite V/Q", { cautions: [...draft.cautions, "Order 8640"] }],
    ["missing V/Q", { cautions: ["Contrast allergy"] }],
    ["unversioned reference", { fhir_draft_ref: draftResourceRef }],
  ]) {
    assert.equal(eligibleDraft({ ...draft, ...changes }), false, label);
  }
});

test("the ED instruction fills both location slots and preserves the 911 wording", () => {
  const name = "Lakeside Memorial Emergency Department";
  const address = "250 E Superior St, Chicago, IL 60611";
  assert.deepEqual(instructionSubject.slots, {
    nearest_er_name: name,
    nearest_er_address: address,
  });
  assert.equal(instructionSubject.item_id, "instr.go_to_ed_now");
  assert.equal(instructionSubject.locale, "en");
  assert.equal(instructionSubject.discloses_result, false);
  assert.ok(instructionSubject.rendered_text.startsWith("If you called 911, follow paramedics."));
  assert.ok(instructionSubject.rendered_text.includes(`(${name}, ${address})`));
  assert.doesNotMatch(instructionSubject.rendered_text, /\{[^}]+\}/);
});

function captureActions(t, reply = {}) {
  const actions = [];
  t.mock.method(globalThis, "fetch", async (path, options) => {
    assert.equal(path, "/v1/human/actions");
    assert.equal(options.method, "POST");
    const headers = new Headers(options.headers);
    assert.equal(headers.get("Authorization"), `Bearer ${token}`);
    assert.equal(headers.get("Content-Type"), "application/json");
    actions.push(JSON.parse(options.body));
    return Response.json(reply);
  });
  return actions;
}

test("signOrder rejects a stale subject with 409 SUBJECT_CHANGED before any POST", async (t) => {
  const fetch = t.mock.method(globalThis, "fetch", () => assert.fail("unexpected fetch"));
  const revisedDraft = { ...draft, fhir_draft_ref: `${draftResourceRef}/_history/2` };
  await assert.rejects(signOrder(token, threadId, orderGate, revisedDraft), (error) => {
    assert.ok(error instanceof RequestFailure);
    assert.equal(error.status, 409);
    assert.equal(error.code, "SUBJECT_CHANGED");
    return true;
  });
  assert.equal(fetch.mock.callCount(), 0);
});

test("signOrder posts a single order approval bound to the exact FHIR version", async (t) => {
  const versionRef = draft.fhir_draft_ref;
  const actions = captureActions(t, { fhir_version_ref: versionRef });
  assert.deepEqual(await signOrder(token, threadId, orderGate, draft), {
    fhir_version_ref: versionRef,
  });
  assert.deepEqual(actions, [{
    action: "approve",
    gate_type: "order_draft",
    target_id: orderTarget,
    subject_hash: draftHash,
    body: { fhir_version_ref: versionRef },
    thread_id: threadId,
    idempotency_key: `sign:${draftHash}`,
  }]);
});

test("sendInstruction requests approval, approves, and posts only the patient instruction", async (t) => {
  const actions = captureActions(t);
  const subjectHash = await computeSubjectHash(instructionSubject);
  const episode = "synthetic-safety-net";
  const prefix = `ed:${episode}:${subjectHash.slice(0, 24)}`;
  const approval = {
    gate_type: "patient_instruction",
    target_id: instructionSubject.item_id,
    subject_hash: subjectHash,
  };

  await sendInstruction(token, threadId, episode, undefined, false);
  assert.deepEqual(actions, [
    {
      action: "post",
      type: "approval_request",
      body: { ...approval, summary: "Emergency department instruction" },
      thread_id: threadId,
      idempotency_key: `${prefix}:request`,
    },
    {
      action: "approve",
      ...approval,
      thread_id: threadId,
      idempotency_key: `${prefix}:approve`,
    },
    {
      action: "post",
      type: "patient_instruction",
      body: { ...instructionSubject, subject_hash: subjectHash },
      thread_id: threadId,
      idempotency_key: `${prefix}:send`,
    },
  ]);
});

test("qrcode.create produces a local patient check-in matrix without fetching", (t) => {
  const fetch = t.mock.method(globalThis, "fetch", () => assert.fail("unexpected fetch"));
  const options = { errorCorrectionLevel: "M" };
  const url = new URL("/l/synthetic-check-in-a", config.PUBLIC_PATIENT_BASE_URL).href;
  const { modules, version } = QRCode.create(url, options);
  assert.ok(version >= 1);
  assert.equal(modules.size, 17 + 4 * version);
  assert.equal(modules.data.length, modules.size ** 2);

  const finder = [
    "1111111", "1000001", "1011101", "1011101", "1011101", "1000001", "1111111",
  ];
  const farEdge = modules.size - finder.length;
  for (const [top, left] of [[0, 0], [0, farEdge], [farEdge, 0]]) {
    const rows = finder.map((row, y) =>
      Array.from(row, (_, x) => modules.get(top + y, left + x)).join(""),
    );
    assert.deepEqual(rows, finder);
  }
  assert.deepEqual(QRCode.create(url, options).modules.data, modules.data);
  assert.notDeepEqual(QRCode.create(url.replace(/a$/, "b"), options).modules.data, modules.data);
  assert.equal(fetch.mock.callCount(), 0);
});
