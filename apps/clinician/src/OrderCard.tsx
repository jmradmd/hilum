import { humanize, type Gate, type Message, type Readback } from "./api";
import { eligibleProposal, type ActionResult, type SignedOrder } from "./approvals";
import { readable } from "./evidence";
import { basedOnDraft, orderVersion, ReadbackCard } from "./ReadbackCard";

export interface OrderState {
  draft?: Message;
  draftRef: string;
  subjectHash?: string;
  gate?: Gate;
  signed: boolean;
}

// Only the latest draft can sign. A bound historical card can still show its own approval.
export function orderState(
  key: string,
  scope: Message[],
  events: Message[],
  gates: Gate[],
  currentHash?: string,
  binding?: { subject_hash: string; fhir_draft_ref: string },
): OrderState {
  const drafts = scope.filter((m) => m.type === "order_draft" && m.body.order_key === key);
  const latest = drafts.at(-1);
  const draft = binding ? drafts.filter((m) => m.body.fhir_draft_ref === binding.fhir_draft_ref).at(-1) : latest;
  const draftRef = draft?.body.fhir_draft_ref ?? "";
  const hash = binding?.subject_hash ?? currentHash;
  if (!draft || !hash || (draft === latest && hash !== currentHash)) return { draft, draftRef, signed: false };
  const targets = binding ? [key] : [key, draft.message_id, draftRef, draftRef.split("/")[1]];
  const matches = (subject: Partial<Gate>) =>
    subject.gate_type === "order_draft" && subject.subject_hash === hash &&
    !!subject.target_id && targets.includes(subject.target_id);
  const gate = draft === latest ? gates.find(matches) : undefined;
  // An approval belongs to the revision that was current when it was recorded.
  const next = drafts[drafts.indexOf(draft) + 1];
  const signed = events.slice(events.indexOf(draft) + 1, next ? events.indexOf(next) : undefined).some(
    (m) => m.type === "approval" && m.sender.actor_type === "human" && m.body.decision === "approved" &&
      matches(m.body) && (!("fhir_version_ref" in m.body) || m.body.fhir_version_ref === draftRef),
  );
  return { draft, draftRef, subjectHash: hash, gate, signed };
}

export function readbackFor(state: OrderState, receiptsByHash: Record<string, ActionResult>, context?: Readback) {
  const receipt = state.subjectHash ? receiptsByHash[state.subjectHash] : undefined;
  const value = receipt?.ehr_readback;
  const version = receipt?.fhir_version_ref ?? orderVersion(value?.resource ?? value?.order);
  const readback = [value, context].find((r) => r && basedOnDraft(r.resource ?? r.order, state.draftRef, version));
  return { version, readback };
}

// Verified signed orders with their EHR activation readback when one is on hand (sign receipt or chart).
export function OrderSignedReceipts({
  orders,
  receiptsByHash = {},
  context,
}: {
  orders: SignedOrder[];
  receiptsByHash?: Record<string, ActionResult>;
  context?: Readback;
}) {
  if (!orders.length) return null;
  return (
    <section className="panel order-signed-card" data-testid="order-signed" aria-label="Signed orders">
      {orders.map((o) => {
        const { readback } = readbackFor(
          { draftRef: o.draftRef, subjectHash: o.approval.body.subject_hash, signed: true },
          receiptsByHash,
          context,
        );
        const ehr = readback?.resource ?? readback?.order;
        return (
          <div key={o.orderKey} className="order-signed-row" data-order-key={o.orderKey}>
            <span className="order-signed-badge">Order Signed</span>
            <strong className="order-signed-display">{readable(o.display)}</strong>
            {ehr?.status && <span className="metadata">EHR order {humanize(ehr.status)}</span>}
          </div>
        );
      })}
    </section>
  );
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
      {(!eligible || (!gate && !signed)) && <p role="alert">Draft details changed. Review the source order.</p>}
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
