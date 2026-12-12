import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { Window } from "happy-dom";
import { CLINICAL_STRINGS, formatClinicalString, COMPANION_BANNERS, EMS_SUMMARY_CARD, PE_SYMPTOM_CHECK, REGULATORY_NOTICE, REPLAY_BADGE, SN_EMERGENCY_NOW, SYNTHETIC_BADGE } from "../../shared/clinical-strings.ts";
import { CASE_A_FACTS } from "../src/emsCard.ts";
import { optionKey } from "../src/outbox.ts";

const html = readFileSync("dist/index.html", "utf8");
const bundle = readFileSync("dist" + html.match(/src="(\/assets\/[^"]+\.js)"/)[1], "utf8");
const css = readFileSync("dist" + html.match(/href="(\/assets\/[^"]+\.css)"/)[1], "utf8");
const instructionCard = '[data-testid="care-team-instruction-card"]';
const edBody = { item_id: "instr.go_to_ed_now", discloses_result: false, slots: {
  nearest_er_name: "Lakeside Memorial Emergency Department", nearest_er_address: "100 Synthetic Medical Plaza, Chicago, IL 60699",
} };
const edPost = { type: "patient_instruction", sender: { actor_type: "human", role: "ordering_provider" },
  visibility: { scope: "all_participants" }, body: edBody };
const edText = formatClinicalString(CLINICAL_STRINGS.items[edBody.item_id].instruction, edBody.slots);
const next = () => new Promise(resolve => setTimeout(resolve, 5));
async function until(predicate) {
  const start = performance.now();
  while (!predicate()) {
    if (performance.now() - start > 1500) assert.fail("Timed out waiting for " + predicate);
    await next();
  }
}

function handset(t, { route = "/l/synthetic", profile = "demo", dial = "1", handler, initial = {} } = {}) {
  const window = new Window({ url: "https://clinic.example" + route, width: 390, height: 844,
    settings: { enableJavaScriptEvaluation: true, suppressInsecureJavaScriptEnvironmentWarning: true, disableCSSFileLoading: true, disableJavaScriptFileLoading: true } });
  t.after(() => window.happyDOM.abort());
  const doc = window.document;
  doc.body.innerHTML = '<div id="root"></div>';
  const style = doc.createElement("style");
  style.textContent = css;
  doc.head.appendChild(style);
  window.__OPENPACS_PATIENT_CONFIG__ = { APP_PROFILE: profile ?? undefined, DEMO_SAFE_DIAL: dial };
  const calls = [];
  window.fetch = async (path, init = {}) => {
    assert.equal(init.credentials, "include");
    const body = init.body && JSON.parse(init.body);
    calls.push({ path, body, init });
    const result = await handler?.(path, body, doc, init);
    if (result instanceof Response) return result;
    if (path.endsWith("/answer") && (!result || result.json?.verified !== undefined)) {
      return Response.json({ ok: true, receipts: [{ message_id: "msg-" + calls.length }] }, { status: 202 });
    }
    return Response.json(result?.json ?? initial, { status: result?.status ?? 200 });
  };
  window.eval(bundle);
  const text = () => doc.body.textContent;
  const $ = selector => doc.querySelector(selector);
  const button = label => [...doc.querySelectorAll("button")].find(b => b.textContent === label);
  async function input(selector, value) {
    const el = $(selector);
    // Use the native setter as a user edit, before React's input event.
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), "value").set.call(el, value);
    el.dispatchEvent(new window.Event(el.tagName === "TEXTAREA" ? "input" : "change", { bubbles: true }));
    await next();
  }
  return { window, doc, calls, $, button, text, input };
}

test("verified handset latches an emergency before either answer returns", async t => {
  const deliveries = [];
  const phone = handset(t, { initial: { verified: true, ems_facts: CASE_A_FACTS, demo_mode: "replay", chaos_offline: true },
    handler: async (path, body, doc) => {
      if (!path.endsWith("/answer")) return;
      assert.ok(doc.querySelector(".emergency"));
      assert.ok(doc.body.textContent.includes(COMPANION_BANNERS.paused_emergency));
      await new Promise(resolve => deliveries.push(resolve));
    } });
  await until(() => phone.doc.querySelectorAll("[type=checkbox]").length === 6);
  assert.ok(phone.$(".badge.replay"));
  assert.ok(phone.text().includes(COMPANION_BANNERS.offline));
  assert.ok(!phone.$(".emergency") && !phone.$("#question"));
  const [first, second] = phone.doc.querySelectorAll("[type=checkbox]");
  let tapAt, insertedAt;
  const append = phone.window.Element.prototype.append;
  phone.window.Element.prototype.append = function (...nodes) {
    const result = append.apply(this, nodes);
    if (insertedAt === undefined && nodes.some(node => node.className === "emergency" && node.isConnected)) {
      insertedAt = performance.now();
    }
    return result;
  };
  phone.doc.addEventListener("click", () => { tapAt = performance.now(); }, { capture: true, once: true });
  first.click();
  phone.window.Element.prototype.append = append;
  const insertion = insertedAt - tapAt;
  t.diagnostic("Simulated DOM event capture to connected emergency card: " + insertion.toFixed(2) + " ms");
  assert.ok(insertion >= 0 && insertion < 2, "Card insertion took " + insertion + " ms");
  assert.ok(phone.$(".emergency"));
  second.click();
  await until(() => deliveries.length === 2);
  assert.ok(phone.text().includes(SN_EMERGENCY_NOW.status_sending));
  assert.equal(phone.$('[href^="tel:"]'), null);
  assert.equal(phone.$('[data-testid="safe-dial-notice"]'), null);
  phone.button(SN_EMERGENCY_NOW.button_label).click();
  phone.button(EMS_SUMMARY_CARD.button_label).click();
  await until(() => phone.$('[data-testid="safe-dial-notice"]') && phone.$('[data-testid="ems-summary-card"]'));
  assert.ok(phone.text().includes("Simulated call to 911 placed (stage demonstration mode)."));
  assert.ok(phone.text().includes("Reporting chest pain, difficulty breathing"));
  assert.ok(!phone.text().includes(EMS_SUMMARY_CARD.field_templates.care_team_alert_receipt));
  deliveries[1]();
  await next();
  assert.ok(phone.text().includes(SN_EMERGENCY_NOW.status_sending));
  deliveries[0]();
  await until(() => phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  assert.ok(phone.text().includes(EMS_SUMMARY_CARD.field_templates.care_team_alert_receipt));
  phone.button("Send response").click();
  await until(() => phone.$('[data-testid="symptom-checklist-summary"]'));
  assert.equal(phone.doc.querySelectorAll("[type=checkbox]").length, 0);
  assert.ok(phone.$('[data-testid="symptom-checklist-summary"]').textContent.includes("Chest pain, Difficulty breathing"));
  phone.window.dispatchEvent(new phone.window.Event("online"));
  await next();
  const answers = phone.calls.filter(c => c.path.endsWith("/answer"));
  assert.deepEqual(answers.map(c => c.body.idempotency_key), [
    optionKey("synthetic", "pe.symptom_check", "chest_pain"),
    optionKey("synthetic", "pe.symptom_check", "difficulty_breathing")
  ]);
  assert.ok(answers.every(c => !c.body.idempotency_key.includes("synthetic")));
  assert.ok(answers.every(c => c.body.red_flag));
});

test("Update reports recurrent chest pain once and waits for its own receipt", async t => {
  const answers = [];
  let release;
  const initial = { verified: true, care_team_alerted: true, ems_facts: { ...CASE_A_FACTS, care_team_alerted: true } };
  const phone = handset(t, { initial, handler: async (path, body) => {
    if (!path.endsWith("/answer")) return;
    answers.push(body);
    if (answers.length === 3) return { json: { ok: true, receipts: [] }, status: 202 };
    if (answers.length === 4) await new Promise(resolve => { release = resolve; });
  } });
  const boxes = () => [...phone.doc.querySelectorAll("[type=checkbox]")];
  await until(() => boxes().length === 6);
  boxes()[0].click();
  boxes()[1].click();
  await until(() => phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  phone.button("Send response").click();
  await until(() => phone.button("Update"));
  phone.button("Update").click();
  await until(() => boxes().length === 6);
  assert.ok(boxes().every(box => !box.checked));
  assert.equal(phone.button("Send response").disabled, true);
  boxes()[0].click();
  await until(() => phone.text().includes("Waiting for a connection."));
  assert.ok(phone.text().includes(SN_EMERGENCY_NOW.status_sending));
  phone.button(EMS_SUMMARY_CARD.button_label).click();
  await until(() => phone.$('[data-testid="ems-summary-card"]'));
  assert.ok(!phone.text().includes(EMS_SUMMARY_CARD.field_templates.care_team_alert_receipt));
  boxes()[0].click();
  await next();
  boxes()[0].click();
  await next();
  phone.button("Send response").click();
  await until(() => release && phone.button("Update"));
  assert.ok(phone.text().includes(SN_EMERGENCY_NOW.status_sending));
  assert.ok(!phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  release();
  await until(() => phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  assert.ok(phone.text().includes(EMS_SUMMARY_CARD.field_templates.care_team_alert_receipt));
  const key = optionKey("synthetic", "pe.symptom_check", "chest_pain");
  const renewedKey = answers[2]?.idempotency_key;
  assert.match(renewedKey, new RegExp(`^${key}:occ:[0-9a-f]{16}$`));
  assert.deepEqual(answers.map(a => a.idempotency_key), [
    key, optionKey("synthetic", "pe.symptom_check", "difficulty_breathing"), renewedKey, renewedKey,
  ]);
  assert.deepEqual(answers[2], { ...answers[0], idempotency_key: renewedKey });
  assert.deepEqual(answers[3], answers[2]);
});

test("DOB is required before the checklist and lockout guards both clinic and emergency numbers", async t => {
  const phone = handset(t, { route: "/?token=code", handler: path =>
    path.endsWith("/verify-dob") ? { status: 423 } : { json: { verified: false } } });
  await until(() => phone.$("#dob-input"));
  assert.equal(phone.$("[type=checkbox]"), null);
  await phone.input("#dob-input", "1958-03-14");
  phone.button("Continue").click();
  await until(() => phone.text().includes(CLINICAL_STRINGS.items["notice.handoff_human"].text));
  assert.equal(phone.$('[href^="tel:"]'), null);
  phone.button("555-0100").click();
  await until(() => phone.text().includes("Simulated call to 555-0100 placed (stage demonstration mode)."));
  assert.deepEqual(phone.calls.at(-1).body, { dob: "1958-03-14" });
  assert.ok(phone.calls.every(c => c.path.startsWith("/p/v1/link/code")));
});

test("an urgent logistics question takes the symptom report path before any companion call", async t => {
  let receipt;
  const phone = handset(t, { initial: { verified: true }, handler: async (path, body, doc) => {
    if (body?.type === "symptom_report") {
      assert.ok(doc.body.textContent.includes(CLINICAL_STRINGS.items["pe.symptom_confirm"].prompt));
      assert.equal(doc.querySelector("#question"), null);
      await new Promise(resolve => { receipt = resolve; });
    }
  } });
  await until(() => phone.$("#question"));
  await phone.input("#question", "I feel faint");
  phone.button("Ask a question").click();
  await until(() => receipt);
  assert.equal(phone.$("#confirm-prompt").tabIndex, -1);
  await until(() => phone.doc.activeElement === phone.$("#confirm-prompt"));
  assert.ok(!phone.calls.some(c => c.path.endsWith("/companion")));
  const yes = CLINICAL_STRINGS.items["pe.symptom_confirm"].options[0];
  phone.button(yes.label).click();
  assert.ok(phone.$(".emergency"));
  assert.equal(phone.$("#urgent-title").tabIndex, -1);
  await until(() => phone.doc.activeElement === phone.$("#urgent-title"));
  assert.equal(phone.$('[data-testid="safe-dial-notice"]'), null);
  assert.equal(phone.calls.filter(c => c.body?.selected_option_id === "yes").length, 1);
  receipt();
  await until(() => phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  assert.deepEqual(phone.calls.filter(c => c.body).map(c => c.body.type ?? c.body.selected_option_id), ["symptom_report", "yes"]);
});

for (const id of ["report", "question"]) {
  test(`#${id}: plain Enter submits through the safety screen; modified and IME Enter do not`, async t => {
    const phone = handset(t, { initial: { verified: true } });
    await until(() => phone.$("#question"));
    if (id === "report") {
      phone.$(".explain").click();
      await until(() => phone.$("#report"));
    }
    const selector = "#" + id;
    const enter = (options = {}) => phone.$(selector).dispatchEvent(new phone.window.KeyboardEvent("keydown", {
      key: "Enter", cancelable: true, bubbles: true, ...options,
    }));
    await phone.input(selector, "   ");
    assert.equal(enter(), false);
    await phone.input(selector, "I am having new shortness of breath");
    for (const options of [{ shiftKey: true }, { altKey: true }, { ctrlKey: true }, { metaKey: true }, { isComposing: true }, { keyCode: 229 }]) {
      assert.equal(enter(options), true, "Leave the browser's edit/composition action intact");
    }
    assert.equal(phone.calls.filter(c => c.body).length, 0);
    assert.equal(enter(), false);
    assert.ok(phone.$("#confirm-prompt"));
    assert.equal(phone.$("#question"), null);
    assert.deepEqual(phone.calls.filter(c => c.body).map(c => [c.body.type, c.body.matched_terms]),
      [["symptom_report", ["shortness of breath"]]]);
    phone.button(CLINICAL_STRINGS.items["pe.symptom_confirm"].options[0].label).click();
    phone.button(EMS_SUMMARY_CARD.button_label).click();
    await until(() => phone.$('[data-testid="ems-summary-card"]'));
    assert.ok(phone.text().includes("Reporting shortness of breath"));
  });
}

test("negative confirmation preserves the report and circuit while displaying the signed response", async t => {
  const phone = handset(t, { initial: { verified: true } });
  await until(() => phone.$(".explain"));
  phone.$(".explain").click();
  await until(() => phone.$("#report"));
  await phone.input("#report", "My chest hurts");
  phone.button("Send to care team").click();
  await until(() => phone.button("No"));
  phone.button("No").click();
  await until(() => phone.text().includes(CLINICAL_STRINGS.items["pe.symptom_confirm"].after_text.no));
  assert.equal(phone.$(".emergency"), null);
  assert.equal(phone.$("#question"), null);
  assert.ok(!phone.text().includes(COMPANION_BANNERS.paused_emergency));
  assert.equal(phone.$('[data-testid="companion-status"]').textContent,
    "Assistant paused while your care team reviews your response.");
  const [report, reply] = phone.calls.filter(c => c.body).map(c => c.body);
  assert.equal(report.possible_red_flag, true);
  assert.equal(report.text, "My chest hurts");
  assert.deepEqual(report.matched_terms, ["chest hurts"]);
  assert.equal(reply.selected_option_id, "no");
});

test("ordinary answers and logistics questions complete through the DOB flow", async t => {
  let verified = false;
  const phone = handset(t, { dial: "0", handler: (path, body) => {
    if (path.endsWith("verify-dob")) verified = body.dob === "1958-03-14";
    if (path.endsWith("companion")) return { json: { answer: "Use the main entrance.", discloses_result: false } };
    return { json: { verified, notice: "status.scan_complete" } };
  } });
  await until(() => phone.$("#dob-input"));
  phone.$(".font-toggle").click();
  assert.ok(phone.doc.documentElement.classList.contains("large-print"));
  await phone.input("#dob-input", "1958-03-14");
  phone.button("Continue").click();
  await until(() => phone.$("#question"));
  assert.equal(phone.$("a.inline-phone").getAttribute("href"), "tel:555-0100");
  await phone.input("#question", "Where is the entrance?");
  phone.button("Ask a question").click();
  await until(() => phone.text().includes("Use the main entrance."));
  phone.doc.querySelectorAll("[type=checkbox]")[5].click();
  await next();
  phone.button("Send response").click();
  await until(() => phone.text().includes(PE_SYMPTOM_CHECK.after_text.none));
  assert.equal(phone.$(".emergency"), null);
});

test("a returning patient sees approved instructions and an existing emergency only after verification", async t => {
  const messages = [
    { type: "symptom_report", sender: { role: "patient" }, body: { possible_red_flag: true, text: "I am having new chest pain" } },
    { type: "answer", sender: { role: "patient" }, body: { item_id: "pe.symptom_confirm", selected_option_id: "yes" } },
    { type: "safety_net", visibility: { scope: "all_participants" }, body: { item_id: "sn.emergency_now" } },
    { type: "answer", body: { item_id: "pe.symptom_check", selected_option_id: "difficulty_breathing" } },
    edPost,
    { type: "status", visibility: { scope: "clinical_only" }, body: { code: "exam_completed" } }
  ];
  let verified = false;
  const phone = handset(t, { route: "/l/synthetic?case=a", profile: "prod", dial: "0", handler: (path, body) => {
    if (path.endsWith("/verify-dob")) verified = body.dob === "1958-03-14";
    return { json: { verified, messages, care_team_alerted: true } };
  } });
  await until(() => phone.$("#dob-input"));
  assert.equal(phone.$(".emergency"), null);
  assert.equal(phone.$(instructionCard), null);
  assert.ok(!phone.text().includes(edBody.slots.nearest_er_address));
  await phone.input("#dob-input", "1958-03-14");
  phone.button("Continue").click();
  await until(() => phone.$(".emergency"));
  assert.equal(phone.$(".dial").getAttribute("href"), "tel:911");
  const card = phone.$(instructionCard);
  assert.equal(phone.$(".emergency").parentElement.nextElementSibling, card);
  assert.equal(card.querySelector("h2").textContent, "Message from Your Care Team");
  assert.equal(card.querySelector("p").textContent, edText);
  assert.equal(phone.text().split(edText).length, 2);
  assert.ok(!phone.text().includes(CLINICAL_STRINGS.items["status.scan_complete"].text));
  phone.button(EMS_SUMMARY_CARD.button_label).click();
  await until(() => phone.$('[data-testid="ems-summary-card"]'));
  assert.ok(phone.text().includes("Reporting difficulty breathing"));
  assert.ok(phone.text().includes("Reporting difficulty breathing, chest pain"));
  assert.ok(!phone.text().includes("68F"));
});

test("acknowledgment and approval alone never deliver an instruction; both views follow the posted history", async t => {
  const draftBody = { ...edBody, slots: { ...edBody.slots, nearest_er_name: "Unreleased destination" } };
  const hidden = { scope: "clinical_only" };
  const draft = { type: "approval_request", visibility: hidden, body: draftBody };
  const messages = [
    draft, { ...draft, visibility: edPost.visibility },
    { ...edPost, visibility: hidden, body: draftBody },
    { ...edPost, visibility: undefined, body: draftBody },
    { ...edPost, audience: "clinical_only", body: draftBody },
    { ...edPost, sender: undefined, body: draftBody },
    { ...edPost, sender: { actor_type: "agent", role: "ordering_provider" }, body: draftBody },
    { ...edPost, body: { ...draftBody, approved: false } },
    { ...edPost, visibility: { scope: "all_participants", roles: ["ordering_provider"] }, body: draftBody },
    { type: "status", visibility: hidden, body: { code: "acknowledged" } },
    { type: "status", visibility: edPost.visibility, body: { code: "acknowledged", ...draftBody } },
  ];
  let verified = true;
  const view = () => ({ verified, active_items: { "pe.symptom_check": PE_SYMPTOM_CHECK }, messages,
    patient_instruction: draftBody, instructions: [draftBody, { ...edPost, body: draftBody }] });
  const phone = handset(t, { route: "/", handler: path => ({ json: path.endsWith("/active-checkin")
    ? { ...view(), token: "enrolled" } : view() }) });
  const card = () => phone.$(instructionCard);
  const badge = label => [...phone.doc.querySelectorAll(".portal-tile")]
    .find(tile => tile.querySelector(".tile-label").textContent === label)?.querySelector(".tile-badge")?.textContent;
  const refresh = () => phone.window.dispatchEvent(new phone.window.Event("online"));
  await until(() => phone.$(".tile-grid"));
  assert.equal(phone.calls.length, 0);
  assert.equal(card(), null);
  assert.equal(badge("Messages"), undefined);
  assert.equal(badge("Care Check-In"), undefined);
  phone.button("Start Urgent Symptom Check").click();
  await until(() => phone.$("#question"));
  assert.equal(card(), null);
  assert.ok(!phone.text().includes("Unreleased destination"));

  phone.button("Back").click();
  await until(() => badge("Care Check-In") === "1");
  assert.equal(badge("Messages"), undefined);
  assert.equal(card(), null);
  messages.push({ type: "approval", visibility: hidden, body: { decision: "approved", gate_type: "patient_instruction" } },
    { type: "answer", sender: { role: "patient" }, visibility: edPost.visibility,
      body: { item_id: "pe.symptom_check", selected_option_id: "none" } });
  refresh();
  await until(() => badge("Care Check-In") === undefined);
  assert.equal(badge("Messages"), undefined);
  assert.equal(card(), null);

  messages.push(edPost);
  refresh();
  await until(card);
  assert.equal(card().querySelector("h2").textContent, "Message from Your Care Team");
  assert.equal(card().querySelector("p").textContent, edText);
  assert.equal(card().previousElementSibling, phone.$(".greeting"));
  assert.equal(badge("Messages"), "1");
  assert.equal(badge("Care Check-In"), undefined);
  assert.ok(!phone.text().includes("Unreleased destination"));
  // A second independent post counts even when it repeats the same library instruction.
  messages.push({ ...edPost, message_id: "second" });
  refresh();
  await until(() => badge("Messages") === "2");
  phone.button("Start Urgent Symptom Check").click();
  await until(() => phone.$("#question"));
  assert.equal(phone.$(".subhead").nextElementSibling.nextElementSibling, card());
  assert.equal(card().querySelectorAll("p").length, 2);
  assert.ok(!phone.text().includes("Unreleased destination"));
  assert.ok(!phone.text().includes("Coordination Feed"));
  assert.equal(phone.$('a[href]:not([href^="tel:"])'), null);
  assert.ok(phone.calls.every(c => c.path === "/p/v1/demo/active-checkin" || c.path === "/p/v1/link/enrolled"));
  phone.button("Back").click();
  await until(card);
  verified = false;
  refresh();
  await until(() => !card());
  assert.equal(badge("Messages"), undefined);
  assert.equal(badge("Care Check-In"), undefined);
  assert.ok(!phone.text().includes(edText));
});

test("server-restored pe.symptom_confirm survives reload and pauses the companion", async t => {
  const messages = [
    { message_id: "m-rpt-1", type: "symptom_report", visibility: { scope: "all_participants" },
      body: { item_id: "pe.symptom_check", text: "My chest feels tight", possible_red_flag: true } }
  ];
  const phone = handset(t, { initial: { verified: true, messages, active_items: { "pe.symptom_confirm": { prompt: "confirm" } } } });
  await until(() => phone.$("#confirm-prompt"));
  assert.equal(phone.$("#question"), null);
  assert.ok(phone.text().includes(COMPANION_BANNERS.paused_emergency));
  phone.button("No").click();
  await until(() => phone.text().includes(CLINICAL_STRINGS.items["pe.symptom_confirm"].after_text.no));
  const confirmCalls = phone.calls.filter(c => c.body?.item_id === "pe.symptom_confirm");
  assert.equal(confirmCalls.length, 1);
  assert.equal(confirmCalls[0].body.selected_option_id, "no");
});

test("companion drawer mutes on server circuit_breaker_open or chaos_offline", async t => {
  const paused = handset(t, { initial: { verified: true }, handler: path =>
    path.endsWith("/companion") ? { json: { circuit_breaker_open: true, discloses_result: false } } : undefined });
  await until(() => paused.$("#question"));
  await paused.input("#question", "Where do I park?");
  paused.button("Ask a question").click();
  await until(() => paused.text().includes(COMPANION_BANNERS.paused_emergency));
  assert.equal(paused.$("#question"), null);

  const offline = handset(t, { initial: { verified: true }, handler: path =>
    path.endsWith("/companion") ? { status: 503, json: { chaos_offline: true } } : undefined });
  await until(() => offline.$("#question"));
  await offline.input("#question", "What should I bring?");
  offline.button("Ask a question").click();
  await until(() => offline.text().includes(COMPANION_BANNERS.offline));
  assert.equal(offline.$("#question"), null);

  const serverOfflineWithBreaker = handset(t, { initial: {
    verified: true, chaos_offline: true, circuit_breaker_open: true, companion_banner: COMPANION_BANNERS.offline,
  } });
  await until(() => serverOfflineWithBreaker.text().includes(COMPANION_BANNERS.offline));
  assert.ok(!serverOfflineWithBreaker.text().includes(COMPANION_BANNERS.paused_emergency));
  assert.equal(serverOfflineWithBreaker.$("#question"), null);

  const midSessionChaosWithBreaker = handset(t, { initial: { verified: true }, handler: path =>
    path.endsWith("/companion") ? {
      json: { circuit_breaker_open: true, chaos_offline: true, companion_banner: COMPANION_BANNERS.offline, discloses_result: false },
    } : undefined });
  await until(() => midSessionChaosWithBreaker.$("#question"));
  await midSessionChaosWithBreaker.input("#question", "Where is the clinic entrance?");
  midSessionChaosWithBreaker.button("Ask a question").click();
  await until(() => midSessionChaosWithBreaker.text().includes(COMPANION_BANNERS.offline));
  assert.ok(!midSessionChaosWithBreaker.text().includes(COMPANION_BANNERS.paused_emergency));
  assert.equal(midSessionChaosWithBreaker.$("#question"), null);
});

test("bare home route places urgent banner above 2x3 tiles, opens symptom check in 1 tap, and reveals manual code link on demand", async t => {
  const phone = handset(t, { route: "/", handler: (path, _body, _doc, init) => {
    if (path === "/p/v1/demo/active-checkin" && init.method === "POST") {
      return { json: { ok: true, token: "demo-active", verified: true, authenticated: true,
        discloses_result: false, ems_facts: CASE_A_FACTS, messages: [] } };
    }
  } });
  await until(() => phone.$(".tile-grid"));
  assert.equal(phone.doc.querySelectorAll(".portal-tile").length, 6);
  assert.equal(phone.doc.querySelectorAll(".tile-badge").length, 0);
  const bodyText = phone.text();
  assert.ok(bodyText.includes("Patient Care Portal"));
  const mark = phone.$(".bar-lead .brand-mark");
  assert.equal(mark?.getAttribute("width"), "24");
  assert.equal(mark?.getAttribute("height"), "24");
  assert.equal(mark?.querySelector("path")?.getAttribute("fill"), "#FFFFFF");
  assert.ok(bodyText.includes("Hi, Maribel"));
  assert.ok(bodyText.includes("Urgent: tell us how you feel right now."));
  assert.ok(!bodyText.includes("Urgent care team message"));
  assert.ok(bodyText.includes("Your Updates"));
  assert.ok(bodyText.includes("Imaging results in review"));
  assert.ok(!bodyText.includes("Powered by Hilum"));
  assert.equal(phone.$(".hilum-pill"), null);
  assert.equal(phone.$(".hilum-chip"), null);

  const urgentBanner = phone.$(".urgent-alert");
  const tileGrid = phone.$(".tile-grid");
  assert.ok(urgentBanner && tileGrid);
  assert.ok(urgentBanner.compareDocumentPosition(tileGrid) & 4, "Urgent alert must appear above tile-grid");

  // Manual code entry stays tucked behind the subtle bottom disclosure link by default.
  assert.equal(phone.$("#check-code"), null);
  const codeLink = phone.button("Have a code?");
  assert.ok(codeLink);
  codeLink.click();
  await until(() => phone.$("#check-code"));

  // Clicking Start Urgent Symptom Check calls /p/v1/demo/active-checkin and opens the checklist in 1 tap.
  const cta = phone.button("Start Urgent Symptom Check");
  assert.ok(cta);
  cta.click();
  await until(() => phone.doc.querySelectorAll("[type=checkbox]").length === 6);
  assert.equal(phone.$("#dob-input"), null);
  assert.equal(phone.window.location.pathname, "/l/demo-active");
  assert.ok(phone.calls.some(c => c.path === "/p/v1/demo/active-checkin" && c.init.method === "POST"));
});

test("unstarted portal keeps routine updates visible without an urgent message or unread badges", async t => {
  const phone = handset(t, { route: "/?embed=1&unstarted=1&episode=new" });
  await until(() => phone.$(".tile-grid"));
  assert.equal(phone.$(".greeting").textContent, "Hi, Maribel");
  assert.equal(phone.$(".urgent-alert"), null);
  assert.equal(phone.$(".tile-badge"), null);
  assert.equal(phone.$(".companion-home-sub").textContent, "Ask about your visit, parking, or next steps.");
  assert.equal(phone.$(".feed-title").textContent, "Your Updates");
  assert.equal(phone.$(".card-note").textContent, "Imaging results in review");
  assert.ok(phone.button("Have a code?"));
  phone.button("Test Results").click();
  await until(() => phone.$(".portal-notice")?.textContent === "Imaging results in review");
  phone.button("Care Check-In").click();
  await until(() => phone.$("#check-code"));
  assert.equal(phone.calls.length, 0);
});

test("companion shortcut preserves the selected thread and focuses the question", async t => {
  const phone = handset(t, { route: "/?case=d&thread_id=one%2Ftwo&embed=1", initial: { verified: true, token: "checkin" } });
  await until(() => phone.button("Care Companion"));
  phone.button("Care Companion").click();
  await until(() => phone.doc.activeElement?.id === "question");
  assert.equal(phone.calls[0].path, "/p/v1/demo/active-checkin?case=d&thread_id=one%2Ftwo");
  phone.button("Back").click();
  await until(() => phone.text().includes("Hi, Leonard"));
  assert.equal(new URLSearchParams(phone.window.location.search).get("thread_id"), "one/two");
});

test("manual codes get friendly validation and are trimmed before navigation", async t => {
  const phone = handset(t, { route: "/" });
  await until(() => phone.button("Have a code?"));
  phone.button("Have a code?").click();
  await until(() => phone.$("#check-code"));
  await phone.input("#check-code", "bad code!");
  phone.button("Continue").click();
  await until(() => phone.$("#check-code-message")?.textContent === "Check the code and try again.");
  assert.equal(phone.calls.length, 0);
  await phone.input("#check-code", " token-123 ");
  phone.button("Continue").click();
  await until(() => phone.window.location.pathname === "/l/token-123");
  assert.ok(phone.button("Back"));
});

test("a private link without portal context does not borrow a demo identity or chart", async t => {
  const phone = handset(t, { profile: null, dial: "0", initial: { verified: true, emergency_now: true } });
  await until(() => phone.$(".emergency"));
  assert.equal(phone.$(".patient-avatar"), null);
  assert.equal(phone.button("Back"), undefined);
  phone.button(EMS_SUMMARY_CARD.button_label).click();
  await until(() => phone.$('[data-testid="ems-summary-card"]'));
  assert.ok(!phone.text().includes("68F"));
});

test("PortalHome places front-and-center Care Companion card between urgent banner and tiles and hands calm questions into CheckIn", async t => {
  const phone = handset(t, {
    route: "/?embed=1",
    handler: (path, body, _doc, init) => {
      if (path.startsWith("/p/v1/demo/active-checkin") && init.method === "POST") {
        return { json: { ok: true, token: "demo-chat", verified: true, authenticated: true, discloses_result: false, messages: [] } };
      }
      if (path === "/p/v1/link/demo-chat/companion" && init.method === "POST") {
        return { json: { answer: `Helpful guidance for: ${body.text}`, discloses_result: false } };
      }
      return { json: { verified: true, messages: [] } };
    },
  });
  await until(() => phone.$('[data-testid="home-companion-card"]'));
  const urgent = phone.$(".urgent-alert");
  const card = phone.$('[data-testid="home-companion-card"]');
  const tiles = phone.$(".tile-grid");
  assert.ok(urgent && card && tiles);
  assert.ok(urgent.compareDocumentPosition(card) & 4, "Care Companion card must appear below urgent banner");
  assert.ok(card.compareDocumentPosition(tiles) & 4, "Care Companion card must appear above portal tiles");
  assert.ok(phone.$("#home-companion-question"));
  assert.equal(phone.$("#question"), null, "No duplicate #question ID while PortalHome is mounted");
  assert.ok(phone.button("What happens next?"));
  assert.ok(phone.button("Where do I go?"));
  assert.ok(phone.button("Send"));

  // Quick-tap prompt chip opens CheckIn and submits the question once through /companion.
  phone.button("What happens next?").click();
  await until(() => phone.$('[data-testid="companion-answer"]'));
  assert.equal(phone.$("#home-companion-question"), null);
  assert.ok(phone.$("#question"));
  assert.ok(phone.text().includes("Helpful guidance for: What happens next?"));
  const compCalls = phone.calls.filter(c => c.path.endsWith("/companion"));
  assert.equal(compCalls.length, 1);
  assert.deepEqual(compCalls[0].body, { text: "What happens next?" });

  // Returning Home and submitting via Enter hands off a new typed question cleanly.
  phone.button("Back").click();
  await until(() => phone.$("#home-companion-question"));
  await phone.input("#home-companion-question", "Where do I park?");
  const enter = phone.$("#home-companion-question").dispatchEvent(
    new phone.window.KeyboardEvent("keydown", { key: "Enter", cancelable: true, bubbles: true }),
  );
  assert.equal(enter, false);
  await until(() => phone.text().includes("Helpful guidance for: Where do I park?"));
  assert.equal(phone.calls.filter(c => c.path.endsWith("/companion")).length, 2);
});

test("PortalHome carries initialCompanionQuestion across manual code and DOB verification", async t => {
  let verified = false;
  const phone = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path.endsWith("/verify-dob")) {
        verified = body.dob === "1958-03-14";
        return { json: { verified, messages: [] } };
      }
      if (path.endsWith("/companion")) {
        return { json: { answer: "Park in Garage B.", discloses_result: false } };
      }
      return { json: { verified, messages: [] } };
    },
  });
  await until(() => phone.$("#home-companion-question"));
  await phone.input("#home-companion-question", "Where do I park?");
  phone.button("Send").click();
  await until(() => phone.$("#check-code"));
  assert.equal(phone.calls.filter(c => c.path.endsWith("/companion")).length, 0);

  await phone.input("#check-code", "manual-tok");
  phone.button("Continue").click();
  await until(() => phone.$("#dob-input"));
  assert.equal(phone.calls.filter(c => c.path.endsWith("/companion")).length, 0);

  await phone.input("#dob-input", "1958-03-14");
  phone.button("Continue").click();
  await until(() => phone.text().includes("Park in Garage B."));
  const compCalls = phone.calls.filter(c => c.path.endsWith("/companion"));
  assert.equal(compCalls.length, 1);
  assert.deepEqual(compCalls[0].body, { text: "Where do I park?" });
  assert.equal(phone.calls.filter(c => c.body?.type === "symptom_report").length, 0);
});

test("PortalHome Care Companion screens red-flag text before any /companion call (enrolled, chaos offline, and fallback)", async t => {
  // 1. Enrolled handoff with chaos_offline=true still routes red-flag text into confirm rail with 0 /companion calls.
  const enrolled = handset(t, {
    route: "/?embed=1",
    handler: (path, _body, _doc, init) => {
      if (path.startsWith("/p/v1/demo/active-checkin") && init.method === "POST") {
        return { json: { ok: true, token: "rf-tok", verified: true, authenticated: true, chaos_offline: true, messages: [] } };
      }
      return { json: { verified: true, chaos_offline: true, messages: [] } };
    },
  });
  await until(() => enrolled.$("#home-companion-question"));
  await enrolled.input("#home-companion-question", "I have chest pain right now");
  enrolled.button("Send").click();
  await until(() => enrolled.$("#confirm-prompt"));
  assert.equal(enrolled.$("#question"), null);
  assert.equal(enrolled.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  const reports = enrolled.calls.filter(c => c.body?.type === "symptom_report");
  assert.equal(reports.length, 1);
  assert.equal(reports[0].body.possible_red_flag, true);
  assert.deepEqual(reports[0].body.matched_terms, ["chest pain"]);

  // 2. If active-checkin fails, PortalHome immediately surfaces the local urgent 911 alert with 0 /companion calls.
  const fallback = handset(t, {
    route: "/",
    handler: path => path.startsWith("/p/v1/demo/active-checkin") ? { status: 409, json: { error: "not_enrolled" } } : undefined,
  });
  await until(() => fallback.$("#home-companion-question"));
  await fallback.input("#home-companion-question", "I feel faint");
  fallback.button("Send").click();
  await until(() => fallback.$('[data-testid="home-urgent-alert"]'));
  assert.equal(fallback.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  assert.equal(fallback.$('[href^="tel:"]'), null);

  // 3. Red-flag -> benign parking question -> manual code -> DOB keeps original red flag (0 /companion calls).
  let manualVerified = false;
  const manualOverwrite = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path.endsWith("/verify-dob")) {
        manualVerified = body.dob === "1958-03-14";
        return { json: { verified: manualVerified, messages: [] } };
      }
      if (path.endsWith("/companion")) return { json: { answer: "Park in Garage B.", discloses_result: false } };
      return { json: { verified: manualVerified, messages: [] } };
    },
  });
  await until(() => manualOverwrite.$("#home-companion-question"));
  await manualOverwrite.input("#home-companion-question", "I have chest pain");
  manualOverwrite.button("Send").click();
  await until(() => manualOverwrite.$("#check-code") && manualOverwrite.$('[data-testid="home-urgent-alert"]'));
  await manualOverwrite.input("#home-companion-question", "Where do I park?");
  manualOverwrite.button("Send").click();
  await next();
  await manualOverwrite.input("#check-code", "rf-manual");
  manualOverwrite.button("Continue").click();
  await until(() => manualOverwrite.$("#dob-input"));
  await manualOverwrite.input("#dob-input", "1958-03-14");
  manualOverwrite.button("Continue").click();
  await until(() => manualOverwrite.$("#confirm-prompt"));
  assert.equal(manualOverwrite.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  assert.deepEqual(
    manualOverwrite.calls.filter(c => c.body?.type === "symptom_report").map(c => c.body.text),
    ["I have chest pain"],
  );

  // 4. Manual code -> Back at DOB -> benign parking question -> reopen same enrollment -> DOB preserves red flag;
  //    switching to a different enrollment token clears the prior enrollment's unconsumed red flag.
  let backVerified = false;
  const backFromDob = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path.endsWith("/verify-dob")) {
        backVerified = body.dob === "1958-03-14";
        return { json: { verified: backVerified, messages: [] } };
      }
      if (path.endsWith("/companion")) return { json: { answer: "Park in Garage B.", discloses_result: false } };
      return { json: { verified: backVerified, messages: [] } };
    },
  });
  await until(() => backFromDob.$("#home-companion-question"));
  await backFromDob.input("#home-companion-question", "I have chest pain");
  backFromDob.button("Send").click();
  await until(() => backFromDob.$("#check-code"));
  await backFromDob.input("#check-code", "rf-back");
  backFromDob.button("Continue").click();
  await until(() => backFromDob.$("#dob-input"));
  backFromDob.button("Back").click();
  await until(() => backFromDob.$("#home-companion-question") && backFromDob.$('[data-testid="home-urgent-alert"]'));
  await backFromDob.input("#home-companion-question", "Where do I park?");
  backFromDob.button("Send").click();
  await until(() => backFromDob.$("#dob-input"));
  await backFromDob.input("#dob-input", "1958-03-14");
  backFromDob.button("Continue").click();
  await until(() => backFromDob.$("#confirm-prompt"));
  assert.equal(backFromDob.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  assert.deepEqual(
    backFromDob.calls.filter(c => c.body?.type === "symptom_report").map(c => c.body.text),
    ["I have chest pain"],
  );

  let otherVerified = false;
  const otherToken = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path.endsWith("/verify-dob")) {
        otherVerified = body.dob === "1958-03-14";
        return { json: { verified: otherVerified, messages: [] } };
      }
      return { json: { verified: otherVerified, messages: [] } };
    },
  });
  await until(() => otherToken.$("#home-companion-question"));
  await otherToken.input("#home-companion-question", "I have chest pain");
  otherToken.button("Send").click();
  await until(() => otherToken.$("#check-code"));
  await otherToken.input("#check-code", "tok-first");
  otherToken.button("Continue").click();
  await until(() => otherToken.$("#dob-input"));
  otherToken.button("Back").click();
  await until(() => otherToken.button("Have a code?"));
  otherToken.button("Have a code?").click();
  await until(() => otherToken.$("#check-code"));
  await otherToken.input("#check-code", "tok-second");
  otherToken.button("Continue").click();
  await until(() => otherToken.$("#dob-input"));
  await otherToken.input("#dob-input", "1958-03-14");
  otherToken.button("Continue").click();
  await until(() => otherToken.$("#question"));
  assert.equal(otherToken.calls.filter(c => c.body?.type === "symptom_report").length, 0);

  // 5. Enter red-flag while a benign parking lookup is still in flight latches immediately and overrides handoff.
  let resolveLookup;
  let inFlightVerified = false;
  const racePhone = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) {
        return new Promise(resolve => { resolveLookup = resolve; });
      }
      if (path.endsWith("/verify-dob")) {
        inFlightVerified = body.dob === "1958-03-14";
        return { json: { verified: inFlightVerified, messages: [] } };
      }
      if (path.endsWith("/companion")) return { json: { answer: "Park in Garage B.", discloses_result: false } };
      return { json: { verified: inFlightVerified, messages: [] } };
    },
  });
  await until(() => racePhone.$("#home-companion-question"));
  await racePhone.input("#home-companion-question", "Where do I park?");
  racePhone.button("Send").click();
  await until(() => resolveLookup);
  await racePhone.input("#home-companion-question", "I have chest pain");
  const enterPressed = racePhone.$("#home-companion-question").dispatchEvent(
    new racePhone.window.KeyboardEvent("keydown", { key: "Enter", cancelable: true, bubbles: true }),
  );
  assert.equal(enterPressed, false);
  await until(() => racePhone.$('[data-testid="home-urgent-alert"]'));
  resolveLookup({ json: { ok: true, token: "rf-race", verified: false, messages: [] } });
  await until(() => racePhone.$("#dob-input"));
  await racePhone.input("#dob-input", "1958-03-14");
  racePhone.button("Continue").click();
  await until(() => racePhone.$("#confirm-prompt"));
  assert.equal(racePhone.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  assert.deepEqual(
    racePhone.calls.filter(c => c.body?.type === "symptom_report").map(c => c.body.text),
    ["I have chest pain"],
  );

  // 6. Empty "Start Urgent Symptom Check" shortcut after a prior red flag still preserves and submits the red flag.
  let shortcutAttempts = 0;
  let shortcutVerified = false;
  const shortcutPhone = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) {
        shortcutAttempts += 1;
        if (shortcutAttempts === 1) return { status: 404, json: { error: "not_found" } };
        return { json: { ok: true, token: "rf-shortcut", verified: false, messages: [] } };
      }
      if (path.endsWith("/verify-dob")) {
        shortcutVerified = body.dob === "1958-03-14";
        return { json: { verified: shortcutVerified, messages: [] } };
      }
      return { json: { verified: shortcutVerified, messages: [] } };
    },
  });
  await until(() => shortcutPhone.$("#home-companion-question"));
  await shortcutPhone.input("#home-companion-question", "I have chest pain");
  shortcutPhone.button("Send").click();
  await until(() => shortcutPhone.$("#check-code") && shortcutPhone.$('[data-testid="home-urgent-alert"]'));
  shortcutPhone.button("Start Urgent Symptom Check").click();
  await until(() => shortcutPhone.$("#dob-input"));
  await shortcutPhone.input("#dob-input", "1958-03-14");
  shortcutPhone.button("Continue").click();
  await until(() => shortcutPhone.$("#confirm-prompt"));
  assert.equal(shortcutPhone.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  assert.deepEqual(
    shortcutPhone.calls.filter(c => c.body?.type === "symptom_report").map(c => c.body.text),
    ["I have chest pain"],
  );

  // 7. Browser Back -> Forward (popstate) on the same enrollment restores the pending red flag through DOB verify.
  let fwdVerified = false;
  const fwdPhone = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path.endsWith("/verify-dob")) {
        fwdVerified = body.dob === "1958-03-14";
        return { json: { verified: fwdVerified, messages: [] } };
      }
      if (path.endsWith("/companion")) return { json: { answer: "Park in Garage B.", discloses_result: false } };
      return { json: { verified: fwdVerified, messages: [] } };
    },
  });
  await until(() => fwdPhone.$("#home-companion-question"));
  await fwdPhone.input("#home-companion-question", "I have chest pain");
  fwdPhone.button("Send").click();
  await until(() => fwdPhone.$("#check-code"));
  await fwdPhone.input("#check-code", "rf-fwd");
  fwdPhone.button("Continue").click();
  await until(() => fwdPhone.$("#dob-input"));
  fwdPhone.window.history.back();
  fwdPhone.window.dispatchEvent(new fwdPhone.window.PopStateEvent("popstate", { state: fwdPhone.window.history.state }));
  await until(() => fwdPhone.$("#home-companion-question") && fwdPhone.$('[data-testid="home-urgent-alert"]'));
  fwdPhone.window.history.forward();
  fwdPhone.window.dispatchEvent(new fwdPhone.window.PopStateEvent("popstate", { state: fwdPhone.window.history.state }));
  await until(() => fwdPhone.$("#dob-input"));
  await fwdPhone.input("#dob-input", "1958-03-14");
  fwdPhone.button("Continue").click();
  await until(() => fwdPhone.$("#confirm-prompt"));
  assert.equal(fwdPhone.calls.filter(c => c.path.endsWith("/companion")).length, 0);
  assert.deepEqual(
    fwdPhone.calls.filter(c => c.body?.type === "symptom_report").map(c => c.body.text),
    ["I have chest pain"],
  );

  // 8. Token A DOB -> Back -> new red flag ("I feel faint", 401) -> manual Token B sends 0 symptom reports to Token B.
  const crossVerified = new Set();
  const crossRedFlag = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path === "/p/v1/link/tok-a" && !crossVerified.has("tok-a")) return { status: 401, json: { verified: false } };
      const match = path.match(/^\/p\/v1\/link\/([^/]+)/);
      const tok = match?.[1] ?? "";
      if (path.endsWith("/verify-dob")) {
        if (body.dob === "1958-03-14") crossVerified.add(tok);
        return { json: { verified: crossVerified.has(tok), messages: [] } };
      }
      return { json: { verified: crossVerified.has(tok), messages: [] } };
    },
  });
  await until(() => crossRedFlag.button("Have a code?"));
  crossRedFlag.button("Have a code?").click();
  await until(() => crossRedFlag.$("#check-code"));
  await crossRedFlag.input("#check-code", "tok-a");
  crossRedFlag.button("Continue").click();
  await until(() => crossRedFlag.$("#dob-input"));
  crossRedFlag.button("Back").click();
  await until(() => crossRedFlag.$("#home-companion-question"));
  await crossRedFlag.input("#home-companion-question", "I feel faint");
  crossRedFlag.button("Send").click();
  await until(() => crossRedFlag.$("#check-code") && crossRedFlag.$('[data-testid="home-urgent-alert"]'));
  await crossRedFlag.input("#check-code", "tok-b");
  crossRedFlag.button("Continue").click();
  await until(() => crossRedFlag.$("#dob-input"));
  await crossRedFlag.input("#dob-input", "1958-03-14");
  crossRedFlag.button("Continue").click();
  await until(() => crossRedFlag.$("#question"));
  assert.equal(crossRedFlag.calls.filter(c => c.path === "/p/v1/link/tok-b/answer" && c.body?.type === "symptom_report").length, 0);

  // 9. Token B home red flag (401) -> history back (popstate) to /l/tok-a -> DOB verify sends 0 symptom reports to Token A.
  const histVerified = new Set();
  const histCross = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path === "/p/v1/link/tok-b" && !histVerified.has("tok-b")) return { status: 401, json: { verified: false } };
      const match = path.match(/^\/p\/v1\/link\/([^/]+)/);
      const tok = match?.[1] ?? "";
      if (path.endsWith("/verify-dob")) {
        if (body.dob === "1958-03-14") histVerified.add(tok);
        return { json: { verified: histVerified.has(tok), messages: [] } };
      }
      return { json: { verified: histVerified.has(tok), messages: [] } };
    },
  });
  await until(() => histCross.button("Have a code?"));
  histCross.button("Have a code?").click();
  await until(() => histCross.$("#check-code"));
  await histCross.input("#check-code", "tok-a");
  histCross.button("Continue").click();
  await until(() => histCross.$("#dob-input"));
  histCross.button("Back").click();
  await until(() => histCross.button("Have a code?"));
  histCross.button("Have a code?").click();
  await until(() => histCross.$("#check-code"));
  await histCross.input("#check-code", "tok-b");
  histCross.button("Continue").click();
  await until(() => histCross.$("#dob-input"));
  histCross.button("Back").click();
  await until(() => histCross.$("#home-companion-question"));
  await histCross.input("#home-companion-question", "I have chest pain");
  histCross.button("Send").click();
  await until(() => histCross.$("#check-code") && histCross.$('[data-testid="home-urgent-alert"]'));
  histCross.window.history.replaceState({ fromPortal: true }, "", "/l/tok-a");
  histCross.window.dispatchEvent(new histCross.window.PopStateEvent("popstate", { state: { fromPortal: true } }));
  await until(() => histCross.$("#dob-input"));
  await histCross.input("#dob-input", "1958-03-14");
  histCross.button("Continue").click();
  await until(() => histCross.$("#question"));
  assert.equal(histCross.calls.filter(c => c.path === "/p/v1/link/tok-a/answer" && c.body?.type === "symptom_report").length, 0);

  // 10. Token A red flag -> Back -> benign "Where do I park?" (401) -> manual Token B sends parking to B and 0 reports to B.
  const splitVerified = new Set();
  const splitPhone = handset(t, {
    route: "/",
    handler: (path, body) => {
      if (path.startsWith("/p/v1/demo/active-checkin")) return { status: 404, json: { error: "not_found" } };
      if (path === "/p/v1/link/tok-a" && !splitVerified.has("tok-a")) return { status: 401, json: { verified: false } };
      const match = path.match(/^\/p\/v1\/link\/([^/]+)/);
      const tok = match?.[1] ?? "";
      if (path.endsWith("/verify-dob")) {
        if (body.dob === "1958-03-14") splitVerified.add(tok);
        return { json: { verified: splitVerified.has(tok), messages: [] } };
      }
      if (path.endsWith("/companion")) return { json: { answer: `Garage info for ${tok}`, discloses_result: false } };
      return { json: { verified: splitVerified.has(tok), messages: [] } };
    },
  });
  await until(() => splitPhone.$("#home-companion-question"));
  await splitPhone.input("#home-companion-question", "I have chest pain");
  splitPhone.button("Send").click();
  await until(() => splitPhone.$("#check-code"));
  await splitPhone.input("#check-code", "tok-a");
  splitPhone.button("Continue").click();
  await until(() => splitPhone.$("#dob-input"));
  splitPhone.button("Back").click();
  await until(() => splitPhone.$("#home-companion-question") && splitPhone.$('[data-testid="home-urgent-alert"]'));
  await splitPhone.input("#home-companion-question", "Where do I park?");
  splitPhone.button("Send").click();
  await until(() => splitPhone.$("#check-code"));
  await splitPhone.input("#check-code", "tok-b");
  splitPhone.button("Continue").click();
  await until(() => splitPhone.$("#dob-input"));
  await splitPhone.input("#dob-input", "1958-03-14");
  splitPhone.button("Continue").click();
  await until(() => splitPhone.text().includes("Garage info for tok-b"));
  assert.equal(splitPhone.calls.filter(c => c.path === "/p/v1/link/tok-b/answer" && c.body?.type === "symptom_report").length, 0);
  assert.deepEqual(
    splitPhone.calls.filter(c => c.path === "/p/v1/link/tok-b/companion").map(c => c.body.text),
    ["Where do I park?"],
  );
});

test("scrolling reveals the companion shortcut and clicking focuses the current question", async t => {
  for (const [route, field] of [["/?embed=1", "#home-companion-question"], ["/l/synthetic", "#question"]]) {
    const phone = handset(t, { route, initial: { verified: true } });
    const launcher = () => phone.$('[data-testid="patient-companion-launcher"]');
    await until(() => phone.$(field));
    assert.equal(launcher(), null);
    const pane = phone.$(".phone-scroll");
    pane.scrollTop = 180;
    pane.dispatchEvent(new phone.window.Event("scroll"));
    await until(launcher);
    assert.equal(launcher().getAttribute("aria-label"), "Care Companion");
    launcher().click();
    assert.equal(phone.doc.activeElement, phone.$(field));
    pane.scrollTop = 0;
    pane.dispatchEvent(new phone.window.Event("scroll"));
    await until(() => !launcher());
  }
});

test("opening the companion from a portal notice focuses the active check-in", async t => {
  const phone = handset(t, { route: "/", initial: { token: "checkin", verified: true } });
  await until(() => phone.button("Appointments"));
  phone.button("Appointments").click();
  const launcher = () => phone.$('[data-testid="patient-companion-launcher"]');
  await until(launcher);
  launcher().click();
  await until(() => phone.$("#question") && phone.doc.activeElement === phone.$("#question"));
});

test("a new reply received while away lights the launcher until the patient returns", async t => {
  let deliver;
  const phone = handset(t, { initial: { verified: true }, handler: path => {
    if (path.endsWith("/companion")) return new Promise(resolve => { deliver = resolve; });
  } });
  await until(() => deliver || phone.$("#question"));
  await phone.input("#question", "Where do I park?");
  phone.button("Ask a question").click();
  await until(() => deliver);
  const pane = phone.$(".phone-scroll");
  pane.scrollTop = 180;
  pane.dispatchEvent(new phone.window.Event("scroll"));
  await until(() => phone.$(".companion-launcher"));
  assert.equal(phone.$(".companion-launcher-badge"), null);
  deliver({ json: { answer: "Use the main entrance.", discloses_result: false } });
  await until(() => phone.$(".companion-launcher.has-unread"));
  assert.equal(phone.$(".companion-launcher-badge").textContent, "1");
  phone.$(".companion-launcher").click();
  await until(() => !phone.$(".companion-launcher-badge"));
  assert.equal(phone.doc.activeElement, phone.$("#question"));
});

test("symptom checklist collapses on Send response and when an approved care-team instruction arrives", async t => {
  const messages = [];
  const phone = handset(t, { initial: { verified: true, messages }, handler: () => ({ json: { verified: true, messages } }) });
  await until(() => phone.doc.querySelectorAll("[type=checkbox]").length === 6);
  phone.doc.querySelectorAll("[type=checkbox]")[0].click();
  await until(() => phone.$(".emergency"));
  assert.equal(phone.doc.querySelectorAll("[type=checkbox]").length, 6);

  // Arrival of a clinician-approved ER instruction collapses the checklist without requiring a click on Send response.
  messages.push(edPost);
  phone.window.dispatchEvent(new phone.window.Event("online"));
  await until(() => phone.$(instructionCard) && phone.$('[data-testid="symptom-checklist-summary"]'));
  assert.equal(phone.doc.querySelectorAll("[type=checkbox]").length, 0);
  const summary = phone.$('[data-testid="symptom-checklist-summary"]');
  assert.ok(summary.textContent.includes("Symptoms submitted"));
  assert.ok(summary.textContent.includes("Chest pain"));

  // Patient can expand via Update, add a symptom, and re-collapse via Send response.
  phone.button("Update").click();
  await until(() => phone.doc.querySelectorAll("[type=checkbox]").length === 6);
  phone.doc.querySelectorAll("[type=checkbox]")[1].click();
  await next();
  phone.button("Send response").click();
  await until(() => phone.$('[data-testid="symptom-checklist-summary"]'));
  assert.equal(phone.doc.querySelectorAll("[type=checkbox]").length, 0);
  assert.ok(phone.$('[data-testid="symptom-checklist-summary"]').textContent.includes("Chest pain, Difficulty breathing"));
});

test("embed=1 hides duplicate FDA footer prose while keeping SYNTHETIC pill and leaving standalone untouched", async t => {
  const embedded = handset(t, { route: "/?embed=1", initial: { verified: true, demo_mode: "replay" } });
  await until(() => embedded.$(".app-footer"));
  const embeddedFooter = embedded.$(".app-footer").textContent;
  assert.ok(embeddedFooter.includes(SYNTHETIC_BADGE));
  assert.ok(!embeddedFooter.includes(REGULATORY_NOTICE));

  const embeddedCheckIn = handset(t, { route: "/l/synthetic?embed=1", initial: { verified: true, demo_mode: "replay" } });
  await until(() => embeddedCheckIn.$(".badge.replay"));
  const embeddedCheckInFooter = embeddedCheckIn.$(".app-footer").textContent;
  assert.ok(embeddedCheckInFooter.includes(SYNTHETIC_BADGE));
  assert.ok(embeddedCheckInFooter.includes(REPLAY_BADGE));
  assert.ok(!embeddedCheckInFooter.includes(REGULATORY_NOTICE));

  const standaloneHome = handset(t, { route: "/" });
  await until(() => standaloneHome.$(".app-footer"));
  assert.ok(standaloneHome.$(".app-footer").textContent.includes(SYNTHETIC_BADGE));
  assert.ok(standaloneHome.$(".app-footer").textContent.includes(REGULATORY_NOTICE));

  const standaloneCheckIn = handset(t, { route: "/l/synthetic", initial: { verified: true } });
  await until(() => standaloneCheckIn.$(".app-footer"));
  assert.ok(standaloneCheckIn.$(".app-footer").textContent.includes(SYNTHETIC_BADGE));
  assert.ok(standaloneCheckIn.$(".app-footer").textContent.includes(REGULATORY_NOTICE));
});

test("after typed-flag No dismissal, paused_emergency stays cleared across reload until an emergency occurs", async t => {
  const messages = [
    { message_id: "m-rpt-1", type: "symptom_report", visibility: { scope: "all_participants" },
      body: { item_id: "pe.symptom_check", text: "My chest hurts", possible_red_flag: true } },
    { message_id: "m-ans-1", type: "answer", visibility: { scope: "all_participants" },
      body: { item_id: "pe.symptom_confirm", selected_option_id: "no", red_flag: false } },
  ];
  const phone = handset(t, {
    initial: {
      verified: true,
      messages,
      circuit_breaker_open: true,
      companion_banner: COMPANION_BANNERS.paused_emergency,
    },
  });
  await until(() => phone.$('[data-testid="companion-status"]'));
  assert.equal(phone.$(".emergency"), null);
  assert.equal(phone.$("#question"), null);
  assert.ok(!phone.text().includes(COMPANION_BANNERS.paused_emergency));
  assert.equal(phone.$('[data-testid="companion-status"]').textContent,
    "Assistant paused while your care team reviews your response.");

  // Once a real emergency checkbox is tapped, .emergency renders above and paused_emergency appears.
  phone.doc.querySelectorAll("[type=checkbox]")[0].click();
  await until(() => phone.$(".emergency"));
  assert.equal(phone.$('[data-testid="companion-status"]').textContent, COMPANION_BANNERS.paused_emergency);
});

for (const [status, payload] of [
  [200, ""], [202, ""], [200, "{"], [200, '{"ok":false}'], [202, '{"ok":true}'],
  [202, '{"ok":true,"receipts":[]}'],
]) {
  test(`unconfirmed urgent answer stays pending after ${status} ${payload || "empty body"}`, async t => {
    const phone = handset(t, { initial: { verified: true, care_team_alerted: true },
      handler: path => path.endsWith("/answer") ? new Response(payload, { status }) : undefined });
    await until(() => phone.$("[type=checkbox]"));
    phone.$("[type=checkbox]").click();
    await until(() => phone.text().includes("Waiting for a connection."));
    assert.ok(phone.text().includes(SN_EMERGENCY_NOW.status_sending));
    assert.ok(!phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
    phone.window.dispatchEvent(new phone.window.Event("online"));
    await until(() => phone.calls.filter(c => c.path.endsWith("/answer")).length === 2);
    await next();
    assert.ok(!phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  });
}

test("a pending ordinary report does not block confirmation of an urgent checkbox", async t => {
  let release;
  const phone = handset(t, { initial: { verified: true }, handler: async (_, body) => {
    if (body?.type === "symptom_report") await new Promise(resolve => { release = resolve; });
  } });
  await until(() => phone.$(".explain"));
  phone.$(".explain").click();
  await until(() => phone.$("#report"));
  await phone.input("#report", "My knee feels sore");
  phone.button("Send to care team").click();
  await until(() => release);
  phone.$("[type=checkbox]").click();
  await until(() => phone.text().includes(SN_EMERGENCY_NOW.status_confirmed));
  release();
});
