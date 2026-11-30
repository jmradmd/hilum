import type { Ed25519PublicJwk, SignedEnvelopeLike } from "../../shared";
import { readable } from "./evidence";

type Config = { APP_PROFILE: string; DEMO_MODE: string; PUBLIC_PATIENT_BASE_URL: string };
declare global {
  interface Window {
    __OPENPACS_CLINICIAN_CONFIG__: Config;
  }
}
export const config = window.__OPENPACS_CLINICIAN_CONFIG__;
export type Credential = "MD" | "DO" | "PA" | "NP";
export interface Persona {
  role: string;
  participant_id: string;
  name: string;
  credential?: Credential;
  may_acknowledge: boolean;
}
export const personas: Persona[] = [
  {
    role: "ordering_provider",
    participant_id: "demo-provider",
    name: "Dr. Elena Rostova",
    credential: "MD",
    may_acknowledge: true,
  },
  ...(
    [
      ["Dr. Jordan Lee", "DO"],
      ["Alex Rivera", "PA"],
      ["Sam Carter", "NP"],
    ] as const
  ).map(([name, credential]) => ({
    role: "covering_provider",
    participant_id: "demo-covering-" + credential.toLowerCase(),
    name,
    credential,
    may_acknowledge: true,
  })),
  {
    role: "care_navigator",
    participant_id: "demo-navigator",
    name: "Taylor Brooks",
    may_acknowledge: false,
  },
  {
    role: "technologist",
    participant_id: "demo-technologist",
    name: "Morgan Diaz",
    may_acknowledge: false,
  },
];
export function canReceive(p: Persona) {
  return (
    p.may_acknowledge &&
    ["ordering_provider", "covering_provider"].includes(p.role) &&
    Boolean(p.name && p.credential && ["MD", "DO", "PA", "NP"].includes(p.credential))
  );
}
export function patientName(raw: unknown): string {
  if (typeof raw === "string" && raw.trim()) return readable(raw.trim());
  const first = Array.isArray(raw) ? raw[0] : raw;
  if (typeof first === "string" && first.trim()) return readable(first.trim());
  if (first && typeof first === "object") {
    const entry = first as { text?: unknown; given?: unknown; family?: unknown };
    if (typeof entry.text === "string" && entry.text.trim()) return readable(entry.text.trim());
    const given = Array.isArray(entry.given)
      ? entry.given.filter((g): g is string => typeof g === "string" && g.trim().length > 0).join(" ")
      : typeof entry.given === "string"
        ? entry.given.trim()
        : "";
    const family = typeof entry.family === "string" ? entry.family.trim() : "";
    const joined = [given, family].filter(Boolean).join(" ");
    if (joined) return readable(joined);
  }
  return "Patient";
}

export class RequestFailure extends Error {
  constructor(
    public status: number,
    public code: string,
  ) {
    super(
      code === "SUBJECT_CHANGED"
        ? "409 SUBJECT_CHANGED. The proposal changed. Review the new version before approving."
        : `Request failed (${status}).`,
    );
  }
}
export function reason(e: unknown) {
  return e instanceof Error ? e.message : "Request unsuccessful.";
}
export async function api<T>(
  path: string,
  token: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    cache: "no-store",
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(20000)]) : AbortSignal.timeout(20000),
    headers: {
      Accept: "application/json",
      ...(token && { Authorization: "Bearer " + token }),
      ...(body !== undefined && { "Content-Type": "application/json" }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) {
    const raw = await res.text();
    throw new RequestFailure(
      res.status,
      raw.match(/"code"\s*:\s*"([A-Z_]+)"/)?.[1] ||
        (raw.includes("SUBJECT_CHANGED") ? "SUBJECT_CHANGED" : ""),
    );
  }
  return res.json();
}
export interface Participant {
  role: string;
  participant_id: string;
  actor_type: string;
}
export interface Gate {
  gate_type: string;
  target_id: string;
  subject_hash?: string;
  category?: 1 | 2 | 3;
}
export interface Thread {
  thread_id: string;
  accession: string;
  scenario_id: string;
  patient_ref: string;
  category: 1 | 2 | 3;
  state: string;
  open_gates: Gate[];
  participants: Participant[];
  updated_at: string;
}
export interface Draft {
  order_key: string;
  resource_type: string;
  fhir_draft_ref: string;
  priority: string;
  display: string;
  cautions: string[];
  code: string;
  system: string;
  intent: string;
  status: string;
}
export interface Message extends SignedEnvelopeLike {
  thread_id: string;
  message_id: string;
  type: string;
  in_reply_to?: string;
  sender: Participant;
  idempotency_key: string;
  created_at: string;
  body: Partial<Draft> & {
    category?: 1 | 2 | 3;
    code?: string;
    summary?: string;
    barriers?: string[];
    details?: string | Record<string, string | number | boolean>;
    possible_red_flag?: boolean;
    to_role?: string;
    selected_option_id?: string;
    selected_option_ids?: string[];
    trigger_message_id?: string;
    target_message_id?: string;
    target_id?: string;
    gate_type?: string;
    subject_hash?: string;
    item_id?: string;
    decision?: string;
    escalation_level?: number;
    slots?: Record<string, string>;
    rendered_text?: string;
  };
}
export interface Readback {
  source?: string;
  fhir_source?: string;
  resource?: EhrOrder;
  order?: EhrOrder;
}
export interface EhrOrder {
  resourceType: string;
  id: string;
  status: string;
  intent: string;
  meta: { versionId: string };
  basedOn: { reference: string }[];
  subject?: { reference: string };
}
export interface Context {
  patient?: { name?: unknown; dob?: string; mrn?: string };
  enrollment_token?: string;
  patient_link?: string;
  llm_chaos_offline?: boolean;
  model?: string;
  timer_status?: string;
  due_at?: string;
  ehr_readback?: Readback;
  fhir_source?: string;
  record_matches?: Match[];
}
export interface Match {
  ref: string;
  template_key?: string;
  slots?: Record<string, string | number>;
  display?: string;
}
export interface Answer {
  answer: string;
  trigger_id: string;
  cited_refs: (string | Match)[];
  hops: number;
  elapsed_ms: number;
  timed_out: boolean;
  model?: string;
  llm_chaos_offline?: boolean;
  provenance?: { model?: string; kind?: string };
  record_matches?: Match[];
}
export interface Receipt extends SignedEnvelopeLike {
  thread_id: string;
  ack_id: string;
  category: 1 | 2 | 3;
  actor_display?: string;
  actor_role?: string;
  actor_credential?: Credential;
  name?: string;
  role?: string;
  credential?: Credential;
  acknowledged_at?: string;
  created_at?: string;
}
export const keys = (token: string, signal?: AbortSignal) =>
  api<{ keys: Ed25519PublicJwk[] }>("/v1/jwks", token, undefined, signal);
export const part = encodeURIComponent;
export const providerPath = (id: string) => "/pr/v1/threads/" + part(id);
export const threadPath = (id: string) => "/v1/threads/" + part(id);
export const milestoneActions = {
  appointment_booked: "Book appointment",
  arrived: "Mark arrived",
  exam_started: "Start exam",
  exam_completed: "Complete exam",
  no_show: "Record no-show",
} as const;
export type Milestone = keyof typeof milestoneActions;
export function acceptHandoff(token: string, id: string) {
  return api("/nav/v1/threads/" + part(id) + "/handoff-accept", token, {
    idempotency_key: `handoff:${id}:${crypto.randomUUID()}`,
  });
}
export function postMilestone(token: string, id: string, code: Milestone) {
  return api<{ scan_complete_emitted?: boolean; notice?: { item_id?: string } | null }>(
    "/nav/v1/threads/" + part(id) + "/status",
    token,
    {
      code,
      idempotency_key: `status:${id}:${code}:${crypto.randomUUID()}`,
    },
  );
}
export function navigatorUnavailable(error: unknown) {
  return error instanceof RequestFailure && [404, 502, 503].includes(error.status);
}
export function navigatorReadOffline(error: unknown) {
  return (
    navigatorUnavailable(error) ||
    (error instanceof RequestFailure && error.status === 504) ||
    error instanceof TypeError ||
    (error instanceof DOMException && error.name === "TimeoutError")
  );
}
export function list<T>(payload: unknown, ...fields: string[]): T[] {
  if (Array.isArray(payload)) return payload;
  if (payload && typeof payload === "object") {
    for (const f of fields) {
      const items = (payload as Record<string, unknown>)[f];
      if (Array.isArray(items)) return items;
    }
  }
  throw new Error("Unexpected response format.");
}
export async function messages(id: string, token: string, signal: AbortSignal) {
  const raw = await api<unknown>(threadPath(id) + "/messages", token, undefined, signal);
  return list<Message | { envelope: Message }>(raw, "messages")
    .map((r) => (r.envelope ?? r) as Message)
    .filter((m) => m.thread_id === id);
}
export const heroAccession = "SYN-ACC-A001";
export const isHero = (t: Thread) => t.accession === heroAccession && t.scenario_id === "hero.dvt-pe";
export function createHero(token: string, clinician: Persona) {
  const thread_id = "d4157706-78b4-53ed-acc1-13d1edd442c9";
  const providers = clinician.role === "covering_provider" ? [personas[0], clinician] : [personas[0]];
  const participants = [
    ...providers.map(({ participant_id, role }) => ({ participant_id, role, actor_type: "human" })),
    { participant_id: "demo-radiologist", role: "radiologist", actor_type: "human" },
    { participant_id: "demo-patient", role: "patient", actor_type: "human" },
    { participant_id: "radiologist-agent", role: "radiologist", actor_type: "agent" },
    { participant_id: "provider-agent", role: "ordering_provider", actor_type: "agent" },
  ];
  return api<Thread>("/v1/threads", token, {
    thread_id,
    accession: heroAccession,
    scenario_id: "hero.dvt-pe",
    patient_ref: "Patient/syn-patient-casea",
    category: 2,
    participants,
  });
}
