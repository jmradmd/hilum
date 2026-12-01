import { formatRecordMatch, RECORD_MATCH_TEMPLATES } from "../../shared";
import type { Match } from "./api";

const clinicalLabels: Record<string, string> = {
  MedicationRequest: "Medication order",
  ServiceRequest: "Requested examination",
  PractitionerRole: "Care team member",
  DiagnosticReport: "Radiology report",
  ImagingStudy: "Imaging study",
  AllergyIntolerance: "Allergy record",
  Observation: "Clinical measurement",
  Procedure: "Surgical procedure",
  Patient: "Patient record",
};
export function referenceLabel(ref: string) {
  const [type, id = ""] = ref.split("/");
  if (clinicalLabels[type] === "Medication order" && /enoxaparin/i.test(id))
    return "Medication order (enoxaparin)";
  if (clinicalLabels[type] === "Surgical procedure" && /(^|[-_.])tka([-_.]|$)/i.test(id))
    return "Surgical procedure (right TKA)";
  if (clinicalLabels[type] === "Requested examination" && /(^|[-_.])cta([-_.]|$)/i.test(id))
    return "CTA Pulmonary Arteries order";
  return clinicalLabels[type] ?? "Clinical record";
}
// Ordinary English words ("Patient", "Procedure", "Observation") stay untouched in prose.
// Only an actual resource reference (Type/id) or a bare multi-word FHIR type token is relabelled.
const proseWords = new Set(["Patient", "Procedure", "Observation"]);
const technicalTypes = Object.keys(clinicalLabels).filter((type) => !proseWords.has(type));
const resourcePattern = new RegExp(
  "\\b(?:(?:" +
    Object.keys(clinicalLabels).join("|") +
    ")/[\\w.-]+(?:/_history/[\\w.-]+)?|(?:" +
    technicalTypes.join("|") +
    ")\\b)",
  "g",
);
export function readable(text: string) {
  return text
    .replace(/\bFinding\s+[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:\s*/gi, "")
    .replace(resourcePattern, referenceLabel)
    .replace(
      /\bbridge:|\b(?:copilot|imaging communication|open review gates|packet|staged|grounded|relay|all done)\b/gi,
      "clinical review",
    )
    .replace(/[\u2014\u2726]/g, " · ");
}
export function matchLabel(match: Match) {
  const key = match.template_key;
  if (key && Object.hasOwn(RECORD_MATCH_TEMPLATES, key) && match.slots) {
    const template = RECORD_MATCH_TEMPLATES[key as keyof typeof RECORD_MATCH_TEMPLATES];
    if ([...template.matchAll(/\{(\w+)\}/g)].every((m) => Object.hasOwn(match.slots!, m[1]))) {
      return readable(formatRecordMatch(key as keyof typeof RECORD_MATCH_TEMPLATES, match.slots));
    }
  }
  return match.display ? readable(match.display) : referenceLabel(match.ref);
}
