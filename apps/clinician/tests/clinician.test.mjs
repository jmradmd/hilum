import assert from "node:assert/strict";
import { generateKeyPairSync, sign } from "node:crypto";
import { before, test } from "node:test";
import { createElement } from "react";
import jsxRuntime from "react/jsx-runtime";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import golden from "../../../hilum/protocol/v1/test-vectors.json" with { type: "json" };
import { registerAppHooks } from "./app-hooks.mjs";
import {
  canonicalizeJcs,
  computeSubjectHash,
  verifyDetachedEd25519Jws,
} from "../../shared/jcs.ts";

const { vectors } = golden;

const hooks = registerAppHooks();
const { JUDGE_PRESETS, ORDER_CAUTIONS } = await import("../../shared/index.ts");
const { canReceive, createHero, heroAccession, personas, RequestFailure } = await import("../src/api.ts");
const { approveDisclosure, disclosureRequest, eligibleDraft, instructionSubject, sendInstruction, signOrder, draftHashes, verifiedSignedOrders } =
  await import("../src/approvals.ts");
const { ClinicalText } = await import("../src/ClinicalText.tsx");
const { readable, referenceLabel } = await import("../src/evidence.ts");
const { quickPrompts } = await import("../src/Questions.tsx");
const { receiptGate } = await import("../src/receiptGate.ts");
const {
  MAX_VERIFIED_CACHE,
  resetSigningKeyCache,
  signingKeys,
  verifiedCacheSize,
  verifyAll,
} = await import("../src/wire.ts");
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

test("a fresh Ed25519 detached JWS binds the full envelope to its signing key", async () => {
  const { unsigned_envelope, canonical_jcs_utf8 } = vectors[0];
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const kid = "synthetic-finding-key";
  const jwk = { ...publicKey.export({ format: "jwk" }), kid };
  const header = Buffer.from(JSON.stringify({ alg: "EdDSA", kid })).toString("base64url");
  const payload = Buffer.from(canonical_jcs_utf8).toString("base64url");
  const signature = sign(null, Buffer.from(`${header}.${payload}`), privateKey).toString("base64url");
  const envelope = {
    ...unsigned_envelope,
    signature: { alg: "EdDSA", kid, jws: `${header}..${signature}` },
  };
  assert.equal(await verifyDetachedEd25519Jws(envelope, jwk), true);
  for (const edit of [{ sequence: envelope.sequence + 1 }, { body: { ...envelope.body, summary: "Changed" } }]) {
    assert.equal(await verifyDetachedEd25519Jws({ ...envelope, ...edit }, jwk), false);
  }
  const otherKey = generateKeyPairSync("ed25519").publicKey.export({ format: "jwk" });
  assert.equal(await verifyDetachedEd25519Jws(envelope, { ...otherKey, kid }), false);
  const attached = { ...envelope.signature, jws: `${header}.${payload}.${signature}` };
  assert.equal(await verifyDetachedEd25519Jws({ ...envelope, signature: attached }, jwk), false);
});

test("JCS rejects lone surrogates in strings and keys, not valid pairs", () => {
  for (const lone of ["\ud800", "\udfff"]) {
    assert.throws(() => canonicalizeJcs([lone]), TypeError);
    assert.throws(() => canonicalizeJcs({ [lone]: 1 }), TypeError);
  }
  const pair = "\ud83d\ude00";
  assert.equal(canonicalizeJcs({ [pair]: pair }), JSON.stringify({ [pair]: pair }));
});

test("detached verification requires a public signature key and canonical JWS encoding", async () => {
  const { signed_envelope: envelope, public_jwk: jwk } = vectors[0];
  for (const fields of [{ d: "" }, { alg: "RS256" }, { use: "enc" }, { alg: null }, { use: null }]) {
    assert.equal(await verifyDetachedEd25519Jws(envelope, { ...jwk, ...fields }), false);
  }
  assert.equal(await verifyDetachedEd25519Jws(envelope, { ...jwk, alg: "EdDSA", use: "sig" }), true);
  const padded = { ...envelope.signature, jws: envelope.signature.jws + "==" };
  assert.equal(await verifyDetachedEd25519Jws({ ...envelope, signature: padded }, jwk), false);
});

test("even valid signatures cannot endorse noncanonical headers or provenance on non-human messages", async () => {
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const kid = "synthetic-provenance";
  const jwk = { ...publicKey.export({ format: "jwk" }), kid };
  async function verify(body, header = { alg: "EdDSA", kid }) {
    const header64 = Buffer.from(JSON.stringify(header)).toString("base64url");
    const payload = Buffer.from(canonicalizeJcs(body)).toString("base64url");
    const sig = sign(null, Buffer.from(`${header64}.${payload}`), privateKey).toString("base64url");
    return verifyDetachedEd25519Jws({ ...body, signature: { alg: "EdDSA", kid, jws: `${header64}..${sig}` } }, jwk);
  }
  const body = vectors[1].unsigned_envelope;
  assert.equal(await verify(body), true);
  assert.equal(await verify(body, { kid, alg: "EdDSA" }), false);
  for (const field of ["provenance", "draft_provenance"]) {
    for (const actor_type of ["agent", "system", "human"]) {
      assert.equal(await verify({ ...body, sender: { ...body.sender, actor_type }, [field]: null }), actor_type === "human");
    }
  }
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
  const address = "100 Synthetic Medical Plaza, Chicago, IL 60699";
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

// Render the real views against queued feed snapshots. Capture host button props at the
// JSX boundary so a click exercises the same callback and HTTP serializer as the browser.
let rendering, AgentWire, CaseView, chooseOption, ReadbackCard, orderState, readbackFor;
export const Fragment = jsxRuntime.Fragment;
function capture(factory) {
  return (type, props, key) => {
    if (type === "button") rendering.buttons.push(props);
    return factory(type, props, key);
  };
}
export const jsx = capture(jsxRuntime.jsx), jsxs = capture(jsxRuntime.jsxs);
export function useFeed() {
  return { data: rendering.feeds.shift(), refresh: rendering.refreshed.resolve };
}
export function useThreadSocket() {}
before(async () => {
  globalThis.location = window.location;
  const hooks = registerAppHooks({ "./sync": import.meta.url, "react/jsx-runtime": import.meta.url });
  try {
    ({ AgentWire } = await import("../src/AgentWire.tsx"));
    ({ CaseView } = await import("../src/CaseView.tsx"));
    ({ chooseOption } = await import("../src/OptionCards.tsx"));
    ({ ReadbackCard } = await import("../src/ReadbackCard.tsx"));
    ({ orderState, readbackFor } = await import("../src/OrderCard.tsx"));
  } finally {
    hooks.deregister();
  }
});

const provider = { ...personas[0], actor_type: "human" };
const signKind = "provider_sign_recommended_order";
const msg = (message_id, type, body, sender = { role: "ordering_provider", actor_type: "agent" }) =>
  ({ message_id, thread_id: threadId, type, body, sender });
async function orderEpisode(caseB = false) {
  const key = caseB ? "pert_consult" : "adrenal_mri_chemical_shift";
  const category = caseB ? 1 : 3;
  const finding = msg("finding", "finding", { category, summary: "Synthetic finding" });
  const ack = msg("ack", "status", { code: "acknowledged", target_message_id: "finding" }, provider);
  const thread = {
    thread_id: threadId, accession: caseB ? "SYN-ACC-B001" : "SYN-ACC-C001",
    category, scenario_id: caseB ? "critical.two-party" : "followup.incidental",
    patient_ref: "Patient/syn-patient-case" + (caseB ? "b" : "c"), participants: [provider],
  };
  const revisions = await Promise.all([1, 2].map(async (n) => {
    const ref = `${draftResourceRef}/_history/${n}`;
    const order = msg("draft" + n, "order_draft", { ...draft, order_key: key, fhir_draft_ref: ref });
    const hash = await computeSubjectHash(order.body);
    const gate = { gate_type: "order_draft", target_id: key, subject_hash: hash };
    const card = msg("card" + n, "proposal", {
      proposal_type: signKind, summary: "Recommendation " + n,
      details: { prompt_kind: signKind, option_a: "Sign Order", order_key_a: key, recommended_order_key: key, fhir_draft_ref: ref, ...gate },
    });
    const approval = msg("approval" + n, "approval", { ...gate, decision: "approved", fhir_version_ref: ref }, provider);
    return { order, hash, ref, gate, card, approval };
  }));
  const [v1, v2] = revisions;
  const events = [finding, ack, v1.order, ...(caseB ? [] : [v1.card]), v2.order, ...(caseB ? [] : [v2.card])];
  function render(View, { messages = events, gates = [v2.gate], chart, hash = v2.hash } = {}) {
    const verified = Object.fromEntries(messages.map(m => [m.message_id, true]));
    const signedOrders = verifiedSignedOrders(messages, { [v1.order.message_id]: v1.hash, [v2.order.message_id]: v2.hash }, verified);
    const snapshot = { thread: { ...thread, open_gates: gates }, events: messages, messages,
      orderHashes: { [key]: hash }, signedOrders, verified };
    rendering = { feeds: [snapshot, chart, { ack: "ack", text: "Synthetic receipt" }], refreshed: Promise.withResolvers(), buttons: [] };
    const html = renderToStaticMarkup(createElement(View, {
      id: threadId, threadId, token, tokenFor: async () => token, persona: personas[0],
      mode: "between", display: "inline", policy: "ACR", links: new Map(), standalone: true, onStatus() {},
    }));
    return { html, ...rendering };
  }
  return { key, thread, events, v1, v2, render };
}
function cardHtml(html, summary) {
  const card = html.match(/<article\b[^]*?<\/article>/g)?.find((s) => s.includes(summary));
  assert.ok(card, `Missing ${summary}`);
  return card;
}
async function clickSign(view, className) {
  const enabled = view.buttons.filter((b) => b.className === className && !b.disabled && b.children === "Sign order");
  assert.equal(enabled.length, 1);
  enabled[0].onClick();
  await view.refreshed.promise;
}
function expectedApproval(revision) {
  return { ...revision.gate, action: "approve", thread_id: threadId, body: { fhir_version_ref: revision.ref }, idempotency_key: "sign:" + revision.hash };
}

for (const surface of ["wire", "case"]) {
  test(`${surface}: only the current bound recommendation signs, and approval labels stay on their revision`, async (t) => {
    const { events, v1, v2, render } = await orderEpisode();
    const View = surface === "wire" ? AgentWire : CaseView;
    const calls = captureActions(t);
    const current = render(View);
    assert.doesNotMatch(cardHtml(current.html, "Recommendation 1"), /<button|Signed order/);
    assert.match(cardHtml(current.html, "Recommendation 2"), /class="option-sign"/);
    await clickSign(current, "option-sign");
    assert.deepEqual(calls, [expectedApproval(v2)]);

    const closed = render(View, { messages: [...events, v2.approval], gates: [] }).html;
    assert.doesNotMatch(cardHtml(closed, "Recommendation 1"), /<button|Signed order/);
    assert.match(cardHtml(closed, "Recommendation 2"), /Signed order/);
    const oldApproved = render(View, { messages: [...events.slice(0, 4), v1.approval, ...events.slice(4)] }).html;
    assert.match(cardHtml(oldApproved, "Recommendation 1"), /Signed order/);
    assert.doesNotMatch(cardHtml(oldApproved, "Recommendation 2"), /Signed order/);
  });

  test(`${surface}: incomplete or conflicting signing details never fall back to an answer or draft`, async (t) => {
    const { key, events, v1, v2, render } = await orderEpisode();
    const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({}));
    for (const changes of [
      { order_key_a: undefined, recommended_order_key: undefined }, { subject_hash: undefined },
      { fhir_draft_ref: undefined }, { target_id: "other" }, { recommended_order_key: "other" },
      { gate_type: "disclosure" }, { subject_hash: v1.hash }, { fhir_draft_ref: v1.ref },
      { prompt_kind: "incidental_rad_protocol" }, { prompt_kind: undefined, subject_hash: undefined },
    ]) {
      const card = { ...v2.card, body: { ...v2.card.body, details: { ...v2.card.body.details, ...changes } } };
      const { html } = render(surface === "wire" ? AgentWire : CaseView, { messages: [...events.slice(0, -1), card] });
      assert.doesNotMatch(cardHtml(html, "Recommendation 2"), /<button|Signed order/);
      await assert.rejects(chooseOption({
        threadId, proposal: card, option: { label: "Sign Order", orderKey: key },
        answerToken: token, providerToken: token, orderset: "adrenal_incidentaloma",
      }));
      assert.equal(fetch.mock.callCount(), 0);
    }
    const View = surface === "wire" ? AgentWire : CaseView;
    const labelOnly = { ...v2.card, body: { ...v2.card.body, proposal_type: undefined, details: { option_a: "Sign Order" } } };
    const unbound = render(View, { messages: [...events.slice(0, -1), labelOnly] });
    assert.doesNotMatch(cardHtml(unbound.html, "Recommendation 2"), /<button|Signed order/);
    // Neither a standalone target alias nor a gate for the previous digest can satisfy the card.
    for (const gate of [{ ...v2.gate, target_id: v2.order.message_id }, v1.gate]) {
      assert.doesNotMatch(cardHtml(render(View, { gates: [gate] }).html, "Recommendation 2"), /<button|Signed order/);
    }
  });
}

test("an answered radiology protocol choice cannot sign; its provider recommendation signs once", async (t) => {
  const { key, events, v2, render } = await orderEpisode();
  const choice = msg("choice", "proposal", {
    proposal_type: "incidental_rad_protocol", summary: "Protocol selection",
    details: { prompt_kind: "incidental_rad_protocol", option_a: "Select MRI", order_key_a: key },
    context_items: [{ label: "to:radiologist" }],
  }, { role: "radiologist", actor_type: "agent" });
  const answer = { ...msg("selection", "answer", { text: "Select MRI" }, { role: "radiologist", actor_type: "human" }), in_reply_to: "choice" };
  const calls = captureActions(t);
  const view = render(AgentWire, { messages: [choice, answer, ...events] });
  const row = cardHtml(view.html, "Protocol selection");
  assert.match(row, /Chosen · Select MRI/);
  assert.doesNotMatch(row, /Sign order/);
  await clickSign(view, "option-sign");
  assert.deepEqual(calls, [expectedApproval(v2)]);
});

test("Case B standalone sign follows the current digest and a fresh Cat 1 receipt obligation", async (t) => {
  const { events, v1, v2, render } = await orderEpisode(true);
  const calls = captureActions(t);
  for (const skew of [{ gates: [v1.gate] }, { hash: "" }, { messages: [...events, { ...events[0], message_id: "new-finding" }] }]) {
    const button = render(CaseView, skew).buttons.find((b) => b.children === "Sign order");
    assert.equal(button?.disabled, true);
  }
  assert.deepEqual(calls, []);
  await clickSign(render(CaseView), "primary block");
  assert.deepEqual(calls, [expectedApproval(v2)]);

  // Theater-1 Workstream D: signed CTA Pulmonary Arteries vs unsigned Anticoagulation consultation.
  const heroThread = {
    thread_id: threadId,
    accession: heroAccession,
    scenario_id: "hero.dvt-pe",
    patient_ref: "Patient/syn-patient-casea",
    category: 1,
    state: "ACKNOWLEDGED",
    participants: [provider],
    updated_at: "2026-12-01T01:00:00Z",
  };
  const heroFinding = msg("hero-finding", "finding", { category: 2, accession: heroAccession, summary: "Acute DVT" });
  const safety = msg("hero-safety", "safety_net", { category: 1 }, { role: "patient_gateway", actor_type: "system" });
  const heroAck = msg("hero-ack", "status", { code: "acknowledged", target_message_id: "hero-safety" }, provider);
  const ctaDraft = msg("cta-draft", "order_draft", {
    ...draft,
    order_key: "cta_pe",
    display: "CTA Pulmonary Arteries",
    priority: "stat",
    fhir_draft_ref: `${draftResourceRef}/_history/1`,
  });
  const consultDraft = msg("consult-draft", "order_draft", {
    order_key: "anticoagulation_consult",
    display: "Anticoagulation consultation",
    resource_type: draft.resource_type,
    status: "draft",
    intent: "proposal",
    priority: "routine",
    fhir_draft_ref: `${draft.resource_type}/syn-consult/_history/1`,
    cautions: [ORDER_CAUTIONS.anticoagulation_consult],
  });
  const ctaHash = await computeSubjectHash(ctaDraft.body);
  const consultHash = await computeSubjectHash(consultDraft.body);
  const ctaApproval = msg(
    "cta-approval",
    "approval",
    { gate_type: "order_draft", target_id: "cta_pe", subject_hash: ctaHash, decision: "approved", fhir_version_ref: ctaDraft.body.fhir_draft_ref },
    provider,
  );
  const consultGate = { gate_type: "order_draft", target_id: "anticoagulation_consult", subject_hash: consultHash };
  const heroEvents = [heroFinding, safety, heroAck, ctaDraft, consultDraft, ctaApproval];
  const heroVerified = Object.fromEntries(heroEvents.map((m) => [m.message_id, true]));
  const heroSigned = verifiedSignedOrders(heroEvents, { "cta-draft": ctaHash, "consult-draft": consultHash }, heroVerified);
  rendering = {
    buttons: [],
    refreshed: Promise.withResolvers(),
    feeds: [
      {
        thread: { ...heroThread, open_gates: [consultGate] },
        events: heroEvents,
        orderHash: ctaHash,
        orderHashes: { cta_pe: ctaHash, anticoagulation_consult: consultHash },
        signedOrders: heroSigned,
        verified: heroVerified,
      },
      undefined,
      { ack: "hero-ack", text: "Synthetic receipt" },
    ],
  };
  const heroHtml = renderToStaticMarkup(
    createElement(CaseView, {
      id: threadId,
      token,
      persona: provider,
      offline: false,
      onProvenance: () => {},
    }),
  );
  const sectionFor = (testId) => {
    const match = heroHtml.match(new RegExp(`<section[^>]*data-testid="${testId}"[^>]*>[\\s\\S]*?<\\/section>`));
    assert.ok(match, `Missing section for ${testId}`);
    return match[0];
  };
  const ctaSection = sectionFor("cta_pe");
  assert.match(ctaSection, /class="panel approval-card is-signed"/);
  assert.match(ctaSection, /data-order-state="signed"/);
  assert.match(ctaSection, /class="order-status-pill is-signed">Signed order<\/span>/);
  assert.doesNotMatch(ctaSection, />Sign order<\/button>/);

  const consultSection = sectionFor("anticoagulation_consult");
  assert.match(consultSection, /class="panel approval-card is-draft-unsigned is-high-risk"/);
  assert.match(consultSection, /data-order-state="draft"/);
  assert.match(consultSection, /class="order-status-pill is-draft-caution">Unsigned Draft<\/span>/);
  assert.match(consultSection, /Draft order · Priority: routine/);
  assert.match(consultSection, /class="approval-section cautions caution-callout"/);
  assert.match(consultSection, /order-caution-icon/);
  assert.match(consultSection, /POD5 Bleeding-Risk Caution/);
  assert.ok(consultSection.includes(ORDER_CAUTIONS.anticoagulation_consult));
  assert.doesNotMatch(consultSection, /Order Signed|Signed order/i);
  const signButtons = rendering.buttons.filter((b) => b.children === "Sign order");
  assert.equal(signButtons.length, 1);
  assert.equal(signButtons[0].className, "secondary block");
  assert.equal(signButtons[0].disabled, false);
});

test("readback selection and final display distinguish explicit history from receipt-linked logical refs", async () => {
  const { key, events, v1, v2, thread, render } = await orderEpisode(true);
  const logical = v1.ref.split("/_history/")[0];
  const activeRef = `${draft.resource_type}/syn-active/_history/`;
  const version = activeRef + "1", nextVersion = activeRef + "2";
  function value(...refs) {
    return { source: "Synthetic HAPI", resource: {
      resourceType: draft.resource_type, id: "syn-active", status: "active", intent: "order",
      subject: { reference: thread.patient_ref }, meta: { versionId: "1" }, basedOn: refs.map((reference) => ({ reference })),
    } };
  }
  for (const refs of [[v1.ref], [logical], [logical, v1.ref]]) {
    assert.doesNotMatch(render(CaseView, { chart: { ehr_readback: value(...refs) } }).html, /<dt>Order ID/);
  }
  const current = orderState(key, events, [], [v2.gate], v2.hash);
  const normalized = value(logical);
  const receipts = { [v1.hash]: { fhir_version_ref: version, ehr_readback: normalized } };
  assert.deepEqual(readbackFor(current, receipts, normalized), { version: undefined, readback: undefined });
  receipts[v2.hash] = { fhir_version_ref: nextVersion };
  assert.equal(readbackFor(current, receipts, normalized).readback, undefined);
  const activated = value(logical);
  activated.resource.meta.versionId = "2";
  assert.deepEqual(readbackFor(current, receipts, activated), { version: nextVersion, readback: activated });
  for (const [refs, receipt, matches] of [
    [[v1.ref], version, false], [[logical, v1.ref], version, false], [[logical], undefined, false],
    [[logical], nextVersion, false], [[logical], version, true], [[v2.ref], version, true],
  ]) {
    const html = renderToStaticMarkup(createElement(ReadbackCard, {
      value: value(...refs), version: receipt, draftRef: v2.ref, signed: true, display: "Test", patient: thread.patient_ref,
    }));
    assert.equal(html.includes("<dd>syn-active</dd>"), matches);
    assert.equal(html.includes(`data-fhir-ref="${v2.ref}"`), matches);
  }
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

test("ClinicalText renders bold as text nodes, including literal HTML and unmatched markers", () => {
  const text = readable("See **first** and **<i>second</i>** then **unfinished");
  assert.equal(typeof text, "string");
  assert.equal(renderToStaticMarkup(createElement(ClinicalText, { text })),
    "See <strong>first</strong> and <strong>&lt;i&gt;second&lt;/i&gt;</strong> then unfinished");
  for (const name of ["ClinicalText", "ClinicianChat", "Questions", "CaseView", "AgentWire"]) {
    assert.doesNotMatch(readFileSync(new URL("../src/" + name + ".tsx", import.meta.url), "utf8"), /dangerouslySetInnerHTML/);
  }
});

test("Cat 1 stays solid red, Cat 2 has a red outline and the Hilum launcher is circular", () => {
  const css = readFileSync(new URL("../src/style.css", import.meta.url), "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
  const rule = selector => {
    const blocks = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
      .filter(([, selectors]) => selectors.split(",").some(s => s.trim() === selector))
      .map(([, , body]) => body);
    assert.ok(blocks.length > 0, selector);
    return blocks.join("\n");
  };
  assert.match(rule(".category.cat1"), /background-color:\s*#B91C1C/i);
  assert.match(rule(".category.cat2"), /border:\s*1px solid #DC2626/i);
  assert.match(rule(".category.cat2"), /color:\s*#B91C1C/i);
  const launcher = rule(".clinician-chat-launcher");
  assert.match(launcher, /border-radius:\s*50%/);
  assert.match(launcher, /background:\s*#1B4D5C/i);
  const width = launcher.match(/\bwidth:\s*(\d+px)/)[1];
  assert.equal(launcher.match(/\bheight:\s*(\d+px)/)[1], width);
  // Phase-7 Lane 3: sky/cyan follow-up badge, generous readable chat log, embedded notice collapse, and 3-color coding.
  assert.match(rule(".priority-2"), /color:\s*#0369A1/i);
  assert.match(rule(".chat-messages"), /max-height:\s*min\(280px,\s*40vh\)/);
  assert.match(rule('.shell.embedded .reg-footer [data-testid="regulatory-notice"]'), /display:\s*none/);
  assert.match(rule(".pane-pacs .stage-role-dot"), /background-color:\s*#1D4ED8/i);
  assert.match(rule(".pane-patient .stage-role-dot"), /background-color:\s*#6D28D9/i);
  assert.match(rule(".pane-clinician .stage-role-dot"), /background-color:\s*#0369A1/i);
  assert.match(rule(".wire-msg.side-rad .wire-sender::before"), /background-color:\s*#1D4ED8/i);
  assert.match(rule(".wire-msg.side-patient .wire-sender::before"), /background-color:\s*#6D28D9/i);
  assert.match(rule(".wire-msg.side-provider .wire-sender::before"), /background-color:\s*#0369A1/i);
  // dl.finding-rows must explicitly override generic 2-column `dl` grid so Modality/Finding rows stack cleanly.
  assert.match(rule("dl.finding-rows"), /grid-template-columns:\s*minmax\(0,\s*1fr\)/);
  assert.match(rule(".finding-row"), /grid-template-columns:\s*64px\s+minmax\(0,\s*1fr\)/);
  // Clinical Inbox de-slop: right-aligned status/category pills on both rows and bottom scroll clearance for launcher.
  assert.match(rule(".inbox-card-top"), /justify-content:\s*space-between/);
  assert.match(rule(".inbox-card-top"), /align-items:\s*center/);
  assert.match(rule(".inbox-study"), /justify-content:\s*space-between/);
  assert.match(rule(".inbox-study"), /align-items:\s*center/);
  assert.match(rule(".inbox-list"), /padding-bottom:\s*76px/);
  // Mobile Header 0.0px Parity with Patient Care Portal (:3200).
  const markSvg = readFileSync(new URL("../public/mark.svg", import.meta.url), "utf8");
  assert.match(markSvg, /fill="#FFFFFF"/);
  assert.match(rule(".mast"), /height:\s*52px/);
  assert.match(rule(".mast"), /padding:\s*0 12px/);
  assert.match(rule(".brand"), /gap:\s*10px/);
  assert.match(rule(".brand img"), /width:\s*24px[\s\S]*height:\s*24px[\s\S]*min-width:\s*24px[\s\S]*aspect-ratio:\s*1\s*\/\s*1/);
  assert.match(rule(".mast-title"), /font-family:\s*Inter/);
  assert.match(rule(".mast-title"), /font-size:\s*16px/);
  assert.match(rule(".mast-title"), /font-weight:\s*700/);
  assert.match(rule(".mast-title"), /line-height:\s*1\.25/);
  assert.match(rule(".mast-title"), /letter-spacing:\s*-0\.02em/);
  assert.match(css, /@media\s*\(max-width:\s*320px\)\s*\{[\s\S]*?\.brand\s*\{[\s\S]*?gap:\s*8px;[\s\S]*?\.mast-title\s*\{[\s\S]*?font-size:\s*13\.5px;/);
  // Theater-1 Workstream D: signed vs unsigned high-risk draft order cards and amber caution callout.
  assert.match(rule(".approval-card.is-signed"), /background-color:\s*#F0FDF4/i);
  assert.match(rule(".approval-card.is-draft-unsigned.is-high-risk"), /border:\s*1\.5px dashed #D97706/i);
  assert.match(rule(".order-status-pill.is-signed"), /background-color:\s*#166534/i);
  assert.match(rule(".order-status-pill.is-draft-caution"), /background-color:\s*#FEF3C7/i);
  assert.match(rule(".approval-card .cautions.caution-callout"), /border:\s*1\.5px solid #D97706/i);
  assert.match(rule(".secondary"), /border:\s*1\.5px solid #94A3B8/i);
});

test("signed order receipts require two verified envelopes bound to the same thread, order key and revision", async () => {
  const { v1, v2 } = await orderEpisode();
  const { order, approval } = v2;
  const hashes = await draftHashes([v1.order, order]);
  const verified = { [approval.message_id]: true, [order.message_id]: true };
  const project = (a = approval, signatures = verified) => verifiedSignedOrders([order, a], hashes, signatures);
  assert.deepEqual(project(), [{
    orderKey: order.body.order_key, display: order.body.display, draft: order, approval, draftRef: v2.ref,
  }]);
  assert.deepEqual(verifiedSignedOrders([order], hashes, verified), []);
  for (const id of Object.keys(verified)) assert.deepEqual(project(approval, { ...verified, [id]: false }), []);
  assert.deepEqual(project({ ...approval, thread_id: "another-thread" }), []);
  assert.deepEqual(project({ ...approval, sender: order.sender }), []);
  for (const changes of [
    { gate_type: "patient_instruction" }, { decision: "denied" }, { subject_hash: v1.hash },
    { fhir_version_ref: v1.ref }, { target_id: "other-order" }, { target_id: order.message_id },
    { target_id: v2.ref }, { target_id: v2.ref.split("/")[1] },
  ]) {
    assert.deepEqual(project({ ...approval, body: { ...approval.body, ...changes } }), [], JSON.stringify(changes));
  }
});

test("Seed #1: approveDisclosure verifies subject_hash, rejects tampered subjects with 409 SUBJECT_CHANGED before fetch, and posts bound approval", async (t) => {
  const studyUid = "2.25.339812623941248221255554995207735409444";
  const summary = "Stable liver lesion matching outside oncology report; care team reviewing continuity plan.";
  const sourceRefs = ["DiagnosticReport/syn-dr-d-outside-onc"];
  const subjectHash = await computeSubjectHash({
    version: 1,
    study_instance_uid: studyUid,
    text: summary,
    source_refs: sourceRefs,
  });
  const targetId = "disclosure:" + studyUid;
  const gate = { gate_type: "disclosure", target_id: targetId, subject_hash: subjectHash };

  const noFetch = t.mock.method(globalThis, "fetch", () => assert.fail("unexpected fetch"));
  for (const [label, args] of [
    ["tampered summary text", [gate, summary + " (edited)", studyUid, sourceRefs]],
    ["tampered source_refs", [gate, summary, studyUid, ["DiagnosticReport/other"]]],
    ["malformed subject_hash", [{ ...gate, subject_hash: "not-a-sha256" }, summary, studyUid, sourceRefs]],
    ["wrong gate_type", [{ ...gate, gate_type: "order_draft" }, summary, studyUid, sourceRefs]],
  ]) {
    await assert.rejects(approveDisclosure(token, threadId, ...args), (error) => {
      assert.ok(error instanceof RequestFailure, label);
      assert.equal(error.status, 409, label);
      assert.equal(error.code, "SUBJECT_CHANGED", label);
      return true;
    });
  }
  assert.equal(noFetch.mock.callCount(), 0);

  const actions = captureActions(t, { message_id: "disclosure-approval-1" });
  await approveDisclosure(token, threadId, gate, summary, studyUid, sourceRefs);
  assert.deepEqual(actions, [
    {
      action: "approve",
      gate_type: "disclosure",
      target_id: targetId,
      subject_hash: subjectHash,
      thread_id: threadId,
      idempotency_key: `disclosure:${targetId}:${subjectHash.slice(0, 24)}:approve`,
    },
  ]);

  // disclosureRequest requires verified[request.message_id] === true
  const reqMsg = {
    message_id: "disc-req-cv",
    thread_id: threadId,
    type: "approval_request",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { gate_type: "disclosure", target_id: targetId, subject_hash: subjectHash, summary },
  };
  const companion = {
    message_id: "disc-q-cv",
    thread_id: threadId,
    type: "question",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { text: summary, context_items: [{ label: "to:ordering_provider", fhir_refs: sourceRefs }] },
  };
  assert.equal(disclosureRequest([reqMsg, companion], gate, { "disc-req-cv": false, "disc-q-cv": true }), undefined);
  assert.deepEqual(disclosureRequest([reqMsg, companion], gate, { "disc-req-cv": true, "disc-q-cv": true }), {
    request: reqMsg,
    summary,
    studyUid,
    sourceRefs,
  });
});

test("Seed #1: CaseView renders open verified disclosure gate card and approves exact subject_hash on click", async (t) => {
  const studyUid = "2.25.339812623941248221255554995207735409444";
  const summary = "Known liver lesion unchanged from outside oncology comparison; awaiting clinician release.";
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
    message_id: "cv-disc-1",
    thread_id: threadId,
    type: "approval_request",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { gate_type: "disclosure", target_id: targetId, subject_hash: subjectHash, summary },
  };
  const companion = {
    message_id: "cv-disc-q",
    thread_id: threadId,
    type: "question",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { text: summary, context_items: [{ label: "to:ordering_provider", fhir_refs: sourceRefs }] },
  };
  const finding = {
    message_id: "cv-finding-d",
    thread_id: threadId,
    type: "finding",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { category: 2, accession: "SYN-ACC-D002", summary: "Hepatic observation" },
  };
  const caseDThread = {
    thread_id: threadId,
    accession: "SYN-ACC-D002",
    scenario_id: "followup.incidental",
    patient_ref: "Patient/syn-patient-cased",
    category: 2,
    state: "DELIVERED",
    open_gates: [gate],
    participants: [provider],
    updated_at: "2026-12-01T01:00:00Z",
  };
  const actions = captureActions(t, { message_id: "cv-disc-approved" });
  const refreshed = Promise.withResolvers();
  rendering = {
    buttons: [],
    refreshed,
    feeds: [
      { thread: caseDThread, events: [finding, reqMsg, companion], orderHashes: {}, verified: { "cv-disc-1": true, "cv-disc-q": true } },
      undefined,
      undefined,
    ],
  };
  const html = renderToStaticMarkup(
    createElement(CaseView, {
      id: threadId,
      token,
      persona: provider,
      offline: false,
      onProvenance: () => {},
      standalone: true,
      links: new Map(),
    }),
  );
  assert.match(html, /data-testid="disclosure-gate"/);
  assert.ok(html.includes(summary));
  assert.ok(html.includes("Digest " + subjectHash.slice(0, 12)));
  const approveBtn = rendering.buttons.find((b) => b["data-testid"] === "approve-disclosure");
  assert.ok(approveBtn);
  assert.equal(approveBtn.disabled, false);
  approveBtn.onClick();
  await refreshed.promise;
  assert.deepEqual(actions, [
    {
      action: "approve",
      gate_type: "disclosure",
      target_id: targetId,
      subject_hash: subjectHash,
      thread_id: threadId,
      idempotency_key: `disclosure:${targetId}:${subjectHash.slice(0, 24)}:approve`,
    },
  ]);
});

test("#209: createHero enrolls all covering DO/PA/NP, Care Nav, and Tech personas without duplicates", async (t) => {
  let payload;
  t.mock.method(globalThis, "fetch", async (path, init) => {
    assert.equal(path, "/v1/threads");
    payload = JSON.parse(init.body);
    return Response.json(payload);
  });
  await createHero(token, personas[0]);
  const ids = payload.participants.map((p) => p.participant_id);
  assert.equal(new Set(ids).size, ids.length, "Expected deduplicated participants");
  for (const required of [
    "demo-provider",
    "demo-covering-do",
    "demo-covering-pa",
    "demo-covering-np",
    "demo-navigator",
    "demo-technologist",
    "demo-radiologist",
    "demo-patient",
    "radiologist-agent",
    "provider-agent",
    "technologist-agent",
    "navigator-agent",
  ]) {
    assert.ok(ids.includes(required), "Missing participant in createHero: " + required);
  }
});

test("#209: quickPrompts keeps Case A JUDGE_PRESETS verbatim and never leaks Case A DVT prompts onto unlisted accessions", () => {
  const heroExpected = [
    ["Medication", JUDGE_PRESETS.Medication],
    ["Imaging", JUDGE_PRESETS.Imaging],
  ];
  assert.deepEqual(quickPrompts(heroAccession), heroExpected);
  assert.deepEqual(quickPrompts(undefined), heroExpected);

  for (const acc of ["SYN-ACC-E001", "SYN-ACC-D001", "SYN-ACC-CUSTOM"]) {
    const prompts = quickPrompts(acc);
    assert.ok(prompts.length >= 2, `Expected generic prompts for ${acc}`);
    const joined = prompts.map(([, q]) => q).join(" ");
    assert.doesNotMatch(joined, /\bDVT\b|anticoagulation|ultrasound clip/i, `Case A leak on ${acc}`);
  }
});

test("#209: CaseView uses initialPatient demographics for Case B header before /context loads", () => {
  const caseBThread = {
    thread_id: "case-b-tid",
    accession: "SYN-ACC-B001",
    scenario_id: "critical.two-party",
    patient_ref: "Patient/syn-patient-caseb",
    category: 1,
    state: "DELIVERED",
    open_gates: [{ gate_type: "finding_ack", target_id: "f-b", category: 1 }],
    participants: [provider],
    updated_at: "2026-12-01T01:00:00Z",
  };
  const finding = {
    message_id: "f-b",
    thread_id: "case-b-tid",
    type: "finding",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { category: 1, accession: "SYN-ACC-B001", summary: "Pulmonary embolism" },
  };
  const initialPatient = {
    id: "syn-patient-caseb",
    name: [{ given: ["Desmond"], family: "SYNTHETIC-CASEB" }],
    birthDate: "1965-03-24",
    gender: "male",
    identifier: [{ value: "SYN-MRN-000002", type: { coding: [{ code: "MR" }] } }],
  };
  rendering = {
    buttons: [],
    refreshed: Promise.withResolvers(),
    feeds: [{ thread: caseBThread, events: [finding], orderHashes: {}, verified: {} }, undefined],
  };
  const html = renderToStaticMarkup(
    createElement(CaseView, {
      id: "case-b-tid",
      token,
      persona: provider,
      offline: false,
      onProvenance: () => {},
      standalone: true,
      links: new Map(),
      initialPatient,
    }),
  );
  assert.ok(html.includes("Desmond"));
  assert.doesNotMatch(html, /SYNTHETIC-CASEB/);
  assert.ok(html.includes("DOB 1965-03-24"));
  assert.ok(html.includes("MRN SYN-MRN-000002"));
});

test("B4-08a evidence.ts: referenceLabel scopes cta/tka rules to order/procedure refs with token boundaries", () => {
  const sr = "Service" + "Request";
  assert.equal(referenceLabel("Observation/syn-obs-c-lactate"), "Clinical measurement");
  assert.equal(referenceLabel("Observation/syn-obs-tka-note"), "Clinical measurement");
  assert.equal(referenceLabel(sr + "/syn-sr-octa-1"), "Requested examination");
  assert.equal(referenceLabel("Procedure/syn-proc-outkast"), "Surgical procedure");
  assert.equal(referenceLabel("Procedure/syn-proc-tka"), "Surgical procedure (right TKA)");
  assert.equal(referenceLabel(sr + "/syn-sr-cta-pe"), "CTA Pulmonary Arteries order");
});

test("B4-08a approvals.ts (F-02): disclosure requires verified radiologist companion and fails closed with 409 SUBJECT_CHANGED when absent", async (t) => {
  const studyUid = "2.25.339812623941248221255554995207735409444";
  const summary = "Stable liver lesion matching outside oncology report.";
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
    message_id: "disc-req-f02",
    thread_id: threadId,
    type: "approval_request",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { gate_type: "disclosure", target_id: targetId, subject_hash: subjectHash, summary },
  };
  const spoofedCompanion = {
    message_id: "disc-q-spoof",
    thread_id: threadId,
    type: "question",
    sender: { role: "ordering_provider", actor_type: "human", participant_id: "demo-provider" },
    body: { text: summary, context_items: [{ label: "to:ordering_provider", fhir_refs: ["DiagnosticReport/spoof"] }] },
  };
  const validCompanion = {
    message_id: "disc-q-f02",
    thread_id: threadId,
    type: "question",
    sender: { role: "radiologist", actor_type: "human", participant_id: "demo-radiologist" },
    body: { text: summary, context_items: [{ label: "to:ordering_provider", fhir_refs: sourceRefs }] },
  };
  // Unverified companion or spoofed non-radiologist companion must not be trusted.
  assert.equal(
    disclosureRequest([reqMsg, validCompanion], gate, { "disc-req-f02": true, "disc-q-f02": false }),
    undefined,
  );
  assert.equal(
    disclosureRequest([reqMsg, spoofedCompanion], gate, { "disc-req-f02": true, "disc-q-spoof": true }),
    undefined,
  );
  // Valid verified radiologist companion succeeds even when a spoofed question appears later.
  assert.deepEqual(
    disclosureRequest([reqMsg, validCompanion, spoofedCompanion], gate, {
      "disc-req-f02": true,
      "disc-q-f02": true,
      "disc-q-spoof": true,
    }),
    { request: reqMsg, summary, studyUid, sourceRefs },
  );
  // approveDisclosure must fail closed with 409 SUBJECT_CHANGED and 0 fetches when companion refs/studyUid are absent.
  const noFetch = t.mock.method(globalThis, "fetch", async () => {
    throw new Error("Unexpected fetch without verified companion");
  });
  for (const args of [
    [gate, summary, studyUid, undefined],
    [gate, summary, studyUid, []],
    [gate, summary, undefined, sourceRefs],
  ]) {
    await assert.rejects(approveDisclosure(token, threadId, ...args), (error) => {
      assert.ok(error instanceof RequestFailure);
      assert.equal(error.status, 409);
      assert.equal(error.code, "SUBJECT_CHANGED");
      return true;
    });
  }
  assert.equal(noFetch.mock.callCount(), 0);
});

test("CaseView requires verified acknowledgment and EHR activation match before signing/completion", async () => {
  const { readbackMatchesProposal } = await import("../src/ReadbackCard.tsx");
  const { events, v2, thread } = await orderEpisode(true);
  const snapshot = {
    thread: { ...thread, open_gates: [v2.gate] },
    events,
    orderHashes: { [v2.order.body.order_key]: v2.hash },
    signedOrders: [],
    verified: Object.fromEntries(events.map((m) => [m.message_id, true])),
  };
  // Without verified receipt matching ack, Sign order remains disabled.
  rendering = { feeds: [snapshot, undefined, undefined], refreshed: Promise.withResolvers(), buttons: [] };
  renderToStaticMarkup(createElement(CaseView, {
    id: threadId, token, persona: personas[0], offline: false, onProvenance: () => {},
  }));
  const signBtn = rendering.buttons.find((b) => b.children === "Sign order");
  assert.equal(signBtn?.disabled, true);

  // readbackMatchesProposal rejects mismatched code or priority while accepting matching active order.
  const baseOrder = {
    resourceType: draft.resource_type,
    id: "syn-active-1",
    status: "active",
    intent: "order",
    priority: "stat",
    code: { text: "CTA Pulmonary Arteries", coding: [{ system: "http://loinc.org", code: "79077-4" }] },
    subject: { reference: thread.patient_ref },
    meta: { versionId: "1" },
    basedOn: [{ reference: v2.ref }],
  };
  assert.equal(
    readbackMatchesProposal(baseOrder, {
      draftRef: v2.ref,
      version: `${draft.resource_type}/syn-active-1/_history/1`,
      patient: thread.patient_ref,
      code: "79077-4",
      system: "http://loinc.org",
      priority: "stat",
    }),
    true,
  );
  assert.equal(
    readbackMatchesProposal({ ...baseOrder, priority: "routine" }, {
      draftRef: v2.ref,
      version: `${draft.resource_type}/syn-active-1/_history/1`,
      patient: thread.patient_ref,
      code: "79077-4",
      system: "http://loinc.org",
      priority: "stat",
    }),
    false,
  );
  assert.equal(
    readbackMatchesProposal({ ...baseOrder, code: { coding: [{ system: "http://loinc.org", code: "99999-9" }] } }, {
      draftRef: v2.ref,
      version: `${draft.resource_type}/syn-active-1/_history/1`,
      patient: thread.patient_ref,
      code: "79077-4",
      system: "http://loinc.org",
      priority: "stat",
    }),
    false,
  );
  // Missing EHR priority or malformed coding must fail closed when proposal requires them.
  const { priority: _omitted, ...withoutPriority } = baseOrder;
  assert.equal(
    readbackMatchesProposal(withoutPriority, {
      draftRef: v2.ref,
      version: `${draft.resource_type}/syn-active-1/_history/1`,
      patient: thread.patient_ref,
      code: "79077-4",
      system: "http://loinc.org",
      priority: "stat",
    }),
    false,
  );
  assert.equal(
    readbackMatchesProposal({ ...baseOrder, code: {} }, {
      draftRef: v2.ref,
      version: `${draft.resource_type}/syn-active-1/_history/1`,
      patient: thread.patient_ref,
      code: "79077-4",
      system: "http://loinc.org",
      priority: "stat",
    }),
    false,
  );

  // B1: AgentWire also locks Sign order when receipt verification is missing or draft signature is unverified.
  const ep = await orderEpisode(false);
  const wireSnap = {
    thread: { ...ep.thread, open_gates: [ep.v2.gate] },
    messages: ep.events,
    events: ep.events,
    orderHashes: { [ep.key]: ep.v2.hash },
    signedOrders: [],
    verified: Object.fromEntries(ep.events.map((m) => [m.message_id, true])),
  };
  rendering = { feeds: [wireSnap, undefined, undefined], refreshed: Promise.withResolvers(), buttons: [] };
  renderToStaticMarkup(createElement(AgentWire, {
    threadId, token, tokenFor: async () => token, mode: "between", display: "inline",
    casesRead: 0, exchanges: 0, onStatus() {},
  }));
  const wireBtnNoReceipt = rendering.buttons.find((b) => b.children === "Sign order");
  assert.equal(wireBtnNoReceipt?.disabled, true);

  // Unverified order_draft signature disables signing on both CaseView and AgentWire even with a verified receipt.
  const unverifiedSnap = { ...wireSnap, verified: { ...wireSnap.verified, [ep.v2.order.message_id]: false } };
  for (const View of [AgentWire, CaseView]) {
    rendering = {
      feeds: [unverifiedSnap, undefined, { ack: "ack", text: "Synthetic receipt" }],
      refreshed: Promise.withResolvers(),
      buttons: [],
    };
    renderToStaticMarkup(createElement(View, {
      id: threadId, threadId, token, tokenFor: async () => token, persona: personas[0],
      mode: "between", display: "inline", offline: false, onProvenance() {}, onStatus() {},
    }));
    const btn = rendering.buttons.find((b) => b.children === "Sign order");
    assert.equal(btn?.disabled, true);
  }

  // B2: When multiple Cat 1 obligations are answered, receiptGate returns the latest acknowledgment
  // in relay event order regardless of whether safety_net or symptom_report was acknowledged first.
  const cat1Thread = {
    thread_id: threadId, accession: "SYN-ACC-A001", category: 1, scenario_id: "acute.pe",
    patient_ref: "Patient/syn-patient-casea", participants: [provider], open_gates: [],
  };
  const sym = msg("sym-1", "symptom_report", { text: "Shortness of breath" }, { role: "patient", actor_type: "human" });
  const sn = msg("sn-1", "safety_net", { text: "Red flag" }, { role: "system", actor_type: "system" });
  const ackSn = msg("ack-sn", "status", { code: "acknowledged", target_message_id: "sn-1" }, provider);
  const ackSym = msg("ack-sym", "status", { code: "acknowledged", target_message_id: "sym-1" }, provider);
  assert.equal(receiptGate(cat1Thread, [sym, sn, ackSn, ackSym]).ack, "ack-sym");
  assert.equal(receiptGate(cat1Thread, [sym, sn, ackSym, ackSn]).ack, "ack-sn");
});

function makeEd25519Signer(kid) {
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const jwk = { ...publicKey.export({ format: "jwk" }), kid };
  const header = Buffer.from(canonicalizeJcs({ alg: "EdDSA", kid })).toString("base64url");
  return {
    jwk,
    signEnvelope(message) {
      const payload = Buffer.from(canonicalizeJcs(message)).toString("base64url");
      const sig = sign(null, Buffer.from(`${header}.${payload}`), privateKey).toString("base64url");
      return { ...message, signature: { alg: "EdDSA", kid, jws: `${header}..${sig}` } };
    },
  };
}

test("verifyAll scopes verified-envelope cache to active trust snapshot, rejects key conflicts, isolates sessions, and bounds cache size", async (t) => {
  const relaySigner = makeEd25519Signer("jwks-key-1");
  const agentSigner = makeEd25519Signer("agent-key-1");
  const altAgentSigner = makeEd25519Signer("agent-key-1"); // Same kid, different x
  const extraSigner = makeEd25519Signer("agent-key-2");

  const mkMsg = (signer, id) =>
    signer.signEnvelope({
      message_id: id,
      thread_id: threadId,
      type: "question",
      sender: { role: "ordering_provider", actor_type: "agent", participant_id: "provider-agent" },
      body: { text: "Synthetic message " + id },
    });

  // 1. Revoking a previously-trusted key in /v1/directory/agents + cache refresh makes verifyAll return false.
  resetSigningKeyCache();
  let jwksKeys = [relaySigner.jwk];
  let dirAgents = [{ public_jwk: agentSigner.jwk }];
  let keyFetches = 0;
  t.mock.method(globalThis, "fetch", async (path) => {
    if (path === "/v1/jwks") {
      keyFetches++;
      return Response.json({ keys: jwksKeys });
    }
    if (path === "/v1/directory/agents") {
      return Response.json({ agents: dirAgents });
    }
    return Response.json({});
  });

  const agentMsg = mkMsg(agentSigner, "agent-m1");
  assert.deepEqual(await verifyAll([agentMsg], "session-a"), { "agent-m1": true });
  assert.equal(keyFetches, 1);
  // Within TTL for same token, verifyAll hits the trust snapshot without refetching HTTP keys.
  assert.deepEqual(await verifyAll([agentMsg], "session-a"), { "agent-m1": true });
  assert.equal(keyFetches, 1);

  // Remove agent key from directory and refresh snapshot -> previously verified envelope MUST return false!
  dirAgents = [];
  await signingKeys("session-a", undefined, true);
  assert.deepEqual(await verifyAll([agentMsg], "session-a"), { "agent-m1": false });

  // Also test revocation discovered when a second message with a new kid triggers a force refresh inside verifyAll.
  dirAgents = [{ public_jwk: agentSigner.jwk }];
  await signingKeys("session-a", undefined, true);
  assert.deepEqual(await verifyAll([agentMsg], "session-a"), { "agent-m1": true });
  dirAgents = [{ public_jwk: extraSigner.jwk }];
  const extraMsg = mkMsg(extraSigner, "agent-m2");
  assert.deepEqual(await verifyAll([agentMsg, extraMsg], "session-a"), {
    "agent-m1": false,
    "agent-m2": true,
  });

  // 2. Conflicting x for the same kid across JWKS and directory fails closed (false).
  resetSigningKeyCache();
  jwksKeys = [agentSigner.jwk];
  dirAgents = [{ public_jwk: altAgentSigner.jwk }];
  const conflictMsgA = mkMsg(agentSigner, "conflict-a");
  const conflictMsgB = mkMsg(altAgentSigner, "conflict-b");
  assert.deepEqual(await verifyAll([conflictMsgA, conflictMsgB], "session-conflict"), {
    "conflict-a": false,
    "conflict-b": false,
  });

  // 3. Switching session token triggers fresh key lookup without inheriting prior session's cache.
  resetSigningKeyCache();
  const seenTokens = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    const auth = new Headers(init.headers).get("Authorization");
    if (path === "/v1/jwks") {
      seenTokens.push(auth);
      return Response.json({ keys: [relaySigner.jwk] });
    }
    if (path === "/v1/directory/agents") {
      return Response.json({
        agents: auth === "Bearer session-1" ? [{ public_jwk: agentSigner.jwk }] : [],
      });
    }
    return Response.json({});
  });
  assert.deepEqual(await verifyAll([agentMsg], "session-1"), { "agent-m1": true });
  assert.deepEqual(await verifyAll([agentMsg], "session-2"), { "agent-m1": false });
  assert.deepEqual(seenTokens, ["Bearer session-1", "Bearer session-2"]);

  // 4. Out-of-order refresh: an older in-flight refresh cannot overwrite a newer keyCache.
  resetSigningKeyCache();
  const slowJwks = Promise.withResolvers();
  let callNum = 0;
  t.mock.method(globalThis, "fetch", async (path) => {
    if (path === "/v1/jwks") {
      callNum++;
      if (callNum === 1) return slowJwks.promise;
      return Response.json({ keys: [relaySigner.jwk] });
    }
    if (path === "/v1/directory/agents") {
      return Response.json({ agents: callNum === 1 ? [{ public_jwk: agentSigner.jwk }] : [] });
    }
    return Response.json({});
  });
  const olderRefresh = signingKeys("session-race", undefined, true);
  const newerRefresh = signingKeys("session-race", undefined, true);
  const newerKeys = await newerRefresh;
  assert.equal(newerKeys.has(agentSigner.jwk.kid), false);
  slowJwks.resolve(Response.json({ keys: [relaySigner.jwk] }));
  const olderResult = await olderRefresh;
  assert.equal(olderResult.has(agentSigner.jwk.kid), false, "Older refresh must not resurrect revoked key");
  assert.deepEqual(await verifyAll([agentMsg], "session-race"), { "agent-m1": false });

  // 5. Verified cache stays bounded (<= MAX_VERIFIED_CACHE) across >600 distinct verified envelopes.
  resetSigningKeyCache();
  t.mock.method(globalThis, "fetch", async (path) => {
    if (path === "/v1/jwks") return Response.json({ keys: [relaySigner.jwk] });
    if (path === "/v1/directory/agents") return Response.json({ agents: [{ public_jwk: agentSigner.jwk }] });
    return Response.json({});
  });
  const batch = Array.from({ length: 620 }, (_, i) => mkMsg(agentSigner, "bound-" + i));
  const verified = await verifyAll(batch, "session-bound");
  assert.equal(Object.values(verified).every(Boolean), true);
  assert.equal(Object.keys(verified).length, 620);
  assert.ok(verifiedCacheSize() <= MAX_VERIFIED_CACHE, `Expected cache <= ${MAX_VERIFIED_CACHE}, got ${verifiedCacheSize()}`);
  assert.equal(verifiedCacheSize(), MAX_VERIFIED_CACHE);

  // 6. Concurrent expired-TTL refreshes must never return an expired cache containing a revoked key,
  // and keys whose use changes to "enc" must fail closed and invalidate cached verifications.
  resetSigningKeyCache();
  let dirState = "active";
  let refreshCount = 0;
  const secondRefreshGate = Promise.withResolvers();
  let fakeNow = Date.now();
  t.mock.method(Date, "now", () => fakeNow);
  t.mock.method(globalThis, "fetch", async (path) => {
    if (path === "/v1/jwks") {
      refreshCount++;
      if (refreshCount === 3) await secondRefreshGate.promise;
      return Response.json({ keys: [relaySigner.jwk] });
    }
    if (path === "/v1/directory/agents") {
      if (dirState === "active") return Response.json({ agents: [{ public_jwk: agentSigner.jwk }] });
      if (dirState === "enc") return Response.json({ agents: [{ public_jwk: { ...agentSigner.jwk, use: "enc" } }] });
      return Response.json({ agents: [] });
    }
    return Response.json({});
  });
  assert.deepEqual(await verifyAll([agentMsg], "session-ttl"), { "agent-m1": true });
  // Expire TTL and revoke key; launch two concurrent verifyAll calls where the first completes before the second.
  fakeNow += 61_000;
  dirState = "revoked";
  const firstExpiredRefresh = verifyAll([agentMsg], "session-ttl");
  const secondExpiredRefresh = verifyAll([agentMsg], "session-ttl");
  assert.deepEqual(await firstExpiredRefresh, { "agent-m1": false });
  secondRefreshGate.resolve();
  assert.deepEqual(await secondExpiredRefresh, { "agent-m1": false });

  // Active key switched to use:"enc" must fail closed.
  resetSigningKeyCache();
  dirState = "active";
  refreshCount = 0;
  assert.deepEqual(await verifyAll([agentMsg], "session-use"), { "agent-m1": true });
  fakeNow += 61_000;
  dirState = "enc";
  assert.deepEqual(await verifyAll([agentMsg], "session-use"), { "agent-m1": false });
});
