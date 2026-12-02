import { openStage, reloadCase, resetCase, chooseCase, chooseVariant, startEpisode, assertNoEpisodeWrites } from './stage-episode.cjs';
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { withDemoPopover } from './stage-demo.cjs';
import { expect, test, type FrameLocator, type Locator, type Page } from '@playwright/test';
import { REPLAY_BADGE } from '../../apps/shared/clinical-strings';
import {
  actionResponse, activeDemoMode, bearer, CASE_A, devLogin, env, expectEd25519, expectPartnerClosed, getMessages,
  isResponse, json, openPartnerSidebar, openStudy, SHA256,
} from './helpers';

const MODEL = 'gpt-6.2-sol';
const live = { timeout: 45_000 };
const pacs = 'iframe[title="OpenPACS Viewer"]';
const accession = { a: CASE_A.accession, b: 'SYN-ACC-B001', c: 'SYN-ACC-C001', d: 'SYN-ACC-D002' } as const;
const button = (root: Locator | FrameLocator | Page, name: string) =>
  root.getByRole('button', { name, exact: true });

let mode: 'live' | 'replay' = 'live';

type Frame = { sop_instance_uid: string; frame1: number };
type Pane = Frame & { series_instance_uid: string; slice_count: number; voi: object | null };
type Tile = Frame & { series_instance_uid: string; data_b64: string; media_type: string; label: string };
type ProposedAction = {
  id?: string;
  kind: string;
  label: string;
  text?: string;
  gate_type?: string;
  subject_hash?: string;
  source_refs?: string[];
  subject?: { version: number; study_instance_uid: string; text: string; source_refs: string[] };
};
type PacsTurn = {
  ok: boolean; error?: { code: string; message: string }; grounding_gate: string;
  provenance: { provider: string; model: string; from_replay: boolean; metadata_source: string };
  commands: { command: string; params: { series_instance_uid?: string; sop_instance_uid?: string; frame?: number } }[];
  cine_plan: { frames: Frame[] }; candidate_thumbnails: Tile[]; cited_refs: string[]; reply_text: string;
  proposed_actions: ProposedAction[];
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
  if (mode === 'replay') {
    expect(result.provenance.from_replay).toBe(true);
  } else {
    expect(result.provenance).toMatchObject({ model: MODEL, provider: 'openai', from_replay: false });
  }
  return result;
}

async function checkDispatchRecipients(page: Page, sidebar: Locator) {
  for (const [text, patient] of [
    ['patient has a dvt', true],
    ['patient has a DVT, notify the provider', true],
    ['acute right popliteal DVT, notify only the provider; do not contact the patient', false],
    ['there is an acute right popliteal DVT, notify the provider and patient', true],
  ] as const) {
    const result = verified(await readTurn(page, sidebar, text, { accession: CASE_A.accession }));
    expect(result.proposed_actions.filter(action => action.kind === 'dispatch_finding')).toEqual([
      expect.objectContaining({ notify_provider: true, notify_patient: patient, human_confirmation_required: true }),
    ]);
    const card = sidebar.getByTestId('finding-dispatch-confirm');
    await expect(card).toHaveCount(1);
    await expect(card.getByRole('heading', { name: 'Confirm Finding Notification' })).toBeVisible();
    await expect(card).toContainText('Maribel Rivera · MRN SYN-MRN-000001 · DOB 03/14/1958');
    await expect(card).not.toContainText(/SYN-ACC-|Include Patient Check-In/);
    await expect(card.getByRole('checkbox')).toHaveCount(0);
    const summary = card.getByRole('textbox', { name: 'Finding', exact: true });
    await expect(summary).toBeEditable();
    const finding = await summary.inputValue();
    expect(finding).toMatch(/DVT|deep vein thrombosis/i);
    expect(finding).not.toMatch(/as stated|radiologist|notify|SYN-ACC-/i);
    expect(finding.length).toBeLessThanOrEqual(160);
    await expect(card.getByText('Patient Check-In: Included automatically', { exact: true })).toHaveCount(0);
    assertNoEpisodeWrites(page);
    await card.getByTestId('cancel-finding-dispatch').click();
    await expect(card).toBeHidden();
  }
}

async function checkProactiveFinding(
  page: Page,
  sidebar: Locator,
  acc: string,
  text: string,
  pattern: RegExp,
  patient: boolean,
) {
  const result = verified(await readTurn(page, sidebar, text, { accession: acc }));
  expect(result.proposed_actions.filter(action => action.kind === 'dispatch_finding')).toEqual([
    expect.objectContaining({ notify_provider: true, notify_patient: patient, human_confirmation_required: true }),
  ]);
  const card = sidebar.getByTestId('finding-dispatch-confirm');
  await expect(card).toHaveCount(1);
  await expect(card.getByRole('heading', { name: 'Confirm Finding Notification' })).toBeVisible();
  await expect(card.getByText('Patient Check-In: Included automatically', { exact: true })).toHaveCount(0);
  const summary = card.getByRole('textbox', { name: 'Finding', exact: true });
  await expect(summary).toBeEditable();
  expect(await summary.inputValue()).toMatch(pattern);
  assertNoEpisodeWrites(page);
  await card.getByTestId('cancel-finding-dispatch').click();
  await expect(card).toBeHidden();
}

async function selectCase(page: Page, id: keyof typeof accession) {
  const replayBadge = page.getByTestId('stage-replay-badge');
  if (mode === 'replay') await expect(replayBadge).toHaveText(REPLAY_BADGE);
  else await expect(replayBadge).toHaveCount(0);
  const view = await chooseCase(page, id);
  return startEpisode(page, id, view);
}

async function idlePatient(page: Page) {
  await expect(page.getByTestId('stage-patient-idle')).toContainText('Patient Portal Idle · Clinical team coordinating first');
  await expect(page.locator('iframe[title="Patient Care Portal"]')).toHaveCount(0);
  await withDemoPopover(page, async () => {
    const links = page.locator('.stage-links');
    await expect(links.getByRole('link', { name: 'Patient', exact: true })).toHaveCount(0);
    await expect(links.locator('[aria-disabled="true"]')).toHaveText('Patient');
  });
}

async function liveRow(row: Locator) {
  await expect(row.locator('.wire-verified')).toHaveText('Verified Signature', live);
  await expect(row.locator('.wire-unverified')).toHaveCount(0);
  await expect(row.locator('.wire-engine')).toHaveCount(0);
}

// The frozen thread projection deliberately excludes clock_offset_seconds.
// Read the local compose relay's own DB connection, without copying credentials.
function clockOffset(tid: string) {
  const url = new URL(env.relayUrl);
  const port = url.port || (url.protocol === 'https:' ? '443' : '80');
  const containers = execFileSync('docker', ['ps', '-q', '--filter', 'label=com.docker.compose.service=relay',
    '--filter', `publish=${port}`], { encoding: 'utf8' }).trim().split(/\r?\n/).filter(Boolean);
  expect(containers, `Expected one relay container publishing port ${port}`).toHaveLength(1);
  const [container] = containers;
  expect(container).toMatch(/^[a-f0-9]{12,64}$/);
  const value = execFileSync('docker', ['exec', container, 'python', '-c',
    'import sys; from hilum.relay import db\nwith db.connect() as c:\n print(c.execute(' +
    '"SELECT clock_offset_seconds FROM threads WHERE thread_id=%s", [sys.argv[1]]).fetchone()["clock_offset_seconds"])',
    tid], { encoding: 'utf8' }).trim();
  expect(value).toMatch(/^-?\d+$/);
  return Number(value);
}

test.use({ viewport: { width: 1600, height: 960 }, trace: 'retain-on-failure' });
test.beforeEach(async ({ request }) => {
  test.setTimeout(150_000);
  mode = await activeDemoMode(request);
});

test('typed PACS selection, cine, single Undo, US modality block and verified WADO navigation', async ({ page }) => {
  await openStudy(page, CASE_A.accession);
  await expectPartnerClosed(page);
  const [, sidebar] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'GET', '/v1/threads') &&
      new URL(r.url()).searchParams.get('accession') === CASE_A.accession),
    openPartnerSidebar(page, CASE_A.accession),
  ]);
  await sidebar.getByRole('tab', { name: 'Assistant' }).click();
  const original = await viewport(sidebar);
  await submit(sidebar, 'Liver window');
  await expect(sidebar.getByRole('alert')).toHaveText('CT windows are unavailable on ultrasound');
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

  const beforePop = await viewport(sidebar);
  const popCine = verified(await readTurn(page, sidebar, 'open right popliteal vein images', { accession: CASE_A.accession }));
  const popSeries = popCine.commands.find(c => c.command === 'selectSeries')?.params.series_instance_uid;
  expect(popSeries).toBeTruthy();
  const popMeta = qido.find(row => row['0020000E'].Value[0] === popSeries);
  expect(Number(popMeta?.['00200011'].Value[0])).toBe(4);
  expect(popMeta?.['0008103E'].Value[0]).toMatch(/R popliteal vein/i);
  expect(popCine.cine_plan.frames).toHaveLength(104);
  const popFrames = new Set<number>();
  await expect.poll(async () => {
    const state = await viewport(sidebar);
    if (state.series_instance_uid === popSeries && state.frame1 > 1) popFrames.add(state.frame1);
    return state.series_instance_uid === popSeries && state.slice_count === 104 && popFrames.size >= 2;
  }, { intervals: [75], timeout: 20_000 }).toBe(true);
  await expect(page.locator('[data-cy="viewport-overlay-top-left"]')).toContainText('RIGHT POPLITEAL VEIN, COMPRESSION');
  const stopPop = button(sidebar, 'Stop');
  if (await stopPop.isVisible()) await stopPop.click();
  await expect(sidebar.locator('.cine')).toHaveCount(0);
  await expect.poll(() => viewport(sidebar), live).toMatchObject({ undo: beforePop.undo + 1 });
  await button(sidebar, 'Undo').click();
  await expect.poll(() => viewport(sidebar)).toEqual(beforePop);

  await openStage(page, `${env.clinicianUrl}/stage`);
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

test('open Reading Partner follows A, B, C, D and 3B without starting a thread', async ({ page }) => {
  // At this width an accidental launcher-to-Stage handoff would open the feed drawer.
  await page.setViewportSize({ width: 1440, height: 900 });
  let view = await openStage(page, `${env.clinicianUrl}/stage`);
  const feed = page.getByRole('navigation', { name: 'Stage panes' }).getByTestId('stage-wire-pill');
  for (const id of ['a', 'b', 'c', 'd', '3B'] as const) {
    if (id === '3B') view = await chooseVariant(page, '3B');
    else if (id !== 'a') view = await chooseCase(page, id);
    const { sidebar, frame } = view;
    const launcher = id === '3B' ? frame.getByTestId('openpacs-partner-launcher') : await expectPartnerClosed(frame);
    if (id !== '3B') await launcher.click();
    await expect(launcher).toHaveAttribute('aria-expanded', 'true');
    await expect(sidebar).toBeVisible();
    await expect(sidebar).toHaveAttribute('data-accession', accession[id === '3B' ? 'd' : id]);
    await sidebar.getByRole('tab', { name: 'Report' }).click();
    if (id === 'a') {
      await frame.locator('[data-cy="side-panel-header-right"]').click();
      await expect(launcher).toHaveAttribute('aria-expanded', 'false');
    }
    await launcher.click();
    await expect(launcher).toHaveAttribute('aria-expanded', 'true');
    await expect(sidebar.getByRole('tab', { name: 'Assistant' })).toHaveAttribute('aria-selected', 'true');
    await expect(sidebar.locator('#openpacs-input')).toBeFocused();
    if (id === 'a') {
      await launcher.click();
      await expect(launcher).toHaveAttribute('aria-expanded', 'false');
      await expect(sidebar).toBeHidden();
      await launcher.click();
      await expect(launcher).toHaveAttribute('aria-expanded', 'true');
      await expect(sidebar).toBeVisible();
      await expect(sidebar.locator('#openpacs-input')).toBeFocused();
    }
    await expect(sidebar.getByRole('tabpanel', { name: 'Assistant' }).locator('article')).toHaveCount(0);
    await expect(sidebar.getByTestId('finding-dispatch-confirm')).toHaveCount(0);
    await expect(feed).toHaveAttribute('aria-pressed', 'false');
    await expect(page.frameLocator('iframe[title="Clinician Mobile EHR"]').getByTestId('stage-wire-pill')).toHaveCount(0);
    if (id === 'a') {
      await checkDispatchRecipients(page, sidebar);
      await expect(sidebar.locator('.agent-turn')).toBeVisible();
    } else if (id === 'b') {
      await checkProactiveFinding(page, sidebar, accession.b, 'patient has an acute saddle PE', /PE|pulmonary embolism/i, false);
    } else if (id === 'c') {
      await checkProactiveFinding(page, sidebar, accession.c, 'patient has an indeterminate right adrenal nodule', /adrenal|nodule/i, false);
    } else if (id === 'd') {
      await frame.getByTestId('openpacs-more-menu').click();
      await frame.getByTestId('openpacs-send-finding-fallback').click();
      await expect(sidebar.getByTestId('finding-dispatch-confirm')).toBeVisible();
    }
    assertNoEpisodeWrites(page);
  }
  // Leave the final confirmation open while checking the full browser request history.
  await view.frame.getByTestId('openpacs-more-menu').click();
  await view.frame.getByTestId('openpacs-send-finding-fallback').click();
  await expect(view.frame.getByTestId('finding-dispatch-confirm')).toContainText('Leonard Alvarez');
  assertNoEpisodeWrites(page);
});

test('stage keeps PACS open; live acute location check, narrative +10m and confirmed report timeline', async ({ page }) => {
  await openStage(page, `${env.clinicianUrl}/stage`);
  await expect(page.locator('.stage-grid')).toHaveCSS('display', 'flex');
  await expect(page.locator('.stage-grid > section.stage-wire:nth-child(2)')).toBeVisible();
  expect((await page.locator(pacs).boundingBox())!.width).toBeGreaterThanOrEqual(660);
  await expectPartnerClosed(page.frameLocator(pacs));
  const { tid, sidebar, wire } = await selectCase(page, 'b');
  await idlePatient(page);
  const token = await devLogin(page.request, env.clinicianParty);
  const threadsBefore = (await json<{ threads: { thread_id: string }[] }>(
    await page.request.get(`${env.relayUrl}/v1/threads?accession=${accession.b}`, { headers: bearer(token) }))).threads.length;
  const orphanCheckin = await page.request.post(
    `${env.patientGatewayUrl}/p/v1/demo/active-checkin?case=b&thread_id=${encodeURIComponent(tid)}`);
  expect(orphanCheckin.status()).toBe(409);
  expect(JSON.stringify(await orphanCheckin.json())).toMatch(/"NOT_ENROLLED"/);
  const threadsAfter = (await json<{ threads: { thread_id: string }[] }>(
    await page.request.get(`${env.relayUrl}/v1/threads?accession=${accession.b}`, { headers: bearer(token) }))).threads.length;
  expect(threadsAfter).toBe(threadsBefore);

  await expect(wire.getByRole('group', { name: 'Conversation lanes' })).toBeHidden();
  await expect(wire.locator('.wire-breakthrough strong')).toHaveText('Critical');
  const tech = wire.locator('li.side-tech[data-lane="rad-tech"]').filter({ hasText: /ED CT Bay 2/i });
  await liveRow(tech);
  await liveRow(wire.locator('li.side-rad[data-lane="rad-tech"]').filter({ has: page.locator('.wire-bubble') }).first());
  await expect(wire.getByTestId('wire-signature-summary')).toContainText(/\d+ of \d+ signatures verified/, live);
  const messages = await getMessages(page.request, token, tid);
  const answer = messages.find(m => m.type === 'answer' && m.sender.role === 'technologist');
  expect(answer?.sender).toMatchObject({ actor_type: 'agent', participant_id: 'technologist-agent' });
  expect(answer?.body.context_items?.flatMap(i => i.fhir_refs)).toContain('Observation/syn-obs-b-patient-location');
  expect(messages.find(m => m.message_id === answer?.in_reply_to)).toMatchObject({
    type: 'question', sender: { participant_id: 'radiologist-agent' },
  });
  expectEd25519(answer!);
  await expect(wire.locator('[data-prompt-kind="acute_location"]').first()).toBeVisible(live);
  const before = clockOffset(tid);
  const [warped] = await withDemoPopover(page, () => Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/v1/demo/time-warp')),
    button(page.getByTestId('time-warp-bar'), '+10m').click(),
  ]));
  const reminder = await json<{ thread_id: string; milestone: string; reminder_message_id: string }>(warped);
  expect(reminder).toMatchObject({ thread_id: tid, milestone: '+10m' });
  await expect(wire.locator('[data-prompt-kind="acute_10m"]')).toContainText('Wait 5 more minutes', live);
  const timer = wire.getByTestId('system-timers');
  await expect(timer).toContainText(/reminder/i);
  await expect(timer).toBeHidden();
  await expect(wire.locator('.wire-msg .wire-bubble')).not.toContainText([/^Reminder(?: ·|$)|^Timer fired(?: ·|$)|^Escalated(?: ·|$)/i]);
  const [warpedAgain] = await withDemoPopover(page, () => Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/v1/demo/time-warp')),
    button(page.getByTestId('time-warp-bar'), '+10m').click(),
  ]));
  const dupReminder = await json<{ thread_id: string; milestone: string; reminder_message_id: string; duplicate?: boolean }>(warpedAgain);
  expect(dupReminder).toMatchObject({
    thread_id: tid, milestone: '+10m', reminder_message_id: reminder.reminder_message_id, duplicate: true,
  });
  const afterWarpMessages = await getMessages(page.request, token, tid);
  expect(afterWarpMessages.filter(m => m.type === 'proposal' && m.in_reply_to === reminder.reminder_message_id)).toHaveLength(1);
  expect(clockOffset(tid)).toBe(before);
  const thread = await json<{ state: string }>(await page.request.get(`${env.relayUrl}/v1/threads/${tid}`, { headers: bearer(token) }));
  expect(['EXPIRED', 'CLOSED']).not.toContain(thread.state);

  await sidebar.getByRole('tab', { name: 'Report' }).click();
  const report = sidebar.getByRole('tabpanel', { name: 'Report' });
  await button(report, 'Document in Report').click();
  const confirmation = sidebar.locator('.approval').filter({ hasText: 'Insert into report?' });
  const text = await confirmation.getByText(/^Clinical communication summary/).innerText();
  await button(confirmation, 'Insert').click();
  const inserted = report.getByText(text, { exact: true });
  await expect(inserted).toBeVisible();
  // Keep the Report tab mounted and wait beyond its 2.5s refresh, not just for the insert render.
  const confirmedAt = Date.now();
  const viewerPort = new URL(env.viewerUrl).port;
  await page.waitForResponse(r => {
    if (!isResponse(r, 'GET', `/v1/threads/${tid}/messages`) || Date.now() - confirmedAt <= 3000) return false;
    try {
      const frameUrl = new URL(r.frame().url());
      return frameUrl.port === viewerPort && frameUrl.pathname.startsWith('/openpacs');
    } catch {
      return false;
    }
  }, { timeout: 10_000 });
  await expect(inserted).toBeVisible();

  // Seed #4b: arm +5m_snooze, then verify ordering clinician reply auto-cancels snooze and blocks re-arming.
  const armed = await json<{ thread_id: string; milestone: string }>(await page.request.post(`${env.relayUrl}/v1/demo/time-warp`, {
    headers: bearer(token),
    data: { thread_id: tid, milestone: '+5m_snooze' },
  }));
  expect(armed).toMatchObject({ thread_id: tid, milestone: '+5m_snooze' });
  await json(await page.request.post(`${env.relayUrl}/v1/human/actions`, {
    headers: bearer(token),
    data: {
      thread_id: tid, action: 'post', type: 'answer', visibility: { scope: 'clinical_only' },
      body: { text: 'Ordering team received and reviewing critical finding.' },
      idempotency_key: `e2e-snooze-reply:${tid}`,
    },
  }), 202);
  const blockedSnooze = await page.request.post(`${env.relayUrl}/v1/demo/time-warp`, {
    headers: bearer(token),
    data: { thread_id: tid, milestone: '+5m_snooze' },
  });
  expect(blockedSnooze.status()).toBe(409);
  expect(JSON.stringify(await blockedSnooze.json())).toMatch(/"SNOOZE_CANCELLED"/);
});

test('incidental follow-up buffers the radiology decision and signs only the selected MRI for scheduling', async ({ page }) => {
  await openStage(page, `${env.clinicianUrl}/stage`);
  const { tid, sidebar, wire } = await selectCase(page, 'c');
  await idlePatient(page);
  await page.getByRole('button', { name: /^Reading(?: Study)?$/ }).click();
  const phone = page.frameLocator('iframe[title="Clinician Mobile EHR"]');
  const caseCRow = phone.getByTestId('inbox-row-c');
  await expect(caseCRow).toContainText('Follow-up needed', live);
  await caseCRow.click();
  await phone.getByRole('tab', { name: 'Action' }).click();
  const consult = phone.locator('[data-prompt-kind="incidental_provider"]').getByRole('button', { name: /Not sure which protocol -- check with Radiology/i });
  await expect(consult).toBeVisible(live);
  const count = async () => {
    const counter = await page.getByTestId('stage-counter').innerText();
    const match = /(?:\|\s*(\d+)\s+background|·\s*(\d+)\s+handled)/.exec(counter);
    if (!match) throw new Error(`Missing handled count in "${counter}"`);
    return Number(match[1] ?? match[2]);
  };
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
  await expect(ack).toBeVisible();
  await ack.click();
  await phone.getByRole('tab', { name: 'Action' }).click();
  const [signed] = await Promise.all([actionResponse(page, 'approve'), sign.click()]);
  const receipt = await json<{ fhir_version_ref: string }>(signed, 202);
  expect(signed.request().postDataJSON()).toMatchObject({ thread_id: tid, gate_type: 'order_draft', subject_hash: expect.stringMatching(SHA256) });
  expect(receipt.fhir_version_ref).toMatch(/^ServiceRequest\/[\w.-]+\/_history\/[\w.-]+$/);
  for (const tab of ['Action', 'Alert']) {
    await phone.getByRole('tab', { name: tab, exact: true }).click();
    const row = phone.getByRole('tabpanel', { name: tab }).locator('[data-order-key="adrenal_mri_chemical_shift"]');
    await expect(row.getByText('Order Signed', { exact: true })).toBeVisible(live);
  }
  await sidebar.getByRole('tab', { name: 'Assistant' }).click();
  const pacsOrder = sidebar.getByRole('tabpanel', { name: 'Assistant' }).getByTestId('openpacs-order-signed');
  await expect(pacsOrder.getByText('Order Signed', { exact: true })).toBeVisible(live);
  await expect(pacsOrder).toContainText(/adrenal|MRI/i);
  const order = await json(await page.request.get(`${env.hapiUrl}/${receipt.fhir_version_ref}`));
  expect(order).toMatchObject({ status: 'active', intent: 'order', subject: { reference: 'Patient/syn-patient-casec' },
    code: { coding: expect.arrayContaining([expect.objectContaining({ system: 'http://loinc.org', code: '30668-8' })]) } });
  const scheduling = wire.getByTestId('scheduler-preauth-card');
  await expect(scheduling).toContainText(/Same-Day (?:Scan|FOV Exam) Consolidation/, live);
  await liveRow(wire.locator('li.side-scheduler').filter({ has: page.getByTestId('scheduler-preauth-card') }));
  const token = await devLogin(page.request, env.clinicianParty);
  const messages = await getMessages(page.request, token, tid);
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

  // N7: once order_signed closes the Cat 3 thread, policy presets disable and backend rejects 409 THREAD_CLOSED.
  await json(await page.request.post(`${env.relayUrl}/v1/human/actions`, {
    headers: bearer(token),
    data: {
      thread_id: tid, action: 'post', type: 'status', visibility: { scope: 'clinical_only' },
      body: { code: 'order_signed' }, idempotency_key: `e2e-casec-order-signed:${tid}`,
    },
  }), 202);
  await expect.poll(async () => (await json<{ state: string }>(
    await page.request.get(`${env.relayUrl}/v1/threads/${tid}`, { headers: bearer(token) }))).state).toBe('CLOSED');
  await withDemoPopover(page, async () => {
    const policyGroup = page.getByRole('group', { name: 'Follow-up policy preset' });
    await expect(button(policyGroup, 'Dual-Notice Safety-Net (Illustrative)')).toBeDisabled({ timeout: 10_000 });
    await expect(button(policyGroup, 'Referrer-Led Follow-Up (Illustrative)')).toBeDisabled({ timeout: 10_000 });
  });
  const closedSched = await page.request.post(`${env.provAgentUrl}/pr/v1/threads/${tid}/request-scheduling`, {
    headers: bearer(token), data: { policy_preset: 'NY' },
  });
  expect(closedSched.status()).toBe(409);
  expect(JSON.stringify(await closedSched.json())).toMatch(/"THREAD_CLOSED"/);
});

test('outside oncology history is isolated to 3A; disclosure gate, first-contact draft hold and callback reminder in 3B', async ({ page }) => {
  await openStage(page, `${env.clinicianUrl}/stage`);
  await chooseCase(page, 'd');
  const view3A = await chooseVariant(page, '3A');
  const { tid, study, sidebar, wire } = await startEpisode(page, 'd', view3A);
  const token = await devLogin(page.request, env.clinicianParty);
  const threadD = await json<{ category: number }>(
    await page.request.get(`${env.relayUrl}/v1/threads/${tid}`, { headers: bearer(token) }));
  expect(threadD.category).toBe(2);

  const question = 'Does this patient have any history of cancer or outside oncology reports?';
  const outside = ['DiagnosticReport/syn-dr-d-outside-onc', 'DocumentReference/syn-doc-d-outside-onc'];
  const known = verified(await readTurn(page, sidebar, question, { accession: accession.d, thread_id: tid, scenario_variant: '3A' }));
  expect(known.cited_refs).toEqual(expect.arrayContaining(outside));
  await expect(sidebar.locator('.agent-turn')).toContainText(known.reply_text);
  if (known.commands.some(c => c.command === 'openpacs.reportInsert'))
    await button(sidebar.locator('.approval'), 'Cancel').click();

  // Seed #1 + N12: 3A disclosure approval_request (closed 4-key 1.1.0 schema) + 409 SUBJECT_CHANGED tamper + UI approval.
  const disclosure = known.proposed_actions.find(a => a.kind === 'request_disclosure');
  if (!disclosure) throw new Error('No request_disclosure proposed action returned for Scenario 3A');
  expect(disclosure.gate_type).toBe('disclosure');
  expect(disclosure.subject_hash).toMatch(SHA256);
  expect(disclosure.source_refs).toEqual(expect.arrayContaining(outside));

  const [reqResp] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/v1/human/actions') &&
      r.request().postDataJSON()?.action === 'post' && r.request().postDataJSON()?.type === 'approval_request'),
    button(sidebar.locator('.proposed-actions'), disclosure.label).click(),
  ]);
  expect(reqResp.status()).toBe(202);
  const reqPayload = reqResp.request().postDataJSON() as {
    thread_id: string; action: string; type: string; visibility: { scope: string };
    body: { gate_type: string; target_id: string; subject_hash: string; summary: string };
  };
  expect(reqPayload).toMatchObject({
    thread_id: tid, action: 'post', type: 'approval_request', visibility: { scope: 'clinical_only' },
  });
  expect(Object.keys(reqPayload.body).sort()).toEqual(['gate_type', 'subject_hash', 'summary', 'target_id']);
  expect(reqPayload.body).toMatchObject({
    gate_type: 'disclosure',
    target_id: `disclosure:${study}`,
    subject_hash: disclosure.subject_hash,
    summary: expect.any(String),
  });
  await expect.poll(async () => {
    const msgs = await getMessages(page.request, token, tid);
    const envMsg = msgs.find(m => m.type === 'approval_request' && m.body.gate_type === 'disclosure' &&
      m.body.subject_hash === reqPayload.body.subject_hash);
    if (envMsg) expectEd25519(envMsg);
    return Boolean(envMsg);
  }).toBe(true);

  const mutatedHash = (reqPayload.body.subject_hash.startsWith('0') ? '1' : '0') + reqPayload.body.subject_hash.slice(1);
  const tamperBefore = await page.request.post(`${env.relayUrl}/v1/human/actions`, {
    headers: bearer(token),
    data: {
      thread_id: tid, action: 'approve', gate_type: 'disclosure', target_id: reqPayload.body.target_id,
      subject_hash: mutatedHash, idempotency_key: `e2e-disclosure-tamper-1:${randomUUID()}`,
    },
  });
  expect(tamperBefore.status()).toBe(409);
  expect(JSON.stringify(await tamperBefore.json())).toMatch(/"SUBJECT_CHANGED"/);

  const disclosureCard = wire.getByTestId('disclosure-gate');
  await expect(disclosureCard).toBeVisible(live);
  const approveDisclosureBtn = disclosureCard.getByTestId('approve-disclosure');
  await expect(approveDisclosureBtn).toBeEnabled();
  const [approvedResp] = await Promise.all([
    actionResponse(page, 'approve'),
    approveDisclosureBtn.click(),
  ]);
  expect(approvedResp.status()).toBe(202);
  expect(approvedResp.request().postDataJSON()).toMatchObject({
    thread_id: tid, action: 'approve', gate_type: 'disclosure',
    target_id: reqPayload.body.target_id, subject_hash: reqPayload.body.subject_hash,
  });
  await expect.poll(async () => {
    const msgs = await getMessages(page.request, token, tid);
    const approvalMsg = msgs.find(m => m.type === 'approval' && m.body.gate_type === 'disclosure' &&
      m.body.decision === 'approved' && m.body.subject_hash === reqPayload.body.subject_hash);
    if (approvalMsg) expectEd25519(approvalMsg);
    return Boolean(approvalMsg);
  }).toBe(true);
  const audit = await json<{ ok: boolean; first_broken_index: number | null }>(
    await page.request.get(`${env.relayUrl}/v1/audit/verify`, { headers: bearer(token), params: { thread_id: tid } }));
  expect(audit).toMatchObject({ ok: true, first_broken_index: null });
  await idlePatient(page);

  const tamperAfter = await page.request.post(`${env.relayUrl}/v1/human/actions`, {
    headers: bearer(token),
    data: {
      thread_id: tid, action: 'approve', gate_type: 'disclosure', target_id: reqPayload.body.target_id,
      subject_hash: mutatedHash, idempotency_key: `e2e-disclosure-tamper-2:${randomUUID()}`,
    },
  });
  expect(tamperAfter.status()).toBe(409);
  expect(JSON.stringify(await tamperAfter.json())).toMatch(/"SUBJECT_CHANGED"/);

  const view3B = await chooseVariant(page, '3B');
  const { tid: activeTid } = await startEpisode(page, 'd', view3B);
  expect(activeTid).not.toBe(tid);
  const current = verified(await readTurn(page, sidebar, question, { accession: accession.d, thread_id: activeTid, scenario_variant: '3B' }));
  expect(current.cited_refs.filter(ref => outside.includes(ref))).toEqual([]);
  expect(current.cited_refs).toContain('ImagingStudy/syn-img-d001');
  await expect(sidebar.locator('.agent-turn')).toContainText(current.reply_text);
  expect(current.reply_text).toMatch(/\b(?:no|not|without|negative|never|neither|nor|none|doesn.t|isn.t)\b[^.!?]{0,160}\b(?:cancer|malignan\w*|oncolog\w*|metasta\w*)/i);
  const hold = current.proposed_actions.find(a => a.kind === 'hold_in_draft');
  if (!hold) throw new Error('No clinician-reviewed hold proposed for first-contact case');
  await button(sidebar.locator('.proposed-actions'), hold.label).click();
  await sidebar.getByRole('tab', { name: 'Report' }).click();
  await expect(button(sidebar, 'Hold in draft')).toHaveAttribute('aria-pressed', 'true');
  await expect(button(sidebar, 'Sign report')).toBeDisabled();
  await expect(sidebar.getByText('Held in draft -- awaiting clinician contact', { exact: true })).toBeVisible();
  const [warp] = await withDemoPopover(page, () => Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', '/v1/demo/time-warp')),
    button(page.getByTestId('time-warp-bar'), 'Callback 1-3 PM').click(),
  ]));
  expect(warp.status()).toBe(200);
  expect(warp.request().postDataJSON()).toMatchObject({ thread_id: activeTid, milestone: '+3h', outcome_hint: 'callback_window' });
  const callback = wire.getByTestId('callback-reminder-card');
  for (const fact of ['555-0198', 'Leonard', 'SYN-MRN-000004', '1:00-3:00 PM']) await expect(callback).toContainText(fact, live);
  await expect.poll(async () => {
    const msgs = await getMessages(page.request, token, activeTid);
    return msgs.some(m => m.sender?.role === 'ordering_provider' && m.sender?.actor_type === 'agent');
  }, live).toBe(true);
  await idlePatient(page);

  // B6: fresh Cat 2 Beat 3 thread emits zero PT3M timer_fired escalation events during the beat.
  const finalMessages = await getMessages(page.request, token, activeTid);
  expect(finalMessages.filter(m => m.type === 'status' &&
    (m.body.code === 'timer_fired' || m.body.code === 'escalated'))).toEqual([]);

  await withDemoPopover(page, () => button(page.getByTestId('time-warp-bar'), '+6h').click());
  await expect(wire.locator('[data-prompt-kind="cancer_3b_outreach"]').first()).toBeAttached(live);
  await button(sidebar, 'Hold in draft').click();
  await button(sidebar, 'Sign report').click();
  await button(sidebar, 'Sign anyway').click();
  await expect(sidebar.getByRole('heading', { name: 'Signed report' })).toBeVisible();
  await expect(wire.locator('[data-prompt-kind="forgotten_doc"]').first()).toBeAttached(live);
});

test('all four interactive agentic chat inputs sit front-and-center above the fold at 1600x960 and 1440x900', async ({ page }) => {
  for (const vp of [{ width: 1600, height: 960 }, { width: 1440, height: 900 }]) {
    await page.setViewportSize(vp);
    if (vp.width === 1600) await openStage(page, `${env.clinicianUrl}/stage`);
    else await reloadCase(page, 'a');
    const curtain = await resetCase(page, 'a');
    const pacsBox = await page.locator('.pane-pacs').boundingBox();
    const patientBox = await page.locator('.pane-patient').boundingBox();
    const clinicianBox = await page.locator('.pane-clinician').boundingBox();
    expect(pacsBox!.x).toBeLessThan(patientBox!.x);
    expect(patientBox!.x).toBeLessThan(clinicianBox!.x);
    const episode = await startEpisode(page, 'a', curtain);
    for (const control of [
      episode.sidebar.getByRole('tab', { name: 'Send finding' }),
      episode.sidebar.getByRole('button', { name: 'Chaos off' }),
      episode.sidebar.getByRole('heading', { name: 'Viewer shortcuts' }),
      episode.sidebar.getByRole('button', { name: 'Play WAV command' }),
    ]) await expect(control).toBeHidden();
    const options = episode.wire.locator('[data-prompt-kind="acute_location"]').first();
    await expect(options).toBeAttached(live);
    await expect(episode.wire).not.toContainText(/Bay 2|ED CT/i);
    await expect(episode.wire).not.toContainText(/no signed technologist answer/i);
    expect(await page.evaluate(() => window.scrollY)).toBe(0);
    const barBox = await page.locator('header.stage-bar').boundingBox();
    expect(barBox).not.toBeNull();
    expect(barBox!.height).toBeLessThanOrEqual(44);
    await expect(page.getByTestId('stage-subbar')).toHaveCount(0);

    if (vp.width === 1600) {
      const counter = page.getByTestId('stage-counter');
      await expect(counter).toHaveAttribute('data-cases-read', /^\d+$/);
      const casesRead = Number(await counter.getAttribute('data-cases-read'));
      await withDemoPopover(page, () => button(page, '+1 case').click());
      await expect(counter).toHaveAttribute('data-cases-read', String(casesRead + 1));
    }

    const expectInViewport = async (loc: Locator, label: string, maxBottom = vp.height) => {
      await expect(loc, `${label} visible at ${vp.width}x${vp.height}`).toBeVisible({ timeout: 20_000 });
      const box = await loc.boundingBox();
      expect(box, `${label} boundingBox at ${vp.width}x${vp.height}`).not.toBeNull();
      expect(box!.y, `${label} y >= 0 at ${vp.width}x${vp.height}`).toBeGreaterThanOrEqual(0);
      expect(box!.y + box!.height, `${label} bottom <= ${maxBottom} at ${vp.width}x${vp.height}`).toBeLessThanOrEqual(maxBottom);
      return box!;
    };

    // 1. OpenPACS cockpit (#openpacs-input + Send near top of right sidebar, scrollTop === 0)
    const pacsFrame = page.frameLocator(pacs);
    const sidebar = pacsFrame.getByTestId('openpacs-sidebar');
    await expect(sidebar).toContainText('Hilum Radiologist Agent', { timeout: 20_000 });
    expect(await sidebar.evaluate((el) => el.scrollTop)).toBe(0);
    const pacsInputBox = await expectInViewport(sidebar.locator('#openpacs-input'), 'OpenPACS #openpacs-input', 420);
    expect(pacsInputBox.y).toBeGreaterThanOrEqual(60);
    await expectInViewport(button(sidebar, 'Send'), 'OpenPACS Send', 460);

    const partnerLauncher = pacsFrame.getByTestId('openpacs-partner-launcher');
    await expectInViewport(partnerLauncher, 'OpenPACS Reading Partner launcher');
    await expect.poll(async () => {
      const { opacity, active } = await partnerLauncher.evaluate((el) => ({
        opacity: Number(getComputedStyle(el).opacity),
        active: el.classList.contains('has-unread') || el.classList.contains('is-urgent') || el.matches(':hover, :focus-visible'),
      }));
      return Math.abs(opacity - (active ? 1 : 0.55)) < 0.02;
    }).toBe(true);

    // 2. Clinician phone (starts on Inbox with Maribel jumped above unstarted/lower-priority rows, then click-to-open -> Alert tab)
    const clinFrame = page.frameLocator('iframe[title="Clinician Mobile EHR"]');
    const activeList = clinFrame.getByRole('list', { name: 'Active clinical messages' });
    const maribelRow = clinFrame.getByTestId('inbox-row-a');
    await expect(maribelRow).toBeVisible({ timeout: 20_000 });
    await expect(maribelRow).toHaveClass(/\burgent\b/, { timeout: 20_000 });
    await expect(maribelRow).toContainText('Urgent');
    await expect.poll(async () => {
      const rows = await activeList.locator('button[data-testid^="inbox-row-"]').evaluateAll((els) =>
        els.map((el) => ({
          id: el.getAttribute('data-testid') ?? '',
          urgent: el.classList.contains('urgent'),
          cat: el.querySelector('.category')?.textContent?.trim() ?? '',
        })),
      );
      const maribelIdx = rows.findIndex((r) => r.id === 'inbox-row-a');
      if (maribelIdx < 0) return false;
      const before = rows.slice(0, maribelIdx);
      const allPrecedingAreActiveCat1 = before.every((r) => r.urgent && r.cat === 'Cat 1');
      const laterPlaceholderIdx = rows
        .map((r, i) => ({ r, i }))
        .filter(({ r }) => r.id === 'inbox-row-c' || r.id === 'inbox-row-d');
      const aheadOfNonCat1 = laterPlaceholderIdx.every(({ r, i }) => (r.urgent && r.cat === 'Cat 1') || maribelIdx < i);
      return allPrecedingAreActiveCat1 && aheadOfNonCat1;
    }, { timeout: 15_000 }).toBe(true);
    await maribelRow.click();
    await expect(clinFrame.getByRole('button', { name: 'Acknowledge Receipt', exact: true })).toBeVisible({ timeout: 20_000 });
    expect(await clinFrame.locator('main').evaluate((el) => el.scrollTop)).toBe(0);
    expect(await clinFrame.getByRole('textbox', { name: /question|ask/i }).count()).toBe(1);
    await expectInViewport(clinFrame.getByRole('button', { name: 'Acknowledge Receipt', exact: true }), 'Clinician Acknowledge Receipt');
    await expect(clinFrame.getByRole('button', { name: /^(Medication|Imaging|Labs)$/ })).toHaveCount(0);
    await expect(clinFrame.getByText('Patient QR & check-in link')).toHaveCount(0);
    await clinFrame.getByRole('tab', { name: 'Assistant', exact: true }).click();
    await expectInViewport(clinFrame.getByRole('button', { name: 'Imaging', exact: true }), 'Clinician Imaging chip');
    await expectInViewport(clinFrame.getByRole('button', { name: 'Medication', exact: true }), 'Clinician Medication chip');
    await expectInViewport(clinFrame.getByRole('textbox', { name: /question|ask/i }), 'Clinician question input');
    await expectInViewport(clinFrame.getByRole('button', { name: 'Ask', exact: true }), 'Clinician Ask');

    await expectInViewport(clinFrame.getByTestId('clinician-chat-launcher'), 'Clinician chat launcher');

    // 3. Patient phone (Case A PortalHome: Start Urgent Symptom Check #1 + Care Companion chat above the fold!)
    const patFrame = page.frameLocator('iframe[title="Patient Care Portal"]');
    const startBtn = patFrame.getByRole('button', { name: /Start Urgent Symptom Check/i });
    const homeInput = patFrame.locator('#home-companion-question');
    const urgentBox = await expectInViewport(startBtn, 'Patient Start Urgent Symptom Check');
    const patInputBox = await expectInViewport(homeInput, 'Patient #home-companion-question');
    expect(urgentBox.y).toBeLessThan(patInputBox.y);
    await expectInViewport(patFrame.getByTestId('home-companion-card').getByRole('button', { name: 'Send', exact: true }), 'Patient Companion Send');

    const patientLauncher = patFrame.getByTestId('patient-companion-launcher');
    await expect(patientLauncher).toBeHidden();
    // A full-height portal can fit without overflow. Exercise a shorter window to scroll the real pane.
    await page.setViewportSize({ width: vp.width, height: 460 });
    const patientScroll = patFrame.locator('.phone-scroll');
    await patientScroll.evaluate(el => el.scrollTo(0, el.scrollHeight));
    await expect(patientLauncher).toBeInViewport();
    await patientScroll.evaluate(el => el.scrollTo(0, 0));
    await expect(patientLauncher).toBeHidden();
    await page.setViewportSize(vp);

    // 4. AgentWire composer (inline at 1600x960; slide-over drawer at 1440x900)
    if (vp.width >= 1520) {
      const wireNote = page.locator('section.stage-wire').getByRole('textbox', { name: 'Direct note to thread' });
      await expectInViewport(wireNote, 'AgentWire inline composer');
      await expectInViewport(button(page.locator('section.stage-wire .wire-interject'), 'Send'), 'AgentWire Send');
    } else {
      await page.getByRole('navigation', { name: 'Stage panes' }).getByTestId('stage-wire-pill').click();
      const wireNote = page.locator('section.stage-wire').getByRole('textbox', { name: 'Direct note to thread' });
      await expectInViewport(wireNote, 'AgentWire drawer composer');
    }
  }
});
