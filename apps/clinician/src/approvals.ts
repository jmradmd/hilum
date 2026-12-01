import {
  CLINICAL_STRINGS,
  computeSubjectHash,
  formatClinicalString,
} from "../../shared";
import { api, RequestFailure, type Draft, type Gate, type Message, type Readback } from "./api";

export const instructionId = "instr.go_to_ed_now";
const slots = {
  nearest_er_name: "Lakeside Memorial Emergency Department",
  nearest_er_address: "250 E Superior St, Chicago, IL 60611",
};
export const instructionSubject = {
  item_id: instructionId,
  slots,
  locale: "en",
  discloses_result: false,
  rendered_text: formatClinicalString(CLINICAL_STRINGS.items[instructionId].instruction, slots),
};
export interface ActionResult {
  ack_id?: string;
  ehr_readback?: Readback;
  fhir_version_ref?: string;
}
export function act(token: string, id: string, payload: Record<string, unknown>, key: string) {
  return api<ActionResult>("/v1/human/actions", token, {
    ...payload,
    thread_id: id,
    idempotency_key: key,
  });
}
function checkHash(gate: Gate, hash: string) {
  if (gate.subject_hash !== hash) throw new RequestFailure(409, "SUBJECT_CHANGED");
}
export async function sendInstruction(
  token: string,
  id: string,
  episode: string,
  gate: Gate | undefined,
  approved: boolean,
  alreadyDelivered = false,
) {
  const subject_hash = await computeSubjectHash(instructionSubject);
  const target_id = gate?.target_id ?? instructionId;
  const base = { gate_type: "patient_instruction", target_id, subject_hash };
  const prefix = "ed:" + episode + ":" + subject_hash.slice(0, 24);
  if (gate) checkHash(gate, subject_hash);
  if (!approved || gate) {
    if (!gate)
      await act(
        token,
        id,
        {
          action: "post",
          type: "approval_request",
          body: { ...base, summary: "Emergency department instruction" },
        },
        prefix + ":request",
      );
    await act(token, id, { action: "approve", ...base }, prefix + ":approve");
  }
  if (!alreadyDelivered) {
    await act(
      token,
      id,
      { action: "post", type: "patient_instruction", body: { ...instructionSubject, subject_hash } },
      prefix + ":send",
    );
  }
}
export function eligibleDraft(body: Partial<Draft>): body is Draft {
  return (
    body.order_key === "cta_pe" &&
    body.status === "draft" &&
    body.intent === "proposal" &&
    /^ServiceRequest\/[\w.-]+\/_history\/[\w.-]+$/.test(body.fhir_draft_ref ?? "") &&
    Array.isArray(body.cautions) &&
    body.cautions.some((c) => c.includes("V/Q")) &&
    !body.cautions.some((c) => /prednisone|\b8640\b/i.test(c))
  );
}
// Any other order proposal must be the exact versioned draft for its own order key.
export function eligibleProposal(body: Partial<Draft>, orderKey: string): body is Draft {
  if (orderKey === "cta_pe") return eligibleDraft(body);
  return (
    body.order_key === orderKey &&
    body.status === "draft" &&
    body.intent === "proposal" &&
    /^ServiceRequest\/[\w.-]+\/_history\/[\w.-]+$/.test(body.fhir_draft_ref ?? "") &&
    !(body.cautions ?? []).some((c) => /prednisone|\b8640\b/i.test(c))
  );
}
export interface Orderset {
  orderset: string;
  orders: readonly string[];
}
// Approved ordersets per scenario (config/ordersets). The provider rejects any mismatch.
const GUIDELINE_ORDERSETS: Record<string, Orderset & { scenario: string }> = {
  "SYN-ACC-B001": {
    scenario: "critical.two-party",
    orderset: "critical_pe",
    orders: ["pert_consult", "tte_rv_strain"],
  },
  "SYN-ACC-C001": {
    scenario: "followup.incidental",
    orderset: "adrenal_incidentaloma",
    orders: ["adrenal_mri_or_ct_followup", "plasma_metanephrines", "serum_aldosterone"],
  },
};
export const heroOrderset: Orderset = { orderset: "pe", orders: ["cta_pe", "anticoagulation_consult"] };
export function guidelineOrderset(thread: { accession: string; scenario_id: string }): Orderset | undefined {
  const spec = GUIDELINE_ORDERSETS[thread.accession];
  return spec && spec.scenario === thread.scenario_id ? spec : undefined;
}
// Interval metadata lives on the FHIR resource, not the draft body.
export const ORDER_INTERVALS: Record<string, string> = { adrenal_mri_or_ct_followup: "12 months" };

// Subject hash of every order_draft envelope, keyed by message id, so each approval binds to its own revision.
export async function draftHashes(events: Message[]): Promise<Record<string, string>> {
  const out: Record<string, string> = {};
  for (const m of events) if (m.type === "order_draft") out[m.message_id] = await computeSubjectHash(m.body);
  return out;
}

export interface SignedOrder {
  orderKey: string;
  display: string;
  draft: Message;
  approval: Message;
  draftRef: string;
}

// The one rule for "Order Signed": a signature-verified human approval of an order_draft gate whose
// target and subject hash match a signature-verified order_draft on the same thread. The latest
// signed revision per order key wins. No local flag can produce an entry.
export function verifiedSignedOrders(
  events: Message[],
  hashes: Record<string, string>,
  verified: Record<string, boolean>,
): SignedOrder[] {
  const signed = new Map<string, SignedOrder>();
  events.forEach((approval, index) => {
    const b = approval.body;
    const version = (b as { fhir_version_ref?: unknown }).fhir_version_ref;
    if (
      approval.type !== "approval" ||
      approval.sender.actor_type !== "human" ||
      b.gate_type !== "order_draft" ||
      b.decision !== "approved" ||
      !b.subject_hash ||
      verified[approval.message_id] !== true
    )
      return;
    const draft = events
      .slice(0, index)
      .filter((m) => {
        const ref = m.body.fhir_draft_ref ?? "";
        return (
          m.type === "order_draft" &&
          m.thread_id === approval.thread_id &&
          verified[m.message_id] === true &&
          hashes[m.message_id] === b.subject_hash &&
          [m.body.order_key, m.message_id, ref, ref.split("/")[1]].includes(b.target_id) &&
          (version === undefined || version === ref)
        );
      })
      .at(-1);
    const orderKey = draft?.body.order_key;
    if (!draft || !orderKey) return;
    signed.set(orderKey, {
      orderKey,
      display: draft.body.display ?? orderKey,
      draft,
      approval,
      draftRef: draft.body.fhir_draft_ref ?? "",
    });
  });
  return [...signed.values()];
}

export async function signOrder(token: string, id: string, gate: Gate, orderSubject: Draft) {
  const subject_hash = await computeSubjectHash(orderSubject);
  checkHash(gate, subject_hash);
  const fhir_version_ref = orderSubject.fhir_draft_ref;
  return act(
    token,
    id,
    {
      action: "approve",
      gate_type: "order_draft",
      target_id: gate.target_id,
      subject_hash,
      body: { fhir_version_ref },
    },
    "sign:" + subject_hash,
  );
}

// Disclosure gates: the radiologist's approval_request carries only the summary and its digest.
// The full subject (study UID and source refs) travels on the companion question, when present.
export interface DisclosureRequest {
  request: Message;
  summary: string;
  studyUid?: string;
  sourceRefs?: string[];
}
const DISCLOSURE_PREFIX = "disclosure:";
const HEX64 = /^[0-9a-f]{64}$/;
export function disclosureRequest(
  events: Message[],
  gate: Gate,
  verified: Record<string, boolean>,
): DisclosureRequest | undefined {
  if (gate.gate_type !== "disclosure" || !gate.subject_hash) return undefined;
  const request = events
    .filter(
      (m) =>
        m.type === "approval_request" &&
        m.body.gate_type === "disclosure" &&
        m.body.target_id === gate.target_id &&
        m.body.subject_hash === gate.subject_hash &&
        typeof m.body.summary === "string" &&
        m.body.summary.length > 0 &&
        verified[m.message_id] === true,
    )
    .at(-1);
  if (!request) return undefined;
  const summary = request.body.summary!;
  const studyUid = gate.target_id.startsWith(DISCLOSURE_PREFIX)
    ? gate.target_id.slice(DISCLOSURE_PREFIX.length) || undefined
    : undefined;
  const refsOf = (m: Message) =>
    (m.body.context_items ?? []).flatMap((c) => (Array.isArray(c.fhir_refs) ? c.fhir_refs : []));
  const companion = events
    .filter(
      (m) =>
        m.type === "question" &&
        m.body.text === summary &&
        verified[m.message_id] === true &&
        m.sender.role === "radiologist" &&
        m.sender.participant_id === request.sender.participant_id &&
        refsOf(m).length > 0,
    )
    .at(-1);
  if (!companion) return undefined;
  return { request, summary, studyUid, sourceRefs: refsOf(companion) };
}
// Approve the exact summary digest. The verified radiologist companion subject must be present so
// the digest is always recomputed locally first; any mismatch or absence fails closed as SUBJECT_CHANGED.
export async function approveDisclosure(
  token: string,
  threadId: string,
  gate: Gate,
  reqSummary: string,
  studyUid?: string,
  sourceRefs?: string[],
) {
  const subject_hash = gate.subject_hash ?? "";
  if (gate.gate_type !== "disclosure" || !HEX64.test(subject_hash) || !reqSummary || !studyUid || !sourceRefs?.length)
    throw new RequestFailure(409, "SUBJECT_CHANGED");
  checkHash(
    gate,
    await computeSubjectHash({
      version: 1,
      study_instance_uid: studyUid,
      text: reqSummary,
      source_refs: sourceRefs,
    }),
  );
  return act(
    token,
    threadId,
    { action: "approve", gate_type: "disclosure", target_id: gate.target_id, subject_hash },
    "disclosure:" + gate.target_id + ":" + subject_hash.slice(0, 24) + ":approve",
  );
}
