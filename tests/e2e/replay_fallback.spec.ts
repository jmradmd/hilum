import { createHash } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { expect, test } from '@playwright/test';
import { REPLAY_BADGE } from '../../apps/shared/clinical-strings';
import { activeDemoMode, CASE_A, devLogin, env, expectPartnerClosed, findStudy, json, openStudy } from './helpers';

type ManifestEntry = { path: string; sha256: string; status?: string };
type ReplayManifest = { version: string; cassettes: ManifestEntry[]; wav?: ManifestEntry[] };
type ModeReply = { mode?: string; demo_mode?: string; agent_runtime?: string };
type ModelsReply = { models: { provider: string; model: string; mode?: string; selected?: boolean }[] };

const REPLAY_DIR = resolve(__dirname, '../../data/replay');
const REQUIRED_V03_CASSETTES = [
  'cassettes/radiologist.pacs.json',
  'cassettes/radiologist.location_check.json',
  'cassettes/radiologist.incidental_rad_protocol.json',
  'cassettes/provider.followup.consult_radiology.json',
  'cassettes/provider.followup.request_scheduling.json',
  'cassettes/technologist.tech-location-check.json',
  'cassettes/care_navigator.schedule-readiness.json',
];

test('replay manifest verifies all V0.3 cassettes and WAVs with zero pixel leaks', async () => {
  const manifest = JSON.parse(await readFile(resolve(REPLAY_DIR, 'manifest.json'), 'utf8')) as ReplayManifest;
  expect(manifest.cassettes.length).toBeGreaterThanOrEqual(19);
  const paths = new Set(manifest.cassettes.map((entry) => entry.path));
  for (const required of REQUIRED_V03_CASSETTES) {
    expect(paths.has(required), `Missing required V0.3 cassette ${required}`).toBe(true);
  }
  for (const entry of [...manifest.cassettes, ...(manifest.wav ?? [])]) {
    const raw = await readFile(resolve(REPLAY_DIR, entry.path));
    const digest = createHash('sha256').update(raw).digest('hex');
    expect(digest, `Manifest SHA-256 mismatch for ${entry.path}`).toBe(entry.sha256);
    if (entry.path.endsWith('.json')) {
      const text = raw.toString('utf8');
      expect(text, `Pixel payload leak in ${entry.path}`).not.toMatch(/data_b64|iVBORw0KGgo|\/9j\//);
    }
  }
});

test('mode parity and honest replay badges hold across stage, PACS, and patient surfaces', async ({
  page,
  request,
}) => {
  await page.setViewportSize({ width: 1600, height: 960 });
  const mode = await activeDemoMode(request);
  const modeReply = await json<ModeReply>(await request.get(`${env.relayUrl}/v1/demo/mode`));
  const modelsReply = await json<ModelsReply>(await request.get(`${env.radAgentUrl}/r/v1/models`));
  const selected = modelsReply.models.find((row) => row.selected);
  expect(selected, 'Radiologist /r/v1/models must expose a selected model').toBeDefined();
  expect(selected!.mode).toBe(mode);

  await page.goto(`${env.clinicianUrl}/stage`);
  await expect(page.getByTestId('stage-shell')).toBeVisible();

  if (mode === 'replay') {
    await expect(page.getByTestId('stage-replay-badge')).toHaveText(REPLAY_BADGE);
    await expect(page.getByRole('button', { name: 'Live AI', exact: true })).toHaveCount(0);

    const studyUid = await openStudy(page, CASE_A.accession);
    await expectPartnerClosed(page);
    await expect(page.getByText(REPLAY_BADGE, { exact: true }).first()).toBeVisible();

    const token = await devLogin(request, env.radiologistParty);
    const miss = await json<{ ok: boolean; error?: { code?: string }; badge?: string | null }>(
      await request.post(`${env.radAgentUrl}/r/v1/pacs-agent/turn`, {
        headers: { Authorization: `Bearer ${token}` },
        data: {
          study_instance_uid: studyUid,
          accession: CASE_A.accession,
          text: 'unscripted replay fallback verification probe',
          origin: 'typed',
        },
      }),
    );
    expect(miss.ok).toBe(false);
    expect(miss.error?.code).toBe('REPLAY_MISS');

    const patientPage = await page.context().newPage();
    try {
      await patientPage.goto(env.patientUrl);
      await expect(patientPage.getByText(REPLAY_BADGE, { exact: true })).toBeVisible();
    } finally {
      await patientPage.close();
    }
  } else {
    expect(modeReply.agent_runtime ?? 'native').not.toBe('replay');
    await expect(page.getByTestId('stage-replay-badge')).toHaveCount(0);
    expect(await findStudy(request, CASE_A.accession)).toMatch(/^\d+(?:\.\d+)+$/);
  }
});
