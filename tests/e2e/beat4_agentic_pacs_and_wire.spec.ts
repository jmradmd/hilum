import { execFileSync } from 'node:child_process';
import { expect, test, type FrameLocator, type Locator, type Page } from '@playwright/test';
import {
  actionResponse, activeDemoMode, bearer, CASE_A, devLogin, env, expectEd25519, getMessages,
  isResponse, json, openStudy, SHA256,
} from './helpers';

const MODEL = 'gpt-6.2-sol';
const live = { timeout: 45_000 };
const pacs = 'iframe[title="OpenPACS Viewer"]';
const accession = { b: 'SYN-ACC-B001', c: 'SYN-ACC-C001', d: 'SYN-ACC-D002' } as const;
const button = (root: Locator | FrameLocator | Page, name: string) =>
  root.getByRole('button', { name, exact: true });

type Frame = { sop_instance_uid: string; frame1: number };
type Pane = Frame & { series_instance_uid: string; slice_count: number; voi: object | null };
type Tile = Frame & { series_instance_uid: string; data_b64: string; media_type: string; label: string };
type PacsTurn = {
  ok: boolean; error?: { code: string; message: string }; grounding_gate: string;
  provenance: { provider: string; model: string; from_replay: boolean; metadata_source: string };
  commands: { command: string; params: { series_instance_uid?: string; sop_instance_uid?: string; frame?: number } }[];
  cine_plan: { frames: Frame[] }; candidate_thumbnails: Tile[]; cited_refs: string[]; reply_text: string;
  proposed_actions: { kind: string; label: string }[];
};
type StreamWindow = Window & { turnBody?: Promise<string> };

async function viewport(sidebar: Locator) {
  return sidebar.evaluate((el) => {
    const viewer = (el.ownerDocument.defaultView as Window & { openpacsViewer?: {
      getViewportState(): { viewports: Pane[] }; getUndoStackDepth(): number;
    } }).openpacsViewer;
    if (!viewer) throw new Error('OpenPACS viewport unavailable');
    const { sop_instance_uid, frame1, series_instance_uid, slice_count, voi } = viewer.getViewportState().viewports[0];
    return { sop_instance_uid, frame1, series_instance_uid, slice_count, voi, undo: viewer.getUndoStackDepth() };
  });
}

async function submit(sidebar: Locator, text: string) {
  await sidebar.getByRole('textbox').fill(text);
  await button(sidebar, 'Send').click();
}

async function readTurn(page: Page, sidebar: Locator, text: string, subject: { accession: string; thread_id?: string; scenario_variant?: string }) {
  // Chromium does not retain fetch SSE bodies for Network.getResponseBody.
  // Tee only the next real PACS response; the cockpit consumes the original stream.
  await sidebar.evaluate(() => {
    const w: StreamWindow = window;
    const fetch = w.fetch;
    w.fetch = async (...args) => {
      const response = await fetch.apply(w, args);
      if (new URL(response.url).pathname === '/r/v1/pacs-agent/turn') {
        w.fetch = fetch;
        w.turnBody = response.clone().text();
      }
      return response;
    };
  });
  const [response] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/r/v1/pacs-agent/turn')),
    submit(sidebar, text),
  ]);
  expect(response.status()).toBe(200);
  expect(response.request().postDataJSON()).toMatchObject({ text, origin: 'typed', ...subject });
  expect(response.headers()['content-type']).toContain('text/event-stream');
  await expect.poll(() => sidebar.evaluate(() => Boolean((window as StreamWindow).turnBody))).toBe(true);
  const body = await sidebar.evaluate(async () => {
    const w: StreamWindow = window;
    const body = await w.turnBody;
    delete w.turnBody;
    return body;
  });
  const data = /^event: result\r?\ndata: (.+)$/m.exec(body ?? '');
  if (!data) throw new Error('PACS stream ended without a result');
  return JSON.parse(data[1]) as PacsTurn;
}

function verified(result: PacsTurn) {
  expect(result.ok, JSON.stringify(result.error)).toBe(true);
  expect(result.grounding_gate).toBe('UNLOCKED');
  expect(result.provenance).toMatchObject({ model: MODEL, provider: 'openai', from_replay: false });
  return result;
}

// Reuse no previous run's approvals, milestone journal, or signed report. Only
// press Reset if the switcher reused an existing thread rather than creating one.
async function selectCase(page: Page, id: keyof typeof accession) {
  const chosen = page.getByTestId(`stage-case-${id}`);
  const [lookup] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'GET', '/v1/threads') &&
      new URL(r.url()).searchParams.get('accession') === accession[id] && r.frame() === page.mainFrame()),
    chosen.click(),
  ]);
  const { threads } = await json<{ threads: { state: string }[] }>(lookup);
  await expect(page.locator('.stage-status')).toHaveText(`Case ${id.toUpperCase()} ready`);
  if (threads.some(t => !['CLOSED', 'EXPIRED'].includes(t.state))) {
    const [created] = await Promise.all([
      page.waitForResponse(r => isResponse(r, 'POST', '/v1/threads')),
      button(page, 'Reset').click(),
    ]);
    const { thread_id } = await json<{ thread_id: string }>(created, 201);
    await expect(page.getByRole('link', { name: 'Clinician', exact: true })).toHaveAttribute('href', new RegExp(thread_id));
  }
  const url = await page.getByRole('link', { name: 'Clinician', exact: true }).getAttribute('href');
  const tid = new URL(url!).searchParams.get('thread_id');
  if (!tid) throw new Error('Stage did not bind the case to a thread');
  const frame = page.frameLocator(pacs);
  const study = new URL((await page.locator(pacs).getAttribute('src'))!).searchParams.get('StudyInstanceUIDs')!;
  await expect(frame.locator('html')).toHaveAttribute('data-openpacs-study-ready', study);
  const sidebar = frame.getByTestId('openpacs-sidebar');
  await expect(sidebar.getByText('Waiting for activity.', { exact: true })).toBeAttached();
  return { tid, study, sidebar, wire: page.locator('section.stage-wire') };
}

async function idlePatient(page: Page) {
  await expect(page.getByTestId('stage-patient-idle')).toContainText('Patient Portal Idle -- Clinical team coordinating first');
  await expect(page.locator('iframe[title="Patient Care Portal"]')).toHaveCount(0);
}

async function liveRow(row: Locator) {
  await expect(row.locator('.wire-verified')).toHaveText('Verified signature', live);
  await expect(row.locator('.wire-engine')).toHaveText(/^gpt-6\.2-sol · \d+ms$/, live);
}

// The frozen thread projection deliberately excludes clock_offset_seconds.
// Read the local compose relay's own DB connection, without copying credentials.
function clockOffset(tid: string) {
  const container = execFileSync('docker', ['ps', '-q', '--filter', 'label=com.docker.compose.service=relay',
    '--filter', `publish=${new URL(env.relayUrl).port}`], { encoding: 'utf8' }).trim();
  expect(container).toMatch(/^[a-f0-9]{12,64}$/);
  const value = execFileSync('docker', ['exec', container, 'python', '-c',
    'import sys; from hilum.relay import db\nwith db.connect() as c:\n print(c.execute(' +
    '"SELECT clock_offset_seconds FROM threads WHERE thread_id=%s", [sys.argv[1]]).fetchone()["clock_offset_seconds"])',
    tid], { encoding: 'utf8' }).trim();
  expect(value).toMatch(/^-?\d+$/);
  return Number(value);
}

test.use({ viewport: { width: 1600, height: 960 }, trace: 'off' });
test.beforeEach(async ({ request }) => {
  test.setTimeout(150_000);
  expect(await activeDemoMode(request)).toBe('live');
});

test('typed PACS selection, cine, single Undo, US modality block and verified WADO navigation', async ({ page }) => {
  await Promise.all([
    page.waitForResponse(r => isResponse(r, 'GET', '/v1/threads') &&
      new URL(r.url()).searchParams.get('accession') === CASE_A.accession),
    openStudy(page, CASE_A.accession),
  ]);
  const sidebar = page.getByTestId('openpacs-sidebar');
  await sidebar.getByRole('tab', { name: 'Assistant' }).click();
  const original = await viewport(sidebar);
  await submit(sidebar, 'Liver window');
  await expect(sidebar.getByRole('alert')).toContainText('INVALID_PARAMS');
  await expect(button(sidebar, 'Undo')).toHaveCount(0);
  expect(await viewport(sidebar)).toEqual(original);

  const selected = verified(await readTurn(page, sidebar, 'open the right great saphenous vein', { accession: CASE_A.accession }));
  const series = selected.commands.find(c => c.command === 'selectSeries')?.params.series_instance_uid;
  expect(series).toBeTruthy();
  const study = new URL(page.url()).searchParams.get('StudyInstanceUIDs');
  const qido = await json<Record<string, { Value: (number | string)[] }>[]>(await page.request.get(
    `${env.viewerUrl}/dicom-web/studies/${study}/series`, { headers: { Accept: 'application/dicom+json' } }));
  const metadata = qido.find(row => row['0020000E'].Value[0] === series);
  expect(Number(metadata?.['00200011'].Value[0])).toBe(2);
  expect(metadata?.['0008103E'].Value[0]).toMatch(/R great saphenous/i);
  await expect.poll(() => viewport(sidebar)).toMatchObject({ series_instance_uid: series, slice_count: 100 });
  const before = await viewport(sidebar);
  const cine = verified(await readTurn(page, sidebar, 'go and scroll through that series', { accession: CASE_A.accession }));
  expect(cine.cine_plan.frames).toHaveLength(100);
  const frames = new Set<number>();
  await expect.poll(async () => {
    const { frame1 } = await viewport(sidebar);
    if (frame1 > 1 && frame1 < 100) frames.add(frame1);
    return frames.size;
  }, { intervals: [75] }).toBeGreaterThanOrEqual(2);
  await expect.poll(() => viewport(sidebar), live).toMatchObject({ frame1: 100, undo: before.undo + 1 });
  await button(sidebar, 'Undo').click();
  await expect.poll(() => viewport(sidebar)).toEqual(before);

  await page.goto(`${env.clinicianUrl}/stage`);
  const d = await selectCase(page, 'd');
  const visual = verified(await readTurn(page, d.sidebar, 'scroll to the liver observation', { accession: accession.d, thread_id: d.tid }));
  expect(visual.provenance.metadata_source).toBe('dicomweb');
  const jump = visual.commands.find(c => c.command === 'jumpToSlice');
  const tile = visual.candidate_thumbnails.find(t => t.sop_instance_uid === jump?.params.sop_instance_uid && t.frame1 === jump?.params.frame);
  if (!tile) throw new Error('No inspected candidate matches the selected SOP and frame');
  expect(tile.media_type).toBe('image/png');
  expect(tile.label).toMatch(/^Candidate region at slice \d+, for radiologist review$/);
  const image = d.sidebar.getByRole('img', { name: tile.label, exact: true }).first();
  await expect(image).toBeVisible();
  await expect(image).toHaveCSS('max-height', '56px');
  expect(await image.evaluate((img: HTMLImageElement, bytes) =>
    img.naturalWidth > 1 && img.currentSrc === 'data:image/png;base64,' + bytes, tile.data_b64)).toBe(true);
  const wado = await page.request.get(`${env.viewerUrl}/dicom-web/studies/${d.study}/series/${tile.series_instance_uid}` +
    `/instances/${tile.sop_instance_uid}/frames/${tile.frame1}/rendered?viewport=512,512`, { headers: { Accept: 'image/png' } });
  expect(wado.status()).toBe(200);
  expect(wado.headers()['content-type']).toContain('image/png');
  expect((await wado.body()).equals(Buffer.from(tile.data_b64, 'base64')), 'tile bytes match WADO-RS').toBe(true);
  await expect.poll(() => viewport(d.sidebar)).toMatchObject({
    series_instance_uid: tile.series_instance_uid, sop_instance_uid: tile.sop_instance_uid, frame1: tile.frame1,
  });
  const token = await devLogin(page.request, env.clinicianParty);
  for (const [service, prefix] of [[env.radAgentUrl, 'r'], [env.provAgentUrl, 'pr']]) {
    const traces = await json<{ thread_id: string; traces: { tool_name: string; status: string }[] }>(
      await page.request.get(`${service}/${prefix}/v1/threads/${d.tid}/traces`, { headers: bearer(token) }));
    expect(traces.thread_id).toBe(d.tid);
    expect(JSON.stringify(traces).includes('data_b64'), `${prefix} trace contains raw image field`).toBe(false);
    if (prefix === 'r') expect(traces.traces).toContainEqual(expect.objectContaining({ tool_name: 'inspect_series_frames', status: 'OK' }));
  }
});

test('stage keeps PACS open; live acute location check, narrative +10m and confirmed report timeline', async ({ page }) => {
  await page.goto(`${env.clinicianUrl}/stage`);
  await expect(page.locator('.stage-grid')).toHaveCSS('display', 'flex');
  await expect(page.locator('.stage-grid > section.stage-wire:nth-child(2)')).toBeVisible();
  expect((await page.locator(pacs).boundingBox())!.width).toBeGreaterThanOrEqual(660);
  await expect(page.frameLocator(pacs).getByTestId('openpacs-sidebar')).toBeVisible();
  const { tid, sidebar, wire } = await selectCase(page, 'b');
  await idlePatient(page);
  const token = await devLogin(page.request, env.clinicianParty);
  await button(wire, 'Rad <-> Tech').click();
  const tech = wire.locator('li.side-tech[data-lane="rad-tech"]').filter({ hasText: /ED CT Bay 2/i });
  await liveRow(tech);
  await liveRow(wire.locator('li.side-rad[data-lane="rad-tech"]').filter({ has: page.locator('.wire-bubble') }).first());
  const messages = await getMessages(page.request, token, tid);
  const answer = messages.find(m => m.type === 'answer' && m.sender.role === 'technologist');
  expect(answer?.sender).toMatchObject({ actor_type: 'agent', participant_id: 'technologist-agent' });
  expect(answer?.body.context_items?.flatMap(i => i.fhir_refs)).toContain('Observation/syn-obs-b-patient-location');
  expect(messages.find(m => m.message_id === answer?.in_reply_to)).toMatchObject({
    type: 'question', sender: { participant_id: 'radiologist-agent' },
  });
  expectEd25519(answer!);
  await button(wire, 'All').click();
  const before = clockOffset(tid);
  const [warped] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/v1/demo/time-warp')),
    button(page.getByTestId('time-warp-bar'), '+10m').click(),
  ]);
  const reminder = await json<{ thread_id: string; milestone: string; reminder_message_id: string }>(warped);
  expect(reminder).toMatchObject({ thread_id: tid, milestone: '+10m' });
  await expect(wire.locator('[data-prompt-kind="acute_10m"]')).toContainText('Wait 5 more minutes', live);
  expect((await getMessages(page.request, token, tid)).some(m => m.type === 'proposal' && m.in_reply_to === reminder.reminder_message_id)).toBe(true);
  expect(clockOffset(tid)).toBe(before);
  const thread = await json<{ state: string }>(await page.request.get(`${env.relayUrl}/v1/threads/${tid}`, { headers: bearer(token) }));
  expect(['EXPIRED', 'CLOSED']).not.toContain(thread.state);

  await sidebar.getByRole('tab', { name: 'Report' }).click();
  const report = sidebar.getByRole('tabpanel', { name: 'Report' });
  await button(report, 'Zoop into Report').click();
  const confirmation = sidebar.locator('.approval').filter({ hasText: 'Insert into report?' });
  const text = await confirmation.getByText(/^Clinical communication summary/).innerText();
  await button(confirmation, 'Insert').click();
  const inserted = report.getByText(text, { exact: true });
  await expect(inserted).toBeVisible();
  // Keep the Report tab mounted and wait beyond its 2.5s refresh, not just for the insert render.
  const confirmedAt = Date.now();
  await page.waitForResponse(r => isResponse(r, 'GET', `/v1/threads/${tid}/messages`) &&
    r.frame().url().startsWith(env.viewerUrl) && Date.now() - confirmedAt > 3000, { timeout: 10_000 });
  await expect(inserted).toBeVisible();
});

test('incidental follow-up buffers the radiology decision and signs only the selected MRI for scheduling', async ({ page }) => {
  await page.goto(`${env.clinicianUrl}/stage`);
  const { tid, sidebar, wire } = await selectCase(page, 'c');
  await idlePatient(page);
  await button(page, 'Reading Study').click();
  const phone = page.frameLocator('iframe[title="Clinician Mobile EHR"]');
  await sidebar.getByRole('tab', { name: 'Report' }).click();
  const [check] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', `/r/v1/threads/${tid}/forgotten-doc-check`)),
    button(sidebar, 'Sign report').click(),
  ]);
  expect(check.request().postDataJSON()).toEqual({ communication_documented: false });
  expect(await json(check)).toMatchObject({ needed: false });
  await expect(sidebar.getByRole('heading', { name: 'Signed report' })).toBeVisible();
  await phone.getByRole('tab', { name: 'Action' }).click();
  const consult = phone.locator('[data-prompt-kind="incidental_provider"]').getByRole('button', { name: /Not sure which protocol -- check with Radiology/i });
  await expect(consult).toBeVisible(live);
  const count = async () => Number(/\| (\d+) background/.exec(await page.getByTestId('stage-counter').innerText())?.[1]);
  const before = await count();
  const extraConsults: string[] = [];
  page.on('request', r => { if (r.url().endsWith('/consult-radiology')) extraConsults.push(r.method()); });
  await consult.click();
  await expect(wire.locator('[data-prompt-kind="incidental_rad_protocol"]')).toContainText('Held until', live);
  await expect.poll(count).toBeGreaterThan(before);
  await liveRow(wire.locator('li').filter({ has: page.locator('[data-prompt-kind="incidental_rad_protocol"]') }));
  expect(extraConsults).toEqual([]);
  await button(page, 'Between Studies').click();
  const protocol = wire.getByTestId('between-studies-reveal').locator('[data-prompt-kind="incidental_rad_protocol"]');
  await protocol.getByRole('button', { name: /without IV contrast, chemical-shift adrenal protocol/i }).click();
  const sign = button(phone.locator('[data-prompt-kind="provider_sign_recommended_order"]'), 'Sign order');
  await expect(sign).toBeVisible(live);
  await phone.getByRole('tab', { name: 'Alert', exact: true }).click();
  const ack = button(phone, 'Acknowledge Receipt');
  if (await ack.isVisible()) await ack.click();
  await phone.getByRole('tab', { name: 'Action' }).click();
  const [signed] = await Promise.all([actionResponse(page, 'approve'), sign.click()]);
  const receipt = await json<{ fhir_version_ref: string }>(signed, 202);
  expect(signed.request().postDataJSON()).toMatchObject({ thread_id: tid, gate_type: 'order_draft', subject_hash: expect.stringMatching(SHA256) });
  expect(receipt.fhir_version_ref).toMatch(/^ServiceRequest\/[\w.-]+\/_history\/[\w.-]+$/);
  const order = await json(await page.request.get(`${env.hapiUrl}/${receipt.fhir_version_ref}`));
  expect(order).toMatchObject({ status: 'active', intent: 'order', subject: { reference: 'Patient/syn-patient-casec' },
    code: { coding: expect.arrayContaining([expect.objectContaining({ system: 'http://loinc.org', code: '30668-8' })]) } });
  const scheduling = wire.getByTestId('scheduler-preauth-card');
  await expect(scheduling).toContainText('Same-Day FOV Exam Consolidation', live);
  await liveRow(wire.locator('li.side-scheduler').filter({ has: page.getByTestId('scheduler-preauth-card') }));
  const messages = await getMessages(page.request, await devLogin(page.request, env.clinicianParty), tid);
  expect(messages.filter(m => m.type === 'order_draft').map(m => m.body.order_key)).toEqual(['adrenal_mri_chemical_shift']);
  expect(messages).toContainEqual(expect.objectContaining({
    type: 'proposal', sender: expect.objectContaining({ participant_id: 'navigator-agent' }),
    body: expect.objectContaining({ details: expect.objectContaining({ prompt_kind: 'scheduler_slot_preauth' }) }),
  }));
  const consultation = messages.find(m => m.type === 'question' && m.sender.role === 'ordering_provider' && m.sender.actor_type === 'agent');
  expect(consultation).toBeDefined();
  expect(messages).toContainEqual(expect.objectContaining({
    type: 'proposal', in_reply_to: consultation!.message_id, sender: expect.objectContaining({ participant_id: 'radiologist-agent' }),
  }));
  await idlePatient(page);
});

test('outside oncology history is isolated to 3A; first-contact draft hold and callback reminder in 3B', async ({ page }) => {
  await page.goto(`${env.clinicianUrl}/stage`);
  const { tid, sidebar, wire } = await selectCase(page, 'd');
  const question = 'Does this patient have any history of cancer or outside oncology reports?';
  const outside = ['DiagnosticReport/syn-dr-d-outside-onc', 'DocumentReference/syn-doc-d-outside-onc'];
  async function askVariant(variant: '3A' | '3B') {
    const [responses] = await Promise.all([
      Promise.all(['r', 'pr'].map(prefix => page.waitForResponse(r => isResponse(r, 'POST', `/${prefix}/v1/demo/scenario-variant`)))),
      page.getByRole('button', { name: new RegExp(`^${variant}:`) }).click(),
    ]);
    const [rad, provider] = responses;
    expect(rad.status()).toBe(200);
    expect(provider.status()).toBe(200);
    expect(rad.request().postDataJSON()).toEqual({ thread_id: tid, accession: accession.d, variant, policy_preset: 'ACR' });
    expect(provider.request().postDataJSON()).toEqual({ thread_id: tid, scenario_variant: variant });
    return readTurn(page, sidebar, question, { accession: accession.d, thread_id: tid, scenario_variant: variant });
  }
  const known = await askVariant('3A');
  // Keep the 3B isolation and callback checks independent of a refused 3A turn.
  expect.soft(known, 'verified outside oncology comparison').toMatchObject({
    ok: true, grounding_gate: 'UNLOCKED', provenance: { model: MODEL, provider: 'openai', from_replay: false },
    cited_refs: expect.arrayContaining(outside),
  });
  if (known.commands.some(c => c.command === 'openpacs.reportInsert'))
    await button(sidebar.locator('.approval'), 'Cancel').click();
  const current = verified(await askVariant('3B'));
  expect(current.cited_refs.filter(ref => outside.includes(ref))).toEqual([]);
  expect(current.cited_refs).toContain('ImagingStudy/syn-img-d001');
  await expect(sidebar.locator('.agent-turn')).toContainText(current.reply_text);
  expect(current.reply_text).toMatch(/\b(?:no|not|without|negative|never|doesn.t|isn.t)\b[^.!?]{0,160}\b(?:cancer|malignan\w*|oncolog\w*|metasta\w*)/i);
  const hold = current.proposed_actions.find(a => a.kind === 'hold_in_draft');
  if (!hold) throw new Error('No clinician-reviewed hold proposed for first-contact case');
  await button(sidebar.locator('.proposed-actions'), hold.label).click();
  await sidebar.getByRole('tab', { name: 'Report' }).click();
  await expect(button(sidebar, 'Hold in draft')).toHaveAttribute('aria-pressed', 'true');
  await expect(button(sidebar, 'Sign report')).toBeDisabled();
  await expect(sidebar.getByText('Held in draft -- awaiting clinician contact', { exact: true })).toBeVisible();
  const [warp] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/v1/demo/time-warp')),
    button(page.getByTestId('time-warp-bar'), 'Callback 1-3 PM').click(),
  ]);
  expect(warp.status()).toBe(200);
  expect(warp.request().postDataJSON()).toMatchObject({ thread_id: tid, milestone: '+3h', outcome_hint: 'callback_window' });
  const callback = wire.getByTestId('callback-reminder-card');
  for (const fact of ['555-0198', 'Leonard', 'SYN-MRN-000004', '1:00-3:00 PM']) await expect(callback).toContainText(fact, live);
  await idlePatient(page);
});
