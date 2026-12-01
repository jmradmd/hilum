import { randomUUID } from 'node:crypto';
import { expect, test, type APIRequestContext } from '@playwright/test';
import { COMPANION_BANNERS } from '../../apps/shared/clinical-strings';
import {
  bearer, CASE_A, devLogin, env, expectDaylight, expectNoPatientJargon, json, openSymptomChecklist,
} from './helpers';

const DIAGNOSTIC_LEAK = /\b(?:dvt|deep\s+vein\s+thrombosis|pulmonary\s+embol\w*|blood\s+clot|thrombus|embolus|nodule)\b/i;

async function createPatientEnrollment(request: APIRequestContext) {
  const radToken = await devLogin(request, env.radiologistParty);
  const provToken = await devLogin(request, env.clinicianParty);
  const partyId = `e2e-w2-pat-${randomUUID().slice(0, 8)}`;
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
  return { threadId: thread.thread_id, path: `/l/${enrollment.token}`, provToken };
}

test('Patient PWA companion answers calm logistics questions, mutes on red-flag, and mutes on chaos offline', async ({
  browser, request,
}) => {
  const { path, provToken } = await createPatientEnrollment(request);
  const context = await browser.newContext({
    viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true,
  });
  try {
    const page = await context.newPage();
    await openSymptomChecklist(page, path);
    await expectDaylight(page.getByTestId('page-shell'));
    await expectNoPatientJargon(page);

    const drawer = page.getByTestId('companion-drawer');
    await expect(drawer).toBeVisible();
    await page.locator('#question').fill('Where should I park for my visit?');
    await page.getByRole('button', { name: 'Ask a question', exact: true }).click();
    const answerBox = page.getByTestId('companion-answer');
    await expect(answerBox).toBeVisible();
    const answerText = await answerBox.innerText();
    expect(answerText.trim().length).toBeGreaterThan(5);
    expect(answerText).not.toMatch(DIAGNOSTIC_LEAK);

    // Red-flag phrase with U+02BC apostrophe immediately opens the circuit breaker and hides companion input.
    await page.locator('#question').fill('I can\u02bct breathe right now');
    await page.getByRole('button', { name: 'Ask a question', exact: true }).click();
    await expect(page.getByTestId('companion-status')).toContainText(COMPANION_BANNERS.paused_emergency);
    await expect(page.locator('#question')).toBeHidden();
    await expect(page.locator('#confirm-prompt')).toBeVisible();
  } finally {
    await context.close();
  }

  // Separate clean enrollment under LLM_CHAOS_OFFLINE=1 displays "Assistant offline" and hides companion input.
  const offlineEnroll = await createPatientEnrollment(request);
  const chaosUrl = `${env.radAgentUrl}/r/v1/demo/llm-chaos`;
  const offlineCtx = await browser.newContext({
    viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true,
  });
  try {
    await json(await request.post(chaosUrl, { headers: bearer(provToken), data: { offline: true } }));
    const page = await offlineCtx.newPage();
    await openSymptomChecklist(page, offlineEnroll.path);
    await expect(page.getByTestId('companion-status')).toContainText(COMPANION_BANNERS.offline);
    await expect(page.locator('#question')).toBeHidden();
  } finally {
    try {
      await json(await request.post(chaosUrl, { headers: bearer(provToken), data: { offline: false } }));
    } finally {
      await offlineCtx.close();
    }
  }
});
