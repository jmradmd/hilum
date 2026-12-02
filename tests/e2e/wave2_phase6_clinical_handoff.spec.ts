import { createHash } from 'node:crypto';
import { expect, test, type ConsoleMessage, type Request } from '@playwright/test';
import { actionResponse, CASE_A, devLogin, env, expectEd25519, getMessages, json } from './helpers';
import { chooseCase, openStage, startEpisode } from './stage-episode.cjs';

function isLightColor(cssColor: string): boolean {
  const oklch = cssColor.match(/^oklch\(\s*([0-9.]+)/i);
  if (oklch) return Number.parseFloat(oklch[1]) >= 0.7;
  const rgb = cssColor.match(/^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)/i);
  if (rgb) {
    const [r, g, b] = rgb.slice(1, 4).map((v) => Number.parseFloat(v) / 255);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b >= 0.55;
  }
  return false;
}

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

test('top-bar Role-Harness Wizard full-viewport overlay edits roles and live YAML non-destructively', async ({ page }) => {
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write'], { origin: env.clinicianUrl });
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
  const gridClassBefore = await page.locator('.stage-grid').getAttribute('class');
  const iframeCount = await page.locator('.stage-grid iframe').evaluateAll((els) => {
    els.forEach((el, idx) => el.setAttribute('data-hw-keep', `kept-${idx}`));
    return els.length;
  });
  expect(iframeCount).toBeGreaterThanOrEqual(2);

  const consoleErrors: string[] = [];
  const pageErrors: string[] = [];
  const externalReqs: string[] = [];
  const unexpectedWrites: string[] = [];
  const onConsole = (msg: ConsoleMessage) => {
    if (msg.type() === 'error') consoleErrors.push(msg.text());
  };
  const onPageError = (err: Error) => pageErrors.push(String(err));
  const onRequest = (req: Request) => {
    const url = req.url();
    if (!/^https?:\/\/(?:localhost|127\.0\.0\.1)(?::\d+)?\//.test(url) && !/^(?:data|blob):/.test(url)) {
      externalReqs.push(url);
    }
    if (!['GET', 'HEAD', 'OPTIONS'].includes(req.method()) && !/\/v1\/dev\/login$/.test(new URL(url).pathname)) {
      unexpectedWrites.push(`${req.method()} ${url}`);
    }
  };
  page.on('console', onConsole);
  page.on('pageerror', onPageError);
  page.on('request', onRequest);

  try {
    await wizardBtn.click();
    const modal = page.getByTestId('harness-wizard-modal');
    await expect(modal).toBeVisible();
    await expect(wizardBtn).toHaveAttribute('aria-expanded', 'true');

    const viewportSize = page.viewportSize();
    expect(viewportSize).not.toBeNull();
    const overlayBox = await modal.boundingBox();
    expect(overlayBox).not.toBeNull();
    expect(overlayBox!.x).toBe(0);
    expect(overlayBox!.y).toBe(0);
    expect(overlayBox!.width).toBe(viewportSize!.width);
    expect(overlayBox!.height).toBe(viewportSize!.height);

    const overflow = await modal.evaluate((root) => {
      const hasXOverflow = (el: Element | null) => Boolean(el && el.scrollWidth > el.clientWidth);
      return {
        doc: hasXOverflow(document.documentElement),
        overlay: hasXOverflow(root),
        top: hasXOverflow(root.querySelector('.hw-top')),
        dir: hasXOverflow(root.querySelector('.hw-dir')),
        bench: hasXOverflow(root.querySelector('.hw-bench')),
        wire: hasXOverflow(root.querySelector('.hw-wire')),
      };
    });
    expect(overflow).toEqual({ doc: false, overlay: false, top: false, dir: false, bench: false, wire: false });

    const topBar = modal.getByTestId('hw-top');
    await expect(topBar).toBeVisible();
    await expect(topBar).toHaveCSS('background-color', 'rgb(19, 43, 71)');
    const markImg = topBar.locator('img[src="/mark.svg"]');
    await expect(markImg).toBeVisible();
    expect(await markImg.evaluate((img: HTMLImageElement) => img.complete && img.naturalWidth > 0)).toBe(true);
    await expect(topBar).toContainText('Role-Harness Wizard');
    const closeBtn = modal.getByTestId('harness-wizard-close');
    await expect(closeBtn).toBeVisible();
    await expect(closeBtn).toContainText('Back to Live Stage');

    // Keyboard focus trap (Shift+Tab wraps to last focusable, Tab wraps back) & StageView shortcut suppression.
    await expect(closeBtn).toBeFocused();
    await page.keyboard.press('Shift+Tab');
    await expect(modal.getByTestId('copy-yaml-btn')).toBeFocused();
    await page.keyboard.press('Tab');
    await expect(closeBtn).toBeFocused();
    await page.keyboard.press('1');

    // Hovering Back to Live Stage must not inherit global #1E3A5F button border override.
    await closeBtn.hover();
    await expect(closeBtn).not.toHaveCSS('border-top-color', 'rgb(30, 58, 95)');

    // Zero legacy card-grid / pill tropes.
    await expect(modal.locator('.hw-grid, .hw-card, .hw-pill')).toHaveCount(0);
    await expect(modal).not.toContainText(/Can do|Never does/i);

    // Right wire rail (#0F172A) & CSS specificity / contrast guardrails on the 4 Immutable invariants.
    const wireRail = modal.getByTestId('hw-wire');
    await expect(wireRail).toBeVisible();
    await expect(wireRail).toHaveCSS('background-color', 'rgb(15, 23, 42)');
    const invariants = wireRail.locator('[data-testid^="invariant-"]');
    await expect(invariants).toHaveCount(4);
    for (const id of ['human-click', 'raw-result', 'ed25519', 'zero-ai-911']) {
      const inv = wireRail.getByTestId(`invariant-${id}`);
      await expect(inv).toBeVisible();
      await expect(inv).toContainText('Immutable');
      await expect(inv).toHaveAttribute('aria-expanded', 'false');
      await expect(inv).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
      await expect(inv).toHaveCSS('border-top-width', '0px');
      await expect(inv).toHaveCSS('border-radius', '0px');
      const invColor = await inv.evaluate((el) => getComputedStyle(el).color);
      expect(isLightColor(invColor), `invariant-${id} must render light text on #0F172A, got ${invColor}`).toBe(true);
    }

    const firstInv = wireRail.getByTestId('invariant-human-click');
    await firstInv.hover();
    await expect(firstInv).toHaveAttribute('aria-expanded', 'true');
    await expect(firstInv).toHaveCSS('background-color', 'rgb(23, 34, 54)');
    await expect(firstInv).toHaveCSS('border-top-width', '0px');
    await firstInv.click();
    await page.mouse.move(0, 0);
    await expect(firstInv).toHaveAttribute('aria-expanded', 'true');
    await firstInv.click();
    await page.mouse.move(0, 0);
    await expect(firstInv).toHaveAttribute('aria-expanded', 'false');

    // Left Role Directory CSS isolation (transparent flat rows, no white global button cards) + filtering & search.
    const roleList = modal.getByTestId('harness-role-list');
    await expect(roleList).toBeVisible();
    const roleButtons = roleList.locator('[data-testid^="arsenal-role-"]');
    await expect(roleButtons).toHaveCount(25);
    await expect(roleButtons.nth(0)).toHaveAttribute('aria-current', 'true');
    await expect(roleButtons.nth(0)).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await expect(roleButtons.nth(1)).toHaveAttribute('aria-current', 'false');
    await expect(roleButtons.nth(1)).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await expect(roleButtons.nth(1)).toHaveCSS('border-top-width', '0px');
    await expect(roleButtons.nth(1)).toHaveCSS('border-radius', '0px');

    const yamlPreview = modal.getByTestId('yaml-preview');
    await expect(yamlPreview).toBeVisible();
    const expectRealSha256Digest = async () => {
      const plain = await yamlPreview.locator('.hw-yaml-line').evaluateAll((els) =>
        els.map((el) => el.textContent ?? '').join('\n'),
      );
      const hex = createHash('sha256').update(plain, 'utf8').digest('hex');
      const expected = `sha256 · ${hex.slice(0, 4)}...${hex.slice(-4)}`;
      await expect(modal.getByTestId('yaml-digest')).toHaveText(expected);
      return { plain, expected };
    };

    const initial = await expectRealSha256Digest();
    expect(initial.plain).toContain('kind: built_in');
    expect(initial.plain).toMatch(/"on":\s+[a-z0-9_]+/);
    expect(initial.plain).not.toMatch(/\{\s+on:/);
    for (const forbiddenId of ['draft-orders', 'fhir-read', 'hl7-orm', 'scheduling']) {
      const box = modal.getByTestId(`tool-row-${forbiddenId}`).locator('input[type="checkbox"]');
      await expect(box).toBeDisabled();
      await expect(box).not.toBeChecked();
    }
    for (const forbiddenYaml of ['order.draft_and_instructions', 'fhir.r4.read', 'hl7v2.orm_oru', 'fhir.r4.slot']) {
      expect(initial.plain).not.toContain(forbiddenYaml);
    }

    await modal.getByTestId('harness-filter-radiologist').click();
    await expect(roleButtons).toHaveCount(6);
    const searchInput = modal.getByTestId('harness-arsenal-search');
    await searchInput.fill('adrenal');
    await expect(roleButtons).toHaveCount(1);
    await expect(roleList.getByTestId('arsenal-role-radiologist.abdominal')).toBeVisible();
    await searchInput.fill('');
    await modal.getByTestId('harness-filter-all').click();
    await expect(roleButtons).toHaveCount(25);

    const secondRole = roleButtons.nth(1);
    await secondRole.click();
    await expect(secondRole).toHaveAttribute('aria-current', 'true');
    const afterRoleSwitch = await expectRealSha256Digest();
    expect(afterRoleSwitch.plain).not.toBe(initial.plain);
    expect(afterRoleSwitch.expected).not.toBe(initial.expected);

    // Custom role harness + Section 01 Model backend + Section 02 Capabilities + Section 03 Escalation.
    const customBtn = modal.getByTestId('btn-custom-harness');
    await expect(customBtn).toContainText('Create Custom Role Harness');
    await customBtn.click();
    await expect(customBtn).toHaveAttribute('aria-pressed', 'true');
    await expect(yamlPreview).toContainText('kind: custom');

    await modal.getByTestId('field-display-name').fill('IR Nurse Coordinator');
    await modal.getByTestId('field-role-scope').fill('Coordinates "STAT" IR handoffs and pre-procedure checks.');
    await expect(modal.getByTestId('active-harness-id')).toHaveText('custom.ir_nurse_coordinator');
    await expect(yamlPreview).toContainText('id: custom.ir_nurse_coordinator');
    await expect(yamlPreview).toContainText('\\"STAT\\"');

    const localBtn = modal.getByTestId('model-seg-local-vllm');
    const foundryBtn = modal.getByTestId('model-seg-foundry');
    await expect(localBtn).toHaveAttribute('aria-pressed', 'true');
    await expect(localBtn).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await expect(foundryBtn).toHaveAttribute('aria-pressed', 'false');
    await expect(foundryBtn).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await expect(foundryBtn).toHaveCSS('border-top-width', '0px');

    await foundryBtn.click();
    await expect(foundryBtn).toHaveAttribute('aria-pressed', 'true');
    await expect(yamlPreview).toContainText('backend: foundry_commercial');

    const customModelBtn = modal.getByTestId('model-seg-custom');
    await customModelBtn.click();
    await expect(customModelBtn).toHaveAttribute('aria-pressed', 'true');
    await modal.getByTestId('field-custom-endpoint').fill('https://local-ir.hospital.internal/v1');
    await expect(yamlPreview).toContainText('backend: custom_endpoint');
    await expect(yamlPreview).toContainText('https://local-ir.hospital.internal/v1');

    const fhirRow = modal.getByTestId('tool-row-fhir-read');
    const fhirCheckbox = fhirRow.locator('input[type="checkbox"]');
    await expect(fhirCheckbox).toBeChecked();
    await fhirRow.click();
    await expect(fhirCheckbox).not.toBeChecked();
    await expect(yamlPreview).not.toContainText('fhir.r4.read');
    await fhirRow.click();
    await expect(fhirCheckbox).toBeChecked();
    await expect(yamlPreview).toContainText('fhir.r4.read');

    const customToolInput = modal.getByTestId('custom-tool-input');
    await customToolInput.fill('Contrast allergy registry');
    await modal.getByTestId('add-tool-btn').click();
    await expect(yamlPreview).toContainText('custom.contrast_allergy_registry');
    await customToolInput.fill('Tumor board feed');
    await customToolInput.press('Enter');
    await expect(yamlPreview).toContainText('custom.tumor_board_feed');

    const escMin = modal.getByTestId('esc-min-0');
    await escMin.click();
    await escMin.press('ControlOrMeta+a');
    await escMin.press('Backspace');
    await escMin.pressSequentially('45');
    await expect(escMin).toHaveValue('45');
    await modal.getByTestId('esc-to-0').selectOption('Covering Clinician');
    await expect(yamlPreview).toContainText('after_min: 45');
    await expect(yamlPreview).toContainText('to: covering_clinician');

    await expect(yamlPreview).toContainText(/wire_invariants:\s+# locked, immutable/);
    await expect(yamlPreview).not.toContainText('wire_invariants: locked');
    await expect(yamlPreview).toContainText('human_click_required');
    await expect(yamlPreview).toContainText('zero_raw_result_disclosure');
    await expect(yamlPreview).toContainText('ed25519_envelopes_sha256_audit_chain');
    await expect(yamlPreview).toContainText('zero_ai_911_rail');
    await expect(yamlPreview).toContainText('audit: { envelopes: ed25519, chain: sha256_append_only }');

    const edited = await expectRealSha256Digest();
    expect(edited.expected).not.toBe(afterRoleSwitch.expected);

    await modal.getByTestId('copy-yaml-btn').click();
    await expect(modal.getByTestId('copy-yaml-btn')).toHaveText('Copied');
    const customClipboardYaml = await page.evaluate(() => navigator.clipboard.readText());
    expect(customClipboardYaml).toBe(edited.plain);
    expect(customClipboardYaml).toMatch(/"on":\s+[a-z0-9_]+/);
    expect(customClipboardYaml).not.toMatch(/\{\s+on:/);

    // Unchecking an added custom tool must persist across switching away and returning to the role.
    const tumorBoardRow = modal.getByTestId('tool-row-x-tumor_board_feed');
    await tumorBoardRow.click();
    await expect(tumorBoardRow.locator('input[type="checkbox"]')).not.toBeChecked();
    await expect(yamlPreview).not.toContainText('custom.tumor_board_feed');

    // Switching back from Custom to built-in radiologist.* isolates custom tools and keeps forbidden tools disabled.
    const abdRadRole = roleList.getByTestId('arsenal-role-radiologist.abdominal');
    await abdRadRole.click();
    await expect(abdRadRole).toHaveAttribute('aria-current', 'true');
    await expect(customBtn).toHaveAttribute('aria-pressed', 'false');
    await expect(modal.getByTestId('tool-row-x-contrast_allergy_registry')).toHaveCount(0);
    await expect(modal.getByTestId('tool-row-x-tumor_board_feed')).toHaveCount(0);
    for (const forbiddenId of ['draft-orders', 'fhir-read', 'hl7-orm', 'scheduling']) {
      const box = modal.getByTestId(`tool-row-${forbiddenId}`).locator('input[type="checkbox"]');
      await expect(box).toBeDisabled();
      await expect(box).not.toBeChecked();
    }
    const radReturned = await expectRealSha256Digest();
    await modal.getByTestId('copy-yaml-btn').click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(radReturned.plain);
    const radClipboardYaml = await page.evaluate(() => navigator.clipboard.readText());
    expect(radClipboardYaml).toContain('kind: built_in');
    expect(radClipboardYaml).toContain('ed25519_envelopes_sha256_audit_chain');
    expect(radClipboardYaml).toMatch(/"on":\s+[a-z0-9_]+/);
    expect(radClipboardYaml).not.toMatch(/\{\s+on:/);
    for (const excluded of [
      'custom.contrast_allergy_registry',
      'custom.tumor_board_feed',
      'order.draft_and_instructions',
      'fhir.r4.read',
      'hl7v2.orm_oru',
      'fhir.r4.slot',
    ]) {
      expect(radClipboardYaml).not.toContain(excluded);
    }

    // Returning to Custom preserves unchecked custom tool state and omits it from copied YAML.
    await customBtn.click();
    await expect(modal.getByTestId('tool-row-x-tumor_board_feed').locator('input[type="checkbox"]')).not.toBeChecked();
    await expect(modal.getByTestId('tool-row-x-contrast_allergy_registry').locator('input[type="checkbox"]')).toBeChecked();
    const customReturned = await expectRealSha256Digest();
    await modal.getByTestId('copy-yaml-btn').click();
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(customReturned.plain);
    expect(customReturned.plain).toContain('custom.contrast_allergy_registry');
    expect(customReturned.plain).not.toContain('custom.tumor_board_feed');

    // Escape from inside an input closes cleanly, restores focus, and preserves StageView layout & iframes.
    await customToolInput.focus();
    await page.keyboard.press('Escape');
    await expect(modal).toHaveCount(0);
    await expect(wizardBtn).toHaveAttribute('aria-expanded', 'false');
    await expect(wizardBtn).toBeFocused();
    await expect(page.locator('.stage-grid')).toHaveAttribute('class', gridClassBefore!);
    expect(await shell.getAttribute('data-episode')).toBe(episodeBefore);
    expect(await page.locator('.stage-grid iframe').evaluateAll((els) => els.map((el) => el.getAttribute('data-hw-keep'))))
      .toEqual(Array.from({ length: iframeCount }, (_, idx) => `kept-${idx}`));

    await wizardBtn.click();
    await expect(modal).toBeVisible();
    await modal.getByTestId('harness-wizard-close').click();
    await expect(modal).toHaveCount(0);
    await expect(wizardBtn).toHaveAttribute('aria-expanded', 'false');
    await expect(wizardBtn).toBeFocused();
    expect(await shell.getAttribute('data-episode')).toBe(episodeBefore);
    expect(await page.locator('.stage-grid iframe').evaluateAll((els) => els.map((el) => el.getAttribute('data-hw-keep'))))
      .toEqual(Array.from({ length: iframeCount }, (_, idx) => `kept-${idx}`));
  } finally {
    page.off('console', onConsole);
    page.off('pageerror', onPageError);
    page.off('request', onRequest);
  }

  expect(consoleErrors).toEqual([]);
  expect(pageErrors).toEqual([]);
  expect(externalReqs).toEqual([]);
  expect(unexpectedWrites).toEqual([]);
});
