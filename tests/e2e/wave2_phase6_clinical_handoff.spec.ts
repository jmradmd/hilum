import { expect, test, type Request } from '@playwright/test';
import { actionResponse, CASE_A, devLogin, env, expectEd25519, getMessages, json } from './helpers';
import { chooseCase, openStage, startEpisode } from './stage-episode.cjs';

test('a patient chart isolates its conversation and only releases the separately approved ER instruction', async ({ page }) => {
  test.setTimeout(150_000);
  const stage = await openStage(page, `${env.clinicianUrl}/stage?case=b`);
  const clinician = page.frameLocator('iframe[title="Clinician Mobile EHR"]');
  const patient = page.frameLocator('iframe[title="Patient Care Portal"]');
  const launcher = clinician.getByTestId('clinician-chat-launcher');
  const chat = clinician.getByTestId('clinician-chat-drawer');
  await expect(clinician.getByText('In review', { exact: true }).first()).toBeVisible();
  const other = await startEpisode(page, 'b', stage);
  const caseBRow = clinician.getByTestId('inbox-row-b');
  await expect(caseBRow).toHaveClass(/\burgent\b/, { timeout: 20_000 });
  await expect(caseBRow).toContainText('Urgent');
  await caseBRow.click();
  await clinician.getByRole('tab', { name: 'Assistant' }).click();
  const presets = ['Medication', 'Labs', 'Imaging'];
  const posts: string[] = [];
  const clinicianSrc = await clinician.owner().getAttribute('src');
  expect(clinicianSrc).toContain(other.tid);
  const observe = (req: Request) => {
    if (req.method() === 'POST' && req.frame().url() === clinicianSrc) posts.push(new URL(req.url()).pathname);
  };
  page.on('request', observe);
  for (const name of presets) {
    const chip = clinician.getByRole('button', { name, exact: true });
    const prompt = await chip.getAttribute('title');
    expect(prompt).toBeTruthy();
    await chip.click();
    await expect(clinician.getByRole('textbox', { name: 'Custom clinical question' })).toHaveValue(prompt!);
  }
  page.off('request', observe);
  expect(posts).toEqual([]);

  await launcher.click();
  const note = 'Case B handoff ' + other.tid;
  await chat.getByRole('textbox', { name: 'Message care team' }).fill(note);
  await chat.getByRole('button', { name: 'Post', exact: true }).click();
  await expect(chat.getByRole('log')).toContainText(note);

  const view = await chooseCase(page, 'a');
  const { wire, tid, sidebar } = await startEpisode(page, 'a', view);
  const activeList = clinician.getByRole('list', { name: 'Active clinical messages' });
  const maribelRow = clinician.getByTestId('inbox-row-a');
  await expect(maribelRow).toBeVisible();
  await expect(maribelRow).toHaveClass(/\burgent\b/, { timeout: 20_000 });
  await expect(maribelRow).toContainText('Urgent');
  // Case B (active Cat 1 from line 13) stays #1; Maribel (active Cat 2) jumps to #2 above unstarted cases.
  await expect(activeList.getByRole('listitem').nth(0).getByTestId('inbox-row-b')).toBeVisible();
  await expect(activeList.getByRole('listitem').nth(1).getByTestId('inbox-row-a')).toBeVisible();
  await maribelRow.click();
  const token = await devLogin(page.request, env.clinicianParty);
  const messages = () => getMessages(page.request, token, tid);
  await launcher.click();
  await expect(chat.locator('.chat-chart')).toHaveText('Maribel Rivera');
  await expect(chat.getByRole('log')).toContainText(CASE_A.finding);
  await expect(chat.getByRole('group', { name: 'Clinical conversations' })).toHaveCount(0);
  await expect(chat.getByRole('button', { name: 'Open full chart' })).toHaveCount(0);
  await expect(chat).not.toContainText(note);
  await expect(chat.getByRole('log')).not.toContainText(/Desmond|timer_fired|gpt-6\.2-sol|deterministic policy/i);
  await launcher.click();
  const location = wire.locator('[data-prompt-kind="acute_location"]').first();
  await expect(location).toBeVisible({ timeout: 45_000 });
  await expect(wire).not.toContainText(/Bay 2|ED CT/i);
  await expect(wire).not.toContainText(/no signed technologist answer/i);

  await patient.getByRole('button', { name: 'Start Urgent Symptom Check' }).click();
  const [answer] = await Promise.all([
    page.waitForResponse(r => r.request().method() === 'POST' && /\/p\/v1\/link\/[^/]+\/answer$/.test(new URL(r.url()).pathname)),
    patient.getByRole('checkbox', { name: 'Chest pain' }).check(),
  ]);
  expect(answer.ok(), 'Patient symptom recorded').toBe(true);
  const emergency = patient.locator('.emergency');
  await expect(emergency).toBeVisible();
  await expect(wire.getByText('Reported: Chest pain', { exact: true })).toBeVisible({ timeout: 30_000 });
  const draftHeader = 'Draft Patient Instruction -- Awaiting Clinician Approval';
  await expect(wire.getByTestId('draft-patient-instruction')).toContainText(draftHeader, { timeout: 45_000 });
  const draft = (await messages()).find(m => m.type === 'approval_request' && m.body.gate_type === 'patient_instruction');
  expect(draft?.visibility.scope).toBe('clinical_only');
  const text = draft!.body.summary!;
  expect(text).toContain(CASE_A.emergencyDepartment);

  const ack = actionResponse(page, 'acknowledge');
  await clinician.getByRole('button', { name: 'Acknowledge Receipt' }).click();
  expect((await ack).status()).toBe(202);
  // Wait for a successful post-ack patient refresh so absence cannot pass on a stale handset.
  await page.waitForResponse(r => r.frame().parentFrame() === page.mainFrame()
    && r.request().method() === 'GET' && /\/p\/v1\/link\/[^/]+$/.test(new URL(r.url()).pathname) && r.ok());
  await expect(emergency).toBeVisible();
  await expect(patient.locator('body')).not.toContainText(text);
  await expect(patient.locator('body')).not.toContainText(draftHeader);
  await expect(patient.getByTestId('care-team-instruction-card')).toHaveCount(0);
  await expect(patient.getByText('Coordination Feed', { exact: true })).toHaveCount(0);
  expect((await messages()).filter(m => m.type === 'patient_instruction')).toHaveLength(0);

  await clinician.getByRole('tab', { name: 'Action' }).click();
  const approved = actionResponse(page, 'approve');
  await clinician.getByRole('button', { name: 'Approve instruction' }).click();
  const approval = await approved;
  expect(approval.status()).toBe(202);
  expect(approval.request().postDataJSON()).toMatchObject({ thread_id: tid, gate_type: 'patient_instruction', subject_hash: draft!.body.subject_hash });
  const card = patient.getByTestId('care-team-instruction-card');
  await expect(card.getByRole('heading', { name: 'Message from Your Care Team' })).toBeVisible({ timeout: 15_000 });
  await expect(card).toContainText(text);
  await expect(patient.locator('div:has(> .emergency) + [data-testid="care-team-instruction-card"]')).toBeVisible();
  await expect(patient.getByTestId('symptom-checklist-summary')).toBeVisible();
  const delivered = (await messages()).find(m => m.type === 'patient_instruction' && m.body.subject_hash === draft!.body.subject_hash);
  expect(delivered?.visibility.scope).toBe('all_participants');
  expectEd25519(delivered!);
  await patient.getByRole('button', { name: 'Back', exact: true }).click();
  await expect(patient.getByRole('heading', { name: 'Hi, Maribel' })).toBeVisible();
  await expect(card).toContainText(text);
  await expect(card).toBeInViewport();

  const signed = actionResponse(page, 'approve');
  await clinician.getByTestId('cta_pe').getByRole('button', { name: 'Sign order' }).click();
  expect((await json<{ fhir_version_ref: string }>(await signed, 202)).fhir_version_ref).toMatch(/ServiceRequest\/.+\/_history\//);
  for (const tab of ['Action', 'Alert']) {
    await clinician.getByRole('tab', { name: tab, exact: true }).click();
    const row = clinician.getByRole('tabpanel', { name: tab }).locator('[data-order-key="cta_pe"]');
    await expect(row.getByText('Order Signed', { exact: true })).toBeVisible();
  }
  await sidebar.getByRole('tab', { name: 'Report' }).click();
  const receipt = sidebar.getByRole('tabpanel', { name: 'Report' }).getByTestId('openpacs-order-signed');
  await expect(receipt.getByText('Order Signed', { exact: true })).toBeVisible();
  await expect(receipt).toContainText(/CTA|pulmonary/i);
});

test('top-bar Harness Wizard overlay opens Role Arsenal and Creator non-destructively', async ({ page }) => {
  await openStage(page, `${env.clinicianUrl}/stage`);
  const shell = page.getByTestId('stage-shell');
  const bar = page.getByTestId('stage-bar');
  const wizardBtn = page.getByTestId('stage-harness-wizard-btn');
  await expect(bar).toBeVisible();
  await expect(wizardBtn).toBeVisible();
  const barBox = await bar.boundingBox();
  const btnBox = await wizardBtn.boundingBox();
  expect(barBox).not.toBeNull();
  expect(btnBox).not.toBeNull();
  expect(barBox!.height).toBeLessThanOrEqual(44);
  expect(btnBox!.x).toBeGreaterThanOrEqual(barBox!.x);
  expect(btnBox!.x + btnBox!.width).toBeLessThanOrEqual(barBox!.x + barBox!.width + 1);
  expect(btnBox!.y + btnBox!.height).toBeLessThanOrEqual(barBox!.y + barBox!.height + 1);

  const episodeBefore = await shell.getAttribute('data-episode');
  const iframeCount = await page.locator('.stage-grid iframe').evaluateAll((els) => {
    els.forEach((el, idx) => el.setAttribute('data-hw-keep', `kept-${idx}`));
    return els.length;
  });
  expect(iframeCount).toBeGreaterThanOrEqual(2);

  await wizardBtn.click();
  const modal = page.getByTestId('harness-wizard-modal');
  await expect(modal).toBeVisible();
  await expect(modal.getByTestId('harness-view-arsenal')).toBeVisible();

  await modal.locator('[data-testid^="clone-role-"]').first().click();
  await expect(modal.getByTestId('harness-view-creator')).toBeVisible();
  const wireStatus = modal.getByTestId('wire-status');
  await expect(wireStatus).toHaveAttribute('data-state', 'ok');
  await expect(wireStatus).toContainText(/Compliant with Hilum Wire/i);

  await modal.getByTestId('simulated-wire-check').click();
  await expect(modal.getByTestId('rejection-banner')).toBeVisible();
  await expect(wireStatus).toHaveAttribute('data-state', 'refused');

  await modal.getByTestId('reset-compliant').click();
  await expect(modal.getByTestId('rejection-banner')).toBeHidden();
  await expect(wireStatus).toHaveAttribute('data-state', 'ok');
  await expect(wireStatus).toContainText(/Compliant with Hilum Wire/i);

  await page.keyboard.press('Escape');
  await expect(modal).toHaveCount(0);
  expect(await shell.getAttribute('data-episode')).toBe(episodeBefore);
  expect(await page.locator('.stage-grid iframe').evaluateAll((els) => els.map((el) => el.getAttribute('data-hw-keep'))))
    .toEqual(Array.from({ length: iframeCount }, (_, idx) => `kept-${idx}`));

  await wizardBtn.click();
  await expect(modal).toBeVisible();
  await modal.getByTestId('harness-wizard-close').click();
  await expect(modal).toHaveCount(0);
  expect(await shell.getAttribute('data-episode')).toBe(episodeBefore);
  expect(await page.locator('.stage-grid iframe').evaluateAll((els) => els.map((el) => el.getAttribute('data-hw-keep'))))
    .toEqual(Array.from({ length: iframeCount }, (_, idx) => `kept-${idx}`));
});
