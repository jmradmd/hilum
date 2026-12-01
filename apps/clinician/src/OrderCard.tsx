import type { Gate, Message, Readback } from "./api";
import { eligibleProposal } from "./approvals";
import { readable } from "./evidence";
import { basedOnDraft, ReadbackCard } from "./ReadbackCard";

export interface OrderState {
  draft?: Message;
  draftRef: string;
  gate?: Gate;
  signed: boolean;
}

// Latest proposal for one order key, its open signature gate, and whether the exact
// versioned subject has already been approved after that proposal.
export function orderState(
  key: string,
  scope: Message[],
  events: Message[],
  gates: Gate[],
  hash?: string,
): OrderState {
  const draft = scope.filter((m) => m.type === "order_draft" && m.body.order_key === key).at(-1);
  const draftRef = draft?.body.fhir_draft_ref ?? "";
  const targets = [key, draft?.message_id, draftRef, draftRef.split("/")[1]];
  const gate = gates.find((g) => g.gate_type === "order_draft" && targets.includes(g.target_id));
  const signed =
    !!draft &&
    events
      .slice(events.indexOf(draft) + 1)
      .some(
        (m) =>
          m.type === "approval" &&
          m.body.gate_type === "order_draft" &&
          m.body.decision === "approved" &&
          m.body.subject_hash === hash &&
          targets.includes(m.body.target_id),
      );
  return { draft, draftRef, gate, signed };
}

// Only hand a readback to the card that it actually belongs to.
export function readbackFor(draftRef: string, ...candidates: (Readback | undefined)[]) {
  return candidates.find((r) => r && basedOnDraft(r.resource ?? r.order, draftRef));
}

export function OrderCard({
  orderKey,
  state,
  cautions,
  interval,
  disabled,
  ackReady,
  version,
  readback,
  patient,
  sign,
  open,
}: {
  orderKey: string;
  state: OrderState;
  cautions: string[];
  interval?: string;
  disabled: boolean;
  ackReady: boolean;
  version?: string;
  readback?: Readback;
  patient: string;
  sign: () => void;
  open: (ref: string) => void;
}) {
  const { draft, draftRef, gate, signed } = state;
  if (!draft) return null;
  const display = draft.body.display ? readable(draft.body.display) : "Order proposal";
  const eligible = eligibleProposal(draft.body, orderKey);
  return (
    <section className="panel approval-card" data-testid={orderKey}>
      <div className="approval-head">
        <h3>{display}</h3>
        <span className="metadata">
          {signed && !gate ? "Signed order" : "Draft order"} · Priority: {draft.body.priority ?? "routine"}
        </span>
      </div>
      {interval && <p className="metadata">Follow-up interval · {interval}</p>}
      {cautions.length > 0 && (
        <div className="approval-section cautions">
          <strong>Order cautions</strong>
          {cautions.map((c) => (
            <p key={c}>{readable(c)}</p>
          ))}
        </div>
      )}
      {!eligible && <p role="alert">Draft details changed. Review the source order.</p>}
      {(!signed || gate) && (
        <button
          className="primary block"
          disabled={disabled || !ackReady || !gate || !eligible}
          onClick={sign}
        >
          Sign order
        </button>
      )}
      {(signed || version || readback) && (
        <ReadbackCard
          version={version}
          value={readback}
          draftRef={draftRef}
          display={display}
          signed={signed}
          patient={patient}
          open={open}
        />
      )}
    </section>
  );
}
