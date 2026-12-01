import { randomUUID } from 'node:crypto';
import { withDemoPopover } from './stage-demo.cjs';
import {
  expect,
  test,
  type APIRequestContext,
  type FrameLocator,
  type Locator,
  type Page,
  type Route,
} from '@playwright/test';
import {
  CHAOS_OFFLINE_BADGE,
  COMPANION_BANNERS,
  PE_SYMPTOM_CHECK,
  REPLAY_BADGE,
  SN_EMERGENCY_NOW,
} from '../../apps/shared/clinical-strings';
import {
  actionResponse,
  activeDemoMode,
  bearer,
  CASE_A,
  clinicianThreadUrl,
  devLogin,
  env,
  expectEd25519,
  expectNoPatientJargon,
  findStudy,
  getMessages,
  isResponse,
  json,
  openStudy,
  openSymptomChecklist,
  SHA256,
} from './helpers';

// Stage panic drills (Track 3):
// - Drill A (AGENT_RUNTIME=replay, $0 OpenAI spend): egress-blocked offline replay across all 3
//   scripted V3 beats with honest REPLAY badges, rapid double-clicks on TimeWarp / Sign report /
//   OptionCards / Send, mid-cine Escape / wheel / series-switch interrupts + 1-click Undo, and
//   rapid Case A -> B -> C -> D (3A/3B) -> A cycling + reload with 0 clinical-only patient requests.
// - Drill B (POST :8100/v1/demo/chaos {"llm_chaos_offline": true}): <10 ms 911 red-flag DOM
//   render, US Liver window INVALID_PARAMS, honest AI offline badge, and guaranteed finally reset.

const LIVE_TIMEOUT = { timeout: 45_000 };
const PACS_IFRAME = 'iframe[title="OpenPACS Viewer"]';
const CLINICIAN_IFRAME = 'iframe[title="Clinician Mobile EHR"]';
const PATIENT_IFRAME = 'iframe[title="Patient Care Portal"]';
const ACCESSIONS = {
  a: CASE_A.accession,
  b: 'SYN-ACC-B001',
  c: 'SYN-ACC-C001',
  d: 'SYN-ACC-D002',
} as const;
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1', '[::1]']);
// Per DEMO_SCRIPT_V3.md, /stage opens on localhost so embedded :3200 Patient Care Portal stays
// same-site with :3100 for SameSite=Lax session cookies and WebCrypto Ed25519 verification.
const STAGE_ORIGIN = process.env.CLINICIAN_URL
  ? env.clinicianUrl
  : env.clinicianUrl.replace('://127.0.0.1', '://localhost');

type CaseId = keyof typeof ACCESSIONS;
type FrameRef = { sop_instance_uid: string; frame1: number };
type Pane = FrameRef & { series_instance_uid: string; slice_count: number; voi: object | null };
type ViewportSnapshot = Pane & { undo: number };
type ProposedAction = {
  id?: string;
  kind: string;
  label: string;
  gate_type?: string;
  subject_hash?: string;
  source_refs?: string[];
};
type PacsTurn = {
  ok: boolean;
  error?: { code: string; message: string };
  grounding_gate: string;
  provenance?: { provider: string; model: string; from_replay: boolean; metadata_source: string };
  commands: { command: string; params: { series_instance_uid?: string; sop_instance_uid?: string; frame?: number } }[];
  cine_plan?: { frames: FrameRef[] } | null;
  cited_refs: string[];
  reply_text: string;
  proposed_actions: ProposedAction[];
  chaos_offline?: boolean;
  badge?: string | null;
};
type StreamWindow = Window & { turnBody?: Promise<string> };
type QidoSeriesRow = Record<string, { Value?: (string | number)[] }>;

function button(root: Locator | FrameLocator | Page, name: string): Locator {
  return root.getByRole('button', { name, exact: true });
}

function isLoopbackUrl(rawUrl: string): boolean {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return true;
    return LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase());
  } catch {
    // Non-HTTP URLs (data:, blob:, about:) are local browser resources, not outbound egress.
    return true;
  }
}

async function installEgressGuard(page: Page): Promise<{
  blocked: string[];
  uninstall: () => Promise<void>;
}> {
  const blocked: string[] = [];
  const handler = async (route: Route) => {
    const url = route.request().url();
    if (!isLoopbackUrl(url)) {
      blocked.push(`${route.request().method()} ${url}`);
      await route.abort('blockedbyclient');
      return;
    }
    await route.continue();
  };
  await page.context().route('**/*', handler);
  return {
    blocked,
    uninstall: () => page.context().unroute('**/*', handler),
  };
}

async function rapidDoubleClick(page: Page, target: Locator): Promise<void> {
  await expect(target).toBeVisible();
  await expect(target).toBeEnabled();
  await target.scrollIntoViewIfNeeded();
  const box = await target.boundingBox();
  if (!box) throw new Error('Expected visible bounding box for rapid double-click target');
  const cx = box.x + box.width / 2;
  const cy = box.y + box.height / 2;
  // Two rapid pointer clicks at the control center exercise both synchronous mutexes and disabled
  // guards without stalling Playwright's actionability wait when click 1 immediately disables it.
  await page.mouse.click(cx, cy);
  await page.mouse.click(cx, cy);
}

async function viewport(sidebar: Locator): Promise<ViewportSnapshot> {
  return sidebar.evaluate((el) => {
    const viewer = (el.ownerDocument.defaultView as Window & {
      openpacsViewer?: {
        getViewportState(): { viewports: Pane[] };
        getUndoStackDepth(): number;
      };
    }).openpacsViewer;
    if (!viewer) throw new Error('OpenPACS viewport unavailable');
    const { sop_instance_uid, frame1, series_instance_uid, slice_count, voi } =
      viewer.getViewportState().viewports[0];
    return { sop_instance_uid, frame1, series_instance_uid, slice_count, voi, undo: viewer.getUndoStackDepth() };
  });
}

async function readReplayTurn(
  page: Page,
  sidebar: Locator,
  text: string,
  subject: { accession: string; thread_id?: string; scenario_variant?: string },
  options: { doubleClickSend?: boolean } = {},
): Promise<PacsTurn> {
  let turnRequests = 0;
  const onRequest = (req: { method(): string; url(): string }) => {
    if (req.method() === 'POST' && new URL(req.url()).pathname === '/r/v1/pacs-agent/turn') {
      turnRequests += 1;
    }
  };
  page.on('request', onRequest);
  try {
    await sidebar.evaluate(() => {
      const w: StreamWindow = window;
      const origFetch = w.fetch;
      w.fetch = async (...args) => {
        const response = await origFetch.apply(w, args);
        if (new URL(response.url).pathname === '/r/v1/pacs-agent/turn') {
          w.fetch = origFetch;
          w.turnBody = response.clone().text();
        }
        return response;
      };
    });
    await sidebar.getByRole('textbox').fill(text);
    const sendBtn = button(sidebar, 'Send');
    const [response] = await Promise.all([
      page.waitForResponse((r) => isResponse(r, 'POST', '/r/v1/pacs-agent/turn')),
      options.doubleClickSend ? rapidDoubleClick(page, sendBtn) : sendBtn.click(),
    ]);
    expect(response.status()).toBe(200);
    expect(response.request().postDataJSON()).toMatchObject({ text, origin: 'typed', ...subject });
    expect(response.headers()['content-type']).toContain('text/event-stream');
    await expect.poll(() => sidebar.evaluate(() => Boolean((window as StreamWindow).turnBody))).toBe(true);
    const body = await sidebar.evaluate(async () => {
      const w: StreamWindow = window;
      const raw = await w.turnBody;
      delete w.turnBody;
      return raw;
    });
    const match = /^event: result\r?\ndata: (.+)$/m.exec(body ?? '');
    if (!match) throw new Error('PACS stream ended without a result event');
    const result = JSON.parse(match[1]) as PacsTurn;
    expect(turnRequests, 'Send must emit exactly one /r/v1/pacs-agent/turn request').toBe(1);
    expect(result.ok, JSON.stringify(result.error)).toBe(true);
    expect(result.grounding_gate).toBe('UNLOCKED');
    expect(result.provenance?.from_replay).toBe(true);
    return result;
  } finally {
    page.off('request', onRequest);
  }
}

async function expectPacsWidth(page: Page): Promise<void> {
  await expect(page.locator('.stage-grid')).toHaveCSS('display', 'flex');
  await expect(page.locator('.stage-grid > section.stage-wire:nth-child(2)')).toBeVisible();
  const box = await page.locator(PACS_IFRAME).boundingBox();
  expect(box, 'OpenPACS iframe must have a rendered bounding box').not.toBeNull();
  expect(box!.width, 'OpenPACS iframe width at 1600x960').toBeGreaterThanOrEqual(660);
  await expect(page.frameLocator(PACS_IFRAME).getByTestId('openpacs-sidebar')).toBeVisible();
}

async function expectHonestReplayStageHeader(page: Page): Promise<void> {
  await expect(page.getByTestId('stage-replay-badge')).toHaveText(REPLAY_BADGE);
  await expect(page.getByRole('button', { name: 'Live AI', exact: true })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Replay AI', exact: true })).toBeVisible();
}

async function expectIdlePatient(page: Page): Promise<void> {
  await expect(page.getByTestId('stage-patient-idle')).toContainText(
    'Patient Portal Idle -- Clinical team coordinating first',
  );
  await expect(page.locator(PATIENT_IFRAME)).toHaveCount(0);
  await withDemoPopover(page, async () => {
    const links = page.locator('.stage-links');
    await expect(links.getByRole('link', { name: 'Patient', exact: true })).toHaveCount(0);
    await expect(links.locator('[aria-disabled="true"]')).toHaveText('Patient');
  });
}

async function expectReplayWireRow(row: Locator): Promise<void> {
  await expect(row.locator('.wire-verified')).toHaveText('Verified signature', LIVE_TIMEOUT);
  await expect(row.locator('.wire-engine')).toHaveText(/^Replay · .+(?: · \d+ms)?$/, LIVE_TIMEOUT);
}

async function selectStageCase(
  page: Page,
  id: CaseId,
  options: { resetIfExisting?: boolean; doubleClickPill?: boolean } = {},
) {
  await expectHonestReplayStageHeader(page);
  const chosen = page.getByTestId(`stage-case-${id}`);
  const [lookup] = await Promise.all([
    page.waitForResponse(
      (r) =>
        isResponse(r, 'GET', '/v1/threads') &&
        new URL(r.url()).searchParams.get('accession') === ACCESSIONS[id] &&
        r.frame() === page.mainFrame(),
    ),
    options.doubleClickPill ? rapidDoubleClick(page, chosen) : chosen.click(),
  ]);
  const { threads } = await json<{ threads: { state: string }[] }>(lookup);
  await expect(page.locator('.stage-status')).toHaveText(`Case ${id.toUpperCase()} ready`);
  let resetThreadId: string | undefined;
  if (options.resetIfExisting && id !== 'a' && threads.some((t) => !['CLOSED', 'EXPIRED'].includes(t.state))) {
    const [created] = await Promise.all([
      page.waitForResponse((r) => isResponse(r, 'POST', '/v1/threads')),
      button(page, 'Reset').click(),
    ]);
    resetThreadId = (await json<{ thread_id: string }>(created, 201)).thread_id;
  }
  const clinicianHref = await withDemoPopover(page, async () => {
    const link = page.getByRole('link', { name: 'Clinician', exact: true });
    if (resetThreadId) await expect(link).toHaveAttribute('href', new RegExp(resetThreadId));
    return link.getAttribute('href');
  });
  const tid = clinicianHref ? new URL(clinicianHref).searchParams.get('thread_id') : null;
  if (!tid) throw new Error(`Stage did not bind Case ${id.toUpperCase()} to a thread`);
  const frame = page.frameLocator(PACS_IFRAME);
  const pacsSrc = await page.locator(PACS_IFRAME).getAttribute('src');
  const study = new URL(pacsSrc!).searchParams.get('StudyInstanceUIDs')!;
  await expect(frame.locator('html')).toHaveAttribute('data-openpacs-study-ready', study);
  await expectPacsWidth(page);
  const sidebar = frame.getByTestId('openpacs-sidebar');
  await expect(sidebar).toBeVisible();
  await expect(sidebar.getByText('Waiting for activity.', { exact: true })).toBeAttached();
  return { tid, study, frame, sidebar, wire: page.locator('section.stage-wire') };
}

async function createEnrolledCaseA(
  request: APIRequestContext,
  options: { includeAgents: boolean },
): Promise<{ threadId: string; studyUid: string; patientPath: string; enrollmentToken: string }> {
  const radToken = await devLogin(request, env.radiologistParty);
  const studyUid = await findStudy(request, CASE_A.accession);
  const partyId = `pat-drill-${randomUUID().slice(0, 8)}`;
  const participants: { participant_id: string; actor_type: 'human' | 'agent'; role: string }[] = [
    { participant_id: env.radiologistParty, actor_type: 'human', role: 'radiologist' },
    { participant_id: env.clinicianParty, actor_type: 'human', role: 'ordering_provider' },
    { participant_id: 'demo-covering-do', actor_type: 'human', role: 'covering_provider' },
    { participant_id: 'demo-covering-pa', actor_type: 'human', role: 'covering_provider' },
    { participant_id: 'demo-covering-np', actor_type: 'human', role: 'covering_provider' },
    { participant_id: 'demo-technologist', actor_type: 'human', role: 'technologist' },
    { participant_id: 'demo-navigator', actor_type: 'human', role: 'care_navigator' },
    { participant_id: partyId, actor_type: 'human', role: 'patient' },
  ];
  if (options.includeAgents) {
    participants.push(
      { participant_id: 'radiologist-agent', actor_type: 'agent', role: 'radiologist' },
      { participant_id: 'provider-agent', actor_type: 'agent', role: 'ordering_provider' },
      { participant_id: 'technologist-agent', actor_type: 'agent', role: 'technologist' },
      { participant_id: 'navigator-agent', actor_type: 'agent', role: 'care_navigator' },
    );
  }
  const thread = await json<{ thread_id: string }>(
    await request.post(`${env.relayUrl}/v1/threads`, {
      headers: bearer(radToken),
      data: {
        scenario_id: CASE_A.scenario,
        accession: CASE_A.accession,
        category: 2,
        patient_ref: CASE_A.patientRef,
        participants,
      },
    }),
    201,
  );
  await json(
    await request.post(`${env.relayUrl}/v1/human/actions`, {
      headers: bearer(radToken),
      data: {
        thread_id: thread.thread_id,
        action: 'post',
        type: 'finding',
        visibility: { scope: 'clinical_only' },
        idempotency_key: `drill-casea-finding:${thread.thread_id}`,
        body: {
          study_instance_uid: studyUid,
          accession: CASE_A.accession,
          category: 2,
          summary: CASE_A.finding,
        },
      },
    }),
    202,
  );
  const enrollment = await json<{ token: string }>(
    await request.post(`${env.relayUrl}/v1/enrollments`, {
      headers: bearer(radToken),
      data: { thread_id: thread.thread_id, party_id: partyId, dob: CASE_A.dob },
    }),
    201,
  );
  return {
    threadId: thread.thread_id,
    studyUid,
    patientPath: `/l/${enrollment.token}`,
    enrollmentToken: enrollment.token,
  };
}

async function findPrimaryViewportCanvasCenter(page: Page): Promise<{ x: number; y: number }> {
  const center = await page.evaluate(() => {
    const sidebar = document.querySelector('[data-testid="openpacs-sidebar"]');
    let best: { area: number; x: number; y: number } | null = null;
    for (const canvas of document.querySelectorAll('canvas')) {
      if (sidebar?.contains(canvas)) continue;
      const rect = canvas.getBoundingClientRect();
      const area = rect.width * rect.height;
      if (rect.width >= 150 && rect.height >= 150 && (!best || area > best.area)) {
        best = { area, x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
      }
    }
    return best;
  });
  if (!center) throw new Error('No live OpenPACS viewport canvas found for wheel interrupt');
  return { x: center.x, y: center.y };
}

async function timeEmergencyInsertion(page: Page) {
  return page.evaluateHandle(() => {
    const state = { elapsed: null as number | null };
    let tap: number | undefined;
    const capture = () => {
      tap = performance.now();
    };
    document.addEventListener('click', capture, { capture: true, once: true });
    const observer = new MutationObserver(() => {
      if (tap === undefined || !document.querySelector('.emergency')) return;
      state.elapsed = performance.now() - tap;
      observer.disconnect();
    });
    observer.observe(document.body, { childList: true, subtree: true });
    return state;
  });
}

test.describe.configure({ mode: 'serial' });
test.use({ viewport: { width: 1600, height: 960 }, trace: 'retain-on-failure' });

test.describe('Drill A (AGENT_RUNTIME=replay, $0 OpenAI spend)', () => {
  test.beforeEach(async ({ request }) => {
    test.setTimeout(180_000);
    const mode = await activeDemoMode(request);
    expect(mode, 'Drill A requires AGENT_RUNTIME=replay ($0 OpenAI spend)').toBe('replay');
  });

  test('A1: rapid Send double-click and mid-cine Escape, wheel, and series-switch interrupts restore pre-cine state in 1 Undo', async ({
    page,
  }) => {
    const egress = await installEgressGuard(page);
    try {
      const [, studyUid] = await Promise.all([
        page.waitForResponse(
          (r) =>
            isResponse(r, 'GET', '/v1/threads') &&
            new URL(r.url()).searchParams.get('accession') === CASE_A.accession,
        ),
        openStudy(page, CASE_A.accession),
      ]);
      await expect(page.getByText(REPLAY_BADGE, { exact: true }).first()).toBeVisible();
      const sidebar = page.getByTestId('openpacs-sidebar');
      await sidebar.getByRole('tab', { name: 'Assistant' }).click();

      const qido = await json<QidoSeriesRow[]>(
        await page.request.get(`${env.viewerUrl}/dicom-web/studies/${studyUid}/series`, {
          headers: { Accept: 'application/dicom+json' },
        }),
      );
      const series1Uid = String(
        qido.find((row) => Number(row['00200011']?.Value?.[0]) === 1)?.['0020000E']?.Value?.[0] ?? '',
      );
      const series2Uid = String(
        qido.find((row) => Number(row['00200011']?.Value?.[0]) === 2)?.['0020000E']?.Value?.[0] ?? '',
      );
      expect(series1Uid, 'Case A Series 1 UID').toBeTruthy();
      expect(series2Uid, 'Case A Series 2 UID').toBeTruthy();

      // Rapid double-click on Send must dispatch only one replay turn and switch to Series 2.
      const selected = await readReplayTurn(
        page,
        sidebar,
        'open the right great saphenous vein',
        { accession: CASE_A.accession },
        { doubleClickSend: true },
      );
      expect(selected.commands.find((c) => c.command === 'selectSeries')?.params.series_instance_uid).toBe(series2Uid);
      await expect.poll(() => viewport(sidebar)).toMatchObject({
        series_instance_uid: series2Uid,
        slice_count: 100,
        frame1: 1,
      });

      const beforeCine = await viewport(sidebar);
      const canvasCenter = await findPrimaryViewportCanvasCenter(page);
      const series1Thumb = page
        .locator('[data-cy="study-browser-thumbnail"], [data-cy="study-browser-thumbnail-no-image"], [data-cy*="thumbnail"]')
        .filter({ hasText: /R common femoral/i })
        .first();
      await expect(series1Thumb).toBeVisible();

      const launchReplayCine = async () => {
        await expect.poll(() => viewport(sidebar)).toEqual(beforeCine);
        const cineTurn = await readReplayTurn(page, sidebar, 'go and scroll through that series', {
          accession: CASE_A.accession,
        });
        expect(cineTurn.cine_plan?.frames).toHaveLength(100);
        await expect(sidebar.locator('.cine')).toContainText('Playing cine');
        await expect
          .poll(async () => {
            const state = await viewport(sidebar);
            return state.series_instance_uid === series2Uid && state.frame1 >= 3 && state.frame1 < 95;
          }, { intervals: [40] })
          .toBe(true);
      };

      const assertOneClickUndoRestores = async () => {
        await expect(sidebar.locator('.cine')).toHaveCount(0);
        await expect.poll(async () => (await viewport(sidebar)).undo).toBe(beforeCine.undo + 1);
        await button(sidebar, 'Undo').click();
        await expect.poll(() => viewport(sidebar)).toEqual(beforeCine);
      };

      // 1. Mid-cine Escape interrupt -> 1-click Undo restores pre-cine Series 2 frame 1.
      await launchReplayCine();
      await page.keyboard.press('Escape');
      await expect(sidebar.locator('.cine')).toHaveCount(0);
      const afterEscape = await viewport(sidebar);
      expect(afterEscape.frame1).toBeGreaterThan(1);
      expect(afterEscape.frame1).toBeLessThan(100);
      await page.waitForTimeout(220);
      expect((await viewport(sidebar)).frame1).toBe(afterEscape.frame1);
      await assertOneClickUndoRestores();

      // 2. Mid-cine wheel interrupt on playing viewport -> 1-click Undo restores pre-cine state.
      await launchReplayCine();
      await page.mouse.move(canvasCenter.x, canvasCenter.y);
      await page.mouse.wheel(0, 120);
      await expect(sidebar.locator('.cine')).toHaveCount(0);
      const afterWheel = await viewport(sidebar);
      expect(afterWheel.frame1).toBeGreaterThan(1);
      expect(afterWheel.frame1).toBeLessThan(100);
      await page.waitForTimeout(220);
      expect((await viewport(sidebar)).frame1).toBe(afterWheel.frame1);
      await assertOneClickUndoRestores();

      // 3. Mid-cine series-switch interrupt via Study Browser -> 1-click Undo restores pre-cine Series 2 frame 1.
      await launchReplayCine();
      await series1Thumb.dblclick();
      await expect(sidebar.locator('.cine')).toHaveCount(0);
      await expect.poll(async () => (await viewport(sidebar)).series_instance_uid).toBe(series1Uid);
      await assertOneClickUndoRestores();

      expect(egress.blocked, 'Zero non-loopback egress permitted in replay mode').toEqual([]);
    } finally {
      await egress.uninstall();
    }
  });

  test('A2: all 3 scripted V3 stage beats with honest REPLAY badge and rapid double-clicks on TimeWarp, Sign report, OptionCards, and Send', async ({
    page,
    request,
  }) => {
    const egress = await installEgressGuard(page);
    try {
      const token = await devLogin(request, env.clinicianParty);
      const freshCaseA = await createEnrolledCaseA(request, { includeAgents: true });

      await page.goto(`${STAGE_ORIGIN}/stage`);
      await expect(page.getByTestId('stage-shell')).toBeVisible();
      await expectHonestReplayStageHeader(page);
      await expectPacsWidth(page);

      // Beat 1A: Case A PACS replay with rapid double-click on Send + cine Stop + 1-click Undo.
      const caseA = await selectStageCase(page, 'a');
      expect(caseA.tid).toBe(freshCaseA.threadId);
      await caseA.sidebar.getByRole('tab', { name: 'Assistant' }).click();
      const selA = await readReplayTurn(
        page,
        caseA.sidebar,
        'open the right great saphenous vein',
        { accession: CASE_A.accession, thread_id: caseA.tid },
        { doubleClickSend: true },
      );
      const gsvUid = selA.commands.find((c) => c.command === 'selectSeries')?.params.series_instance_uid;
      expect(gsvUid).toBeTruthy();
      await expect.poll(() => viewport(caseA.sidebar)).toMatchObject({
        series_instance_uid: gsvUid,
        slice_count: 100,
      });
      const preCineA = await viewport(caseA.sidebar);
      const cineA = await readReplayTurn(page, caseA.sidebar, 'go and scroll through that series', {
        accession: CASE_A.accession,
        thread_id: caseA.tid,
      });
      expect(cineA.cine_plan?.frames).toHaveLength(100);
      await expect(caseA.sidebar.locator('.cine')).toContainText('Playing cine');
      await expect
        .poll(async () => {
          const s = await viewport(caseA.sidebar);
          return s.frame1 >= 3 && s.frame1 < 95;
        }, { intervals: [40] })
        .toBe(true);
      await button(caseA.sidebar.locator('.cine'), 'Stop').click();
      await expect(caseA.sidebar.locator('.cine')).toHaveCount(0);
      await button(caseA.sidebar, 'Undo').click();
      await expect.poll(() => viewport(caseA.sidebar)).toEqual(preCineA);

      // Beat 1B: Case B Cat 1 (skipping optional uncassetted PA bifurcation vision per V3 replay rule),
      // Rad <-> Tech verified exchange, rapid TimeWarp +10m double-click, rapid OptionCard double-click.
      const caseB = await selectStageCase(page, 'b', { resetIfExisting: true });
      await expectIdlePatient(page);
      await button(caseB.wire, 'Rad <-> Tech').click();
      const techRow = caseB.wire.locator('li.side-tech[data-lane="rad-tech"]').filter({ hasText: /ED CT Bay 2/i });
      await expectReplayWireRow(techRow);
      await button(caseB.wire, 'All').click();

      const warp10m = button(page.getByTestId('time-warp-bar'), '+10m');
      const [firstWarp] = await withDemoPopover(page, () => Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', '/v1/demo/time-warp')),
        rapidDoubleClick(page, warp10m),
      ]));
      const firstWarpJson = await json<{ thread_id: string; milestone: string; reminder_message_id: string }>(firstWarp);
      expect(firstWarpJson).toMatchObject({ thread_id: caseB.tid, milestone: '+10m' });
      const acuteCard = caseB.wire.locator('[data-prompt-kind="acute_10m"]');
      await expect(acuteCard).toHaveCount(1, LIVE_TIMEOUT);
      await expect(acuteCard).toContainText('Escalate to covering provider', LIVE_TIMEOUT);

      // Re-click +10m once re-enabled to verify server-side idempotency returns duplicate: true with 0 extra cards.
      const [dupWarp] = await withDemoPopover(page, () => Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', '/v1/demo/time-warp')),
        warp10m.click(),
      ]));
      expect(await json<{ duplicate?: boolean; reminder_message_id: string }>(dupWarp)).toMatchObject({
        duplicate: true,
        reminder_message_id: firstWarpJson.reminder_message_id,
      });
      await expect(acuteCard).toHaveCount(1);

      const escalateBtn = acuteCard.getByRole('button', { name: /Escalate to covering provider/i });
      await rapidDoubleClick(page, escalateBtn);
      await expect(acuteCard).toContainText('Chosen · Escalate to covering provider', LIVE_TIMEOUT);

      const caseBMessages = await getMessages(request, token, caseB.tid);
      expect(
        caseBMessages.filter((m) => m.type === 'status' && m.body.code === 'reminder'),
        'Case B +10m must emit exactly 1 reminder status',
      ).toHaveLength(1);
      const acuteProposals = caseBMessages.filter(
        (m) => m.type === 'proposal' && m.in_reply_to === firstWarpJson.reminder_message_id,
      );
      expect(acuteProposals, 'Case B +10m must emit exactly 1 acute_10m proposal card').toHaveLength(1);
      expect(
        caseBMessages.filter((m) => m.type === 'answer' && m.in_reply_to === acuteProposals[0].message_id),
        'Rapid OptionCard double-click must emit exactly 1 human answer',
      ).toHaveLength(1);

      // Beat 1C: Return to Case A -> patient 911 on embedded :3200 -> Zoop into Report -> Insert.
      const caseAReturn = await selectStageCase(page, 'a');
      expect(caseAReturn.tid).toBe(freshCaseA.threadId);
      const patientFrame = page.frameLocator(PATIENT_IFRAME);
      await expect(patientFrame.getByText(REPLAY_BADGE, { exact: true })).toBeVisible();
      await patientFrame.getByRole('button', { name: 'Start Urgent Symptom Check', exact: true }).click();
      await expect(patientFrame.getByText(PE_SYMPTOM_CHECK.prompt, { exact: true })).toBeVisible();
      await patientFrame.getByRole('checkbox', { name: 'Chest pain', exact: true }).check();
      const emergencyCard = patientFrame.locator('.emergency');
      await expect(emergencyCard.getByText(SN_EMERGENCY_NOW.title, { exact: true })).toBeVisible();
      await expect(emergencyCard.getByText(SN_EMERGENCY_NOW.status_confirmed, { exact: true })).toBeVisible(LIVE_TIMEOUT);

      await caseAReturn.sidebar.getByRole('tab', { name: 'Report' }).click();
      const reportPanelA = caseAReturn.sidebar.getByRole('tabpanel', { name: 'Report' });
      await expect(button(reportPanelA, 'Zoop into Report')).toBeVisible(LIVE_TIMEOUT);
      await button(reportPanelA, 'Zoop into Report').click();
      const zoopConfirm = caseAReturn.sidebar.locator('.approval').filter({ hasText: 'Insert into report?' });
      const summaryLine = await zoopConfirm.getByText(/^Clinical communication summary/).innerText();
      await button(zoopConfirm, 'Insert').click();
      await expect(reportPanelA.getByText(summaryLine, { exact: true })).toBeVisible();

      // Beat 2: Case C incidental -> rapid double-click Sign report -> rapid double-click OptionCards
      // -> Reading Study / 40 / Between Studies -> 1-click adrenal MRI protocol -> Sign order -> Scheduler card.
      const caseC = await selectStageCase(page, 'c', { resetIfExisting: true });
      await expectIdlePatient(page);
      await page.getByRole('button', { name: /^Reading(?: Study)?$/ }).click();
      await caseC.sidebar.getByRole('tab', { name: 'Report' }).click();
      const signReportC = button(caseC.sidebar, 'Sign report');
      const [docCheckC] = await Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', `/r/v1/threads/${caseC.tid}/forgotten-doc-check`)),
        rapidDoubleClick(page, signReportC),
      ]);
      expect(await json(docCheckC)).toMatchObject({ needed: false });
      await expect(caseC.sidebar.getByRole('heading', { name: 'Signed report' })).toBeVisible();
      await expect(signReportC).toBeDisabled();

      const clinicianPhone = page.frameLocator(CLINICIAN_IFRAME);
      await clinicianPhone.getByRole('tab', { name: 'Action' }).click();
      const consultBtn = clinicianPhone
        .locator('[data-prompt-kind="incidental_provider"]')
        .getByRole('button', { name: /Not sure which protocol -- check with Radiology/i });
      await expect(consultBtn).toBeVisible(LIVE_TIMEOUT);
      await rapidDoubleClick(page, consultBtn);

      const heldProtocol = caseC.wire.locator('[data-prompt-kind="incidental_rad_protocol"]');
      await expect(heldProtocol).toHaveCount(1, LIVE_TIMEOUT);
      await expect(heldProtocol).toContainText('Held until', LIVE_TIMEOUT);
      await expectReplayWireRow(
        caseC.wire.locator('li').filter({ has: page.locator('[data-prompt-kind="incidental_rad_protocol"]') }),
      );

      await withDemoPopover(page, () => button(page, '40').click());
      await button(page, 'Between Studies').click();
      await expect(page.getByTestId('stage-counter')).toContainText(/(?:Cases read:\s*40|40\s+read)/);
      const reveal = caseC.wire.getByTestId('between-studies-reveal');
      await expect(reveal).toContainText('While you read 40 cases, your agent completed');
      const adrenalBtn = reveal
        .locator('[data-prompt-kind="incidental_rad_protocol"]')
        .getByRole('button', { name: /without IV contrast, chemical-shift adrenal protocol/i });
      await rapidDoubleClick(page, adrenalBtn);

      const signOrderBtn = button(
        clinicianPhone.locator('[data-prompt-kind="provider_sign_recommended_order"]'),
        'Sign order',
      );
      await expect(signOrderBtn).toBeVisible(LIVE_TIMEOUT);
      await clinicianPhone.getByRole('tab', { name: 'Alert', exact: true }).click();
      await button(clinicianPhone, 'Acknowledge Receipt').click();
      await clinicianPhone.getByRole('tab', { name: 'Action' }).click();
      const [orderApproved] = await Promise.all([
        actionResponse(page, 'approve'),
        rapidDoubleClick(page, signOrderBtn),
      ]);
      expect(orderApproved.status()).toBe(202);

      const schedulerCard = caseC.wire.getByTestId('scheduler-preauth-card');
      await expect(schedulerCard).toHaveCount(1, LIVE_TIMEOUT);
      await expect(schedulerCard).toContainText('Same-Day FOV Exam Consolidation', LIVE_TIMEOUT);
      await expectIdlePatient(page);

      const caseCMessages = await getMessages(request, token, caseC.tid);
      expect(
        caseCMessages.filter((m) => m.type === 'status' && m.body.code === 'report_signed'),
        'Rapid Sign report double-click must emit exactly 1 report_signed status',
      ).toHaveLength(1);
      expect(
        caseCMessages.filter((m) => m.type === 'order_draft').map((m) => m.body.order_key),
      ).toEqual(['adrenal_mri_chemical_shift']);
      const providerProposals = caseCMessages.filter(
        (m) =>
          m.type === 'proposal' &&
          (m.body as { details?: { prompt_kind?: string } }).details?.prompt_kind === 'incidental_provider',
      );
      expect(providerProposals).toHaveLength(1);
      expect(
        caseCMessages.filter((m) => m.type === 'answer' && m.in_reply_to === providerProposals[0].message_id),
        'Rapid OptionCard double-click on Case C consult must emit exactly 1 answer',
      ).toHaveLength(1);

      // Beat 3: Case D 3A (outside onc + disclosure approval) -> 3B (Hold in draft + Callback 1-3 PM
      // TimeWarp double-click + release Hold -> Sign report -> Sign anyway double-click).
      const caseD = await selectStageCase(page, 'd', { resetIfExisting: true });
      await expectIdlePatient(page);
      const cancerQuestion = 'Does this patient have any history of cancer or outside oncology reports?';
      const outsideRefs = ['DiagnosticReport/syn-dr-d-outside-onc', 'DocumentReference/syn-doc-d-outside-onc'];

      const setVariant = async (variant: '3A' | '3B') => {
        const [responses] = await Promise.all([
          Promise.all(
            ['r', 'pr'].map((prefix) =>
              page.waitForResponse((r) => isResponse(r, 'POST', `/${prefix}/v1/demo/scenario-variant`)),
            ),
          ),
          page.getByRole('button', { name: new RegExp(`^${variant}(?::|$)`) }).click(),
        ]);
        for (const res of responses) expect(res.status()).toBe(200);
        const variantHref = await withDemoPopover(page, () =>
          page.getByRole('link', { name: 'Clinician', exact: true }).getAttribute('href'),
        );
        const nextTid = new URL(variantHref!).searchParams.get('thread_id');
        if (nextTid) caseD.tid = nextTid;
      };

      await setVariant('3A');
      const turn3A = await readReplayTurn(
        page,
        caseD.sidebar,
        cancerQuestion,
        { accession: ACCESSIONS.d, thread_id: caseD.tid, scenario_variant: '3A' },
        { doubleClickSend: true },
      );
      expect(turn3A.cited_refs).toEqual(expect.arrayContaining(outsideRefs));
      if (turn3A.commands.some((c) => c.command === 'openpacs.reportInsert')) {
        await button(caseD.sidebar.locator('.approval'), 'Cancel').click();
      }
      const disclosureAction = turn3A.proposed_actions.find((a) => a.kind === 'request_disclosure');
      if (!disclosureAction) throw new Error('Expected request_disclosure action in Case D 3A');
      expect(disclosureAction.subject_hash).toMatch(SHA256);
      await button(caseD.sidebar.locator('.proposed-actions'), disclosureAction.label).click();
      const disclosureGate = caseD.wire.getByTestId('disclosure-gate');
      await expect(disclosureGate).toBeVisible(LIVE_TIMEOUT);
      const [disclosureApproved] = await Promise.all([
        actionResponse(page, 'approve'),
        rapidDoubleClick(page, disclosureGate.getByTestId('approve-disclosure')),
      ]);
      expect(disclosureApproved.status()).toBe(202);
      await expect(page.getByTestId('stage-patient-idle')).toContainText(
        'Summary approved by the care team. No patient is enrolled on this case yet.',
      );

      await setVariant('3B');
      const turn3B = await readReplayTurn(page, caseD.sidebar, cancerQuestion, {
        accession: ACCESSIONS.d,
        thread_id: caseD.tid,
        scenario_variant: '3B',
      });
      expect(turn3B.cited_refs.filter((ref) => outsideRefs.includes(ref))).toEqual([]);
      expect(turn3B.cited_refs).toContain('ImagingStudy/syn-img-d001');
      const holdAction = turn3B.proposed_actions.find((a) => a.kind === 'hold_in_draft');
      if (!holdAction) throw new Error('Expected hold_in_draft action in Case D 3B');
      await button(caseD.sidebar.locator('.proposed-actions'), holdAction.label).click();
      await caseD.sidebar.getByRole('tab', { name: 'Report' }).click();
      await expect(button(caseD.sidebar, 'Hold in draft')).toHaveAttribute('aria-pressed', 'true');
      await expect(button(caseD.sidebar, 'Sign report')).toBeDisabled();
      await expect(caseD.sidebar.getByText('Held in draft -- awaiting clinician contact', { exact: true })).toBeVisible();

      const callbackBtn = button(page.getByTestId('time-warp-bar'), 'Callback 1-3 PM');
      const [cbWarp] = await withDemoPopover(page, () => Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', '/v1/demo/time-warp')),
        rapidDoubleClick(page, callbackBtn),
      ]));
      const cbWarpJson = await json<{ thread_id: string; milestone: string; reminder_message_id: string }>(cbWarp);
      expect(cbWarpJson).toMatchObject({ thread_id: caseD.tid, milestone: '+3h' });
      const callbackCard = caseD.wire.getByTestId('callback-reminder-card');
      await expect(callbackCard).toHaveCount(1, LIVE_TIMEOUT);
      for (const fact of ['555-0198', 'Leonard', 'SYN-MRN-000004', '1:00-3:00 PM']) {
        await expect(callbackCard).toContainText(fact, LIVE_TIMEOUT);
      }

      const [dupCbWarp] = await withDemoPopover(page, () => Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', '/v1/demo/time-warp')),
        callbackBtn.click(),
      ]));
      expect(await json<{ duplicate?: boolean; reminder_message_id: string }>(dupCbWarp)).toMatchObject({
        duplicate: true,
        reminder_message_id: cbWarpJson.reminder_message_id,
      });
      await expect(callbackCard).toHaveCount(1);

      // Release Hold in draft -> Sign report -> rapid double-click Sign anyway -> single report_signed envelope.
      await button(caseD.sidebar, 'Hold in draft').click();
      await expect(button(caseD.sidebar, 'Sign report')).toBeEnabled();
      await button(caseD.sidebar, 'Sign report').click();
      const signAnyway = button(caseD.sidebar, 'Sign anyway');
      await expect(signAnyway).toBeVisible(LIVE_TIMEOUT);
      await rapidDoubleClick(page, signAnyway);
      await expect(caseD.sidebar.getByRole('heading', { name: 'Signed report' })).toBeVisible();
      await expectIdlePatient(page);

      const caseDMessages = await getMessages(request, token, caseD.tid);
      expect(
        caseDMessages.filter((m) => m.type === 'status' && m.body.code === 'reminder'),
        'Case D Callback 1-3 PM must emit exactly 1 reminder status',
      ).toHaveLength(1);
      expect(
        caseDMessages.filter((m) => m.type === 'status' && m.body.code === 'report_signed'),
        'Case D rapid Sign anyway double-click must emit exactly 1 report_signed status',
      ).toHaveLength(1);
      expect(
        caseDMessages.filter((m) => m.type === 'status' && ['timer_fired', 'escalated'].includes(m.body.code ?? '')),
      ).toEqual([]);
      expect(egress.blocked, 'Zero non-loopback egress permitted in replay mode').toEqual([]);
    } finally {
      await egress.uninstall();
    }
  });

  test('A3: rapid Case A -> B -> C -> D (3A/3B) -> A cycling + browser reload enforces 0 clinical-only patient requests, 0 duplicate cards, and PACS >= 660px', async ({
    page,
  }) => {
    const egress = await installEgressGuard(page);
    const patientPort = new URL(env.patientUrl).port || '3200';
    const patientGatewayPort = new URL(env.patientGatewayUrl).port || '8140';
    const clinicalThreadIds = new Set<string>();
    const clinicalThreadLeaks: string[] = [];
    const parkedClinicalPatientRequests: string[] = [];
    let parkedClinicalCase: CaseId | null = null;

    const isPatientRequest = (url: string): boolean => {
      try {
        const parsed = new URL(url);
        return (
          parsed.port === patientPort ||
          parsed.port === patientGatewayPort ||
          parsed.pathname.startsWith('/p/v1/')
        );
      } catch {
        return false;
      }
    };

    const onRequest = (req: { method(): string; url(): string }) => {
      const url = req.url();
      if (!isPatientRequest(url)) return;
      const record = `${req.method()} ${url}`;
      if (parkedClinicalCase !== null) {
        parkedClinicalPatientRequests.push(`[case=${parkedClinicalCase}] ${record}`);
      }
      if (/[?&]case=[bcd]\b/i.test(url) || [...clinicalThreadIds].some((tid) => url.includes(tid))) {
        clinicalThreadLeaks.push(record);
      }
    };
    page.on('request', onRequest);

    try {
      await page.goto(`${STAGE_ORIGIN}/stage`);
      await expect(page.getByTestId('stage-shell')).toBeVisible();
      await expectHonestReplayStageHeader(page);
      await expectPacsWidth(page);

      // A -> B (double-click pill) -> create +10m card -> C -> D (3A -> 3B + Callback 1-3 PM) -> A.
      const caseB = await selectStageCase(page, 'b', { resetIfExisting: true, doubleClickPill: true });
      clinicalThreadIds.add(caseB.tid);
      await expectIdlePatient(page);
      parkedClinicalCase = 'b';
      const [warpB] = await withDemoPopover(page, () => Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', '/v1/demo/time-warp')),
        rapidDoubleClick(page, button(page.getByTestId('time-warp-bar'), '+10m')),
      ]));
      expect(warpB.status()).toBe(200);
      await expect(caseB.wire.locator('[data-prompt-kind="acute_10m"]')).toHaveCount(1, LIVE_TIMEOUT);

      parkedClinicalCase = 'c';
      const caseC = await selectStageCase(page, 'c', { resetIfExisting: true, doubleClickPill: true });
      clinicalThreadIds.add(caseC.tid);
      await expectIdlePatient(page);

      parkedClinicalCase = 'd';
      const caseD = await selectStageCase(page, 'd', { resetIfExisting: true, doubleClickPill: true });
      clinicalThreadIds.add(caseD.tid);
      await expectIdlePatient(page);
      for (const variant of ['3A', '3B'] as const) {
        const [resps] = await Promise.all([
          Promise.all(
            ['r', 'pr'].map((prefix) =>
              page.waitForResponse((r) => isResponse(r, 'POST', `/${prefix}/v1/demo/scenario-variant`)),
            ),
          ),
          page.getByRole('button', { name: new RegExp(`^${variant}(?::|$)`) }).click(),
        ]);
        for (const r of resps) expect(r.status()).toBe(200);
        const variantHref = await withDemoPopover(page, () =>
          page.getByRole('link', { name: 'Clinician', exact: true }).getAttribute('href'),
        );
        const nextTid = new URL(variantHref!).searchParams.get('thread_id');
        if (nextTid) {
          caseD.tid = nextTid;
          clinicalThreadIds.add(nextTid);
        }
      }
      const [warpD] = await withDemoPopover(page, () => Promise.all([
        page.waitForResponse((r) => isResponse(r, 'POST', '/v1/demo/time-warp')),
        rapidDoubleClick(page, button(page.getByTestId('time-warp-bar'), 'Callback 1-3 PM')),
      ]));
      expect(warpD.status()).toBe(200);
      const reminderRowD = caseD.wire.locator('li').filter({ hasText: /Reminder · Simulated \+3 hours elapsed/ });
      const callbackRespD = caseD.wire.locator('li').filter({ has: page.getByTestId('callback-reminder-card') });
      await expect(reminderRowD).toHaveCount(1, LIVE_TIMEOUT);
      await expect(callbackRespD).toHaveCount(1, LIVE_TIMEOUT);
      await expect(callbackRespD).toContainText('555-0198');
      await expectReplayWireRow(callbackRespD);

      parkedClinicalCase = null;
      await selectStageCase(page, 'a');
      await expect(page.locator(PATIENT_IFRAME)).toBeVisible();

      // Reload /stage and re-visit B and D to confirm 0 duplicate reminder/action cards and 0 patient calls.
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.getByTestId('stage-shell')).toBeVisible();
      await expectHonestReplayStageHeader(page);
      await expectPacsWidth(page);

      const caseBAfterReload = await selectStageCase(page, 'b');
      expect(caseBAfterReload.tid).toBe(caseB.tid);
      await expectIdlePatient(page);
      parkedClinicalCase = 'b';
      await expect(caseBAfterReload.wire.locator('[data-prompt-kind="acute_10m"]')).toHaveCount(1, LIVE_TIMEOUT);

      parkedClinicalCase = 'd';
      const caseDAfterReload = await selectStageCase(page, 'd');
      expect(caseDAfterReload.tid).toBe(caseD.tid);
      await expectIdlePatient(page);
      await expect(
        caseDAfterReload.wire.locator('li').filter({ hasText: /Reminder · Simulated \+3 hours elapsed/ }),
      ).toHaveCount(1, LIVE_TIMEOUT);
      await expect(caseDAfterReload.wire.getByTestId('callback-reminder-card')).toHaveCount(1, LIVE_TIMEOUT);
      await expect(caseDAfterReload.wire.getByTestId('callback-reminder-card')).toContainText('555-0198');

      // Direct reload on a clinical-only deep link (?case=c) must fire 0 patient requests.
      parkedClinicalCase = 'c';
      await page.goto(`${STAGE_ORIGIN}/stage?case=c`);
      await expect(page.locator('.stage-status')).toHaveText('Case C ready');
      await expectIdlePatient(page);
      await expectPacsWidth(page);
      await page.reload({ waitUntil: 'domcontentloaded' });
      await expect(page.locator('.stage-status')).toHaveText('Case C ready');
      await expectIdlePatient(page);
      await expectPacsWidth(page);

      parkedClinicalCase = null;
      await selectStageCase(page, 'a');
      await expect(page.locator(PATIENT_IFRAME)).toBeVisible();

      expect(parkedClinicalPatientRequests, 'Zero patient requests while parked on clinical-only cases').toEqual([]);
      expect(clinicalThreadLeaks, 'Zero patient requests may reference Case B/C/D threads').toEqual([]);
      expect(egress.blocked, 'Zero non-loopback egress permitted in replay mode').toEqual([]);
    } finally {
      page.off('request', onRequest);
      await egress.uninstall();
    }
  });
});

test.describe('Drill B (POST :8100/v1/demo/chaos llm_chaos_offline=true)', () => {
  test.beforeEach(() => {
    test.setTimeout(120_000);
  });

  test('B1: chaos offline preserves <10ms 911 DOM render, US Liver window INVALID_PARAMS, honest AI offline badge, and guaranteed finally reset', async ({
    page,
    request,
    browser,
  }) => {
    const token = await devLogin(request, env.clinicianParty);
    const radToken = await devLogin(request, env.radiologistParty);
    const caseA = await createEnrolledCaseA(request, { includeAgents: false });

    const setChaos = async (enabled: boolean) => {
      const response = await request.post(`${env.relayUrl}/v1/demo/chaos`, {
        headers: bearer(token),
        data: { llm_chaos_offline: enabled },
      });
      expect(response.status(), `POST /v1/demo/chaos (${enabled})`).toBe(200);
      expect(await response.json()).toEqual({ llm_chaos_offline: enabled });
    };

    const getChaos = async () =>
      json<{ llm_chaos_offline: boolean }>(await request.get(`${env.relayUrl}/v1/demo/chaos`));

    const pacsContext = await browser.newContext({ viewport: { width: 1600, height: 960 } });
    const mobileContext = await browser.newContext({
      viewport: { width: 390, height: 844 },
      isMobile: true,
      hasTouch: true,
    });

    try {
      await setChaos(true);
      expect(await getChaos()).toEqual({ llm_chaos_offline: true });

      // 1. Honest AI offline badge across Clinician app, Stage header, and OpenPACS cockpit.
      await page.goto(clinicianThreadUrl(caseA.threadId));
      await expect(page.getByTestId('badge-chaos-offline')).toHaveText(CHAOS_OFFLINE_BADGE);

      await page.goto(`${STAGE_ORIGIN}/stage`);
      await expect(page.getByTestId('stage-shell')).toBeVisible();
      const chaosBtn = page.getByRole('button', { name: 'Chaos Offline', exact: true });
      await expect(chaosBtn).toBeVisible();
      await expect(chaosBtn).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByRole('button', { name: 'Live AI', exact: true })).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Replay AI', exact: true })).toHaveCount(0);

      // 2. OpenPACS Case A US: honest AI offline badge + deterministic Liver window INVALID_PARAMS.
      const pacsPage = await pacsContext.newPage();
      await openStudy(pacsPage, CASE_A.accession);
      const sidebar = pacsPage.getByTestId('openpacs-sidebar');
      await expect(sidebar.locator('.model-state')).toContainText(CHAOS_OFFLINE_BADGE);
      await sidebar.getByRole('tab', { name: 'Assistant' }).click();

      const original = await viewport(sidebar);
      await sidebar.getByRole('textbox').fill('Liver window');
      await button(sidebar, 'Send').click();
      await expect(sidebar.getByRole('alert')).toContainText('INVALID_PARAMS');
      await expect(button(sidebar, 'Undo')).toHaveCount(0);
      expect(await viewport(sidebar)).toEqual(original);

      // Direct radiologist PACS turn API also refuses US Liver window deterministically before chaos check.
      const apiRefusal = await json<{ ok: boolean; error?: { code?: string } }>(
        await request.post(`${env.radAgentUrl}/r/v1/pacs-agent/turn`, {
          headers: bearer(radToken),
          data: {
            study_instance_uid: caseA.studyUid,
            accession: CASE_A.accession,
            current_modality: 'US',
            text: 'Liver window',
            origin: 'typed',
          },
        }),
      );
      expect(apiRefusal.ok).toBe(false);
      expect(apiRefusal.error?.code).toBe('INVALID_PARAMS');

      // An LLM-dependent PACS prompt under chaos offline surfaces honest AI offline state (never fakes a turn).
      await sidebar.getByRole('textbox').fill('open the right great saphenous vein');
      await button(sidebar, 'Send').click();
      await expect(sidebar.locator('.route-state')).toContainText(CHAOS_OFFLINE_BADGE);
      await expect(sidebar.locator('.agent-turn')).toContainText('Assistant unavailable');
      expect(await viewport(sidebar)).toEqual(original);

      // 3. Mobile patient portal (<10 ms deterministic 911 red-flag DOM render with stalled network).
      const patientPage = await mobileContext.newPage();
      await openSymptomChecklist(patientPage, caseA.patientPath);
      expect(await patientPage.evaluate(() => [innerWidth, innerHeight])).toEqual([390, 844]);
      await expect(patientPage.getByTestId('companion-status')).toHaveText(COMPANION_BANNERS.offline);
      await expectNoPatientJargon(patientPage);

      const emergency = patientPage.locator('.emergency');
      await expect(emergency).toHaveCount(0);
      const answerUrl = new URL(`/p/v1/link/${caseA.enrollmentToken}/answer`, env.patientUrl).href;
      let releaseAnswers!: () => void;
      const hold = new Promise<void>((resolve) => {
        releaseAnswers = resolve;
      });
      const stalled: Route[] = [];
      const continuing: Promise<void>[] = [];
      let held = true;
      const stallHandler = (route: Route) => {
        if (!held || route.request().method() !== 'POST') return route.fallback();
        stalled.push(route);
        const pending = hold.then(() => route.continue());
        continuing.push(pending);
        return pending;
      };
      await patientPage.route(answerUrl, stallHandler);
      try {
        const timing = await timeEmergencyInsertion(patientPage);
        await patientPage.getByRole('checkbox', { name: 'Chest pain', exact: true }).tap();
        await expect.poll(() => stalled.length).toBe(1);
        await expect(emergency.getByText(SN_EMERGENCY_NOW.title, { exact: true })).toBeVisible();
        await expect(emergency.getByText(SN_EMERGENCY_NOW.instruction, { exact: true })).toBeVisible();
        await expect(emergency.getByText(SN_EMERGENCY_NOW.status_sending, { exact: true })).toBeVisible();
        const elapsed = await timing.evaluate((state) => state.elapsed);
        await timing.dispose();
        expect(elapsed, 'Chest pain tap to .emergency DOM insertion (ms)').not.toBeNull();
        expect(elapsed!).toBeGreaterThanOrEqual(0);
        expect(elapsed!).toBeLessThan(10);
        await expectNoPatientJargon(patientPage);
      } finally {
        held = false;
        releaseAnswers();
        await Promise.all(continuing);
        await patientPage.unroute(answerUrl, stallHandler);
      }

      await expect(emergency.getByText(SN_EMERGENCY_NOW.status_confirmed, { exact: true })).toBeVisible();
      await expect(patientPage.getByTestId('companion-status')).toHaveText(COMPANION_BANNERS.paused_emergency);

      await expect
        .poll(async () => {
          const msgs = await getMessages(request, token, caseA.threadId);
          return msgs.filter((m) => m.type === 'safety_net');
        })
        .toHaveLength(1);
      const finalMsgs = await getMessages(request, token, caseA.threadId);
      const [safetyNet] = finalMsgs.filter((m) => m.type === 'safety_net');
      expect(safetyNet.body).toMatchObject({
        item_id: 'sn.emergency_now',
        escalated_to_category: 1,
        superseded_category: 2,
        discloses_result: false,
      });
      expectEd25519(safetyNet);
      const threadAfter = await json<{ category: number }>(
        await request.get(`${env.relayUrl}/v1/threads/${caseA.threadId}`, { headers: bearer(token) }),
      );
      expect(threadAfter.category).toBe(1);
    } finally {
      try {
        await setChaos(false);
        expect(await getChaos(), 'GET /v1/demo/chaos must confirm llm_chaos_offline=false').toEqual({
          llm_chaos_offline: false,
        });
      } finally {
        await Promise.all([pacsContext.close(), mobileContext.close()]);
      }
    }
  });
});
