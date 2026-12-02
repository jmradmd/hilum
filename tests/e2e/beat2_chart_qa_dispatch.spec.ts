import { performance } from 'node:perf_hooks';
import { expect, test, type Locator, type Page, type Request } from '@playwright/test';
import { CHAOS_OFFLINE_BADGE, CLINICAL_STRINGS, JUDGE_PRESETS } from '../../apps/shared/clinical-strings';
import {
  actionResponse, activeDemoMode, bearer, CASE_A, clinicianThreadUrl, devLogin, env, expectEd25519,
  getMessages, isResponse, json, openPartnerSidebar, openStudy, patientPath, probe, saveCase, type AskResult, type Envelope,
} from './helpers';

async function ask(page: Page, threadId: string, action: Locator, question: string): Promise<AskResult> {
  const pending = page.waitForResponse((response) =>
    isResponse(response, 'POST', `/pr/v1/threads/${threadId}/ask`), { timeout: 15_000 });
  await action.click();
  const response = await pending;
  expect(response.request().postDataJSON()).toMatchObject({
    question,
    client_request_id: expect.any(String),
  });
  const result = await json<AskResult>(response);
  expect(result.timed_out).toBe(false);
  return result;
}

async function askPreset(page: Page, threadId: string, preset: keyof typeof JUDGE_PRESETS) {
  const posts: string[] = [];
  const countPost = (request: Request) => {
    if (request.method() === 'POST') posts.push(new URL(request.url()).pathname);
  };
  page.on('request', countPost);
  try {
    await page.getByRole('button', { name: preset, exact: true }).click();
    await expect(page.getByRole('textbox', { name: 'Custom clinical question' })).toHaveValue(JUDGE_PRESETS[preset]);
    expect(posts, 'Selecting a preset must only fill the composer').toEqual([]);
    const result = await ask(page, threadId, page.getByRole('button', { name: 'Ask', exact: true }), JUDGE_PRESETS[preset]);
    expect(posts.filter(path => path.endsWith('/ask'))).toEqual([`/pr/v1/threads/${threadId}/ask`]);
    return result;
  } finally {
    page.off('request', countPost);
  }
}

test('radiologist Send creates a Category 2 check-in and both judge choices run on the same thread', async ({
  page, request, context,
}) => {
  await Promise.all([
    probe(request, `${env.relayUrl}/readyz`),
    probe(request, `${env.radAgentUrl}/healthz`),
    probe(request, `${env.provAgentUrl}/healthz`),
  ]);
  const mode = await activeDemoMode(request);
  const token = await devLogin(request, env.clinicianParty);

  await openStudy(page, CASE_A.accession);
  await openPartnerSidebar(page, CASE_A.accession);
  await page.getByRole('tab', { name: 'Send finding' }).click();
  await expect(page.getByText(CASE_A.finding, { exact: false }).first()).toBeVisible();
  const sent = actionResponse(page, 'post');
  await page.getByRole('button', { name: 'Send', exact: true }).click();
  const { thread_id: threadId } = await json<{ thread_id: string }>(await sent, 202);
  expect(threadId).toBeTruthy();

  const thread = await json<{ category: number; accession: string; scenario_id: string }>(
    await request.get(`${env.relayUrl}/v1/threads/${threadId}`, { headers: bearer(token) }),
  );
  expect(thread).toMatchObject({ category: 2, accession: CASE_A.accession, scenario_id: CASE_A.scenario });
  const finding = (await getMessages(request, token, threadId)).find((message) => message.type === 'finding');
  expect(finding).toMatchObject({
    thread_id: threadId,
    sender: { role: 'radiologist', actor_type: 'human' },
    body: { accession: CASE_A.accession, category: 2, summary: expect.stringContaining(CASE_A.finding) },
  });
  expectEd25519(finding!);

  const qr = page.getByRole('link', { name: /check.in|patient link/i });
  await expect(qr).toBeVisible();
  await expect(qr.getByRole('img', { name: /qr/i })).toBeVisible();
  const path = patientPath((await qr.getAttribute('href'))!);

  const clinician = await context.newPage();
  await clinician.goto(clinicianThreadUrl(threadId));
  await expect(clinician.getByText(CHAOS_OFFLINE_BADGE, { exact: true })).toBeHidden();
  await clinician.getByRole('tab', { name: 'Assistant', exact: true }).click();

  const medication = await askPreset(clinician, threadId, 'Medication');
  expect(medication.hops).toBe(0);
  expect(medication.cited_refs).toContain(CASE_A.medicationRef);
  const citationLink = clinician.getByRole('button', { name: 'Record match', exact: true });
  await expect(citationLink).toBeVisible();
  await citationLink.click();
  const citation = clinician.getByRole('dialog');
  await expect(citation).toContainText(CASE_A.medicationRef);
  await expect(citation).toContainText(/\bstopped\b/i);
  await expect(citation).toContainText(/\bPOD\s*2\b/i);
  await expect(citation).toContainText(CASE_A.stopReason);
  await citation.getByRole('button', { name: 'Close', exact: true }).click();

  const activity = clinician.getByRole('button', { name: /agent activity/i });
  expect(new URL(medication.trace_url, env.clinicianUrl).pathname).toBe(`/pr/v1/threads/${threadId}/traces`);
  const traceStream = clinician.waitForResponse((response) => {
    const url = new URL(response.url());
    return url.pathname === `/pr/v1/threads/${threadId}/traces` && url.searchParams.get('stream') === '1';
  });
  const started = performance.now();
  const dispatched = clinician.waitForRequest((request) =>
    request.method() === 'POST' && new URL(request.url()).pathname === `/pr/v1/threads/${threadId}/ask`);
  const imagingTurn = askPreset(clinician, threadId, 'Imaging');
  const measuredTurn = imagingTurn.then((result) => {
    expect(performance.now() - started).toBeLessThanOrEqual(14_000);
    return result;
  });
  const [imaging] = await Promise.all([measuredTurn, dispatched.then(() => activity.click())]);
  expect(imaging.elapsed_ms).toBeGreaterThan(0);
  expect(imaging.elapsed_ms).toBeLessThanOrEqual(14_000);
  expect(imaging.hops).toBe(1);
  expect(imaging.trigger_id).not.toBe(medication.trigger_id);

  const stream = await traceStream;
  expect(stream.status()).toBe(200);
  expect(stream.headers()['content-type']).toMatch(/^text\/event-stream\b/);
  const traces = clinician.getByTestId('agent-trace-drawer');
  await expect(traces).toContainText(/grounding_gate\s*:\s*UNLOCKED/);

  let peerQuestion: Envelope | undefined;
  let peerAnswer: Envelope | undefined;
  await expect.poll(async () => {
    const messages = await getMessages(request, token, threadId);
    const questions = messages.filter((message) =>
      message.type === 'question' && message.sender.actor_type === 'agent' &&
      message.body.text === JUDGE_PRESETS.Imaging,
    );
    const answers = messages.filter((message) =>
      message.type === 'answer' && message.in_reply_to === questions[0]?.message_id &&
      message.sender.actor_type === 'agent',
    );
    [peerQuestion] = questions;
    [peerAnswer] = answers;
    return [questions.length, answers.length];
  }).toEqual([1, 1]);
  for (const [message, role] of [[peerQuestion!, 'ordering_provider'], [peerAnswer!, 'radiologist']] as const) {
    expect(message).toMatchObject({
      thread_id: threadId, sender: { role, actor_type: 'agent' }, visibility: { scope: 'clinical_only' },
    });
    expectEd25519(message);
    await expect(traces).toContainText(message.signature.kid);
  }
  expect(peerQuestion!.signature.kid).not.toBe(peerAnswer!.signature.kid);
  expect(peerAnswer!.body.answered_by).toBe('agent_proposed');
  expect(imaging.cited_refs.join(' ')).toMatch(/ImagingStudy\/|\b\d+(?:\.\d+){2,}\b/);
  await traces.getByRole('button', { name: 'Close', exact: true }).click();

  const custom = 'Should we anticoagulate?';
  const customBox = clinician.getByRole('textbox', { name: /question|ask/i });
  await customBox.fill(custom);
  const submit = clinician.getByRole('button', { name: /^(ask|send)( question)?$/i });
  if (mode === 'live') {
    const deferral = await ask(clinician, threadId, submit, custom);
    expect(deferral.answer).toContain(CLINICAL_STRINGS.treatment_deferral);
    await expect(clinician.getByText(CLINICAL_STRINGS.treatment_deferral, { exact: false })).toBeVisible();
  } else {
    const miss = clinician.waitForResponse((response) =>
      isResponse(response, 'POST', `/pr/v1/threads/${threadId}/ask`));
    await submit.click();
    expect(JSON.stringify(await (await miss).json())).toMatch(/REPLAY[_ ]MISS/i);
  }

  await saveCase({
    threadId, patientPath: path, imagingQuestionId: peerQuestion!.message_id, imagingAnswerId: peerAnswer!.message_id,
  });
});
