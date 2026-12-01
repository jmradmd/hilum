import { api, heroAccession, heroPatient, type ChartPatient, type Persona, type Thread } from "./api";

export function devLogin(persona: Pick<Persona, "participant_id" | "role" | "name" | "credential">) {
  return api<{ token: string }>("/v1/dev/login", "", {
    participant_id: persona.participant_id,
    role: persona.role,
    actor_type: "human",
    actor_display: persona.name,
    ...(persona.credential ? { actor_credential: persona.credential } : {}),
  }).then((login) => {
    if (!login.token) throw new Error(`${persona.name} sign-in returned no session.`);
    return login.token;
  });
}

export const RADIOLOGIST = { participant_id: "demo-radiologist", role: "radiologist", name: "Dr. Marcus Chen", credential: "MD" } as const;

export type CaseId = "a" | "b" | "c" | "d";

export interface StageCaseSpec {
  id: CaseId;
  label: string;
  shortLabel: string;
  accession: string;
  studyUid: string;
  scenarioId: string;
  patientRef: string;
  category: 1 | 2 | 3;
  summary: string;
  findingSummary?: string;
  study: string;
  started: string;
  patient: ChartPatient;
}

export function stageThreadParticipants(caseId: StageCaseSpec["id"], threadId: string) {
  return [
    { participant_id: "demo-radiologist", role: "radiologist", actor_type: "human" },
    { participant_id: "demo-provider", role: "ordering_provider", actor_type: "human" },
    ...["demo-covering-do", "demo-covering-pa", "demo-covering-np"].map((participant_id) => ({
      participant_id,
      role: "covering_provider",
      actor_type: "human",
    })),
    { participant_id: "demo-technologist", role: "technologist", actor_type: "human" },
    ...(caseId === "a"
      ? [{ participant_id: `demo-patient-${threadId.slice(0, 8)}`, role: "patient", actor_type: "human" }]
      : []),
    { participant_id: "radiologist-agent", role: "radiologist", actor_type: "agent" },
    { participant_id: "provider-agent", role: "ordering_provider", actor_type: "agent" },
    { participant_id: "technologist-agent", role: "technologist", actor_type: "agent" },
    { participant_id: "demo-navigator", role: "care_navigator", actor_type: "human" },
    { participant_id: "navigator-agent", role: "care_navigator", actor_type: "agent" },
  ];
}

export const STAGE_CASES: readonly StageCaseSpec[] = [
  {
    id: "a",
    study: "Venous Duplex Ultrasound",
    started: "2026-11-17T09:30:00-06:00",
    patient: heroPatient,
    label: "Case A · Maribel (Outpt DVT)",
    shortLabel: "Case A",
    accession: heroAccession,
    studyUid: "2.25.106828933299230927860245623211830043018",
    scenarioId: "hero.dvt-pe",
    patientRef: "Patient/syn-patient-casea",
    category: 2,
    summary: "Acute right popliteal vein DVT",
  },
  {
    id: "b",
    findingSummary:
      "Acute bilateral central pulmonary embolism (RV/LV = 0.89); bedside TTE and troponin advised for RV risk stratification",
    study: "CT Pulmonary Angiography",
    started: "2026-11-17T08:05:00-06:00",
    patient: { name: "Desmond", birthDate: "1965-03-24", gender: "male" },
    label: "Case B · Desmond (ED Acute PE)",
    shortLabel: "Case B",
    accession: "SYN-ACC-B001",
    studyUid: "2.25.193699809292390621605462878773911168288",
    scenarioId: "critical.two-party",
    patientRef: "Patient/syn-patient-caseb",
    category: 1,
    summary: "Acute bilateral central pulmonary embolism; RV/LV = 0.89",
  },
  {
    id: "c",
    findingSummary: "Indeterminate right adrenal nodule requiring follow-up",
    study: "CT Abdomen & Pelvis",
    started: "2026-11-17T07:50:00-06:00",
    patient: { name: "Corinne", birthDate: "1972-11-02", gender: "female" },
    label: "Case C · Corinne (Adrenal Nodule)",
    shortLabel: "Case C",
    accession: "SYN-ACC-C001",
    studyUid: "2.25.32816404978747237876866242326013674973",
    scenarioId: "followup.incidental",
    patientRef: "Patient/syn-patient-casec",
    category: 3,
    summary: "Indeterminate right adrenal nodule follow-up",
  },
  {
    id: "d",
    findingSummary: "Arterial-phase hyperenhancing hepatic observation on multiphasic liver MRI",
    study: "Multiphasic Liver MRI",
    started: "2026-11-17T06:40:00-06:00",
    patient: { name: "Leonard", birthDate: "1963-05-16", gender: "male" },
    label: "Case D · Leonard (Suspected Liver Cancer)",
    shortLabel: "Case D",
    accession: "SYN-ACC-D002",
    studyUid: "2.25.339812623941248221255554995207735409444",
    scenarioId: "followup.incidental",
    patientRef: "Patient/syn-patient-cased",
    category: 2,
    summary: "Arterial-phase hyperenhancing hepatic observation",
  },
];

export const CASE_BY_ID: Record<CaseId, StageCaseSpec> = {
  a: STAGE_CASES[0],
  b: STAGE_CASES[1],
  c: STAGE_CASES[2],
  d: STAGE_CASES[3],
};

// The stage finding is idempotent per thread, so re-posting it to repair a thread is safe.
export const postStageFinding = (radAuth: string, threadId: string, spec: StageCaseSpec) =>
  api("/v1/human/actions", radAuth, {
    thread_id: threadId,
    action: "post",
    type: "finding",
    visibility: { scope: "clinical_only" },
    idempotency_key: `stage-finding:${threadId}`,
    body: {
      study_instance_uid: spec.studyUid,
      accession: spec.accession,
      category: spec.category,
      summary: spec.findingSummary ?? spec.summary,
    },
  });

export function createStageThread(radAuth: string, spec: StageCaseSpec) {
  const threadId = crypto.randomUUID();
  return api<Thread>("/v1/threads", radAuth, {
    thread_id: threadId,
    accession: spec.accession,
    scenario_id: spec.scenarioId,
    patient_ref: spec.patientRef,
    category: spec.category,
    participants: stageThreadParticipants(spec.id, threadId),
  });
}
