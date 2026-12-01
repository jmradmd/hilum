// Design decision B (2026-12-01): non-English patient text is flagged for a qualified medical
// interpreter. It is never machine-translated for the care team.
import assert from "node:assert/strict";
import { test } from "node:test";
import { hasNonLatinLetters, INTERPRETER_NOTICE, needsInterpreter } from "../src/language.ts";

const patient = { role: "patient", participant_id: "patient-casea", actor_type: "human" };
const message = (type, text, sender = patient) => ({ type, sender, body: { text } });

test("Japanese patient text asks for an interpreter", () => {
  assert.equal(needsInterpreter([message("symptom_report", "明日の予約について聞きたいです")]), true);
  assert.equal(needsInterpreter([message("answer", "送迎がありません")]), true);
});

test("English text, clinician text and missing text do not", () => {
  assert.equal(needsInterpreter([message("symptom_report", "I have a question about parking")]), false);
  assert.equal(needsInterpreter([message("finding", "日本語", { ...patient, role: "radiologist" })]), false);
  assert.equal(needsInterpreter([message("answer", undefined)]), false);
  assert.equal(hasNonLatinLetters("Café résumé"), false);
});

test("the notice names an interpreter and rules out machine translation", () => {
  assert.match(INTERPRETER_NOTICE, /qualified medical interpreter/);
  assert.match(INTERPRETER_NOTICE, /no machine translation/);
});

test("a phone set to a Latin-script language also asks for an interpreter", () => {
  const french = { type: "symptom_report", sender: patient, body: { text: "Où dois-je me garer ?", locale: "fr" } };
  assert.equal(needsInterpreter([french]), true);
  assert.equal(needsInterpreter([{ ...french, body: { text: "Where do I park?", locale: "en" } }]), false);
  assert.equal(needsInterpreter([{ ...french, body: { text: "", locale: "fr" } }]), false);
});
