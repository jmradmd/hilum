import { field, plane, requireValue, Imaging, presets } from './imaging';
type Match = { modality: string; plane: string; description_tokens?: string[] };
type Slot = { study: 'current' | 'prior'; match: Match; voi: string };
export type Protocol = {
  version: 2;
  name: string;
  study_match: { modality: string; description_any_of?: string[] };
  prior?: { selector: 'most_recent_matching' | 'none' };
  sync: { scroll: boolean; voi: boolean };
  layout: { rows: number; columns: number };
  viewports: Slot[];
};

export function presetProtocol(name: string, linked = false): Protocol {
  const liver = name === 'liver-mri-multiphasic-prior',
    cta = name === 'cta-pe';
  requireValue(
    liver || cta || name === 'abdomen-ct-prior',
    'INVALID_PARAMS',
    'Unknown hanging protocol.'
  );
  const modality = liver ? 'MR' : 'CT';
  const slot = (
    study: Slot['study'],
    orientation: string,
    tokens: string[],
    voi: string
  ): Slot => ({
    study,
    match: {
      modality,
      plane: orientation,
      ...(tokens.length ? { description_tokens: tokens } : {}),
    },
    voi,
  });
  const viewports = liver
    ? (['current', 'prior'] as const).flatMap((study) =>
        ['arterial', 'portal'].map((phase) => slot(study, 'axial', [phase], 'series_default'))
      )
    : cta
      ? [slot('current', 'axial', [], 'pe'), slot('current', 'coronal', ['mip'], 'pe')]
      : [slot('current', 'axial', [], 'abdomen'), slot('prior', 'axial', [], 'abdomen')];
  return {
    version: 2,
    name,
    study_match: {
      modality,
      ...(name === 'abdomen-ct-prior'
        ? { description_any_of: ['abdomen', 'abdominal', 'abd'] }
        : {}),
    },
    prior: { selector: cta ? 'none' : 'most_recent_matching' },
    sync: { scroll: !cta, voi: !cta && linked },
    layout: { rows: liver ? 2 : 1, columns: 2 },
    viewports,
  };
}
function matchesSlot(d, slot: Slot) {
  const tokens = slot.match.description_tokens ?? [];
  const description = String(field(d, 'SeriesDescription') ?? '').toLowerCase();
  return (
    field(d, 'Modality') === slot.match.modality &&
    plane(d) === slot.match.plane &&
    (!tokens.length || tokens.some((token) => description.includes(token.toLowerCase())))
  );
}
function samePatient(sets: any[], patient: string) {
  requireValue(
    patient && sets.length && sets.every((d) => field(d, 'PatientID') === patient),
    'PATIENT_MISMATCH',
    'The studies must have the same verified patient ID.'
  );
}
function matchesStudy(protocol: Protocol, d) {
  const m = protocol.study_match,
    description = String(field(d, 'StudyDescription') ?? '').toLowerCase();
  return (
    field(d, 'Modality') === m.modality &&
    (!m.description_any_of ||
      m.description_any_of.some((t) => description.includes(t.toLowerCase())))
  );
}
export function currentStudy(im: Imaging) {
  return (
    new URLSearchParams(window.location.search).get('StudyInstanceUIDs')?.split(',')[0] ||
    im.pane().studyInstanceUID
  );
}
const studySets = (im: Imaging, uid) =>
  im.displays.filter((d) => field(d, 'StudyInstanceUID') === uid);
async function query(params: Record<string, string>) {
  const r = await fetch(
    '/dicom-web/studies?' + new URLSearchParams({ ...params, includefield: '00081030,00080060' }),
    {
      headers: { Accept: 'application/dicom+json' },
      signal: AbortSignal.timeout(8000),
    }
  );
  requireValue(r.ok, 'STUDY_UNAVAILABLE', 'Unable to query comparison studies.');
  return (await r.json()).map((item) => ({
    StudyInstanceUID: item['0020000D']?.Value?.[0],
    PatientID: item['00100020']?.Value?.[0],
    StudyDate: item['00080020']?.Value?.[0],
    StudyTime: item['00080030']?.Value?.[0],
    StudyDescription: item['00081030']?.Value?.[0],
    modalities: item['00080061']?.Value ?? item['00080060']?.Value ?? [],
  }));
}
async function load(im: Imaging, uid: string, patient: string) {
  let sets = studySets(im, uid);
  if (!sets.length) {
    const rows = await query({ StudyInstanceUID: uid });
    samePatient(
      rows.filter((r) => r.StudyInstanceUID === uid),
      patient
    );
    const source = im.ctx.extensionManager?.getActiveDataSource?.()?.[0];
    requireValue(
      source?.retrieve?.series?.metadata,
      'STUDY_UNAVAILABLE',
      'Study source unavailable.'
    );
    await source.retrieve.series.metadata({ StudyInstanceUID: uid });
    sets = studySets(im, uid);
    requireValue(sets.length, 'STUDY_UNAVAILABLE', 'No displayable series in comparison study.');
  }
  samePatient(sets, patient);
  return sets;
}
function stamp(ds) {
  return String(field(ds, 'StudyDate') ?? '') + String(field(ds, 'StudyTime') ?? '');
}
async function prior(im: Imaging, protocol: Protocol, current: any[]) {
  const patient = field(current[0], 'PatientID'),
    uid = field(current[0], 'StudyInstanceUID'),
    date = stamp(current[0]);
  samePatient(current, patient);
  requireValue(date, 'STUDY_UNAVAILABLE', 'Current study date unavailable.');
  const candidates = new Map<string, string>();
  for (const d of im.displays) {
    if (field(d, 'PatientID') === patient && matchesStudy(protocol, d))
      candidates.set(field(d, 'StudyInstanceUID'), stamp(d));
  }
  if (im.ctx.extensionManager?.getActiveDataSource?.()?.[0]) {
    for (const row of await query({ PatientID: patient })) {
      if (row.PatientID !== patient || row.StudyInstanceUID === uid) continue;
      if (row.modalities.length && !row.modalities.includes(protocol.study_match.modality))
        continue;
      if (
        row.StudyDescription &&
        protocol.study_match.description_any_of &&
        !protocol.study_match.description_any_of.some((t) =>
          String(row.StudyDescription)
            .toLowerCase()
            .includes(t.toLowerCase())
        )
      )
        continue;
      candidates.set(row.StudyInstanceUID, stamp(row));
    }
  }
  const ordered = [...candidates]
    .filter(([id, time]) => id !== uid && time && time < date)
    .sort((a, b) => b[1].localeCompare(a[1]));
  for (let i = 0; i < ordered.length; i++) {
    const sets = await load(im, ordered[i][0], patient);
    if (
      !sets.some((d) => matchesStudy(protocol, d)) ||
      !protocol.viewports
        .filter((s) => s.study === 'prior')
        .every((slot) => sets.some((d) => matchesSlot(d, slot)))
    )
      continue;
    requireValue(
      ordered[i + 1]?.[1] !== ordered[i][1],
      'AMBIGUOUS',
      'Two prior studies have the same date and time.'
    );
    return sets;
  }
  return [];
}
export async function compile(im: Imaging, p: Protocol) {
  requireValue(
    p.layout.rows * p.layout.columns === p.viewports.length,
    'INVALID_PARAMS',
    'Each viewport requires one slot.'
  );
  requireValue(
    !/\b\d+(?:\.\d+){2,}\b/.test(JSON.stringify(p)),
    'INVALID_PARAMS',
    'Hanging protocols must use descriptive selectors.'
  );
  const current = studySets(im, currentStudy(im));
  requireValue(
    current.some((d) => matchesStudy(p, d)),
    'STUDY_MISMATCH',
    'This protocol does not match the current study.'
  );
  const needsPrior = p.viewports.some((v) => v.study === 'prior');
  requireValue(
    !needsPrior || p.prior?.selector === 'most_recent_matching',
    'INVALID_PARAMS',
    'Prior selector required.'
  );
  const previous = needsPrior ? await prior(im, p, current) : [];
  return p.viewports.map((slot) => {
    const pool = slot.study === 'prior' ? previous : current;
    let sets = pool.filter((d) => matchesSlot(d, slot));
    let voi = slot.voi;
    if (
      /cta.*pe/i.test(p.name) &&
      slot.match.plane === 'axial' &&
      !slot.match.description_tokens?.length
    ) {
      const angio = sets.filter((d) =>
        /angio|pulmon|\bcta\b/i.test(field(d, 'SeriesDescription') ?? '')
      );
      if (angio.length) sets = angio;
    }
    if (
      !sets.length &&
      slot.study === 'current' &&
      slot.match.modality === 'CT' &&
      slot.match.description_tokens?.some((t) => t.toLowerCase() === 'mip') &&
      /cta.*pe/i.test(p.name)
    ) {
      const axial = current.filter((d) => field(d, 'Modality') === 'CT' && plane(d) === 'axial');
      const lung = axial.filter((d) => /lung/i.test(field(d, 'SeriesDescription') ?? ''));
      const angio = axial.filter((d) =>
        /angio|pulmon|\bcta\b/i.test(field(d, 'SeriesDescription') ?? '')
      );
      sets = lung.length ? lung : angio.length ? angio : axial;
      voi = 'lung';
    }
    return {
      quality: sets.length === 1 ? 'matched' : sets.length ? 'ambiguous' : 'missing',
      displaySetInstanceUID: sets.length === 1 ? sets[0].displaySetInstanceUID : null,
      voi,
    };
  });
}
export async function comparison(im: Imaging, params) {
  requireValue(
    currentStudy(im) === params.current_study_instance_uid,
    'STUDY_MISMATCH',
    'Current study changed.'
  );
  requireValue(
    params.current_study_instance_uid !== params.prior_study_instance_uid,
    'INVALID_PARAMS',
    'Choose a different prior study.'
  );
  const current = studySets(im, params.current_study_instance_uid),
    patient = field(current[0], 'PatientID');
  samePatient(current, patient);
  const previous = await load(im, params.prior_study_instance_uid, patient);
  const active = im.dataset(im.pane().displaySetInstanceUID);
  const first = current.includes(active) ? active : current[0];
  const second =
    previous.find(
      (d) => field(d, 'Modality') === field(first, 'Modality') && plane(d) === plane(first)
    ) ?? previous[0];
  return [first, second].map((d) => ({
    quality: 'matched',
    displaySetInstanceUID: d.displaySetInstanceUID,
    voi: 'series_default',
  }));
}
export function capture(im: Imaging): Protocol {
  const state = im.snapshot(),
    uid = currentStudy(im),
    current = studySets(im, uid)[0];
  const slots = state.viewports.map((v) => {
    const d = im.dataset(v.displaySetInstanceUID),
      orientation = plane(d);
    requireValue(d && orientation, 'MISSING_SERIES', 'A displayed series has no recorded plane.');
    const tokens = String(field(d, 'SeriesDescription') ?? '').match(
      /\b(?:arterial|portal|delayed|mip|venous|lung|bone)\b/gi
    );
    const preset =
      v.modality === 'CT' && v.voi
        ? Object.entries(presets).find(
            ([, [width, center]]) => width === v.voi!.windowWidth && center === v.voi!.windowCenter
          )?.[0]
        : undefined;
    return {
      study: v.studyInstanceUID === uid ? ('current' as const) : ('prior' as const),
      match: {
        modality: v.modality!,
        plane: orientation,
        ...(tokens ? { description_tokens: tokens } : {}),
      },
      voi: preset ?? 'series_default',
    };
  });
  return {
    version: 2,
    name: 'Current layout',
    study_match: { modality: field(current, 'Modality') },
    prior: { selector: slots.some((s) => s.study === 'prior') ? 'most_recent_matching' : 'none' },
    sync: state.sync,
    layout: state.layout,
    viewports: slots,
  };
}
