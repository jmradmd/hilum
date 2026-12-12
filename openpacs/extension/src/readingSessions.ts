import QRCode from 'qrcode';
import { api, demoRadiologist, HttpError, resolvePatientBaseUrl } from './api';
import type { Viewer } from './viewerCommands';

const LOOPBACK_ORIGIN = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$/;
/** Serialized origin of a loopback URL, or null. A default port is dropped, as in MessageEvent.origin. */
function loopbackOrigin(value: unknown, exact: boolean): string | null {
  if (typeof value !== 'string' || !value) return null;
  if (exact && !LOOPBACK_ORIGIN.test(value)) return null;
  try {
    const origin = new URL(value).origin;
    return LOOPBACK_ORIGIN.test(origin) ? origin : null;
  } catch {
    return null;
  }
}
function stageOriginParam(): string | null {
  return loopbackOrigin(new URLSearchParams(location.search).get('stage_origin'), true);
}
function defaultStageOrigin() {
  return `${location.protocol}//${location.hostname}:3100`;
}
let cachedStageOrigin: string | undefined;
/**
 * The /stage host that embeds this viewer: a loopback ?stage_origin=, else a loopback
 * referrer, else port 3100 on this host. Resolved once, since OHIF routing may drop the query.
 */
export function stageOrigin(): string {
  if (cachedStageOrigin) return cachedStageOrigin;
  const referrer = typeof document === 'undefined' ? null : document.referrer;
  cachedStageOrigin =
    stageOriginParam() ?? loopbackOrigin(referrer, false) ?? defaultStageOrigin();
  return cachedStageOrigin;
}
/** Origins allowed to steer the viewer by postMessage. */
export function trustedParents(): Set<string> {
  const origins = new Set([stageOrigin(), defaultStageOrigin()]);
  const param = stageOriginParam();
  if (param) origins.add(param);
  if (location.origin && location.origin !== 'null') origins.add(location.origin);
  return origins;
}
export type StageVariantMessage = {
  variant: string | null;
  threadId: string;
  resetEpisode: boolean;
};
type StageVariantWindow = Window & { __OPENPACS_STAGE_VARIANT__?: StageVariantMessage };
export function parseScenarioVariant(value: unknown): string | null {
  const v = typeof value === 'string' ? value.trim().toUpperCase() : '';
  return v === '3A' || v === '3B' ? v : null;
}
/** Validates and caches a trusted `hilum:scenario-variant` postMessage on `window` for closed-sidebar mounts. */
export function recordStageVariantMessage(e: MessageEvent): StageVariantMessage | null {
  if (typeof window === 'undefined') return null;
  if (e.source !== window.parent && e.source !== window.top && e.source !== window) return null;
  if (!trustedParents().has(e.origin) && e.source !== window) return null;
  if (e.data?.type !== 'hilum:scenario-variant') return null;
  const msg: StageVariantMessage = {
    variant: parseScenarioVariant(e.data.variant),
    threadId: typeof e.data.threadId === 'string' ? e.data.threadId.trim() : '',
    resetEpisode: e.data.resetEpisode === true,
  };
  (window as StageVariantWindow).__OPENPACS_STAGE_VARIANT__ = msg;
  return msg;
}
/** Latest trusted `hilum:scenario-variant` received by this window, if any. */
export function latestStageVariant(): StageVariantMessage | null {
  if (typeof window === 'undefined') return null;
  const cached = (window as StageVariantWindow).__OPENPACS_STAGE_VARIANT__;
  if (!cached || typeof cached !== 'object') return null;
  return {
    variant: parseScenarioVariant(cached.variant),
    threadId: typeof cached.threadId === 'string' ? cached.threadId.trim() : '',
    resetEpisode: cached.resetEpisode === true,
  };
}
/** Clears any cached `hilum:scenario-variant` on mode exit or study switch away from Case D. */
export function clearStageVariant() {
  if (typeof window !== 'undefined') delete (window as StageVariantWindow).__OPENPACS_STAGE_VARIANT__;
}
/** True when running inside the embedded /stage iframe (`?embed=1` or `data-openpacs-embedded="1"`). */
export function isEmbeddedHost(): boolean {
  const query =
    typeof location !== 'undefined'
      ? location.search || (location.href ? new URL(location.href).search : '')
      : '';
  return (
    new URLSearchParams(query).get('embed') === '1' ||
    (typeof document !== 'undefined' &&
      document.documentElement?.getAttribute?.('data-openpacs-embedded') === '1')
  );
}
/** Tells the embedding /stage host that a human-confirmed action opened this episode's thread. */
export function announceEpisodeStarted(detail: {
  caseId: string;
  threadId: string;
  studyUid: string;
  accession: string;
  patientEnrolled: boolean;
}) {
  if (window.parent === window) return;
  window.parent.postMessage({ type: 'hilum:episode-started', ...detail }, stageOrigin());
}
const studies = [
  {
    caseId: 'b',
    accession: 'SYN-ACC-B001',
    uid: '2.25.193699809292390621605462878773911168288',
    name: 'Desmond',
    modality: 'CTPA',
    category: 1,
  },
  {
    caseId: 'a',
    accession: 'SYN-ACC-A001',
    uid: '2.25.106828933299230927860245623211830043018',
    name: 'Maribel',
    modality: 'US',
    category: 2,
  },
  {
    caseId: 'c',
    accession: 'SYN-ACC-C001',
    uid: '2.25.32816404978747237876866242326013674973',
    name: 'Corinne',
    modality: 'CT',
    category: 3,
  },
  {
    caseId: 'd',
    accession: 'SYN-ACC-D002',
    uid: '2.25.339812623941248221255554995207735409444',
    name: 'Leonard',
    modality: 'MRI',
    category: 2,
  },
];

type Thread = {
  thread_id: string;
  patient_ref: string;
  accession: string;
  category: number;
  updated_at: string;
  state: string;
  open_gates: { gate_type: string; target_id: string; category?: number }[];
};

type Session = (typeof studies)[number] & {
  threadId: string;
  updated: number;
  open: boolean;
  unread: number;
  urgentUnread: boolean;
};

function priority(a: Session, b: Session) {
  return (
    Number(b.category === 1) - Number(a.category === 1) ||
    Number(b.open || b.unread > 0) - Number(a.open || a.unread > 0) ||
    b.updated - a.updated
  );
}

// The server lists clinical activity without a per-reader cursor. Unread counts only changes to
// the thread bound to the active reading episode after it was first seen; historical threads,
// unstarted studies and a freshly created thread never alert.
export class ReadingSessions {
  private previous = new Map<string, string>();
  private unread = new Set<string>();
  private active = '';
  private threads: Thread[] = [];
  private listeners = new Set<() => void>();
  private sessions = this.index();

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };
  snapshot = () => this.sessions;

  private index(): Session[] {
    return studies
      .map((study) => {
        const rows = this.threads.filter(
          (t) =>
            t.accession === study.accession &&
            t.patient_ref === 'Patient/syn-patient-case' + study.caseId
        );
        const choices = rows
          .map((t) => {
            const current = t.state !== 'CLOSED' && t.state !== 'EXPIRED';
            const cat1 = isCat1(t);
            const open = current || (t.state === 'EXPIRED' && cat1);
            const unread = Number(this.unread.has(t.thread_id));
            return {
              ...study,
              category: cat1 ? 1 : t.category,
              threadId: t.thread_id,
              current,
              open,
              unread,
              urgentUnread: Boolean(unread && urgentActivity(t)),
              updated: Date.parse(t.updated_at) || 0,
            };
          })
          // Expired emergencies still alert, but never replace a current reading episode.
          .sort((a, b) =>
            Number(b.current) - Number(a.current) || Number(b.open) - Number(a.open) || priority(a, b)
          );
        const { current: _, ...selected } = choices[0] ?? {
          ...study, threadId: '', updated: 0, open: false, current: false,
        };
        return {
          ...selected,
          unread: choices.reduce((n, item) => n + item.unread, 0),
          urgentUnread: choices.some((item) => item.urgentUnread),
        };
      })
      .sort(priority);
  }

  private publish() {
    this.sessions = this.index();
    this.listeners.forEach((notify) => notify());
  }

  /** Scopes unread to one episode thread; an empty id (unstarted study or reset) clears it. */
  setActiveThread(threadId: string) {
    if (threadId === this.active) return;
    this.active = threadId;
    const stale = [...this.unread].some((id) => id !== threadId);
    for (const id of [...this.unread]) if (id !== threadId) this.unread.delete(id);
    if (stale) this.publish();
  }

  clearUnread(accession?: string) {
    if (!this.unread.size) return;
    if (accession) {
      for (const thread of this.threads) {
        if (thread.accession === accession) this.unread.delete(thread.thread_id);
      }
    } else {
      this.unread.clear();
    }
    this.publish();
  }

  update(threads: Thread[]) {
    const versions = new Map<string, string>();
    let arrived = false;
    for (const thread of threads) {
      if (
        !studies.some(
          (s) =>
            s.accession === thread.accession &&
            thread.patient_ref === 'Patient/syn-patient-case' + s.caseId
        )
      )
        continue;
      const version = JSON.stringify([
        thread.accession,
        thread.updated_at,
        thread.category,
        thread.state,
        thread.open_gates,
      ]);
      const seen = this.previous.get(thread.thread_id);
      // The first sighting is the baseline; only later changes on the episode thread are unseen.
      if (thread.thread_id === this.active && seen !== undefined && version !== seen) {
        this.unread.add(thread.thread_id);
        if (urgentActivity(thread)) arrived = true;
      }
      versions.set(thread.thread_id, version);
    }
    if (
      versions.size === this.previous.size &&
      [...versions].every(([id, version]) => this.previous.get(id) === version)
    )
      return false;
    for (const id of this.unread) if (!versions.has(id)) this.unread.delete(id);
    this.previous = versions;
    this.threads = threads;
    this.publish();
    return arrived;
  }

  poll(onUrgent: () => void) {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const refresh = async () => {
      try {
        const signal = AbortSignal.any([controller.signal, AbortSignal.timeout(10000)]);
        const { threads } = await api('/v1/threads', undefined, signal);
        if (!controller.signal.aborted && this.update(threads)) onUrgent();
      } catch (error) {
        if (!controller.signal.aborted) console.debug('Reading sessions unavailable.', error);
      }
      if (!controller.signal.aborted) timer = setTimeout(refresh, 3000);
    };
    void refresh();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }
}

const viewerSessions = new WeakMap<Viewer, ReadingSessions>();
export function sessionsFor(viewer: Viewer) {
  let sessions = viewerSessions.get(viewer);
  if (!sessions) {
    sessions = new ReadingSessions();
    viewerSessions.set(viewer, sessions);
  }
  return sessions;
}

function isCat1(t: Thread) {
  return t.category === 1 || t.open_gates?.some((g) => g.category === 1 || g.gate_type === 'safety_net_ack');
}

function urgentActivity(t: Thread) {
  if (t.state === 'CLOSED') return false;
  if (t.state === 'EXPIRED') return isCat1(t);
  return (
    t.state === 'ESCALATED' ||
    (isCat1(t) &&
      (['CREATED', 'DELIVERED', 'OPENED'].includes(t.state) ||
        t.open_gates?.some((g) =>
          ['finding_ack', 'safety_net_ack', 'symptom_ack'].includes(g.gate_type)
        )))
  );
}

export function selectReadingSession(session: Session, stageOrigin: () => string) {
  const url = new URL(location.href);
  if (window.parent !== window && url.searchParams.get('embed') === '1') {
    window.parent.postMessage({ type: 'hilum:select-case', caseId: session.caseId }, stageOrigin());
    return;
  }
  url.searchParams.set('StudyInstanceUIDs', session.uid);
  url.searchParams.delete('variant');
  if (session.threadId) url.searchParams.set('thread_id', session.threadId);
  else url.searchParams.delete('thread_id');
  location.assign(url.href);
}

// Finding dispatch shared by the Send finding tab, the confirmation card and Case C signing.
const list = (value: unknown): any[] => (Array.isArray(value) ? value : []);
export type CaseConfig = {
  scenario: string;
  patient: string;
  /** Synthetic patient display name for the confirmation card. */
  name: string;
  category: 1 | 2 | 3;
  summary: string;
  letter: string;
  /**
   * Synthetic date of birth for patient check-in enrollment; omitted on clinical-only cases
   * (B, C, D) so they can never enroll a patient. Never read it for display.
   */
  dob?: string;
  /** Display-only synthetic MRN from the case FHIR seed. */
  mrn: string;
  /** Display-only synthetic date of birth (MM/DD/YYYY) from the case FHIR seed. */
  displayDob: string;
};
/** The ordering clinician every demo case notifies. */
export const ORDERING_PROVIDER_NAME = 'Dr. Elena Rostova';
export const cases: Record<string, CaseConfig> = {
  'SYN-ACC-A001': {
    scenario: 'hero.dvt-pe',
    patient: 'SYN-MRN-000001',
    name: 'Maribel Rivera',
    category: 2,
    summary: 'Acute right popliteal vein DVT',
    letter: 'a',
    mrn: 'SYN-MRN-000001',
    displayDob: '03/14/1958',
    dob: '1958-03-14',
  },
  'SYN-ACC-A002': {
    scenario: 'hero.dvt-pe',
    patient: 'SYN-MRN-000001',
    name: 'Maribel Rivera',
    category: 1,
    summary: '',
    letter: 'a',
    mrn: 'SYN-MRN-000001',
    displayDob: '03/14/1958',
  },
  'SYN-ACC-B001': {
    scenario: 'critical.two-party',
    patient: 'SYN-MRN-000002',
    name: 'Desmond Carter',
    category: 1,
    summary: 'Acute bilateral central pulmonary embolism; RV risk stratification advised',
    letter: 'b',
    mrn: 'SYN-MRN-000002',
    displayDob: '03/24/1965',
  },
  'SYN-ACC-C001': {
    patient: 'SYN-MRN-000003',
    name: 'Corinne Wu',
    scenario: 'followup.incidental',
    category: 3,
    summary: 'Indeterminate right adrenal nodule requiring follow-up',
    letter: 'c',
    mrn: 'SYN-MRN-000003',
    displayDob: '11/02/1972',
  },
  'SYN-ACC-D002': {
    patient: 'SYN-MRN-000004',
    name: 'Leonard Alvarez',
    scenario: 'followup.incidental',
    category: 2,
    summary: 'Arterial-phase hyperenhancing hepatic observation on multiphasic liver MRI',
    letter: 'd',
    mrn: 'SYN-MRN-000004',
    displayDob: '05/16/1963',
  },
};

/** Clinical members of every finding thread; a patient party joins only when enrolled. */
function threadMembers(party: string) {
  const members = [
    ['radiologist', 'human', window.config?.openpacs?.participantId ?? demoRadiologist],
    ['ordering_provider', 'human', 'demo-provider'],
    ['covering_provider', 'human', 'demo-covering-do'],
    ['covering_provider', 'human', 'demo-covering-pa'],
    ['covering_provider', 'human', 'demo-covering-np'],
    ['care_navigator', 'human', 'demo-navigator'],
    ['technologist', 'human', 'demo-technologist'],
    ['radiologist', 'agent', 'radiologist-agent'],
    ['ordering_provider', 'agent', 'provider-agent'],
    // Both :8160 personas join every clinical thread so their role feeds receive dispatches.
    ['technologist', 'agent', 'technologist-agent'],
    ['care_navigator', 'agent', 'navigator-agent'],
  ];
  if (party) members.push(['patient', 'human', party]);
  // The frozen sender schema is closed: exactly role, actor_type and participant_id.
  return members.map(([role, actor_type, participant_id]) => ({ role, actor_type, participant_id }));
}

export type FindingBody = {
  study_instance_uid: string;
  accession: string;
  category: number;
  summary: string;
  key_image?: unknown;
};
/** One resumable dispatch: thread creation, then the finding post, each recorded as it lands. */
export type DispatchAttempt = {
  id: string;
  party: string;
  partyPrefix: string;
  config: CaseConfig;
  accession: string;
  request: Record<string, unknown>;
  body: FindingBody;
  actionId: string;
  created: boolean;
  posted: boolean;
  tried?: boolean;
  enrollment?: any;
  link?: string;
  qr?: string;
  done?: boolean;
};
function threadRequest(a: Pick<DispatchAttempt, 'id' | 'party' | 'config' | 'accession'>, category: number) {
  return {
    thread_id: a.id,
    accession: a.accession,
    scenario_id: a.config.scenario,
    patient_ref: 'Patient/syn-patient-case' + a.config.letter,
    category,
    discloses_result: false,
    participants: threadMembers(a.party),
  };
}
export function newDispatch(options: {
  config: CaseConfig;
  accession: string;
  body: FindingBody;
  /** Patient party id; empty keeps the thread clinical-only. */
  party: string;
  partyPrefix?: string;
  actionId: string;
  threadId?: string;
}): DispatchAttempt {
  const id = options.threadId ?? crypto.randomUUID();
  const a = {
    id,
    party: options.party,
    partyPrefix: options.partyPrefix ?? 'patient-',
    config: options.config,
    accession: options.accession,
    body: options.body,
    actionId: options.actionId,
    created: false,
    posted: false,
  };
  return { ...a, request: threadRequest(a, options.body.category) };
}
/**
 * Creates the attempt's thread once. An interrupted response is recovered by listing the
 * accession; a 409 that is not this attempt's own thread gets one fresh thread and party id.
 */
export async function ensureThread(a: DispatchAttempt) {
  if (a.created) return;
  const landed = async () => {
    const { threads } = await api('/v1/threads?accession=' + encodeURIComponent(a.accession));
    return list(threads).some((t) => t?.thread_id === a.id);
  };
  if (a.tried && (await landed())) {
    a.created = true;
    return;
  }
  for (let round = 0; ; round++) {
    a.tried = true;
    try {
      await api('/v1/threads', a.request);
      a.created = true;
      return;
    } catch (e) {
      if (!(e instanceof HttpError && e.status === 409) || round > 0) throw e;
      if (await landed()) {
        a.created = true;
        return;
      }
      a.id = crypto.randomUUID();
      if (a.party) a.party = a.partyPrefix + crypto.randomUUID().slice(0, 8);
      a.request = threadRequest(a, a.body.category);
    }
  }
}
export async function postFinding(a: DispatchAttempt) {
  if (a.posted) return;
  await api('/v1/human/actions', {
    thread_id: a.id,
    action: 'post',
    type: 'finding',
    body: a.body,
    visibility: { scope: 'clinical_only' },
    idempotency_key: a.actionId,
  });
  a.posted = true;
}
/** Enrolls the attempt's patient party and records a validated check-in link with its QR code. */
export async function enrollPatient(a: DispatchAttempt) {
  if (!a.party || !a.config.dob) return;
  a.enrollment ??= await api('/v1/enrollments', {
    thread_id: a.id,
    party_id: a.party,
    dob: a.config.dob,
  });
  if (a.link) return;
  const publicBase = await resolvePatientBaseUrl();
  if (!a.enrollment.token && !a.enrollment.url && !a.enrollment.patient_url)
    throw Error('Patient check-in link unavailable.');
  const url = new URL(
    a.enrollment.patient_url ?? a.enrollment.url ?? '/l/' + encodeURIComponent(a.enrollment.token),
    publicBase
  );
  if (!/^https?:$/.test(url.protocol) || !/^\/l\/[\w-]+$/.test(url.pathname))
    throw Error('Invalid check-in link.');
  const svg = await QRCode.toString(url.href, { type: 'svg', margin: 4, width: 176 });
  a.link = url.href;
  a.qr = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
}

/** A finding dispatch awaiting the radiologist's confirmation, bound to one reading episode. */
export type DispatchProposal = {
  id: string;
  source: 'agent' | 'fallback';
  episodeId: string;
  study: string;
  accession: string;
  text: string;
  category: 1 | 2 | 3;
  notifyPatient: boolean;
};
/**
 * Retry key for one confirmed dispatch. Sorted keys over plain strings match their JCS form,
 * so the same episode, audience and finding always map to the same relay idempotency key.
 */
export async function episodeRetryKey(subject: {
  study_uid: string;
  accession: string;
  episode_id: string;
  audience: 'provider' | 'provider+patient';
  finding: string;
}) {
  const canonical = JSON.stringify({
    accession: subject.accession,
    audience: subject.audience,
    episode_id: subject.episode_id,
    finding: subject.finding,
    study_uid: subject.study_uid,
  });
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(canonical));
  const hex = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
  return 'pacs-finding:' + hex;
}
