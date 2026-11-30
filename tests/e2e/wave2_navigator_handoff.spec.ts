import { randomUUID } from 'node:crypto';
import { expect, test } from '@playwright/test';
import { CLINICAL_STRINGS } from '../../apps/shared/clinical-strings';
import {
  bearer, CASE_A, devLogin, env, expectDaylight, json, openSymptomChecklist, probe,
} from './helpers';

test('4th-party Care Navigator accepts handoff, advances exam milestones to scan_complete, and exposes 7-family arsenal', async ({
  browser, request,
}) => {
  await probe(request, `${env.navigatorUrl}/healthz`);
  const arsenal = await json<{ families?: Record<string, unknown> | unknown[]; roles?: unknown[] }>(
    await request.get(`${env.navigatorUrl}/nav/v1/arsenal/roles`),
  );
  const serialized = JSON.stringify(arsenal).toLowerCase();
  expect(serialized).not.toContain('chest_rad_protocoling');
  expect(serialized).not.toContain('chest rad protocoling');
  const familyCount = Array.isArray(arsenal.families)
    ? arsenal.families.length
    : Object.keys(arsenal.families ?? {}).length;
  expect(familyCount).toBeGreaterThanOrEqual(7);

  const radToken = await devLogin(request, env.radiologistParty);
  const provToken = await devLogin(request, env.clinicianParty);
  const navLogin = await json<{ token: string }>(
    await request.post(`${env.relayUrl}/v1/dev/login`, {
      data: { participant_id: 'demo-navigator', role: 'care_navigator', actor_type: 'human', actor_display: 'Pat Morgan' },
    }),
  );
  const navToken = navLogin.token;
  const partyId = `e2e-w2-nav-${randomUUID().slice(0, 8)}`;

  const thread = await json<{ thread_id: string }>(
    await request.post(`${env.relayUrl}/v1/threads`, {
      headers: bearer(radToken),
      data: {
        scenario_id: CASE_A.scenario,
        accession: CASE_A.accession,
        category: 2,
        patient_ref: CASE_A.patientRef,
        participants: [
          { role: 'radiologist', actor_type: 'human', participant_id: env.radiologistParty },
          { role: 'ordering_provider', actor_type: 'human', participant_id: env.clinicianParty },
          { role: 'radiologist', actor_type: 'agent', participant_id: 'radiologist-agent' },
          { role: 'ordering_provider', actor_type: 'agent', participant_id: 'provider-agent' },
          { role: 'care_navigator', actor_type: 'human', participant_id: 'demo-navigator' },
          { role: 'care_navigator', actor_type: 'agent', participant_id: 'navigator-agent' },
          { role: 'patient', actor_type: 'human', participant_id: partyId },
        ],
      },
    }),
    201,
  );
  const enrollment = await json<{ token: string }>(
    await request.post(`${env.relayUrl}/v1/enrollments`, {
      headers: bearer(provToken),
      data: { thread_id: thread.thread_id, party_id: partyId, dob: CASE_A.dob },
    }),
    201,
  );

  const accepted = await json<{ ok: boolean; may_acknowledge: boolean }>(
    await request.post(`${env.navigatorUrl}/nav/v1/threads/${thread.thread_id}/handoff-accept`, {
      headers: bearer(navToken),
      data: { note: 'Navigator coordinating transport and arrival' },
    }),
  );
  expect(accepted.ok).toBe(true);
  expect(accepted.may_acknowledge).toBe(false);

  for (const [code, scanComplete] of [['arrived', false], ['exam_started', false], ['exam_completed', true]] as const) {
    const res = await json<{ ok: boolean; code: string; scan_complete_emitted: boolean; may_acknowledge: boolean }>(
      await request.post(`${env.navigatorUrl}/nav/v1/threads/${thread.thread_id}/status`, {
        headers: bearer(navToken),
        data: { code },
      }),
    );
    expect(res.ok).toBe(true);
    expect(res.code).toBe(code);
    expect(res.may_acknowledge).toBe(false);
    expect(res.scan_complete_emitted).toBe(scanComplete);
  }

  const phone = await browser.newContext({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });
  try {
    const page = await phone.newPage();
    await openSymptomChecklist(page, `/l/${enrollment.token}`);
    await expectDaylight(page.getByTestId('page-shell'));
    await expect(page.getByText(CLINICAL_STRINGS.items['status.scan_complete'].text, { exact: true })).toBeVisible();
  } finally {
    await phone.close();
  }
});
