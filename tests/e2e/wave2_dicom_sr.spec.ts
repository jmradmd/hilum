import { expect, test } from '@playwright/test';
import { bearer, CASE_A, devLogin, env, findStudy, json, probe } from './helpers';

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
