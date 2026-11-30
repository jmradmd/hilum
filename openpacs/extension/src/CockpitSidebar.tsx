import { useCallback, useEffect, useReducer, useRef, useState } from 'react';
import {
  SYNTHETIC_BADGE,
  REGULATORY_NOTICE,
  REPLAY_BADGE,
  CHAOS_OFFLINE_BADGE,
  formatRecordMatch,
} from '../../apps/shared/clinical-strings';
import { api, HttpError, refreshAfterChange, subscribeStatus, type Status } from './api';
import { envelope, Viewer } from './viewerCommands';
import { currentStudy, presetProtocol } from './hanging';
import { field, presets } from './imaging';
import { AgentActivity } from './AgentActivity';
import { Composer } from './Composer';
import { Finding, cases } from './Finding';
import { Report } from './Report';

const chips = ['Liver MRI + prior linked', 'CTA PE 1x2', 'Liver window', 'Lung window'];
function localCommand(text: string) {
  const words = text
    .trim()
    .toLowerCase()
    .replace(/[.,!?]/g, '')
    .replace(/\s+/g, ' ');
  const preset =
    /^(?:apply |set |use |show )?(?:the )?(liver|lung|bone|soft tissue|pe|abdomen|mediastinum|angio|brain|stroke|subdural|default) window(?: preset)?$/.exec(
      words
    );
  if (preset) return envelope('setWindowPreset', { preset: preset[1].replace(' ', '_') });
  const linked = /\blinked\b/.test(words) && !/\b(?:not linked|unlinked)\b/.test(words);
  let hp = '';
  if (
    /^(?:hang |compare |show )?(?:the )?liver (?:mri|mr)(?: multiphasic)? (?:with |and |\+ )?(?:the )?prior(?: linked)?$/.test(
      words
    )
  )
    hp = 'liver-mri-multiphasic-prior';
  if (/^(?:hang |show )?cta pe(?: 1x2)?$/.test(words)) hp = 'cta-pe';
  if (/^(?:hang |compare )?abdomen ct (?:with |\+ )?prior(?: linked)?$/.test(words))
    hp = 'abdomen-ct-prior';
  if (hp)
    return envelope('openpacs.applyHangingProtocol', { protocol: presetProtocol(hp, linked) });
  const layout = /^(?:set )?layout ([1-4])\s*(?:x|by)\s*([1-4])$/.exec(words);
  if (layout) return envelope('setLayout', { rows: Number(layout[1]), columns: Number(layout[2]) });
  throw Error('Command unavailable offline. Choose a viewer shortcut.');
}
export function CockpitSidebar({ viewer }: { viewer: Viewer }) {
  const [tab, setTab] = useState('Assistant'),
    [, update] = useReducer((n) => n + 1, 0);
  const [status, setStatus] = useState<Status>({
    replay: false,
    offline: false,
    model: '',
    provider: '',
    models: [],
  });
  const [error, setError] = useState(''),
    [busy, setBusy] = useState(false),
    inFlight = useRef(false);
  const [answer, setAnswer] = useState<any>(null),
    [thread, setThread] = useState('');
  const im = viewer.imaging;
  const [identity, setIdentity] = useState({ study: '', accession: '', modality: '', patient: '' });
  const { study, accession, modality, patient } = identity;
  const onError = useCallback(
    (e) => setError(e instanceof Error ? e.message : 'Request unavailable.'),
    []
  );
  const bindThread = useCallback(
    (id: string) => {
      viewer.threadId = id;
      setThread(id);
    },
    [viewer]
  );
  useEffect(() => {
    viewer.addEventListener('change', update);
    const check = () => {
      const uid = currentStudy(im),
        ds = im.displays.find((d) => field(d, 'StudyInstanceUID') === uid);
      const next = {
        study: uid ?? '',
        accession: field(ds, 'AccessionNumber') ?? '',
        patient: field(ds, 'PatientID') ?? '',
        modality: field(ds, 'Modality') ?? '',
      };
      setIdentity((old) =>
        old.study === next.study &&
        old.accession === next.accession &&
        old.modality === next.modality &&
        old.patient === next.patient
          ? old
          : next
      );
    };
    check();
    const timer = setInterval(check, 700);
    const unsub = subscribeStatus(setStatus);
    return () => {
      unsub();
      clearInterval(timer);
      viewer.removeEventListener('change', update);
    };
  }, [viewer, im]);
  useEffect(() => {
    const controller = new AbortController();
    bindThread('');
    setAnswer(null);
    setError('');
    const subject = cases[accession];
    if (subject && patient === subject.patient) {
      const requested = new URLSearchParams(location.search).get('thread_id');
      api('/v1/threads?accession=' + encodeURIComponent(accession), undefined, controller.signal)
        .then(({ threads }) => {
          if (controller.signal.aborted || viewer.threadId) return;
          const matching = threads
            .filter(
              (t) =>
                t.accession === accession &&
                t.patient_ref === 'Patient/syn-patient-case' + subject.letter &&
                (!requested || t.thread_id === requested)
            )
            .sort((a, b) =>
              String(b.updated_at ?? b.created_at).localeCompare(String(a.updated_at ?? a.created_at))
            );
          if (matching.length) bindThread(matching[0].thread_id);
        })
        .catch((e) => {
          if (!controller.signal.aborted) onError(e);
        });
    }
    return () => controller.abort();
  }, [accession, patient, bindThread, viewer, onError]);
  async function run(operation: () => Promise<any>) {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError('');
    try {
      await operation();
    } catch (e) {
      onError(e);
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  async function execute(request) {
    const r = await viewer.execute(request);
    if (!r.ok) throw Error(r.error.code + ' · ' + r.error.message);
    return r.result;
  }
  async function submit(raw: string) {
    await run(async () => {
      const text = raw.trim();
      if (!text) return;
      const isCommand =
        chips.includes(text) ||
        /^(?:hang|compare|set|jump|open|select|apply|show|layout|cta|abdomen ct|liver mr)\b/i.test(
          text
        ) ||
        Object.keys({ ...presets, default: [] }).some((k) =>
          text.toLowerCase().startsWith(k.replace('_', ' ') + ' window')
        );
      if (isCommand) {
        let request;
        try {
          const r = await api('/r/v1/hanging/interpret', {
            text,
            ...(accession ? { accession } : {}),
            ...(modality ? { current_modality: modality } : {}),
            ...(viewer.receipt?.id ? { last_command_id: viewer.receipt.id } : {}),
          });
          if (r.ok === false || r.error) {
            const err = r.error ?? { code: 'INVALID_PARAMS', message: 'Command declined.' };
            throw Error(err.code + ' · ' + err.message);
          }
          request = r.envelope ?? r;
          if (!request.protocol && request.command)
            request = envelope(request.command, request.params);
        } catch (e) {
          if (
            !(
              e instanceof TypeError ||
              (e instanceof HttpError && [404, 502, 503, 504].includes(e.status)) ||
              (e instanceof DOMException && e.name === 'TimeoutError')
            )
          )
            throw e;
          request = localCommand(text);
        }
        if (
          ![
            'setWindowPreset',
            'setLayout',
            'selectSeries',
            'jumpToSlice',
            'jumpToWorldPoint',
            'openStudy',
            'openpacs.applyHangingProtocol',
            'openpacs.loadComparison',
          ].includes(request.command)
        )
          throw Error('Unsupported display command.');
        await execute(request);
      } else {
        const r = await api('/r/v1/chart-qa', {
          question: text,
          accession,
          study_instance_uid: study,
          ...(thread ? { thread_id: thread } : {}),
        });
        if (typeof r.answer !== 'string' || !r.answer.trim())
          throw Error('No chart answer returned.');
        const matches = (r.record_matches ?? (r.record_match ? [r.record_match] : [])).map((m) =>
          m.template_key ? formatRecordMatch(m.template_key, m.slots) : m.text
        );
        setAnswer({ ...r, formattedMatches: matches });
      }
    });
  }
  const headerHasNotices =
    typeof document !== 'undefined' &&
    Boolean(document.querySelector('[data-openpacs-header-notices]'));
  const selectedKey = status.provider && status.model ? status.provider + '/' + status.model : '';
  return (
    <aside data-testid="openpacs-sidebar" data-theme="pacs" aria-label="OpenPACS cockpit">
      <header>
        {!headerHasNotices && (
          <>
            <div className="badges">
              <span className="badge synthetic">{SYNTHETIC_BADGE}</span>
              {status.replay && <span className="badge replay">{REPLAY_BADGE}</span>}
            </div>
            <small>{REGULATORY_NOTICE}</small>
          </>
        )}
        <div className="model-state">
          <span className="hilum-protocol-pill">Powered by Hilum Protocol</span>{' '}
          {status.offline
            ? CHAOS_OFFLINE_BADGE
            : status.model
              ? 'AI draft · ' + status.model
              : 'Model unavailable'}
        </div>
        <div className="actions">
          <label>
            Model
            <select
              value={selectedKey}
              disabled={busy || !status.models.length}
              onChange={(e) => {
                const chosen = status.models.find((o) => o.key === e.target.value);
                if (!chosen) return;
                void run(async () => {
                  await api('/r/v1/models/select', {
                    provider: chosen.provider,
                    model: chosen.model,
                  });
                  await refreshAfterChange({ provider: chosen.provider, model: chosen.model });
                });
              }}
            >
              {!status.models.length && <option value="">Unavailable</option>}
              {status.models.map((m) => (
                <option key={m.key} value={m.key}>
                  {m.provider} · {m.model}
                </option>
              ))}
            </select>
          </label>
          <button
            aria-pressed={status.offline}
            disabled={busy}
            onClick={() =>
              run(async () => {
                const desired = !status.offline;
                const r = await api('/r/v1/demo/llm-chaos', { offline: desired });
                await refreshAfterChange({ offline: r.offline ?? r.llm_chaos_offline ?? desired });
              })
            }
          >
            Chaos {status.offline ? 'on' : 'off'}
          </button>
        </div>
      </header>
      <nav role="tablist" aria-label="Workspace">
        {['Assistant', 'Report', 'Send finding'].map((t, i) => (
          <button
            role="tab"
            id={'cockpit-tab-' + i}
            aria-controls={'cockpit-page-' + i}
            aria-selected={tab === t}
            key={t}
            onClick={() => setTab(t)}
          >
            {t}
          </button>
        ))}
      </nav>
      {(error || viewer.restoreError) && <p role="alert">{error || viewer.restoreError}</p>}
      {viewer.approval && (
        <section className="approval">
          <h3>
            {viewer.approval.command === 'saveHangingProtocol'
              ? 'Save hanging protocol?'
              : 'Insert into report?'}
          </h3>
          <p>{viewer.approval.params.name ?? viewer.approval.params.section}</p>
          <p>{viewer.approval.params.text}</p>
          <button onClick={() => viewer.approval?.resolve(true)}>
            {viewer.approval.command === 'saveHangingProtocol' ? 'Save' : 'Insert'}
          </button>
          <button onClick={() => viewer.approval?.resolve(false)}>Cancel</button>
        </section>
      )}
      <div
        role="tabpanel"
        aria-labelledby="cockpit-tab-0"
        id="cockpit-page-0"
        hidden={tab !== 'Assistant'}
      >
        <h2>Viewer shortcuts</h2>
        <div className="chips">
          {chips.map((chip) => (
            <button disabled={busy} key={chip} onClick={() => submit(chip)}>
              {chip}
            </button>
          ))}
        </div>
        {viewer.receipt && (
          <div className="receipt" role="status">
            ✓ {viewer.receipt.action} ·{' '}
            <button
              disabled={busy}
              onClick={() =>
                run(() => execute(envelope('openpacs.undo', { command_id: viewer.receipt!.id })))
              }
            >
              Undo
            </button>
          </div>
        )}
        {answer && (
          <article>
            <h3>Chart answer</h3>
            <p>{answer.answer}</p>
            <details>
              <summary>Record match</summary>
              {answer.formattedMatches.map((text, i) => (
                <p key={i}>{text}</p>
              ))}
              {answer.cited_refs?.map((ref, i) => (
                <small key={i}>{String(ref).split('/').pop()}</small>
              ))}
            </details>
          </article>
        )}
        <AgentActivity threadId={thread} />
        {tab === 'Assistant' && <Composer submit={submit} busy={busy} onError={onError} />}
      </div>
      <div
        role="tabpanel"
        aria-labelledby="cockpit-tab-1"
        id="cockpit-page-1"
        hidden={tab !== 'Report'}
      >
        <Report
          viewer={viewer}
          visible={tab === 'Report'}
          thread={thread}
          study={study}
          accession={accession}
          run={run}
          busy={busy}
        />
      </div>
      <div
        role="tabpanel"
        aria-labelledby="cockpit-tab-2"
        id="cockpit-page-2"
        hidden={tab !== 'Send finding'}
      >
        <Finding
          key={study + accession}
          viewer={viewer}
          accession={accession}
          study={study}
          patient={patient}
          run={run}
          busy={busy}
          thread={thread}
          onThread={bindThread}
        />
      </div>
    </aside>
  );
}
