import {
  CLINICAL_STRINGS,
  canonicalizeJcs,
  computeSubjectHash,
  verifyDetachedEd25519Jws,
  type Ed25519PublicJwk,
} from "../../shared";
import {
  api,
  keys,
  list,
  messages,
  part,
  providerPath,
  RequestFailure,
  threadPath,
  type Message,
  type Thread,
} from "./api";
import { draftHashes, verifiedSignedOrders, type SignedOrder } from "./approvals";

// Coordination feed helpers shared by the /stage AgentWire column and the clinician case mirror.

export type Side = "rad" | "tech" | "provider" | "scheduler" | "patient" | "system";
export type Lane = "all" | "rad-tech" | "rad-provider" | "provider-scheduler" | "clinician-patient";

export const LANES: readonly { id: Lane; label: string }[] = [
  { id: "all", label: "All" },
  { id: "rad-tech", label: "Rad <-> Tech" },
  { id: "rad-provider", label: "Rad <-> Provider" },
  { id: "provider-scheduler", label: "Provider <-> Scheduler" },
  { id: "clinician-patient", label: "Clinician <-> Patient" },
];

export const SIDE_LABEL: Record<Side, string> = {
  rad: "Radiology",
  tech: "Technologist",
  provider: "Ordering team",
  scheduler: "Scheduling",
  patient: "Patient",
  system: "Hilum network",
};

export function sideOf(role?: string): Side | undefined {
  switch (role) {
    case "radiologist":
      return "rad";
    case "technologist":
      return "tech";
    case "ordering_provider":
    case "covering_provider":
      return "provider";
    case "care_navigator":
    case "scheduler":
      return "scheduler";
    case "patient":
    case "patient_gateway":
    case "patient_companion":
    case "proxy":
      return "patient";
    case "system":
      return "system";
    default:
      return undefined;
  }
}

// Addressee from context_items[0] = {label: "to:<role>"}, then body.to_role, then the parent sender.
export function targetOf(m: Message, byId: Map<string, Message>): Side | undefined {
  const label = m.body.context_items?.[0]?.label;
  if (label?.startsWith("to:")) return sideOf(label.slice(3));
  if (m.body.to_role) return sideOf(m.body.to_role);
  const parent = m.in_reply_to ? byId.get(m.in_reply_to) : undefined;
  return parent ? sideOf(parent.sender.role) : undefined;
}

export function laneOf(m: Message, byId: Map<string, Message>): Exclude<Lane, "all"> | undefined {
  const from = sideOf(m.sender.role);
  const to = targetOf(m, byId);
  const sides = new Set([from, to]);
  if (
    sides.has("patient") ||
    m.type === "patient_instruction" ||
    m.type === "symptom_report" ||
    m.visibility?.scope === "all_participants"
  )
    return "clinician-patient";
  if (sides.has("rad") && sides.has("tech")) return "rad-tech";
  if (sides.has("rad") && sides.has("provider")) return "rad-provider";
  if (sides.has("scheduler") && (sides.has("provider") || sides.has("rad") || sides.has("tech")))
    return "provider-scheduler";
  return undefined;
}

export interface TraceRow {
  trace_id: string;
  message_id?: string | null;
  runtime: string;
  model: string;
  tool_name: string;
  duration_ms: number;
  status: string;
}

export type Engine =
  | { kind: "llm"; model: string; ms: number; replay?: boolean }
  | { kind: "policy" }
  | { kind: "human" }
  | { kind: "unknown" };

const LLM_MODEL = /^(gpt-|o\d|claude-|gemini-|llama|qwen|mistral|phi|gemma|medgemma)/i;
const NOT_INFERENCE = new Set(["REFUSED", "DENIED"]);

function isLlmRow(t: TraceRow) {
  return LLM_MODEL.test((t.model ?? "").trim()) && !NOT_INFERENCE.has(t.status);
}

// Only a known model family on a row that actually ran earns a model label; markers such as
// "policy", "deterministic" or tool names never do. The signed turn's gate row names the model.
export function engineOf(m: Message, traces: TraceRow[] | undefined): Engine {
  if (m.sender.actor_type === "human") return { kind: "human" };
  if (m.sender.actor_type === "system" || sideOf(m.sender.role) === "system") return { kind: "policy" };
  if (!traces?.length) return { kind: "unknown" };
  const llm = traces.filter(isLlmRow);
  if (!llm.length) return { kind: "policy" };
  const gate = llm.find((t) => t.tool_name === "grounding_gate" && t.status === "UNLOCKED");
  const ms = traces.reduce((sum, t) => sum + (Number.isFinite(t.duration_ms) ? t.duration_ms : 0), 0);
  const replay = traces.some((t) => t.runtime === "replay");
  return { kind: "llm", model: (gate ?? llm[llm.length - 1]).model.trim(), ms: Math.round(ms), replay };
}

export function engineLabel(engine: Engine, demoMode?: string): string | undefined {
  if (engine.kind === "llm")
    return (
      (demoMode === "replay" || engine.replay ? "Replay · " : "") + engine.model + (engine.ms > 0 ? ` · ${engine.ms}ms` : "")
    );
  if (engine.kind === "policy") return "Deterministic policy";
  if (engine.kind === "unknown") return "Trace not yet attached";
  return undefined;
}

export const MAX_VERIFIED_CACHE = 512;

interface KeyCache {
  token: string;
  at: number;
  gen: number;
  keys: Map<string, Ed25519PublicJwk>;
  fingerprint: string;
  verified: Set<string>;
}
let keyCache: KeyCache | undefined;
let keyRefreshGen = 0;
const KEY_TTL_MS = 60_000;

export function resetSigningKeyCache() {
  keyRefreshGen++;
  keyCache = undefined;
}

export function verifiedCacheSize() {
  return keyCache?.verified.size ?? 0;
}

function isJwk(value: unknown): value is Ed25519PublicJwk {
  const k = value as (Partial<Ed25519PublicJwk> & { key_ops?: unknown }) | null;
  if (!k || k.kty !== "OKP" || k.crv !== "Ed25519" || typeof k.kid !== "string" || typeof k.x !== "string") return false;
  if (k.use !== undefined && k.use !== "sig") return false;
  if (k.key_ops !== undefined && (!Array.isArray(k.key_ops) || !k.key_ops.includes("verify"))) return false;
  return true;
}

function keyFingerprint(map: Map<string, Ed25519PublicJwk>): string {
  return JSON.stringify(
    [...map.entries()]
      .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
      .map(([kid, jwk]) => [kid, jwk.x, jwk.use ?? ""]),
  );
}

function rememberVerified(cache: Set<string>, canonicalEnvelope: string) {
  if (cache.has(canonicalEnvelope)) return;
  while (cache.size >= MAX_VERIFIED_CACHE) {
    const oldest = cache.values().next().value;
    if (oldest === undefined) break;
    cache.delete(oldest);
  }
  cache.add(canonicalEnvelope);
}

async function resolveKeySnapshot(
  token: string,
  signal?: AbortSignal,
  force = false,
): Promise<{ snapshot: KeyCache; fetched: boolean }> {
  if (!force && keyCache && keyCache.token === token && Date.now() - keyCache.at < KEY_TTL_MS) {
    return { snapshot: keyCache, fetched: false };
  }
  const gen = ++keyRefreshGen;
  const found = new Map<string, Ed25519PublicJwk>();
  const conflicted = new Set<string>();
  const register = (jwk: unknown) => {
    const raw = jwk as { kid?: unknown } | null;
    const rawKid = typeof raw?.kid === "string" ? raw.kid : undefined;
    if (!isJwk(jwk)) {
      if (rawKid) {
        found.delete(rawKid);
        conflicted.add(rawKid);
      }
      return;
    }
    if (conflicted.has(jwk.kid)) return;
    const existing = found.get(jwk.kid);
    if (existing) {
      if (existing.x !== jwk.x || (existing.use ?? "") !== (jwk.use ?? "")) {
        found.delete(jwk.kid);
        conflicted.add(jwk.kid);
      }
      return;
    }
    found.set(jwk.kid, jwk);
  };
  const [jwks, directory] = await Promise.allSettled([
    keys(token, signal),
    api<{ agents?: { public_jwk?: unknown }[] }>("/v1/directory/agents", token, undefined, signal),
  ]);
  if (jwks.status === "fulfilled") for (const k of jwks.value.keys ?? []) register(k);
  if (directory.status === "fulfilled")
    for (const a of directory.value.agents ?? []) register(a.public_jwk);
  if (!found.size && !conflicted.size) {
    const failure =
      jwks.status === "rejected"
        ? jwks.reason
        : directory.status === "rejected"
          ? directory.reason
          : undefined;
    throw failure instanceof Error ? failure : new Error("Signing keys unavailable.");
  }
  const fingerprint = keyFingerprint(found);
  const preserve = Boolean(
    gen === keyRefreshGen && keyCache && keyCache.token === token && keyCache.fingerprint === fingerprint,
  );
  const snapshot: KeyCache = {
    token,
    at: Date.now(),
    gen,
    keys: found,
    fingerprint,
    verified: preserve ? keyCache!.verified : new Set<string>(),
  };
  if (gen === keyRefreshGen) {
    keyCache = snapshot;
  } else if (keyCache && keyCache.token === token && keyCache.gen > gen) {
    return { snapshot: keyCache, fetched: true };
  }
  return { snapshot, fetched: true };
}

// Signing service JWKS plus the agent directory, so agent-signed envelopes verify with their own keys.
export async function signingKeys(token: string, signal?: AbortSignal, force = false) {
  return (await resolveKeySnapshot(token, signal, force)).snapshot.keys;
}

// Successful verifications are scoped to the active trust snapshot and bounded; failures are re-checked each poll.
export async function verifyAll(list: Message[], token: string, signal?: AbortSignal) {
  const result: Record<string, boolean> = {};
  if (!list.length) return result;
  let { snapshot, fetched } = await resolveKeySnapshot(token, signal);
  const canonical = new Map(list.map((m) => [m, canonicalizeJcs(m)]));
  const uncached = list.filter((m) => {
    const cached = snapshot.verified.has(canonical.get(m)!);
    if (cached) result[m.message_id] = true;
    return !cached;
  });
  if (!uncached.length) return result;
  if (!fetched && uncached.some((m) => m.signature?.kid && !snapshot.keys.has(m.signature.kid))) {
    ({ snapshot } = await resolveKeySnapshot(token, signal, true));
  }
  const pending = list.filter((m) => {
    const cached = snapshot.verified.has(canonical.get(m)!);
    if (cached) {
      result[m.message_id] = true;
      return false;
    }
    delete result[m.message_id];
    return true;
  });
  await Promise.all(
    pending.map(async (m) => {
      const key = m.signature?.kid ? snapshot.keys.get(m.signature.kid) : undefined;
      const ok = Boolean(key && (await verifyDetachedEd25519Jws(m, key)));
      if (ok) rememberVerified(snapshot.verified, canonical.get(m)!);
      result[m.message_id] = ok;
    }),
  );
  return result;
}

async function traceRows(path: string, token: string, signal?: AbortSignal) {
  return list<TraceRow>(await api<unknown>(path, token, undefined, signal), "traces");
}

export interface WireSnapshot {
  thread: Thread;
  messages: Message[];
  orderHashes: Record<string, string>;
  verified: Record<string, boolean>;
  verifyError?: string;
  // Orders whose verified human approval binds a verified draft (see verifiedSignedOrders).
  signedOrders: SignedOrder[];
}

export interface TraceSnapshot {
  traces: Map<string, TraceRow[]>;
  traceError?: string;
}

export async function loadWire(id: string, token: string, signal: AbortSignal): Promise<WireSnapshot> {
  const [thread, events] = await Promise.all([
    api<Thread>(threadPath(id), token, undefined, signal),
    messages(id, token, signal),
  ]);
  if (thread.thread_id !== id || !Array.isArray(thread.open_gates)) throw new Error("Thread unavailable.");
  const latest = new Map<string, Message>();
  for (const m of events) if (m.type === "order_draft" && m.body.order_key) latest.set(m.body.order_key, m);
  const orderHashes: Record<string, string> = {};
  for (const [key, m] of latest) orderHashes[key] = await computeSubjectHash(m.body);
  try {
    const verified = await verifyAll(events, token, signal);
    const signedOrders = verifiedSignedOrders(events, await draftHashes(events), verified);
    return { thread, messages: events, orderHashes, verified, signedOrders };
  } catch (e) {
    if (signal.aborted) throw e;
    return { thread, messages: events, orderHashes, verified: {}, verifyError: describe(e), signedOrders: [] };
  }
}

// Agent traces for the wire, fetched apart from the messages. Any failed source is reported.
export async function loadTraces(id: string, token: string, signal: AbortSignal): Promise<TraceSnapshot> {
  const sources = await Promise.allSettled([
    traceRows(providerPath(id) + "/traces", token, signal),
    traceRows("/r/v1/threads/" + part(id) + "/traces", token, signal),
    // Technologist and navigator agent traces; only an older navigator without the route reads as none.
    traceRows("/n/v1/threads/" + part(id) + "/traces", token, signal).catch((e: unknown): TraceRow[] => {
      if (e instanceof RequestFailure && e.status === 404) return [];
      throw e;
    }),
  ]);
  // All backends share one trace table, so the same row can arrive from every source; count it once.
  const traces = new Map<string, TraceRow[]>();
  const seen = new Set<string>();
  for (const source of sources)
    if (source.status === "fulfilled")
      for (const row of source.value) {
        if (!row.message_id || (row.trace_id && seen.has(row.trace_id))) continue;
        if (row.trace_id) seen.add(row.trace_id);
        traces.set(row.message_id, [...(traces.get(row.message_id) ?? []), row]);
      }
  const failed = sources.filter((s) => s.status === "rejected");
  return { traces, traceError: failed.length ? "Agent traces unavailable." : undefined };
}

function describe(e: unknown) {
  return e instanceof Error ? e.message : "Request unsuccessful.";
}

// Proposals carry flat scalar details: prompt_kind, option_a..c, recommended, order_key_a..c, etc.
export type Details = Record<string, string | number | boolean>;
export function detailsOf(m: Message): Details {
  const d = m.body.details;
  return d && typeof d === "object" ? d : {};
}

export interface ProposalOption {
  // "other" is a clinician's free-text request typed on a protocol card, never an agent option.
  slot: "a" | "b" | "c" | "other";
  label: string;
  orderKey?: string;
  recommended: boolean;
}

export function optionsOf(m: Message): ProposalOption[] {
  if (m.type !== "proposal") return [];
  const d = detailsOf(m);
  const rec = String(d.recommended ?? "").trim().toLowerCase();
  return (["a", "b", "c"] as const)
    .map((slot): ProposalOption | undefined => {
      const label = d["option_" + slot];
      if (typeof label !== "string" || !label.trim()) return undefined;
      const orderKey = d["order_key_" + slot];
      return {
        slot,
        label: label.trim(),
        orderKey: typeof orderKey === "string" && orderKey ? orderKey : undefined,
        recommended: rec === slot || rec === "option_" + slot || rec === label.trim().toLowerCase(),
      };
    })
    .filter((o): o is ProposalOption => Boolean(o));
}

// A proposal is open until any human answers it in reply.
export function openProposals(events: Message[]) {
  const answered = new Set(
    events.filter((m) => m.type === "answer" && m.sender.actor_type === "human" && m.in_reply_to).map((m) => m.in_reply_to),
  );
  return events.filter((m) => optionsOf(m).length > 0 && !answered.has(m.message_id));
}

export function answerTo(events: Message[], proposal: Message) {
  return events.find((m) => m.type === "answer" && m.sender.actor_type === "human" && m.in_reply_to === proposal.message_id);
}

export const CONSULT_RADIOLOGY = "Not sure which protocol -- check with Radiology";
export const isConsultOption = (label: string) => /not sure which (protocol|exam)/i.test(label);

export function postAnswer(token: string, threadId: string, proposal: Message, label: string) {
  return api<{ message_id?: string }>("/v1/human/actions", token, {
    thread_id: threadId,
    action: "post",
    type: "answer",
    visibility: { scope: "clinical_only" },
    in_reply_to: proposal.message_id,
    body: { text: label },
    idempotency_key: `wire-answer:${proposal.message_id}`,
  });
}

export function draftOnly(token: string, threadId: string, orderset: string, orderKey: string) {
  return api(providerPath(threadId) + "/draft-orders", token, {
    orderset,
    only: [orderKey],
    client_request_id: `only:${orderKey}:${crypto.randomUUID()}`,
  });
}

export function postInterject(token: string, threadId: string, text: string, toRole = "radiologist") {
  return api<{ message_id?: string }>("/v1/human/actions", token, {
    thread_id: threadId,
    action: "post",
    type: "question",
    visibility: { scope: "clinical_only" },
    body: { text, context_items: [{ label: "to:" + toRole, fhir_refs: [] }] },
    idempotency_key: `wire-note:${threadId}:${crypto.randomUUID()}`,
  });
}

export interface NearMissEntry {
  id: string;
  thread_id?: string | null;
  kind: "runaway_loop_halted" | "human_override" | "course_correction";
  actor_role: string;
  summary: string;
  hops: number;
  created_at: string;
}
export interface NearMisses {
  runaway_loops_halted: number;
  human_overrides_logged: number;
  entries: NearMissEntry[];
}

export function logCourseCorrection(token: string, threadId: string, actorRole: string, summary: string) {
  return api<NearMissEntry>("/v1/demo/near-misses", token, {
    thread_id: threadId,
    kind: "course_correction",
    actor_role: actorRole,
    summary: summary.slice(0, 500),
    hops: 0,
  });
}

export function nearMisses(token: string, threadId: string | undefined, signal?: AbortSignal) {
  const qs = threadId ? "?thread_id=" + part(threadId) : "";
  return api<NearMisses>("/v1/demo/near-misses" + qs, token, undefined, signal);
}

export type WarpMilestone = "+10m" | "+5m_snooze" | "+3h" | "+6h" | "+24h" | "+48h";
export type OutcomeHint = "aware_no_call" | "available_now" | "callback_window" | "no_response";
export interface WarpResult {
  thread_id: string;
  milestone: WarpMilestone;
  simulated_elapsed_label: string;
  reminder_message_id?: string;
  milestones: { milestone: string; simulated_elapsed_label: string; outcome_hint?: string | null }[];
}

export function timeWarp(token: string, threadId: string, milestone: WarpMilestone, outcomeHint?: OutcomeHint) {
  return api<WarpResult>("/v1/demo/time-warp", token, {
    thread_id: threadId,
    milestone,
    ...(outcomeHint ? { outcome_hint: outcomeHint } : {}),
  });
}

export function warpHistory(token: string, threadId: string, signal?: AbortSignal) {
  return api<{ milestones?: WarpResult["milestones"] }>("/v1/demo/time-warp/" + part(threadId), token, undefined, signal);
}

export type ScenarioVariant = "3A" | "3B";
export type PolicyPresetId = "ACR" | "NY" | "TX";

// The radiologist agent keys variant and policy preset by thread and accession; the provider agent
// only takes a Case D variant. An unstarted episode has no thread yet, so both agents key it by
// accession alone. Any agent missing the update is an error, never a partial success.
export async function setScenarioVariant(
  token: string,
  threadId: string | null,
  accession: string,
  variant: ScenarioVariant | null | undefined,
  policyPreset: PolicyPresetId = "ACR",
) {
  const thread = threadId ? { thread_id: threadId } : {};
  const requests = [
    api("/r/v1/demo/scenario-variant", token, {
      ...thread,
      accession,
      variant: variant ?? null,
      policy_preset: policyPreset,
    }),
  ];
  if (variant === "3A" || variant === "3B")
    requests.push(
      api("/pr/v1/demo/scenario-variant", token, { ...thread, accession, scenario_variant: variant }),
    );
  const results = await Promise.allSettled(requests);
  const failure = results.find((r): r is PromiseRejectedResult => r.status === "rejected");
  if (failure) {
    const detail = failure.reason instanceof Error ? failure.reason.message : "unavailable";
    const what = variant ? `Scenario ${variant}` : `Policy preset ${policyPreset}`;
    throw new Error(`${what} not applied on every agent: ${detail}`);
  }
  return variant ? `Scenario ${variant} set · ${policyPreset}` : `Policy preset ${policyPreset} set`;
}

// Network timer bookkeeping (timer fired, reminder, escalated) posted by the coordination service itself.
// Agent proposals triggered by a milestone are agent-sent and never match.
const TIMER_CODES = new Set(["timer_fired", "reminder", "escalated"]);
export function isTimerChurn(m: Message) {
  return m.type === "status" && m.sender.actor_type === "system" && TIMER_CODES.has(m.body.code ?? "");
}

// A patient's recorded answer as the clinician should read it: the approved option labels, else the text.
export function reportedLabel(m: Message): string | undefined {
  if (sideOf(m.sender.role) !== "patient" || (m.type !== "answer" && m.type !== "symptom_report")) return undefined;
  const item = m.body.item_id ? CLINICAL_STRINGS.items[m.body.item_id as keyof typeof CLINICAL_STRINGS.items] : undefined;
  const options: readonly { id: string; label: string }[] =
    item && "options" in item && Array.isArray(item.options) ? item.options : [];
  const ids = m.body.selected_option_ids ?? (m.body.selected_option_id ? [m.body.selected_option_id] : []);
  const labels = ids.map((id) => options.find((o) => o.id === id)?.label).filter((l): l is string => Boolean(l));
  const text = labels.length ? labels.join(", ") : m.body.text?.trim();
  return text ? "Reported: " + text : undefined;
}

// Cat 1 and safety-net traffic always breaks through the reading buffer.
export function isBreakthrough(m: Message) {
  return m.type === "safety_net" || m.body.category === 1 || m.body.possible_red_flag === true;
}

// Patient-facing activity: an approved disclosure or patient instruction, or a patient-side sender.
export function patientEngaged(events: Message[]) {
  return events.some(
    (m) =>
      sideOf(m.sender.role) === "patient" ||
      m.type === "patient_instruction" ||
      (m.type === "approval" &&
        m.body.decision === "approved" &&
        (m.body.gate_type === "disclosure" || m.body.gate_type === "patient_instruction")),
  );
}
