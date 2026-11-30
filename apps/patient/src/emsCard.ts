import { EMS_SUMMARY_CARD, formatClinicalString, PE_SYMPTOM_CHECK } from "../../shared/clinical-strings";
import { isPatientText } from "./safety";

export const CASE_A_FACTS = {
  age: 68, sex: "F", days: 5, procedure: "right knee replacement", exam: "leg ultrasound",
  day: 2, reason: "surgical hematoma", severity: "Moderate"
};

export function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

const SAFE_RENDERED_FIELD: Record<string, RegExp> = {
  age_sex: /^\d{1,3}(?:F|M)$/i,
  recent_surgery: /^\d{1,3} days post right (?:knee replacement|total knee arthroplasty)$/i,
  outpatient_imaging_today: /^outpatient (?:leg |right leg )?ultrasound today(?:\s*\(care team alerted\))?$/i,
  medication_stop_reason: /^blood thinner stopped POD\d{1,3} for surgical(?:-site)? hematoma(?:\b.*)?$/i,
  contrast_allergy: /^(?:mild|moderate|severe) iodinated CT contrast allergy$/i,
};

// Only the signed template slots and this scenario's chart vocabulary may reach the card.
function verifiedSlot(key: string, value: unknown): value is string | number {
  if (["age", "days", "day"].includes(key)) {
    return (typeof value === "number" || typeof value === "string") && /^\d{1,3}$/.test(String(value));
  }
  if (!isPatientText(value)) return false;
  const vocabulary: Record<string, RegExp> = {
    sex: /^(?:F|M)$/i,
    procedure: /^right (?:knee replacement|total knee arthroplasty)$/i,
    exam: /^(?:leg |right leg )?ultrasound$/i,
    reason: /^surgical(?:-site)? hematoma(?:\b.*)?$/i,
    severity: /^(mild|moderate|severe)$/i
  };
  return vocabulary[key]?.test(value) ?? false;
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
    facts.verified === false
  ) {
    return lines;
  }
  for (const field of EMS_SUMMARY_CARD.verified_fields) {
    const template = EMS_SUMMARY_CARD.field_templates[field];
    const slots: Record<string, string | number> = {};
    if (field === "care_team_alert_receipt") {
      if (!careTeamAlerted && outer.care_team_alerted !== true) continue;
    } else if (field === "patient_reported_symptoms") {
      const labels = new Set(selectedSymptomLabels.map(label => label.toLowerCase()));
      const symptoms = PE_SYMPTOM_CHECK.options.filter(opt => opt.red_flag && labels.has(opt.label.toLowerCase()));
      if (!symptoms.length) {
        const pre = fieldsMap[field];
        if (isPatientText(pre) && /^reporting (?:acute )?(?:chest pain|difficulty breathing|trouble breathing|fainting|coughing up blood|racing heart)/i.test(pre)) {
          lines.push(pre);
        }
        continue;
      }
      slots.symptoms = symptoms.map(opt => opt.label.toLowerCase()).join(", ");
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
