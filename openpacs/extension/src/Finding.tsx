import { useEffect, useRef, useState } from 'react';
import QRCode from 'qrcode';
import { api, demoRadiologist, resolvePatientBaseUrl } from './api';
import { currentStudy } from './hanging';
import { envelope, Viewer } from './viewerCommands';

type CaseConfig = {
  scenario: string;
  patient: string;
  category: 1 | 2 | 3;
  summary: string;
  letter: string;
  /** Synthetic date of birth for patient check-in; omitted on clinical-only cases (B, C, D). */
  dob?: string;
};
export const cases: Record<string, CaseConfig> = {
  'SYN-ACC-A001': {
    scenario: 'hero.dvt-pe',
    patient: 'SYN-MRN-000001',
    category: 2,
    summary: 'Acute right popliteal vein DVT',
    letter: 'a',
    dob: '1958-03-14',
  },
  'SYN-ACC-A002': {
    scenario: 'hero.dvt-pe',
    patient: 'SYN-MRN-000001',
    category: 1,
    summary: '',
    letter: 'a',
  },
  'SYN-ACC-B001': {
    scenario: 'critical.two-party',
    patient: 'SYN-MRN-000002',
    category: 1,
    summary: 'Acute bilateral central pulmonary embolism; RV risk stratification advised',
    letter: 'b',
  },
  'SYN-ACC-C001': {
    patient: 'SYN-MRN-000003',
    scenario: 'followup.incidental',
    category: 3,
    summary: 'Indeterminate right adrenal nodule requiring follow-up',
    letter: 'c',
  },
  'SYN-ACC-D002': {
    patient: 'SYN-MRN-000004',
    scenario: 'followup.incidental',
    category: 2,
    summary: 'Arterial-phase hyperenhancing hepatic observation on multiphasic liver MRI',
    letter: 'd',
  },
};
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
    const enroll = Boolean(config.dob);
    if (!attempt.current) {
      const image = keyImage ?? (await capture());
      const id = crypto.randomUUID(),
        party = 'patient-' + id;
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
      if (enroll) members.push(['patient', 'human', party]);
      attempt.current = {
        id,
        party,
        request: {
          thread_id: id,
          accession,
          scenario_id: config.scenario,
          patient_ref: 'Patient/syn-patient-case' + config.letter,
          category,
          discloses_result: false,
          participants: members.map(([role, actor_type, participant_id]) => ({
            role,
            actor_type,
            participant_id,
          })),
        },
        body: {
          study_instance_uid: study,
          accession,
          category,
          summary: summary.trim(),
          key_image: image,
        },
        actionId: crypto.randomUUID(),
        created: false,
        posted: false,
      };
      viewer.dispatches.set(study, attempt.current);
      setLocked(true);
    }
    const a = attempt.current;
    if (!a.created) {
      // Recover the specific client-assigned thread after an interrupted response.
      if (a.tried) {
        const { threads } = await api('/v1/threads?accession=' + encodeURIComponent(accession));
        a.created = threads.some((t) => t.thread_id === a.id);
      }
      if (!a.created) {
        a.tried = true;
        await api('/v1/threads', a.request);
        a.created = true;
      }
    }
    if (!a.posted) {
      await api('/v1/human/actions', {
        thread_id: a.id,
        action: 'post',
        type: 'finding',
        body: a.body,
        visibility: { scope: 'clinical_only' },
        idempotency_key: a.actionId,
      });
      a.posted = true;
      if (stillActive()) {
        onThread(a.id);
        setNote('Finding sent.');
      }
    }
    if (enroll) {
      a.enrollment ??= await api('/v1/enrollments', {
        thread_id: a.id,
        party_id: a.party,
        dob: config.dob,
      });
      const publicBase = await resolvePatientBaseUrl();
      if (!a.enrollment.token && !a.enrollment.url && !a.enrollment.patient_url)
        throw Error('Patient check-in link unavailable.');
      const url = new URL(
        a.enrollment.patient_url ??
          a.enrollment.url ??
          '/l/' + encodeURIComponent(a.enrollment.token),
        publicBase
      );
      if (!/^https?:$/.test(url.protocol) || !/^\/l\/[\w-]+$/.test(url.pathname))
        throw Error('Invalid check-in link.');
      const svg = await QRCode.toString(url.href, { type: 'svg', margin: 4, width: 176 });
      a.link = url.href;
      a.qr = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
      if (stillActive()) {
        setLink(a.link);
        setQr(a.qr);
      }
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
