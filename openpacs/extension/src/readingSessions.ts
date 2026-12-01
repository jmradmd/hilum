import { api } from './api';
import type { Viewer } from './viewerCommands';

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
  open_gates: { gate_type: string; target_id: string }[];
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

// The server lists clinical activity without a per-reader cursor. Each changed thread
// counts once until the reader opens the index. A canonical study alone never alerts.
export class ReadingSessions {
  private previous = new Map<string, string>();
  private unread = new Set<string>();
  private initialized = false;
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
            const open = !['CLOSED', 'EXPIRED'].includes(t.state);
            const unread = Number(this.unread.has(t.thread_id));
            return {
              ...study,
              category: t.category,
              threadId: t.thread_id,
              open,
              unread,
              urgentUnread: Boolean(unread && urgentActivity(t)),
              updated: Date.parse(t.updated_at) || 0,
            };
          })
          .sort(priority);
        const selected = choices[0] ?? { ...study, threadId: '', updated: 0, open: false };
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
      const urgent = urgentActivity(thread);
      const version = JSON.stringify([
        thread.accession,
        thread.updated_at,
        thread.category,
        thread.state,
        thread.open_gates,
      ]);
      if (version !== this.previous.get(thread.thread_id) && (this.initialized || urgent)) {
        this.unread.add(thread.thread_id);
        if (urgent) arrived = true;
      }
      versions.set(thread.thread_id, version);
    }
    this.initialized = true;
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

function urgentActivity(t: Thread) {
  if (t.state === 'CLOSED' || t.state === 'EXPIRED') return false;
  return (
    t.state === 'ESCALATED' ||
    (t.category === 1 &&
      (['CREATED', 'DELIVERED', 'OPENED'].includes(t.state) ||
        t.open_gates.some((g) =>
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
