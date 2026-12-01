import { EMS_SUMMARY_CARD, formatClinicalString, FREE_TEXT_RED_FLAG_TERMS, PE_SYMPTOM_CHECK } from "../../shared/clinical-strings";
import { isPatientText } from "./safety";

export const CASE_A_FACTS = {
  age: 68, sex: "F", days: 5, procedure: "right knee replacement", exam: "leg ultrasound",
  day: 2, reason: "surgical hematoma", severity: "Moderate"
};

export function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

const procedure = /right (?:knee replacement|total knee arthroplasty)|(?:laparoscopic )?(?:sigmoid colectomy|appendectomy)|(?:(?:percutaneous )?ultrasound-guided (?:non-targeted )?)?liver biopsy|upper endoscopy \(EGD\)|esophagogastroduodenoscopy(?: for variceal screening)?/;
const exam = /(?:leg |right leg )?ultrasound|CTA pulmonary arteries|chest CT angiogram|CT abdomen(?: and pelvis|\/pelvis)|abdominal CT|(?:multiphasic )?liver MRI/;
const stopReason = /surgical(?:-site)? hematoma(?: with hemoglobin drop from \d{1,2}\.\d to \d{1,2}\.\d g\/dL\.?)?|(?:postoperative |post-op )?(?:GI|anastomotic) bleed(?:ing)?/;
const severity = /mild|moderate|severe/;
const allergen = /iodinated (?:CT )?contrast|iohexol|amoxicillin|penicillin|sulfamethoxazole-trimethoprim/;
const singleMedStop = `(?:blood thinner|apixaban) (?:stopped|held|on hold)(?: POD\\d{1,3}| before surgery)?(?: for (?:${stopReason.source}))?`
  + "|metformin (?:stopped|held|on hold)(?: for (?:IV |iodinated )?contrast(?: CT)?)?|(?:naproxen|ibuprofen) stopped";
const singleAllergy = `(?:(?:${severity.source}) )?(?:${allergen.source}) allergy`;
const whole = (pattern: string) => new RegExp(`^(?:${pattern})$`, "i");
const vocabulary: Record<string, RegExp> = {
  sex: /^[FM]$/i, procedure: whole(procedure.source), exam: whole(exam.source),
  reason: whole(stopReason.source), severity: whole(severity.source),
};
const SAFE_RENDERED_FIELD: Record<string, RegExp> = {
  age_sex: /^\d{1,3}[FM]$/i,
  recent_surgery: whole(`(?:\\d{1,4} days post |prior )?(?:${procedure.source})`),
  outpatient_imaging_today: whole(`(?:outpatient )?(?:${exam.source})(?: today)?`),
  medication_stop_reason: whole(`(?:${singleMedStop})(?:; (?:${singleMedStop}))*`),
  contrast_allergy: whole(`${singleAllergy}(?:; ${singleAllergy})*`),
};

// Only known chart vocabulary may fill the frozen templates.
function verifiedSlot(key: string, value: unknown): value is string | number {
  if (["age", "days", "day"].includes(key)) {
    return (typeof value === "number" || typeof value === "string")
      && (key === "days" ? /^\d{1,4}$/ : /^\d{1,3}$/).test(String(value));
  }
  if (!isPatientText(value)) return false;
  return vocabulary[key]?.test(value) ?? false;
}

const symptomLabels = new Set([
  ...FREE_TEXT_RED_FLAG_TERMS, ...PE_SYMPTOM_CHECK.options.filter(opt => opt.red_flag).map(opt => opt.label.toLowerCase()),
]);

// A screening hit alone (e.g. a negation or question) isn't a reported symptom.
export function namedSymptom(value: string) {
  const phrase = value.normalize("NFKC").trim().toLowerCase().replace(/[\u2018\u2019]/g, "'")
    .replace(/\s+/g, " ").replace(/[.!]+$/, "").replace(/ (?:today|right now)$/, "")
    .replace(/^(?:(?:i am|i'm) (?:(?:having|experiencing) )?|i (?:have )?)/, "")
    .replace(/^(?:new|acute) /, "");
  return symptomLabels.has(phrase) ? phrase : undefined;
}

export function buildEmsSummaryLines(verifiedFacts: unknown, selectedSymptomLabels: readonly string[], careTeamAlerted: boolean) {
  const outer = record(verifiedFacts);
  const facts = "slots" in outer ? { ...outer, ...record(outer.slots) } : outer;
  const fieldsMap = "fields" in outer ? record(outer.fields) : facts;
  const rawLines = Array.isArray(outer.lines) ? outer.lines.filter(isPatientText) : [];
  const lines: string[] = [];
  if (
    EMS_SUMMARY_CARD.discloses_result ||
    EMS_SUMMARY_CARD.include_imaging_results ||
    outer.discloses_result === true ||
    outer.include_imaging_results === true ||
    outer.verified === false || facts.verified === false
  ) {
    return lines;
  }
  for (const field of EMS_SUMMARY_CARD.verified_fields) {
    const template = EMS_SUMMARY_CARD.field_templates[field];
    const slots: Record<string, string | number> = {};
    if (field === "care_team_alert_receipt") {
      if (!careTeamAlerted && outer.care_team_alerted !== true) continue;
    } else if (field === "patient_reported_symptoms") {
      const symptoms = new Set(selectedSymptomLabels.map(label => label.toLowerCase()).filter(label => symptomLabels.has(label)));
      const pre = fieldsMap[field] ?? rawLines.find(line => /^reporting /i.test(line));
      if (isPatientText(pre) && /^reporting /i.test(pre)) {
        for (const label of pre.slice("Reporting ".length).split(", ")) {
          const symptom = namedSymptom(label);
          if (symptom) symptoms.add(symptom);
        }
      }
      if (!symptoms.size) continue;
      slots.symptoms = [...symptoms].join(", ");
    } else {
      const source = field in facts && typeof facts[field] === "object" && facts[field] !== null ? record(facts[field]) : facts;
      if (source.verified === false) continue;
      const keys = Array.from(template.matchAll(/\{(\w+)\}/g), match => match[1]);
      if (keys.every(key => verifiedSlot(key, source[key]))) {
        for (const key of keys) slots[key] = source[key] as string | number;
      } else {
        const renderedCandidate = fieldsMap[field] ?? rawLines.find(l => SAFE_RENDERED_FIELD[field]?.test(l));
        if (isPatientText(renderedCandidate) && SAFE_RENDERED_FIELD[field]?.test(renderedCandidate)) {
          lines.push(renderedCandidate);
        }
        continue;
      }
    }
    const line = formatClinicalString(template, slots);
    if (isPatientText(line)) lines.push(line);
  }
  return lines;
}
