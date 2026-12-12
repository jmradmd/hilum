import { useCallback, useEffect, useLayoutEffect, useSyncExternalStore, useReducer, useRef, useState } from 'react';
import {
  SYNTHETIC_BADGE,
  REGULATORY_NOTICE,
  REPLAY_BADGE,
  CHAOS_OFFLINE_BADGE,
  formatRecordMatch,
} from '../../apps/shared/clinical-strings';
import { computeSubjectHash } from '../../../apps/shared/jcs';
import {
  api,
  HttpError,
  isDicomUid,
  refreshAfterChange,
  streamPost,
  subscribeStatus,
  type Status,
} from './api';
import { envelope, Viewer } from './viewerCommands';
import { currentStudy, presetProtocol } from './hanging';
import { ctWindowBlocked, field } from './imaging';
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
import {
  DOCUMENT_IN_REPORT_LABEL,
  RADIOLOGIST_AGENT_DISPLAY_NAME,
  displaySeriesDescription,
} from './displayLabels';
import { flushSync } from 'react-dom';
import {
  announceEpisodeStarted,
  clearStageVariant,
  isEmbeddedHost,
  latestStageVariant,
  parseScenarioVariant,
  recordStageVariantMessage,
  selectReadingSession,
  sessionsFor,
  stageOrigin,
} from './readingSessions';
export { stageOrigin };
import { Composer } from './Composer';
import {
  Finding,
  FindingDispatchConfirm,
  ORDERING_PROVIDER_NAME,
  cases,
  type DispatchProposal,
} from './Finding';
import { clinicalText, displayText } from './clinicalText';
import {
  Report,
  SignedOrders,
  ZoopButton,
  inReport,
  isAckDocumented,
  bindReport,
  insertIntoReport,
  reportState,
  resetReportEpisode,
  toInsert,
  useCommunicationSummary,
  useSignedOrders,
  useVerifiedAck,
  type InsertParams,
} from './Report';

type Origin = 'chip' | 'typed' | 'asr';
type Thumb = { key: string; src: string; label: string; series: string; sop: string; frame: number };
type ActionKind = 'report_insert' | 'hold_in_draft' | 'notify_referrer' | 'request_disclosure';
type DisclosureSubject = {
  version: 1;
  study_instance_uid: string;
  text: string;
  source_refs: string[];
};
type ProposedAction = {
  id: string;
  kind: ActionKind;
  label: string;
  text: string;
  insert: InsertParams | null;
  /** Chart references the agent cited; forwarded to the clinician as `fhir_refs`. */
  source_refs: string[];
  /** Disclosure gate fields, kept verbatim so the client can re-derive and bind the subject hash. */
  gate_type?: unknown;
  target_id?: unknown;
  subject?: unknown;
  subject_hash?: unknown;
};
type Turn = {
  id: string;
  reply: string;
  matches: string[];
  refs: string[];
  provenance: string;
  badge: string;
  thumbs: Thumb[];
  actions: ProposedAction[];
  // The dispatch_finding proposal this turn offered, so a later send can retire its pending prose.
  dispatch?: { id: string; study: string; episodeId: string };
  // Set once that finding is sent; the original reply then stays available but collapsed.
  dispatched?: boolean;
};
type CineStatus = { playing?: boolean; current?: number; total?: number };

const TURN_PATH = '/r/v1/pacs-agent/turn?stream=1';
const TURN_TIMEOUT_MS = 27000;
const ACTION_LABELS: Record<ActionKind, string> = {
  report_insert: DOCUMENT_IN_REPORT_LABEL,
  hold_in_draft: 'Hold in draft',
  notify_referrer: 'Notify ordering clinician',
  request_disclosure: 'Request patient summary approval',
};
const IMAGE_TYPES = ['image/png', 'image/jpeg'];
const BASE64 = /^[A-Za-z0-9+/]+={0,2}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const GATE_TARGET = /^[A-Za-z0-9_.:-]{1,96}$/;
const DISCLOSURE_UNVERIFIED = 'Patient summary could not be verified. Nothing was sent.';
const list = (value: unknown): any[] => (Array.isArray(value) ? value : []);
const firstText = (...values: unknown[]) =>
  values.find((v): v is string => typeof v === 'string' && v.trim().length > 0)?.trim();
const refList = (value: unknown): string[] =>
  list(value).filter((v): v is string => typeof v === 'string' && v.trim().length > 0);
/** Only PNG/JPEG tiles with plain base64 pixels and a verified frame reference are shown. */
function thumbnails(items: unknown): Thumb[] {
  return list(items).flatMap((t, i) => {
    const frame = Number(t?.frame1 ?? t?.frame ?? 1);
    const sop = firstText(t?.sop_instance_uid);
    if (
      !IMAGE_TYPES.includes(t?.media_type ?? 'image/png') ||
      typeof t?.data_b64 !== 'string' ||
      !BASE64.test(t.data_b64) ||
      !sop ||
      !Number.isInteger(frame) ||
      frame < 1
    )
      return [];
    const slice = Number.isFinite(Number(t.slice_index)) ? Number(t.slice_index) : frame;
    return [
      {
        key: String(t.candidate_id ?? i),
        src: 'data:' + (t.media_type ?? 'image/png') + ';base64,' + t.data_b64,
        label:
          firstText(t.label) ?? 'Candidate region at slice ' + slice + ', for radiologist review',
        series: firstText(t.series_instance_uid) ?? '',
        sop,
        frame,
      },
    ];
  });
}
function provenanceText(p: any) {
  if (!p || typeof p !== 'object') return '';
  const parts = [p.provider, p.model].filter((s) => typeof s === 'string' && s);
  if (Number.isFinite(p.latency_ms)) parts.push(Math.round(p.latency_ms) + 'ms');
  if (typeof p.service_tier === 'string' && p.service_tier) parts.push(p.service_tier);
  return parts.join(' · ');
}
function proposedActions(items: unknown): ProposedAction[] {
  return list(items).flatMap((a, i) => {
    const kind = a?.kind as ActionKind;
    if (typeof kind !== 'string' || !Object.prototype.hasOwnProperty.call(ACTION_LABELS, kind))
      return [];
    const insert = kind === 'report_insert' ? toInsert(a, a.section ?? 'findings') : null;
    if (kind === 'report_insert' && !insert) return [];
    const disclosure = kind === 'request_disclosure';
    return [
      {
        id: String(a.id ?? kind + ':' + i),
        kind,
        label: firstText(a.label) ?? ACTION_LABELS[kind],
        // Disclosure text must match the hashed subject byte for byte, so it is not trimmed.
        text: disclosure ? (typeof a.text === 'string' ? a.text : '') : (firstText(a.text) ?? ''),
        insert,
        source_refs: refList(a.source_refs),
        ...(disclosure
          ? {
              gate_type: a.gate_type,
              target_id: a.target_id,
              subject: a.subject,
              subject_hash: a.subject_hash,
            }
          : {}),
      },
    ];
  });
}
/** The first `dispatch_finding` proposal for this study, or null. It opens the confirmation card. */
function dispatchProposal(
  items: unknown,
  ctx: { study: string; accession: string; episodeId: string }
): DispatchProposal | null {
  const a = list(items).find((item) => item?.kind === 'dispatch_finding');
  if (!a) return null;
  // A proposal for another study or accession is never offered on this one.
  if (typeof a.study_instance_uid === 'string' && a.study_instance_uid && a.study_instance_uid !== ctx.study)
    return null;
  if (typeof a.accession === 'string' && a.accession && a.accession !== ctx.accession) return null;
  const subject = cases[ctx.accession];
  const category = [1, 2, 3].includes(a.category) ? a.category : (subject?.category ?? 2);
  return {
    id: String(a.id ?? crypto.randomUUID()),
    source: 'agent',
    episodeId: ctx.episodeId,
    study: ctx.study,
    accession: ctx.accession,
    text: firstText(a.text, a.finding_summary) ?? subject?.summary ?? '',
    category,
    notifyPatient: a.notify_patient === true,
  };
}
/**
 * Re-derives the disclosure subject hash on this study before anything is posted. The relay
 * trusts the client hash for disclosure gates, so this check is the only text-to-hash binding.
 */
async function verifiedDisclosure(a: ProposedAction, study: string) {
  const subject = a.subject as DisclosureSubject | undefined;
  const hash = a.subject_hash;
  const targetId =
    typeof a.target_id === 'string' && a.target_id ? a.target_id : 'disclosure:' + study;
  const closed =
    subject !== null &&
    typeof subject === 'object' &&
    !Array.isArray(subject) &&
    Object.keys(subject).sort().join(',') === 'source_refs,study_instance_uid,text,version';
  if (
    !study ||
    a.gate_type !== 'disclosure' ||
    !closed ||
    subject.version !== 1 ||
    subject.study_instance_uid !== study ||
    typeof subject.text !== 'string' ||
    !subject.text.trim() ||
    subject.text !== a.text ||
    !Array.isArray(subject.source_refs) ||
    refList(subject.source_refs).length !== subject.source_refs.length ||
    typeof hash !== 'string' ||
    !SHA256.test(hash) ||
    !GATE_TARGET.test(targetId)
  )
    throw Error(DISCLOSURE_UNVERIFIED);
  let computed = '';
  try {
    computed = await computeSubjectHash(subject);
  } catch {
    throw Error(DISCLOSURE_UNVERIFIED);
  }
  if (computed !== hash) throw Error(DISCLOSURE_UNVERIFIED);
  return { subject, subjectHash: hash, targetId };
}
/** The assistant service is absent or unreachable, as opposed to declining or failing a turn. */
function unreachable(e: unknown) {
  return (
    e instanceof TypeError || (e instanceof HttpError && [404, 502, 503, 504].includes(e.status))
  );
}

const NO_STUDY_QUESTION = 'Open a study before asking a chart question.';
const isQuestionChip = (chip: string) => /\?\s*$/.test(chip);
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
  'openpacs.reportInsert',
  'openpacs.captureKeyImage',
  'createMeasurement',
  'getMeasurements',
  'getViewportState',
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
  const sessions = sessionsFor(viewer);
  const index = useSyncExternalStore(sessions.subscribe, sessions.snapshot);
  const urgent = index.some((s) => s.urgentUnread);
  // Launch flags are read once per mount; OHIF routing may later rewrite the query.
  const [{ embedded, hideDevClutter }] = useState(() => {
    const query = new URLSearchParams(location.search);
    const embedded = isEmbeddedHost();
    return { embedded, hideDevClutter: embedded && query.get('dev') !== '1' };
  });
  const [tab, setTab] = useState('Assistant'),
    [, update] = useReducer((n) => n + 1, 0);
  useLayoutEffect(() => {
    const focus = (event: Event) => {
      flushSync(() => setTab('Assistant'));
      const input = document.getElementById('openpacs-input');
      input?.focus();
      if (input && document.activeElement === input) event.preventDefault();
    };
    const notify = () => window.dispatchEvent(new Event('openpacs:dock-change'));
    window.addEventListener('openpacs:focus-partner', focus);
    notify();
    return () => {
      window.removeEventListener('openpacs:focus-partner', focus);
      notify();
    };
  }, []);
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
  // Report drafts are scoped per study; bind before any child reads the viewer's report.
  bindReport(viewer, study);
  const [hint, setHint] = useState(''),
    [choices, setChoices] = useState<{ query: string; options: SeriesInfo[] } | null>(null);
  const [turn, setTurn] = useState<Turn | null>(null),
    [step, setStep] = useState(''),
    [degraded, setDegraded] = useState(false),
    [route, setRoute] = useState(''),
    [doneActions, setDoneActions] = useState<string[]>([]),
    [cineOn, setCineOn] = useState(false);
  const [variant, setVariant] = useState<string | null>(() => {
    const cached = latestStageVariant();
    if (cached) return cached.variant;
    return parseScenarioVariant(new URLSearchParams(location.search).get('variant'));
  });
  // One reading episode: its id binds dispatch retries, and a new one clears turn state.
  const [episodeId, setEpisodeId] = useState(() => crypto.randomUUID()),
    [episodeParam, setEpisodeParam] = useState(
      () => new URLSearchParams(location.search).get('episode') ?? ''
    ),
    [proposal, setProposal] = useState<DispatchProposal | null>(null),
    [menuOpen, setMenuOpen] = useState(false);
  const liveContext = useRef({ study: '', variant: null as string | null, episodeId, proposal: '' });
  liveContext.current = { study, variant, episodeId, proposal: proposal?.id ?? '' };
  const summary = useCommunicationSummary(thread, tab === 'Assistant');
  const signedOrders = useSignedOrders(thread, tab === 'Assistant');
  const liveAck = useVerifiedAck(thread, Boolean(thread));
  const approvalRef = useRef<HTMLElement>(null);
  const approval = viewer.approval;
  useEffect(() => {
    // Keep the human-confirm insert card visible above the tab panels with zero scrolling.
    if (approval) approvalRef.current?.scrollIntoView?.({ block: 'nearest' });
  }, [approval]);
  const onError = useCallback(
    (e) => setError(e instanceof Error ? e.message : 'Request unavailable.'),
    []
  );
  const bindThread = useCallback(
    (id: string) => {
      viewer.threadId = id;
      setThread(id);
      sessions.setActiveThread(id);
    },
    [viewer, sessions]
  );
  /** Starts a fresh episode: new id, no open proposal, alert, hint, turn, answer or completed actions. */
  const newEpisode = useCallback(() => {
    setEpisodeId(crypto.randomUUID());
    setError('');
    setHint('');
    setChoices(null);
    setProposal(null);
    setMenuOpen(false);
    setTurn(null);
    setAnswer(null);
    setDoneActions([]);
  }, []);
  /** Drops the episode's thread, report sign state and finding attempt for the open study. */
  const unbindEpisode = useCallback(() => {
    bindThread('');
    resetReportEpisode(viewer);
    viewer.dispatches.delete(liveContext.current.study);
  }, [bindThread, viewer]);
  const readLiveIdentity = useCallback(() => {
    const uid = currentStudy(im),
      ds = im.displays.find((d) => field(d, 'StudyInstanceUID') === uid);
    const next = {
      study: uid ?? '',
      accession: field(ds, 'AccessionNumber') ?? '',
      patient: field(ds, 'PatientID') ?? '',
      modality: field(ds, 'Modality') ?? '',
      description: field(ds, 'StudyDescription') ?? '',
    };
    setEpisodeParam(new URLSearchParams(location.search).get('episode') ?? '');
    setIdentity((old) =>
      old.study === next.study &&
      old.accession === next.accession &&
      old.modality === next.modality &&
      old.patient === next.patient &&
      old.description === next.description
        ? old
        : next
    );
    return next;
  }, [im]);
  /** Opens the single confirmation card; only a matching demo case study can dispatch. */
  const offerDispatch = useCallback(
    (next: DispatchProposal) => {
      const livePat = patient || readLiveIdentity().patient;
      const subject = cases[next.accession];
      if (!subject || livePat !== subject.patient) {
        setHint('Finding notification is available on the demo case studies only.');
        return;
      }
      setMenuOpen(false);
      setProposal(next);
    },
    [patient, readLiveIdentity]
  );
  useEffect(() => {
    const onChange = () => {
      readLiveIdentity();
      update();
    };
    viewer.addEventListener('change', onChange);
    readLiveIdentity();
    const timer = setInterval(readLiveIdentity, 700);
    const unsub = subscribeStatus(setStatus);
    return () => {
      unsub();
      clearInterval(timer);
      viewer.removeEventListener('change', onChange);
    };
  }, [viewer, readLiveIdentity]);
  const prevStudy = useRef('');
  useEffect(() => {
    const controller = new AbortController();
    bindThread('');
    if (accession && accession !== 'SYN-ACC-D002') {
      clearStageVariant();
      setVariant(null);
    }
    const subject = cases[accession];
    if (subject && patient === subject.patient) {
      const requested = new URLSearchParams(location.search).get('thread_id')?.trim() ?? '';
      const cachedVariant = accession === 'SYN-ACC-D002' ? latestStageVariant() : null;
      if (cachedVariant) setVariant(cachedVariant.variant);
      // An embedded study without a deep link starts unbound; it never adopts a historical thread.
      if (embedded && !requested) {
        if (cachedVariant && !cachedVariant.resetEpisode && cachedVariant.threadId) {
          bindThread(cachedVariant.threadId);
        }
        return () => controller.abort();
      }
      // Confirm a deep-linked thread belongs to this study before binding it to the viewer.
      api('/v1/threads?accession=' + encodeURIComponent(accession), undefined, controller.signal)
        .then(({ threads }) => {
          if (controller.signal.aborted) return;
          const matching = threads.filter(
            (t) =>
              t.accession === accession &&
              t.patient_ref === 'Patient/syn-patient-case' + subject.letter
          );
          if (requested) {
            if (matching.some((t) => t.thread_id === requested)) {
              bindThread(requested);
            } else {
              bindThread('');
              onError(
                Error('This case link does not match the open study. Reopen it from the worklist.')
              );
            }
            return;
          }
          if (viewer.threadId) return;
          matching.sort((a, b) =>
            String(b.updated_at ?? b.created_at).localeCompare(String(a.updated_at ?? a.created_at))
          );
          if (matching.length) bindThread(matching[0].thread_id);
        })
        .catch((e) => {
          if (controller.signal.aborted) return;
          // An unverifiable deep link fails closed.
          if (requested) bindThread('');
          onError(e);
        });
    }
    return () => controller.abort();
  }, [accession, patient, bindThread, viewer, onError, embedded]);
  useEffect(() => {
    // /stage announces the Scenario 3 branch to the embedded viewer. Only a loopback stage
    // origin (or this window) may set it; any other framer is ignored.
    const onMessage = (e: MessageEvent) => {
      const msg = recordStageVariantMessage(e);
      if (!msg) return;
      setVariant(msg.variant);
      const nextThread = msg.threadId;
      if (msg.resetEpisode || !nextThread) {
        // An unstarted branch: unbind and start a fresh episode with zero thread writes.
        unbindEpisode();
        newEpisode();
      } else if (nextThread !== viewer.threadId) {
        bindThread(nextThread);
        setError('');
        setHint('');
        setChoices(null);
        setTurn(null);
        setAnswer(null);
        setDoneActions([]);
        setProposal(null);
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [bindThread, viewer, newEpisode, unbindEpisode]);
  useEffect(() => {
    if (!study) return;
    if (prevStudy.current && prevStudy.current !== study) newEpisode();
    prevStudy.current = study;
  }, [study, newEpisode]);
  const prevEpisodeParam = useRef(episodeParam);
  useEffect(() => {
    if (prevEpisodeParam.current === episodeParam) return;
    prevEpisodeParam.current = episodeParam;
    // The host started a new episode in place: drop the bound thread unless one is deep-linked.
    if (embedded && !new URLSearchParams(location.search).get('thread_id')?.trim()) unbindEpisode();
    newEpisode();
  }, [episodeParam, embedded, newEpisode, unbindEpisode]);
  useEffect(() => {
    if (!cineOn) return;
    const timer = setInterval(update, 200);
    return () => clearInterval(timer);
  }, [cineOn]);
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
    // The chart service answers only within a loaded study's context.
    if (!study && !accession) throw Error(NO_STUDY_QUESTION);
    const snap = { study, variant };
    const r = await api(
      '/r/v1/chart-qa',
      {
        question: text,
        ...(accession ? { accession } : {}),
        ...(study ? { study_instance_uid: study } : {}),
        ...(thread ? { thread_id: thread } : {}),
        ...(variant ? { scenario_variant: variant } : {}),
      },
      AbortSignal.timeout(TURN_TIMEOUT_MS)
    );
    if (liveContext.current.study !== snap.study || liveContext.current.variant !== snap.variant)
      return false;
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
    if (!ALLOWED_COMMANDS.includes(request?.command)) throw Error('Unsupported display command.');
    if (request.command === 'openpacs.reportInsert') {
      const insert = toInsert(request.params, request.params?.section);
      if (!insert) throw Error('INVALID_PARAMS · Report insert needs a section and text.');
      return insertIntoReport(viewer, insert);
    }
    if (!comparison) return execute(request);
    const r = await viewer.execute(request);
    if (r.ok) return r.result;
    if (['MISSING_SERIES', 'STUDY_UNAVAILABLE'].includes(r.error.code)) {
      setHint(NO_PRIOR_HINT);
      return false;
    }
    throw Error(r.error.code + ' · ' + r.error.message);
  }
  /** Deterministic routing: viewer shortcuts, and typed input only while the assistant is unreachable. */
  async function deterministic(text: string, chip: boolean) {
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
  }
  /** A CT window asked for on US or MR: dispatch it so the viewer refuses it with INVALID_PARAMS. */
  function blockedWindow(text: string) {
    let request;
    const local = resolveViewerIntent(text, context());
    if (local?.kind === 'command' && local.command === 'setWindowPreset')
      request = envelope(local.command, local.params);
    else {
      try {
        const offline = localCommand(text);
        if (offline.command === 'setWindowPreset') request = offline;
      } catch {
        // DETERMINISTIC_FALLBACK: not a window phrase, so there is nothing to pre-check.
      }
    }
    if (!request) return null;
    const paneModality =
      im.state.viewports.find((v) => v.viewportId === im.state.activeViewportId)?.modality ??
      modality;
    return ctWindowBlocked(paneModality, request.params) ? request : null;
  }
  function viewerState() {
    try {
      const state: any = viewer.getViewportState();
      const paneStudy = (v: any) => v?.image?.study_instance_uid ?? v?.studyInstanceUID;
      const active = state.viewports.find((v) => v.viewport_id === state.activeViewportId);
      // Comparison layouts can hold a prior study; describe a pane that shows the current one.
      const pane =
        (study && paneStudy(active) !== study
          ? state.viewports.find((v) => paneStudy(v) === study)
          : undefined) ??
        active ??
        state.viewports[0];
      if (!pane) return null;
      const out: Record<string, unknown> = { layout: state.layout };
      if (isDicomUid(pane.series_instance_uid)) out.active_series_uid = pane.series_instance_uid;
      if (isDicomUid(pane.sop_instance_uid)) out.sop_instance_uid = pane.sop_instance_uid;
      if (Number.isInteger(pane.frame1) && pane.frame1 >= 1) out.frame1 = pane.frame1;
      if (
        pane.voi &&
        Number.isFinite(pane.voi.windowWidth) &&
        Number.isFinite(pane.voi.windowCenter)
      )
        out.window = {
          width: Math.round(pane.voi.windowWidth),
          center: Math.round(pane.voi.windowCenter),
        };
      return out;
    } catch {
      return null;
    }
  }
  function viewerSeries() {
    return seriesList(im.displays, study).map((s) => {
      const images = im.displays
        .filter((d) => field(d, 'SeriesInstanceUID') === s.series_instance_uid)
        .flatMap((d) => (d?.instances?.length ? d.instances : (d?.images ?? [])));
      // The agent requires counts of at least 1, so unknown counts are omitted.
      return images.length > 0
        ? {
            ...s,
            num_instances: images.length,
            num_frames: images.reduce((n, i) => n + (Number(i?.NumberOfFrames) || 1), 0),
          }
        : s;
    });
  }
  function startCine(plan: object, turnId?: string) {
    const animate = (viewer as any).executeAnimated;
    if (typeof animate !== 'function') {
      setHint('Cine playback is unavailable in this viewer.');
      if (turnId) viewer.endTurn(turnId);
      return;
    }
    setCineOn(true);
    Promise.resolve()
      .then(() => animate.call(viewer, plan, turnId))
      .then((r) => {
        if (r?.ok === false && r.error) setError(r.error.code + ' · ' + r.error.message);
      }, onError)
      .finally(() => {
        if (turnId) viewer.endTurn(turnId);
        setCineOn(false);
      });
  }
  function stopCine() {
    (viewer as any).stopCine?.();
    update();
  }
  async function agentTurn(text: string, origin: Origin) {
    const fresh = readLiveIdentity();
    const liveStudy = study || fresh.study;
    const liveAccession = accession || fresh.accession;
    const liveModality = modality || fresh.modality;
    const snap = { study: liveStudy, variant };
    const stale = () =>
      (liveContext.current.study || readLiveIdentity().study) !== snap.study ||
      liveContext.current.variant !== snap.variant;
    setAnswer(null);
    setTurn(null);
    setDoneActions([]);
    setStep('Planning viewer action...');
    const viewer_state = viewerState();
    const payload = {
      text,
      origin,
      ...(liveStudy ? { study_instance_uid: liveStudy } : {}),
      ...(liveAccession ? { accession: liveAccession } : {}),
      ...(thread ? { thread_id: thread } : {}),
      scenario_variant: variant,
      ...(liveModality ? { current_modality: liveModality } : {}),
      ...(viewer_state ? { viewer_state } : {}),
      viewer_series: viewerSeries(),
    };
    let result: any;
    try {
      result = await streamPost(
        TURN_PATH,
        payload,
        (event, data) => {
          if (event !== 'step' || stale()) return;
          const next = firstText(typeof data === 'string' ? data : data?.step);
          if (next) setStep(next);
        },
        TURN_TIMEOUT_MS
      );
    } catch (e) {
      if (stale()) return false;
      if (unreachable(e)) {
        // Never turn a failed live LLM call into a silent local regex success; surface honest degraded state.
        setDegraded(true);
        setTurn({
          id: crypto.randomUUID(),
          reply: 'Assistant unavailable. Use the viewer shortcuts above while offline.',
          matches: [],
          refs: [],
          provenance: '',
          badge: CHAOS_OFFLINE_BADGE,
          thumbs: [],
          actions: [],
        });
        return true;
      }
      if (e instanceof DOMException && e.name === 'TimeoutError')
        throw Error('The assistant took too long to respond. Try again or use a viewer shortcut.');
      throw e;
    } finally {
      setStep('');
    }
    if (stale()) return false;
    if (!result || typeof result !== 'object') throw Error('No assistant response returned.');
    if (result.chaos_offline) {
      setDegraded(true);
      setTurn({
        id: crypto.randomUUID(),
        reply: 'Assistant unavailable. Use the viewer shortcuts above while offline.',
        matches: [],
        refs: [],
        provenance: '',
        badge: CHAOS_OFFLINE_BADGE,
        thumbs: [],
        actions: [],
      });
      return true;
    }
    if (result.ok === false) {
      const err = result.error ?? {};
      throw Error(
        (err.code ?? 'DECLINED') +
          ' · ' +
          (err.message ?? firstText(result.reply_text) ?? 'The assistant declined this request.')
      );
    }
    const offer = dispatchProposal(result.proposed_actions, {
      study: liveStudy,
      accession: liveAccession,
      episodeId,
    });
    setTurn({
      id: crypto.randomUUID(),
      reply: firstText(result.reply_text, result.answer) ?? '',
      matches: list(result.record_matches).map(matchText).filter(Boolean),
      refs: list(result.cited_refs).map(refLabel).filter(Boolean),
      provenance: provenanceText(result.provenance),
      badge: firstText(result.badge) ?? '',
      thumbs: thumbnails(result.candidate_thumbnails),
      actions: proposedActions(result.proposed_actions),
      dispatch: offer ? { id: offer.id, study: offer.study, episodeId: offer.episodeId } : undefined,
    });
    if (offer) offerDispatch(offer);
    // One agent turn is one Undo: its commands and cine share the pre-turn view.
    const turnId = viewer.beginTurn();
    let cineOwnsTurn = false;
    try {
      for (const cmd of list(result.commands)) {
        const request = cmd?.protocol ? cmd : envelope(cmd?.command, cmd?.params ?? {});
        if ((await runCommand(request, request.command === 'openpacs.loadComparison')) === false)
          return false;
      }
      if (result.cine_plan && typeof result.cine_plan === 'object') {
        cineOwnsTurn = true;
        startCine(result.cine_plan, turnId);
      }
    } finally {
      // Cine closes the turn when playback ends; otherwise it closes here.
      if (!cineOwnsTurn) viewer.endTurn(turnId);
    }
    return true;
  }
  async function submit(raw: string, origin: Origin = 'typed') {
    return run(async () => {
      const text = raw.trim();
      if (!text) return false;
      setDegraded(false);
      setRoute('');
      if (origin === 'chip') {
        setRoute('Instant shortcut');
        // Question chips read the verified chart; every other chip is a local viewer shortcut.
        return isQuestionChip(text) ? chartQa(text) : deterministic(text, true);
      }
      const blocked = blockedWindow(text);
      if (blocked) return execute(blocked);
      return agentTurn(text, origin);
    });
  }
  function act(turnId: string, a: ProposedAction) {
    void run(async () => {
      if (a.kind === 'report_insert' && a.insert) await insertIntoReport(viewer, a.insert);
      else if (a.kind === 'hold_in_draft') {
        const report = reportState(viewer);
        if (report.signed) throw Error('The report is already signed.');
        report.heldInDraft = true;
        viewer.notify();
      } else if (a.kind === 'request_disclosure') {
        // Snapshot the subject before any await; a study switch mid-request must not re-target it.
        const threadId = thread;
        if (!threadId) throw Error('Send the finding first to open a clinician thread.');
        const { subject, subjectHash, targetId } = await verifiedDisclosure(a, study);
        const key = 'pacs-disclosure:' + targetId + ':' + subjectHash.slice(0, 24);
        // The frozen approval_request body is closed: exactly these four keys.
        await api('/v1/human/actions', {
          thread_id: threadId,
          action: 'post',
          type: 'approval_request',
          visibility: { scope: 'clinical_only' },
          idempotency_key: key,
          body: {
            gate_type: 'disclosure',
            target_id: targetId,
            subject_hash: subjectHash,
            summary: subject.text,
          },
        });
        // The approver needs the cited references to rebuild and check the same subject hash.
        await api('/v1/human/actions', {
          thread_id: threadId,
          action: 'post',
          type: 'question',
          visibility: { scope: 'clinical_only' },
          idempotency_key: key + ':question',
          body: {
            text: subject.text,
            context_items: [{ label: 'to:ordering_provider', fhir_refs: subject.source_refs }],
          },
        });
      } else {
        if (!thread) throw Error('Send the finding first to open a clinician thread.');
        await api('/v1/human/actions', {
          thread_id: thread,
          action: 'post',
          type: 'question',
          visibility: { scope: 'clinical_only' },
          idempotency_key: 'pacs-action:' + turnId + ':' + a.id,
          body: {
            text: a.text || a.label,
            context_items: [{ label: 'to:ordering_provider', fhir_refs: a.source_refs }],
          },
        });
      }
      setDoneActions((done) => [...done, a.id]);
    });
  }
  function jumpTo(t: Thumb) {
    void run(async () => {
      if (t.series && im.pane().seriesInstanceUID !== t.series)
        await runCommand(envelope('selectSeries', { series_instance_uid: t.series }));
      return runCommand(envelope('jumpToSlice', { sop_instance_uid: t.sop, frame: t.frame }));
    });
  }
  function pickSeries(option: SeriesInfo) {
    void run(() =>
      execute(envelope('selectSeries', { series_instance_uid: option.series_instance_uid }))
    );
  }
  function openFallbackDispatch() {
    const fresh = readLiveIdentity();
    const liveStudy = study || fresh.study;
    const liveAccession = accession || fresh.accession;
    const subject = cases[liveAccession];
    setMenuOpen(false);
    if (!subject) {
      setHint('Finding notification is available on the demo case studies only.');
      return;
    }
    // The deterministic path offers the case finding, with patient check-in where one exists.
    offerDispatch({
      id: crypto.randomUUID(),
      source: 'fallback',
      episodeId,
      study: liveStudy,
      accession: liveAccession,
      text: subject.summary,
      category: subject.category,
      notifyPatient: Boolean(subject.dob),
    });
  }
  function dispatched(threadId: string, patientEnrolled: boolean) {
    const sent = liveContext.current;
    bindThread(threadId);
    // The turn that proposed this finding (or any pending proposal for the same reading episode)
    // is now resolved; its "pending" prose must not sit under the sent confirmation.
    setTurn((t) =>
      t?.dispatch &&
      !t.dispatched &&
      (t.dispatch.id === sent.proposal ||
        (t.dispatch.study === sent.study && t.dispatch.episodeId === sent.episodeId))
        ? { ...t, dispatched: true }
        : t
    );
    setProposal(null);
    setHint('Finding sent to ' + ORDERING_PROVIDER_NAME + '.');
    const subject = cases[accession];
    if (embedded && subject)
      announceEpisodeStarted({
        caseId: subject.letter,
        threadId,
        studyUid: study,
        accession,
        patientEnrolled,
      });
  }
  const openProposal =
    proposal && proposal.study === study && proposal.episodeId === episodeId ? proposal : null;
  const headerHasNotices =
    typeof document !== 'undefined' &&
    Boolean(document.querySelector('[data-openpacs-header-notices]'));
  const currentKey = status.provider && status.model ? status.provider + '/' + status.model : '';
  const selectedKey = status.models.some((m) => m.key === currentKey) ? currentKey : '';
  const chips = shortcutChips(context());
  const cine = (viewer as any).cineStatus as CineStatus | null | undefined;
  const ackTabState =
    liveAck && liveAck.thread === thread && liveAck.ack.sentence
      ? isAckDocumented(reportState(viewer), liveAck.ack.sentence)
        ? 'documented'
        : 'ready'
      : undefined;
  return (
    <aside
      data-testid="openpacs-sidebar"
      data-accession={accession || undefined}
      data-theme="pacs"
      aria-label="OpenPACS cockpit"
    >
      <header className={urgent ? 'is-urgent' : undefined}>
        {!hideDevClutter && (
        <div className="session-switcher" data-testid="openpacs-session-switcher" role="group" aria-label="Reading sessions">
          {index.map((session) => {
            const label = session.name + ' · ' + session.modality;
            const current = session.uid === study;
            return (
              <button type="button" key={session.uid} aria-current={current || undefined}
                title={embedded ? undefined : label} aria-label={label + (session.category === 1 ? ', Category 1' : '')
                  + (session.unread ? ', ' + session.unread + ' unread' : '')}
                onClick={() => {
                  sessions.clearUnread(session.accession);
                  if (!current || (session.threadId && session.threadId !== thread)) {
                    selectReadingSession(session, stageOrigin);
                  }
                }}>
                <span>{session.name}</span><span className="session-modality"> · {session.modality}</span>
                {session.unread > 0 && <i className={session.urgentUnread ? 'is-urgent' : ''} aria-hidden="true" />}
              </button>
            );
          })}
        </div>
        )}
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
          <span className="hilum-protocol-pill">{RADIOLOGIST_AGENT_DISPLAY_NAME}</span>
          {status.offline ? (
            <span className="model-state-detail">{CHAOS_OFFLINE_BADGE}</span>
          ) : (
            !status.model && <span className="model-state-detail">Model unavailable</span>
          )}
        </div>
        <div className="actions header-controls">
          <label className="model-picker">
            <span>Model</span>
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
          {!hideDevClutter && (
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
          )}
          <button
            className="more-menu"
            data-testid="openpacs-more-menu"
            aria-label="More actions"
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            onClick={() => setMenuOpen((open) => !open)}
          >
            ⋯
          </button>
        </div>
        {menuOpen && (
          <div className="more-menu-list" role="menu" aria-label="More actions">
            <button
              role="menuitem"
              data-testid="openpacs-send-finding-fallback"
              disabled={busy || !accession}
              onClick={openFallbackDispatch}
            >
              Send finding
            </button>
          </div>
        )}
      </header>
      <nav role="tablist" aria-label="Workspace">
        {['Assistant', 'Report', 'Send finding'].map((t, i) => (
          <button
            hidden={hideDevClutter && t === 'Send finding'}
            role="tab"
            id={'cockpit-tab-' + i}
            aria-controls={'cockpit-page-' + i}
            aria-selected={tab === t}
            data-ack={t === 'Report' ? ackTabState : undefined}
            title={
              t === 'Report' && ackTabState
                ? ackTabState === 'documented'
                  ? 'Clinician acknowledgment documented in report'
                  : 'Clinician acknowledgment verified'
                : undefined
            }
            key={t}
            onClick={() => setTab(t)}
          >
            {t}
          </button>
        ))}
      </nav>
      {(error || viewer.restoreError) && (
        <p role="alert">{displayText(error || viewer.restoreError)}</p>
      )}
      {openProposal && (
        <FindingDispatchConfirm
          key={openProposal.id}
          viewer={viewer}
          proposal={openProposal}
          study={study}
          accession={accession}
          patient={patient}
          thread={thread}
          run={run}
          busy={busy}
          isCurrent={() =>
            liveContext.current.study === openProposal.study &&
            liveContext.current.episodeId === openProposal.episodeId &&
            liveContext.current.proposal === openProposal.id
          }
          onDispatched={dispatched}
          onCancel={() => setProposal(null)}
        />
      )}
      {viewer.approval && (
        <section className="approval" ref={approvalRef}>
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
        <Composer
          submit={(text, origin) => submit(text, origin ?? 'typed')}
          busy={busy}
          onError={onError}
          onHint={setHint}
          modality={modality}
          visible={tab === 'Assistant'}
          devTools={!hideDevClutter}
        />
        {!hideDevClutter && (
          <>
            <h2 className="section-label">Viewer shortcuts</h2>
            <div className="chips">
              {chips.map((chip) => (
                <button
                  disabled={busy || (isQuestionChip(chip) && !study && !accession)}
                  key={chip}
                  onClick={() => submit(chip, 'chip')}
                >
                  {chip}
                </button>
              ))}
            </div>
          </>
        )}
        {(route || degraded) && (
          <div className="route-state">
            {degraded && <span className="badge offline">{CHAOS_OFFLINE_BADGE}</span>}
            {route && <small>{route}</small>}
          </div>
        )}
        {busy && step && (
          <p className="step" aria-live="polite">
            {displayText(step)}
          </p>
        )}
        {cineOn && cine?.playing && (
          <div className="cine">
            <span aria-live="off">
              Playing cine (frame {cine.current}/{cine.total}) --{' '}
            </span>
            <button onClick={stopCine}>Stop</button>
          </div>
        )}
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
            {displayText(hint)}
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
                {seriesLabel({ ...option, description: displaySeriesDescription(option.description) })}
              </button>
            ))}
          </div>
        )}
        {answer && (
          <article>
            <h3>{answer.general ? 'Clinical reference' : 'Chart answer'}</h3>
            {answer.badge && <span className="badge">{String(answer.badge)}</span>}
            <p>
              {clinicalText(answer.answer)}
            </p>
            {!answer.general && (answer.refs.length > 0 || answer.formattedMatches.length > 0) && (
              <details>
                <summary>Record match</summary>
                {answer.formattedMatches.map((text, i) => (
                  <p key={i}>
                    {clinicalText(text)}
                  </p>
                ))}
                {answer.refs.map((ref, i) => (
                  <small key={i}>{ref}</small>
                ))}
              </details>
            )}
          </article>
        )}
        {turn && (
          <article className="agent-turn" data-resolved={turn.dispatched ? 'dispatched' : undefined}>
            <h3>Assistant</h3>
            {turn.badge && (
              <span className="badge">{turn.badge === 'REPLAY' ? REPLAY_BADGE : turn.badge}</span>
            )}
            {turn.dispatched ? (
              <>
                <p role="status">Finding sent. This proposal is complete.</p>
                {turn.reply && (
                  <details data-testid="original-assistant-proposal">
                    <summary>Original assistant proposal</summary>
                    <p>{clinicalText(turn.reply)}</p>
                  </details>
                )}
              </>
            ) : (
              turn.reply && (
                <p>
                  {clinicalText(turn.reply)}
                </p>
              )
            )}
            {turn.provenance && <small className="provenance">{turn.provenance}</small>}
            {(turn.matches.length > 0 || turn.refs.length > 0) && (
              <details>
                <summary>Record match</summary>
                {turn.matches.map((text, i) => (
                  <p key={i}>
                    {clinicalText(text)}
                  </p>
                ))}
                {turn.refs.map((ref, i) => (
                  <small key={i}>{ref}</small>
                ))}
              </details>
            )}
            {turn.thumbs.length > 0 && (
              <details className="thumb-strip" open>
                <summary>Candidate regions ({turn.thumbs.length})</summary>
                <div className="thumbs">
                  {turn.thumbs.map((t) => (
                    <button
                      key={t.key}
                      disabled={busy}
                      title={t.label}
                      onClick={() => jumpTo(t)}
                    >
                      <img src={t.src} alt={t.label} />
                      <small>{t.label}</small>
                    </button>
                  ))}
                </div>
              </details>
            )}
            {turn.actions.length > 0 && (
              <div className="proposed-actions">
                {turn.actions.map((a) => {
                  const done =
                    doneActions.includes(a.id) ||
                    (a.kind === 'report_insert' && a.insert !== null && inReport(viewer, a.insert.text)) ||
                    (a.kind === 'hold_in_draft' && Boolean(reportState(viewer).heldInDraft));
                  return (
                    <button key={a.id} disabled={busy || done} onClick={() => act(turn.id, a)}>
                      {done ? a.label + ' · done' : a.label}
                    </button>
                  );
                })}
              </div>
            )}
          </article>
        )}
        {thread && <SignedOrders orders={signedOrders} />}
        {summary && thread && (
          <div className="communication-summary">
            <p className="communication-preview" title={summary.text}>
              {summary.text}
            </p>
            <ZoopButton viewer={viewer} insert={summary} run={run} busy={busy} />
          </div>
        )}
        <AgentActivity threadId={thread} />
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
          patient={patient}
          run={run}
          busy={busy}
          onThread={bindThread}
          liveAck={liveAck}
        />
      </div>
      <div
        role="tabpanel"
        aria-labelledby="cockpit-tab-2"
        id="cockpit-page-2"
        hidden={tab !== 'Send finding'}
      >
        <Finding
          key={study + accession + ':' + episodeId}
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
