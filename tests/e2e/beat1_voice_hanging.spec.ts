import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { expect, test, type APIRequestContext, type Page } from '@playwright/test';
import {
  activeDemoMode, CASE_A, env, expectBanners, expectPartnerClosed, findStudy, json, openPartnerSidebar, openStudy, probe,
} from './helpers';

const currentAccession = 'SYN-ACC-D002';
const priorAccession = 'SYN-ACC-D001';
const ctAccession = 'SYN-ACC-C001';

type ViewportState = {
  layout: { rows: number; columns: number };
  viewports: {
    viewport_id: string;
    series_instance_uid: string;
    image: { study_instance_uid: string };
    voi: { window_width: number; window_center: number } | null;
  }[];
};

async function viewportState(page: Page): Promise<ViewportState> {
  return page.evaluate(() => {
    const viewer = window as Window & {
      commandsManager?: {
        runCommand(name: string, params: object, context: string): ViewportState;
      };
    };
    if (!viewer.commandsManager) throw new Error('OHIF command manager is unavailable');
    return viewer.commandsManager.runCommand('getViewportState', {}, 'OPENPACS');
  });
}

function layoutAndVoi(state: ViewportState) {
  return {
    layout: state.layout,
    viewports: state.viewports.map(({ viewport_id, series_instance_uid, image, voi }) => ({
      viewport_id,
      series_instance_uid,
      study_instance_uid: image?.study_instance_uid,
      voi,
    })),
  };
}

async function undoable(page: Page, action: () => Promise<void>, check: () => Promise<void>) {
  const before = layoutAndVoi(await viewportState(page));
  expect(before.viewports.length).toBeGreaterThan(0);
  await action();
  const undo = page.getByRole('button', { name: 'Undo', exact: true });
  await expect(undo).toBeVisible();
  await check();
  expect(layoutAndVoi(await viewportState(page))).not.toEqual(before);
  await undo.click();
  await expect.poll(async () => layoutAndVoi(await viewportState(page))).toEqual(before);
}

async function transcribe(request: APIRequestContext, filename: string) {
  const audio = await readFile(resolve(__dirname, '../../data/replay/wav', filename));
  return json<{ text: string; duration_ms: number }>(
    await request.post(`${env.viewerUrl}/asr/v1/transcribe`, {
      data: audio,
      headers: { 'Content-Type': 'audio/wav' },
      timeout: 15_000,
    }),
  );
}

async function phaseSeries(request: APIRequestContext, studyUid: string): Promise<string[]> {
  const series = await json<Record<string, { Value?: string[] }>[]>(
    await request.get(`${env.viewerUrl}/dicom-web/studies/${studyUid}/series`, {
      headers: { Accept: 'application/dicom+json' },
    }),
  );
  for (const curated of ['opposed-phase', 'precontrast', 'arterial', 'portal', 'delayed']) {
    expect(series.filter((row) => row['0008103E']?.Value?.[0] === `T1 FLASH ${curated}`)).toHaveLength(1);
  }
  return ['arterial', 'portal'].map((phase) => {
    const matching = series.filter((row) => row['0008103E']?.Value?.[0] === `T1 FLASH ${phase}`);
    expect(matching).toHaveLength(1);
    const uid = matching[0]['0020000E']?.Value?.[0];
    if (!uid) throw new Error(`No series UID for the ${phase} phase`);
    return uid;
  });
}

test('mandatory notices are visible on all three surfaces', async ({ page, context, request }) => {
  const mode = await activeDemoMode(request);
  const clinician = await context.newPage();
  const patient = await context.newPage();
  await Promise.all([
    openStudy(page, currentAccession),
    clinician.goto(env.clinicianUrl),
    patient.goto(env.patientUrl),
  ]);
  await Promise.all([page, clinician, patient].map((surface) => expectBanners(surface, mode)));
  await expectPartnerClosed(page);
});

test('the ASR proxy transcribes both replay fixtures within cold and warm budgets', async ({ request }) => {
  await probe(request, `${env.asrUrl}/healthz`);
  const cold = await transcribe(request, 'prior-compare-hang.wav');
  expect(cold.duration_ms).toBeGreaterThan(0);
  expect(cold.duration_ms).toBeLessThan(12_000);
  expect(cold.text).toMatch(/\b(?:hang|compare|comparison)\b/i);
  expect(cold.text).toMatch(/\bprior\b/i);

  const warm = await transcribe(request, 'prior-compare-hang.wav');
  expect(warm.duration_ms).toBeGreaterThan(0);
  expect(warm.duration_ms).toBeLessThan(2_000);
  expect(warm.text).toBe(cold.text);

  const liver = await transcribe(request, 'liver-window.wav');
  expect(liver.text).toMatch(/\bliver window\b/i);
});

test('OHIF applies the prior comparison and CT window immediately and undoes each', async ({ page }) => {
  const currentUid = await openStudy(page, currentAccession);
  const priorUid = await findStudy(page.request, priorAccession);
  const [currentSeries, priorSeries] = await Promise.all([
    phaseSeries(page.request, currentUid),
    phaseSeries(page.request, priorUid),
  ]);

  await expectPartnerClosed(page);
  const sidebar = await openPartnerSidebar(page, currentAccession);
  await expect(sidebar).toHaveCSS('width', '420px');
  await expect(sidebar).toHaveCSS('background-color', 'rgb(15, 23, 42)');
  await sidebar.getByRole('tab', { name: 'Assistant' }).click();

  await undoable(page,
    () => sidebar.getByRole('button', { name: /liver mri.*prior/i }).click(),
    async () => {
      await expect.poll(async () => {
        const state = await viewportState(page);
        return {
          layout: state.layout,
          slots: state.viewports.map(({ image, series_instance_uid }) =>
            [image.study_instance_uid, series_instance_uid]),
        };
      }).toEqual({
        layout: { rows: 2, columns: 2 },
        slots: [
          [currentUid, currentSeries[0]],
          [currentUid, currentSeries[1]],
          [priorUid, priorSeries[0]],
          [priorUid, priorSeries[1]],
        ],
      });
    });

  await openStudy(page, ctAccession);
  await openPartnerSidebar(page, ctAccession);
  await sidebar.getByRole('tab', { name: 'Assistant' }).click();
  await undoable(page,
    () => sidebar.getByRole('button', { name: /liver window/i }).click(),
    async () => {
      await expect.poll(async () => (await viewportState(page)).viewports[0]?.voi)
        .toMatchObject({ window_width: 150, window_center: 60 });
    });
});

test('OHIF refuses a CT window on the Case A ultrasound', async ({ page }) => {
  await openStudy(page, CASE_A.accession);
  const sidebar = await openPartnerSidebar(page, CASE_A.accession);
  await sidebar.getByRole('tab', { name: 'Assistant' }).click();
  const before = await viewportState(page);
  const composer = sidebar.getByRole('textbox');
  await composer.fill('Liver window');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  await expect(page.getByRole('alert')).toHaveText('CT windows are unavailable on ultrasound');
  await expect(page.getByRole('button', { name: 'Undo', exact: true })).toHaveCount(0);
  expect(await viewportState(page)).toEqual(before);
});
