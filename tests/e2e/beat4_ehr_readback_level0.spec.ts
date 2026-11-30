import { randomUUID } from 'node:crypto';
import { performance } from 'node:perf_hooks';
import { expect, test, type APIRequestContext } from '@playwright/test';
import { CLINICAL_STRINGS, ORDER_CAUTIONS, SN_EMERGENCY_NOW } from '../../apps/shared/clinical-strings';
import {
  actionResponse, bearer, CASE_A, devLogin, env, expectDaylight, getMessages, json, probe, readCase,
  SHA256, verifyPatientDob,
} from './helpers';

const level0 = `${env.clinicianUrl}/?accession=${CASE_A.accession}`;
const instructionId = 'instr.go_to_ed_now';
const instruction = CLINICAL_STRINGS.items[instructionId].instruction
  .replace('{nearest_er_name}', CASE_A.emergencyDepartment)
  .replace('{nearest_er_address}', CASE_A.emergencyAddress);
const forbiddenPremedication = /prednisone|\b13[-\s]*(?:hours?|h)\b/i;

type ApprovalAction = {
  action: 'approve';
  thread_id: string;
  gate_type: string;
  target_id: string;
  subject_hash: string;
  idempotency_key?: string;
};

type FhirOrder = {
  resourceType: 'ServiceRequest';
  id: string;
  meta: { versionId: string };
  status: string;
  intent: string;
  subject: { reference: string };
  basedOn: { reference: string }[];
  code: { coding: { system: string; code: string }[] };
  note?: { text: string }[];
};

async function readOrder(request: APIRequestContext, versionRef: string): Promise<FhirOrder> {
  const match = /^(ServiceRequest\/[\w.-]+)\/_history\/([\w.-]+)$/.exec(versionRef);
  if (!match) throw new Error('Approval returned no versioned HAPI order reference');
  const order = await json<FhirOrder>(await request.get(`${env.hapiUrl}/${match[1]}`, {
    headers: { Accept: 'application/fhir+json' },
  }));
  expect(`ServiceRequest/${order.id}`).toBe(match[1]);
  expect(order.meta.versionId).toBe(match[2]);
  return order;
}

test('dark OS keeps daylight PWAs and the crimson emergency card', async ({ page, browser }) => {
  const run = await readCase();
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.goto(level0);
  await expect(page.getByText(CASE_A.accession, { exact: false })).toBeVisible();
  await expectDaylight(page.getByTestId('page-shell'));

  const phone = await browser.newContext({
    viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true, colorScheme: 'dark',
  });
  try {
    const patient = await phone.newPage();
    await patient.goto(env.patientUrl + run.patientPath);
    await verifyPatientDob(patient, run.patientPath);
    const emergency = patient.locator('.emergency');
    await expect(emergency.getByText(SN_EMERGENCY_NOW.title, { exact: true })).toBeVisible();
    await expectDaylight(patient.getByTestId('page-shell'));
    await expect(emergency).toHaveCSS('background-color', 'rgb(139, 16, 38)');
    await expect(emergency).toHaveCSS('color', 'rgb(255, 255, 255)');
  } finally {
    await phone.close();
  }
});

test('Level 0 separately approves the ED instruction and signs a version-bound CTA order', async ({
  page, request,
}) => {
  const run = await readCase();
  const token = await devLogin(request, env.clinicianParty);
  await probe(request, `${env.hapiUrl}/metadata`);
  const messages = () => getMessages(request, token, run.threadId);
  await page.goto(level0);
  await expect(page).toHaveURL(level0);
  await expect(page.getByText('Maribel', { exact: false }).first()).toBeVisible();
  await expect(page.getByText(CASE_A.accession, { exact: false }).first()).toBeVisible();
  const caseSelect = page.getByLabel('Case');
  if (await caseSelect.count()) await caseSelect.selectOption(run.threadId);
  await page.getByRole('tab', { name: 'Action', exact: true }).click();

  const instructionCard = page.getByTestId(instructionId);
  await expect(instructionCard).toContainText(instruction);
  const instructionApproval = actionResponse(page, 'approve');
  await instructionCard.getByRole('button', { name: 'Approve instruction', exact: true }).click();
  const instructionResponse = await instructionApproval;
  expect(instructionResponse.status()).toBe(202);
  const instructionAction = instructionResponse.request().postDataJSON() as ApprovalAction;
  expect(instructionAction).toMatchObject({
    thread_id: run.threadId, gate_type: 'patient_instruction', subject_hash: expect.stringMatching(SHA256),
  });
  await expect(instructionCard.getByText('Instruction sent')).toBeVisible();
  const afterInstruction = await messages();
  expect(afterInstruction).toEqual(expect.arrayContaining([
    expect.objectContaining({
      type: 'patient_instruction',
      body: expect.objectContaining({
        item_id: instructionId, rendered_text: instruction, discloses_result: false,
        subject_hash: instructionAction.subject_hash,
      }),
    }),
  ]));
  expect(afterInstruction.filter((message) =>
    message.type === 'approval' && message.body.gate_type === 'order_draft',
  )).toHaveLength(0);

  const orderCard = page.getByTestId('cta_pe');
  await expect(orderCard).toContainText('CTA Pulmonary Arteries');
  await expect(orderCard).toContainText(ORDER_CAUTIONS.contrast_premedication);
  await expect(orderCard).not.toContainText(forbiddenPremedication);
  const signOrder = orderCard.getByRole('button', { name: 'Sign order', exact: true });
  await expect(signOrder).toBeEnabled();
  const afterDraft = await messages();
  const draft = afterDraft.find((message) => message.type === 'order_draft' && message.body.order_key === 'cta_pe');
  expect(draft?.body.fhir_draft_ref).toMatch(/^ServiceRequest\/[\w.-]+\/_history\/[\w.-]+$/);
  expect(afterDraft.filter((message) =>
    message.type === 'approval' && message.body.gate_type === 'order_draft',
  )).toHaveLength(0);

  const signed = actionResponse(page, 'approve');
  await signOrder.click();
  const signResponse = await signed;
  const receipt = await json<{ fhir_version_ref: string }>(signResponse, 202);
  const signedAction = signResponse.request().postDataJSON() as ApprovalAction;
  expect(signedAction).toMatchObject({
    thread_id: run.threadId, gate_type: 'order_draft', subject_hash: expect.stringMatching(SHA256),
  });
  expect(signedAction.target_id).not.toBe(instructionAction.target_id);
  expect(signedAction.subject_hash).not.toBe(instructionAction.subject_hash);

  const order = await readOrder(request, receipt.fhir_version_ref);
  const draftRef = draft!.body.fhir_draft_ref;
  const logicalDraftRef = draftRef.split('/_history/')[0];
  expect(order).toMatchObject({
    resourceType: 'ServiceRequest', status: 'active', intent: 'order', subject: { reference: CASE_A.patientRef },
    code: { coding: expect.arrayContaining([{ system: 'http://loinc.org', code: '79077-4' }]) },
  });
  expect(order.basedOn?.some(({ reference }) => reference === draftRef || reference === logicalDraftRef)).toBe(true);
  const notes = order.note?.map(({ text }) => text).join(' ');
  expect(notes).toContain(ORDER_CAUTIONS.contrast_premedication);
  expect(notes).not.toMatch(forbiddenPremedication);

  const approve = (data: ApprovalAction) => request.post(`${env.relayUrl}/v1/human/actions`, {
    headers: bearer(token), data,
  });
  const repeated = await json<{ fhir_version_ref: string }>(await approve(signedAction), 202);
  expect(repeated.fhir_version_ref).toBe(receipt.fhir_version_ref);
  const reread = await readOrder(request, repeated.fhir_version_ref);
  expect(reread).toEqual(order);

  const changedHash = (signedAction.subject_hash.startsWith('0') ? '1' : '0') + signedAction.subject_hash.slice(1);
  const stale = await approve({
    ...signedAction,
    subject_hash: changedHash,
    ...(signedAction.idempotency_key ? { idempotency_key: `e2e:${randomUUID()}` } : {}),
  });
  expect(JSON.stringify(await json<unknown>(stale, 409))).toMatch(/"SUBJECT_CHANGED"/);
  expect(await readOrder(request, receipt.fhir_version_ref)).toEqual(order);
});

test('Adapters Gateway exposes fast health probes and 2-row CDS Hooks (<2s, <=140-char summaries)', async ({
  request,
}) => {
  for (const healthPath of ['/health', '/healthz']) {
    const start = performance.now();
    const body = await json<{ ok: boolean }>(await request.get(`${env.adaptersUrl}${healthPath}`));
    expect(body.ok).toBe(true);
    expect(performance.now() - start).toBeLessThan(100);
  }

  const discovery = await json<{ services: { id: string; hook: string }[] }>(
    await request.get(`${env.adaptersUrl}/cds-services`),
  );
  const byId = Object.fromEntries(discovery.services.map((svc) => [svc.id, svc]));
  expect(byId['hilum-patient-view']?.hook).toBe('patient-view');
  expect(byId['hilum-order-sign']?.hook).toBe('order-sign');

  const pvStart = performance.now();
  const pv = await json<{ cards: { summary: string }[] }>(
    await request.post(`${env.adaptersUrl}/cds-services/hilum-patient-view`, {
      data: { hook: 'patient-view', hookInstance: randomUUID(), context: { patientId: 'syn-patient-casea' } },
    }),
  );
  expect(performance.now() - pvStart).toBeLessThan(2_000);
  expect(pv.cards.length).toBeGreaterThanOrEqual(1);
  for (const card of pv.cards) expect(card.summary.length).toBeLessThanOrEqual(140);

  const osStart = performance.now();
  const orderSign = await json<{ cards: { summary: string }[] }>(
    await request.post(`${env.adaptersUrl}/cds-services/hilum-order-sign`, {
      data: {
        hook: 'order-sign',
        hookInstance: randomUUID(),
        context: {
          patientId: 'syn-patient-casea',
          draftOrders: {
            resourceType: 'Bundle',
            type: 'collection',
            entry: [{
              resource: {
                resourceType: 'ServiceRequest',
                status: 'draft',
                intent: 'proposal',
                code: { coding: [{ system: 'http://loinc.org', code: '79077-4', display: 'CTA Pulmonary Arteries' }] },
                subject: { reference: CASE_A.patientRef },
              },
            }],
          },
        },
      },
    }),
  );
  expect(performance.now() - osStart).toBeLessThan(2_000);
  expect(orderSign.cards.length).toBeGreaterThanOrEqual(1);
  for (const card of orderSign.cards) expect(card.summary.length).toBeLessThanOrEqual(140);
});
