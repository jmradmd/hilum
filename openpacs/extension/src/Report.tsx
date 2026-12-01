import { useEffect, useState } from 'react';
import {
  communicationDetail,
  verifiedCommunicationTimeline,
  verifiedReportSigned,
} from './jcsVerify';
import { api, HttpError, serializeMeasurements } from './api';
import { envelope, type Viewer } from './viewerCommands';

export type ReportState = {
  findings: string;
  impression: string;
  communication: string;
  communicationEntries?: string[];
  signed?: boolean;
  heldInDraft?: boolean;
  addendum?: string;
  signKey?: string;
  study?: string;
  threadId?: string;
};
export type InsertParams = {
  section: 'findings' | 'impression' | 'communication';
  text: string;
  source_refs: string[];
  human_ack_ref?: string;
};
const SECTIONS = ['findings', 'impression', 'communication'];
const SIGNED_NOTE = 'Radiology report signed by Dr. Chen, MD';
const CHECK_UNAVAILABLE =
  'Documentation check unavailable. Confirm the communication section before signing.';

/** The viewer owns one report object; confirmed entries and sign state live on it across polls. */
export function reportState(viewer: Viewer): ReportState {
  const report = viewer.report as unknown as ReportState;
  // Versioning metadata stays non-enumerable so serialised report payloads keep their shape.
  for (const [key, value] of Object.entries({
    communicationEntries: [] as string[],
    signed: false,
    heldInDraft: false,
    addendum: '',
    signKey: undefined,
    study: undefined,
    threadId: undefined,
  }))
    if (!(key in report))
      Object.defineProperty(report, key, { value, writable: true, configurable: true });
  return report;
}
function resetCommunication(report: ReportState) {
  report.communication = '';
  report.communicationEntries = [];
  report.signed = false;
  report.heldInDraft = false;
  report.addendum = '';
  report.signKey = undefined;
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

/** Verified communication summary for the active thread; polls while the caller is visible. */
export function useCommunicationSummary(thread: string, active: boolean) {
  const [summary, setSummary] = useState<InsertParams | null>(null);
  useEffect(() => {
    setSummary(null);
    if (!thread || !active) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      try {
        const localVerified = await verifiedCommunicationTimeline(thread, c.signal);
        if (c.signal.aborted) return;
        if (localVerified?.text) {
          const next: InsertParams = {
            section: 'communication',
            text: localVerified.text,
            source_refs: strings(localVerified.refs),
          };
          setSummary((old) => (old?.text === next.text ? old : next));
        } else {
          const r = await api(
            '/r/v1/threads/' + encodeURIComponent(thread) + '/communication-summary',
            undefined,
            c.signal
          );
          if (c.signal.aborted) return;
          const next = toInsert(r);
          setSummary((old) =>
            old?.text === next?.text && old?.human_ack_ref === next?.human_ack_ref ? old : next
          );
        }
      } catch (e) {
        if (c.signal.aborted) return;
        setSummary(null);
        // No summary service for this deployment; stop asking.
        if (e instanceof HttpError && [404, 405].includes(e.status)) return;
      }
      timer = setTimeout(read, 10000);
    };
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
    };
  }, [thread, active]);
  return summary;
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
      {done ? 'In report' : 'Zoop into Report'}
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

export function Report({ viewer, thread, study, accession, run, busy, visible }) {
  const report = reportState(viewer);
  const [receipt, setReceipt] = useState(''),
    [ackId, setAckId] = useState(''),
    [status, setStatus] = useState(''),
    [exported, setExported] = useState(''),
    [forgotten, setForgotten] = useState<Forgotten | null>(null);
  const summary = useCommunicationSummary(thread, visible);
  useEffect(() => {
    // Confirmed entries belong to one study and finding; only a real switch clears them.
    if (
      (study && report.study && report.study !== study) ||
      (thread && report.threadId && report.threadId !== thread)
    )
      resetCommunication(report);
    if (study) report.study = study;
    if (thread) report.threadId = thread;
    setReceipt('');
    setAckId('');
    setStatus('');
    setForgotten(null);
    if (!visible || !thread) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      if (!report.signed) {
        // Sign state lives in the viewer; a remounted pane recovers it from the signed thread.
        const signedOnThread = await verifiedReportSigned(thread, c.signal).catch(() => false);
        if (signedOnThread && !c.signal.aborted && report.threadId === thread && !report.signed) {
          report.signed = true;
          report.heldInDraft = false;
          viewer.notify();
        }
      }
      try {
        const verified = await communicationDetail(thread, undefined, c.signal);
        if (!c.signal.aborted) {
          if (verified.sentence && !report.signed) {
            // Keep confirmed inserts; the verified receipt is merged in, never written over them.
            const merged = [...report.communicationEntries!];
            if (!merged.includes(verified.sentence)) merged.push(verified.sentence);
            report.communication = merged.join('\n');
          }
          setReceipt(verified.sentence);
          setAckId(verified.ackId);
          setStatus('');
        }
      } catch {
        if (!c.signal.aborted) {
          setReceipt('');
          setAckId('');
          setStatus('Acknowledgment could not be verified.');
        }
      }
      if (!c.signal.aborted) timer = setTimeout(read, 2500);
    };
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
    };
  }, [thread, study, visible, viewer]);

  const signed = Boolean(report.signed),
    held = Boolean(report.heldInDraft);
  const lines = [...report.communicationEntries!];
  if (receipt && !lines.includes(receipt)) lines.push(receipt);
  const zoopInsert = forgotten?.insert ?? summary;

  const stageEmbed =
    typeof location !== 'undefined' && new URLSearchParams(location.search).get('embed') === '1';

  async function sign(force: boolean) {
    if (report.signed) return;
    if (stageEmbed && !thread) throw Error('Communication thread is still loading.');
    const documented = lines.length > 0 || Boolean(report.communication);
    if (thread && !force && !documented) {
      let check: Forgotten | null;
      try {
        check = await forgottenDocCheck(thread);
      } catch {
        check = { prompt: CHECK_UNAVAILABLE, insert: null };
      }
      if (check) {
        setForgotten(check);
        return false;
      }
    }
    if (thread) {
      report.signKey ??= crypto.randomUUID();
      await api('/v1/human/actions', {
        thread_id: thread,
        action: 'post',
        type: 'status',
        visibility: { scope: 'clinical_only' },
        idempotency_key: report.signKey,
        body: { code: 'report_signed', note: SIGNED_NOTE },
      });
    }
    report.signed = true;
    report.heldInDraft = false;
    setForgotten(null);
    viewer.notify();
  }

  return (
    <section>
      <h2>{signed ? 'Signed report' : 'Preliminary'}</h2>
      <div className="report-state">
        <span className={'badge ' + (signed ? 'signed' : held ? 'held' : 'draft')}>
          {signed ? 'Signed' : held ? 'Held in draft -- awaiting clinician contact' : 'Draft'}
        </span>
      </div>
      {['Findings', 'Impression'].map((title) => (
        <label key={title}>
          {title}
          <textarea
            rows={3}
            readOnly={signed}
            value={viewer.report[title.toLowerCase()]}
            onChange={(e) => {
              if (report.signed) return;
              viewer.report[title.toLowerCase()] = e.target.value;
              viewer.notify();
            }}
          />
        </label>
      ))}
      <h3>Communication</h3>
      {lines.length ? (
        lines.map((line, i) => <p key={i}>{line}</p>)
      ) : (
        <p>{status || 'Awaiting verified clinician acknowledgment.'}</p>
      )}
      {lines.length > 0 && status && <p>{status}</p>}
      {summary && !forgotten && (
        <ZoopButton viewer={viewer} insert={summary} run={run} busy={busy} />
      )}
      {(signed || report.addendum) && (
        <>
          <h3>Addendum</h3>
          <p>{report.addendum || 'No addendum.'}</p>
        </>
      )}
      {viewer.measurements().map((m) => (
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
          <p>{forgotten.prompt}</p>
          <div className="actions">
            {zoopInsert && <ZoopButton viewer={viewer} insert={zoopInsert} run={run} busy={busy} />}
            <button disabled={busy} onClick={() => run(() => sign(true))}>
              Sign anyway
            </button>
            <button disabled={busy} onClick={() => setForgotten(null)}>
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
            viewer.notify();
          }}
        >
          Hold in draft
        </button>
        <button
          className="primary"
          disabled={busy || signed || held || !study || (stageEmbed && !thread)}
          onClick={() => run(() => sign(false))}
        >
          Sign report
        </button>
      </div>
      {held && !signed && <small>Release the draft hold to sign.</small>}
      <button
        disabled={!study || busy}
        onClick={() =>
          run(async () => {
            const verified = thread ? await communicationDetail(thread) : { sentence: '', ackId: '' };
            const r = await api('/r/v1/reports/' + encodeURIComponent(study) + '/export', {
              findings: viewer.report.findings,
              impression: viewer.report.impression,
              measurements: serializeMeasurements(viewer.measurements()),
              ...(accession ? { accession } : {}),
              ...(thread ? { thread_id: thread } : {}),
              ...(verified.ackId || ackId ? { ack_id: verified.ackId || ackId } : {}),
              include_dicom_sr: true,
            });
            const sop = r.sop_instance_uid ?? r.dicom_sr?.SOPInstanceUID;
            setExported(sop ? 'Exported · ' + sop : 'Exported preliminary DICOM SR.');
          })
        }
      >
        Export DICOM SR
      </button>
      <p role="status">{exported}</p>
    </section>
  );
}
