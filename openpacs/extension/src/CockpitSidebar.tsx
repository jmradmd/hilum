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
import { field } from './imaging';
import {
  isCommandLike,
  isQuestion,
  NO_PRIOR_HINT,
  resolveViewerIntent,
  seriesLabel,
  seriesList,
  shortcutChips,
  type SeriesInfo,
} from './intent';
import { AgentActivity } from './AgentActivity';
import { Composer } from './Composer';
import { Finding, cases } from './Finding';
import { Report } from './Report';

const NO_MATCH_HINT =
  'Could not match that viewer action. Try Open R GSV, Lung window, Layout 1x2, or ask a clinical question.';
const ALLOWED_COMMANDS = [
  'setWindowPreset',
  'setLayout',
  'selectSeries',
  'jumpToSlice',
  'jumpToWorldPoint',
  'openStudy',
  'openpacs.applyHangingProtocol',
  'openpacs.loadComparison',
  'openpacs.undo',
  'saveHangingProtocol',
  'previewHangingProtocol',
];
// The interpreter may predate the optional series context; after one 422 send the base request only.
let interpretAcceptsSeries = true;

/** Record matches may omit template slots; never let one missing slot hide the answer. */
function matchText(m: any): string {
  if (typeof m === 'string') return m;
  if (m?.template_key) {
    try {
      return formatRecordMatch(m.template_key, m.slots ?? {});
    } catch {
      return m.display || m.text || '';
    }
  }
  return m?.display || m?.text || '';
}
function refLabel(ref: any): string {
  const value = typeof ref === 'string' ? ref : (ref?.ref ?? ref?.reference ?? '');
  return typeof value === 'string' ? (value.split('/').pop() ?? '') : '';
}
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
  const [identity, setIdentity] = useState({
    study: '',
    accession: '',
    modality: '',
    patient: '',
    description: '',
  });
  const { study, accession, modality, patient, description } = identity;
  const [hint, setHint] = useState(''),
    [choices, setChoices] = useState<{ query: string; options: SeriesInfo[] } | null>(null);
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
        description: field(ds, 'StudyDescription') ?? '',
      };
      setIdentity((old) =>
        old.study === next.study &&
        old.accession === next.accession &&
        old.modality === next.modality &&
        old.patient === next.patient &&
        old.description === next.description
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
    setHint('');
    setChoices(null);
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
  /** Resolves true when the operation finished without an error or a hint for the user. */
  async function run(operation: () => Promise<any>): Promise<boolean> {
    if (inFlight.current) return false;
    inFlight.current = true;
    setBusy(true);
    setError('');
    setHint('');
    setChoices(null);
    try {
      return (await operation()) !== false;
    } catch (e) {
      onError(e);
      return false;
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
  const context = () => ({ displays: im.displays, study, modality, studyDescription: description });
  async function chartQa(text: string) {
    const r = await api('/r/v1/chart-qa', {
      question: text,
      ...(accession ? { accession } : {}),
      ...(study ? { study_instance_uid: study } : {}),
      ...(thread ? { thread_id: thread } : {}),
    });
    if (typeof r.answer !== 'string' || !r.answer.trim()) throw Error('No chart answer returned.');
    const matches = (r.record_matches ?? (r.record_match ? [r.record_match] : []))
      .map(matchText)
      .filter(Boolean);
    const rawRefs = Array.isArray(r.cited_refs) ? r.cited_refs : [];
    const nonPatientRefs = rawRefs.filter(
      (ref) => typeof ref !== 'string' || !ref.startsWith('Patient/'),
    );
    const refs = rawRefs.map(refLabel).filter(Boolean);
    // Uncited prose (or prose scoped only to Patient identity) is general clinical reference material.
    const general =
      !matches.length && !nonPatientRefs.length && r.answer.trim() !== 'No matching record found.';
    setAnswer({ ...r, formattedMatches: matches, refs, general });
  }
  async function interpret(text: string) {
    const base = {
      text,
      ...(accession ? { accession } : {}),
      ...(modality ? { current_modality: modality } : {}),
      ...(viewer.receipt?.id ? { last_command_id: viewer.receipt.id } : {}),
    };
    const series = seriesList(im.displays, study);
    if (interpretAcceptsSeries && (study || series.length)) {
      try {
        return await api('/r/v1/hanging/interpret', {
          ...base,
          ...(study ? { study_instance_uid: study } : {}),
          ...(series.length ? { viewer_series: series } : {}),
        });
      } catch (e) {
        if (!(e instanceof HttpError && e.status === 422)) throw e;
        interpretAcceptsSeries = false;
      }
    }
    return api('/r/v1/hanging/interpret', base);
  }
  async function runCommand(request, comparison = false) {
    if (!ALLOWED_COMMANDS.includes(request.command)) throw Error('Unsupported display command.');
    if (!comparison) return execute(request);
    const r = await viewer.execute(request);
    if (r.ok) return r.result;
    if (['MISSING_SERIES', 'STUDY_UNAVAILABLE'].includes(r.error.code)) {
      setHint(NO_PRIOR_HINT);
      return false;
    }
    throw Error(r.error.code + ' · ' + r.error.message);
  }
  async function submit(raw: string) {
    return run(async () => {
      const text = raw.trim();
      if (!text) return false;
      const chip = chips.includes(text);
      if (!chip && isQuestion(text)) return chartQa(text);
      const local = resolveViewerIntent(text, context());
      if (local?.kind === 'command')
        return runCommand(envelope(local.command, local.params), local.comparison);
      if (local?.kind === 'choices') {
        setChoices({ query: local.query, options: local.options });
        return false;
      }
      if (local?.kind === 'hint') {
        setHint(local.message);
        return false;
      }
      if (!chip && !isCommandLike(text)) return chartQa(text);
      let request;
      try {
        const r = await interpret(text);
        if (r.pending && r.human_gate_required && r.command === 'saveHangingProtocol')
          return runCommand(envelope('saveHangingProtocol', r.params));
        if (r.ok === false || r.error) {
          const err = r.error ?? { code: 'INVALID_PARAMS', message: 'Command declined.' };
          if (/no matching viewer command/i.test(err.message ?? '')) {
            if (isQuestion(text)) return chartQa(text);
            setHint(NO_MATCH_HINT);
            return false;
          }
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
      return runCommand(request);
    });
  }
  function pickSeries(option: SeriesInfo) {
    void run(() =>
      execute(envelope('selectSeries', { series_instance_uid: option.series_instance_uid }))
    );
  }
  const headerHasNotices =
    typeof document !== 'undefined' &&
    Boolean(document.querySelector('[data-openpacs-header-notices]'));
  const currentKey = status.provider && status.model ? status.provider + '/' + status.model : '';
  const selectedKey = status.models.some((m) => m.key === currentKey) ? currentKey : '';
  const chips = shortcutChips(context());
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
              {status.models.length > 0 && !selectedKey && (
                <option value="" disabled>
                  Choose a model
                </option>
              )}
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
        {hint && (
          <p className="hint" role="status">
            {hint}
          </p>
        )}
        {choices && (
          <div className="series-choices">
            <p>Several series match "{choices.query}". Choose one:</p>
            {choices.options.map((option) => (
              <button
                key={option.series_instance_uid}
                disabled={busy}
                onClick={() => pickSeries(option)}
              >
                {seriesLabel(option)}
              </button>
            ))}
          </div>
        )}
        {answer && (
          <article>
            <h3>{answer.general ? 'Clinical reference' : 'Chart answer'}</h3>
            {answer.badge && <span className="badge">{String(answer.badge)}</span>}
            <p>{answer.answer}</p>
            {!answer.general && (answer.refs.length > 0 || answer.formattedMatches.length > 0) && (
              <details>
                <summary>Record match</summary>
                {answer.formattedMatches.map((text, i) => (
                  <p key={i}>{text}</p>
                ))}
                {answer.refs.map((ref, i) => (
                  <small key={i}>{ref}</small>
                ))}
              </details>
            )}
          </article>
        )}
        <AgentActivity threadId={thread} />
        <Composer
          submit={submit}
          busy={busy}
          onError={onError}
          onHint={setHint}
          modality={modality}
          visible={tab === 'Assistant'}
        />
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
