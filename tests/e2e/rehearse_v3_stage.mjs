#!/usr/bin/env node
/**
 * OpenPACS + Hilum v3 -- Automated 5-Minute Theater-1 Visual Dress Rehearsal (AGENT_RUNTIME=replay)
 *
 * Walks the full docs/pitch/DEMO_SCRIPT_V3.md run-of-show (Beats 1-3, 0:55-4:55) at both
 * 1600x960 and 1920x1080, capturing PNG screenshots of every beat and recording layout/geometry,
 * PACS width (>= 660px), scrollbar, badge, timing, and audit chain telemetry.
 *
 * Usage:
 *   node tests/e2e/rehearse_v3_stage.mjs [--out /path/to/rehearsal]
 */
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { withDemoPopover } from './stage-demo.cjs';
import { existsSync, mkdirSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { performance } from 'node:perf_hooks';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const localRequire = createRequire(resolve(__dirname, 'package.json'));
let chromium;
try {
  ({ chromium } = localRequire('@playwright/test'));
} catch {
  const fallback = process.env.PLAYWRIGHT_TEST_PATH
    ? createRequire(resolve(process.env.PLAYWRIGHT_TEST_PATH, 'package.json'))
    : createRequire(resolve(__dirname, '../../../wt-staging/tests/e2e/package.json'));
  ({ chromium } = fallback('@playwright/test'));
}

const URLS = {
  clinician: (process.env.CLINICIAN_URL || 'http://localhost:3100').replace(/\/$/, ''),
  relay: (process.env.RELAY_URL || 'http://127.0.0.1:8100').replace(/\/$/, ''),
};

const PACS_IFRAME = 'iframe[title="OpenPACS Viewer"]';
const PHONE_IFRAME = 'iframe[title="Clinician Mobile EHR"]';
const PATIENT_IFRAME = 'iframe[title="Patient Care Portal"]';
const TURN_TIMEOUT = 45_000;

const VIEWPORTS = [
  { tag: '1600x960', width: 1600, height: 960 },
  { tag: '1920x1080', width: 1920, height: 1080 },
];

const ACCESSION = {
  a: 'SYN-ACC-A001',
  b: 'SYN-ACC-B001',
  c: 'SYN-ACC-C001',
  d: 'SYN-ACC-D002',
};

function parseArgs(argv) {
  const opts = {
    outDir: resolve(__dirname, '../../../wt-staging/.orchestration/phase3/rehearsal'),
    beats: new Set(['1', '2', '3']),
    viewports: VIEWPORTS,
  };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--out' && argv[i + 1]) opts.outDir = resolve(argv[++i]);
    else if (argv[i] === '--beats' && argv[i + 1]) opts.beats = new Set(argv[++i].split(',').map((s) => s.trim()));
    else if (argv[i] === '--viewports' && argv[i + 1]) {
      const want = new Set(argv[++i].split(',').map((s) => s.trim()));
      opts.viewports = VIEWPORTS.filter((v) => want.has(v.tag));
    }
  }
  return opts;
}

const btn = (root, name) => root.getByRole('button', { name, exact: true });

async function fetchJson(url, init = {}, expected = 200) {
  const res = await fetch(url, init);
  const text = await res.text();
  if (res.status !== expected) {
    throw new Error(`${init.method || 'GET'} ${url} expected ${expected}, got ${res.status}: ${text.slice(0, 200)}`);
  }
  return text ? JSON.parse(text) : {};
}

async function getViewport(sidebar) {
  return sidebar.evaluate((el) => {
    const viewer = el.ownerDocument.defaultView?.openpacsViewer;
    if (!viewer) return null;
    const pane = viewer.getViewportState().viewports[0];
    if (!pane) return null;
    return {
      series_instance_uid: pane.series_instance_uid,
      sop_instance_uid: pane.sop_instance_uid,
      frame1: pane.frame1,
      slice_count: pane.slice_count,
      undo: viewer.getUndoStackDepth(),
    };
  });
}

async function pollUntil(fn, label, timeout = TURN_TIMEOUT, interval = 80) {
  const deadline = performance.now() + timeout;
  let last;
  while (performance.now() < deadline) {
    last = await fn();
    if (last) return last;
    await new Promise((r) => setTimeout(r, interval));
  }
  throw new Error(`Timed out waiting for ${label} (last=${JSON.stringify(last)})`);
}

async function ensureEnrolledCaseA(page) {
  const radLogin = await fetchJson(`${URLS.relay}/v1/dev/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      participant_id: 'demo-radiologist',
      role: 'radiologist',
      actor_type: 'human',
      actor_display: 'Dr. Marcus Chen',
      actor_credential: 'MD',
    }),
  });
  const radToken = radLogin.token;
  const caseAParty = `demo-patient-${randomUUID().slice(0, 8)}`;
  const thread = await fetchJson(`${URLS.relay}/v1/threads`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${radToken}` },
    body: JSON.stringify({
      accession: ACCESSION.a,
      scenario_id: 'hero.dvt-pe',
      patient_ref: 'Patient/syn-patient-casea',
      category: 2,
      participants: [
        { participant_id: 'demo-radiologist', role: 'radiologist', actor_type: 'human' },
        { participant_id: 'demo-provider', role: 'ordering_provider', actor_type: 'human' },
        { participant_id: 'demo-covering-do', role: 'covering_provider', actor_type: 'human' },
        { participant_id: 'demo-covering-pa', role: 'covering_provider', actor_type: 'human' },
        { participant_id: 'demo-covering-np', role: 'covering_provider', actor_type: 'human' },
        { participant_id: 'demo-technologist', role: 'technologist', actor_type: 'human' },
        { participant_id: 'demo-navigator', role: 'care_navigator', actor_type: 'human' },
        { participant_id: caseAParty, role: 'patient', actor_type: 'human' },
        { participant_id: 'radiologist-agent', role: 'radiologist', actor_type: 'agent' },
        { participant_id: 'provider-agent', role: 'ordering_provider', actor_type: 'agent' },
        { participant_id: 'technologist-agent', role: 'technologist', actor_type: 'agent' },
        { participant_id: 'navigator-agent', role: 'care_navigator', actor_type: 'agent' },
      ],
    }),
  }, 201);
  await fetchJson(`${URLS.relay}/v1/human/actions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${radToken}` },
    body: JSON.stringify({
      thread_id: thread.thread_id,
      action: 'post',
      type: 'finding',
      visibility: { scope: 'clinical_only' },
      idempotency_key: `rehearsal-casea-finding:${thread.thread_id}`,
      body: {
        category: 2,
        accession: ACCESSION.a,
        summary: 'Acute right popliteal vein DVT',
      },
    }),
  }, 202);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.getByTestId('stage-shell').waitFor({ state: 'visible', timeout: 20_000 });
  return selectStageCase(page, 'a', false);
}

async function selectStageCase(page, id, forceReset = true) {
  await page.getByTestId(`stage-case-${id}`).click();
  const ready = page.locator('.stage-status').filter({ hasText: `Case ${id.toUpperCase()} ready` });
  await ready.waitFor({ state: 'attached', timeout: 20_000 });
  let expectedTid = null;
  if (forceReset) {
    const created = page.waitForResponse(
      (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/threads',
      { timeout: 20_000 },
    );
    await btn(page, 'Reset').click();
    const res = await created;
    if (res.status() !== 201) throw new Error(`Reset Case ${id} returned ${res.status()}`);
    const body = await res.json();
    expectedTid = body.thread_id;
    await withDemoPopover(page, () => pollUntil(async () => {
      const href = await page.getByRole('link', { name: 'Clinician', exact: true }).getAttribute('href');
      const phoneSrc = await page.locator(PHONE_IFRAME).getAttribute('src');
      const curPacsSrc = await page.locator(PACS_IFRAME).getAttribute('src');
      return Boolean(href?.includes(expectedTid) && phoneSrc?.includes(expectedTid) && curPacsSrc?.includes(expectedTid));
    }, `Reset Case ${id} binding to ${expectedTid}`, 20_000, 60));
    await ready.waitFor({ state: 'attached', timeout: 20_000 });
    await page.waitForTimeout(400);
  }
  const clinHref = await withDemoPopover(page, () => page.getByRole('link', { name: 'Clinician', exact: true }).getAttribute('href'));
  const tid = new URL(clinHref).searchParams.get('thread_id');
  const pacsSrc = await page.locator(PACS_IFRAME).getAttribute('src');
  const study = new URL(pacsSrc).searchParams.get('StudyInstanceUIDs');
  const frame = page.frameLocator(PACS_IFRAME);
  await frame.locator(`html[data-openpacs-study-ready="${study}"]`).waitFor({ timeout: 25_000 });
  const sidebar = frame.getByTestId('openpacs-sidebar');
  await sidebar.waitFor({ state: 'visible', timeout: 15_000 });
  await sidebar.getByText('Waiting for activity.', { exact: true }).waitFor({ state: 'attached', timeout: 15_000 });
  return { tid, study, frame, sidebar, wire: page.locator('section.stage-wire') };
}

async function submitPacs(page, sidebar, text) {
  const respWait = page.waitForResponse(
    (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/r/v1/pacs-agent/turn',
    { timeout: TURN_TIMEOUT },
  );
  await sidebar.getByRole('textbox').fill(text);
  await btn(sidebar, 'Send').click();
  const resp = await respWait;
  if (resp.status() !== 200) throw new Error(`PACS turn "${text}" returned ${resp.status()}`);
  await sidebar.locator('.agent-turn').waitFor({ state: 'visible', timeout: TURN_TIMEOUT });
}

async function inspectGeometry(page, vp, consoleErrors, pageErrors) {
  const pacsBox = await page.locator(PACS_IFRAME).boundingBox();
  const wireBox = await page.locator('section.stage-wire').boundingBox();
  const sidebarVisible = await page.frameLocator(PACS_IFRAME).getByTestId('openpacs-sidebar').isVisible();
  const replayBadge = await page.getByTestId('stage-replay-badge').textContent();
  const dom = await page.evaluate(() => {
    const docEl = document.documentElement;
    const clipped = [];
    for (const el of document.querySelectorAll('.stage-shell button, .stage-shell .stage-status:not(.sr-only), .stage-shell .wire-bubble, .stage-shell .option-card, .stage-shell .disclosure-card')) {
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || el.clientWidth === 0) continue;
      const dx = Math.round(el.scrollWidth - el.clientWidth);
      const dy = Math.round(el.scrollHeight - el.clientHeight);
      if (dx > 3 && cs.overflowX !== 'auto' && cs.overflowX !== 'scroll') {
        clipped.push({
          tag: el.tagName.toLowerCase(),
          cls: typeof el.className === 'string' ? el.className : '',
          text: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 48),
          dx,
          dy,
        });
      }
    }
    return {
      doc_scroll_width: docEl.scrollWidth,
      doc_client_width: docEl.clientWidth,
      doc_scroll_height: docEl.scrollHeight,
      doc_client_height: docEl.clientHeight,
      has_horizontal_overflow: docEl.scrollWidth > docEl.clientWidth,
      clipped_count: clipped.length,
      clipped_sample: clipped.slice(0, 5),
    };
  });
  return {
    viewport: vp.tag,
    pacs_width: pacsBox ? Math.round(pacsBox.width) : 0,
    pacs_height: pacsBox ? Math.round(pacsBox.height) : 0,
    pacs_width_ok: Boolean(pacsBox && pacsBox.width >= 660),
    pacs_sidebar_visible: sidebarVisible,
    wire_width: wireBox ? Math.round(wireBox.width) : 0,
    replay_badge: (replayBadge || '').trim(),
    console_errors: consoleErrors.length,
    page_errors: pageErrors.length,
    ...dom,
  };
}

async function runViewportRehearsal(browser, vp, outDir, beats) {
  const startedAt = performance.now();
  const context = await browser.newContext({
    viewport: { width: vp.width, height: vp.height },
    serviceWorkers: 'block',
  });
  const page = await context.newPage();
  const consoleErrors = [];
  const pageErrors = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  });
  page.on('pageerror', (err) => pageErrors.push(String(err)));

  const captures = [];
  const capture = async (slug, beat, note) => {
    const filename = `${vp.tag}_${slug}.png`;
    const filePath = resolve(outDir, filename);
    await page.screenshot({ path: filePath, fullPage: false });
    const geom = await inspectGeometry(page, vp, consoleErrors, pageErrors);
    const entry = {
      slug,
      beat,
      note,
      file: filename,
      elapsed_sec: Number(((performance.now() - startedAt) / 1000).toFixed(2)),
      ...geom,
    };
    captures.push(entry);
    console.log(
      `  [${vp.tag}] ${slug}: pacs=${geom.pacs_width}px wire=${geom.wire_width}px sidebar=${geom.pacs_sidebar_visible} overflow=${geom.has_horizontal_overflow} clipped=${geom.clipped_count} (${entry.elapsed_sec}s)`,
    );
    if (!geom.pacs_width_ok) throw new Error(`${vp.tag} ${slug}: PACS width ${geom.pacs_width}px < 660px`);
    if (!geom.pacs_sidebar_visible) throw new Error(`${vp.tag} ${slug}: OpenPACS sidebar collapsed`);
    if (geom.has_horizontal_overflow) throw new Error(`${vp.tag} ${slug}: horizontal overflow ${geom.doc_scroll_width} > ${geom.doc_client_width}`);
    return entry;
  };

  try {
    await page.goto(`${URLS.clinician}/stage`, { waitUntil: 'domcontentloaded' });
    await page.getByTestId('stage-shell').waitFor({ state: 'visible', timeout: 20_000 });
    await page.getByTestId('stage-replay-badge').getByText('REPLAY', { exact: true }).waitFor({ timeout: 10_000 });

    // --- BEAT 1 (0:55 - 2:15): Case A GSV + Cine + 1-click Undo ---
    if (beats.has('1')) {
    const caseA = await ensureEnrolledCaseA(page);
    await caseA.sidebar.getByRole('tab', { name: 'Assistant' }).click();
    await submitPacs(page, caseA.sidebar, 'open the right great saphenous vein');
    await pollUntil(async () => {
      const st = await getViewport(caseA.sidebar);
      return st && st.slice_count === 100 ? st : null;
    }, 'Case A R GSV 100-slice series');
    const preCine = await getViewport(caseA.sidebar);

    await submitPacs(page, caseA.sidebar, 'go and scroll through that series');
    await pollUntil(async () => {
      const st = await getViewport(caseA.sidebar);
      return st && st.frame1 > 1 ? st : null;
    }, 'Case A cine playback frame > 1', 15_000, 40);
    await capture('01_beat1_casea_gsv_cine', 'Beat 1 (1:00-1:12)', 'Case A R GSV loaded + live CinePlayer active');

    const stopBtn = btn(caseA.sidebar, 'Stop');
    if (await stopBtn.isVisible()) await stopBtn.click();
    await pollUntil(async () => {
      const st = await getViewport(caseA.sidebar);
      return st && st.undo > preCine.undo ? st : null;
    }, 'Case A single Undo entry', 15_000, 60);
    await btn(caseA.sidebar, 'Undo').click();
    await pollUntil(async () => {
      const st = await getViewport(caseA.sidebar);
      return st && st.frame1 === preCine.frame1 && st.series_instance_uid === preCine.series_instance_uid ? st : null;
    }, 'Case A Undo exact restore', 15_000, 60);

    // --- BEAT 1 cont. (1:16 - 1:56): Case B CTPA Rad <-> Tech + +10m ---
    // Optional Case B bifurcation vision cut per DEMO_SCRIPT_V3.md:43,127 in replay mode.
    const caseB = await selectStageCase(page, 'b', true);
    await page.getByTestId('stage-patient-idle').getByText('Patient Portal Idle -- Clinical team coordinating first').waitFor({ timeout: 10_000 });
    await btn(caseB.wire, 'Rad <-> Tech').click();
    const techRow = caseB.wire.locator('li.side-tech[data-lane="rad-tech"]').filter({ hasText: /ED CT Bay 2/i }).first();
    await techRow.locator('.wire-verified').getByText('Verified signature', { exact: true }).waitFor({ timeout: TURN_TIMEOUT });
    await capture('02_beat1_caseb_rad_tech', 'Beat 1 (1:31-1:44)', 'Case B Rad <-> Tech ED CT Bay 2 verified; patient idle');

    await btn(caseB.wire, 'All').click();
    const [warp10] = await withDemoPopover(page, () => Promise.all([
      page.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/demo/time-warp',
        { timeout: 15_000 },
      ),
      btn(page.getByTestId('time-warp-bar'), '+10m').click(),
    ]));
    if (warp10.status() !== 200) throw new Error('Case B +10m time-warp failed');
    const acute10 = caseB.wire.locator('[data-prompt-kind="acute_10m"]');
    await acute10.getByText('Wait 5 more minutes', { exact: false }).waitFor({ timeout: TURN_TIMEOUT });
    await capture('03_beat1_caseb_timewarp_10m', 'Beat 1 (1:49-1:56)', 'Case B +10m escalation OptionCard');
    const escalateBtn = acute10.getByRole('button', { name: /escalat|covering/i }).first();
    await escalateBtn.click();

    // --- BEAT 1 cont. (1:57 - 2:15): Case A 911 (<10ms) + Zoop into Report ---
    const caseA2 = await selectStageCase(page, 'a', false);
    const patFrame = page.frameLocator(PATIENT_IFRAME);
    await page.locator(PATIENT_IFRAME).waitFor({ state: 'visible', timeout: 15_000 });
    const startCheckin = patFrame.getByRole('button', { name: 'Start Urgent Symptom Check', exact: true });
    const chestPain = patFrame.getByRole('checkbox', { name: 'Chest pain', exact: true });
    await pollUntil(
      async () => (await chestPain.isVisible()) || (await startCheckin.isVisible()),
      'Case A patient portal CTA or checklist',
      15_000,
    );
    if (await startCheckin.isVisible()) {
      await startCheckin.click();
      await chestPain.waitFor({ state: 'visible', timeout: 15_000 });
    }
    const emergencyMs = await patFrame.locator('body').evaluate(() => {
      window.__reh911 = new Promise((resolveMs) => {
        document.addEventListener('click', () => {
          const t0 = performance.now();
          const obs = new MutationObserver(() => {
            if (document.querySelector('.emergency')) {
              obs.disconnect();
              resolveMs(performance.now() - t0);
            }
          });
          obs.observe(document.body, { childList: true, subtree: true });
        }, { capture: true, once: true });
      });
      return true;
    });
    if (!emergencyMs) throw new Error('Failed to attach 911 MutationObserver');
    await chestPain.click();
    const measured911Ms = await patFrame.locator('body').evaluate(() => window.__reh911);
    await patFrame.locator('.emergency').getByText('Call 911 now', { exact: true }).waitFor({ timeout: 5_000 });
    await patFrame.getByText('Your care team has been alerted.', { exact: true }).waitFor({ timeout: 10_000 });

    await caseA2.sidebar.getByRole('tab', { name: 'Report' }).click();
    const reportTabA = caseA2.sidebar.getByRole('tabpanel', { name: 'Report' });
    await btn(reportTabA, 'Zoop into Report').click();
    const confirmA = caseA2.sidebar.locator('.approval').filter({ hasText: 'Insert into report?' });
    await confirmA.waitFor({ state: 'visible', timeout: 10_000 });
    await btn(confirmA, 'Insert').click();
    await reportTabA.getByText(/Clinical communication summary|In report/i).first().waitFor({ timeout: 10_000 });
    const cap04 = await capture(
      '04_beat1_casea_911_zoop',
      'Beat 1 (1:57-2:15)',
      `Case A 911 (${Number(measured911Ms).toFixed(2)}ms) + Zoop into Report confirmed`,
    );
    cap04.emergency_911_ms = Number(Number(measured911Ms).toFixed(2));
    }

    // --- BEAT 2 (2:15 - 3:40): Case C Sign -> Consult -> 40/Between Studies -> Protocol -> Sign Order -> Scheduler ---
    if (beats.has('2')) {
    const caseC = await selectStageCase(page, 'c', true);
    await page.getByRole('button', { name: /^Reading(?: Study)?$/ }).click();
    const phoneC = page.frameLocator(PHONE_IFRAME);
    await caseC.sidebar.getByRole('tab', { name: 'Report' }).click();
    await btn(caseC.sidebar, 'Sign report').click();
    await caseC.sidebar.getByRole('heading', { name: 'Signed report' }).waitFor({ timeout: 15_000 });
    await phoneC.getByRole('tab', { name: 'Action' }).click();
    const consultBtn = phoneC
      .locator('[data-prompt-kind="incidental_provider"]')
      .getByRole('button', { name: /Not sure which protocol -- check with Radiology/i });
    await consultBtn.waitFor({ state: 'visible', timeout: TURN_TIMEOUT });
    await consultBtn.click();
    const radProtRow = caseC.wire.locator('li').filter({ has: page.locator('[data-prompt-kind="incidental_rad_protocol"]') }).first();
    await radProtRow.getByText('Held until', { exact: false }).waitFor({ timeout: TURN_TIMEOUT });
    await radProtRow.locator('.wire-verified').getByText('Verified signature', { exact: true }).waitFor({ timeout: TURN_TIMEOUT });
    await capture('05_beat2_casec_sign_and_consult', 'Beat 2 (2:15-2:53)', 'Case C signed + background consult buffered');

    await withDemoPopover(page, () => btn(page, '40').click());
    await btn(page, 'Between Studies').click();
    const reveal = caseC.wire.getByTestId('between-studies-reveal');
    await reveal.getByText('While you read 40 cases', { exact: false }).waitFor({ timeout: 10_000 });
    await capture('06_beat2_casec_between_studies', 'Beat 2 (2:54-3:07)', 'Case C 40 cases read + Between Studies reveal');

    // G4-6(b) lock: select chemical-shift adrenal MRI without contrast ONLY.
    await reveal
      .locator('[data-prompt-kind="incidental_rad_protocol"]')
      .getByRole('button', { name: /without IV contrast, chemical-shift adrenal protocol/i })
      .click();
    const signOrderBtn = btn(phoneC.locator('[data-prompt-kind="provider_sign_recommended_order"]'), 'Sign order');
    await signOrderBtn.waitFor({ state: 'visible', timeout: TURN_TIMEOUT });
    await phoneC.getByRole('tab', { name: 'Alert', exact: true }).click();
    const ackC = btn(phoneC, 'Acknowledge Receipt');
    await ackC.waitFor({ state: 'visible', timeout: 10_000 });
    await ackC.click();
    await phoneC.getByRole('tab', { name: 'Action' }).click();
    await signOrderBtn.click();
    const schedCard = caseC.wire.getByTestId('scheduler-preauth-card');
    await schedCard.getByText('Same-Day FOV Exam Consolidation', { exact: false }).first().waitFor({ timeout: TURN_TIMEOUT });
    await caseC.wire
      .locator('li.side-scheduler')
      .filter({ has: page.getByTestId('scheduler-preauth-card') })
      .locator('.wire-verified')
      .getByText('Verified signature', { exact: true })
      .first()
      .waitFor({ timeout: TURN_TIMEOUT });
    await btn(caseC.wire, 'Provider <-> Scheduler').click();
    await capture('07_beat2_casec_signed_scheduler', 'Beat 2 (3:14-3:40)', 'Case C signed MRI + Scheduler open-bore pre-auth');
    await btn(caseC.wire, 'All').click();
    }

    // --- BEAT 3 (3:40 - 4:55): Case D 3A Disclosure -> 3B Hold -> Callback 1-3 PM -> Sign Anyway -> Verbal Consult Addendum ---
    if (beats.has('3')) {
    const caseD = await selectStageCase(page, 'd', true);
    const questionD = 'Does this patient have any history of cancer or outside oncology reports?';
    await page.getByRole('button', { name: /^3A(?::|$)/ }).click();
    await page.locator('.stage-status').filter({ hasText: /Scenario 3A set/i }).waitFor({ state: 'attached', timeout: 10_000 });
    await submitPacs(page, caseD.sidebar, questionD);
    const cancelInsert = btn(caseD.sidebar.locator('.approval'), 'Cancel');
    if (await cancelInsert.isVisible()) await cancelInsert.click();
    const reqDiscBtn = caseD.sidebar.locator('.proposed-actions').getByRole('button', { name: /patient summary|continuity summary|approval.*summary|summary.*approval|disclosure/i }).first();
    await reqDiscBtn.waitFor({ state: 'visible', timeout: 15_000 });
    await reqDiscBtn.click();
    const discGate = caseD.wire.getByTestId('disclosure-gate');
    await discGate.waitFor({ state: 'visible', timeout: TURN_TIMEOUT });
    await discGate.getByTestId('approve-disclosure').click();
    await page.getByTestId('stage-patient-idle').getByText(
      'Summary approved by the care team. No patient is enrolled on this case yet.',
      { exact: true },
    ).waitFor({ timeout: 15_000 });
    await capture('08_beat3_cased_3a_disclosure', 'Beat 3 (3:40-4:05)', 'Case D 3A outside oncology + disclosure approved (patient idle)');

    await page.getByRole('button', { name: /^3B(?::|$)/ }).click();
    await page.locator('.stage-status').filter({ hasText: /Scenario 3B set/i }).waitFor({ state: 'attached', timeout: 10_000 });
    const clinicianLink = page.getByRole('link', { name: 'Clinician', exact: true });
    const variantHref = await withDemoPopover(page, () => clinicianLink.getAttribute('href'));
    caseD.tid = new URL(variantHref).searchParams.get('thread_id');
    await submitPacs(page, caseD.sidebar, questionD);
    const holdAction = caseD.sidebar.locator('.proposed-actions').getByRole('button', { name: /(?:hold|keep).*draft/i }).first();
    await holdAction.waitFor({ state: 'visible', timeout: 15_000 });
    await holdAction.click();
    await caseD.sidebar.getByRole('tab', { name: 'Report' }).click();
    await caseD.sidebar.getByText('Held in draft -- awaiting clinician contact', { exact: true }).waitFor({ timeout: 10_000 });
    await capture('09_beat3_cased_3b_hold', 'Beat 3 (4:06-4:18)', 'Case D 3B first-contact hold in draft (Sign disabled)');

    // G4-6(c) lock: click Callback 1-3 PM only.
    const [warp3h] = await withDemoPopover(page, () => Promise.all([
      page.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/demo/time-warp',
        { timeout: 15_000 },
      ),
      btn(page.getByTestId('time-warp-bar'), 'Callback 1-3 PM').click(),
    ]));
    if (warp3h.status() !== 200) throw new Error('Case D Callback 1-3 PM time-warp failed');
    const cbCard = caseD.wire.getByTestId('callback-reminder-card');
    await cbCard.getByText('555-0198', { exact: false }).first().waitFor({ timeout: TURN_TIMEOUT });
    await cbCard.getByText('1:00-3:00 PM', { exact: false }).first().waitFor({ timeout: TURN_TIMEOUT });
    await capture('10_beat3_cased_3b_callback', 'Beat 3 (4:19-4:32)', 'Case D 3B +3h Callback Reminder Card');

    // Release hold -> Sign report -> Sign anyway -> AgentWire Log a verbal consultation ONLY (G4-6a) -> Zoop Addendum.
    await btn(caseD.sidebar, 'Hold in draft').click();
    await btn(caseD.sidebar, 'Sign report').click();
    const signAnyway = btn(caseD.sidebar, 'Sign anyway');
    await signAnyway.waitFor({ state: 'visible', timeout: 15_000 });
    await signAnyway.click();
    await caseD.sidebar.getByRole('heading', { name: 'Signed report' }).waitFor({ timeout: 15_000 });
    await btn(page, 'Between Studies').click();
    const verbalBtn = caseD.wire
      .locator('[data-prompt-kind="forgotten_doc"]')
      .getByRole('button', { name: 'Log a verbal consultation', exact: true })
      .first();
    let forgottenDocMissing = false;
    try {
      await verbalBtn.waitFor({ state: 'visible', timeout: 6_000 });
      await verbalBtn.click();
    } catch {
      forgottenDocMissing = true;
      // Honest replay-gap telemetry: radiologist.forgotten_doc.json is absent in replay cassettes;
      // post the exact human radiologist status AgentWire.tsx:355 sends so Zoop Addendum UI is still captured.
      const radLogin = await fetchJson(`${URLS.relay}/v1/dev/login`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          participant_id: 'demo-radiologist',
          role: 'radiologist',
          actor_type: 'human',
          actor_display: 'Dr. Marcus Chen',
          actor_credential: 'MD',
        }),
      });
      await fetchJson(`${URLS.relay}/v1/human/actions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${radLogin.token}` },
        body: JSON.stringify({
          thread_id: caseD.tid,
          action: 'post',
          type: 'status',
          visibility: { scope: 'clinical_only' },
          idempotency_key: `rehearsal-verbal-consult:${caseD.tid}`,
          body: { code: 'result_communicated', note: 'rad_noted: Verbal consultation logged' },
        }),
      }, 202);
    }

    // Retrigger Report.tsx useCommunicationSummary immediately (works around Report.tsx:263 10s poll lag).
    await caseD.sidebar.getByRole('tab', { name: 'Assistant' }).click();
    await caseD.sidebar.getByRole('tab', { name: 'Report' }).click();
    await page.waitForResponse(
      (r) =>
        r.request().method() === 'GET' &&
        new URL(r.url()).pathname === `/v1/threads/${caseD.tid}/messages` &&
        r.frame().url().includes(':3000'),
      { timeout: 10_000 },
    );
    await new Promise((r) => setTimeout(r, 400));
    const reportTabD = caseD.sidebar.getByRole('tabpanel', { name: 'Report' });
    const zoopD = btn(reportTabD, 'Zoop into Report');
    await zoopD.waitFor({ state: 'visible', timeout: 15_000 });
    await zoopD.click();
    const confirmD = caseD.sidebar.locator('.approval').filter({ hasText: 'Insert into report?' });
    await confirmD.waitFor({ state: 'visible', timeout: 10_000 });
    await btn(confirmD, 'Insert').click();
    await confirmD.waitFor({ state: 'hidden', timeout: 10_000 });
    await new Promise((r) => setTimeout(r, 500));
    const reportTextAfterInsert = await reportTabD.innerText();
    const alertVisible = await caseD.sidebar.getByRole('alert').isVisible();
    if (alertVisible) {
      const alertText = await caseD.sidebar.getByRole('alert').innerText();
      throw new Error(`Case D Zoop Insert showed sidebar alert: ${alertText}`);
    }
    if (reportTextAfterInsert.includes('No addendum.')) {
      throw new Error(`Case D Addendum remained empty after Zoop Insert. Report tab text:\n${reportTextAfterInsert}`);
    }
    const cap11 = await capture(
      '11_beat3_cased_3b_verbal_addendum',
      'Beat 3 (4:33-4:55)',
      forgottenDocMissing
        ? 'Case D 3B signed report -> Zoop Addendum (NOTE: radiologist.forgotten_doc.json missing in replay)'
        : 'Case D 3B verbal consultation -> Zoop Addendum',
    );
    cap11.forgotten_doc_cassette_missing = forgottenDocMissing;
    }

    return {
      viewport: vp.tag,
      total_sec: Number(((performance.now() - startedAt) / 1000).toFixed(2)),
      console_errors: consoleErrors,
      page_errors: pageErrors,
      captures,
    };
  } finally {
    await context.close();
  }
}

function resetCleanFhirCohort() {
  const py = [
    resolve(__dirname, '../../../hilum/.venv/bin/python'),
    resolve(__dirname, '../../.venv/bin/python'),
    'python3',
  ].find((p) => p === 'python3' || existsSync(p));
  const script = resolve(__dirname, '../../scripts/seed_sample.py');
  execFileSync(py, [script, '--fhir-only', '--require-hapi'], { stdio: 'inherit' });
}

async function main() {
  const { outDir, beats, viewports } = parseArgs(process.argv.slice(2));
  mkdirSync(outDir, { recursive: true });

  const modeInfo = await fetchJson(`${URLS.relay}/v1/demo/mode`);
  const activeMode = modeInfo.demo_mode || modeInfo.mode || 'unknown';
  if (activeMode !== 'replay') {
    throw new Error(`Refusing visual dress rehearsal outside AGENT_RUNTIME=replay (got mode=${activeMode})`);
  }

  console.log(`\n=== V3 Theater-1 Visual Dress Rehearsal [mode=${activeMode}, beats=${[...beats].join(',')}, out=${outDir}] ===`);
  const browser = await chromium.launch();
  const runs = [];
  try {
    for (const vp of viewports) {
      resetCleanFhirCohort();
      console.log(`\n--- Viewport ${vp.tag} ---`);
      runs.push(await runViewportRehearsal(browser, vp, outDir, beats));
    }
  } finally {
    await browser.close();
  }

  const audit = await fetchJson(`${URLS.relay}/v1/audit/verify`);
  if (!audit.ok) throw new Error(`Audit chain verify failed: ${JSON.stringify(audit)}`);

  const allCaptures = runs.flatMap((r) => r.captures);
  const summary = {
    generated_at: new Date().toISOString(),
    mode: activeMode,
    audit_verify: { ok: audit.ok, length: audit.length, first_broken_index: audit.first_broken_index },
    total_screenshots: allCaptures.length,
    min_pacs_width_px: Math.min(...allCaptures.map((c) => c.pacs_width)),
    any_horizontal_overflow: allCaptures.some((c) => c.has_horizontal_overflow),
    any_sidebar_collapsed: allCaptures.some((c) => !c.pacs_sidebar_visible),
    total_clipped_elements: allCaptures.reduce((sum, c) => sum + c.clipped_count, 0),
    total_console_errors: runs.reduce((sum, r) => sum + r.console_errors.length, 0),
    total_page_errors: runs.reduce((sum, r) => sum + r.page_errors.length, 0),
    case_b_bifurcation_vision: 'skipped_per_DEMO_SCRIPT_V3_cut_rule_in_replay',
    missing_replay_cassettes: allCaptures.some((c) => c.forgotten_doc_cassette_missing)
      ? ['radiologist.forgotten_doc.json']
      : [],
    runs,
  };

  const metricsPath = resolve(outDir, 'metrics.json');
  writeFileSync(metricsPath, JSON.stringify(summary, null, 2) + '\n');
  console.log(
    `\n=== DRESS REHEARSAL PASS: ${summary.total_screenshots} PNGs, min_pacs=${summary.min_pacs_width_px}px, overflow=${summary.any_horizontal_overflow}, clipped=${summary.total_clipped_elements}, audit_ok=${audit.ok} ===\n`,
  );
}

main().catch((err) => {
  console.error('\n[DRESS REHEARSAL FAILED]', err);
  process.exit(1);
});
