import { Fragment, useEffect, useReducer, useRef, useState } from 'react';
import {
  communicationDetail,
  communicationReceiptDetail,
  verifiedCommunicationTimeline,
  verifiedReportSigned,
  verifiedSignedOrders,
  type SignedOrder,
  type VerifiedAcknowledgment,
} from './jcsVerify';
import { clinicalText, displayText } from './clinicalText';
import { api, HttpError, serializeMeasurements, subscribeThreadEvents } from './api';
import { envelope, type Viewer } from './viewerCommands';
import { currentStudy } from './hanging';
import { field } from './imaging';
import { DOCUMENT_IN_REPORT_LABEL, displaySeriesDescription, splitVerification } from './displayLabels';
import {
  announceEpisodeStarted,
  cases,
  ensureThread,
  isEmbeddedHost,
  newDispatch,
  postFinding,
  type DispatchAttempt,
} from './readingSessions';

type SignedSnapshot = Readonly<{
  study: string;
  threadId: string;
  note: string;
  findings: string;
  impression: string;
  communication: string;
}>;

export type ReportState = {
  findings: string;
  impression: string;
  communication: string;
  communicationEntries?: string[];
  signed?: boolean;
  heldInDraft?: boolean;
  addendum?: string;
  signKey?: string;
  signContentKey?: string;
  signing?: boolean;
  signedSnapshot?: SignedSnapshot;
  study?: string;
  threadId?: string;
  /** Export DICOM SR status for this study's draft only. */
  exportStatus?: string;
  /** Case C: the thread and finding that signing an unstarted study opens, kept for retries. */
  signThread?: DispatchAttempt;
};
export type InsertParams = {
  section: 'findings' | 'impression' | 'communication';
  text: string;
  source_refs: string[];
  human_ack_ref?: string;
};
const SECTIONS = ['findings', 'impression', 'communication'];
const SIGNED_NOTE = 'Radiology report signed by Dr. Chen, MD';
const AUTHENTICATED_SIGNED_NOTE = 'Radiology report signed by authenticated radiologist';
const CHECK_UNAVAILABLE =
  'Documentation check unavailable. Confirm the communication section before signing.';
const HOLD_BLOCKS_SIGN = 'Release the draft hold to sign.';
const FINDING_CHANGED = 'Active finding changed.';
const SR_UNAVAILABLE = 'DICOM SR export unavailable.';
const BASE64 = /^[A-Za-z0-9+/]+={0,2}$/;
/** `verifiedCommunicationTimeline` raises this only after every contributing signature verified. */
const NOTHING_TO_DOCUMENT = 'No verified communication to document.';

function withMetadata(report: ReportState): ReportState {
  // Versioning metadata stays non-enumerable so serialised report payloads keep their shape.
  for (const [key, value] of Object.entries({
    communicationEntries: [] as string[],
    signed: false,
    heldInDraft: false,
    addendum: '',
    signKey: undefined,
    signContentKey: undefined,
    signing: false,
    signedSnapshot: undefined,
    study: undefined,
    threadId: undefined,
    exportStatus: '',
    signThread: undefined,
  }))
    if (!(key in report))
      Object.defineProperty(report, key, { value, writable: true, configurable: true });
  return report;
}
/** The viewer's current report object; confirmed entries and sign state live on it across polls. */
export function reportState(viewer: Viewer): ReportState {
  return withMetadata(viewer.report as unknown as ReportState);
}
const drafts = new WeakMap<Viewer, Map<string, ReportState>>();
/**
 * Selects the report draft owned by `study`. Each study keeps its own draft, so switching
 * A -> B starts B empty and returning to A restores A's prose, communication and sign state.
 * An unclaimed draft (edited before any study resolved) is adopted by the first study.
 */
export function bindReport(viewer: Viewer, study: string): ReportState {
  const current = reportState(viewer);
  if (!study || current.study === study) return current;
  let byStudy = drafts.get(viewer);
  if (!byStudy) drafts.set(viewer, (byStudy = new Map()));
  if (!current.study) {
    current.study = study;
    byStudy.set(study, current);
    return current;
  }
  byStudy.set(current.study, current);
  let next = byStudy.get(study);
  if (!next) {
    next = withMetadata({ findings: '', impression: '', communication: '', signed: false } as ReportState);
    next.study = study;
    byStudy.set(study, next);
  }
  (viewer as { report: unknown }).report = next;
  return next;
}
/** Decodes an SR artifact and checks the DICOM Part 10 preamble marker. */
function dicomBytes(artifact: any): Uint8Array<ArrayBuffer> {
  const b64 = artifact?.base64;
  if (
    artifact?.media_type !== 'application/dicom' ||
    typeof b64 !== 'string' ||
    b64.length % 4 !== 0 ||
    !BASE64.test(b64)
  )
    throw Error(SR_UNAVAILABLE);
  let bytes: Uint8Array<ArrayBuffer>;
  try {
    bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
  } catch {
    throw Error(SR_UNAVAILABLE);
  }
  if (bytes.length <= 132 || String.fromCharCode(...bytes.subarray(128, 132)) !== 'DICM')
    throw Error(SR_UNAVAILABLE);
  return bytes;
}
/** Hands verified bytes to the browser as one `.dcm` download; the object URL is always released. */
function downloadDicom(bytes: Uint8Array<ArrayBuffer>, filename: string) {
  const url = URL.createObjectURL(new Blob([bytes], { type: 'application/dicom' }));
  const link = document.createElement('a');
  try {
    link.href = url;
    link.download = filename;
    link.rel = 'noopener';
    link.style.display = 'none';
    document.body.appendChild(link);
    link.click();
  } finally {
    link.remove();
    URL.revokeObjectURL(url);
  }
}
const splitLines = (text: string | undefined) => String(text ?? '').split('\n').filter(Boolean);
function resetCommunication(report: ReportState) {
  report.communication = '';
  report.communicationEntries = [];
  report.signed = false;
  report.heldInDraft = false;
  report.addendum = '';
  report.signKey = undefined;
  report.signContentKey = undefined;
  report.signedSnapshot = undefined;
}
/** A new reading episode on the open study: no thread, communication or sign state carries over. */
export function resetReportEpisode(viewer: Viewer) {
  const report = reportState(viewer);
  resetCommunication(report);
  report.threadId = undefined;
  report.signThread = undefined;
  viewer.notify();
}
function appendLine(existing: string | undefined, text: string) {
  return existing?.includes(text) ? existing : [existing, text].filter(Boolean).join('\n');
}
export function inReport(viewer: Viewer, text: string) {
  const report = reportState(viewer);
  return (
    report.communicationEntries!.includes(text) ||
    report.communication === text ||
    Boolean(report.addendum?.includes(text))
  );
}
const strings = (value: unknown) =>
  Array.isArray(value)
    ? value.filter((v): v is string => typeof v === 'string' && v.trim().length > 0)
    : [];
const firstText = (...values: unknown[]) =>
  values.find((v): v is string => typeof v === 'string' && v.trim().length > 0)?.trim();

/** Normalize a report-insert proposal; anything without verifiable text is dropped. */
export function toInsert(raw: any, section = 'communication'): InsertParams | null {
  if (!raw || typeof raw !== 'object' || raw.verified === false || raw.ok === false) return null;
  const text = firstText(raw.text, raw.sentence, raw.summary);
  const chosen = SECTIONS.includes(raw.section) ? raw.section : section;
  if (!text || !SECTIONS.includes(chosen)) return null;
  const ack = firstText(raw.human_ack_ref, raw.ack_id, raw.verification_ref);
  return {
    section: chosen,
    text,
    source_refs: strings(raw.source_refs ?? raw.cited_refs),
    ...(ack ? { human_ack_ref: ack } : {}),
  };
}

/**
 * Human-confirmed insert through `openpacs.reportInsert`. After signing, the base text stays
 * unchanged and the confirmed text lands in the Addendum instead.
 */
export async function insertIntoReport(viewer: Viewer, insert: InsertParams) {
  const report = reportState(viewer);
  const signed = Boolean(report.signed);
  const base = {
    findings: report.findings,
    impression: report.impression,
    communication: report.communication,
  };
  const r = await viewer.execute(
    envelope('openpacs.reportInsert', {
      section: insert.section,
      text: insert.text,
      source_refs: insert.source_refs,
      ...(insert.human_ack_ref ? { human_ack_ref: insert.human_ack_ref } : {}),
    })
  );
  if (!r.ok) throw Error(r.error.code + ' · ' + r.error.message);
  // A versioned viewer reports how it filed the insert; only older viewers need the merge below.
  if (r.result?.status === 'amended' || r.result?.status === 'preliminary') {
    viewer.notify();
    return r.result;
  }
  if (signed) {
    Object.assign(report, base);
    report.addendum = appendLine(report.addendum, insert.text);
  } else if (insert.section === 'communication' && !report.communicationEntries!.includes(insert.text))
    report.communicationEntries = [...report.communicationEntries!, insert.text];
  viewer.notify();
  return r.result;
}

/** Reads the service's `openpacs.reportInsert` command params, or its top-level statement. */
function summaryInsert(r: any): InsertParams | null {
  const command = r?.command;
  const params =
    command && typeof command === 'object'
      ? command.command === 'openpacs.reportInsert' && command.params?.section === 'communication'
        ? command.params
        : null
      : {
          text: r?.communication_statement,
          source_refs: r?.verification_refs,
          human_ack_ref: r?.verification_ref,
        };
  return params ? toInsert({ ...params, section: 'communication' }, 'communication') : null;
}

function requestSignal(signal: AbortSignal, timeoutMs = 8000): AbortSignal {
  const anySignal = (AbortSignal as { any?: (signals: AbortSignal[]) => AbortSignal }).any;
  const timeoutSignal = (AbortSignal as { timeout?: (ms: number) => AbortSignal }).timeout;
  return typeof anySignal === 'function' && typeof timeoutSignal === 'function'
    ? anySignal([signal, timeoutSignal(timeoutMs)])
    : signal;
}

export type ThreadVerifiedAck = { thread: string; ack: VerifiedAcknowledgment };

/**
 * Human-confirmed documentation of a receipt: a confirmed entry, an addendum line, or text frozen
 * at signing. `inReport` also matches the mirrored receipt, so it cannot drive the badge.
 */
export function isAckDocumented(report: ReportState, sentence: string): boolean {
  if (!sentence) return false;
  return (
    splitLines(report.addendum).includes(sentence) ||
    (report.signedSnapshot
      ? splitLines(report.signedSnapshot.communication).includes(sentence)
      : Boolean(report.communicationEntries?.includes(sentence)))
  );
}

/**
 * Verified clinician acknowledgment on the active thread; listens on `/v1/ws` and polls as
 * fallback. Runs silently in the background (never alerts) so the Report tab badge lights up
 * immediately even while the Assistant tab is active.
 */
export function useVerifiedAck(thread: string, active: boolean): ThreadVerifiedAck | null {
  const [state, setState] = useState<ThreadVerifiedAck | null>(null);
  useEffect(() => {
    setState((old) => (old && old.thread === thread && active ? old : null));
    if (!thread || !active) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let inFlight = false;
    let queued = false;
    const read = async () => {
      if (inFlight) {
        queued = true;
        return;
      }
      inFlight = true;
      clearTimeout(timer);
      try {
        const ack = await communicationReceiptDetail(thread, undefined, requestSignal(c.signal));
        if (!c.signal.aborted) {
          setState((old) => {
            if (!ack.sentence) return old ? null : old;
            if (
              old &&
              old.thread === thread &&
              old.ack.sentence === ack.sentence &&
              old.ack.ackId === ack.ackId &&
              old.ack.actorDisplay === ack.actorDisplay
            )
              return old;
            return { thread, ack };
          });
        }
      } catch {
        // DETERMINISTIC_FALLBACK: background ack badge fails closed without raising a sidebar alert.
        if (!c.signal.aborted) setState((old) => (old ? null : old));
      } finally {
        inFlight = false;
        if (!c.signal.aborted) {
          if (queued) {
            queued = false;
            void read();
          } else {
            timer = setTimeout(read, 3000);
          }
        }
      }
    };
    const unsub = subscribeThreadEvents(thread, () => {
      void read();
    });
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
      unsub();
    };
  }, [thread, active]);
  return state && state.thread === thread ? state : null;
}

/** Verified communication summary for the active thread; reacts to `/v1/ws` and polls while visible. */
export function useCommunicationSummary(thread: string, active: boolean) {
  const [summary, setSummary] = useState<InsertParams | null>(null);
  useEffect(() => {
    setSummary(null);
    if (!thread || !active) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let inFlight = false;
    let queued = false;
    let summaryServiceMissing = false;
    const read = async () => {
      if (inFlight) {
        queued = true;
        return;
      }
      inFlight = true;
      clearTimeout(timer);
      let stop = false;
      try {
        let localVerified: Awaited<ReturnType<typeof verifiedCommunicationTimeline>> | null = null;
        try {
          localVerified = await verifiedCommunicationTimeline(thread, c.signal);
        } catch (e) {
          // Only a fully verified history with nothing to summarise may ask the service;
          // a bad signature or unavailable proof never falls back.
          if (!(e instanceof Error && e.message === NOTHING_TO_DOCUMENT)) throw e;
        }
        if (c.signal.aborted) return;
        if (localVerified?.text) {
          const next: InsertParams = {
            section: 'communication',
            text: localVerified.text,
            source_refs: strings(localVerified.refs),
          };
          setSummary((old) => (old?.text === next.text ? old : next));
        } else if (!summaryServiceMissing) {
          // Valid history with no local summary: ask the service (POST-only route).
          const r: any = await api(
            '/r/v1/threads/' + encodeURIComponent(thread) + '/communication-summary',
            {},
            c.signal
          );
          if (c.signal.aborted) return;
          const next = summaryInsert(r);
          setSummary((old) =>
            old?.text === next?.text && old?.human_ack_ref === next?.human_ack_ref ? old : next
          );
        }
      } catch (e) {
        if (c.signal.aborted) return;
        setSummary(null);
        // No summary service for this deployment; stop asking the service route while staying live on local envelopes.
        if (e instanceof HttpError && [404, 405].includes(e.status)) {
          summaryServiceMissing = true;
          stop = true;
        }
      } finally {
        inFlight = false;
        if (!c.signal.aborted) {
          if (queued) {
            queued = false;
            void read();
          } else if (!stop) {
            timer = setTimeout(read, 3000);
          }
        }
      }
    };
    const unsub = subscribeThreadEvents(thread, () => {
      void read();
    });
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
      unsub();
    };
  }, [thread, active]);
  return summary;
}

/** Orders signed on the active thread, from verified envelopes only; reacts to `/v1/ws` and polls while visible. */
export function useSignedOrders(thread: string, active: boolean) {
  const [orders, setOrders] = useState<{ thread: string; list: SignedOrder[] }>({
    thread: '',
    list: [],
  });
  useEffect(() => {
    if (!thread || !active) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    let inFlight = false;
    let queued = false;
    const read = async () => {
      if (inFlight) {
        queued = true;
        return;
      }
      inFlight = true;
      clearTimeout(timer);
      let list: SignedOrder[] = [];
      try {
        list = await verifiedSignedOrders(thread, c.signal);
      } catch {
        // DETERMINISTIC_FALLBACK: an unreadable or unverifiable thread shows no signed order.
        list = [];
      }
      if (!c.signal.aborted) {
        setOrders((old) =>
          old.thread === thread && JSON.stringify(old.list) === JSON.stringify(list)
            ? old
            : { thread, list }
        );
      }
      inFlight = false;
      if (!c.signal.aborted) {
        if (queued) {
          queued = false;
          void read();
        } else {
          timer = setTimeout(read, 3000);
        }
      }
    };
    const unsub = subscribeThreadEvents(thread, () => {
      void read();
    });
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
      unsub();
    };
  }, [thread, active]);
  return thread && orders.thread === thread ? orders.list : [];
}

/** One receipt line per verified signed order. */
export function SignedOrders({ orders }: { orders: SignedOrder[] }) {
  if (!orders.length) return null;
  return (
    <ul className="order-signed" data-testid="openpacs-order-signed" aria-label="Signed orders">
      {orders.map((o) => (
        <li key={o.orderKey} role="status">
          <span className="badge signed">Order Signed</span> {o.display}
        </li>
      ))}
    </ul>
  );
}

/**
 * One verified communication line. The trailing verification reference sits on its own muted
 * line, while the paragraph text stays the exact single-line statement.
 */
function VerifiedLine({ text }: { text: string }) {
  const parts = splitVerification(text);
  if (!parts) return <p>{text}</p>;
  return (
    <p>
      {parts.main}
      {' '}
      <span className="report-verify-hash" style={{ display: 'block' }}>
        {parts.suffix}
      </span>
    </p>
  );
}

export function ZoopButton({
  viewer,
  insert,
  run,
  busy,
}: {
  viewer: Viewer;
  insert: InsertParams;
  run: (operation: () => Promise<any>) => Promise<boolean>;
  busy: boolean;
}) {
  const done = inReport(viewer, insert.text);
  return (
    <button disabled={busy || done} onClick={() => run(() => insertIntoReport(viewer, insert))}>
      {done ? 'In report' : DOCUMENT_IN_REPORT_LABEL}
    </button>
  );
}

type Forgotten = { prompt: string; insert: InsertParams | null };
async function forgottenDocCheck(thread: string) {
  const r: any = await api(
    '/r/v1/threads/' + encodeURIComponent(thread) + '/forgotten-doc-check',
    { communication_documented: false }
  );
  // Offline or refused: the caller shows CHECK_UNAVAILABLE rather than signing silently.
  if (r?.ok === false || r?.chaos_offline) throw Error('Documentation check offline.');
  const prompt = firstText(r?.reply_text, r?.prompt, r?.message);
  if (!r?.needed || !prompt) return null;
  const localVerified = await verifiedCommunicationTimeline(thread).catch(() => null);
  const insert: InsertParams | null = localVerified?.text
    ? { section: 'communication', text: localVerified.text, source_refs: strings(localVerified.refs) }
    : null;
  return { prompt, insert } as Forgotten;
}

type Poll = {
  thread: string;
  study: string;
  sentence: string;
  ackId: string;
  actorDisplay: string;
  actorCredential: string;
  status: string;
};
const NO_POLL: Poll = {
  thread: '',
  study: '',
  sentence: '',
  ackId: '',
  actorDisplay: '',
  actorCredential: '',
  status: '',
};

const NOT_RECORDED = 'Not provided in the study record.';
const dicomDate = (value: unknown) => {
  const m = /^(\d{4})(\d{2})(\d{2})$/.exec(String(value ?? ''));
  return m ? m[1] + '-' + m[2] + '-' + m[3] : '';
};

type CaseReportTemplate = {
  exam: string;
  indication: string;
  comparison?: string;
  findings: string;
  impression: string;
};

/**
 * Structured synthetic case draft defaults aligned with the synthetic FHIR charts for Cases A-D.
 * Used only when the corresponding DICOM header tag or manual report prose is empty; non-demo
 * studies remain strictly DICOM-metadata-only.
 */
const CASE_REPORT_DEFAULTS: Record<string, CaseReportTemplate> = {
  'SYN-ACC-A001': {
    exam: 'Right Lower-Extremity Venous Duplex Ultrasound',
    indication:
      'Right calf swelling and pain, POD5 s/p right total knee arthroplasty; evaluate for DVT.',
    findings:
      'Grayscale compression clips of the right common femoral vein, great saphenous junction, mid-thigh femoral vein, and popliteal vein were reviewed. The right common femoral, saphenofemoral junction, and mid-thigh femoral veins demonstrate normal compressibility. The right popliteal vein is noncompressible with intraluminal echogenic thrombus consistent with acute deep venous thrombosis.',
    impression: '1. Acute right popliteal vein deep venous thrombosis (Category 2 finding).',
  },
  'SYN-ACC-A002': {
    exam: 'CTA Pulmonary Arteries',
    indication:
      'Acute cardiopulmonary symptoms following right lower-extremity DVT; evaluate for pulmonary embolism.',
    findings:
      'CT pulmonary angiography demonstrates right-sided pulmonary arterial filling defects consistent with acute pulmonary embolism.',
    impression: '1. Acute right-sided pulmonary embolism (Category 1 critical finding).',
  },
  'SYN-ACC-B001': {
    exam: 'CTA Pulmonary Arteries',
    indication:
      'Acute worsening shortness of breath and pleuritic chest pain with tachycardia and hypoxemia, POD19 s/p laparoscopic sigmoid colectomy (apixaban stopped); evaluate for pulmonary embolism.',
    findings:
      'Intraluminal filling defects involve the central and bilateral main pulmonary arteries in a saddle-type distribution, extending into lobar branches. Right ventricular strain assessment with bedside echocardiography and troponin is advised.',
    impression:
      '1. Acute bilateral central pulmonary embolism; right ventricular risk stratification advised (Category 1 critical finding).',
  },
  'SYN-ACC-C001': {
    exam: 'CT Abdomen and Pelvis with Contrast',
    indication:
      'Intermittent left lower quadrant abdominal pain for 3 days; evaluate for uncomplicated diverticulitis.',
    findings:
      'Contrast-enhanced portal venous and delayed abdominal/pelvic images demonstrate an indeterminate right adrenal nodule. No acute bowel perforation or abscess identified.',
    impression:
      '1. Indeterminate right adrenal nodule; dedicated adrenal follow-up imaging recommended (Category 3 incidental finding).',
  },
  'SYN-ACC-D002': {
    exam: 'Multiphasic Liver MRI with and without Contrast',
    indication:
      'Delayed follow-up multiphasic liver MRI (218 days after 2026-04-13 prior) for prior indeterminate hepatic observation with rising AFP (14.2 to 68.5 ng/mL) in compensated chronic hepatitis B cirrhosis.',
    comparison: 'Multiphasic liver MRI, 2026-04-13 (218 days prior).',
    findings:
      'Background cirrhotic liver morphology. Multiphasic dynamic T1-weighted sequences demonstrate an arterial-phase hyperenhancing hepatic observation with interval progression compared with the 2026-04-13 prior examination.',
    impression:
      '1. Arterial-phase hyperenhancing hepatic observation on multiphasic liver MRI in compensated chronic hepatitis B cirrhosis; prompt hepatology/oncology correlation recommended (Category 2 finding).',
  },
};

function caseTemplate(accession: string, patientId: string): CaseReportTemplate | undefined {
  const cfg = cases[accession];
  if (!cfg) return undefined;
  if (patientId && patientId !== cfg.patient) return undefined;
  return CASE_REPORT_DEFAULTS[accession];
}

function acknowledgedByLabel(actorDisplay: string, actorCredential: string): string {
  const cleaned = actorDisplay.trim();
  const cred = actorCredential.trim();
  if (!cleaned) return '';
  const base = cleaned.replace(/,.*$/, '').replace(/^(?:dr\.?|doctor)\s+/i, '').trim();
  const last = base.split(/\s+/).filter(Boolean).at(-1) ?? '';
  if (last && (cred === 'MD' || cred === 'DO')) return 'Dr. ' + last;
  if (last && cred) return last + ', ' + cred;
  return cleaned;
}

/** Report header sections taken from loaded DICOM metadata, with synthetic case defaults for Cases A-D. */
function studyHeader(viewer: Viewer, study: string, accession: string) {
  const displays = viewer.imaging.displays;
  const own = displays.filter((d) => field(d, 'StudyInstanceUID') === study);
  const ds = own[0];
  const unique = (values: unknown[]) =>
    [...new Set(values.filter((v): v is string => typeof v === 'string' && v.trim().length > 0))];
  const resolvedAccession = accession || field(ds, 'AccessionNumber') || '';
  const patientId = field(ds, 'PatientID') || '';
  const tpl = caseTemplate(resolvedAccession, patientId);
  const date = dicomDate(field(ds, 'StudyDate'));
  const exam = [
    field(ds, 'StudyDescription') || tpl?.exam || field(ds, 'Modality'),
    resolvedAccession,
    date,
  ].filter(Boolean);
  const series = unique(own.map((d) => displaySeriesDescription(field(d, 'SeriesDescription'))));
  const modality = field(ds, 'Modality');
  const priors = new Map<string, string>();
  for (const d of displays) {
    const uid = field(d, 'StudyInstanceUID');
    if (!uid || uid === study || priors.has(uid) || !patientId || field(d, 'PatientID') !== patientId)
      continue;
    priors.set(
      uid,
      [field(d, 'StudyDescription') || field(d, 'Modality'), dicomDate(field(d, 'StudyDate'))]
        .filter(Boolean)
        .join(', ')
    );
  }
  return {
    exam: exam.join(' · ') || NOT_RECORDED,
    indication:
      firstText(
        field(ds, 'ReasonForTheRequestedProcedure'),
        field(ds, 'RequestedProcedureDescription'),
        tpl?.indication
      ) ?? NOT_RECORDED,
    technique: series.length
      ? (modality ? modality + ': ' : '') + series.join('; ')
      : NOT_RECORDED,
    comparison: [...priors.values()].filter(Boolean).join('; ') || tpl?.comparison || 'None.',
    defaultFindings: tpl?.findings ?? '',
    defaultImpression: tpl?.impression ?? '',
  };
}

function effectiveProse(report: ReportState, header: ReturnType<typeof studyHeader>) {
  return {
    findings: String(report.findings ?? '').trim() || header.defaultFindings || 'Not yet dictated.',
    impression: String(report.impression ?? '').trim() || header.defaultImpression || 'Not yet dictated.',
  };
}

export function Report({
  viewer,
  thread,
  study,
  accession,
  run,
  busy,
  visible,
  patient,
  onThread,
  liveAck,
}: {
  viewer: Viewer;
  thread: string;
  study: string;
  accession?: string;
  run: (operation: () => Promise<any>) => Promise<boolean>;
  busy: boolean;
  visible: boolean;
  /** Patient ID of the open study; signing an unstarted Case C study requires a match. */
  patient?: string;
  /** Receives the thread that signing an unstarted Case C study opens. */
  onThread?: (id: string) => void;
  /** Pre-verified acknowledgment from CockpitSidebar for zero-flicker tab switching. */
  liveAck?: ThreadVerifiedAck | null;
}) {
  const report = bindReport(viewer, study);
  const [, rerender] = useReducer((n: number) => n + 1, 0);
  const [sheetOpen, setSheetOpen] = useState(true);
  const [poll, setPoll] = useState<Poll>(NO_POLL),
    [pending, setPending] = useState<{ report: ReportState; check: Forgotten } | null>(null);
  // Latest props, so work resumed after an await can tell whether its study still owns the pane.
  const live = useRef({ thread, study, report, accession });
  live.current = { thread, study, report, accession };
  const summary = useCommunicationSummary(thread, visible);
  const signedOrders = useSignedOrders(thread, visible);
  useEffect(() => {
    const target = report;
    // Confirmed entries belong to one finding thread; only a real switch clears them.
    if (thread && target.threadId && target.threadId !== thread) resetCommunication(target);
    if (thread) target.threadId = thread;
    setPoll((old) => (old.thread === thread && old.study === study ? old : NO_POLL));
    setPending(null);
    if (!visible || !thread) return;
    const c = new AbortController();
    const owned = () => !c.signal.aborted && target.threadId === thread && viewer.report === target;
    // Unsigned drafts mirror only the current verified receipt; a superseded one never lingers.
    const mirror = (sentence: string) => {
      if (!owned() || target.signed) return;
      const merged = [...target.communicationEntries!];
      if (sentence && !merged.includes(sentence)) merged.push(sentence);
      target.communication = merged.join('\n');
    };
    let timer: ReturnType<typeof setTimeout> | undefined;
    let inFlight = false;
    let queued = false;
    const read = async () => {
      if (inFlight) {
        queued = true;
        return;
      }
      inFlight = true;
      clearTimeout(timer);
      const reqSig = requestSignal(c.signal);
      try {
        if (!target.signed && !target.signing) {
          // The v1.1 status recovers addendum routing, never the locally signed prose.
          const signedOnThread = await verifiedReportSigned(thread, reqSig).catch(() => false);
          if (signedOnThread && owned() && !target.signed && !target.signing) {
            target.signed = true;
            target.heldInDraft = false;
            viewer.notify();
          }
        }
        try {
          const verified = await communicationReceiptDetail(thread, undefined, reqSig);
          if (!c.signal.aborted) {
            mirror(verified.sentence);
            setPoll({
              thread,
              study,
              sentence: verified.sentence,
              ackId: verified.ackId,
              actorDisplay: verified.actorDisplay,
              actorCredential: verified.actorCredential,
              status: '',
            });
          }
        } catch {
          if (!c.signal.aborted) {
            mirror('');
            setPoll({
              thread,
              study,
              sentence: '',
              ackId: '',
              actorDisplay: '',
              actorCredential: '',
              status: 'Acknowledgment could not be verified.',
            });
          }
        }
      } finally {
        inFlight = false;
        if (!c.signal.aborted) {
          if (queued) {
            queued = false;
            void read();
          } else {
            timer = setTimeout(read, 2500);
          }
        }
      }
    };
    const unsub = subscribeThreadEvents(thread, () => {
      void read();
    });
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
      unsub();
    };
  }, [thread, study, visible, viewer, report]);

  const fresh = poll.thread === thread && poll.study === study;
  const seededAck = !fresh && liveAck && liveAck.thread === thread ? liveAck.ack : null;
  const receipt = fresh ? poll.sentence : (seededAck?.sentence ?? ''),
    ackId = fresh ? poll.ackId : (seededAck?.ackId ?? ''),
    actorDisplay = fresh ? poll.actorDisplay : (seededAck?.actorDisplay ?? ''),
    actorCredential = fresh ? poll.actorCredential : (seededAck?.actorCredential ?? ''),
    status = fresh ? poll.status : '';
  const forgotten = pending?.report === report ? pending.check : null;
  const signed = Boolean(report.signed),
    signing = Boolean(report.signing),
    held = Boolean(report.heldInDraft);
  const snapshot = signed && report.signedSnapshot?.study === study &&
    report.signedSnapshot.threadId === (thread || report.threadId) ? report.signedSnapshot : undefined;
  // A signed report renders the Communication lines frozen at signing.
  const lines = signed ? splitLines(snapshot?.communication ?? report.communication) : [...report.communicationEntries!];
  if (!signed && receipt && !lines.includes(receipt)) lines.push(receipt);
  const ackDocumented = isAckDocumented(report, receipt);
  const ackInsert: InsertParams | null = receipt
    ? {
        section: 'communication',
        text: receipt,
        source_refs: ackId ? [ackId] : [],
        ...(ackId ? { human_ack_ref: ackId } : {}),
      }
    : null;
  const ackWho = acknowledgedByLabel(actorDisplay, actorCredential);
  const ackBadgeLabel = ackDocumented
    ? (ackWho ? '✓ Acknowledged by ' + ackWho : '✓ Acknowledged') + ' · Documented in report'
    : signed
      ? (ackWho ? '✓ Acknowledged by ' + ackWho : '✓ Acknowledged') + ' · Insert into addendum'
      : ackWho
        ? '✓ Acknowledged by ' + ackWho + ' · Insert into report'
        : '✓ Acknowledged · Insert communication documentation';
  // A receipt that arrives after signing is only a candidate for the Addendum.
  const lateReceipt: InsertParams | null =
    signed &&
    receipt &&
    !lines.includes(receipt) &&
    !splitLines(report.addendum).includes(receipt) &&
    summary?.text !== receipt
      ? {
          section: 'communication',
          text: receipt,
          source_refs: ackId ? [ackId] : [],
          ...(ackId ? { human_ack_ref: ackId } : {}),
        }
      : null;
  const zoopInsert = forgotten?.insert ?? summary;

  const stageEmbed = isEmbeddedHost();
  // Case C (Cat 3 incidental) is the one case whose episode starts when the report is signed.
  const subject = accession ? cases[accession] : undefined;
  const opensThread =
    !thread &&
    Boolean(study) &&
    subject?.letter === 'c' &&
    subject.category === 3 &&
    patient === subject.patient;

  async function sign(force: boolean) {
    const target = report;
    if (target.signed || target.signing) return;
    if (target.heldInDraft) throw Error(HOLD_BLOCKS_SIGN);

    // Allocate the Case C thread before capturing the subject. Retries resume its dispatch.
    if (!thread) {
      if (!opensThread || !subject || !accession)
        throw Error(
          stageEmbed
            ? 'Communication thread is still loading.'
            : 'Send the finding first to open a clinician thread.'
        );
      target.signThread ??= newDispatch({
        config: subject,
        accession,
        party: '',
        body: { study_instance_uid: study, accession, category: subject.category, summary: subject.summary },
        actionId: 'pacs-sign-finding:' + crypto.randomUUID(),
      });
    }
    const opening = thread ? undefined : target.signThread;
    const threadId = opening ? opening.id : thread;
    const viewerWasBound = Boolean(viewer.threadId);
    const prose = () => effectiveProse(target, studyHeader(viewer, study, live.current.accession ?? ''));
    const draft = {
      study, threadId, ...prose(), communication: lines.join('\n') || target.communication,
    };
    // New receipts may arrive during signing. Only explicit inserts change the draft.
    const entries = [...target.communicationEntries!];
    const assertCurrent = () => {
      const current = prose();
      const awaitingBinding = opening && !opening.done && !target.threadId;
      const viewerBound = viewerWasBound || Boolean(viewer.threadId);
      if (
        live.current.report !== target || viewer.report !== target ||
        live.current.study !== study || target.study !== study || currentStudy(viewer.imaging) !== study ||
        (live.current.thread !== threadId && !(opening && !live.current.thread)) ||
        (viewerBound && viewer.threadId !== threadId) ||
        (opening && (target.signThread !== opening || opening.id !== threadId)) ||
        (target.threadId !== threadId && !awaitingBinding) ||
        current.findings !== draft.findings || current.impression !== draft.impression ||
        entries.length !== target.communicationEntries!.length ||
        entries.some((line, i) => line !== target.communicationEntries![i])
      ) throw Error(FINDING_CHANGED);
      if (target.heldInDraft) throw Error(HOLD_BLOCKS_SIGN);
    };

    target.signing = true;
    rerender();
    try {
      assertCurrent();
      if (opening) {
        await ensureThread(opening);
        assertCurrent();
        await postFinding(opening);
        assertCurrent();
        target.threadId = threadId;
        if (!opening.done) {
          opening.done = true;
          onThread?.(threadId);
          if (stageEmbed)
            announceEpisodeStarted({
              caseId: opening.config.letter, threadId, studyUid: study,
              accession: opening.accession, patientEnrolled: false,
            });
        }
      }
      if (!force && !draft.communication) {
        let check: Forgotten | null;
        try {
          check = await forgottenDocCheck(threadId);
        } catch {
          check = { prompt: CHECK_UNAVAILABLE, insert: null };
        }
        if (check) {
          assertCurrent();
          setPending({ report: target, check });
          return false;
        }
      }
      assertCurrent();
      const note = typeof window.config?.openpacs?.getAccessToken === 'function'
        ? AUTHENTICATED_SIGNED_NOTE : SIGNED_NOTE;
      const frozen = Object.freeze({ ...draft, note });
      // Local only: the v1.1 status body has no report content or digest field.
      const contentKey = JSON.stringify(frozen);
      if (target.signContentKey !== contentKey || !target.signKey) {
        target.signKey = crypto.randomUUID();
        target.signContentKey = contentKey;
      }
      const receipt = await api('/v1/human/actions', {
        thread_id: threadId,
        action: 'post',
        type: 'status',
        visibility: { scope: 'clinical_only' },
        idempotency_key: target.signKey,
        body: { code: 'report_signed', note: frozen.note },
      });
      assertCurrent();
      if (
        !receipt || typeof receipt !== 'object' || Array.isArray(receipt) ||
        typeof receipt.message_id !== 'string' || !receipt.message_id.trim() ||
        ('thread_id' in receipt && receipt.thread_id !== threadId)
      ) throw Error('Report signing receipt could not be confirmed.');
      target.signedSnapshot = frozen;
      target.communication = frozen.communication;
      target.signed = true;
      target.heldInDraft = false;
      setPending(null);
      viewer.notify();
    } finally {
      target.signing = false;
      rerender();
    }
  }

  async function exportSr() {
    // Snapshot the study, thread and draft at click time; later awaits never re-read them.
    const target = report;
    const ds = viewer.imaging.displays.find((d) => field(d, 'StudyInstanceUID') === study);
    const snap = {
      study: study as string,
      thread: thread as string,
      accession: (accession || field(ds, 'AccessionNumber') || '') as string,
      findings: target.findings,
      impression: target.impression,
    };
    const owns = () =>
      live.current.report === target &&
      live.current.study === snap.study &&
      live.current.thread === snap.thread &&
      viewer.report === target &&
      currentStudy(viewer.imaging) === snap.study;
    target.exportStatus = '';
    rerender();
    if (!snap.study || !owns()) throw Error(FINDING_CHANGED);
    const measurements = serializeMeasurements(viewer.measurements());
    const verified = snap.thread
      ? await communicationDetail(snap.thread)
      : { sentence: '', ackId: '' };
    if (!owns()) throw Error(FINDING_CHANGED);
    const r: any = await api('/r/v1/reports/' + encodeURIComponent(snap.study) + '/export', {
      findings: snap.findings,
      impression: snap.impression,
      measurements,
      ...(snap.accession ? { accession: snap.accession } : {}),
      ...(snap.thread ? { thread_id: snap.thread } : {}),
      // Only the freshly verified acknowledgment counts; a superseded one is never reused.
      ...(verified.ackId ? { ack_id: verified.ackId } : {}),
      include_dicom_sr: true,
    });
    if (!owns()) throw Error(FINDING_CHANGED);
    if (
      r?.study_instance_uid !== snap.study ||
      (snap.accession && r.accession !== snap.accession) ||
      r.preliminary !== true ||
      r.signed !== false
    )
      throw Error(SR_UNAVAILABLE);
    const bytes = dicomBytes(r.dicom_sr);
    const filename =
      'preliminary-sr-' +
      (r.accession || snap.accession || snap.study).replace(/[^A-Za-z0-9._-]/g, '_') +
      '.dcm';
    downloadDicom(bytes, filename);
    target.exportStatus = 'Exported · ' + filename;
    rerender();
  }

  const editableFields = (['findings', 'impression'] as const).map((key) => (
    <label key={key}>
      {key === 'findings' ? 'Findings' : 'Impression'}
      <textarea
        rows={3}
        readOnly={signed || signing}
        value={snapshot?.[key] ?? report[key]}
        onChange={(e) => {
          if (report.signed || signing) return;
          report[key] = e.target.value;
          viewer.notify();
          rerender();
        }}
      />
    </label>
  ));

  return (
    <section>
      <h2>{snapshot ? 'Signed report' : signed ? 'Local report text' : 'Preliminary'}</h2>
      <div className="report-state">
        <span className={'badge ' + (signed ? 'signed' : held ? 'held' : 'draft')}>
          {snapshot ? 'Signed' : signed ? 'Signed status only' : held ? 'Held in draft -- awaiting clinician contact' : 'Draft'}
        </span>
        <button
          className="full-report-toggle"
          data-testid="openpacs-full-report-btn"
          aria-expanded={sheetOpen}
          aria-controls="openpacs-full-report"
          disabled={!study}
          onClick={() => setSheetOpen((open) => !open)}
        >
          Full Report
        </button>
      </div>
      {ackInsert && (
        <button
          type="button"
          className={'ack-insert-badge' + (ackDocumented ? ' is-documented' : '')}
          data-testid="openpacs-ack-insert-badge"
          data-documented={ackDocumented ? 'true' : 'false'}
          disabled={busy || ackDocumented}
          title={receipt}
          onClick={() => run(() => insertIntoReport(viewer, ackInsert))}
        >
          {ackBadgeLabel}
        </button>
      )}
      {sheetOpen && study ? (
        <ReportSheet
          header={studyHeader(viewer, study, accession ?? '')}
          report={report}
          snapshot={snapshot}
          lines={lines}
          status={status}
          signed={signed}
          lateReceipt={Boolean(lateReceipt)}
        />
      ) : (
        <>
          {editableFields}
          <h3>Communication</h3>
          {lines.length ? (
            lines.map((line, i) => <VerifiedLine key={i} text={line} />)
          ) : (
            <p>{displayText(status) || 'Awaiting verified clinician acknowledgment.'}</p>
          )}
          {lines.length > 0 && status && <p>{displayText(status)}</p>}
          {(signed || report.addendum) && (
            <>
              <h3>Addendum</h3>
              <p>{report.addendum || 'No addendum.'}</p>
            </>
          )}
        </>
      )}
      {!signed && <SignedOrders orders={signedOrders} />}
      {summary && !forgotten && (
        <ZoopButton viewer={viewer} insert={summary} run={run} busy={busy} />
      )}
      {lateReceipt && (
        <div className="communication-summary">
          <VerifiedLine text={lateReceipt.text} />
          <ZoopButton viewer={viewer} insert={lateReceipt} run={run} busy={busy} />
        </div>
      )}
      {sheetOpen && study && (
        <details className="report-edit-fields">
          <summary>Edit Findings &amp; Impression</summary>
          {editableFields}
        </details>
      )}
      {viewer.measurements().map((m: any) => (
        <div key={m.id}>
          {m.label ?? m.tool} · {m.origin === 'agent_proposed' ? 'Proposed' : 'Accepted'}
          {m.origin === 'agent_proposed' && (
            <button disabled={busy} onClick={() => run(async () => viewer.acceptMeasurement(m.id))}>
              Accept measurement
            </button>
          )}
        </div>
      ))}
      {forgotten && (
        <div className="approval">
          <p>
            {clinicalText(forgotten.prompt)}
          </p>
          <div className="actions">
            {zoopInsert && <ZoopButton viewer={viewer} insert={zoopInsert} run={run} busy={busy} />}
            <button
              disabled={busy || held || (!thread && !opensThread)}
              onClick={() => run(() => sign(true))}
            >
              Sign anyway
            </button>
            <button disabled={busy} onClick={() => setPending(null)}>
              Cancel
            </button>
          </div>
        </div>
      )}
      <div className="actions">
        <button
          aria-pressed={held}
          disabled={busy || signed}
          onClick={() => {
            report.heldInDraft = !report.heldInDraft;
            // A hold withdraws any outstanding sign decision; releasing it needs a fresh one.
            if (report.heldInDraft) setPending(null);
            viewer.notify();
            rerender();
          }}
        >
          Hold in draft
        </button>
        <button
          className="primary"
          disabled={busy || signed || held || !study || (!thread && !opensThread)}
          onClick={() => run(() => sign(false))}
        >
          Sign report
        </button>
      </div>
      {held && !signed && <small>{HOLD_BLOCKS_SIGN}</small>}
      <button disabled={!study || busy} onClick={() => run(exportSr)}>
        Export DICOM SR
      </button>
      <p role="status">{displayText(report.exportStatus)}</p>
    </section>
  );
}

/** Inline report sheet in the conventional section order; it never covers the Report tab. */
function ReportSheet({
  header,
  report,
  snapshot,
  lines,
  status,
  signed,
  lateReceipt,
}: {
  header: ReturnType<typeof studyHeader>;
  report: ReportState;
  snapshot?: SignedSnapshot;
  lines: string[];
  status: string;
  signed: boolean;
  lateReceipt: boolean;
}) {
  const addendum = splitLines(report.addendum);
  const prose = snapshot ?? effectiveProse(report, header);
  const sections: [string, string][] = [
    ['EXAM', header.exam],
    ['INDICATION', header.indication],
    ['TECHNIQUE', header.technique],
    ['COMPARISON', header.comparison],
    ['FINDINGS', prose.findings],
    ['IMPRESSION', prose.impression],
  ];
  return (
    <article id="openpacs-full-report" className="report-sheet" aria-label="Full radiology report">
      {sections.map(([title, text]) => (
        <section key={title}>
          <h4>{title}</h4>
          <p>{text}</p>
        </section>
      ))}
      <section
        className={
          'report-sheet-communication' + (lines.length || addendum.length ? ' is-documented' : '')
        }
      >
        <h4>COMMUNICATION</h4>
        {lines.length ? (
          lines.map((line, i) => <VerifiedLine key={i} text={line} />)
        ) : (
          <p className="muted">
            {displayText(status) || 'Pending verified clinician acknowledgment.'}
          </p>
        )}
        {lines.length > 0 && status && <p>{displayText(status)}</p>}
        {(signed || addendum.length > 0) && (
          <>
            <h4>ADDENDUM</h4>
            {addendum.length ? (
              <p>
                {addendum.map((line, i) => {
                  const parts = splitVerification(line);
                  return (
                    <Fragment key={i}>
                      {i > 0 && '\n'}
                      {parts ? (
                        <>
                          {parts.main}
                          {' '}
                          <span className="report-verify-hash" style={{ display: 'block' }}>
                            {parts.suffix}
                          </span>
                        </>
                      ) : (
                        line
                      )}
                    </Fragment>
                  );
                })}
              </p>
            ) : (
              <p className="muted">
                {lateReceipt
                  ? 'Verified communication arrived after signing. Add it to the addendum below.'
                  : 'No addendum.'}
              </p>
            )}
          </>
        )}
      </section>
      <small>{!signed ? 'Preliminary report, not signed.' : snapshot
        ? snapshot.note
        : 'Signing was recorded for this thread. The signature does not verify this local text.'}</small>
    </article>
  );
}
