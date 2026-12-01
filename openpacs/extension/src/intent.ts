// Deterministic, client-side intent routing for the Assistant composer.
// Runs against the loaded display sets so series names never need a network round trip.
import { field } from './imaging';
import { presetProtocol } from './hanging';

export type SeriesInfo = {
  series_number?: number;
  series_instance_uid: string;
  modality?: string;
  description?: string;
};
export type ViewerContext = {
  displays: any[];
  study: string;
  modality: string;
  studyDescription: string;
};
export type Resolution =
  | { kind: 'command'; command: string; params: object; comparison?: boolean }
  | { kind: 'choices'; query: string; options: SeriesInfo[] }
  | { kind: 'hint'; message: string }
  | null;
export const NO_PRIOR_HINT = 'No prior study is available for comparison.';

const QUESTION_START =
  /^(?:what|what's|whats|which|who|whom|whose|when|where|why|how|is|are|was|were|does|do|did|has|have|had|any|can|could|should|would|will|tell me|summari[sz]e|explain)\b/i;
const CLINICAL_TERMS =
  /\b(?:history|clinical|anticoag\w*|blood thinners?|enoxaparin|apixaban|heparin|warfarin|metformin|allerg(?:y|ies|ic)|contrast|dye|d ?dimer|dimer|egfr|creatinine|renal|troponin|bnp|afp|meld|cirrhosis|hgb|hemoglobin|inr|platelets?|labs?|medications?|what|why|who|when|how|any)\b/i;
// Contrast phases name series, not allergies.
const CONTRAST_PHASE = /\b(?:pre|post|with|without|non)[\s-]?contrast\b/gi;

/** Chart, clinical and general questions always go to chart Q&A, even after "Show" or "Open". */
export function isQuestion(text: string) {
  const t = text.trim();
  if (/\?\s*$/.test(t)) return true;
  const scrubbed = t.replace(CONTRAST_PHASE, ' ');
  return QUESTION_START.test(scrubbed) || CLINICAL_TERMS.test(scrubbed);
}

const COMMAND_START =
  /^(?:please\s+)?(?:hang|compare|set|jump|open|select|apply|show|display|view|load|switch|change|reset|go to|pull up|bring up|layout|undo|save|preview|cta|abdomen ct|liver mr)\b/i;
export function isCommandLike(text: string) {
  return COMMAND_START.test(text.trim()) || /\bwindows?\b|\blayout\b|\b[1-4]\s*(?:x|by|×)\s*[1-4]\b/i.test(text);
}

// Named hanging protocols, saves and undo stay with the hanging interpreter.
const NAMED_PROTOCOL =
  /\bcta pe\b|\bpe layout\b|\bliver mri?\b|\b(?:abdomen|abdominal) ct\b|\bhang(?:ing)?\b|\bprotocol\b|^save\b|^undo\b/;

const SIDE: Record<string, string> = {
  r: 'right',
  rt: 'right',
  l: 'left',
  lt: 'left',
  bil: 'bilateral',
  bilat: 'bilateral',
};
const PHRASES: [RegExp, string][] = [
  [/ greater saphenous /g, ' great saphenous '],
  [/ gsv /g, ' great saphenous '],
  [/ ssv /g, ' small saphenous '],
  [/ cfv /g, ' common femoral '],
  [/ (?:sfv|fv) /g, ' femoral '],
  [/ pop /g, ' popliteal '],
  [/ midthigh /g, ' mid thigh '],
  [/ (?:cta chest|pulmonary angiogram|pulmonary angiography|pulmonary cta) /g, ' ctpa '],
  [/ pre contrast /g, ' precontrast '],
  [/ portal venous /g, ' portal '],
  [/ late arterial /g, ' arterial '],
  [/ delay /g, ' delayed '],
  [/ t 1 /g, ' t1 '],
  [/ t 2 /g, ' t2 '],
];
const STOP = new Set([
  'the', 'me', 'a', 'an', 'of', 'on', 'in', 'please', 'image', 'images', 'series', 'view',
  'views', 'scan', 'scans', 'clip', 'clips', 'cine', 'sequence', 'sequences', 'phase', 'phases',
  'study', 'current', 'vein', 'veins', 'up',
]);
// A description qualifier the user did not ask for makes that series a weaker match.
const QUALIFIERS = new Set([
  'common', 'great', 'small', 'deep', 'superficial', 'proximal', 'distal', 'mid',
  'precontrast', 'arterial', 'portal', 'delayed',
]);

function singular(word: string) {
  return word.length > 3 && word.endsWith('s') && !/(?:ss|us|is|ies)$/.test(word)
    ? word.slice(0, -1)
    : word;
}
export function tokens(text: string): string[] {
  let t = ' ' + String(text).toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim() + ' ';
  for (const [pattern, value] of PHRASES) t = t.replace(pattern, value);
  return t
    .trim()
    .split(' ')
    .filter(Boolean)
    .map((w) => SIDE[w] ?? singular(w));
}

export function seriesList(displays: any[], study: string): SeriesInfo[] {
  const seen = new Map<string, SeriesInfo>();
  for (const d of displays) {
    const uid = field(d, 'SeriesInstanceUID');
    if (!uid || seen.has(uid) || (study && field(d, 'StudyInstanceUID') !== study)) continue;
    const number = Number(field(d, 'SeriesNumber'));
    seen.set(uid, {
      ...(Number.isFinite(number) ? { series_number: number } : {}),
      series_instance_uid: uid,
      ...(field(d, 'Modality') ? { modality: String(field(d, 'Modality')) } : {}),
      ...(field(d, 'SeriesDescription') ? { description: String(field(d, 'SeriesDescription')) } : {}),
    });
  }
  return [...seen.values()].sort((a, b) => (a.series_number ?? 0) - (b.series_number ?? 0));
}

export function seriesLabel(s: SeriesInfo) {
  const name = s.description || s.modality || 'Series';
  return s.series_number != null ? 'Series ' + s.series_number + ' · ' + name : name;
}

const SERIES_VERB =
  /^(?:please\s+)?(?:open|show|select|display|view|load|pull up|bring up|go to|jump to|switch to|change to)\b\s*/i;

function resolveSeries(text: string, series: SeriesInfo[]): Resolution {
  const verb = SERIES_VERB.exec(text.trim());
  if (!verb || !series.length) return null;
  const rest = text.trim().slice(verb[0].length);
  const number = /^(?:the\s+)?(?:series|ser|se)\s*(?:number\s*|no\.?\s*|#\s*)?(\d{1,4})\s*$/i.exec(rest);
  if (number) {
    const hits = series.filter((s) => s.series_number === Number(number[1]));
    if (hits.length === 1)
      return { kind: 'command', command: 'selectSeries', params: { series_instance_uid: hits[0].series_instance_uid } };
    return hits.length ? { kind: 'choices', query: rest, options: hits } : null;
  }
  const query = tokens(rest).filter((w) => !STOP.has(w));
  if (!query.length) return null;
  const hits = series.filter((s) => {
    const words = new Set(tokens((s.description ?? '') + ' ' + (s.modality ?? '')));
    return query.every((w) => words.has(w));
  });
  if (!hits.length) return null;
  const penalty = (s: SeriesInfo) =>
    tokens(s.description ?? '').filter((w) => QUALIFIERS.has(w) && !query.includes(w)).length;
  const best = Math.min(...hits.map(penalty));
  const ranked = hits.filter((s) => penalty(s) === best);
  if (ranked.length === 1)
    return { kind: 'command', command: 'selectSeries', params: { series_instance_uid: ranked[0].series_instance_uid } };
  return { kind: 'choices', query: rest, options: ranked.slice(0, 8) };
}

const WINDOW_ALIASES: Record<string, string> = {
  liver: 'liver',
  lung: 'lung',
  lungs: 'lung',
  bone: 'bone',
  'soft tissue': 'soft_tissue',
  pe: 'pe',
  abdomen: 'abdomen',
  abdominal: 'abdomen',
  mediastinum: 'mediastinum',
  mediastinal: 'mediastinum',
  angio: 'angio',
  brain: 'brain',
  stroke: 'stroke',
  subdural: 'subdural',
  default: 'default',
};
const WINDOW_NAMES = Object.keys(WINDOW_ALIASES).join('|');
const WINDOW_AFTER = new RegExp('\\b(' + WINDOW_NAMES + ')\\s+(?:windows?|windowing|preset|w ?\\/? ?l)\\b');
const WINDOW_BEFORE = new RegExp('\\b(?:windows?|windowing|w ?\\/? ?l)\\s+(?:to\\s+|for\\s+|preset\\s+)?(' + WINDOW_NAMES + ')\\b');
const GRID_NUMBERS: Record<string, number> = { one: 1, two: 2, three: 3, four: 4 };

function priorStudy(ctx: ViewerContext) {
  const current = ctx.displays.filter((d) => field(d, 'StudyInstanceUID') === ctx.study);
  const patient = field(current[0], 'PatientID');
  const date = String(field(current[0], 'StudyDate') ?? '');
  const priors = new Map<string, string>();
  for (const d of ctx.displays) {
    const uid = field(d, 'StudyInstanceUID'),
      when = String(field(d, 'StudyDate') ?? '');
    if (uid && uid !== ctx.study && patient && field(d, 'PatientID') === patient && (!date || when < date))
      priors.set(uid, when);
  }
  return [...priors].sort((a, b) => b[1].localeCompare(a[1]))[0]?.[0];
}

/** Resolve viewer commands that the hanging interpreter cannot express or used to misroute. */
export function resolveViewerIntent(text: string, ctx: ViewerContext): Resolution {
  const words = ' ' + text.toLowerCase().replace(/[.,!?;:"']+/g, ' ').replace(/\s+/g, ' ').trim() + ' ';
  const phrase = words.trim();
  if (!phrase || NAMED_PROTOCOL.test(phrase)) return null;

  if (/\b(?:reset|restore|default|clear)\s+(?:the\s+)?(?:window|windowing|w ?\/? ?l)\b/.test(phrase))
    return { kind: 'command', command: 'setWindowPreset', params: { preset: 'default' } };
  const named = WINDOW_AFTER.exec(phrase) ?? WINDOW_BEFORE.exec(phrase);
  if (named)
    return { kind: 'command', command: 'setWindowPreset', params: { preset: WINDOW_ALIASES[named[1]] } };

  if (
    /\b(?:reset|restore|default|clear)\s+(?:the\s+)?(?:layout|grid|viewports?|panes?)\b/.test(phrase) ||
    /\bsingle\s+(?:view|viewport|pane|image|layout)\b/.test(phrase) ||
    /\b(?:1|one)\s+up\b/.test(phrase)
  )
    return { kind: 'command', command: 'setLayout', params: { rows: 1, columns: 1 } };
  if (/\bside\s+by\s+side\b/.test(phrase))
    return { kind: 'command', command: 'setLayout', params: { rows: 1, columns: 2 } };
  const grid = /\b([1-4]|one|two|three|four)\s*(?:x|by|×)\s*([1-4]|one|two|three|four)\b/.exec(phrase);
  if (grid) {
    const [rows, columns] = [grid[1], grid[2]].map((w) => GRID_NUMBERS[w] ?? Number(w));
    return { kind: 'command', command: 'setLayout', params: { rows, columns } };
  }

  if (
    /\b(?:prior|previous)\s+(?:comparison|compare)\b/.test(phrase) ||
    /\bcompare\s+(?:it\s+|this\s+)?(?:with|to|against)\s+(?:the\s+)?(?:prior|previous|old)\b/.test(phrase) ||
    /^(?:please\s+)?(?:show|open|load|display|view|bring up|pull up)?\s*(?:the\s+)?(?:prior|previous)(?:\s+(?:study|exam|images?|scan))?$/.test(phrase)
  ) {
    const modality = ctx.modality.toUpperCase();
    if (modality === 'MR')
      return {
        kind: 'command',
        command: 'openpacs.applyHangingProtocol',
        params: { protocol: presetProtocol('liver-mri-multiphasic-prior') },
        comparison: true,
      };
    if (modality === 'CT' && /\b(?:abdomen|abdominal|abd)\b/i.test(ctx.studyDescription))
      return {
        kind: 'command',
        command: 'openpacs.applyHangingProtocol',
        params: { protocol: presetProtocol('abdomen-ct-prior') },
        comparison: true,
      };
    const prior = priorStudy(ctx);
    if (!prior || !ctx.study) return { kind: 'hint', message: NO_PRIOR_HINT };
    return {
      kind: 'command',
      command: 'openpacs.loadComparison',
      params: { current_study_instance_uid: ctx.study, prior_study_instance_uid: prior, layout: 'side_by_side' },
      comparison: true,
    };
  }

  return resolveSeries(text, seriesList(ctx.displays, ctx.study));
}

/** Viewer shortcuts that apply to the loaded study. Series shortcuts appear only when they resolve. */
export function shortcutChips(ctx: ViewerContext): string[] {
  const modality = ctx.modality.toUpperCase();
  let chips: string[];
  if (modality === 'US')
    chips = ['Open R GSV images', 'Show R popliteal vein', 'Layout 1x2', "What's the clinical history?"];
  else if (modality === 'MR')
    chips = ['Liver MRI + prior linked', 'Show arterial phase', 'Layout 2x2', 'Reset window'];
  else if (modality === 'CT' && /\b(?:abdomen|abdominal|abd|pelvis)\b/i.test(ctx.studyDescription))
    chips = ['Liver window', 'Soft tissue window', 'Show delayed series', 'Layout 1x2'];
  else if (modality === 'CT') chips = ['CTA PE 1x2', 'Lung window', 'Mediastinal window', 'Liver window'];
  else chips = ['Liver MRI + prior linked', 'CTA PE 1x2', 'Liver window', 'Lung window'];
  return chips.filter((chip) => {
    if (!SERIES_VERB.test(chip)) return true;
    return resolveViewerIntent(chip, ctx)?.kind === 'command';
  });
}
