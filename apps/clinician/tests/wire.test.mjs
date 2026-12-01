import assert from "node:assert/strict";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { registerAppHooks } from "./app-hooks.mjs";

const hooks = registerAppHooks({ "./sync": import.meta.resolve("./wire-feed.mjs") });
const { Snapshot } = await import("./wire-feed.mjs");
const { AgentWire } = await import("../src/AgentWire.tsx");
const { chooseOption } = await import("../src/OptionCards.tsx");
const { laneOf, optionsOf } = await import("../src/wire.ts");
hooks.deregister();

const threadId = "synthetic-wire-thread";
const sender = (role, actor_type = "agent") => ({ role, actor_type, participant_id: `synthetic-${role}` });
const address = (role) => ({ label: `to:${role}`, fhir_refs: [] });

for (const [lane, left, right] of [
  ["rad-tech", "radiologist", "technologist"],
  ["rad-provider", "radiologist", "ordering_provider"],
  ["rad-provider", "radiologist", "covering_provider"],
  ["provider-scheduler", "ordering_provider", "scheduler"],
  ["provider-scheduler", "covering_provider", "care_navigator"],
  ["clinician-patient", "ordering_provider", "patient"],
  ["clinician-patient", "radiologist", "patient_gateway"],
]) {
  test(`${left} and ${right} use ${lane} in both directions, by address or by reply`, () => {
    for (const [from, to] of [[left, right], [right, left]]) {
      const message = { type: "question", sender: sender(from), body: { text: "Confirm?" } };
      const addressed = { ...message, body: { ...message.body, context_items: [address(to)] } };
      assert.equal(laneOf(addressed, new Map()), lane);
      const parent = { message_id: "original", sender: sender(to) };
      const reply = { ...message, in_reply_to: parent.message_id };
      assert.equal(laneOf(reply, new Map([[parent.message_id, parent]])), lane);
    }
  });
}

test("the first address outranks the reply parent; an orphan does not invent a lane", () => {
  const parent = { message_id: "parent", sender: sender("ordering_provider") };
  const parents = new Map([[parent.message_id, parent]]);
  const reply = { type: "question", sender: sender("radiologist"), in_reply_to: parent.message_id };
  const body = { text: "Confirm?", context_items: [address("technologist"), address("patient")] };
  assert.equal(laneOf({ ...reply, body }, parents), "rad-tech");
  const unaddressed = { ...reply, body: { text: "Confirm?" } };
  assert.equal(laneOf(unaddressed, parents), "rad-provider");
  assert.equal(laneOf(unaddressed, new Map()), undefined);
});

function proposal(id, to = "radiologist") {
  return {
    message_id: id,
    thread_id: threadId,
    type: "proposal",
    sender: sender("technologist"),
    body: {
      proposal_type: "coordination",
      summary: `Review ${id}`,
      context_items: [address(to)],
      details: { option_a: `Confirm ${id}`, option_b: `Review ${id} with team`, recommended: "a" },
    },
  };
}

test("choosing an OptionCard posts only the human's chosen label in the answer body", async (t) => {
  const card = proposal("timing");
  const calls = [];
  t.mock.method(globalThis, "fetch", async (path, init) => {
    calls.push({
      path, method: init.method, authorization: new Headers(init.headers).get("Authorization"),
      action: JSON.parse(init.body),
    });
    return Response.json({ message_id: "answer" });
  });
  await chooseOption({
    threadId, proposal: card, option: optionsOf(card)[1],
    answerToken: "synthetic-human", providerToken: "synthetic-provider",
  });
  assert.deepEqual(calls, [{
    path: "/v1/human/actions",
    method: "POST",
    authorization: "Bearer synthetic-human",
    action: {
      thread_id: threadId, action: "post", type: "answer",
      in_reply_to: card.message_id, visibility: { scope: "clinical_only" },
      body: { text: "Review timing with team" },
      idempotency_key: `wire-answer:${card.message_id}`,
    },
  }]);
});

function renderFeed(category, messages, mode = "reading") {
  const snapshot = {
    thread: { thread_id: threadId, category, open_gates: [] },
    messages, verified: {}, traces: new Map(), orderHashes: {},
  };
  const wire = createElement(AgentWire, { threadId, mode, token: "synthetic", display: "inline", casesRead: 3, exchanges: 4 });
  return renderToStaticMarkup(createElement(Snapshot.Provider, { value: snapshot }, wire));
}

for (const category of [2, 3]) {
  test(`Cat ${category} counts only open radiology choices and releases them Between Studies`, () => {
    const positioning = proposal("positioning");
    const scanner = proposal("scanner");
    const scheduling = proposal("scheduling", "ordering_provider");
    const events = [positioning, scheduling, scanner];
    assert.match(renderFeed(category, [positioning]), /1 radiology choice held/);

    const reading = renderFeed(category, events);
    assert.match(reading, /2 radiology choices held/);
    assert.doesNotMatch(reading, /Confirm positioning|Confirm scanner|between-studies-reveal|role="alert"/);
    assert.match(reading, /Confirm scheduling/);

    const between = renderFeed(category, events, "between");
    assert.doesNotMatch(between, /choices? held|role="alert"/);
    const [reveal, timeline] = between.split("<ol ");
    assert.match(reveal, /data-testid="between-studies-reveal"/);
    assert.match(reveal, /2 clicks needed/);
    assert.match(reveal, /Confirm positioning/);
    assert.match(reveal, /Confirm scanner/);
    assert.doesNotMatch(reveal, /Confirm scheduling/);
    assert.doesNotMatch(timeline, /Confirm positioning|Confirm scanner/);
    assert.match(timeline, /Confirm scheduling/);

    const answer = {
      type: "answer", message_id: "human-answer", sender: sender("radiologist", "human"),
      in_reply_to: positioning.message_id, body: { text: "Confirm positioning" },
    };
    assert.match(renderFeed(category, [...events, answer]), /1 radiology choice held/);
  });
}

test("Cat 1 findings and safety nets alert immediately without releasing unrelated choices", () => {
  const pending = proposal("scanner");
  const finding = {
    type: "finding", message_id: "finding", sender: sender("radiologist"),
    body: { category: 1, summary: "Critical finding" },
  };
  const safetyNet = {
    type: "safety_net", message_id: "safety", sender: sender("patient_gateway", "system"),
    body: { escalated_to_category: 1 },
  };
  for (const [event, expected] of [[finding, "Critical finding"], [safetyNet, "Safety net"]]) {
    const html = renderFeed(2, [pending, event]);
    const alert = html.match(/role="alert">([^]*?)<\/div>/)?.[1];
    assert.ok(alert?.includes(expected), `Expected immediate alert for ${event.type}`);
    assert.match(html, /1 radiology choice held/);
    assert.doesNotMatch(html, /Confirm scanner|between-studies-reveal/);
  }

  const criticalThread = renderFeed(1, [pending, finding]);
  assert.match(criticalThread, /role="alert"/);
  assert.match(criticalThread, /Confirm scanner/);
  assert.doesNotMatch(criticalThread, /choices? held|between-studies-reveal/);
});
