import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test, { beforeEach, after } from "node:test";
import { Window } from "happy-dom";
import { optionKey, OutboxQueue, tokenFingerprint } from "../src/outbox.ts";

const answer = { item_id: "pe.symptom_check", selected_option_id: "chest_pain", red_flag: true };
const next = () => new Promise(resolve => setTimeout(resolve, 0));

beforeEach(() => { globalThis.window = new Window({ url: "https://clinic.example" }); });
after(() => { delete globalThis.window; });

function queue(t, send, token = "synthetic") {
  const result = new OutboxQueue(token, send);
  t.after(() => result.stop());
  return result;
}

test("offline answers survive a reload and retry with the same key after verification", async t => {
  const attempts = [];
  const unavailable = queue(t, async (path, init) => {
    attempts.push(JSON.parse(init.body));
    throw new TypeError("offline");
  });
  unavailable.start();
  const key = unavailable.enqueue(answer, answer.selected_option_id);
  await next();
  assert.equal(unavailable.allConfirmed, false);
  unavailable.stop();
  const recovered = queue(t, async (path, init) => {
    assert.equal(path, "/p/v1/link/synthetic/answer");
    assert.equal(init.credentials, "include");
    attempts.push(JSON.parse(init.body));
    return new Response(null, { status: 202 });
  });
  assert.equal(recovered.history[0].urgent, true);
  assert.equal(recovered.history[0].key, key);
  assert.equal(attempts.length, 1);
  recovered.start();
  window.dispatchEvent(new window.Event("online"));
  await next();
  assert.equal(attempts.length, 2);
  assert.deepEqual(attempts[0], attempts[1]);
  assert.equal(recovered.allConfirmed, true);
  recovered.enqueue(answer, answer.selected_option_id);
  assert.equal(attempts.length, 2);
  const unrelated = queue(t, async () => assert.fail("wrong enrollment"), "different");
  unrelated.start();
  assert.deepEqual(unrelated.history, []);
});

test("transient failures retry on backoff even without an online event", async t => {
  const keys = [];
  let notify;
  const confirmed = new Promise(resolve => { notify = resolve; });
  const outbox = queue(t, async (_path, init) => {
    keys.push(JSON.parse(init.body).idempotency_key);
    return new Response(null, { status: keys.length === 1 ? 503 : 204 });
  });
  outbox.subscribe(() => { if (outbox.allConfirmed) notify(); });
  outbox.start();
  outbox.enqueue(answer, answer.selected_option_id);
  await confirmed;
  assert.equal(keys.length, 2);
  assert.equal(keys[0], keys[1]);
});

test("lockout suspends retries and rejected answers never acquire a receipt", async t => {
  let calls = 0;
  let status = 423;
  const outbox = queue(t, async () => { calls++; return new Response(null, { status }); });
  outbox.start();
  outbox.enqueue(answer, answer.selected_option_id);
  await next();
  assert.equal(outbox.accessStatus, 423);
  outbox.retry();
  assert.equal(calls, 1);
  outbox.stop();
  status = 422;
  outbox.start();
  await next();
  assert.equal(outbox.rejected, true);
  assert.equal(outbox.allConfirmed, false);
  outbox.retry();
  assert.equal(calls, 2);
});

test("free-text receipts remove the submitted prose from session storage and hash link tokens", async t => {
  const outbox = queue(t, async () => new Response(null, { status: 204 }));
  const text = "I have a question about my visit";
  const expectedHash = createHash("sha256").update("synthetic").digest("hex").slice(0, 16);
  assert.equal(tokenFingerprint("synthetic"), expectedHash);
  const key = optionKey("synthetic", "pe.symptom_check", "report-1");
  assert.ok(key.startsWith(`pat:${expectedHash}:`) && !key.includes("synthetic"));
  outbox.start();
  outbox.enqueue({ type: "symptom_report", item_id: "pe.symptom_check", text }, "report-1");
  await next();
  assert.ok(outbox.allConfirmed);
  assert.equal(window.sessionStorage.getItem("patient-answers:v1:synthetic"), null);
  assert.ok(!window.sessionStorage.getItem(`patient-answers:v1:${expectedHash}`).includes(text));
});
