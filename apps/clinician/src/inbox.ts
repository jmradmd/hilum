import {
  ageSexOf, api, clockUtc, createHero, displayPatientName,
  humanize, isCat1Thread, isOpenThread, isTerminalClosed, list, part, RequestFailure, type ChartPatient, type Persona, type Thread,
} from "./api";
import {
  STAGE_CASES, createStageThread, devLogin, postStageFinding, RADIOLOGIST, type StageCaseSpec,
} from "./cases";
import { readable } from "./evidence";

function matches(spec: StageCaseSpec, thread: Thread) {
  return spec.accession === thread.accession && spec.patientRef === thread.patient_ref &&
    spec.scenarioId === thread.scenario_id;
}

export const FOLLOW_UP_NEEDED = "Follow-up needed";
export const NOT_STARTED_STATUS = "In review";
// Relay public thread open_gates only carries may_approve gates (not finding_ack), so unacknowledged
// Cat 2 findings arrive with open_gates: [] and one of these states until ACKNOWLEDGED.
const UNACKNOWLEDGED_STATES = ["DELIVERED", "OPENED", "ESCALATED"];

function session(spec?: StageCaseSpec, thread?: Thread, patient?: ChartPatient) {
  const category = thread && isCat1Thread(thread) ? 1 : thread?.category ?? spec!.category;
  const closed = Boolean(thread && isTerminalClosed(thread));
  const draft = Boolean(thread && thread.state === "CREATED" && category !== 1 && !thread.open_gates?.length);
  // A placeholder chart has no thread and no finding yet, so it stays neutral: no urgency, no preview.
  const status = closed && thread ? humanize(thread.state, true)
    : !thread ? (draft ? "Draft" : NOT_STARTED_STATUS)
    : draft ? "Draft"
    : category === 1 || (category === 2 && (UNACKNOWLEDGED_STATES.includes(thread.state) || Boolean(thread.open_gates?.length))) ? "Urgent"
    : thread.open_gates?.length ? FOLLOW_UP_NEEDED
    : spec?.id === "c" && UNACKNOWLEDGED_STATES.includes(thread.state) ? FOLLOW_UP_NEEDED
    : "Active";
  const chart = { ...spec?.patient, ...patient };
  const updated = thread?.updated_at ?? spec?.started;
  // Active findings lead: Cat 1 critical first, then active Cat 2 (Urgent while its receipt is open),
  // then follow-up and other active episodes. Drafts and unstarted charts follow; closed sort last.
  const rank = closed ? 5
    : !thread || draft ? 4
    : category === 1 ? 0
    : category === 2 ? 1
    : status === FOLLOW_UP_NEEDED ? 2
    : 3;
  return {
    key: spec?.id ?? thread!.thread_id,
    name: displayPatientName(chart, thread?.patient_ref ?? spec?.patientRef),
    ageSex: ageSexOf(chart), chart, spec, thread, category, status, rank,
    updated: Date.parse(updated ?? "") || 0,
    time: clockUtc(updated),
    study: spec?.study ?? readable(thread!.accession),
    summary: thread ? spec?.summary : undefined,
  };
}
export type ClinicalSession = ReturnType<typeof session>;

export function indexSessions(threads: Thread[], patients?: Map<string, ChartPatient>, pinnedThreadId?: string | null) {
  const episodes = threads.map(thread => session(
    STAGE_CASES.find(spec => matches(spec, thread)), thread, patients?.get(thread.thread_id),
  )).sort((a, b) =>
    Number(b.thread!.thread_id === pinnedThreadId) - Number(a.thread!.thread_id === pinnedThreadId) ||
    Number(isOpenThread(b.thread!)) - Number(isOpenThread(a.thread!)) ||
    a.rank - b.rank || b.updated - a.updated,
  );
  // Keep the pinned or most urgent open episode in the index; keep every other episode in history.
  const leads = new Map<string, ClinicalSession>();
  const earlier: ClinicalSession[] = [];
  for (const row of episodes) {
    const thread = row.thread!;
    const key = row.spec?.id ?? JSON.stringify([thread.accession, thread.patient_ref, thread.scenario_id]);
    if (leads.has(key)) earlier.push({ ...row, key: thread.thread_id });
    else leads.set(key, row);
  }
  for (const spec of STAGE_CASES) {
    if (!leads.has(spec.id)) leads.set(spec.id, session(spec));
  }
  const sessions = [...leads.values()].sort((a, b) => a.rank - b.rank || b.updated - a.updated);
  return { sessions, earlier: earlier.sort((a, b) => b.updated - a.updated) };
}

export const NOT_STARTED = "This case starts when Radiology sends the finding from OpenPACS.";

// Recheck on click since another surface may have opened the chart since the last poll.
// Retain an unfinished creation so retrying the finding uses its original idempotency key.
// Inside /stage (`startEpisodes` false) only an existing episode opens: the clinician never signs
// in as Radiology or posts a finding, because the radiologist starts every episode from OpenPACS.
export function caseResolver(token: string, persona: Persona, refresh: () => void, startEpisodes = true) {
  const pending = new Map<string, Promise<Thread>>();
  const unfinished = new Map<string, Thread>();
  async function resolve(spec: StageCaseSpec) {
    let thread = unfinished.get(spec.id);
    if (!thread) {
      const rows = list<Thread>(await api("/v1/threads?accession=" + part(spec.accession), token), "threads");
      const existing = indexSessions(rows).sessions.find(row => row.key === spec.id)?.thread;
      if (existing) return existing;
    }
    const radAuth = await devLogin(RADIOLOGIST);
    if (!thread) {
      if (spec.id === "a") {
        try {
          thread = await createHero(token, persona);
        } catch (e) {
          if (!(e instanceof RequestFailure && e.status === 409)) throw e;
          thread = await createStageThread(radAuth, spec);
        }
      } else {
        thread = await createStageThread(radAuth, spec);
      }
      unfinished.set(spec.id, thread);
    }
    await postStageFinding(radAuth, thread.thread_id, spec);
    unfinished.delete(spec.id);
    return thread;
  }
  return (row: ClinicalSession): Promise<Thread> => {
    const inFlight = pending.get(row.key);
    if (inFlight) return inFlight;
    if (row.thread && !unfinished.has(row.key)) return Promise.resolve(row.thread);
    if (!startEpisodes || !row.spec) return Promise.reject(new Error(NOT_STARTED));
    const task = resolve(row.spec!).then(thread => { refresh(); return thread; })
      .finally(() => pending.delete(row.key));
    pending.set(row.key, task);
    return task;
  };
}
