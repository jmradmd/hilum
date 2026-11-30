import { expect, test } from '@playwright/test';
import {
  activeDemoMode, bearer, devLogin, env, expectEd25519, getMessages, json, readCase, SHA256,
} from './helpers';

type AuditVerification = {
  ok: boolean;
  length: number;
  head_hash: string;
  first_broken_index: number | null;
};

test('the audit chain verifies the same signed pair produced by the Imaging preset', async ({ request }) => {
  const run = await readCase();
  const token = await devLogin(request, env.clinicianParty);
  const headers = bearer(token);
  const messages = await getMessages(request, token, run.threadId);
  const question = messages.find((message) => message.message_id === run.imagingQuestionId);
  const answer = messages.find((message) => message.message_id === run.imagingAnswerId);
  expect(question).toMatchObject({ type: 'question', sender: { actor_type: 'agent', role: 'ordering_provider' } });
  expect(answer).toMatchObject({
    type: 'answer', in_reply_to: question!.message_id, sender: { actor_type: 'agent', role: 'radiologist' },
  });
  for (const message of [question!, answer!]) {
    expectEd25519(message);
    expect(message.idempotency_key).toMatch(/^tr:[a-f0-9]{32}:[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{2}$/);
  }
  expect(answer!.idempotency_key.split(':')[2]).toBe(question!.message_id.slice(0, 16));
  expect(question!.signature.kid).not.toBe(answer!.signature.kid);

  for (const params of [undefined, { thread_id: run.threadId }]) {
    const audit = await json<AuditVerification>(await request.get(`${env.relayUrl}/v1/audit/verify`, {
      headers, params,
    }));
    expect(audit).toMatchObject({ ok: true, head_hash: expect.stringMatching(SHA256), first_broken_index: null });
    expect(Number.isInteger(audit.length)).toBe(true);
    expect(audit.length).toBeGreaterThan(0);
  }
});

test('the demo profile hides the test clock and denies audit export to anonymous callers', async ({
  request, playwright,
}) => {
  const { threadId } = await readCase();
  await activeDemoMode(request);
  const token = await devLogin(request, env.clinicianParty);
  const clock = await request.post(`${env.relayUrl}/v1/test/advance-clock`, {
    headers: bearer(token), data: { thread_id: threadId, seconds: 1 },
  });
  expect(clock.status()).toBe(404);

  const anonymous = await playwright.request.newContext();
  try {
    const denied = await anonymous.get(`${env.relayUrl}/v1/audit/export`, {
      params: { thread_id: threadId, format: 'fhir' },
    });
    expect([401, 403]).toContain(denied.status());
  } finally {
    await anonymous.dispose();
  }
});
