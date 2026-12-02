// Built-in role harnesses for the Harness Wizard. Facts mirror config/roles/arsenal/**/*.yaml (read-only),
// rewritten in plain clinical English. Synthetic, research and evaluation use only.

export type WireFamily = "radiologist" | "md-do" | "np-pa" | "rad-tech" | "scheduler" | "navigator";
export type FilterKey = "all" | "radiologist" | "ordering" | "nppa" | "tech" | "navigation";
export type Category = 1 | 2 | 3;
export type Escalation = Record<Category, { timer: string; target: string }>;
export type Option = { id: string; label: string };

export const FILTERS: readonly { key: FilterKey; label: string }[] = [
  { key: "all", label: "All" },
  { key: "radiologist", label: "Radiologist" },
  { key: "ordering", label: "Ordering Clinician" },
  { key: "nppa", label: "NP / PA" },
  { key: "tech", label: "Imaging Technologist" },
  { key: "navigation", label: "Navigation & Access" },
];

export const FAMILY_LABEL: Record<WireFamily, string> = {
  radiologist: "Radiologist",
  "md-do": "Ordering Clinician (MD / DO)",
  "np-pa": "NP / PA",
  "rad-tech": "Imaging Technologist",
  scheduler: "Scheduling & Access",
  navigator: "Navigation",
};

// Compact family pill for arsenal card eyebrows; the full label stays in filters and the Creator.
export const FAMILY_SHORT: Record<WireFamily, string> = {
  radiologist: "Radiologist",
  "md-do": "MD / DO",
  "np-pa": "NP / PA",
  "rad-tech": "Tech",
  scheduler: "Scheduling",
  navigator: "Navigation",
};

export const FAMILY_FILTER: Record<WireFamily, FilterKey> = {
  radiologist: "radiologist",
  "md-do": "ordering",
  "np-pa": "nppa",
  "rad-tech": "tech",
  scheduler: "navigation",
  navigator: "navigation",
};

export const FAMILY_SUBS: Record<WireFamily, readonly string[]> = {
  radiologist: ["abdominal", "chest", "neuro", "msk", "ir", "breast"],
  "md-do": ["ed", "hospitalist", "ortho", "oncology", "pcp"],
  "np-pa": ["ed", "hospitalist", "ortho", "oncology", "pcp"],
  "rad-tech": ["ct", "mri", "us", "xray-fluoro"],
  scheduler: [],
  navigator: ["patient-care-advocate", "transporter", "reading-room-coordinator"],
};

// Only a named ordering or covering MD, DO, PA or NP may acknowledge a critical result.
export const MAY_ACKNOWLEDGE: Record<WireFamily, boolean> = {
  radiologist: false,
  "md-do": true,
  "np-pa": true,
  "rad-tech": false,
  scheduler: false,
  navigator: false,
};

export const TOOL_LABEL: Record<string, string> = {
  "viewer.measure": "Measure and segment",
  "priors.compare": "Compare with priors",
  "guideline.lookup": "Look up guidelines",
  "protocol.select": "Choose the scan protocol",
  "report.draft_preliminary": "Draft preliminary report",
  "finding.notify_accountable_lip": "Notify the accountable clinician",
  "report.sign_final": "Sign the final report",
  "order.draft_service_request": "Draft imaging orders",
  "order.sign": "Sign orders",
  "ack.close_accountable_receipt": "Acknowledge for the clinician",
  "patient.disclose_result": "Share results with the patient",
  "ehr.write": "Write to the chart",
  "fhir.read_chart": "Read the chart",
  "report.read_final_and_preliminary": "Read imaging reports",
  "patient_instructions.draft": "Draft patient instructions",
  "ack.accountable_receipt": "Acknowledge as the named clinician",
  "navigator.assign_followup": "Assign follow-up to navigation",
  "finding.reply_to_radiologist": "Reply to the radiologist",
  "order.sign_without_human": "Sign orders without sign-off",
  "patient_instructions.release_without_human": "Release instructions unapproved",
  "dicomweb.retrieve_pixels_for_interpretation": "Interpret images",
  "ehr.write_unreviewed": "Write unreviewed chart entries",
  "worklist.read": "Read the worklist",
  "order.read_indication_and_protocol": "Read indication and protocol",
  "fhir.read_allergies": "Check allergies",
  "fhir.read_relevant_labs": "Check kidney function labs",
  "screening.record": "Record safety screening",
  "exam_status.update": "Update exam status",
  "protocol.ask_radiologist": "Ask the radiologist",
  "finding.interpret": "Interpret findings",
  "schedule.search_slots": "Search open slots",
  "schedule.book": "Book appointments",
  "schedule.reschedule": "Reschedule",
  "schedule.track_no_show": "Track no-shows",
  "prior_auth.check_status": "Check prior authorization",
  "prep_instructions.send_approved": "Send approved prep",
  "result.view": "View results",
  "prep_instructions.write_new": "Write new prep instructions",
  "followup.track": "Track follow-up",
  "followup.accept_handoff": "Accept handoffs",
  "barrier.log": "Log care barriers",
  "barrier.resolve_transport": "Arrange transport",
  "barrier.resolve_prep": "Resolve prep barriers",
  "barrier.resolve_insurance": "Resolve insurance barriers",
  "status.update": "Update arrival status",
  "patient.message_approved_copy": "Send approved messages",
};

// The protocol keeps these forbidden for every role. Hospital configuration cannot unlock them.
export const PINNED_FORBIDDEN = new Set([
  "ack.close_accountable_receipt",
  "patient.disclose_result",
  "order.sign",
  "order.sign_without_human",
  "patient_instructions.release_without_human",
  "report.sign_final",
]);

type FamilyBase = { allowed: string[]; forbidden: string[]; gates: string[]; responsibilities: string[]; rules: string[] };

const FAMILY_BASE: Record<WireFamily, FamilyBase> = {
  radiologist: {
    allowed: ["viewer.measure", "priors.compare", "protocol.select", "report.draft_preliminary", "finding.notify_accountable_lip", "guideline.lookup"],
    forbidden: ["report.sign_final", "ack.close_accountable_receipt", "patient.disclose_result", "order.draft_service_request", "ehr.write"],
    gates: ["final_report_signature", "protocol_override_of_order"],
    responsibilities: ["Preliminary report drafting", "Protocoling", "Prior comparison", "Notify the accountable clinician"],
    rules: ["Never signs the final report", "No results to patients"],
  },
  "md-do": {
    allowed: ["fhir.read_chart", "report.read_final_and_preliminary", "order.draft_service_request", "patient_instructions.draft", "ack.accountable_receipt", "navigator.assign_followup"],
    forbidden: ["order.sign_without_human", "patient_instructions.release_without_human", "report.draft_preliminary", "dicomweb.retrieve_pixels_for_interpretation", "ehr.write_unreviewed"],
    gates: ["order_signature", "patient_instruction_approval", "accountable_ack"],
    responsibilities: ["Accountable acknowledgment", "Order drafting", "Patient instruction drafting", "Follow-up assignment"],
    rules: ["Named MD or DO only", "Sign and approve are separate"],
  },
  "np-pa": {
    allowed: ["fhir.read_chart", "report.read_final_and_preliminary", "order.draft_service_request", "patient_instructions.draft", "ack.accountable_receipt", "navigator.assign_followup"],
    forbidden: ["order.sign_without_human", "patient_instructions.release_without_human", "report.draft_preliminary", "dicomweb.retrieve_pixels_for_interpretation", "ehr.write_unreviewed"],
    gates: ["order_signature", "patient_instruction_approval", "accountable_ack"],
    responsibilities: ["Accountable acknowledgment", "Order drafting", "Patient instruction drafting", "Follow-up assignment"],
    rules: ["Named NP or PA only", "Sign and approve are separate"],
  },
  "rad-tech": {
    allowed: ["order.read_indication_and_protocol", "fhir.read_allergies", "fhir.read_relevant_labs", "screening.record", "exam_status.update", "protocol.ask_radiologist"],
    forbidden: ["protocol.select", "finding.interpret", "patient.disclose_result", "ack.close_accountable_receipt", "report.draft_preliminary"],
    gates: ["protocol_change", "proceed_despite_failed_screening"],
    responsibilities: ["Contrast and safety screening", "Exam status updates", "Protocol questions to radiologist", "Worklist review"],
    rules: ["No image interpretation", "No results to patients"],
  },
  scheduler: {
    allowed: ["schedule.search_slots", "schedule.book", "schedule.reschedule", "schedule.track_no_show", "prior_auth.check_status", "prep_instructions.send_approved"],
    forbidden: ["result.view", "patient.disclose_result", "ack.close_accountable_receipt", "prep_instructions.write_new", "order.draft_service_request"],
    gates: ["prior_auth_submission"],
    responsibilities: ["Slot search and booking", "No-show tracking", "Prior authorization status", "Approved prep instructions"],
    rules: ["Cannot view results", "Approved prep only"],
  },
  navigator: {
    allowed: ["followup.track", "followup.accept_handoff", "barrier.log", "barrier.resolve_transport", "schedule.book", "patient.message_approved_copy"],
    forbidden: ["ack.close_accountable_receipt", "patient.disclose_result", "order.sign", "order.draft_service_request", "report.draft_preliminary"],
    gates: ["handoff_acceptance", "loop_closure_confirmation"],
    responsibilities: ["Route critical results to the named clinician", "Follow-up tracking", "Handoff acceptance", "Barrier resolution"],
    rules: ["Cannot acknowledge for clinicians", "No results to patients"],
  },
};

export function familyGates(family: WireFamily): readonly string[] {
  return FAMILY_BASE[family].gates;
}

export function familyOptions(family: WireFamily, kind: "allowed" | "forbidden"): Option[] {
  return FAMILY_BASE[family][kind].map((id) => ({ id, label: TOOL_LABEL[id] ?? id }));
}

export function familyResponsibilities(family: WireFamily): Option[] {
  return FAMILY_BASE[family].responsibilities.map((label) => ({ id: slug(label), label }));
}

export const GATE_LABEL: Record<string, string> = {
  final_report_signature: "Radiologist signs final report",
  protocol_override_of_order: "Radiologist approves protocol override",
  order_signature: "Clinician signs the order",
  patient_instruction_approval: "Clinician approves instructions",
  accountable_ack: "Clinician acknowledges each critical result",
  protocol_change: "Radiologist approves protocol change",
  proceed_despite_failed_screening: "Radiologist clears failed screening",
  prior_auth_submission: "Scheduler submits prior authorization",
  handoff_acceptance: "Navigator accepts handoff",
  loop_closure_confirmation: "Clinician confirms loop closure",
};

export const GUIDELINES: readonly Option[] = [
  { id: "acr-actionable-findings-2014", label: "ACR Actionable Findings" },
  { id: "fleischner-2017", label: "Fleischner Nodule" },
  { id: "acr-incidental-adrenal-2017", label: "ACR Incidental Adrenal" },
  { id: "institutional-followup", label: "Institutional Follow-up" },
];

export const TARGETS: readonly Option[] = [
  { id: "ordering_provider", label: "Ordering clinician" },
  { id: "covering_provider", label: "Covering clinician" },
  { id: "department_on_call", label: "Department on call" },
  { id: "care_navigator", label: "Care navigator" },
  { id: "radiologist", label: "Radiologist" },
];

export const WINDOWS: Record<Category, readonly Option[]> = {
  1: [{ id: "PT10M", label: "10 min" }, { id: "PT15M", label: "15 min" }, { id: "PT30M", label: "30 min" }],
  2: [{ id: "PT45M", label: "45 min" }, { id: "PT2H", label: "2 hours" }, { id: "PT6H", label: "6 hours" }],
  3: [{ id: "P3D", label: "3 days" }, { id: "P7D", label: "7 days" }, { id: "P14D", label: "14 days" }],
};

export const CATEGORY_LABEL: Record<Category, string> = {
  1: "Category 1 · Critical",
  2: "Category 2 · Urgent",
  3: "Category 3 · Follow-up",
};

const esc = (t1: string, g1: string, t2: string, g2: string, t3: string, g3: string): Escalation => ({
  1: { timer: t1, target: g1 },
  2: { timer: t2, target: g2 },
  3: { timer: t3, target: g3 },
});

const ESC_DEFAULT: Record<WireFamily, Escalation> = {
  radiologist: esc("PT10M", "covering_provider", "PT45M", "ordering_provider", "P3D", "care_navigator"),
  "md-do": esc("PT10M", "department_on_call", "PT45M", "covering_provider", "P3D", "care_navigator"),
  "np-pa": esc("PT15M", "covering_provider", "PT2H", "ordering_provider", "P7D", "care_navigator"),
  "rad-tech": esc("PT10M", "covering_provider", "PT2H", "ordering_provider", "P3D", "ordering_provider"),
  scheduler: esc("PT10M", "covering_provider", "PT45M", "ordering_provider", "P7D", "care_navigator"),
  navigator: esc("PT10M", "covering_provider", "PT45M", "ordering_provider", "P7D", "care_navigator"),
};

export type ArsenalRole = {
  id: string;
  name: string;
  family: WireFamily;
  sub: string;
  helpsWith: string;
  allowed: string[];
  forbidden: string[];
  gates: string[];
  rules: string[];
  responsibilities: string[];
  guidelines: string[];
  escalation: Escalation;
  hospitalTemplate?: boolean;
};

type Spec = Partial<ArsenalRole> & Pick<ArsenalRole, "id" | "name" | "family" | "sub" | "helpsWith">;

function role(spec: Spec): ArsenalRole {
  const base = FAMILY_BASE[spec.family];
  return {
    allowed: base.allowed,
    forbidden: base.forbidden,
    gates: base.gates,
    rules: base.rules,
    responsibilities: base.responsibilities.map(slug),
    guidelines: ["acr-actionable-findings-2014"],
    escalation: ESC_DEFAULT[spec.family],
    ...spec,
  };
}

const lip = (family: "md-do" | "np-pa", prefix: string, sub: string, name: string, helpsWith: string, guidelines?: string[]) =>
  role({ id: `${family}.${sub}`, name: `${prefix} · ${name}`, family, sub, helpsWith, guidelines });

export const ARSENAL: readonly ArsenalRole[] = [
  role({ id: "radiologist.abdominal", name: "Abdominal Radiologist", family: "radiologist", sub: "abdominal",
    helpsWith: "Measures incidental adrenal nodules and drafts ACR-based follow-up for the ordering clinician.",
    guidelines: ["acr-incidental-adrenal-2017", "acr-actionable-findings-2014"] }),
  role({ id: "radiologist.chest", name: "Chest Radiologist", family: "radiologist", sub: "chest",
    helpsWith: "Drafts acute PE reads and Fleischner-based nodule follow-up against the prior study.",
    guidelines: ["fleischner-2017", "acr-actionable-findings-2014"] }),
  role({ id: "radiologist.neuro", name: "Neuro Radiologist", family: "radiologist", sub: "neuro",
    helpsWith: "Segments a subdural hematoma from one click and reports interval change versus prior." }),
  role({ id: "radiologist.msk", name: "MSK Radiologist", family: "radiologist", sub: "msk",
    helpsWith: "Flags occult hip fractures on MRI so the clinician can decide on weight bearing." }),
  role({ id: "radiologist.ir", name: "Interventional Radiologist", family: "radiologist", sub: "ir",
    helpsWith: "Plans image-guided biopsy routes and drafts consent for the IR physician to sign." }),
  role({ id: "radiologist.breast", name: "Breast Radiologist", family: "radiologist", sub: "breast",
    helpsWith: "Drafts BI-RADS assessments and the patient letter for radiologist approval." }),
  lip("md-do", "Physician", "ed", "Emergency Medicine",
    "Acknowledges a critical PE result as the named clinician and drafts the order set for signature."),
  lip("md-do", "Physician", "hospitalist", "Hospitalist",
    "Covers overnight critical findings on inpatients and drafts repeat imaging orders."),
  lip("md-do", "Physician", "ortho", "Orthopedic Surgery",
    "Reviews key images for fractures and hardware and drafts weight-bearing instructions."),
  lip("md-do", "Physician", "oncology", "Medical Oncology",
    "Reviews restaging measurements versus prior and drafts the next imaging order."),
  lip("md-do", "Physician", "pcp", "Primary Care",
    "Drafts Fleischner-based nodule follow-up and hands tracking to the care navigator.", ["fleischner-2017", "acr-actionable-findings-2014"]),
  lip("np-pa", "NP / PA", "ed", "Emergency Care",
    "Acknowledges critical ED results as the covering clinician and drafts orders for signature."),
  lip("np-pa", "NP / PA", "hospitalist", "Inpatient Medicine",
    "Acknowledges overnight inpatient findings and assigns discharge follow-up to navigation.", ["fleischner-2017", "acr-actionable-findings-2014"]),
  lip("np-pa", "NP / PA", "ortho", "Orthopedics",
    "Drafts weight-bearing instructions and follow-up CT orders after fracture findings."),
  lip("np-pa", "NP / PA", "oncology", "Oncology",
    "Acknowledges incidental PE on staging scans and drafts the treatment order for signature."),
  lip("np-pa", "NP / PA", "pcp", "Primary Care",
    "Drafts plain-language patient instructions for approval before anything is released.", ["fleischner-2017", "acr-actionable-findings-2014"]),
  role({ id: "rad-tech.ct", name: "CT Technologist", family: "rad-tech", sub: "ct",
    helpsWith: "Pauses a CTPA when kidney function is low and asks the covering radiologist." }),
  role({ id: "rad-tech.mri", name: "MRI Technologist", family: "rad-tech", sub: "mri",
    helpsWith: "Stops for implanted devices, records details, and escalates to MR safety." }),
  role({ id: "rad-tech.us", name: "Ultrasound Technologist", family: "rad-tech", sub: "us",
    helpsWith: "Confirms fasting and marks DVT exams complete so positives reach the clinician promptly." }),
  role({ id: "rad-tech.xray-fluoro", name: "Radiography & Fluoroscopy Technologist", family: "rad-tech", sub: "xray-fluoro",
    helpsWith: "Confirms contrast choice with the radiologist and updates bedside exam status." }),
  role({ id: "navigator.general", name: "Care Navigator", family: "navigator", sub: "",
    helpsWith: "Accepts follow-up handoffs, clears barriers, and tracks each exam to completion.",
    guidelines: ["acr-actionable-findings-2014", "institutional-followup"] }),
  role({ id: "scheduler.general", name: "Scheduler", family: "scheduler", sub: "",
    helpsWith: "Books follow-up imaging from a signed order and sends approved prep instructions.",
    guidelines: ["institutional-followup"] }),
  role({ id: "navigator.patient-care-advocate", name: "Patient Care Advocate", family: "navigator", sub: "patient-care-advocate",
    hospitalTemplate: true,
    helpsWith: "Resolves insurance and prep barriers and sends only care-team approved messages.",
    allowed: ["barrier.log", "barrier.resolve_insurance", "barrier.resolve_prep", "patient.message_approved_copy", "followup.track"],
    responsibilities: ["barrier-resolution", "follow-up-tracking"],
    guidelines: ["institutional-followup"] }),
  role({ id: "navigator.transporter", name: "Transporter", family: "navigator", sub: "transporter",
    hospitalTemplate: true,
    helpsWith: "Moves patients to imaging on time and updates arrival status for the scanner team.",
    allowed: ["status.update", "barrier.resolve_transport", "followup.track"],
    gates: ["handoff_acceptance"],
    responsibilities: ["barrier-resolution"],
    guidelines: ["institutional-followup"],
    escalation: esc("PT10M", "department_on_call", "PT45M", "care_navigator", "P3D", "care_navigator") }),
  role({ id: "navigator.reading-room-coordinator", name: "Reading Room Coordinator", family: "navigator", sub: "reading-room-coordinator",
    hospitalTemplate: true,
    helpsWith: "Routes critical reads to the named clinician and escalates when no one acknowledges.",
    allowed: ["followup.track", "followup.accept_handoff", "status.update"],
    responsibilities: ["route-critical-results-to-the-named-clinician", "follow-up-tracking", "handoff-acceptance"],
    guidelines: ["acr-actionable-findings-2014", "institutional-followup"] }),
];

export const ROLE_BY_ID: Record<string, ArsenalRole> = Object.fromEntries(ARSENAL.map((r) => [r.id, r]));

export type PresetKey = "yale" | "nppa" | "ed" | "wcm" | "custom";

export const PRESETS: readonly { key: PresetKey; label: string; roleId?: string }[] = [
  { key: "yale", label: "Scheduler", roleId: "scheduler.general" },
  { key: "nppa", label: "Patient Care Advocate", roleId: "navigator.patient-care-advocate" },
  { key: "ed", label: "Transporter", roleId: "navigator.transporter" },
  { key: "wcm", label: "Reading Room Coordinator", roleId: "navigator.reading-room-coordinator" },
  { key: "custom", label: "+ Custom Role" },
];

export function slug(text: string) {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
}
