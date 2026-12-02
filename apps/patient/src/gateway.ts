import { CLINICAL_STRINGS, formatClinicalString } from "../../shared/clinical-strings";
import { namedSymptom, record } from "./emsCard";
import { isPatientText } from "./safety";

export async function readReply(response: Response) {
  const text = await response.text();
  return text ? record(JSON.parse(text)) : {};
}

function visibleToPatient(envelope: Record<string, unknown>) {
  if (envelope.audience === "clinical_only") return false;
  if (envelope.visibility === undefined) return true;
  const visibility = record(envelope.visibility);
  return visibility.scope === "all_participants" &&
    (visibility.roles === undefined || Array.isArray(visibility.roles) && visibility.roles.includes("patient"));
}

function messages(data: Record<string, unknown>) {
  return Array.isArray(data.messages) ? data.messages.map(record).filter(visibleToPatient) : [];
}

export function hasEmergency(data: Record<string, unknown>) {
  const safetyNet = data.safety_net;
  const active = record(safetyNet);
  return data.emergency_now === true || safetyNet === "sn.emergency_now" || active.item_id === "sn.emergency_now" ||
    messages(data).some(m => m.type === "safety_net" && record(m.body).item_id === "sn.emergency_now");
}

export function reportedOptions(data: Record<string, unknown>): string[] {
  const options = Array.isArray(data.selected_option_ids) ? data.selected_option_ids : [];
  const answers = messages(data).filter(m => m.type === "answer").map(m => record(m.body))
    .filter(body => body.item_id === "pe.symptom_check").map(body => body.selected_option_id);
  return [...new Set([...options, ...answers].filter((id): id is string => typeof id === "string"))];
}

export function confirmedReportSymptoms(data: Record<string, unknown>): string[] {
  const confirmed: string[] = [];
  const pending: (string | undefined)[] = [];
  for (const envelope of messages(data)) {
    const role = record(envelope.sender).role;
    if (role !== "patient" && role !== "patient_proxy") continue;
    const body = record(envelope.body);
    if (envelope.type === "symptom_report" && body.possible_red_flag === true) {
      pending.push(typeof body.text === "string" && body.discloses_result !== true ? namedSymptom(body.text) : undefined);
    } else if (envelope.type === "answer" && body.item_id === "pe.symptom_confirm") {
      if (pending.length === 1 && pending[0] && body.selected_option_id === "yes") confirmed.push(pending[0]);
      pending.length = 0;
    }
  }
  return confirmed;
}

export function hasNegativeConfirm(data: Record<string, unknown>) {
  return messages(data).some(
    m => m.type === "answer" && record(m.body).item_id === "pe.symptom_confirm" && record(m.body).selected_option_id === "no",
  );
}

export function pendingConfirmId(data: Record<string, unknown>): string | undefined {
  let pending: string | undefined;
  for (const envelope of messages(data)) {
    const body = record(envelope.body);
    if (envelope.type === "symptom_report" && body.possible_red_flag === true) {
      pending = typeof envelope.message_id === "string" ? envelope.message_id : "report";
    } else if (envelope.type === "question" && body.item_id === "pe.symptom_confirm") {
      pending = typeof envelope.message_id === "string" ? envelope.message_id : "confirm";
    } else if (envelope.type === "answer" && body.item_id === "pe.symptom_confirm") {
      pending = undefined;
    }
  }
  if (pending) return pending;
  const activeItems = record(data.active_items);
  const items = record(data.items);
  if (activeItems["pe.symptom_confirm"] || items["pe.symptom_confirm"] || data.confirm_item) {
    return "server";
  }
  return undefined;
}

export function deliveredText(value: unknown) {
  const envelope = record(value);
  if (!visibleToPatient(envelope) || envelope.discloses_result === true ||
      envelope.status === "draft" || envelope.approved === false) return;
  const message = "body" in envelope ? record(envelope.body) : envelope;
  if (message.discloses_result === true || message.approved === false || message.status === "draft") return;
  if (envelope.type !== undefined && !["patient_instruction", "status", "notice"].includes(String(envelope.type))) return;
  if (envelope.type === "status" && message.code === "exam_completed") return CLINICAL_STRINGS.items["status.scan_complete"].text;
  const id = typeof value === "string" ? value : message.item_id;
  const items = CLINICAL_STRINGS.items;
  switch (id) {
    case "notice.handoff_human":
    case "notice.thread_closed":
    case "status.scan_complete":
      return envelope.type === "patient_instruction" ? undefined : items[id].text;
    case "instr.go_to_ed_now":
    case "instr.go_for_imaging_now": {
      if (envelope.type !== "patient_instruction" || record(envelope.visibility).scope !== "all_participants" ||
          record(envelope.sender).actor_type !== "human" || !("body" in envelope)) return;
      const slots = record(message.slots);
      const template = items[id].instruction;
      const values: Record<string, string> = {};
      for (const [, name] of template.matchAll(/\{(\w+)\}/g)) {
        const slot = slots[name];
        if (!isPatientText(slot)) return;
        values[name] = slot;
      }
      return formatClinicalString(template, values);
    }
  }
}

export function notices(data: Record<string, unknown>) {
  const items = [data.patient_instruction, data.status, data.notice,
    ...messages(data), ...(Array.isArray(data.instructions) ? data.instructions : [])];
  const texts = items.filter(item => record(item).type !== "patient_instruction")
    .map(deliveredText).filter((text): text is string => !!text);
  return [...new Set(texts)];
}

export function deliveredInstructions(data: Record<string, unknown>) {
  // The authenticated patient history contains posts after the server's version-bound approval check.
  return messages(data).filter(message => message.type === "patient_instruction")
    .map(deliveredText).filter((text): text is string => !!text);
}

export function checkInClosed(delivered: string[]) {
  return delivered.includes(CLINICAL_STRINGS.items["notice.thread_closed"].text)
    || delivered.includes(CLINICAL_STRINGS.items["notice.handoff_human"].text);
}

export function needsCheckInResponse(data: Record<string, unknown>) {
  if (hasEmergency(data) || checkInClosed(notices(data))) return false;
  if (pendingConfirmId(data)) return true;
  const active = data.active_items ?? data.items;
  return (active === undefined || Boolean(record(active)["pe.symptom_check"])) && !reportedOptions(data).length &&
    !messages(data).some(message => message.type === "symptom_report" ||
      message.type === "answer" && record(message.body).item_id === "pe.symptom_check");
}
