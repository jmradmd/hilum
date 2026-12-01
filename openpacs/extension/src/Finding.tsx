import { useEffect, useRef, useState } from 'react';
import { api } from './api';
import { currentStudy } from './hanging';
import {
  ORDERING_PROVIDER_NAME,
  cases,
  enrollPatient,
  ensureThread,
  episodeRetryKey,
  newDispatch,
  postFinding,
  type DispatchAttempt,
  type DispatchProposal,
} from './readingSessions';
import { envelope, Viewer } from './viewerCommands';

export { ORDERING_PROVIDER_NAME, cases, type DispatchProposal };

export function Finding({
  viewer,
  accession,
  study,
  patient,
  run,
  busy,
  thread,
  onThread,
}: {
  viewer: Viewer;
  accession: string;
  study: string;
  patient: string;
  run: any;
  busy: boolean;
  thread: string;
  onThread: (id: string) => void;
}) {
  const config = cases[accession];
  const attempt = useRef(viewer.dispatches.get(study));
  const mounted = useRef(true);
  const liveStudy = useRef(study);
  liveStudy.current = study;
  useEffect(
    () => () => {
      mounted.current = false;
    },
    []
  );
  const stillActive = () => {
    if (!mounted.current || liveStudy.current !== study) return false;
    try {
      return currentStudy(viewer.imaging) === study;
    } catch {
      return false;
    }
  };
  const [summary, setSummary] = useState(attempt.current?.body.summary ?? config?.summary ?? ''),
    [category, setCategory] = useState(attempt.current?.body.category ?? config?.category ?? 2);
  const [keyImage, setImage] = useState<any>(attempt.current?.body.key_image),
    [readback, setReadback] = useState('');
  const [link, setLink] = useState(attempt.current?.link ?? ''),
    [qr, setQr] = useState(attempt.current?.qr ?? ''),
    [sent, setSent] = useState(Boolean(attempt.current?.done));
  const [locked, setLocked] = useState(Boolean(attempt.current)),
    [note, setNote] = useState(attempt.current?.posted ? 'Finding sent.' : '');

  async function capture() {
    const r = await viewer.execute(envelope('openpacs.captureKeyImage'));
    if (!r.ok) throw Error(r.error.message);
    if (viewer.imaging.pane().studyInstanceUID !== study)
      throw Error('Select an image from the current study.');
    return r.result.key_image;
  }
  async function send() {
    if (!config || !summary.trim()) return;
    if (patient !== config.patient)
      throw Error('The selected patient does not match this synthetic finding.');
    if (!attempt.current) {
      const image = keyImage ?? (await capture());
      const threadId = crypto.randomUUID();
      attempt.current = newDispatch({
        config,
        accession,
        threadId,
        party: config.dob ? 'patient-' + threadId : '',
        body: {
          study_instance_uid: study,
          accession,
          category,
          summary: summary.trim(),
          key_image: image,
        },
        actionId: crypto.randomUUID(),
      });
      viewer.dispatches.set(study, attempt.current);
      setLocked(true);
    }
    const a = attempt.current;
    await ensureThread(a);
    if (!a.posted) {
      await postFinding(a);
      if (stillActive()) {
        onThread(a.id);
        setNote('Finding sent.');
      }
    }
    await enrollPatient(a);
    if (a.link && stillActive()) {
      setLink(a.link);
      setQr(a.qr ?? '');
    }
    a.done = true;
    if (stillActive()) setSent(true);
  }
  function logReadback() {
    const text = readback.trim();
    if (!text || !thread) return;
    void run(async () => {
      await api('/v1/human/actions', {
        thread_id: thread,
        action: 'post',
        type: 'status',
        visibility: { scope: 'clinical_only' },
        idempotency_key: crypto.randomUUID(),
        body: { code: 'result_communicated', note: 'rad_noted: ' + text },
      });
      setReadback('');
      setNote('Phone readback recorded.');
    });
  }
  return (
    <section>
      <h2>Send finding</h2>
      <button
        disabled={busy || locked || !study}
        onClick={() =>
          run(async () => {
            const r = await api('/r/v1/findings/draft', { study_instance_uid: study, accession });
            const draft = r.draft ?? r;
            if (!draft.summary) throw Error('No draft returned.');
            setSummary(draft.summary);
            if ([1, 2, 3].includes(draft.category)) setCategory(draft.category);
          })
        }
      >
        Draft from study
      </button>
      <label>
        Finding summary
        <textarea
          rows={3}
          value={summary}
          disabled={locked}
          onChange={(e) => setSummary(e.target.value)}
        />
      </label>
      <label>
        ACR category
        <select
          disabled={locked}
          value={category}
          onChange={(e) => setCategory(Number(e.target.value))}
        >
          {[1, 2, 3].map((n) => (
            <option key={n} value={n}>
              Category {n}
            </option>
          ))}
        </select>
      </label>
      <div className="actions">
        <button
          disabled={busy || locked}
          onClick={() => run(async () => setImage(await capture()))}
        >
          {keyImage ? 'Replace key image' : 'Capture key image'}
        </button>
        <button
          className="primary"
          disabled={busy || sent || !config || config.patient !== patient || !summary.trim()}
          onClick={() => run(send)}
        >
          {locked && !sent ? 'Resume send' : 'Send'}
        </button>
      </div>
      {keyImage && (
        <small>
          Key image selected{Number.isFinite(Number(keyImage.frame)) ? ' · frame ' + keyImage.frame : ''}
        </small>
      )}
      <p role="status">{note}</p>
      {link && (
        <a href={link} target="_blank" rel="noreferrer">
          {qr && <img src={qr} alt="Check-in QR code" />}Patient check-in link
        </a>
      )}
      {thread && (
        <details>
          <summary>Phone readback</summary>
          <label>
            Readback note
            <textarea
              rows={2}
              value={readback}
              onChange={(e) => setReadback(e.target.value)}
              onKeyDown={(e) => {
                if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229)
                  return;
                e.preventDefault();
                if (!busy && readback.trim()) logReadback();
              }}
            />
          </label>
          <button disabled={busy || !readback.trim()} onClick={logReadback}>
            Log phone readback
          </button>
        </details>
      )}
    </section>
  );
}

async function paneKeyImage(viewer: Viewer, study: string) {
  // Key image is optional on the finding; capture only when the active pane shows this study.
  if (viewer.imaging.pane().studyInstanceUID !== study) return undefined;
  const r = await viewer.execute(envelope('openpacs.captureKeyImage'));
  if (!r.ok) throw Error(r.error.message);
  return r.result.key_image;
}

export function FindingDispatchConfirm({
  viewer,
  proposal,
  study,
  accession,
  patient,
  thread,
  run,
  busy,
  isCurrent,
  onDispatched,
  onCancel,
}: {
  viewer: Viewer;
  proposal: DispatchProposal;
  study: string;
  accession: string;
  patient: string;
  thread: string;
  run: (operation: () => Promise<any>) => Promise<boolean>;
  busy: boolean;
  /** True while the proposal's study and episode still own the cockpit. */
  isCurrent: () => boolean;
  onDispatched: (threadId: string, patientEnrolled: boolean) => void;
  onCancel: () => void;
}) {
  const config = cases[accession];
  const [text, setText] = useState(proposal.text),
    [notify, setNotify] = useState(proposal.notifyPatient),
    [attemptKey, setAttemptKey] = useState('');
  // A patient party can join only a thread this card creates.
  const canEnroll = Boolean(config?.dob) && !thread;
  const enroll = notify && canEnroll;
  const category = proposal.category;
  const action =
    (thread
      ? 'Post Cat ' + category + ' finding to the open thread and notify '
      : 'Create Cat ' + category + ' clinical coordination thread and notify ') +
    ORDERING_PROVIDER_NAME +
    (enroll ? ' + send patient symptom check-in' : '');
  const locked = Boolean(attemptKey);

  async function confirm() {
    if (!config || patient !== config.patient)
      throw Error('The selected patient does not match this synthetic finding.');
    const finding = text.trim();
    if (!finding || !isCurrent()) return false;
    const key =
      attemptKey ||
      (await episodeRetryKey({
        study_uid: study,
        accession,
        episode_id: proposal.episodeId,
        audience: enroll ? 'provider+patient' : 'provider',
        finding,
      }));
    const slot = 'episode:' + key;
    let a: DispatchAttempt | undefined = viewer.dispatches.get(slot);
    if (!a) {
      const image = await paneKeyImage(viewer, study);
      if (!isCurrent()) return false;
      const partyPrefix = 'patient-' + config.name.split(' ')[0].toLowerCase() + '-';
      a = newDispatch({
        config,
        accession,
        threadId: thread || undefined,
        party: enroll ? partyPrefix + proposal.episodeId.slice(0, 8) : '',
        partyPrefix,
        body: {
          study_instance_uid: study,
          accession,
          category,
          summary: finding,
          ...(image ? { key_image: image } : {}),
        },
        actionId: key,
      });
      // An already bound thread is reused, never re-created.
      if (thread) a.created = true;
      viewer.dispatches.set(slot, a);
      setAttemptKey(key);
    }
    await ensureThread(a);
    await postFinding(a);
    await enrollPatient(a);
    a.done = true;
    if (isCurrent()) onDispatched(a.id, Boolean(a.party && a.enrollment));
  }

  return (
    <section
      className="dispatch-confirm"
      data-testid="finding-dispatch-confirm"
      aria-label="Confirm finding notification"
    >
      <h3>Confirm finding notification</h3>
      <dl>
        <dt>Finding</dt>
        <dd>
          <textarea
            aria-label="Finding"
            rows={2}
            value={text}
            disabled={locked}
            onChange={(e) => setText(e.target.value)}
          />
        </dd>
        <dt>Patient</dt>
        <dd>
          {(config?.name ?? 'Unknown patient') + ' · ' + accession}
        </dd>
        <dt>Recipient(s)</dt>
        <dd>{enroll ? 'Ordering Provider + Patient Check-In' : 'Ordering Provider'}</dd>
        <dt>Exact action</dt>
        <dd>{action}</dd>
      </dl>
      {canEnroll && (
        <label className="check">
          <input
            type="checkbox"
            checked={notify}
            disabled={locked}
            onChange={(e) => setNotify(e.target.checked)}
          />
          Include Patient Check-In
        </label>
      )}
      {proposal.notifyPatient && !canEnroll && (
        <small>Patient check-in is not available for this case.</small>
      )}
      <div className="actions">
        <button
          className="primary"
          data-testid="confirm-finding-dispatch"
          disabled={busy || !text.trim() || !config || config.patient !== patient}
          onClick={() => run(confirm)}
        >
          Confirm & Notify
        </button>
        <button data-testid="cancel-finding-dispatch" disabled={busy} onClick={onCancel}>
          Cancel
        </button>
      </div>
    </section>
  );
}
