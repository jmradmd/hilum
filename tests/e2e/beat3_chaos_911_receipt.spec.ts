import { expect, test, type Page, type Route } from '@playwright/test';
import {
  CHAOS_OFFLINE_BADGE, EMS_SUMMARY_CARD, JOINT_COMMISSION_REPORT_TEMPLATE, JUDGE_PRESETS,
  PE_SYMPTOM_CHECK, SN_EMERGENCY_NOW,
} from '../../apps/shared/clinical-strings';
import {
  actionResponse, bearer, CASE_A, clinicianThreadUrl, devLogin, env, expectEd25519, expectNoPatientJargon,
  getMessages, isResponse, json, openPartnerSidebar, openStudy, openSymptomChecklist, patientPath, readCase, type AskResult,
} from './helpers';

async function expectDobLockout(page: Page, mainPath: string) {
  let lockoutUrl = env.lockoutPatientUrl;
  if (!lockoutUrl) {
    const radToken = await devLogin(page.request, env.radiologistParty);
    const partyId = `pat-lockout-${Date.now()}`;
    const thread = await json<{ thread_id: string }>(await page.request.post(`${env.relayUrl}/v1/threads`, {
      headers: bearer(radToken),
      data: {
        scenario_id: CASE_A.scenario,
        accession: CASE_A.accession,
        category: 2,
        patient_ref: CASE_A.patientRef,
        participants: [
          { participant_id: env.radiologistParty, actor_type: 'human', role: 'radiologist' },
          { participant_id: env.clinicianParty, actor_type: 'human', role: 'ordering_provider' },
          { participant_id: partyId, actor_type: 'human', role: 'patient' },
        ],
      },
    }), 201);
    const enrollment = await json<{ token: string }>(await page.request.post(`${env.relayUrl}/v1/enrollments`, {
      headers: bearer(radToken),
      data: { thread_id: thread.thread_id, party_id: partyId, dob: CASE_A.dob },
    }), 201);
    lockoutUrl = `${env.patientUrl}/l/${enrollment.token}`;
  }
  const path = patientPath(lockoutUrl);
  expect(path === mainPath, 'The lockout fixture must use its own enrollment').toBe(false);
  const endpoint = `${env.patientUrl}/p/v1/link/${path.split('/').at(-1)}/verify-dob`;
  for (let attempt = 1; attempt <= 5; attempt++) {
    const response = await page.request.post(endpoint, { data: { dob: '1900-01-01' } });
    if (attempt < 5) {
      expect([401, 403]).toContain(response.status());
    } else {
      expect(JSON.stringify(await json<unknown>(response, 423))).toMatch(/"LOCKED"/);
    }
  }
  const correct = await page.request.post(endpoint, { data: { dob: CASE_A.dob } });
  expect(JSON.stringify(await json<unknown>(correct, 423))).toMatch(/"LOCKED"/);
}

async function timeEmergencyInsertion(page: Page) {
  return page.evaluateHandle(() => {
    const state = { elapsed: null as number | null };
    let tap: number | undefined;
    const capture = () => { tap = performance.now(); };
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

test('model outage preserves the phone emergency path and named Category 1 receipt', async ({
  page, request, context, browser,
}) => {
  const run = await readCase();
  const token = await devLogin(request, env.clinicianParty);
  const clinicianContext = await browser.newContext({ viewport: { width: 1600, height: 960 } });
  const clinician = await clinicianContext.newPage();
  const toggle = (enabled: boolean) => request.post(`${env.radAgentUrl}/r/v1/demo/llm-chaos`, {
    headers: bearer(token), data: { offline: enabled },
  });

  try {
    expect((await toggle(true)).status()).toBe(200);
    await clinician.goto(clinicianThreadUrl(run.threadId));
    await expect(clinician.getByText(CHAOS_OFFLINE_BADGE, { exact: true })).toBeVisible();
    await clinician.getByRole('tab', { name: 'Assistant', exact: true }).click();
    const medicationResponse = clinician.waitForResponse((response) =>
      isResponse(response, 'POST', `/pr/v1/threads/${run.threadId}/ask`));
    await clinician.getByRole('button', { name: 'Medication', exact: true }).click();
    await expect(clinician.getByRole('textbox', { name: 'Custom clinical question' })).toHaveValue(JUDGE_PRESETS.Medication);
    await clinician.getByRole('button', { name: 'Ask', exact: true }).click();
    const medication = await medicationResponse;
    expect(medication.request().postDataJSON().question).toBe(JUDGE_PRESETS.Medication);
    const record = await json<AskResult>(medication);
    expect(record).toMatchObject({ hops: 0, timed_out: false });
    expect(record.cited_refs).toContain(CASE_A.medicationRef);
    expect(record.answer).toContain(`Recorded reason: "${CASE_A.stopReason}`);
    await expect(clinician.getByRole('button', { name: 'Record match', exact: true })).toBeVisible();
    await expect(clinician.getByText(CASE_A.stopReason, { exact: false })).toBeVisible();

    const lockout = await context.newPage();
    await expectDobLockout(lockout, run.patientPath);
    await lockout.close();
    await openSymptomChecklist(page, run.patientPath);
    expect(await page.evaluate(() => [innerWidth, innerHeight])).toEqual([390, 844]);
    await expect(page.getByRole('checkbox')).toHaveCount(PE_SYMPTOM_CHECK.options.length);
    for (const option of PE_SYMPTOM_CHECK.options) {
      await expect(page.getByRole('checkbox', { name: option.label, exact: true })).toBeVisible();
    }
    await expect(page.getByRole('link', { name: PE_SYMPTOM_CHECK.free_text_link.label })).toBeVisible();
    await expectNoPatientJargon(page);

    const emergency = page.locator('.emergency');
    await expect(emergency).toHaveCount(0);
    const answerPath = `/p/v1/link/${run.patientPath.split('/').at(-1)}/answer`;
    const answerUrl = new URL(answerPath, env.patientUrl).href;
    let releaseAnswers!: () => void;
    const hold = new Promise<void>((resolve) => { releaseAnswers = resolve; });
    const submitted: Route[] = [];
    const continuing: Promise<void>[] = [];
    let held = true;
    const stall = (route: Route) => {
      if (!held || route.request().method() !== 'POST') return route.fallback();
      submitted.push(route);
      const pending = hold.then(() => route.continue());
      continuing.push(pending);
      return pending;
    };
    await page.route(answerUrl, stall);
    try {
      const timing = await timeEmergencyInsertion(page);
      await page.getByRole('checkbox', { name: 'Chest pain', exact: true }).tap();
      await page.getByRole('checkbox', { name: 'Difficulty breathing', exact: true }).tap();
      await expect.poll(() => submitted.length).toBe(2);
      await expect(emergency.getByText(SN_EMERGENCY_NOW.title, { exact: true })).toBeVisible();
      await expect(emergency.getByText(SN_EMERGENCY_NOW.instruction, { exact: true })).toBeVisible();
      await expect(emergency.getByText(SN_EMERGENCY_NOW.status_sending, { exact: true })).toBeVisible();
      const elapsed = await timing.evaluate((state) => state.elapsed);
      await timing.dispose();
      expect(elapsed, 'First symptom tap to emergency card insertion (ms)').not.toBeNull();
      expect(elapsed!).toBeGreaterThanOrEqual(0);
      expect(elapsed!).toBeLessThan(10);

      const dial = emergency.getByRole('button', { name: SN_EMERGENCY_NOW.button_label, exact: true })
        .or(emergency.getByRole('link', { name: SN_EMERGENCY_NOW.button_label, exact: true }));
      await expect(dial).toBeVisible();
      await page.evaluate((label) => {
        window.addEventListener('click', (event) => {
          const control = (event.target as Element).closest('a,button');
          if (!control || control.textContent?.trim() !== label) return;
          const href = control.getAttribute('href') ?? '';
          const intercepted = event.defaultPrevented || !href.toLowerCase().startsWith('tel:');
          if (!intercepted) event.preventDefault();
          document.documentElement.dataset.e2eDialIntercepted = String(intercepted);
        });
      }, SN_EMERGENCY_NOW.button_label);
      const patientUrl = page.url();
      await dial.tap();
      await expect(page.locator('html')).toHaveAttribute('data-e2e-dial-intercepted', 'true');
      await expect(page.getByTestId('safe-dial-notice')).toBeVisible();
      await expect(page).toHaveURL(patientUrl);

      await emergency.getByRole('button', { name: EMS_SUMMARY_CARD.button_label, exact: true }).tap();
      const ems = page.getByTestId('ems-summary-card');
      await expect(ems).toBeVisible();
      for (const fact of [
        /68\s*F/i, /5 days post right (?:total knee arthroplasty|knee replacement)/i,
        /chest pain/i, /difficulty breathing|trouble breathing/i, /outpatient (?:leg )?ultrasound today/i,
        /blood thinner stopped POD\s*2 for (?:surgical(?:-site)? )?hematoma/i,
        /moderate iodinated CT contrast allergy/i,
      ]) await expect(ems).toContainText(fact);
      await expect(ems).not.toContainText(/\b(?:DVT|PE|diagnos\w*|deep vein thrombosis|pulmonary embol(?:ism|us))\b/i);
      await expectNoPatientJargon(page);
    } finally {
      held = false;
      releaseAnswers();
      await Promise.all(continuing);
      await page.unroute(answerUrl, stall);
    }

    await expect(emergency.getByText(SN_EMERGENCY_NOW.status_confirmed, { exact: true })).toBeVisible();
    const ems = page.getByTestId('ems-summary-card');
    await expect(ems).toContainText('Care team alerted');
    const messages = () => getMessages(request, token, run.threadId);
    await expect.poll(async () => (await messages()).filter((message) =>
      message.type === 'answer' && message.body.item_id === 'pe.symptom_check',
    ).map((message) => message.body.selected_option_id).sort())
      .toEqual(['chest_pain', 'difficulty_breathing']);
    const backlog = await messages();
    const safetyNets = backlog.filter((message) => message.type === 'safety_net');
    expect(safetyNets).toHaveLength(1);
    const [safetyNet] = safetyNets;
    expect(safetyNet.body).toMatchObject({
      item_id: 'sn.emergency_now', escalated_to_category: 1, superseded_category: 2, discloses_result: false,
    });
    expect((await json<{ category: number }>(await request.get(
      `${env.relayUrl}/v1/threads/${run.threadId}`, { headers: bearer(token) },
    ))).category).toBe(1);

    await clinician.getByRole('tab', { name: 'Alert', exact: true }).click();
    await expect(clinician.getByText(/Category 1|Cat 1/i).first()).toBeVisible();
    const acknowledge = clinician.getByRole('button', { name: 'Acknowledge Receipt', exact: true });
    await expect(acknowledge).toHaveCount(1);
    await expect(clinician.getByText(CHAOS_OFFLINE_BADGE, { exact: true }).first()).toBeVisible();
    await expect(clinician.getByText(`${CASE_A.clinician}, ${CASE_A.credential}`, { exact: false }).first()).toBeVisible();
    const acknowledgment = actionResponse(clinician, 'acknowledge');
    await acknowledge.click();
    const { ack_id: ackId } = await json<{ ack_id: string }>(await acknowledgment, 202);
    expect(ackId).toMatch(/^[\w-]+$/);

    const radToken = await devLogin(request, env.radiologistParty);
    const identity = await json<{
      ack_id: string; thread_id: string; category: number;
      actor_display: string; actor_credential: string; actor_role: string;
      report_statement: string;
      signature: { alg: string; kid: string; jws: string };
    }>(await request.get(`${env.relayUrl}/ext/openpacs/v1/threads/${run.threadId}/acknowledgment-identity/${ackId}`,
      { headers: bearer(radToken) }));
    expect(identity).toMatchObject({
      ack_id: ackId, thread_id: run.threadId, category: 1,
      actor_display: CASE_A.clinician, actor_credential: CASE_A.credential,
      actor_role: 'ordering_provider', signature: { alg: 'EdDSA' },
    });
    const acknowledgmentMessages = (await messages()).filter((message) =>
      message.type === 'status' && message.body.code === 'acknowledged' &&
      message.body.target_message_id === safetyNet.message_id);
    expect(acknowledgmentMessages).toHaveLength(1);
    expect(acknowledgmentMessages[0].sender).toMatchObject({ actor_type: 'human', role: identity.actor_role });
    expectEd25519(acknowledgmentMessages[0]);

    const viewer = await clinicianContext.newPage();
    await openStudy(viewer, CASE_A.accession, run.threadId);
    await openPartnerSidebar(viewer, CASE_A.accession);
    await viewer.getByRole('tab', { name: 'Report', exact: true }).click();
    const fields = {
      cat: String(identity.category),
      name: identity.actor_display,
      credential: identity.actor_credential,
      role: identity.actor_role,
      ack_id: identity.ack_id,
    };
    const rendered = JOINT_COMMISSION_REPORT_TEMPLATE.replace(
      /\{(cat|name|credential|role|ack_id)\}/g,
      (_, key: keyof typeof fields) => fields[key],
    );
    const escape = (value: string) => value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const pattern = escape(rendered).replace('\\{time\\}', '[^;]+').replace('\\{date\\}', '[^;]+');
    await expect(viewer.getByText(new RegExp(pattern))).toBeVisible();
  } finally {
    try {
      expect((await toggle(false)).status(), 'Restore the staging model flag').toBe(200);
    } finally {
      await clinicianContext.close();
    }
  }
});
