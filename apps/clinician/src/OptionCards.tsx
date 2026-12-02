import { useState, type FormEvent, type ReactNode } from "react";
import type { Gate, Message } from "./api";
import { readable } from "./evidence";
import type { SignedOrder } from "./approvals";
import { orderState, type OrderState } from "./OrderCard";
import {
  detailsOf,
  draftOnly,
  isConsultOption,
  optionsOf,
  postAnswer,
  SIDE_LABEL,
  sideOf,
  type Details,
  type ProposalOption,
} from "./wire";

export type PolicyPreset = "ACR" | "NY" | "TX";

// Mirrors config/institution.yaml incidental_followup_presets. Institutional policy, not clinical advice.
export const POLICY_PRESETS: readonly { id: PolicyPreset; label: string; note: string }[] = [
  {
    id: "ACR",
    label: "ACR Default (Referrer Receipt)",
    note: "Illustrative institutional policy preset (48h target). Radiology duty ends at verified referrer receipt; ordering clinic + Care Navigator coordinate scheduling once signed.",
  },
  {
    id: "NY",
    label: "Dual-Notice Safety-Net (Illustrative)",
    note: "Illustrative institutional policy preset (48h target). Referrer notice, direct patient letter queued, and safety-net scheduling tracking.",
  },
  {
    id: "TX",
    label: "Referrer-Led Follow-Up (Illustrative)",
    note: "Illustrative institutional policy preset (48h target). Referrer-owned follow-up after verified referrer receipt.",
  },
];

export function asPolicyPreset(value: unknown): PolicyPreset | undefined {
  const v = String(value ?? "").trim().toUpperCase();
  return v === "ACR" || v === "NY" || v === "TX" ? v : undefined;
}

// Missing chart fields stay visibly missing; the card never fills in identity.
const NOT_PROVIDED = "Not provided";
const SIGN_RECOMMENDED_ORDER = "provider_sign_recommended_order";

const RESERVED_DETAIL = /^(prompt_kind|option_[abc]|order_key_[abc]|recommended|policy_preset|fov_roadmap_note|orderset)$/;

function text(details: Details, key: string, fallback = "") {
  const v = details[key];
  return typeof v === "string" && v.trim() ? v.trim() : typeof v === "number" ? String(v) : fallback;
}

function humanKey(key: string) {
  const s = key.replace(/[_.-]+/g, " ").trim();
  return s.charAt(0).toUpperCase() + s.slice(1);
}

export interface ChooseArgs {
  threadId: string;
  proposal: Message;
  option: ProposalOption;
  answerToken: string;
  providerToken: string;
  orderset?: string;
}

// One click records the human answer verbatim. The ordering agent starts the Radiology consult from
// that signed answer; a protocol option with an order key prepares only that order. Signing stays separate.
export async function chooseOption({ threadId, proposal, option, answerToken, providerToken, orderset }: ChooseArgs) {
  if (isSigningCard(proposal)) throw new Error("Versioned proposal unavailable.");
  await postAnswer(answerToken, threadId, proposal, option.label);
  if (isConsultOption(option.label)) return "Answer recorded. Radiology consult requested.";
  try {
    const set = text(detailsOf(proposal), "orderset") || orderset;
    if (option.orderKey && set) {
      await draftOnly(providerToken, threadId, set, option.orderKey);
      return "Answer recorded. Order proposal prepared for signature.";
    }
  } catch (e) {
    throw new Error("Answer recorded, but the follow-up request failed: " + (e instanceof Error ? e.message : "unavailable"));
  }
  return "Answer recorded.";
}

export function isSigningCard(proposal: Message) {
  return proposal.type === "proposal" && (
    proposal.body.proposal_type === SIGN_RECOMMENDED_ORDER ||
    detailsOf(proposal).prompt_kind === SIGN_RECOMMENDED_ORDER ||
    optionsOf(proposal).some((o) => o.label.toLowerCase() === "sign order")
  );
}

export function recommendedOrder(
  proposal: Message, events: Message[], gates: Gate[], hashes: Record<string, string>, signedOrders: SignedOrder[],
) {
  const { prompt_kind, target_id, recommended_order_key, order_key_a, gate_type, subject_hash, fhir_draft_ref } =
    detailsOf(proposal);
  if (
    proposal.type !== "proposal" || (proposal.body.proposal_type ?? prompt_kind) !== SIGN_RECOMMENDED_ORDER ||
    (prompt_kind !== undefined && prompt_kind !== SIGN_RECOMMENDED_ORDER) ||
    proposal.sender.role !== "ordering_provider" || proposal.sender.actor_type !== "agent" ||
    typeof target_id !== "string" || !target_id || target_id !== order_key_a || target_id !== recommended_order_key ||
    gate_type !== "order_draft" || typeof subject_hash !== "string" || !/^[0-9a-f]{64}$/.test(subject_hash) ||
    typeof fhir_draft_ref !== "string" || !/^ServiceRequest\/[\w.-]+\/_history\/[\w.-]+$/.test(fhir_draft_ref)
  ) return undefined;
  const state = orderState(target_id, events, signedOrders, gates, hashes[target_id], { subject_hash, fhir_draft_ref });
  return state.gate || state.signed ? { key: target_id, state } : undefined;
}

// Gate-bound order follow-up shared by the coordination feed and the clinician case mirror.
export function SignOrderFollow({
  orderKey,
  state,
  ackReady,
  eligible,
  busy,
  onSign,
}: {
  orderKey: string;
  state: OrderState;
  ackReady: boolean;
  eligible: boolean;
  busy: boolean;
  onSign: () => void;
}) {
  if (!state.draft) return null;
  const display = state.draft.body.display;
  const orderName = display ? readable(display) : humanKey(orderKey);
  if (state.signed && !state.gate) return <p className="option-follow success">Signed order · {orderName}</p>;
  return (
    <div className="option-follow">
      <span>{orderName}</span>
      {!ackReady && <span className="muted">Acknowledge receipt in the clinician view first.</span>}
      <button
        type="button"
        className="option-sign"
        disabled={busy || !ackReady || !state.gate || !eligible}
        onClick={onSign}
      >
        Sign order
      </button>
    </div>
  );
}

// Protocol cards accept a typed request when none of the offered protocols fits.
const CUSTOM_PROTOCOL_KINDS = new Set(["incidental_provider", "incidental_rad_protocol"]);
export const OTHER_PREFIX = "Other: ";

export function acceptsCustomProtocol(proposal: Message) {
  return CUSTOM_PROTOCOL_KINDS.has(text(detailsOf(proposal), "prompt_kind")) && !isSigningCard(proposal);
}

function OtherProtocol({ disabled, onSubmit }: { disabled: boolean; onSubmit: (label: string) => void }) {
  const [open, setOpen] = useState(false);
  const [request, setRequest] = useState("");
  const trimmed = request.trim();
  function submit(e: FormEvent) {
    e.preventDefault();
    if (!trimmed || disabled) return;
    onSubmit(OTHER_PREFIX + trimmed);
  }
  return (
    <div className="option-other">
      <button
        type="button"
        className="option-btn option-other-toggle"
        data-testid="option-other-toggle"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
      >
        <span className="option-label">Other...</span>
      </button>
      {open && (
        <form className="option-other-form" onSubmit={submit}>
          <input
            type="text"
            aria-label="Custom protocol request"
            placeholder="e.g., Non-contrast adrenal MRI in 6 months"
            value={request}
            maxLength={500}
            disabled={disabled}
            onChange={(e) => setRequest(e.target.value)}
          />
          <button type="submit" className="option-sign" disabled={disabled || !trimmed}>
            Submit protocol
          </button>
        </form>
      )}
    </div>
  );
}

export function cardTitle(proposal: Message) {
  const kind = text(detailsOf(proposal), "prompt_kind");
  if (kind === "scheduler_slot_preauth") return "Scheduling & Pre-Auth Readiness";
  if (kind === "cancer_3b_callback") return "Callback Reminder";
  if (/protocol/i.test(kind) || optionsOf(proposal).some((o) => o.orderKey)) return "Protocol choice";
  return "Recommended action";
}

export function OptionCard({
  proposal,
  answer,
  busy,
  disabled,
  onChoose,
  policy,
  onPolicy,
  followUp,
  held,
}: {
  proposal: Message;
  answer?: Message;
  busy: boolean;
  disabled?: boolean;
  onChoose: (option: ProposalOption) => void;
  policy?: PolicyPreset;
  onPolicy?: (preset: PolicyPreset) => void;
  followUp?: ReactNode;
  held?: boolean;
}) {
  const details = detailsOf(proposal);
  const kind = text(details, "prompt_kind");
  const options = optionsOf(proposal);
  const from = SIDE_LABEL[sideOf(proposal.sender.role) ?? "system"];
  const summary = proposal.body.summary ? readable(proposal.body.summary) : "";
  const activePolicy = policy ?? asPolicyPreset(details.policy_preset) ?? "ACR";
  const chosen = answer?.body.text;
  // A sign card shows the gate-bound signature directly; an answer button would sign nothing.
  const signInPlace = isSigningCard(proposal);
  return (
    <article
      className={"option-card" + (kind ? " kind-" + kind.replace(/[^a-z0-9_-]/gi, "") : "") + (held ? " is-held" : "")}
      data-testid="option-card"
      data-prompt-kind={kind || undefined}
    >
      <header className="option-card-head">
        <strong>{cardTitle(proposal)}</strong>
        <span className="option-card-from">{proposal.sender.actor_type === "agent" ? `From ${from} agent` : `From ${from}`}</span>
      </header>
      {kind === "cancer_3b_callback" ? (
        <dl className="callback-card" data-testid="callback-reminder-card">
          <div>
            <dt>Ordering MD</dt>
            <dd>{text(details, "ordering_md", NOT_PROVIDED)}</dd>
          </div>
          <div>
            <dt>Direct line</dt>
            <dd className="nowrap">{text(details, "callback_phone", NOT_PROVIDED)}</dd>
          </div>
          <div>
            <dt>Patient</dt>
            <dd>
              {text(details, "patient_name", NOT_PROVIDED)} ·{" "}
              <span className="nowrap">{text(details, "patient_mrn", NOT_PROVIDED)}</span>
            </dd>
          </div>
          <div>
            <dt>Callback window</dt>
            <dd className="nowrap">{text(details, "callback_window", NOT_PROVIDED)}</dd>
          </div>
        </dl>
      ) : null}
      {summary && <p className={kind === "cancer_3b_callback" ? "callback-summary" : "option-card-summary"}>{summary}</p>}
      {kind === "scheduler_slot_preauth" && (
        <div className="scheduler-card" data-testid="scheduler-preauth-card">
          <dl>
            {Object.entries(details)
              .filter(([k, v]) => !RESERVED_DETAIL.test(k) && String(v).trim())
              .map(([k, v]) => (
                <div key={k}>
                  <dt>{humanKey(k)}</dt>
                  <dd>{readable(String(v).replace(/\b([a-z]+(?:_[a-z]+)+)\b/g, (s) => s.replaceAll("_", " ")))}</dd>
                </div>
              ))}
          </dl>
          <div className="policy-preset">
            <span className="policy-preset-label">Illustrative institutional policy preset</span>
            <div className="policy-preset-pills" role="group" aria-label="Institutional policy preset">
              {POLICY_PRESETS.map((p) => (
                <button
                  key={p.id}
                  type="button"
                  className={"wire-pill" + (activePolicy === p.id ? " is-active" : "")}
                  aria-pressed={activePolicy === p.id}
                  disabled={!onPolicy}
                  onClick={() => onPolicy?.(p.id)}
                >
                  {p.label}
                </button>
              ))}
            </div>
            <p className="policy-preset-note">{POLICY_PRESETS.find((p) => p.id === activePolicy)?.note}</p>
          </div>
          <div className="fov-roadmap">
            <strong>Future Optimization Roadmap: Same-Day FOV Exam Consolidation</strong>
            <p>
              {text(details, "fov_roadmap_note") ? readable(text(details, "fov_roadmap_note")) : "Not yet proposed for this case."}
            </p>
          </div>
        </div>
      )}
      {signInPlace ? (
        followUp ?? <p className="option-follow muted" role="status">Draft details changed. Review the source order.</p>
      ) : chosen ? (
        <p className="option-card-answered" role="status">
          Chosen · {readable(chosen)}
        </p>
      ) : held ? (
        <p className="option-card-held">Held until you are between studies.</p>
      ) : (
        <div className="option-card-actions" role="group" aria-label="Recommended actions">
          {options.map((o, i) => (
            <button
              key={o.slot}
              type="button"
              className={"option-btn" + (o.recommended ? " is-recommended" : "")}
              disabled={busy || disabled}
              onClick={() => onChoose(o)}
            >
              <span className="option-num">{i + 1}.</span>
              <span className="option-label">{readable(o.label)}</span>
              {o.recommended && <span className="option-rec">Recommended</span>}
            </button>
          ))}
          {acceptsCustomProtocol(proposal) && (
            <OtherProtocol
              disabled={busy || Boolean(disabled)}
              onSubmit={(label) => onChoose({ slot: "other", label, recommended: false })}
            />
          )}
        </div>
      )}
      {!signInPlace && followUp}
    </article>
  );
}
