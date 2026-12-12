import { humanize, type Gate, type Message, type Readback } from "./api";
import { eligibleProposal, type ActionResult, type SignedOrder } from "./approvals";
import { readable } from "./evidence";
import { basedOnDraft, orderVersion, ReadbackCard, readbackMatchesProposal, type ProposalExpectation } from "./ReadbackCard";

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
  signedOrders: SignedOrder[],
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
  const signed = signedOrders.some(o => o.draft.message_id === draft.message_id && o.approval.body.subject_hash === hash);
  return { draft, draftRef, subjectHash: hash, gate, signed };
}

export function readbackFor(state: OrderState, receiptsByHash: Record<string, ActionResult>, context?: Readback) {
  const receipt = state.subjectHash ? receiptsByHash[state.subjectHash] : undefined;
  const value = receipt?.ehr_readback;
  const version = receipt?.fhir_version_ref ?? orderVersion(value?.resource ?? value?.order);
  const readback = [value, context].find((r) => r && basedOnDraft(r.resource ?? r.order, state.draftRef, version));
  return { version, readback };
}

// What the EHR order must match for this draft: the shared proposal fields from the draft body.
export function proposalExpectation(
  draft: Message | undefined,
  draftRef: string,
  version?: string,
  patient?: string,
): ProposalExpectation {
  const body = draft?.body;
  const text = (v: unknown) => (typeof v === "string" && v ? v : undefined);
  return { draftRef, version, patient, code: text(body?.code), system: text(body?.system), priority: text(body?.priority) };
}

// Verified signed orders with their EHR activation readback when one is on hand (sign receipt or chart).
// "EHR order active" appears only when that readback matches the signed proposal itself.
export function OrderSignedReceipts({
  orders,
  receiptsByHash = {},
  context,
  patient,
}: {
  orders: SignedOrder[];
  receiptsByHash?: Record<string, ActionResult>;
  context?: Readback;
  patient?: string;
}) {
  if (!orders.length) return null;
  const latestByKey = new Map(orders.map(o => [o.orderKey, o]));
  return (
    <section className="panel order-signed-card" data-testid="order-signed" aria-label="Signed orders">
      {[...latestByKey.values()].map((o) => {
        const { version, readback } = readbackFor(
          { draftRef: o.draftRef, subjectHash: o.approval.body.subject_hash, signed: true },
          receiptsByHash,
          context,
        );
        const ehr = readback?.resource ?? readback?.order;
        const active = readbackMatchesProposal(ehr, proposalExpectation(o.draft, o.draftRef, version, patient));
        return (
          <div key={o.orderKey} className="order-signed-row" data-order-key={o.orderKey}>
            <span className="order-signed-badge">Order Signed</span>
            <strong className="order-signed-display">{readable(o.display)}</strong>
            {active ? (
              <span className="metadata">EHR order {humanize(ehr.status)}</span>
            ) : (
              ehr && <span className="metadata">EHR activation not confirmed</span>
            )}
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
  draftVerified = true,
  version,
  readback,
  patient,
  sign,
  open,
  secondaryAction = false,
  cautionHeading = "Order cautions",
}: {
  orderKey: string;
  state: OrderState;
  cautions: string[];
  interval?: string;
  disabled: boolean;
  ackReady: boolean;
  draftVerified?: boolean;
  version?: string;
  readback?: Readback;
  patient: string;
  sign: () => void;
  open: (ref: string) => void;
  secondaryAction?: boolean;
  cautionHeading?: string;
}) {
  const { draft, draftRef, gate, signed } = state;
  if (!draft) return null;
  const display = draft.body.display ? readable(draft.body.display) : "Order proposal";
  const eligible = draftVerified && eligibleProposal(draft.body, orderKey);
  const isSigned = signed && !gate;
  const highRisk = !isSigned && (secondaryAction || cautions.some((c) => /HIGH BLEEDING RISK/i.test(c)));
  const cardClass =
    "panel approval-card " + (isSigned ? "is-signed" : "is-draft-unsigned" + (highRisk ? " is-high-risk" : ""));
  const priority = draft.body.priority ?? "routine";
  const expected = proposalExpectation(draft, draftRef, version, patient);
  return (
    <section className={cardClass} data-testid={orderKey} data-order-state={isSigned ? "signed" : "draft"}>
      <div className="approval-head">
        <div className="approval-title-row">
          <h3>{display}</h3>
          <span
            className={"order-status-pill " + (isSigned ? "is-signed" : highRisk ? "is-draft-caution" : "is-draft")}
          >
            {isSigned ? "Signed order" : highRisk ? "Unsigned Draft" : "Draft order"}
          </span>
        </div>
        <span className="metadata">
          {!isSigned && highRisk ? `Draft order · Priority: ${priority}` : `Priority: ${priority}`}
        </span>
      </div>
      {interval && <p className="metadata">Follow-up interval · {interval}</p>}
      {cautions.length > 0 && (
        <div className={"approval-section cautions" + (highRisk ? " caution-callout" : "")} role="note">
          <strong className="caution-heading">
            {highRisk && <CautionIcon />}
            {cautionHeading}
          </strong>
          {cautions.map((c) => (
            <p key={c}>{readable(c)}</p>
          ))}
        </div>
      )}
      {(!eligible || (!gate && !signed)) && <p role="alert">Draft details changed. Review the source order.</p>}
      {(!signed || gate) && (
        <button
          className={secondaryAction ? "secondary block" : "primary block"}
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
          code={expected.code}
          system={expected.system}
          priority={expected.priority}
          open={open}
        />
      )}
    </section>
  );
}

function CautionIcon() {
  return (
    <svg className="order-caution-icon" width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <path fill="currentColor" d="M8 1 15 14H1L8 1Zm-1 5v4h2V6H7Zm0 5v2h2v-2H7Z" />
    </svg>
  );
}
