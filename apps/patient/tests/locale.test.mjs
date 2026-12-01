import assert from "node:assert/strict";
import test from "node:test";
import { Window } from "happy-dom";
import { CLINICAL_STRINGS, LOCALE_LIBRARIES } from "../../shared/clinical-strings.ts";

// A stand-in for an approved Japanese pack: same structure, Japanese wording.
function japanese() {
  const ja = structuredClone(CLINICAL_STRINGS);
  ja.items["pe.symptom_check"].prompt = "いま当てはまる症状をすべて選んでください。";
  ja.items["pe.symptom_check"].options[0].label = "胸の痛み";
  ja.items["sn.emergency_now"].title = "今すぐ911に電話してください";
  ja.items["sn.emergency_now"].button_label = "911に電話する";
  ja.items["instr.go_to_ed_now"].instruction = "最寄りの救急外来（{nearest_er_name}、{nearest_er_address}）を受診してください。911";
  ja.ems_summary_card.button_label = "911の指令員に見せる・読み上げる（英語で表示されます）";
  ja.patient_ui.send_response = "回答を送る";
  return ja;
}
const PACKS = { ja: japanese() };

const window = new Window({ url: "https://clinic.example/l/synthetic", settings: { disableJavaScriptFileLoading: true } });
for (const key of ["window", "document", "navigator", "localStorage", "HTMLElement", "Node", "requestAnimationFrame", "Event", "HTMLTextAreaElement"]) {
  Object.defineProperty(globalThis, key, { value: key === "window" ? window : window[key], configurable: true, writable: true });
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
globalThis.fetch = async () => Response.json({}, { status: 202 });

const i18n = await import("../src/i18n.ts");
const { deliveredText } = await import("../src/gateway.ts");
const { CheckIn } = await import("../src/CheckIn.tsx");
const React = (await import("react")).default;
const { act } = await import("react");
const { createRoot } = await import("react-dom/client");
const { readConfig } = await import("../src/config.ts");

test("only English and the approved Japanese pack ship; held drafts are not offered", () => {
  assert.deepEqual(Object.keys(LOCALE_LIBRARIES), ["ja"]);
  assert.deepEqual(i18n.availableLocales(), ["en", "ja"]);
  assert.equal(i18n.resolveLocale("ja"), "ja");
  assert.equal(i18n.resolveLocale("fr"), "en");
  assert.equal(i18n.stringsFor("ja").patient_ui.send_response, "回答を送る");
  assert.equal(i18n.stringsFor("ja").items["sn.emergency_now"].button_label, "911に電話する");
});

test("an approved pack is offered and unknown languages fall back to English", () => {
  assert.deepEqual(i18n.availableLocales(PACKS), ["en", "ja"]);
  assert.equal(i18n.resolveLocale("ja", PACKS), "ja");
  assert.equal(i18n.resolveLocale("fr", PACKS), "en");
  assert.equal(i18n.resolveLocale("__proto__", PACKS), "en");
  assert.equal(i18n.stringsFor("ja", PACKS).patient_ui.send_response, "回答を送る");
});

test("a clinician-approved English instruction is shown to the patient in Japanese", () => {
  const slots = { nearest_er_name: "Lakeside Memorial Emergency Department", nearest_er_address: "250 E Superior St, Chicago, IL 60611" };
  const envelope = { type: "patient_instruction", visibility: { scope: "all_participants" },
    body: { item_id: "instr.go_to_ed_now", slots, locale: "en", discloses_result: false,
      rendered_text: CLINICAL_STRINGS.items["instr.go_to_ed_now"].instruction } };
  assert.equal(deliveredText(envelope, PACKS.ja),
    "最寄りの救急外来（Lakeside Memorial Emergency Department、250 E Superior St, Chicago, IL 60611）を受診してください。911");
  assert.ok(deliveredText(envelope).startsWith("If you called 911"));
});

async function render(props) {
  localStorage.clear();
  window.sessionStorage.clear(); // the outbox keeps emergency history for this tab
  const root = document.createElement("div");
  document.body.replaceChildren(root);
  const reactRoot = createRoot(root);
  const config = readConfig({});
  await act(async () => {
    reactRoot.render(React.createElement(CheckIn, { token: "synthetic", config, data: {},
      onAccess: () => {}, onEmergency: () => {}, ...props }));
  });
  return { root, unmount: () => act(() => reactRoot.unmount()) };
}

test("Japanese check-in: Japanese copy, no English-only companion, English 911 dispatcher card", async () => {
  const { root, unmount } = await render({ strings: PACKS.ja, locale: "ja" });
  assert.ok(root.textContent.includes("いま当てはまる症状をすべて選んでください。"));
  assert.ok(root.textContent.includes("回答を送る"));
  assert.equal(root.querySelector('[data-testid="companion-drawer"]'), null);

  const chestPain = root.querySelector('input[type="checkbox"]');
  await act(async () => { chestPain.click(); });
  const card = document.querySelector(".emergency");
  assert.ok(card.textContent.includes("今すぐ911に電話してください"));
  assert.equal(card.querySelector(".dial").getAttribute("href"), "tel:911");
  await act(async () => { card.querySelector(".summary-toggle").click(); });
  const lines = card.querySelector('[data-testid="ems-summary-card"]');
  assert.equal(lines.getAttribute("lang"), "en");
  assert.ok(lines.textContent.includes("Reporting chest pain"), lines.textContent);
  assert.ok(!/[぀-ヿ一-鿿]/.test(lines.textContent), "dispatcher card must stay English");
  await unmount();
});

test("English check-in keeps the companion", async () => {
  const { root, unmount } = await render({});
  assert.ok(root.querySelector('[data-testid="companion-drawer"]'));
  assert.ok(root.textContent.includes(CLINICAL_STRINGS.patient_ui.send_response));
  await unmount();
});

test("Arabic reads right to left; every other language left to right", () => {
  assert.equal(i18n.textDirection("ar"), "rtl");
  for (const code of ["en", "ja", "es", "zh-Hans", "pt-BR", "fr", "de", "it", "ko", "sw", "vi", "th", "id"]) {
    assert.equal(i18n.textDirection(code), "ltr");
    assert.ok(i18n.LANGUAGE_NAMES[code], code);
  }
});

test("the phone screen ignores accents like the server-side screens", async () => {
  const { screenFreeTextRedFlags } = await import("../src/safety.ts");
  assert.deepEqual(screenFreeTextRedFlags("I have chést päin").matchedTerms, ["chest pain"]);
});

test("design decision B: free text from a non-English phone carries its language", async () => {
  const sent = [];
  globalThis.fetch = async (_path, init = {}) => { sent.push(JSON.parse(init.body)); return Response.json({}, { status: 202 }); };
  const { root, unmount } = await render({ strings: PACKS.ja, locale: "fr" });
  await act(async () => { root.querySelector("a.explain").click(); });
  const box = root.querySelector("#report");
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set.call(box, "Où dois-je me garer ?");
    box.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
  await act(async () => { root.querySelector("#own-words button").click(); });
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)); });
  const report = sent.find(body => body.type === "symptom_report");
  assert.ok(report, JSON.stringify(sent));
  assert.equal(report.locale, "fr");
  await unmount();
  globalThis.fetch = async () => Response.json({}, { status: 202 });
});
