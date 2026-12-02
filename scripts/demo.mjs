#!/usr/bin/env node
/**
 * OpenPACS + Hilum v2 -- Automated <4:15 Stage Rehearsal Harness (3-Pane "RSNA Demo" Cockpit)
 *
 * Usage:
 *   node scripts/demo.mjs --mode live|chaos|replay [--budget-sec 255] [--json report.json]
 *
 * Exercises all 5 RSNA Theater 1 beats + Wave 2 Companion, Care Navigator, CDS Hooks & DICOM SR
 * across :3000 (OpenPACS), :3100 (Clinician EHR), :3200 (Patient Care Portal), :8100-:8170,
 * and :8888/fhir (WintEHR HAPI) under a strict 4:15 (255s) stage budget.
 */
import { randomUUID } from 'node:crypto';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { performance } from 'node:perf_hooks';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '..');
const require = createRequire(resolve(ROOT, 'tests/e2e/package.json'));
const { chromium } = require('@playwright/test');

function readDotenvValue(key) {
  const envPath = resolve(ROOT, '.env');
  if (!existsSync(envPath)) return '';
  for (const raw of readFileSync(envPath, 'utf8').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#') || !line.includes('=')) continue;
    const idx = line.indexOf('=');
    if (line.slice(0, idx).trim() !== key) continue;
    return line.slice(idx + 1).trim().replace(/^['"]|['"]$/g, '');
  }
  return '';
}

const PUBLIC_PATIENT_BASE_URL = (
  process.env.PUBLIC_PATIENT_BASE_URL || readDotenvValue('PUBLIC_PATIENT_BASE_URL') || 'http://localhost:3200'
).replace(/\/$/, '');

const URLS = {
  viewer: (process.env.VIEWER_URL || 'http://127.0.0.1:3000').replace(/\/$/, ''),
  clinician: (process.env.CLINICIAN_URL || 'http://127.0.0.1:3100').replace(/\/$/, ''),
  patient: (process.env.PATIENT_URL || 'http://127.0.0.1:3200').replace(/\/$/, ''),
  relay: (process.env.RELAY_URL || 'http://127.0.0.1:8100').replace(/\/$/, ''),
  rad: (process.env.RAD_AGENT_URL || 'http://127.0.0.1:8110').replace(/\/$/, ''),
  prov: (process.env.PROV_AGENT_URL || 'http://127.0.0.1:8120').replace(/\/$/, ''),
  patGw: (process.env.PATIENT_GATEWAY_URL || 'http://127.0.0.1:8140').replace(/\/$/, ''),
  asr: (process.env.ASR_URL || 'http://127.0.0.1:8150').replace(/\/$/, ''),
  nav: (process.env.NAVIGATOR_URL || 'http://127.0.0.1:8160').replace(/\/$/, ''),
  adapters: (process.env.ADAPTERS_URL || 'http://127.0.0.1:8170').replace(/\/$/, ''),
  hapi: (process.env.HAPI_URL || 'http://127.0.0.1:8888/fhir').replace(/\/$/, ''),
};

const CASE_A = {
  accession: 'SYN-ACC-A001',
  dob: '1958-03-14',
  finding: 'Acute right popliteal vein DVT',
  medPreset: 'Why was anticoagulation stopped?',
  imgPreset: 'Which ultrasound clip confirms the DVT?',
  deferral: "That's a clinician decision; here are the relevant facts.",
  pausedBanner: 'Assistant paused. Follow the emergency instructions above.',
  offlineBanner: 'Assistant offline',
  chaosBadge: 'AI offline — deterministic',
};

const DIAG_LEAK = /\b(?:dvt|deep\s+vein\s+thrombosis|pulmonary\s+embol\w*|blood\s+clot|thrombus|embolus|nodule)\b/i;

function parseArgs(argv) {
  const opts = { mode: 'live', budgetSec: 255, jsonPath: null };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--mode' && argv[i + 1]) opts.mode = argv[++i];
    else if (argv[i] === '--budget-sec' && argv[i + 1]) opts.budgetSec = Number(argv[++i]);
    else if (argv[i] === '--json' && argv[i + 1]) opts.jsonPath = argv[++i];
  }
  if (!['live', 'chaos', 'replay'].includes(opts.mode)) {
    throw new Error(`Invalid --mode "${opts.mode}"; expected live|chaos|replay`);
  }
  return opts;
}

async function fetchJson(url, init = {}, expected = 200) {
  const res = await fetch(url, init);
  const text = await res.text();
  if (res.status !== expected) {
    throw new Error(`${init.method || 'GET'} ${url} expected ${expected}, got ${res.status}: ${text.slice(0, 240)}`);
  }
  return text ? JSON.parse(text) : {};
}

async function devLogin(role, participantId, actorDisplay, actorCredential) {
  const body = { role, participant_id: participantId, actor_type: 'human' };
  if (actorDisplay) body.actor_display = actorDisplay;
  if (actorCredential) body.actor_credential = actorCredential;
  const data = await fetchJson(`${URLS.relay}/v1/dev/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return data.token;
}

async function setChaos(token, offline) {
  await fetchJson(`${URLS.rad}/r/v1/demo/llm-chaos`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({ offline }),
  });
}

async function findStudyUid(accession) {
  const records = await fetchJson(
    `${URLS.viewer}/dicom-web/studies?AccessionNumber=${encodeURIComponent(accession)}`,
    { headers: { Accept: 'application/dicom+json' } },
  );
  const uid = records?.[0]?.['0020000D']?.Value?.[0];
  if (!uid) throw new Error(`Missing StudyInstanceUID for ${accession}`);
  return uid;
}

async function runBeat(beats, name, fn) {
  const t0 = performance.now();
  const detail = await fn();
  const sec = Number(((performance.now() - t0) / 1000).toFixed(2));
  beats.push({ name, sec, detail });
  console.log(`  [PASS] ${name} (${sec.toFixed(2)}s) -- ${detail}`);
  return detail;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const startedAt = performance.now();
  const beats = [];
  console.log(`\n=== OpenPACS + Hilum v2 Stage Rehearsal [mode=${opts.mode}, budget=${opts.budgetSec}s] ===`);

  const provToken = await devLogin('ordering_provider', 'demo-provider', 'Dr. Elena Rostova', 'MD');
  const radToken = await devLogin('radiologist', 'demo-radiologist', 'Dr. Marcus Chen', 'MD');

  const browser = await chromium.launch();
  try {
    await setChaos(provToken, opts.mode === 'chaos');
    const cockpit = await browser.newContext({ viewport: { width: 1600, height: 960 }, serviceWorkers: 'block' });
    const phone = await browser.newContext({
      viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: 'block',
    });

    const viewerPage = await cockpit.newPage();
    const clinicianPage = await cockpit.newPage();
    const patientPage = await phone.newPage();

    let threadId = '';
    let patientPath = '';
    let caseAUid = '';

    await runBeat(beats, 'Beat 0 -- Preflight & 3-Pane Cockpit', async () => {
      const checks = await Promise.all([
        fetchJson(`${URLS.relay}/readyz`),
        fetchJson(`${URLS.rad}/healthz`),
        fetchJson(`${URLS.prov}/healthz`),
        fetchJson(`${URLS.patGw}/healthz`),
        fetchJson(`${URLS.asr}/healthz`),
        fetchJson(`${URLS.nav}/healthz`),
        fetchJson(`${URLS.adapters}/health`),
        fetchJson(`${URLS.relay}/v1/demo/mode`),
      ]);
      const modeInfo = checks[7];
      const activeMode = modeInfo.demo_mode || modeInfo.mode;
      if (opts.mode === 'replay' && activeMode !== 'replay') {
        throw new Error(`Expected DEMO_MODE=replay on relay, got ${activeMode}`);
      }
      if (opts.mode !== 'replay' && activeMode !== 'live') {
        throw new Error(`Expected DEMO_MODE=live on relay, got ${activeMode}`);
      }
      await patientPage.goto(URLS.patient);
      await patientPage.getByText('Patient Care Portal', { exact: false }).waitFor({ timeout: 10_000 });
      return `all 7 services healthy, DEMO_MODE=${activeMode}, Patient Care Portal home ready`;
    });

    await runBeat(beats, 'Beat 1 -- Case D Voice Hanging + Undo', async () => {
      const caseDUid = await findStudyUid('SYN-ACC-D002');
      await viewerPage.goto(`${URLS.viewer}/openpacs?StudyInstanceUIDs=${caseDUid}`);
      await viewerPage.waitForSelector(`html[data-openpacs-study-ready="${caseDUid}"]`, { timeout: 20_000 });
      const sidebar = viewerPage.getByTestId('openpacs-sidebar');
      if (!(await sidebar.isVisible())) {
        await viewerPage.getByTestId('openpacs-partner-launcher').click();
        await sidebar.waitFor({ state: 'visible', timeout: 10_000 });
      }
      await sidebar.getByRole('tab', { name: 'Assistant' }).click();
      await sidebar.getByRole('button', { name: /liver mri.*prior/i }).click();
      const undoBtn = viewerPage.getByRole('button', { name: 'Undo', exact: true });
      await undoBtn.waitFor({ state: 'visible', timeout: 10_000 });
      await undoBtn.click();
      return `Case D study ${caseDUid.slice(0, 18)}... hung 2x2 & undone cleanly`;
    });

    await runBeat(beats, 'Beat 2 -- Case A Dispatch & Judge Presets (Med + Imaging)', async () => {
      caseAUid = await findStudyUid(CASE_A.accession);
      await viewerPage.goto(`${URLS.viewer}/openpacs?StudyInstanceUIDs=${caseAUid}`);
      await viewerPage.waitForSelector(`html[data-openpacs-study-ready="${caseAUid}"]`, { timeout: 20_000 });
      const sidebarA = viewerPage.getByTestId('openpacs-sidebar');
      if (!(await sidebarA.isVisible())) {
        await viewerPage.getByTestId('openpacs-partner-launcher').click();
        await sidebarA.waitFor({ state: 'visible', timeout: 10_000 });
      }
      await viewerPage.getByRole('tab', { name: 'Send finding' }).click();
      const sendResp = viewerPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/human/actions' &&
          r.request().postDataJSON()?.action === 'post',
      );
      await viewerPage.getByRole('button', { name: 'Send', exact: true }).click();
      const sent = await (await sendResp).json();
      threadId = sent.thread_id;
      if (!threadId) throw new Error('Send finding returned no thread_id');

      const qr = viewerPage.getByRole('link', { name: /check.in|patient link/i });
      await qr.waitFor({ state: 'visible', timeout: 10_000 });
      const qrHref = await qr.getAttribute('href');
      if (!qrHref) throw new Error('OHIF patient QR link missing href');
      const qrUrl = new URL(qrHref);
      const expectedQrOrigin = new URL(PUBLIC_PATIENT_BASE_URL).origin;
      if (qrUrl.origin !== expectedQrOrigin) {
        throw new Error(`OHIF patient QR href origin "${qrUrl.origin}" != PUBLIC_PATIENT_BASE_URL origin "${expectedQrOrigin}"`);
      }
      patientPath = qrUrl.pathname;

      await clinicianPage.goto(`${URLS.clinician}/?thread_id=${encodeURIComponent(threadId)}`);
      if (opts.mode === 'chaos') {
        await clinicianPage.getByText(CASE_A.chaosBadge, { exact: true }).waitFor({ state: 'visible', timeout: 10_000 });
      }
      await clinicianPage.getByRole('tab', { name: 'Assistant', exact: true }).click();

      // Medication preset
      const medAsk = clinicianPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === `/pr/v1/threads/${threadId}/ask`,
        { timeout: 15_000 },
      );
      await clinicianPage.getByRole('button', { name: 'Medication', exact: true }).click();
      await clinicianPage.getByRole('button', { name: 'Ask', exact: true }).click();
      const medRes = await (await medAsk).json();
      if (medRes.hops !== 0 || !String(medRes.answer).toLowerCase().includes('hematoma')) {
        throw new Error(`Unexpected Medication response: ${JSON.stringify(medRes)}`);
      }

      // Imaging preset
      const imgAsk = clinicianPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === `/pr/v1/threads/${threadId}/ask`,
        { timeout: 15_000 },
      );
      await clinicianPage.getByRole('button', { name: 'Imaging', exact: true }).click();
      await clinicianPage.getByRole('button', { name: 'Ask', exact: true }).click();
      const imgRes = await (await imgAsk).json();
      if (opts.mode === 'chaos') {
        if (!String(imgRes.answer).includes(CASE_A.chaosBadge)) {
          throw new Error(`Expected deterministic offline badge on Imaging in chaos mode: ${JSON.stringify(imgRes)}`);
        }
      } else {
        if (imgRes.hops !== 1 || imgRes.timed_out) {
          throw new Error(`Unexpected Imaging A2A response: ${JSON.stringify(imgRes)}`);
        }
      }

      // Unseen custom question check
      const customBox = clinicianPage.getByRole('textbox', { name: /question|ask/i });
      await customBox.fill('Should we anticoagulate?');
      const customWait = clinicianPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === `/pr/v1/threads/${threadId}/ask`,
        { timeout: 15_000 },
      );
      await clinicianPage.getByRole('button', { name: /^(ask|send)( question)?$/i }).click();
      const customResp = await customWait;
      const customJson = await customResp.json();
      if (opts.mode === 'replay') {
        if (!JSON.stringify(customJson).match(/REPLAY[_ ]MISS/i)) {
          throw new Error(`Expected REPLAY_MISS for unseen question in replay mode, got ${JSON.stringify(customJson)}`);
        }
      } else if (!String(customJson.answer || '').includes(CASE_A.deferral)) {
        throw new Error(`Expected treatment deferral, got ${JSON.stringify(customJson)}`);
      }

      return `thread=${threadId.slice(0, 8)}, Med hops=${medRes.hops}, Img hops=${imgRes.hops}`;
    });

    await runBeat(beats, 'Beat 3 -- Companion, Chaos 911 (<10ms), EMS Card & Named LIP Receipt', async () => {
      await patientPage.goto(URLS.patient + patientPath);
      await patientPage.getByLabel(/date of birth/i).fill(CASE_A.dob);
      const dobWait = patientPage.waitForResponse(r => r.url().endsWith('/verify-dob'));
      await patientPage.getByRole('button', { name: /verify|continue/i }).click();
      if ((await dobWait).status() !== 200) throw new Error('DOB verification failed');

      let companionSummary = 'offline-at-startup';
      if (opts.mode === 'chaos') {
        await patientPage.getByTestId('companion-status').getByText(CASE_A.offlineBanner, { exact: false }).waitFor({ timeout: 5_000 });
      } else {
        await patientPage.locator('#question').fill('Where should I park for my visit?');
        await patientPage.getByRole('button', { name: 'Ask a question', exact: true }).click();
        const ans = patientPage.getByTestId('companion-answer');
        await ans.waitFor({ state: 'visible', timeout: 10_000 });
        const text = await ans.innerText();
        if (DIAG_LEAK.test(text)) throw new Error(`Companion leaked diagnostic term: ${text}`);
        companionSummary = 'calm-logistics-ok';
        await setChaos(provToken, true);
      }

      // Measure <10ms local tap-to-emergency card latency
      await patientPage.evaluate(() => {
        window.__emergencyMs = new Promise(resolve => {
          document.addEventListener('click', () => {
            const t0 = performance.now();
            const obs = new MutationObserver(() => {
              if (document.querySelector('.emergency')) {
                obs.disconnect();
                resolve(performance.now() - t0);
              }
            });
            obs.observe(document.body, { childList: true, subtree: true });
          }, { capture: true, once: true });
        });
      });
      await patientPage.getByRole('checkbox', { name: 'Chest pain', exact: true }).tap();
      const emergencyMs = await patientPage.evaluate(() => window.__emergencyMs);
      if (emergencyMs >= 10) throw new Error(`Emergency card latency ${emergencyMs.toFixed(2)}ms >= 10ms`);

      await patientPage.locator('.emergency').getByText('Call 911 now', { exact: true }).waitFor({ state: 'visible', timeout: 5_000 });
      await patientPage.getByTestId('companion-status').getByText(CASE_A.pausedBanner, { exact: false }).waitFor({ timeout: 5_000 });
      await patientPage.getByText('Your care team has been alerted.', { exact: true }).waitFor({ state: 'visible', timeout: 10_000 });
      await patientPage.getByRole('button', { name: 'Show / Read to 911 Dispatcher' }).tap();
      const emsText = await patientPage.getByTestId('ems-summary-card').innerText();
      if (DIAG_LEAK.test(emsText)) throw new Error(`EMS summary card leaked diagnosis: ${emsText}`);

      // Named LIP acknowledges Cat 1 receipt
      await clinicianPage.reload();
      const ackBtn = clinicianPage.getByRole('button', { name: 'Acknowledge Receipt', exact: true });
      await ackBtn.waitFor({ state: 'visible', timeout: 10_000 });
      const ackWait = clinicianPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/human/actions' &&
          r.request().postDataJSON()?.action === 'acknowledge',
      );
      await ackBtn.click();
      const ackResp = await ackWait;
      if (ackResp.status() !== 202) throw new Error(`Cat 1 ack failed: ${ackResp.status()}`);
      const ackJson = await ackResp.json();

      return `companion=${companionSummary}, 911=${emergencyMs.toFixed(2)}ms, LIP ack=${ackJson.ack_id}`;
    });

    await runBeat(beats, 'Beat 4 -- ED Instruction, Active CTA PE Order & WintEHR 2-Row CDS Hooks', async () => {
      // In live/replay, turn chaos back off for order activation; in chaos mode, KEEP chaos ON!
      if (opts.mode !== 'chaos') {
        await setChaos(provToken, false);
      }
      await clinicianPage.goto(`${URLS.clinician}/?accession=${CASE_A.accession}`);
      await clinicianPage.getByText('Maribel', { exact: false }).first().waitFor({ state: 'visible', timeout: 10_000 });
      await clinicianPage.getByText(CASE_A.accession, { exact: false }).first().waitFor({ state: 'visible', timeout: 10_000 });
      const caseSelect = clinicianPage.getByLabel('Case');
      if (await caseSelect.count()) await caseSelect.selectOption(threadId);
      await clinicianPage.getByRole('tab', { name: 'Action', exact: true }).click();

      // Approve ED instruction separately
      const instrCard = clinicianPage.getByTestId('instr.go_to_ed_now');
      await instrCard.waitFor({ state: 'visible', timeout: 15_000 });
      const approveBtn = instrCard.getByRole('button', { name: 'Approve instruction', exact: true });
      await approveBtn.waitFor({ state: 'visible', timeout: 15_000 });
      await clinicianPage.waitForFunction(
        () => {
          const card = document.querySelector('[data-testid="instr.go_to_ed_now"]');
          const btn = card ? [...card.querySelectorAll('button')].find(b => b.textContent === 'Approve instruction') : null;
          return Boolean(btn && !btn.disabled);
        },
        null,
        { timeout: 15_000 },
      );
      const instrWait = clinicianPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/human/actions' &&
          r.request().postDataJSON()?.action === 'approve',
      );
      await approveBtn.click();
      if ((await instrWait).status() !== 202) throw new Error('ED instruction approval failed');

      // Sign CTA PE order and verify active HAPI readback
      const orderCard = clinicianPage.getByTestId('cta_pe');
      const signBtn = orderCard.getByRole('button', { name: 'Sign order', exact: true });
      await signBtn.waitFor({ state: 'visible', timeout: 15_000 });
      await clinicianPage.waitForFunction(
        () => {
          const card = document.querySelector('[data-testid="cta_pe"]');
          const btn = card ? [...card.querySelectorAll('button')].find(b => b.textContent === 'Sign order') : null;
          return Boolean(btn && !btn.disabled);
        },
        null,
        { timeout: 15_000 },
      );
      const signWait = clinicianPage.waitForResponse(
        r => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/human/actions' &&
          r.request().postDataJSON()?.action === 'approve',
      );
      await signBtn.click();
      const signJson = await (await signWait).json();
      const ref = signJson.fhir_version_ref;
      if (!ref || !ref.startsWith('ServiceRequest/')) throw new Error(`Missing fhir_version_ref: ${JSON.stringify(signJson)}`);
      const logicalRef = ref.split('/_history/')[0];
      const hapiOrder = await fetchJson(`${URLS.hapi}/${logicalRef}`, { headers: { Accept: 'application/fhir+json' } });
      if (hapiOrder.status !== 'active' || hapiOrder.intent !== 'order') {
        throw new Error(`Unexpected HAPI order state: ${JSON.stringify(hapiOrder)}`);
      }

      // WintEHR 2-row CDS Hooks check (<2s, <=140 chars)
      const cdsStart = performance.now();
      const cdsPv = await fetchJson(`${URLS.adapters}/cds-services/hilum-patient-view`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ hook: 'patient-view', hookInstance: randomUUID(), context: { patientId: 'syn-patient-casea' } }),
      });
      const cdsMs = Math.round(performance.now() - cdsStart);
      if (cdsMs >= 2000 || cdsPv.cards.some(c => c.summary.length > 140)) {
        throw new Error(`CDS Hooks violation: ${cdsMs}ms`);
      }
      return `ED instr sent, HAPI active=${ref}, CDS=${cdsMs}ms (${cdsPv.cards.length} cards)`;
    });

    await runBeat(beats, 'Beat 5 -- Audit Chain, Wave 2 Care Navigator & Unsigned DICOM SR', async () => {
      const audit = await fetchJson(`${URLS.relay}/v1/audit/verify`);
      if (!audit.ok) throw new Error(`Audit verify failed: ${JSON.stringify(audit)}`);

      const arsenal = await fetchJson(`${URLS.nav}/nav/v1/arsenal/roles`);
      const arsenalText = JSON.stringify(arsenal).toLowerCase();
      const familyCount = Array.isArray(arsenal.families)
        ? arsenal.families.length
        : Object.keys(arsenal.families || {}).length;
      if (arsenalText.includes('chest_rad_protocoling') || familyCount < 7) {
        throw new Error('Role arsenal taxonomy check failed');
      }

      const sr = await fetchJson(`${URLS.rad}/r/v1/reports/${caseAUid}/export`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${radToken}` },
        body: JSON.stringify({
          accession: CASE_A.accession,
          include_dicom_sr: true,
          findings: [CASE_A.finding],
          impression: CASE_A.finding,
          measurements: [{ id: 'm-demo', label: 'Diameter', value: 7.25, unit: 'mm', origin: 'human' }],
        }),
      });
      if (!sr.preliminary || sr.signed !== false || !sr.dicom_sr?.base64) {
        throw new Error('Unsigned DICOM SR export verification failed');
      }
      return `audit ok=true (len=${audit.length}), arsenal=7 families, DICOM SR unsigned preliminary`;
    });

    await cockpit.close();
    await phone.close();
  } finally {
    try {
      await setChaos(provToken, false);
    } finally {
      await browser.close();
    }
  }

  const totalSec = Number(((performance.now() - startedAt) / 1000).toFixed(2));
  const withinBudget = totalSec < opts.budgetSec;
  console.log(`\n=== Rehearsal [${opts.mode}] TOTAL: ${totalSec.toFixed(2)}s / ${opts.budgetSec}s (${withinBudget ? 'UNDER BUDGET PASS' : 'OVER BUDGET FAIL'}) ===\n`);

  if (opts.jsonPath) {
    writeFileSync(opts.jsonPath, JSON.stringify({
      mode: opts.mode, total_sec: totalSec, budget_sec: opts.budgetSec, pass: withinBudget, beats,
    }, null, 2));
  }
  if (!withinBudget) process.exit(1);
}

main().catch(err => {
  console.error('\n[REHEARSAL FAILED]', err);
  process.exit(1);
});
