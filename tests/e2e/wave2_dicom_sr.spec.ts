import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import { bearer, CASE_A, devLogin, env, findStudy, isResponse, json, openPartnerSidebar, openStudy, probe } from './helpers';

test('Radiologist export produces unsigned preliminary FHIR DiagnosticReport + DICOM SR TID-1500 and fails closed on unaccepted measurements', async ({
  request,
}) => {
  await probe(request, `${env.radAgentUrl}/healthz`);
  const radToken = await devLogin(request, env.radiologistParty);
  const studyUid = await findStudy(request, CASE_A.accession);
  const exportUrl = `${env.radAgentUrl}/r/v1/reports/${studyUid}/export`;

  // Unaccepted agent_proposed measurement must fail closed with HTTP 400.
  const denied = await request.post(exportUrl, {
    headers: bearer(radToken),
    data: {
      accession: CASE_A.accession,
      include_dicom_sr: true,
      measurements: [{
        id: 'm-unaccepted', label: 'Diameter', value: 8.5, unit: 'mm',
        origin: 'agent_proposed', accepted: false,
      }],
    },
  });
  expect(denied.status()).toBe(400);
  const deniedBody = await denied.json();
  expect(deniedBody.diagnostic_report).toBeUndefined();

  // Valid human + human-accepted measurements produce unsigned preliminary FHIR + DICOM SR TID-1500.
  const exported = await json<{
    preliminary: boolean;
    signed: boolean;
    diagnostic_report: { resourceType: string; status: string };
    dicom_sr: { media_type: string; base64: string };
  }>(
    await request.post(exportUrl, {
      headers: bearer(radToken),
      data: {
        accession: CASE_A.accession,
        include_dicom_sr: true,
        findings: [CASE_A.finding],
        impression: CASE_A.finding,
        measurements: [
          { id: 'm-1', label: 'Diameter', value: 7.25, unit: 'mm', origin: 'human' },
          { id: 'm-2', label: 'Attenuation', value: -20, unit: 'HU', origin: 'agent_proposed', accepted: true },
        ],
      },
    }),
  );
  expect(exported.preliminary).toBe(true);
  expect(exported.signed).toBe(false);
  expect(exported.diagnostic_report.resourceType).toBe('DiagnosticReport');
  expect(exported.diagnostic_report.status).toBe('preliminary');
  expect(exported.dicom_sr.media_type).toBe('application/dicom');

  const raw = Buffer.from(exported.dicom_sr.base64, 'base64');
  expect(raw.subarray(128, 132).toString('ascii')).toBe('DICM');
  expect(raw.toString('latin1')).toContain('1.2.840.10008.5.1.4.1.1.88.33');
  expect(raw.toString('latin1')).toContain('PARTIAL');
  expect(raw.toString('latin1')).toContain('UNVERIFIED');
});

const accession = 'SYN-ACC-D001';
const lengthMm = 7.25;
type ViewerWindow = Window & {
  openpacsViewer?: {
    getViewportState(): {
      activeViewportId: string;
      viewports: {
        viewportId: string; studyInstanceUID: string | null; frameOfReferenceUID: string | null;
        camera: { focalPoint: number[]; viewUp: number[] } | null;
      }[];
    };
    execute(command: object): Promise<{ ok: boolean }>;
  };
};

async function openReport(page: Page) {
  const study = await openStudy(page, accession);
  const sidebar = await openPartnerSidebar(page, accession);
  await sidebar.getByRole('tab', { name: 'Report', exact: true }).click();
  const report = sidebar.getByRole('tabpanel', { name: 'Report', exact: true });
  const button = report.getByRole('button', { name: 'Export DICOM SR', exact: true });
  await expect(button).toBeEnabled();
  const downloads: string[] = [];
  page.on('download', d => downloads.push(d.suggestedFilename()));
  return { study, sidebar, report, button, downloads, exportPath: `/r/v1/reports/${study}/export` };
}

async function proposeLength(page: Page, study: string) {
  // The camera focal point and up vector put both endpoints in the displayed image plane.
  const params = await page.waitForFunction(({ study, mm }) => {
    const state = (window as ViewerWindow).openpacsViewer?.getViewportState();
    const pane = state?.viewports.find(p => p.viewportId === state.activeViewportId);
    if (pane?.studyInstanceUID !== study || !pane.frameOfReferenceUID || !pane.camera?.focalPoint ||
        !pane.camera.viewUp) return null;
    const start = Array.from(pane.camera.focalPoint);
    const up = pane.camera.viewUp;
    const end = start.map((value, i) => value + mm * up[i] / Math.hypot(...up));
    return { tool: 'Length', world_points: [start, end], frame_of_reference_uid: pane.frameOfReferenceUID };
  }, { study, mm: lengthMm });
  const proposal = await params.evaluate(params => {
    const viewer = (window as ViewerWindow).openpacsViewer;
    if (!viewer || !params) throw new Error('Measurement viewport unavailable');
    return viewer.execute({
      contract_version: '1.1.0', protocol: 'openpacs.viewer/1', id: crypto.randomUUID(),
      command: 'createMeasurement', params,
    });
  });
  expect(proposal).toMatchObject({ ok: true, result: { origin: 'agent_proposed', study } });
}

function readSavedSr(path: string): unknown {
  const python = resolve(__dirname, '../../../hilum/.venv/bin/python');
  return JSON.parse(execFileSync(python, ['-I', '-B', '-c', `
import json, sys
from pydicom import dcmread

def measurements(node):
    for item in node.get("ContentSequence", []):
        if item.ValueType == "NUM":
            value, = item.MeasuredValueSequence
            unit, = value.MeasurementUnitsCodeSequence
            yield [float(value.NumericValue), unit.CodingSchemeDesignator, unit.CodeValue]
        yield from measurements(item)

sr = dcmread(sys.argv[1])
print(json.dumps({
    "study": sr.StudyInstanceUID, "sopClass": sr.SOPClassUID,
    "completion": sr.CompletionFlag, "verification": sr.VerificationFlag, "preliminary": sr.PreliminaryFlag,
    "measurements": list(measurements(sr)),
}))
`, path], { encoding: 'utf8' }));
}

test('Report downloads the accepted Length as a preliminary Comprehensive SR', async ({ page }, testInfo) => {
  const { study, report, button, downloads, exportPath } = await openReport(page);
  await proposeLength(page, study);
  await report.getByRole('button', { name: 'Accept measurement', exact: true }).click();
  await expect(report.getByText('Length · Accepted', { exact: true })).toBeVisible();

  const [download, response] = await Promise.all([
    page.waitForEvent('download'),
    page.waitForResponse(r => isResponse(r, 'POST', exportPath)),
    button.click(),
  ]);
  expect(response.request().postDataJSON()).toMatchObject({
    accession, include_dicom_sr: true,
    measurements: [{ label: 'Length', value: lengthMm, unit: 'mm', origin: 'human_accepted', accepted: true }],
  });
  const exported = await json<{ dicom_sr: { base64: string } }>(response);
  const filename = `preliminary-sr-${accession}.dcm`;
  expect(download.suggestedFilename()).toBe(filename);
  const path = testInfo.outputPath(filename);
  await download.saveAs(path);
  expect(await download.failure()).toBeNull();
  expect(await readFile(path)).toEqual(Buffer.from(exported.dicom_sr.base64, 'base64'));
  expect(readSavedSr(path)).toEqual({
    study, sopClass: '1.2.840.10008.5.1.4.1.1.88.33',
    completion: 'PARTIAL', verification: 'UNVERIFIED', preliminary: 'PRELIMINARY',
    measurements: [[lengthMm, 'UCUM', 'mm']],
  });
  await expect(report.getByRole('status')).toHaveText(`Exported · ${filename}`);
  expect(downloads).toEqual([filename]);
});

test('Report shows an error and does not download an empty DICOM SR', async ({ page }) => {
  const { study, sidebar, report, button, downloads, exportPath } = await openReport(page);
  const empty = {
    study_instance_uid: study, accession, preliminary: true, signed: false,
    dicom_sr: { media_type: 'application/dicom', base64: '' },
  };
  await page.route(url => url.pathname === exportPath, route => route.fulfill({ json: empty }));
  const [response] = await Promise.all([
    page.waitForResponse(r => isResponse(r, 'POST', exportPath)),
    button.click(),
  ]);
  expect(await json(response)).toEqual(empty);
  const alert = sidebar.getByRole('alert');
  await expect(alert).toHaveText('DICOM SR export unavailable.');
  await expect(alert).toBeVisible();
  await expect(report.getByRole('status')).toBeEmpty();
  await expect(button).toBeEnabled();
  await page.close();
  expect(downloads).toEqual([]);
});
