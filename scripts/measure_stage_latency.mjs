#!/usr/bin/env node
/**
 * OpenPACS + Hilum v2 -- Click-to-Rendered-UI p50/p95 Latency Benchmark
 *
 * Measures true click/tap -> DOM-rendered-UI latency across the 7 live stage
 * interactions (PACS, pixel vision, A2A lanes, and deterministic 911) using Playwright.
 *
 * Usage:
 *   node scripts/measure_stage_latency.mjs [--runs 3] [--rows all|csv] [--json report.json] [--spend-log spend.jsonl] [--allow-large]
 */
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { openStage, chooseCase, startEpisode } from '../tests/e2e/stage-episode.cjs';
import { createRequire } from 'node:module';
import { dirname, resolve } from 'node:path';
import { performance } from 'node:perf_hooks';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(__dirname, '..');
const require = createRequire(resolve(ROOT, 'tests/e2e/package.json'));
const { chromium } = require('@playwright/test');

const URLS = {
  viewer: (process.env.VIEWER_URL || 'http://127.0.0.1:3000').replace(/\/$/, ''),
  clinician: (process.env.CLINICIAN_URL || 'http://127.0.0.1:3100').replace(/\/$/, ''),
  patient: (process.env.PATIENT_URL || 'http://127.0.0.1:3200').replace(/\/$/, ''),
  relay: (process.env.RELAY_URL || 'http://127.0.0.1:8100').replace(/\/$/, ''),
};

const PHONE_IFRAME = 'iframe[title="Clinician Mobile EHR"]';
const TURN_TIMEOUT_MS = 45_000;

const ROW_SPECS = [
  { id: 'pacs_1turn', label: 'PACS agent 1-turn (Case A R GSV)', sloP50Ms: 3500, llmCalls: 1 },
  { id: 'pacs_wado_vision', label: 'PACS agent WADO-RS vision (Case D liver)', sloP50Ms: 6000, llmCalls: 1 },
  { id: 'rad_tech_location', label: 'Rad <-> Tech location check (Case B)', sloP50Ms: 4000, llmCalls: 1 },
  { id: 'provider_rad_consult', label: 'Provider <-> Rad protocol consult (Case C)', sloP50Ms: 4500, llmCalls: 1 },
  { id: 'provider_scheduler_preauth', label: 'Provider <-> Scheduler pre-auth (Case C)', sloP50Ms: 4500, llmCalls: 1 },
  { id: 'beat2_imaging_preset', label: 'Beat 2 Imaging preset (Case A A2A 1-hop)', sloP50Ms: 5000, sloMaxMs: 14000, llmCalls: 1 },
  { id: 'deterministic_911_local', label: 'Deterministic 911 local render (Case A Phone)', sloP95Ms: 10, llmCalls: 0 },
];

function parseArgs(argv) {
  const opts = {
    runs: 3,
    rows: ROW_SPECS.map((r) => r.id),
    jsonPath: null,
    spendLog: null,
    allowLarge: false,
    help: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--help' || arg === '-h') opts.help = true;
    else if (arg === '--allow-large') opts.allowLarge = true;
    else if (arg === '--runs' && argv[i + 1]) opts.runs = Number(argv[++i]);
    else if (arg === '--rows' && argv[i + 1]) {
      const raw = argv[++i];
      opts.rows = raw === 'all' ? ROW_SPECS.map((r) => r.id) : raw.split(',').map((s) => s.trim()).filter(Boolean);
    } else if (arg === '--json' && argv[i + 1]) opts.jsonPath = argv[++i];
    else if (arg === '--spend-log' && argv[i + 1]) opts.spendLog = argv[++i];
    else throw new Error(`Unknown argument: ${arg}`);
  }
  if (!Number.isInteger(opts.runs) || opts.runs < 1) {
    throw new Error(`Invalid --runs value: ${opts.runs}`);
  }
  if (opts.runs > 5 && !opts.allowLarge) {
    throw new Error(`Refusing --runs ${opts.runs} (>5) without --allow-large to protect live LLM budget`);
  }
  const known = new Set(ROW_SPECS.map((r) => r.id));
  for (const id of opts.rows) {
    if (!known.has(id)) throw new Error(`Unknown row id "${id}". Valid: ${[...known].join(', ')}`);
  }
  return opts;
}

function round2(n) {
  return Number(n.toFixed(2));
}

function percentile(values, p) {
  if (!values.length) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
  return round2(sorted[idx]);
}

function summarize(spec, samples) {
  const ui = samples.map((s) => s.ui_ms);
  const backend = samples.map((s) => s.backend_ms).filter((n) => typeof n === 'number' && Number.isFinite(n));
  const sorted = [...ui].sort((a, b) => a - b);
  const min_ms = sorted.length ? round2(sorted[0]) : null;
  const max_ms = sorted.length ? round2(sorted[sorted.length - 1]) : null;
  const p50_ms = percentile(ui, 50);
  const p95_ms = percentile(ui, 95);
  let pass = samples.length > 0;
  if (spec.sloP50Ms !== undefined && (p50_ms === null || p50_ms > spec.sloP50Ms)) pass = false;
  if (spec.sloP95Ms !== undefined && (p95_ms === null || p95_ms >= spec.sloP95Ms)) pass = false;
  if (spec.sloMaxMs !== undefined && (max_ms === null || max_ms > spec.sloMaxMs)) pass = false;
  return {
    id: spec.id,
    label: spec.label,
    runs: samples.length,
    slo_p50_ms: spec.sloP50Ms ?? null,
    slo_p95_ms: spec.sloP95Ms ?? null,
    slo_max_ms: spec.sloMaxMs ?? null,
    min_ms,
    p50_ms,
    p95_ms,
    max_ms,
    backend_p50_ms: percentile(backend, 50),
    samples_ms: ui.map(round2),
    pass,
  };
}

function recordSpend(spendLog, entry) {
  if (!spendLog) return;
  mkdirSync(dirname(resolve(spendLog)), { recursive: true });
  appendFileSync(resolve(spendLog), JSON.stringify(entry) + '\n');
}

async function fetchJson(url, init = {}, expected = 200) {
  const res = await fetch(url, init);
  const text = await res.text();
  if (res.status !== expected) {
    throw new Error(`${init.method || 'GET'} ${url} expected ${expected}, got ${res.status}: ${text.slice(0, 200)}`);
  }
  return text ? JSON.parse(text) : {};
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

async function waitForViewport(sidebar, predicate, timeout = TURN_TIMEOUT_MS) {
  const deadline = performance.now() + timeout;
  while (performance.now() < deadline) {
    const state = await sidebar.evaluate((el) => {
      const viewer = el.ownerDocument.defaultView?.openpacsViewer;
      const pane = viewer?.getViewportState?.()?.viewports?.[0];
      if (!pane) return null;
      return {
        series_instance_uid: pane.series_instance_uid,
        sop_instance_uid: pane.sop_instance_uid,
        frame1: pane.frame1,
      };
    });
    if (state && predicate(state)) return state;
    await new Promise((r) => setTimeout(r, 40));
  }
  throw new Error('Timed out waiting for OpenPACS viewport update');
}

async function teeNextPacsTurn(sidebar) {
  await sidebar.evaluate(() => {
    const w = window;
    const orig = w.fetch;
    w.__benchTurnBody = null;
    w.fetch = async (...args) => {
      const res = await orig.apply(w, args);
      if (new URL(res.url).pathname === '/r/v1/pacs-agent/turn') {
        w.fetch = orig;
        w.__benchTurnBody = res.clone().text();
      }
      return res;
    };
  });
}

async function readTeedPacsTurn(sidebar) {
  const raw = await sidebar.evaluate(async () => {
    const body = await window.__benchTurnBody;
    delete window.__benchTurnBody;
    return body;
  });
  const match = /^event: result\r?\ndata: (.+)$/m.exec(raw || '');
  if (!match) throw new Error('PACS SSE stream ended without result payload');
  return JSON.parse(match[1]);
}

async function openStageFreshCase(page, caseId, dev = false) {
  await openStage(page, `${URLS.clinician}/stage${dev ? "?dev=1" : ""}`);
  return chooseCase(page, caseId);
}

async function measurePacs1Turn(context) {
  const page = await context.newPage();
  try {
    const studyUid = await findStudyUid('SYN-ACC-A001');
    await page.goto(`${URLS.viewer}/openpacs?StudyInstanceUIDs=${studyUid}`);
    await page.waitForSelector(`html[data-openpacs-study-ready="${studyUid}"]`, { timeout: 20_000 });
    const sidebar = page.getByTestId('openpacs-sidebar');
    if (!(await sidebar.isVisible())) {
      await page.getByTestId('openpacs-partner-launcher').click();
      await sidebar.waitFor({ state: 'visible', timeout: 10_000 });
    }
    await sidebar.getByRole('tab', { name: 'Assistant' }).click();
    await teeNextPacsTurn(sidebar);
    await sidebar.getByRole('textbox').fill('open the right great saphenous vein');
    const respWait = page.waitForResponse(
      (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/r/v1/pacs-agent/turn',
      { timeout: TURN_TIMEOUT_MS },
    );
    const t0 = performance.now();
    await sidebar.getByRole('button', { name: 'Send', exact: true }).click();
    await respWait;
    const turn = await readTeedPacsTurn(sidebar);
    if (!turn.ok || turn.grounding_gate !== 'UNLOCKED') {
      throw new Error(`pacs_1turn failed: ${JSON.stringify(turn.error || turn.grounding_gate)}`);
    }
    const targetSeries = turn.commands?.find((c) => c.command === 'selectSeries')?.params?.series_instance_uid;
    await sidebar.locator('.agent-turn').waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
    if (targetSeries) {
      await waitForViewport(sidebar, (s) => s.series_instance_uid === targetSeries);
    }
    const ui_ms = performance.now() - t0;
    return {
      ui_ms,
      backend_ms: turn.provenance?.latency_ms ?? null,
      model: turn.provenance?.model ?? 'unknown',
      from_replay: Boolean(turn.provenance?.from_replay),
    };
  } finally {
    await page.close();
  }
}

async function measurePacsWadoVision(context) {
  const page = await context.newPage();
  try {
    const view = await openStageFreshCase(page, 'd');
    const { sidebar } = await startEpisode(page, 'd', view);
    await teeNextPacsTurn(sidebar);
    await sidebar.getByRole('textbox').fill('scroll to the liver observation');
    const respWait = page.waitForResponse(
      (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/r/v1/pacs-agent/turn',
      { timeout: TURN_TIMEOUT_MS },
    );
    const t0 = performance.now();
    await sidebar.getByRole('button', { name: 'Send', exact: true }).click();
    await respWait;
    const turn = await readTeedPacsTurn(sidebar);
    if (!turn.ok || turn.grounding_gate !== 'UNLOCKED') {
      throw new Error(`pacs_wado_vision failed: ${JSON.stringify(turn.error || turn.grounding_gate)}`);
    }
    const jump = turn.commands?.find((c) => c.command === 'jumpToSlice');
    const tile = turn.candidate_thumbnails?.find(
      (t) => t.sop_instance_uid === jump?.params?.sop_instance_uid && t.frame1 === jump?.params?.frame,
    );
    if (!tile) throw new Error('pacs_wado_vision returned no matching candidate thumbnail');
    const img = sidebar.getByRole('img', { name: tile.label, exact: true }).first();
    await img.waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
    await waitForViewport(
      sidebar,
      (s) => s.sop_instance_uid === tile.sop_instance_uid && s.frame1 === tile.frame1,
    );
    const ui_ms = performance.now() - t0;
    return {
      ui_ms,
      backend_ms: turn.provenance?.latency_ms ?? null,
      model: turn.provenance?.model ?? 'unknown',
      from_replay: Boolean(turn.provenance?.from_replay),
    };
  } finally {
    await page.close();
  }
}

async function measureRadTechLocation(context) {
  const page = await context.newPage();
  try {
    const view = await openStageFreshCase(page, 'b', true);
    const tech = view.wire.locator('li.side-tech[data-lane="rad-tech"]').filter({ hasText: /ED CT Bay 2/i }).first();
    let ui_ms;
    await startEpisode(page, 'b', view, async trigger => {
      const start = performance.now();
      await trigger.click();
      await tech.locator('.wire-verified').waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
      ui_ms = performance.now() - start;
    });
    await tech.locator('.wire-engine').filter({ hasNotText: /Trace not yet attached/i }).waitFor({
      state: 'visible', timeout: 5_000,
    }).catch(() => { /* best-effort trace badge wait */ });
    const engine = (await tech.locator('.wire-engine').textContent()) || '';
    const msMatch = /(\d+)ms/.exec(engine);
    return {
      ui_ms,
      backend_ms: msMatch ? Number(msMatch[1]) : null,
      model: engine.split('·')[0]?.trim() || 'unknown',
      from_replay: engine.startsWith('Replay'),
    };
  } finally {
    await page.close();
  }
}

async function measureCaseCFlows(context, needConsult, needPreauth) {
  const page = await context.newPage();
  try {
    const view = await openStageFreshCase(page, 'c', true);
    await page.getByRole('button', { name: /^Reading(?: Study)?$/ }).click();
    const { wire } = await startEpisode(page, 'c', view);
    const phone = page.frameLocator(PHONE_IFRAME);
    const caseCRow = phone.getByTestId('inbox-row-c');
    await caseCRow.waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
    await caseCRow.click();
    await phone.getByRole('tab', { name: 'Action' }).click();
    const consultBtn = phone
      .locator('[data-prompt-kind="incidental_provider"]')
      .getByRole('button', { name: /Not sure which protocol -- check with Radiology/i });
    await consultBtn.waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });

    const consultT0 = performance.now();
    await consultBtn.click();
    const radRow = wire.locator('li').filter({ has: page.locator('[data-prompt-kind="incidental_rad_protocol"]') }).first();
    await radRow.locator('.wire-verified').waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
    const consultUiMs = performance.now() - consultT0;
    await radRow.locator('.wire-engine').filter({ hasNotText: /Trace not yet attached/i }).waitFor({
      state: 'visible', timeout: 5_000,
    }).catch(() => { /* best-effort trace badge wait */ });
    const consultEngine = (await radRow.locator('.wire-engine').textContent()) || '';
    const consultMsMatch = /(\d+)ms/.exec(consultEngine);
    const out = {};
    if (needConsult) {
      out.provider_rad_consult = {
        ui_ms: consultUiMs,
        backend_ms: consultMsMatch ? Number(consultMsMatch[1]) : null,
        model: consultEngine.split('·')[0]?.trim() || 'unknown',
        from_replay: consultEngine.startsWith('Replay'),
      };
    }

    if (needPreauth) {
      await page.getByRole('button', { name: 'Between Studies', exact: true }).click();
      const protocol = wire.getByTestId('between-studies-reveal').locator('[data-prompt-kind="incidental_rad_protocol"]');
      await protocol.getByRole('button', { name: /without IV contrast, chemical-shift adrenal protocol/i }).click();
      const signBtn = phone
        .locator('[data-prompt-kind="provider_sign_recommended_order"]')
        .getByRole('button', { name: 'Sign order', exact: true });
      await signBtn.waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
      await phone.getByRole('tab', { name: 'Alert', exact: true }).click();
      const ackBtn = phone.getByRole('button', { name: 'Acknowledge Receipt', exact: true });
      await ackBtn.waitFor({ state: 'visible', timeout: 10_000 });
      await ackBtn.click();
      await phone.getByRole('tab', { name: 'Action' }).click();

      const preauthT0 = performance.now();
      await signBtn.click();
      const schedRow = wire.locator('li.side-scheduler').filter({ has: page.getByTestId('scheduler-preauth-card') }).first();
      await schedRow.getByTestId('scheduler-preauth-card').waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
      await schedRow.locator('.wire-verified').waitFor({ state: 'visible', timeout: TURN_TIMEOUT_MS });
      const preauthUiMs = performance.now() - preauthT0;
      const schedEngine = (await schedRow.locator('.wire-engine').textContent()) || '';
      const schedMsMatch = /(\d+)ms/.exec(schedEngine);
      out.provider_scheduler_preauth = {
        ui_ms: preauthUiMs,
        backend_ms: schedMsMatch ? Number(schedMsMatch[1]) : null,
        model: schedEngine.split('·')[0]?.trim() || 'unknown',
        from_replay: schedEngine.startsWith('Replay'),
      };
    }
    return out;
  } finally {
    await page.close();
  }
}

const LLM_MODEL_RE = /^(gpt-|o\d|claude-|gemini-|llama|qwen|mistral|phi|gemma|medgemma)/i;
const NOT_INFERENCE_STATUS = new Set(['REFUSED', 'DENIED']);

export function selectScopedAskProvenance(askRes, traces) {
  let model = typeof askRes?.model === 'string' && askRes.model.trim() ? askRes.model.trim() : null;
  let fromReplay = typeof askRes?.from_replay === 'boolean' ? askRes.from_replay : null;
  if (model !== null && fromReplay !== null) {
    return { model, from_replay: fromReplay };
  }
  const triggerId =
    typeof askRes?.trigger_id === 'string' && askRes.trigger_id.trim().length > 0 ? askRes.trigger_id.trim() : null;
  if (!triggerId) {
    return { model: model || 'unknown', from_replay: fromReplay };
  }
  const rows = Array.isArray(traces) ? traces : [];
  const deduped = [];
  const seen = new Set();
  for (const row of rows) {
    if (!row || typeof row !== 'object') continue;
    const key = row.trace_id ? String(row.trace_id) : null;
    if (key) {
      if (seen.has(key)) continue;
      seen.add(key);
    }
    deduped.push(row);
  }
  const direct = deduped.filter((r) => r.in_reply_to === triggerId || r.trigger_id === triggerId);
  const directMsgIds = new Set(direct.map((r) => r.message_id).filter(Boolean));
  const scoped = deduped.filter(
    (r) =>
      r.in_reply_to === triggerId ||
      r.trigger_id === triggerId ||
      (r.in_reply_to && directMsgIds.has(r.in_reply_to)),
  );
  if (scoped.length === 0) {
    return { model: model || 'unknown', from_replay: fromReplay };
  }
  if (model === null) {
    const llmRows = scoped.filter(
      (t) => LLM_MODEL_RE.test(String(t.model ?? '').trim()) && !NOT_INFERENCE_STATUS.has(t.status),
    );
    const unlockedGates = llmRows.filter((t) => t.tool_name === 'grounding_gate' && t.status === 'UNLOCKED');
    const chosen = unlockedGates.at(-1) ?? llmRows.at(-1);
    if (chosen?.model) model = String(chosen.model).trim();
  }
  if (fromReplay === null) {
    fromReplay = scoped.some((t) => t.runtime === 'replay');
  }
  return {
    model: model || 'unknown',
    from_replay: fromReplay,
  };
}

async function resolveAskProvenance(askResp, askRes, threadId) {
  const hasModel = typeof askRes?.model === 'string' && askRes.model.trim().length > 0;
  const hasReplay = typeof askRes?.from_replay === 'boolean';
  const triggerId =
    typeof askRes?.trigger_id === 'string' && askRes.trigger_id.trim().length > 0 ? askRes.trigger_id.trim() : null;
  if ((hasModel && hasReplay) || !triggerId) {
    return selectScopedAskProvenance(askRes, []);
  }
  const reqHeaders = await askResp.request().allHeaders();
  const authHeader = reqHeaders.authorization || reqHeaders.Authorization || '';
  const headers = authHeader ? { Authorization: authHeader } : {};
  const tracePaths = [
    typeof askRes.trace_url === 'string' && askRes.trace_url.startsWith('/')
      ? askRes.trace_url
      : `/pr/v1/threads/${encodeURIComponent(threadId)}/traces`,
    `/r/v1/threads/${encodeURIComponent(threadId)}/traces`,
  ];
  const traces = [];
  for (const tracePath of tracePaths) {
    try {
      const res = await fetch(`${URLS.clinician}${tracePath}`, { headers });
      if (!res.ok) continue;
      const payload = await res.json();
      if (Array.isArray(payload?.traces)) traces.push(...payload.traces);
    } catch (err) {
      console.warn(`  [provenance] ${tracePath} lookup failed: ${err?.message || err}`);
    }
  }
  return selectScopedAskProvenance(askRes, traces);
}

async function measureBeat2ImagingAnd911(cockpitCtx, phoneCtx, needImaging, need911) {
  const viewerPage = await cockpitCtx.newPage();
  const clinicianPage = await cockpitCtx.newPage();
  const patientPage = await phoneCtx.newPage();
  try {
    const studyUid = await findStudyUid('SYN-ACC-A001');
    await viewerPage.goto(`${URLS.viewer}/openpacs?StudyInstanceUIDs=${studyUid}`);
    await viewerPage.waitForSelector(`html[data-openpacs-study-ready="${studyUid}"]`, { timeout: 20_000 });
    const sidebar = viewerPage.getByTestId('openpacs-sidebar');
    if (!(await sidebar.isVisible())) {
      await viewerPage.getByTestId('openpacs-partner-launcher').click();
      await sidebar.waitFor({ state: 'visible', timeout: 10_000 });
    }
    await sidebar.getByRole('tab', { name: 'Send finding' }).click();
    const sentWait = viewerPage.waitForResponse(
      (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === '/v1/human/actions' &&
        r.request().postDataJSON()?.action === 'post',
      { timeout: 15_000 },
    );
    await sidebar.getByRole('button', { name: 'Send', exact: true }).click();
    const { thread_id: threadId } = await (await sentWait).json();
    const qr = viewerPage.getByRole('link', { name: /check.in|patient link/i });
    await qr.waitFor({ state: 'visible', timeout: 10_000 });
    const patientPath = new URL(await qr.getAttribute('href'), URLS.patient).pathname;

    const out = {};
    if (needImaging) {
      await clinicianPage.goto(`${URLS.clinician}/?thread_id=${encodeURIComponent(threadId)}`);
      await clinicianPage.getByRole('tab', { name: 'Assistant', exact: true }).click();
      const askWait = clinicianPage.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname === `/pr/v1/threads/${threadId}/ask`,
        { timeout: 20_000 },
      );
      await clinicianPage.getByRole('button', { name: 'Imaging', exact: true }).click();
      const t0 = performance.now();
      await clinicianPage.getByRole('button', { name: 'Ask', exact: true }).click();
      const askResp = await askWait;
      const askRes = await askResp.json();
      if (askRes.hops !== 1 || askRes.timed_out) {
        throw new Error(`beat2_imaging_preset unexpected response: ${JSON.stringify(askRes)}`);
      }
      await clinicianPage.locator('.assistant-reply .reply-answer').waitFor({
        state: 'visible', timeout: 10_000,
      });
      const ui_ms = performance.now() - t0;
      const provenance = await resolveAskProvenance(askResp, askRes, threadId);
      out.beat2_imaging_preset = {
        ui_ms,
        backend_ms: askRes.elapsed_ms ?? null,
        model: provenance.model,
        from_replay: provenance.from_replay,
      };
    }

    if (need911) {
      await patientPage.goto(URLS.patient + patientPath);
      await patientPage.getByLabel(/date of birth/i).fill('1958-03-14');
      const dobWait = patientPage.waitForResponse((r) => r.url().endsWith('/verify-dob'));
      await patientPage.getByRole('button', { name: /verify|continue/i }).click();
      if ((await dobWait).status() !== 200) throw new Error('DOB verify failed in 911 bench');

      const token = patientPath.split('/').at(-1);
      const answerUrl = new URL(`/p/v1/link/${token}/answer`, URLS.patient).href;
      let release = () => undefined;
      const hold = new Promise((resolveHold) => { release = resolveHold; });
      const pending = [];
      const stall = (route) => {
        if (route.request().method() !== 'POST') return route.fallback();
        const p = hold.then(() => route.continue());
        pending.push(p);
        return p;
      };
      await patientPage.route(answerUrl, stall);
      try {
        await patientPage.evaluate(() => {
          window.__bench911Ms = new Promise((resolveMs) => {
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
        });
        await patientPage.getByRole('checkbox', { name: 'Chest pain', exact: true }).tap();
        const emergencyMs = await patientPage.evaluate(() => window.__bench911Ms);
        await patientPage.locator('.emergency').getByText('Call 911 now', { exact: true }).waitFor({
          state: 'visible', timeout: 5_000,
        });
        out.deterministic_911_local = {
          ui_ms: emergencyMs,
          backend_ms: 0,
          model: 'deterministic',
          from_replay: false,
        };
      } finally {
        release();
        await Promise.all(pending);
        await patientPage.unroute(answerUrl, stall);
      }
    }
    return out;
  } finally {
    await Promise.all([viewerPage.close(), clinicianPage.close(), patientPage.close()]);
  }
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) {
    console.log(
      'Usage: node scripts/measure_stage_latency.mjs [--runs 3] [--rows all|csv] [--json report.json] [--spend-log spend.jsonl] [--allow-large]\n' +
      `Rows: ${ROW_SPECS.map((r) => r.id).join(', ')}`,
    );
    return;
  }

  const modeInfo = await fetchJson(`${URLS.relay}/v1/demo/mode`);
  const activeMode = modeInfo.demo_mode || modeInfo.mode || 'unknown';
  const selected = new Set(opts.rows);
  const samples = Object.fromEntries(opts.rows.map((id) => [id, []]));

  const browser = await chromium.launch();
  try {
    const cockpitCtx = await browser.newContext({ viewport: { width: 1600, height: 960 }, serviceWorkers: 'block' });
    const phoneCtx = await browser.newContext({
      viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, serviceWorkers: 'block',
    });
    try {
      for (let run = 1; run <= opts.runs; run++) {
        console.log(`\n--- Latency Run ${run}/${opts.runs} (mode=${activeMode}) ---`);
        const logSample = (rowId, result) => {
          samples[rowId].push(result);
          console.log(`  [${rowId}] ui=${round2(result.ui_ms)}ms backend=${result.backend_ms ?? 'n/a'}ms model=${result.model}`);
          if (
            ROW_SPECS.find((r) => r.id === rowId)?.llmCalls &&
            result.from_replay === false &&
            result.model &&
            result.model !== 'unknown'
          ) {
            recordSpend(opts.spendLog, {
              ts: new Date().toISOString(),
              agent: 'lead-c-w2',
              bucket: 'C',
              row: rowId,
              run,
              ui_ms: round2(result.ui_ms),
              backend_ms: result.backend_ms,
              model: result.model,
              from_replay: result.from_replay,
            });
          }
        };

        if (selected.has('pacs_1turn')) logSample('pacs_1turn', await measurePacs1Turn(cockpitCtx));
        if (selected.has('pacs_wado_vision')) logSample('pacs_wado_vision', await measurePacsWadoVision(cockpitCtx));
        if (selected.has('rad_tech_location')) logSample('rad_tech_location', await measureRadTechLocation(cockpitCtx));
        if (selected.has('provider_rad_consult') || selected.has('provider_scheduler_preauth')) {
          const res = await measureCaseCFlows(
            cockpitCtx,
            selected.has('provider_rad_consult'),
            selected.has('provider_scheduler_preauth'),
          );
          if (res.provider_rad_consult) logSample('provider_rad_consult', res.provider_rad_consult);
          if (res.provider_scheduler_preauth) logSample('provider_scheduler_preauth', res.provider_scheduler_preauth);
        }
        if (selected.has('beat2_imaging_preset') || selected.has('deterministic_911_local')) {
          const res = await measureBeat2ImagingAnd911(
            cockpitCtx,
            phoneCtx,
            selected.has('beat2_imaging_preset'),
            selected.has('deterministic_911_local'),
          );
          if (res.beat2_imaging_preset) logSample('beat2_imaging_preset', res.beat2_imaging_preset);
          if (res.deterministic_911_local) logSample('deterministic_911_local', res.deterministic_911_local);
        }
      }
    } finally {
      await Promise.all([cockpitCtx.close(), phoneCtx.close()]);
    }
  } finally {
    await browser.close();
  }

  const rows = ROW_SPECS.filter((s) => selected.has(s.id)).map((s) => summarize(s, samples[s.id]));
  const allPass = rows.every((r) => r.pass);
  const report = {
    generated_at: new Date().toISOString(),
    mode: activeMode,
    runs: opts.runs,
    all_pass: allPass,
    rows,
  };

  console.log('\n=== Click-to-Rendered-UI Latency Summary ===');
  for (const r of rows) {
    console.log(
      `  [${r.pass ? 'PASS' : 'FAIL'}] ${r.id}: p50=${r.p50_ms}ms p95=${r.p95_ms}ms min=${r.min_ms}ms max=${r.max_ms}ms (backend_p50=${r.backend_p50_ms ?? 'n/a'}ms)`,
    );
  }
  if (opts.jsonPath) {
    mkdirSync(dirname(resolve(opts.jsonPath)), { recursive: true });
    writeFileSync(resolve(opts.jsonPath), JSON.stringify(report, null, 2) + '\n');
  }
  if (!allPass) process.exit(1);
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main().catch((err) => {
    console.error('\n[LATENCY BENCH FAILED]', err);
    process.exit(1);
  });
}
