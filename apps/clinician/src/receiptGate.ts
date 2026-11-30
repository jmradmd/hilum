import type { Gate, Message, Thread } from "./api";

type Obligation = { target_id: string; gate_type: string; category: 1 | 2 | 3 };

// The thread projection may expose only approval gates. Rebuild receipt obligations
// from the visibility-filtered backlog, retaining each symptom report independently.
export function receiptGate(thread: Thread, events: Message[]) {
  const obligations = new Map<string, Obligation>();
  const acknowledgments = new Map<string, string>();
  let category = thread.category;
  for (const message of events) {
    let kind: string | undefined;
    if (message.type === "finding") {
      category = message.body.category ?? category;
      kind = "finding_ack";
    } else if (message.type === "safety_net") {
      category = 1;
      for (const [target, prior] of obligations) {
        if (prior.gate_type === "symptom_ack" || (prior.gate_type === "finding_ack" && prior.category > 1)) {
          obligations.delete(target);
        }
      }
      kind = "safety_net_ack";
    } else if (message.type === "symptom_report") {
      kind = "symptom_ack";
    } else if (
      message.type === "question" &&
      message.body.item_id === "pe.symptom_confirm" &&
      message.in_reply_to
    ) {
      obligations.set(message.in_reply_to, {
        target_id: message.in_reply_to,
        gate_type: "symptom_ack",
        category,
      });
    } else if (
      message.type === "status" &&
      message.body.code === "acknowledged" &&
      message.sender.actor_type === "human"
    ) {
      const target = message.body.target_message_id ?? message.in_reply_to;
      if (target) acknowledgments.set(target, message.message_id);
    }
    if (kind)
      obligations.set(message.message_id, { target_id: message.message_id, gate_type: kind, category });
  }
  const explicit = thread.open_gates.filter((g) => /ack|safety_net/.test(g.gate_type));
  for (const gate of explicit) {
    obligations.set(gate.target_id, {
      ...gate,
      category: gate.gate_type.includes("safety_net")
        ? 1
        : (gate.category ?? obligations.get(gate.target_id)?.category ?? thread.category),
    });
  }
  const open = new Set(explicit.map((g) => g.target_id));
  const priority = (g: Gate) => (g.gate_type.includes("safety_net") ? 0 : (g.category ?? 3));
  const pending = [...obligations.values()]
    .filter((g) => open.has(g.target_id) || !acknowledgments.has(g.target_id))
    .sort((a, b) => priority(a) - priority(b));
  const gate = pending[0] ?? [...obligations.values()].at(-1);
  return { gate, pending: pending.length > 0, ack: gate && acknowledgments.get(gate.target_id) };
}
