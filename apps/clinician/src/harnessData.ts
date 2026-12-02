// Built-in hospital role harnesses and wire definitions for the Role-Harness Wizard.
// Facts mirror config/roles/arsenal/**/*.yaml (read-only), rewritten in plain clinical English.
// Synthetic, research and evaluation use only.

export type WireFamily = "radiologist" | "md-do" | "np-pa" | "rad-tech" | "scheduler" | "navigator";
export type FilterKey = "all" | "radiologist" | "ordering" | "nppa" | "tech" | "navigation";
export type ModelBackendId = "local-vllm" | "foundry" | "custom";
export type WireInvariantId = "human-click" | "raw-result" | "ed25519" | "zero-ai-911";
export type EscalationRule = readonly [trigger: string, afterMin: number, fallbackRecipient: string];

export type WizardTool = {
  readonly id: string;
  readonly name: string;
  readonly proto: string;
  readonly yamlName: string;
};

export type ModelBackend = {
  readonly id: ModelBackendId;
  readonly key: string;
  readonly label: string;
  readonly endpoint: string;
  readonly weights: string;
  readonly note: string;
};

export type WireInvariant = {
  readonly id: WireInvariantId;
  readonly title: string;
  readonly yamlName: string;
  readonly noteBefore: string;
  readonly noteEmphasis: string;
  readonly noteAfter: string;
};

export type ArsenalRole = {
  readonly id: string;
  readonly hid: string;
  readonly name: string;
  readonly family: WireFamily;
  readonly sub: string;
  readonly scope: string;
  readonly keywords: readonly string[];
  readonly model: ModelBackendId;
  readonly tools: readonly string[];
  readonly esc: readonly EscalationRule[];
};

export const FILTERS: readonly { readonly key: FilterKey; readonly label: string }[] = [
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

export const FAMILY_FILTER: Record<WireFamily, FilterKey> = {
  radiologist: "radiologist",
  "md-do": "ordering",
  "np-pa": "nppa",
  "rad-tech": "tech",
  scheduler: "navigation",
  navigator: "navigation",
};

export const WIZARD_TOOLS: readonly WizardTool[] = [
  { id: "fhir-read", name: "FHIR R4 read", proto: "Patient, ImagingStudy", yamlName: "fhir.r4.read" },
  { id: "dicomweb", name: "DICOMweb query / retrieve", proto: "QIDO-RS, WADO-RS", yamlName: "dicomweb.qido_wado" },
  { id: "hl7-orm", name: "HL7 v2 order feed", proto: "ORM / ORU", yamlName: "hl7v2.orm_oru" },
  { id: "worklist", name: "Radiology worklist", proto: "Radiant", yamlName: "worklist.radiant" },
  { id: "pager", name: "Secure chat & pager", proto: "Vocera, TigerConnect", yamlName: "paging.secure" },
  { id: "scheduling", name: "Scheduling slots", proto: "FHIR Slot", yamlName: "fhir.r4.slot" },
  { id: "transport", name: "Transport dispatch", proto: "TeleTracking", yamlName: "transport.dispatch" },
  { id: "interpreter", name: "Interpreter services", proto: "on-demand", yamlName: "interpreter.request" },
  { id: "priorauth", name: "Prior auth status", proto: "X12 278", yamlName: "payer.x12_278" },
  { id: "bedboard", name: "Bed board & patient flow", proto: "ADT A02", yamlName: "adt.bed_board" },
  { id: "measure-compare", name: "Measure & priors", proto: "OpenPACS", yamlName: "viewer.measure_compare" },
  { id: "guideline-lookup", name: "Guideline lookup", proto: "ACR, Fleischner", yamlName: "guideline.lookup" },
  { id: "draft-report", name: "Draft prelim report", proto: "unsigned draft", yamlName: "report.draft_preliminary" },
  { id: "draft-orders", name: "Draft orders & guidance", proto: "human sign-off", yamlName: "order.draft_and_instructions" },
];

export const MODEL_BACKEND_ORDER: readonly ModelBackendId[] = ["local-vllm", "foundry", "custom"];

export const MODEL_BACKENDS: Record<ModelBackendId, ModelBackend> = {
  "local-vllm": {
    id: "local-vllm",
    key: "local_vllm",
    label: "Local vLLM / Llama",
    endpoint: "http://vllm.hilum-gpu-01.internal:8000/v1",
    weights: "llama-3.1-70b-instruct",
    note: "PHI stays on premises",
  },
  foundry: {
    id: "foundry",
    key: "foundry_commercial",
    label: "Commercial / Foundry LLM",
    endpoint: "https://foundry.hospital-tenant.azure.internal/v1",
    weights: "tenant-managed, BAA in place",
    note: "De-identified context only",
  },
  custom: {
    id: "custom",
    key: "custom_endpoint",
    label: "Custom Endpoint",
    endpoint: "https://inference.radiology.local/v1",
    weights: "operator supplied",
    note: "OpenAI-compatible · mTLS required",
  },
};

export const WIRE_INVARIANTS: readonly WireInvariant[] = [
  {
    id: "human-click",
    title: "Human click required",
    yamlName: "human_click_required",
    noteBefore: "Agents draft orders, reports, and patient notices. ",
    noteEmphasis: "A named clinician signs or approves.",
    noteAfter: " No role can bypass this.",
  },
  {
    id: "raw-result",
    title: "Zero raw result disclosure",
    yamlName: "zero_raw_result_disclosure",
    noteBefore: "Raw report text, measurements, and impressions ",
    noteEmphasis: "never reach patients without care-team release",
    noteAfter: " in approved wording.",
  },
  {
    id: "ed25519",
    title: "Ed25519 messages & SHA-256 audit chain",
    yamlName: "ed25519_envelopes_sha256_audit_chain",
    noteBefore: "Signed clinical messages use Ed25519 and every event links into an ",
    noteEmphasis: "append-only SHA-256 hash chain",
    noteAfter: ", verified via GET /v1/audit/verify.",
  },
  {
    id: "zero-ai-911",
    title: "Zero-AI 911 safety rail",
    yamlName: "zero_ai_911_rail",
    noteBefore: "Red-flag symptoms bypass every model, ",
    noteEmphasis: "trigger Call 911 immediately",
    noteAfter: ", and alert the care team deterministically.",
  },
];

export const FALLBACK_RECIPIENTS: readonly string[] = [
  "Radiologist",
  "Ordering Provider",
  "Covering Clinician",
  "CT / US / MRI Tech",
  "Care Navigator",
  "Scheduler",
  "Patient Care Advocate",
  "Transporter",
  "Reading Room Coordinator",
  "Charge Nurse",
  "On-call Radiologist",
  "Department Manager",
];

export const ARSENAL: readonly ArsenalRole[] = [
  {
    id: "radiologist.abdominal",
    hid: "rad.abdominal",
    name: "Abdominal Radiologist",
    family: "radiologist",
    sub: "abdominal",
    scope: "Measures incidental adrenal nodules, compares prior CT exams, and drafts ACR follow-up recommendations.",
    keywords: ["adrenal", "liver", "renal", "pancreas", "ACR", "CT", "incidental", "abdomen"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "pager", "measure-compare", "guideline-lookup", "draft-report"],
    esc: [
      ["Critical finding not acknowledged", 15, "Reading Room Coordinator"],
      ["Draft report idle in queue", 60, "On-call Radiologist"],
      ["Comparison prior missing", 30, "Reading Room Coordinator"],
    ],
  },
  {
    id: "radiologist.chest",
    hid: "rad.chest",
    name: "Chest Radiologist",
    family: "radiologist",
    sub: "chest",
    scope: "Drafts acute pulmonary embolism reads and Fleischner lung nodule follow-up against prior studies.",
    keywords: ["PE", "pulmonary embolism", "lung", "nodule", "Fleischner", "CTPA", "thoracic", "chest"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "pager", "measure-compare", "guideline-lookup", "draft-report"],
    esc: [
      ["Acute PE not acknowledged", 15, "Reading Room Coordinator"],
      ["STAT chest read idle in queue", 30, "On-call Radiologist"],
      ["Prior chest CT missing", 30, "Reading Room Coordinator"],
    ],
  },
  {
    id: "radiologist.neuro",
    hid: "rad.neuro",
    name: "Neuro Radiologist",
    family: "radiologist",
    sub: "neuro",
    scope: "Prior neuro comparison, hanging protocols, and urgent communication routing.",
    keywords: ["subdural", "hematoma", "stroke", "ICH", "brain", "spine", "head CT", "MRI"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "pager", "measure-compare", "guideline-lookup", "draft-report"],
    esc: [
      ["Acute hemorrhage not acknowledged", 10, "Reading Room Coordinator"],
      ["Stroke protocol read delayed", 20, "On-call Radiologist"],
      ["Prior head CT missing", 25, "Reading Room Coordinator"],
    ],
  },
  {
    id: "radiologist.msk",
    hid: "rad.msk",
    name: "MSK Radiologist",
    family: "radiologist",
    sub: "msk",
    scope: "Musculoskeletal protocoling, prior study alignment, and follow-up handoffs.",
    keywords: ["fracture", "hip", "knee", "shoulder", "hardware", "orthopedic", "musculoskeletal", "MRI"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "pager", "measure-compare", "guideline-lookup", "draft-report"],
    esc: [
      ["Occult fracture not acknowledged", 20, "Ordering Provider"],
      ["Draft MSK report idle in queue", 60, "On-call Radiologist"],
      ["Prior surgical radiograph missing", 30, "Reading Room Coordinator"],
    ],
  },
  {
    id: "radiologist.ir",
    hid: "rad.ir",
    name: "Interventional Radiologist",
    family: "radiologist",
    sub: "ir",
    scope: "Plans image-guided biopsy routes, checks coagulation labs, and drafts consent for physician signature.",
    keywords: ["biopsy", "interventional", "ablation", "drainage", "consent", "coagulation", "INR", "IR"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "pager", "measure-compare", "guideline-lookup", "draft-report"],
    esc: [
      ["Abnormal INR before procedure", 15, "Ordering Provider"],
      ["Post-biopsy bleed alert open", 10, "On-call Radiologist"],
      ["Procedure consent unsigned", 30, "Charge Nurse"],
    ],
  },
  {
    id: "radiologist.breast",
    hid: "rad.breast",
    name: "Breast Radiologist",
    family: "radiologist",
    sub: "breast",
    scope: "Drafts BI-RADS assessments and patient notification letters for final radiologist approval.",
    keywords: ["BI-RADS", "mammogram", "breast", "ultrasound", "MQSA", "screening", "diagnostic"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "pager", "measure-compare", "guideline-lookup", "draft-report"],
    esc: [
      ["BI-RADS 4 or 5 unacknowledged", 60, "Ordering Provider"],
      ["Diagnostic recall unscheduled", 1440, "Care Navigator"],
      ["Prior mammograms missing", 45, "Reading Room Coordinator"],
    ],
  },
  {
    id: "md-do.ed",
    hid: "ord.ed",
    name: "Physician · Emergency Medicine",
    family: "md-do",
    sub: "ed",
    scope: "Prepares ED critical-finding acknowledgments and urgent treatment order drafts for the named clinician to sign.",
    keywords: ["emergency", "ED", "acute", "PE", "DVT", "trauma", "STAT", "ordering", "MD", "DO"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "guideline-lookup", "draft-orders"],
    esc: [
      ["Critical ED result unacknowledged", 10, "Covering Clinician"],
      ["Order needs clinical indication", 30, "Ordering Provider"],
      ["Anticoagulation order unsigned", 15, "Ordering Provider"],
    ],
  },
  {
    id: "md-do.hospitalist",
    hid: "ord.hospitalist",
    name: "Physician · Hospitalist",
    family: "md-do",
    sub: "hospitalist",
    scope: "Prepares overnight inpatient critical-finding summaries and repeat order drafts for the covering hospitalist to acknowledge and sign.",
    keywords: ["inpatient", "hospitalist", "overnight", "discharge", "cross-cover", "ward", "MD", "DO"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "bedboard", "pager", "draft-orders"],
    esc: [
      ["Inpatient critical result unread", 15, "Covering Clinician"],
      ["Order needs clinical indication", 120, "Care Navigator"],
      ["Discharge follow-up unassigned", 480, "Care Navigator"],
    ],
  },
  {
    id: "md-do.ortho",
    hid: "ord.ortho",
    name: "Physician · Orthopedic Surgery",
    family: "md-do",
    sub: "ortho",
    scope: "Surfaces key fracture and hardware images and prepares weight-bearing instruction drafts for physician approval.",
    keywords: ["orthopedic", "surgery", "fracture", "hardware", "weight-bearing", "joint", "MD", "DO"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "draft-orders"],
    esc: [
      ["Acute fracture result unread", 30, "Reading Room Coordinator"],
      ["Prior auth denied for MRI", 240, "Scheduler"],
      ["Weight-bearing plan unapproved", 120, "Care Navigator"],
    ],
  },
  {
    id: "md-do.oncology",
    hid: "ord.oncology",
    name: "Physician · Medical Oncology",
    family: "md-do",
    sub: "oncology",
    scope: "Summarizes restaging measurements against priors and prepares surveillance imaging order drafts for physician signature.",
    keywords: ["oncology", "cancer", "restaging", "tumor", "RECIST", "surveillance", "incidental PE", "MD", "DO"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "guideline-lookup", "draft-orders"],
    esc: [
      ["Incidental PE unacknowledged", 15, "Reading Room Coordinator"],
      ["Prior auth denied for CT", 240, "Scheduler"],
      ["Restaging result unread", 720, "Care Navigator"],
    ],
  },
  {
    id: "md-do.pcp",
    hid: "ord.pcp",
    name: "Physician · Primary Care",
    family: "md-do",
    sub: "pcp",
    scope: "Prepares outpatient imaging order drafts and Fleischner follow-up plans for physician signature and navigation handoff.",
    keywords: ["primary care", "PCP", "outpatient", "nodule", "Fleischner", "screening", "preventive", "MD", "DO"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "guideline-lookup", "draft-orders"],
    esc: [
      ["Order needs clinical indication", 120, "Care Navigator"],
      ["Prior auth denied", 240, "Scheduler"],
      ["Result unread after release", 1440, "Care Navigator"],
    ],
  },
  {
    id: "np-pa.ed",
    hid: "nppa.ed",
    name: "NP / PA · Emergency Care",
    family: "np-pa",
    sub: "ed",
    scope: "Prepares ED critical-result acknowledgments, order drafts, and discharge guidance for the covering clinician to sign.",
    keywords: ["NP", "PA", "emergency", "ED", "fast track", "covering", "acute", "DVT"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "draft-orders"],
    esc: [
      ["Critical ED result unacknowledged", 15, "Ordering Provider"],
      ["Order needs clinical indication", 45, "Ordering Provider"],
      ["Discharge instructions unapproved", 60, "Charge Nurse"],
    ],
  },
  {
    id: "np-pa.hospitalist",
    hid: "nppa.hospitalist",
    name: "NP / PA · Inpatient Medicine",
    family: "np-pa",
    sub: "hospitalist",
    scope: "Prepares overnight inpatient finding acknowledgments and post-discharge follow-up handoffs for the covering NP or PA to approve.",
    keywords: ["NP", "PA", "inpatient", "hospitalist", "discharge", "cross-cover", "Fleischner"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "bedboard", "pager", "draft-orders"],
    esc: [
      ["Overnight critical result unread", 15, "Ordering Provider"],
      ["Repeat scan order pending", 120, "Charge Nurse"],
      ["Discharge follow-up unassigned", 480, "Care Navigator"],
    ],
  },
  {
    id: "np-pa.ortho",
    hid: "nppa.ortho",
    name: "NP / PA · Orthopedics",
    family: "np-pa",
    sub: "ortho",
    scope: "Drafts post-fracture weight-bearing instructions and follow-up CT orders for clinician signature.",
    keywords: ["NP", "PA", "orthopedics", "fracture", "cast", "weight-bearing", "clinic"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "draft-orders"],
    esc: [
      ["Fracture follow-up unacknowledged", 30, "Ordering Provider"],
      ["Prior auth denied for CT", 240, "Scheduler"],
      ["Clinic instructions unapproved", 240, "Care Navigator"],
    ],
  },
  {
    id: "np-pa.oncology",
    hid: "nppa.oncology",
    name: "NP / PA · Oncology",
    family: "np-pa",
    sub: "oncology",
    scope: "Prepares incidental PE acknowledgment prompts and anticoagulation order drafts for the covering NP or PA to sign.",
    keywords: ["NP", "PA", "oncology", "infusion", "incidental PE", "surveillance", "cancer"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "guideline-lookup", "draft-orders"],
    esc: [
      ["Incidental PE unacknowledged", 15, "Ordering Provider"],
      ["Prior auth denied", 240, "Scheduler"],
      ["Result unread after release", 720, "Care Navigator"],
    ],
  },
  {
    id: "np-pa.pcp",
    hid: "nppa.pcp",
    name: "NP / PA · Primary Care",
    family: "np-pa",
    sub: "pcp",
    scope: "Drafts plain-language patient instructions and outpatient follow-up orders for NP or PA approval.",
    keywords: ["NP", "PA", "primary care", "outpatient", "patient instructions", "Fleischner", "follow-up"],
    model: "foundry",
    tools: ["fhir-read", "hl7-orm", "priorauth", "pager", "guideline-lookup", "draft-orders"],
    esc: [
      ["Order needs clinical indication", 120, "Care Navigator"],
      ["Prior auth denied", 240, "Scheduler"],
      ["Result unread after release", 1440, "Care Navigator"],
    ],
  },
  {
    id: "rad-tech.ct",
    hid: "tech.ct",
    name: "CT Technologist",
    family: "rad-tech",
    sub: "ct",
    scope: "Checks renal labs and contrast allergies, pauses CTPA on low eGFR, and queries the covering radiologist.",
    keywords: ["CT", "CTPA", "contrast", "eGFR", "creatinine", "allergy", "scanner", "modality", "tech"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "hl7-orm", "fhir-read", "pager", "transport"],
    esc: [
      ["Contrast allergy or low eGFR", 10, "On-call Radiologist"],
      ["Protocol question unanswered", 15, "On-call Radiologist"],
      ["Patient not arrived at scanner", 20, "Transporter"],
    ],
  },
  {
    id: "rad-tech.mri",
    hid: "tech.mri",
    name: "MRI Technologist",
    family: "rad-tech",
    sub: "mri",
    scope: "Screens implanted devices and metal safety questionnaires before zone IV entry and escalates flags.",
    keywords: ["MRI", "implant", "pacemaker", "MR safety", "screening", "zone IV", "modality", "tech"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "hl7-orm", "fhir-read", "pager", "transport"],
    esc: [
      ["MRI safety screen incomplete", 10, "Charge Nurse"],
      ["Implant clearance unanswered", 15, "On-call Radiologist"],
      ["Patient not arrived at MRI", 20, "Transporter"],
    ],
  },
  {
    id: "rad-tech.us",
    hid: "tech.us",
    name: "Ultrasound Technologist",
    family: "rad-tech",
    sub: "us",
    scope: "Confirms prep and fasting status, acquires Doppler studies, and flags suspected DVT exams for priority read.",
    keywords: ["ultrasound", "US", "Doppler", "DVT", "popliteal", "sonographer", "fasting", "tech"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "hl7-orm", "fhir-read", "pager", "transport"],
    esc: [
      ["Suspected DVT priority flag", 10, "On-call Radiologist"],
      ["Protocol question unanswered", 15, "On-call Radiologist"],
      ["Patient not arrived for scan", 20, "Transporter"],
    ],
  },
  {
    id: "rad-tech.xray-fluoro",
    hid: "tech.xray",
    name: "Radiography & Fluoroscopy Technologist",
    family: "rad-tech",
    sub: "xray-fluoro",
    scope: "Confirms fluoroscopy contrast choice with the radiologist and updates bedside radiography exam status.",
    keywords: ["x-ray", "radiography", "fluoroscopy", "portable", "bedside", "contrast", "tech"],
    model: "local-vllm",
    tools: ["dicomweb", "worklist", "hl7-orm", "fhir-read", "pager", "transport", "bedboard"],
    esc: [
      ["Fluoro contrast query open", 15, "On-call Radiologist"],
      ["Bedside unit access blocked", 15, "Charge Nurse"],
      ["Patient not ready in room", 20, "Transporter"],
    ],
  },
  {
    id: "navigator.general",
    hid: "care.nav",
    name: "Care Navigator",
    family: "navigator",
    sub: "",
    scope: "Guides patients through follow-up imaging, resolves barriers, and tracks every exam to completion.",
    keywords: ["navigation", "follow-up", "barriers", "loop closure", "tracking", "recall"],
    model: "foundry",
    tools: ["fhir-read", "scheduling", "interpreter", "pager"],
    esc: [
      ["Follow-up not scheduled", 2880, "Scheduler"],
      ["Patient unreachable", 1440, "Patient Care Advocate"],
      ["Language barrier flagged", 30, "Patient Care Advocate"],
    ],
  },
  {
    id: "scheduler.general",
    hid: "sched.desk",
    name: "Scheduler",
    family: "scheduler",
    sub: "",
    scope: "Books, reschedules, and confirms imaging appointments from signed orders with approved prep guidance.",
    keywords: ["scheduling", "appointment", "slots", "prior auth", "prep", "no-show", "access"],
    model: "foundry",
    tools: ["scheduling", "priorauth", "interpreter"],
    esc: [
      ["No slot within SLA", 240, "Department Manager"],
      ["Prior auth pending at T-24h", 1440, "Ordering Provider"],
      ["Double-booked scanner", 10, "CT / US / MRI Tech"],
    ],
  },
  {
    id: "navigator.patient-care-advocate",
    hid: "pt.advocate",
    name: "Patient Care Advocate",
    family: "navigator",
    sub: "patient-care-advocate",
    scope: "Resolves insurance, accessibility, and patient concerns using only care-team-approved language.",
    keywords: ["advocate", "patient", "grievance", "accessibility", "insurance", "interpreter", "billing"],
    model: "local-vllm",
    tools: ["fhir-read", "interpreter", "pager", "scheduling"],
    esc: [
      ["Grievance unacknowledged", 60, "Department Manager"],
      ["Accessibility request open", 120, "Care Navigator"],
      ["Insurance or billing barrier", 1440, "Care Navigator"],
    ],
  },
  {
    id: "navigator.transporter",
    hid: "pt.transport",
    name: "Transporter",
    family: "navigator",
    sub: "transporter",
    scope: "Moves inpatients between nursing units and imaging suites and updates scanner arrival status.",
    keywords: ["transport", "inpatient", "wheelchair", "stretcher", "isolation", "pickup", "bed board"],
    model: "local-vllm",
    tools: ["transport", "bedboard", "pager"],
    esc: [
      ["Pickup not accepted", 8, "Charge Nurse"],
      ["Isolation status unknown", 5, "Charge Nurse"],
      ["Return trip delayed", 20, "Reading Room Coordinator"],
    ],
  },
  {
    id: "navigator.reading-room-coordinator",
    hid: "rr.coord",
    name: "Reading Room Coordinator",
    family: "navigator",
    sub: "reading-room-coordinator",
    scope: "Balances subspecialty worklists, routes critical calls to named clinicians, and tracks SLA timers.",
    keywords: ["reading room", "coordinator", "worklist", "STAT", "critical call", "triage", "SLA"],
    model: "local-vllm",
    tools: ["worklist", "pager", "hl7-orm", "fhir-read", "bedboard"],
    esc: [
      ["STAT unread past target", 20, "On-call Radiologist"],
      ["Critical call not completed", 15, "On-call Radiologist"],
      ["Subspecialty reader absent", 30, "On-call Radiologist"],
    ],
  },
];

export const ROLE_BY_ID: Record<string, ArsenalRole> = Object.fromEntries(ARSENAL.map((r) => [r.id, r]));

export const DEFAULT_CUSTOM_ROLE: {
  readonly name: string;
  readonly scope: string;
  readonly model: ModelBackendId;
  readonly tools: readonly string[];
  readonly esc: readonly EscalationRule[];
} = {
  name: "Interventional Nurse Liaison",
  scope: "Coordinates IR pre-procedure checks, consent status, and recovery bed handoff.",
  model: "local-vllm",
  tools: ["fhir-read", "pager"],
  esc: [
    ["Task not accepted", 15, "Charge Nurse"],
    ["Handoff unacknowledged", 30, "Care Navigator"],
    ["Patient safety concern raised", 5, "On-call Radiologist"],
  ],
};

const RADIOLOGIST_FORBIDDEN_TOOLS: ReadonlySet<string> = new Set([
  "fhir-read",
  "hl7-orm",
  "scheduling",
  "draft-orders",
]);

export function isToolAllowedForRole(toolId: string, family: WireFamily, isCustom: boolean): boolean {
  if (isCustom) return true;
  if (family === "radiologist") return !RADIOLOGIST_FORBIDDEN_TOOLS.has(toolId);
  if (toolId === "draft-report") return false;
  if (toolId === "dicomweb" && family !== "rad-tech") return false;
  if (toolId === "fhir-read" && family === "scheduler") return false;
  return true;
}

export function slug(text: string): string {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
}
