import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test, { beforeEach, after } from "node:test";
import { Window } from "happy-dom";
import { optionKey, OutboxQueue, tokenFingerprint } from "../src/outbox.ts";

const answer = { item_id: "pe.symptom_check", selected_option_id: "chest_pain", red_flag: true };
const accepted = () => Response.json({ ok: true, receipts: [{ message_id: "msg-1" }] }, { status: 202 });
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
    return accepted();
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

test("only an explicit checklist update starts a new key, including across reloads", async t => {
  const hash = createHash("sha256").update("synthetic").digest("hex").slice(0, 16);
  const initial = `pat:${hash}:pe.symptom_check:chest_pain`;
  assert.equal(optionKey("synthetic", answer.item_id, answer.selected_option_id), initial);
  assert.equal(optionKey("synthetic", answer.item_id, answer.selected_option_id, 0), initial);
  window.sessionStorage.setItem("patient-answers:v1:" + hash, JSON.stringify([
    { key: initial, item: answer.item_id, option: answer.selected_option_id, urgent: true, possible: false },
  ]));
  const keys = [];
  const send = async (_, init) => {
    keys.push(JSON.parse(init.body).idempotency_key);
    if (keys.length === 1) throw new TypeError("offline");
    return accepted();
  };
  const original = queue(t, send);
  original.start();
  assert.equal(original.enqueue(answer, answer.selected_option_id), initial);
  assert.deepEqual(keys, []);
  original.beginChecklistUpdate();
  const occ1 = original.checklistOccurrence;
  assert.match(occ1, /^[0-9a-f]{16}$/);
  original.stop();
  assert.equal(queue(t, send, "other").checklistOccurrence, "");
  const update = queue(t, send);
  update.start();
  const renewed = `${initial}:occ:${occ1}`;
  assert.equal(update.enqueue(answer, answer.selected_option_id), renewed);
  update.enqueue(answer, answer.selected_option_id);
  update.submitChecklist();
  await next();
  assert.deepEqual(keys, [renewed]);
  assert.equal(update.allConfirmed, false);
  update.stop();
  const recovered = queue(t, send);
  assert.equal(recovered.checklistSubmitted, true);
  recovered.start();
  recovered.retry();
  await next();
  assert.equal(recovered.allConfirmed, true);
  assert.equal(recovered.enqueue(answer, answer.selected_option_id), renewed);
  assert.deepEqual(keys, [renewed, renewed]);
  recovered.beginChecklistUpdate();
  const occ2 = recovered.checklistOccurrence;
  assert.match(occ2, /^[0-9a-f]{16}$/);
  assert.notEqual(occ2, occ1);
  assert.equal(recovered.enqueue(answer, answer.selected_option_id), `${initial}:occ:${occ2}`);

  // B1: Two independent browser sessions on the same enrollment token generate distinct Update keys.
  window.sessionStorage.clear();
  const sessionA = queue(t, async () => accepted());
  sessionA.beginChecklistUpdate();
  const keyA = sessionA.enqueue(answer, answer.selected_option_id);
  sessionA.stop();
  window.sessionStorage.clear();
  const sessionB = queue(t, async () => accepted());
  sessionB.beginChecklistUpdate();
  const keyB = sessionB.enqueue(answer, answer.selected_option_id);
  sessionB.stop();
  assert.notEqual(keyA, keyB);
  assert.match(keyA, new RegExp(`^${initial}:occ:[0-9a-f]{16}$`));
  assert.match(keyB, new RegExp(`^${initial}:occ:[0-9a-f]{16}$`));
});

test("transient failures retry on backoff even without an online event", async t => {
  const keys = [];
  let notify;
  const confirmed = new Promise(resolve => { notify = resolve; });
  const outbox = queue(t, async (_path, init) => {
    keys.push(JSON.parse(init.body).idempotency_key);
    return keys.length === 1 ? new Response(null, { status: 503 }) : accepted();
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
  const outbox = queue(t, async () => accepted());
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

test("unconfirmed 2xx responses retain the answer and retry automatically with the same key", async t => {
  const invalid = [
    new Response(null), new Response(null, { status: 202 }), new Response("{"),
    Response.json(null), Response.json([]), Response.json({ ok: false }),
    Response.json({ ok: false, receipts: [{ message_id: "msg-1" }] }),
    Response.json({ ok: true }), Response.json({ ok: true, receipts: [] }),
    Response.json({ ok: true, receipts: [{ thread_id: "thread-1" }] }),
    Response.json({ ok: true, receipts: [{ message_id: "msg-1" }, null] }),
    Response.json({ ok: true, receipts: [{ message_id: "  " }] }),
  ];
  await Promise.all(invalid.map(async (response, index) => {
    const attempts = [];
    const outbox = queue(t, async (_, init) => {
      attempts.push(init.body);
      return attempts.length === 1 ? response : accepted();
    }, "invalid-" + index);
    let notified = false;
    outbox.subscribe(() => { if (outbox.deliveryDelayed) notified = true; });
    outbox.start();
    outbox.enqueue(answer, answer.selected_option_id);
    await next();
    assert.ok(notified && outbox.deliveryDelayed);
    assert.deepEqual(outbox.history[0].body, answer);
    assert.equal(outbox.allConfirmed, false);
    await new Promise(resolve => setTimeout(resolve, 1100));
    assert.equal(attempts.length, 2);
    assert.equal(attempts[0], attempts[1]);
    assert.ok(outbox.allConfirmed && !outbox.deliveryDelayed);
  }));
});
