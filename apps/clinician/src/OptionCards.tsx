import type { ReactNode } from "react";
import type { Message } from "./api";
import { readable } from "./evidence";
import {
  consultRadiology,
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
    label: "ACR Default",
    note: "48h awareness target. Radiology responsibility ends at verified referrer receipt.",
  },
  {
    id: "NY",
    label: "NY Preset",
    note: "48h awareness target. Radiology responsibility ends once the referrer is notified and the patient letter is queued.",
  },
  {
    id: "TX",
    label: "TX Preset",
    note: "48h awareness target. Referrer-led follow-up after verified referrer receipt.",
  },
];

export function asPolicyPreset(value: unknown): PolicyPreset | undefined {
  const v = String(value ?? "").trim().toUpperCase();
  return v === "ACR" || v === "NY" || v === "TX" ? v : undefined;
}

// Defaults are the synthetic Case D chart values (Leonard, SYN-MRN-000004, oncology line 555-0198).
const CALLBACK_DEFAULTS = {
  ordering_md: "Dr. Elena Rostova, MD",
  callback_phone: "555-0198",
  patient_name: "Leonard",
  patient_mrn: "SYN-MRN-000004",
  callback_window: "1:00-3:00 PM CT",
};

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

// One click records the human answer verbatim. A consult option asks the ordering agent to reach
// Radiology; a protocol option with an order key prepares only that order. Signing stays separate.
export async function chooseOption({ threadId, proposal, option, answerToken, providerToken, orderset }: ChooseArgs) {
  await postAnswer(answerToken, threadId, proposal, option.label);
  try {
    if (isConsultOption(option.label)) {
      await consultRadiology(providerToken, threadId, proposal);
      return "Answer recorded. Radiology consult requested.";
    }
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

export function cardTitle(proposal: Message) {
  const kind = text(detailsOf(proposal), "prompt_kind");
  if (kind === "scheduler_slot_preauth") return "Scheduling & Pre-Auth Readiness";
  if (kind === "cancer_3b_callback") return "Callback Reminder";
  if (/protocol/i.test(kind) || optionsOf(proposal).some((o) => o.orderKey)) return "Protocol choice";
  return "One-click decision";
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
            <dd>{text(details, "ordering_md", CALLBACK_DEFAULTS.ordering_md)}</dd>
          </div>
          <div>
            <dt>Direct line</dt>
            <dd className="nowrap">{text(details, "callback_phone", CALLBACK_DEFAULTS.callback_phone)}</dd>
          </div>
          <div>
            <dt>Patient</dt>
            <dd>
              {text(details, "patient_name", CALLBACK_DEFAULTS.patient_name)} ·{" "}
              <span className="nowrap">{text(details, "patient_mrn", CALLBACK_DEFAULTS.patient_mrn)}</span>
            </dd>
          </div>
          <div>
            <dt>Callback window</dt>
            <dd className="nowrap">{text(details, "callback_window", CALLBACK_DEFAULTS.callback_window)}</dd>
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
                  <dd>{readable(String(v))}</dd>
                </div>
              ))}
          </dl>
          <div className="policy-preset">
            <span className="policy-preset-label">Institutional policy preset</span>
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
      {chosen ? (
        <p className="option-card-answered" role="status">
          Chosen · {readable(chosen)}
        </p>
      ) : held ? (
        <p className="option-card-held">Held until you are between studies.</p>
      ) : (
        <div className="option-card-actions" role="group" aria-label="One-click options">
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
        </div>
      )}
      {followUp}
    </article>
  );
}
