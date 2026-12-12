import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { EMS_SUMMARY_CARD, SN_EMERGENCY_NOW } from "../../shared";
import {
  api,
  humanize,
  isCat1Thread,
  isTerminalClosed,
  personas,
  reason,
  RequestFailure,
  type Gate,
  type Message,
} from "./api";
import {
  approveDisclosure,
  disclosureRequest,
  eligibleProposal,
  guidelineOrderset,
  signOrder,
  type ActionResult,
  type DisclosureRequest,
} from "./approvals";
import { RADIOLOGIST } from "./cases";
import { ClinicalText } from "./ClinicalText";
import { readable } from "./evidence";
import { OrderSignedReceipts } from "./OrderCard";
import { chooseOption, isSigningCard, OptionCard, recommendedOrder, SignOrderFollow, type PolicyPreset } from "./OptionCards";
import { receiptGate } from "./receiptGate";
import { useVerifiedReceipt } from "./receiptVerification";
import { useFeed, useThreadSocket } from "./sync";
import {
  answerTo,
  draftOnly,
  engineLabel,
  engineOf,
  isBreakthrough,
  isTimerChurn,
  LANES,
  laneOf,
  loadTraces,
  loadWire,
  logCourseCorrection,
  nearMisses,
  openProposals,
  optionsOf,
  patientEngaged,
  postInterject,
  reportedLabel,
  SIDE_LABEL,
  sideOf,
  targetOf,
  type Lane,
  type NearMisses,
  type ProposalOption,
  type Side,
  type TraceSnapshot,
  type WireSnapshot,
} from "./wire";

export type ReadingMode = "reading" | "between";

export interface WireStats {
  threadId: string;
  exchangeIds: string[];
  held: number;
  unread: number;
  patientLive: boolean;
  patientEnrolled: boolean;
  closed: boolean;
  breakthroughId?: string;
}

type NoteSender = "provider" | "rad";
const NOTE_SENDERS: readonly { id: NoteSender; label: string }[] = [
  { id: "provider", label: "Provider" },
  { id: "rad", label: "Radiologist" },
];

// The forgotten-documentation prompt's verbal option records a human radiologist communication.
const FORGOTTEN_DOC = "forgotten_doc";
const VERBAL_CONSULT_OPTION = "Log a verbal consultation";

function isVerbalConsult(proposal: Message, option: ProposalOption) {
  const details = proposal.body.details;
  const kind = details && typeof details === "object" ? details.prompt_kind : undefined;
  return kind === FORGOTTEN_DOC && (option.label === VERBAL_CONSULT_OPTION || option.slot === "b");
}

interface Props {
  threadId: string;
  caseLabel: string;
  token: string;
  tokenFor: (side: Side) => Promise<string>;
  mode: ReadingMode;
  casesRead: number;
  exchanges: number;
  display: "inline" | "drawer";
  open: boolean;
  canDock: boolean;
  onCollapse: () => void;
  onDock: () => void;
  policy: PolicyPreset;
  onPolicy?: (preset: PolicyPreset) => void;
  onStats: (stats: WireStats) => void;
  onStatus: (text: string, error?: boolean) => void;
  demoMode?: string;
}

const HUMAN_LABEL: Record<Side, string> = {
  rad: "Radiologist",
  tech: "Technologist",
  provider: "Ordering clinician",
  scheduler: "Scheduler",
  patient: "Patient",
  system: "Hilum network",
};

// One group chat: each agent speaks for a named clinical role, so its header says both.
const AGENT_LABEL: Partial<Record<Side, string>> = {
  rad: "Radiologist (Hilum Agent · Dr. Marcus Chen)",
  tech: "Technologist (Hilum Agent · Morgan Diaz)",
  provider: "Provider (Hilum Agent · Dr. Elena Rostova)",
  scheduler: "Scheduler (Hilum Agent · Taylor Brooks)",
};

// Demo sign-ins carry no display name on the envelope, so known human participants map to their names.
const HUMAN_NAMES = new Map<string, string>([
  [RADIOLOGIST.participant_id, `${RADIOLOGIST.name}, ${RADIOLOGIST.credential}`],
  ...personas.map((p): [string, string] => [p.participant_id, p.name + (p.credential ? ", " + p.credential : "")]),
]);

export function senderLabel(m: Message) {
  const side = sideOf(m.sender.role);
  if (m.sender.actor_type === "system" || !side) return "Hilum network";
  if (m.sender.actor_type === "agent") return AGENT_LABEL[side] ?? SIDE_LABEL[side] + " agent";
  const name = HUMAN_NAMES.get(m.sender.participant_id);
  return name ? `${name} · ${HUMAN_LABEL[side]}` : HUMAN_LABEL[side];
}

// Lane filters are a developer view; the clinical stage shows one unified group chat.
function devView() {
  return typeof location !== "undefined" && new URLSearchParams(location.search).get("dev") === "1";
}
// Back-to-back replies land one at a time so the audience can follow the exchange.
export const REVEAL_MS = 650;

// Approved wording only: the care-team receipt and the patient's emergency screen title.
const SAFETY_NET_TEXT = `Safety net · ${EMS_SUMMARY_CARD.field_templates.care_team_alert_receipt} · Patient shown: ${SN_EMERGENCY_NOW.title}`;

// A patient-instruction approval request with no matching approval yet is a draft the patient has not seen.
export const DRAFT_INSTRUCTION_HEADER = "Draft Patient Instruction -- Awaiting Clinician Approval";
export function isDraftInstruction(m: Message, events: Message[]) {
  return (
    m.type === "approval_request" &&
    m.body.gate_type === "patient_instruction" &&
    !events.some(
      (a) =>
        a.type === "approval" &&
        a.sender.actor_type === "human" &&
        a.body.decision === "approved" &&
        a.body.gate_type === "patient_instruction" &&
        a.body.target_id === m.body.target_id &&
        a.body.subject_hash === m.body.subject_hash,
    )
  );
}

function bodyText(m: Message): string {
  const b = m.body;
  if (m.type === "safety_net") return SAFETY_NET_TEXT;
  const reported = reportedLabel(m);
  if (reported) return reported;
  if (m.type === "status") {
    const note = (b.note ?? b.summary)?.replace(/^milestone:\S+\s*--\s*/, "");
    return [humanize(b.code ?? "status", true), note].filter(Boolean).join(" · ");
  }
  if (m.type === "approval") return `${humanize(b.decision ?? "decision", true)} · ${humanize(b.gate_type ?? "", false)}`;
  if (m.type === "order_draft") return "Order proposal · " + (b.display ?? humanize(b.order_key ?? "order"));
  const raw =
    b.text ??
    b.summary ??
    b.note ??
    b.rendered_text ??
    b.display ??
    (typeof b.details === "string" ? b.details : undefined) ??
    humanize(m.type, true);
  return raw;
}

// An open disclosure gate bound to its verified approval_request: verbatim summary and digest.
export function DisclosureCard({
  gate,
  match,
  disabled,
  onApprove,
  className = "panel approval-card",
}: {
  gate: Gate;
  match: DisclosureRequest;
  disabled: boolean;
  onApprove: () => void;
  className?: string;
}) {
  const digest = gate.subject_hash ?? "";
  return (
    <section className={className + " disclosure-card"} data-testid="disclosure-gate">
      <div className="approval-head">
        <h3>Patient summary</h3>
        <span className="metadata digest-badge" title={digest}>
          Digest {digest.slice(0, 12)}
        </span>
      </div>
      <blockquote className="approval-section">{match.summary}</blockquote>
      <button
        type="button"
        className="primary block"
        data-testid="approve-disclosure"
        aria-label="Approve patient summary"
        disabled={disabled}
        onClick={onApprove}
      >
        Approve
      </button>
    </section>
  );
}

// Open disclosure gates that match a verified approval_request on the same digest.
export function disclosureCards(gates: Gate[], events: Message[], verified: Record<string, boolean>) {
  return gates.flatMap((gate) => {
    const match = disclosureRequest(events, gate, verified);
    return match ? [{ gate, match }] : [];
  });
}

function LockIcon() {
  return (
    <svg width="10" height="10" viewBox="0 0 16 16" aria-hidden="true">
      <path fill="currentColor" d="M4 7V5a4 4 0 1 1 8 0v2h1v8H3V7h1Zm2 0h4V5a2 2 0 1 0-4 0v2Z" />
    </svg>
  );
}

function clock(iso?: string) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

export function AgentWire(props: Props) {
  const { threadId, token, display, open, canDock, onCollapse, onDock, caseLabel } = props;
  return (
    <section
      className={"stage-wire is-" + display + (display === "drawer" && open ? " is-open" : "")}
      data-testid="stage-wire"
      aria-label="Clinical coordination feed"
    >
      <header className="wire-head">
        <div className="wire-title">
          <strong>Coordination feed</strong>
          <span className="wire-case">{caseLabel}</span>
        </div>
        <div className="wire-head-actions">
          {display === "drawer" && canDock && (
            <button type="button" className="wire-head-btn" onClick={onDock} title="Dock the feed along the bottom">
              Dock
            </button>
          )}
          <button
            type="button"
            className="wire-head-btn"
            onClick={onCollapse}
            title={display === "inline" ? "Collapse the feed to a side drawer" : "Close the feed"}
          >
            {display === "inline" ? "Collapse" : "Close"}
          </button>
        </div>
      </header>
      {threadId && token ? (
        <WireFeed key={threadId} {...props} />
      ) : (
        <p className="wire-empty">Waiting for the radiologist to send the finding from OpenPACS.</p>
      )}
    </section>
  );
}

function WireFeed({
  threadId,
  token,
  tokenFor,
  mode,
  casesRead,
  exchanges,
  display,
  open,
  policy,
  onPolicy,
  onStats,
  onStatus,
  demoMode,
}: Props) {
  const load = useCallback((signal: AbortSignal) => loadWire(threadId, token, signal), [threadId, token]);
  const feed = useFeed<WireSnapshot>(load, 3000);
  // Traces load on their own feed so a slow trace endpoint never holds back new messages.
  const loadTrace = useCallback((signal: AbortSignal) => loadTraces(threadId, token, signal), [threadId, token]);
  const traceFeed = useFeed<TraceSnapshot>(loadTrace, 3000);
  useThreadSocket(token, threadId, feed.refresh);
  const [lane, setLane] = useState<Lane>("all");
  const [busy, setBusy] = useState("");
  const [note, setNote] = useState("");
  const [sender, setSender] = useState<NoteSender>("provider");
  // EHR activation receipts returned by signing, keyed by subject hash, so the readback is never dropped.
  const [receiptsByHash, setReceiptsByHash] = useState<Record<string, ActionResult>>({});
  const dev = devView();
  const seen = useRef<Set<string> | null>(null);
  const visible = display === "inline" || open;
  const listRef = useRef<HTMLOListElement>(null);

  const snapshot = feed.data;
  const traces = traceFeed.data;
  const events = snapshot?.messages ?? [];
  const byId = useMemo(() => new Map(events.map((m) => [m.message_id, m])), [events]);
  const thread = snapshot?.thread;
  const receipt = thread ? receiptGate(thread, events) : undefined;
  const receiptAck = receipt?.ack && !receipt.pending ? receipt.ack : "";
  const receiptCategory: 1 | 2 | 3 = receipt?.gate?.category ?? (thread?.category ?? 1);
  const { verified: verifiedAck, receiptCheck } = useVerifiedReceipt(threadId, receiptAck, token, receiptCategory);
  const ackVerified = Boolean(receiptAck && verifiedAck === receiptAck);
  const critical = Boolean(thread && isCat1Thread(thread));
  const stale = Boolean(feed.error);
  const open_ = useMemo(() => openProposals(events), [events]);
  // Non-emergent radiology choices wait for a pause between studies. Cat 1 always breaks through.
  const bufferable = (m: Message) => !critical && !isBreakthrough(m) && targetOf(m, byId) === "rad";
  const pinned = open_.filter(bufferable);
  const held = mode === "reading" ? pinned.length : 0;
  const breakthrough = events.filter((m) => isBreakthrough(m) || (critical && m.type === "finding")).at(-1);
  // Once a human acknowledges every critical receipt obligation, or the thread terminally closes, it stops interrupting.
  // An EXPIRED Category 1 thread stays open and actionable until acknowledged.
  const pendingCat1Receipt = Boolean(
    receipt?.pending && (receipt.gate?.category === 1 || receipt.gate?.gate_type === "safety_net_ack"),
  );
  const closed = Boolean(thread && isTerminalClosed(thread) && !(thread.state === "EXPIRED" && pendingCat1Receipt));
  const readOnly = closed || stale;
  const breakthroughAcked =
    Boolean(breakthrough) &&
    !thread?.open_gates.some((g) => g.target_id === breakthrough!.message_id) &&
    events.some(
      (m) =>
        m.type === "status" &&
        m.body.code === "acknowledged" &&
        m.sender.actor_type === "human" &&
        (m.body.target_message_id ?? m.in_reply_to) === breakthrough!.message_id,
    );
  const acknowledged = breakthroughAcked && !pendingCat1Receipt;
  const breakthroughActive = Boolean(breakthrough) && !closed && !acknowledged;
  const agentIds = events
    .filter((m) => m.sender.actor_type === "agent" && laneOf(m, byId) !== "clinician-patient")
    .map((m) => m.message_id);

  // Paced reveal: history on the first snapshot shows at once. Later arrivals show one at a time,
  // REVEAL_MS apart, except Cat 1 and safety-net traffic, which always shows immediately.
  const revealed = useRef<Set<string> | null>(null);
  const revealQueue = useRef<string[]>([]);
  const revealTimer = useRef<number>();
  const [, setRevealTick] = useState(0);
  if (snapshot && revealed.current === null) revealed.current = new Set(events.map((m) => m.message_id));
  const pumpReveal = useCallback(() => {
    if (revealTimer.current !== undefined) return;
    const next = revealQueue.current.shift();
    if (next === undefined) return;
    revealed.current?.add(next);
    setRevealTick((n) => n + 1);
    revealTimer.current = window.setTimeout(() => {
      revealTimer.current = undefined;
      pumpReveal();
    }, REVEAL_MS);
  }, []);
  useEffect(() => {
    const shownIds = revealed.current;
    if (!shownIds) return;
    let urgent = false;
    for (const m of events) {
      if (shownIds.has(m.message_id) || revealQueue.current.includes(m.message_id)) continue;
      if (isBreakthrough(m) || (critical && m.type === "finding")) {
        shownIds.add(m.message_id);
        urgent = true;
      } else revealQueue.current.push(m.message_id);
    }
    if (urgent) setRevealTick((n) => n + 1);
    pumpReveal();
  }, [events, critical, pumpReveal]);
  useEffect(
    () => () => {
      window.clearTimeout(revealTimer.current);
      revealTimer.current = undefined;
      revealQueue.current = [];
    },
    [],
  );
  const isRevealed = (id: string) => Boolean(revealed.current?.has(id));

  // The read cursor advances only over messages that are actually on screen.
  if (snapshot && seen.current === null) seen.current = new Set(agentIds);
  if (visible && seen.current) for (const id of agentIds) if (isRevealed(id)) seen.current.add(id);
  const unread = seen.current ? agentIds.filter((id) => !seen.current!.has(id)).length : 0;
  const patientLive = patientEngaged(events);
  const patientEnrolled = Boolean(thread?.participants?.some((p) => p.role === "patient"));
  const activeBreakthroughId = breakthroughActive ? breakthrough?.message_id : undefined;
  // Cat 1 threads and breakthroughs interrupt by design, so they never count as handled in the background.
  const exchangeIds =
    critical || breakthroughActive
      ? []
      : events
          .filter((m) => m.sender.actor_type === "agent" && laneOf(m, byId) !== "clinician-patient" && !isBreakthrough(m))
          .map((m) => m.message_id);

  const statsKey = [
    exchangeIds.length,
    held,
    unread,
    patientLive,
    patientEnrolled,
    closed,
    activeBreakthroughId,
  ].join("|");
  useEffect(() => {
    if (!snapshot) return;
    onStats({
      threadId,
      exchangeIds,
      held,
      unread,
      patientLive,
      patientEnrolled,
      closed,
      breakthroughId: activeBreakthroughId,
    });
    // statsKey captures every reported value.
  }, [statsKey, threadId, snapshot !== undefined]);

  // The critical banner already shows the breakthrough text, so its plain bubble is not repeated.
  const bannerId =
    breakthrough && optionsOf(breakthrough).length === 0 && !isSigningCard(breakthrough)
      ? breakthrough.message_id
      : undefined;
  // Network timer bookkeeping is listed under System Health; the clinical feed shows it only in ?dev=1.
  const timers = events.filter(isTimerChurn);
  const shown = events.filter(
    (m) =>
      isRevealed(m.message_id) &&
      m.message_id !== bannerId &&
      (dev || !isTimerChurn(m)) &&
      (lane === "all" || laneOf(m, byId) === lane),
  );

  useEffect(() => {
    const el = listRef.current;
    if (el && visible) el.scrollTop = el.scrollHeight;
  }, [shown.length, lane, visible]);
  // Verified signatures are summarized once for the feed; a failed check stays on its own message.
  const signatureChecks = shown.map((m) => snapshot?.verified[m.message_id]);
  const verifiedCount = signatureChecks.filter((v) => v === true).length;
  const failedCount = signatureChecks.filter((v) => v === false).length;

  async function run(kind: string, work: () => Promise<string | void>) {
    if (busy || readOnly) return;
    setBusy(kind);
    try {
      const msg = await work();
      if (msg) onStatus(msg);
    } catch (e) {
      onStatus(reason(e), true);
    } finally {
      setBusy("");
      feed.refresh();
    }
  }

  const disclosures = thread ? disclosureCards(thread.open_gates, events, snapshot?.verified ?? {}) : [];
  const approve = (gate: Gate, match: DisclosureRequest) => () =>
    void run("disclosure:" + gate.target_id, async () => {
      await approveDisclosure(token, threadId, gate, match.summary, match.studyUid, match.sourceRefs);
    });

  const choose = (proposal: Message) => (option: ProposalOption) =>
    void run("choose:" + proposal.message_id, async () => {
      const target = targetOf(proposal, byId) ?? "provider";
      const result = await chooseOption({
        threadId,
        proposal,
        option,
        answerToken: await tokenFor(target),
        providerToken: token,
        orderset: thread ? guidelineOrderset(thread)?.orderset : undefined,
      });
      if (!isVerbalConsult(proposal, option)) return result;
      // A distinct human radiologist status. It is not an acknowledgment and does not close the thread.
      const radTok = tokenFor ? await tokenFor("rad") : token;
      await api("/v1/human/actions", radTok, {
        thread_id: threadId,
        action: "post",
        type: "status",
        visibility: { scope: "clinical_only" },
        idempotency_key: "verbal-consult:" + proposal.message_id,
        body: { code: "result_communicated", note: "rad_noted: Verbal consultation logged" },
      });
      return result;
    });

  function followUp(proposal: Message) {
    if (!thread || !snapshot) return undefined;
    if (!isSigningCard(proposal)) {
      const answer = answerTo(events, proposal);
      const key = answer && optionsOf(proposal).find((o) => o.label === answer.body.text)?.orderKey;
      const orderset = guidelineOrderset(thread)?.orderset;
      if (!key || !orderset || events.some((m) => m.type === "order_draft" && m.body.order_key === key)) return undefined;
      return (
        <div className="option-follow">
          <span className="muted">Awaiting the versioned order proposal.</span>
          <button
            type="button"
            className="wire-pill"
            disabled={Boolean(busy) || readOnly}
            onClick={() =>
              void run("draft:" + key, async () => {
                await draftOnly(token, threadId, orderset, key);
                return "Order proposal requested.";
              })
            }
          >
            Prepare order proposal
          </button>
        </div>
      );
    }
    const bound = recommendedOrder(proposal, events, thread.open_gates, snapshot.orderHashes, snapshot.signedOrders ?? []);
    if (!bound) return undefined;
    const { key: orderKey, state } = bound;
    const draftVerified = Boolean(state.draft && snapshot.verified[state.draft.message_id]);
    return (
      <SignOrderFollow
        orderKey={orderKey}
        state={state}
        ackReady={ackVerified}
        eligible={Boolean(draftVerified && state.draft && eligibleProposal(state.draft.body, orderKey))}
        busy={Boolean(busy) || readOnly}
        onSign={() =>
          void run("sign:" + orderKey, async () => {
            if (!ackVerified) throw new Error("Verified accountable receipt required before signing.");
            const body = state.draft?.body;
            if (!state.gate || !body || !draftVerified || !eligibleProposal(body, orderKey))
              throw new Error("Versioned proposal unavailable.");
            const receipt = await signOrder(token, threadId, state.gate, body);
            if (state.gate.subject_hash)
              setReceiptsByHash((prev) => ({ ...prev, [state.gate!.subject_hash!]: receipt }));
            return "Order approval submitted.";
          })
        }
      />
    );
  }

  async function submitNote(e: FormEvent) {
    e.preventDefault();
    const text = note.trim();
    if (!text || readOnly) return;
    await run("note", async () => {
      const asRad = sender === "rad";
      const auth = asRad ? await tokenFor("rad") : token;
      if (asRad) await postInterject(auth, threadId, text, "ordering_provider");
      else await postInterject(auth, threadId, text);
      setNote("");
      try {
        await logCourseCorrection(auth, threadId, asRad ? "radiologist" : "ordering_provider", text);
      } catch (err) {
        return "Note sent. Course-correction log unavailable: " + reason(err);
      }
      return "Note sent to the thread.";
    });
  }

  const pinnedIds = new Set(mode === "between" ? pinned.map((m) => m.message_id) : []);

  const signedOrders = snapshot?.signedOrders ?? [];
  const hasStatusStrip = Boolean(
    verifiedCount + failedCount > 0 || signedOrders.length > 0 || (mode === "reading" && held > 0),
  );

  return (
    <>
      <div className="wire-lanes" role="group" aria-label="Conversation lanes" hidden={!dev}>
        {LANES.map((l) => (
          <button
            key={l.id}
            type="button"
            className={"wire-pill" + (lane === l.id ? " is-active" : "")}
            aria-pressed={lane === l.id}
            onClick={() => setLane(l.id)}
          >
            {l.label}
          </button>
        ))}
      </div>
      {hasStatusStrip && (
        <div className="wire-status-strip">
          {verifiedCount + failedCount > 0 && (
            <p
              className={"wire-sig-summary" + (failedCount ? " has-failures" : "")}
              data-testid="wire-signature-summary"
            >
              <LockIcon />
              <span>
                {verifiedCount} of {verifiedCount + failedCount} signatures verified
              </span>
              {failedCount > 0 && <strong className="wire-sig-failed">{failedCount} not verified</strong>}
            </p>
          )}
          <OrderSignedReceipts orders={signedOrders} receiptsByHash={receiptsByHash} />
          {mode === "reading" && held > 0 && (
            <p className="wire-held" role="status">
              {held === 1 ? "1 radiology choice" : `${held} radiology choices`} held until you are between studies.
            </p>
          )}
        </div>
      )}
      {breakthrough && breakthroughActive && (
        <div className="wire-breakthrough" role="alert">
          <strong>Critical</strong>
          <span><ClinicalText text={readable(bodyText(breakthrough))} /></span>
        </div>
      )}
      {breakthrough && !breakthroughActive && (
        <div className="wire-breakthrough is-resolved" role="status">
          <strong>
            {closed
              ? "Critical · thread closed"
              : ackVerified
                ? "Critical · acknowledged"
                : receiptCheck?.error
                  ? "Critical · receipt unverified"
                  : "Critical · verifying receipt"}
          </strong>
          <span><ClinicalText text={readable(bodyText(breakthrough))} /></span>
        </div>
      )}
      {disclosures.map(({ gate, match }) => (
        <DisclosureCard
          key={gate.target_id + ":" + gate.subject_hash}
          className="wire-disclosure"
          gate={gate}
          match={match}
          disabled={Boolean(busy) || readOnly}
          onApprove={approve(gate, match)}
        />
      ))}
      {mode === "between" && pinned.length > 0 && (
        <div className="wire-reveal" data-testid="between-studies-reveal">
          <p className="wire-reveal-line">
            While you read {casesRead} {casesRead === 1 ? "case" : "cases"}, your agent completed {exchanges}{" "}
            {exchanges === 1 ? "exchange" : "exchanges"}.{" "}
            <span className="wire-followup">
              {pinned.length === 1 ? "Follow-up needed" : `${pinned.length} clicks needed`}
            </span>
            :
          </p>
          {pinned.map((p) => (
            <OptionCard
              key={p.message_id}
              proposal={p}
              busy={Boolean(busy)}
              disabled={readOnly}
              onChoose={choose(p)}
              policy={policy}
              onPolicy={readOnly ? undefined : onPolicy}
              followUp={followUp(p)}
            />
          ))}
        </div>
      )}
      {feed.error && snapshot && (
        <p className="stale-note" role="status" data-testid="wire-stale">
          Showing last update · reconnecting
        </p>
      )}
      {feed.error && !snapshot && (
        <p className="wire-error" role="alert">
          Feed update unavailable. {readable(feed.error)}
        </p>
      )}
      {snapshot?.verifyError && <p className="wire-error">Signature check unavailable. {snapshot.verifyError}</p>}
      <ol className="wire-list" ref={listRef} aria-live="polite">
        {!snapshot && !feed.error && <li className="wire-empty">Loading coordination feed...</li>}
        {snapshot && shown.length === 0 && <li className="wire-empty">No messages yet.</li>}
        {shown.map((m) => {
          const side = sideOf(m.sender.role) ?? "system";
          const to = targetOf(m, byId);
          const verified = snapshot?.verified[m.message_id];
          // Per-bubble model and latency details show only in the developer view (?dev=1).
          const engine = dev ? engineLabel(engineOf(m, traces?.traces.get(m.message_id)), demoMode) : undefined;
          const draftInstruction = isDraftInstruction(m, events);
          const isCard = optionsOf(m).length > 0 || isSigningCard(m);
          const mine = m.sender.actor_type === "human";
          return (
            <li
              key={m.message_id}
              className={
                "wire-msg side-" +
                side +
                (mine ? " is-human" : "") +
                (m.sender.actor_type === "agent" ? " is-agent" : "") +
                (m.sender.actor_type === "system" ? " is-system" : "") +
                (verified === false ? " is-unverified" : "")
              }
              data-lane={laneOf(m, byId) ?? "other"}
            >
              <div className="wire-msg-head">
                <span className="wire-sender">
                  {senderLabel(m)}
                  {to && to !== side && <span className="wire-to"> to {SIDE_LABEL[to]}</span>}
                </span>
                <time dateTime={m.created_at}>{clock(m.created_at)}</time>
              </div>
              {isCard && pinnedIds.has(m.message_id) ? (
                <p className="wire-bubble muted">Choice shown above.</p>
              ) : isCard ? (
                <OptionCard
                  proposal={m}
                  answer={answerTo(events, m)}
                  busy={Boolean(busy)}
                  disabled={readOnly}
                  held={mode === "reading" && bufferable(m) && !answerTo(events, m)}
                  onChoose={choose(m)}
                  policy={policy}
                  onPolicy={readOnly ? undefined : onPolicy}
                  followUp={followUp(m)}
                />
              ) : draftInstruction ? (
                <div className="wire-bubble wire-draft-instruction" data-testid="draft-patient-instruction">
                  <strong className="wire-draft-head">{DRAFT_INSTRUCTION_HEADER}</strong>
                  <p>
                    <ClinicalText text={readable(bodyText(m))} />
                  </p>
                </div>
              ) : (
                <p className="wire-bubble">
                  <ClinicalText text={readable(bodyText(m))} />
                </p>
              )}
              <div className="wire-meta">
                {verified === true && (
                  // A passing check collapses to a lock icon; the key details open on demand.
                  <details className="wire-sig">
                    <summary title="Show signature details">
                      <span className="wire-verified">
                        <LockIcon />
                        <span className="sr-only">Verified Signature</span>
                      </span>
                    </summary>
                    <span className="wire-sig-detail">Ed25519 · key {m.signature?.kid || "unlisted"}</span>
                  </details>
                )}
                {verified === false && (
                  <span className="wire-unverified">
                    <svg width="10" height="10" viewBox="0 0 16 16" aria-hidden="true">
                      <path fill="currentColor" d="M8 1 15 14H1L8 1Zm-1 5v4h2V6H7Zm0 5v2h2v-2H7Z" />
                    </svg>
                    Signature not verified
                  </span>
                )}
                {engine && <span className="wire-engine">{engine}</span>}
              </div>
            </li>
          );
        })}
      </ol>
      {traces?.traceError && <p className="wire-note muted">{traces.traceError}</p>}
      <div className="wire-foot">
        <form className="wire-interject" onSubmit={(e) => void submitNote(e)}>
          <div className="wire-lanes" role="group" aria-label="Post note as">
            {NOTE_SENDERS.map((s) => (
              <button
                key={s.id}
                type="button"
                className={"wire-pill" + (sender === s.id ? " is-active" : "")}
                aria-pressed={sender === s.id}
                onClick={() => setSender(s.id)}
              >
                {s.label}
              </button>
            ))}
          </div>
          <input
            type="text"
            aria-label="Direct note to thread"
            placeholder="Add context or redirect..."
            value={note}
            maxLength={2000}
            disabled={readOnly}
            onChange={(e) => setNote(e.target.value)}
          />
          <button type="submit" className="wire-send" disabled={readOnly || !note.trim() || Boolean(busy)}>
            Send
          </button>
        </form>
        <SystemHealth threadId={threadId} token={token} timers={timers} />
      </div>
    </>
  );
}

function SystemHealth({ threadId, token, timers }: { threadId: string; token: string; timers: Message[] }) {
  const [expanded, setExpanded] = useState(false);
  const [data, setData] = useState<NearMisses>();
  const [error, setError] = useState("");
  useEffect(() => {
    if (!expanded) return;
    const ctl = new AbortController();
    const refresh = () =>
      nearMisses(token, threadId, ctl.signal).then(
        (res) => {
          if (!ctl.signal.aborted) {
            setData(res);
            setError("");
          }
        },
        (e) => {
          if (ctl.signal.aborted) return;
          setError(
            e instanceof RequestFailure && e.status === 404 ? "Available in the demo profile only." : reason(e),
          );
        },
      );
    void refresh();
    const timer = window.setInterval(() => void refresh(), 8000);
    return () => {
      ctl.abort();
      window.clearInterval(timer);
    };
  }, [expanded, threadId, token]);
  const corrections = data?.entries.filter((e) => e.kind === "course_correction").length ?? 0;
  return (
    <details className="wire-health" onToggle={(e) => setExpanded(e.currentTarget.open)}>
      <summary>System Health &amp; Course-Corrections</summary>
      <div className="wire-health-body">
        {error && <p className="wire-error">{error}</p>}
        {data && (
          <>
            <p className="wire-health-line" data-testid="near-miss-summary">
              {data.runaway_loops_halted} runaway loops | {data.human_overrides_logged} human overrides logged
            </p>
            <p className="wire-health-sub">{corrections} course corrections on this case</p>
            <ul className="wire-health-list">
              {data.entries.slice(0, 5).map((e) => (
                <li key={e.id}>
                  <span className="wire-health-kind">{humanize(e.kind, true)}</span> <ClinicalText text={readable(e.summary)} />
                </li>
              ))}
            </ul>
          </>
        )}
        {!data && !error && <p className="wire-health-sub">Loading...</p>}
        {timers.length > 0 && (
          <>
            <p className="wire-health-sub">Escalation timers on this case</p>
            <ul className="wire-health-list" data-testid="system-timers">
              {timers.slice(-5).map((m) => (
                <li key={m.message_id}>
                  <span className="wire-health-kind">{clock(m.created_at)}</span> {readable(bodyText(m))}
                </li>
              ))}
            </ul>
          </>
        )}
      </div>
    </details>
  );
}
