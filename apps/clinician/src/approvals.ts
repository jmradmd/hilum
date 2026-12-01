import {
  CLINICAL_STRINGS,
  computeSubjectHash,
  formatClinicalString,
} from "../../shared";
import { api, RequestFailure, type Draft, type Gate, type Readback } from "./api";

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
