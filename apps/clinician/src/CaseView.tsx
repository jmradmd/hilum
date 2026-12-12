import { useCallback, useEffect, useRef, useState } from "react";
import {
  CLINICAL_STRINGS,
  ORDER_CAUTIONS,
  computeSubjectHash,
} from "../../shared";
import {
  ageSexOf,
  api,
  canReceive,
  CATEGORY_LABEL,
  clockUtc,
  displayPatientName,
  dobOf,
  heroPatient,
  humanize,
  isHero,
  isOpenThread,
  messages,
  mrnOf,
  providerPath,
  reason,
  threadPath,
  type ChartPatient,
  type Context,
  type Message,
  type Persona,
  type Thread,
} from "./api";
import {
  act,
  approveDisclosure,
  draftHashes,
  eligibleDraft,
  eligibleProposal,
  guidelineOrderset,
  instructionId,
  instructionSubject,
  ORDER_INTERVALS,
  sendInstruction,
  signOrder,
  verifiedSignedOrders,
  type ActionResult,
} from "./approvals";
import { STAGE_CASES } from "./cases";
import { OrderCard, OrderSignedReceipts, orderState, proposalExpectation, readbackFor } from "./OrderCard";
import { chooseOption, isSigningCard, OptionCard, recommendedOrder, SignOrderFollow, type PolicyPreset } from "./OptionCards";
import { AgentTraceDrawer } from "./AgentTraceDrawer";
import { ClinicalText } from "./ClinicalText";
import { readable } from "./evidence";
import { receiptGate } from "./receiptGate";
import { useVerifiedReceipt } from "./receiptVerification";
import { ReadbackCard, readbackMatchesProposal } from "./ReadbackCard";
import { Questions } from "./Questions";
import { DisclosureCard, disclosureCards } from "./AgentWire";
import { useFeed, useThreadSocket } from "./sync";
import { answerTo, optionsOf, targetOf, verifyAll } from "./wire";

type CaseTab = "alert" | "assistant" | "action";

const TABS: readonly [CaseTab, string][] = [
  ["alert", "Alert"],
  ["assistant", "Assistant"],
  ["action", "Action"],
];
const MODALITY_NAMES: Record<string, string> = {
  US: "Ultrasound",
  CT: "CT",
  CTA: "CT angiography",
  CTPA: "CT angiography",
  MR: "MRI",
  MRI: "MRI",
  CR: "Radiograph",
  DX: "Radiograph",
  XR: "Radiograph",
  MG: "Mammography",
  NM: "Nuclear medicine",
  PT: "PET",
};

function textField(source: unknown, key: string) {
  const value = source && typeof source === "object" ? (source as Record<string, unknown>)[key] : undefined;
  return typeof value === "string" ? value.trim() : "";
}

// The finding's own study description or modality code leads, then the synthetic case for this
// accession, then a neutral label.
function studyModality(accession: string, finding?: unknown) {
  const description = textField(finding, "study_description");
  if (description) return description;
  const code = textField(finding, "modality");
  if (code) return MODALITY_NAMES[code.toUpperCase()] ?? code;
  return STAGE_CASES.find((spec) => spec.accession === accession)?.study ?? "Imaging study";
}

const FINDING_HEADING: Record<1 | 2 | 3, string> = {
  1: "Critical imaging finding",
  2: "Urgent imaging finding",
  3: "Follow-up imaging finding",
};

// Case D is a comparison study: follow-up is coordinated after receipt, not from an orderset.
const COMPARISON_FOLLOWUP_ACCESSIONS = new Set(["SYN-ACC-D002"]);

// Which accountable receipt this case needs, and the acknowledgment (if any) that answers it.
function receiptStatus(thread: Thread, events: Message[], received?: { target: string; id: string }) {
  const safety = events.filter((m) => m.type === "safety_net").at(-1);
  const safetyGate = thread.open_gates
    .filter((g) => g.gate_type.includes("safety_net") || (g.category === 1 && g.gate_type.includes("ack")))
    .at(-1);
  const emergency = Boolean(safetyGate || safety || thread.category === 1);
  const cat = emergency ? 1 : thread.category;
  const receipt = receiptGate(thread, events);
  const gate = receipt.gate;
  const target = gate?.target_id;
  const ackId = receipt.ack ?? (received?.target === target ? received?.id : undefined);
  const needsAck = receipt.pending;
  // The receipt shown (and verified) on the Alert tab.
  const shown = ackId && (!needsAck || ackId === received?.id) ? ackId : "";
  return { safety, safetyGate, emergency, cat, gate, target, ackId, needsAck, shown, category: gate?.category ?? cat };
}

type Props = {
  id: string;
  token: string;
  persona: Persona;
  offline: boolean;
  onProvenance: (model?: string, fallback?: boolean) => void;
  // Inbox patient row, so the header shows demographics before the chart context resolves.
  initialPatient?: ChartPatient;
  focusRequest?: number;
};
export function CaseView({ id, token, persona, offline, onProvenance, initialPatient, focusRequest = 0 }: Props) {
  const load = useCallback(
    async (signal: AbortSignal) => {
      const [thread, events] = await Promise.all([
        api<Thread>(threadPath(id), token, undefined, signal),
        messages(id, token, signal),
      ]);
      if (
        thread.thread_id !== id ||
        !Array.isArray(thread.open_gates) ||
        !Array.isArray(thread.participants)
      )
        throw new Error("Case details unavailable.");
      // Subject hash of the latest proposal for every order key on this thread.
      const latest = new Map<string, (typeof events)[number]>();
      for (const m of events)
        if (m.type === "order_draft" && m.body.order_key) latest.set(m.body.order_key, m);
      const orderHashes: Record<string, string> = {};
      for (const [key, m] of latest) orderHashes[key] = await computeSubjectHash(m.body);
      // Only a signature-verified disclosure request can back an approval card, and only a verified
      // order approval bound to a verified order draft reads as a signed order.
      // The radiologist's companion question carries the disclosure subject, so it is verified too,
      // exactly as the coordination feed does.
      const requests = events.filter(
        (m) =>
          (m.type === "approval_request" && m.body.gate_type === "disclosure") ||
          (m.type === "question" && m.sender.role === "radiologist") ||
          m.type === "order_draft" ||
          (m.type === "approval" && m.body.gate_type === "order_draft"),
      );
      let verified: Record<string, boolean> = {},
        verifyError = "";
      if (requests.length)
        try {
          verified = await verifyAll(requests, token, signal);
        } catch (e) {
          if (signal.aborted) throw e;
          verifyError = reason(e);
        }
      const signedOrders = verifiedSignedOrders(events, await draftHashes(events), verified);
      return { thread, events, orderHashes, orderHash: orderHashes.cta_pe, verified, verifyError, signedOrders };
    },
    [id, token],
  );
  const loadContext = useCallback(
    (s: AbortSignal) => api<Context>(providerPath(id) + "/context", token, undefined, s),
    [id, token],
  );
  // The chart context is heavy (FHIR read plus claims): poll it slowly, and refresh it when the
  // thread category, open gate count or verified order approvals change.
  const feed = useFeed(load),
    chart = useFeed(loadContext, 30000);
  useThreadSocket(token, id, feed.refresh);
  // A newly signed order (from this chart or the coordination feed) also refreshes the EHR readback.
  const approvalIds = feed.data?.signedOrders?.map(order => order.approval.message_id).join(",") ?? "";
  const chartKey = feed.data
    ? `${feed.data.thread.category}|${feed.data.thread.open_gates.length}|${approvalIds}`
    : "";
  const lastChartKey = useRef("");
  useEffect(() => {
    if (!chartKey) return;
    if (lastChartKey.current && lastChartKey.current !== chartKey) chart.refresh();
    lastChartKey.current = chartKey;
  }, [chartKey, chart.refresh]);
  useEffect(() => {
    const onFocus = () => chart.refresh();
    const onVisibility = () => {
      if (!document.hidden) chart.refresh();
    };
    window.addEventListener?.("focus", onFocus);
    document?.addEventListener?.("visibilitychange", onVisibility);
    return () => {
      window.removeEventListener?.("focus", onFocus);
      document?.removeEventListener?.("visibilitychange", onVisibility);
    };
  }, [chart.refresh]);
  const [tab, setTab] = useState<CaseTab>("alert");
  useEffect(() => {
    if (focusRequest) setTab("assistant");
  }, [focusRequest]);
  const [drawer, setDrawer] = useState<{ ref: string; detail?: string }>();
  const [processing, setProcessing] = useState(""),
    [error, setError] = useState("");
  const [received, setReceived] = useState<{ target: string; id: string }>();
  // Draft revision whose EHR readback card confirmed an active order matching the signed proposal.
  const [ehrConfirmedRef, setEhrConfirmedRef] = useState("");
  useEffect(() => {
    setEhrConfirmedRef("");
  }, [id]);
  const onCtaVerified = useCallback(
    (ref: string, ok: boolean) => setEhrConfirmedRef((prev) => (ok ? ref : prev === ref ? "" : prev)),
    [],
  );
  const [choiceNote, setChoiceNote] = useState("");
  const [policy, setPolicy] = useState<PolicyPreset>("ACR");
  // The subject digest covers both order_key and the versioned draft ref.
  const [receiptsByHash, setReceiptsByHash] = useState<Record<string, ActionResult>>({});
  const [expectedInstruction, setExpectedInstruction] = useState("");
  useEffect(() => {
    void computeSubjectHash(instructionSubject).then(setExpectedInstruction, (e) => setError(reason(e)));
  }, []);
  async function run(kind: string, work: () => Promise<void>) {
    if (processing) return;
    setProcessing(kind);
    setError("");
    try {
      await work();
    } catch (e) {
      setError(reason(e));
    } finally {
      setProcessing("");
      feed.refresh();
      chart.refresh();
    }
  }
  useEffect(() => {
    onProvenance(chart.data?.model, chart.data?.llm_chaos_offline);
  }, [chart.data?.model, chart.data?.llm_chaos_offline, onProvenance]);
  const prepareRequests = useRef(new Map<string, string>());
  const [prepareError, setPrepareError] = useState("");
  const snapshot = feed.data;
  const emergencyMessage = snapshot?.events.filter((m) => m.type === "safety_net").at(-1);
  const prepareEpisode =
    snapshot &&
    isHero(snapshot.thread) &&
    canReceive(persona) &&
    !feed.error &&
    emergencyMessage &&
    !snapshot.events
      .slice(snapshot.events.indexOf(emergencyMessage))
      .some((m) => m.type === "order_draft" && m.body.order_key === "cta_pe")
      ? emergencyMessage.message_id
      : undefined;
  const prepare = useCallback(
    async (episode: string, retry: boolean, orderset = "pe", only?: string[]) => {
      let requestId = prepareRequests.current.get(episode);
      if (requestId && !retry) return;
      if (!requestId) {
        requestId = crypto.randomUUID();
        prepareRequests.current.set(episode, requestId);
      }
      setPrepareError("");
      try {
        await api(providerPath(id) + "/draft-orders", token, {
          orderset,
          ...(only?.length ? { only } : {}),
          client_request_id: requestId,
        });
        feed.refresh();
      } catch (e) {
        setPrepareError(reason(e));
      }
    },
    [id, token, feed.refresh],
  );
  useEffect(() => {
    if (prepareEpisode) void prepare(prepareEpisode, false);
  }, [prepareEpisode, prepare]);
  const receiptView = snapshot ? receiptStatus(snapshot.thread, snapshot.events, received) : undefined;
  const receiptAck = receiptView?.shown ?? "";
  const receiptCategory = receiptView?.category ?? 1;
  const { receiptCheck, verified } = useVerifiedReceipt(id, receiptAck, token, receiptCategory);
  if (!feed.data) return <p role="status">{feed.error || "Loading case…"}</p>;
  const { thread, events, orderHash, orderHashes, verified: verifiedRequests, verifyError, signedOrders = [] } = feed.data;
  const context = chart.data;
  const finding = events.filter((m) => m.type === "finding").at(-1),
    gates = thread.open_gates;
  const { safety, safetyGate, emergency, cat, gate, target, ackId, needsAck } = receiptView!;
  const hero = isHero(thread),
    allowed = canReceive(persona),
    disabled = !allowed || Boolean(processing || feed.error);
  const active = Boolean(finding || safety || gate || gates.length);
  const episode = safetyGate?.target_id ?? safety?.message_id;
  const pe = hero && Boolean(episode);
  const episodeIndex = events.findIndex((m) => m.message_id === episode);
  const since = events.slice(Math.max(episodeIndex, 0));
  const instructionGate = gates.find(
    (g) =>
      g.gate_type === "patient_instruction" &&
      (g.target_id === instructionId || g.subject_hash === expectedInstruction),
  );
  const delivered = since.some(
    (m) => m.type === "patient_instruction" && m.body.subject_hash === expectedInstruction,
  );
  const instructionApproved = since.some(
    (m) =>
      m.type === "approval" &&
      m.body.gate_type === "patient_instruction" &&
      m.body.decision === "approved" &&
      m.body.subject_hash === expectedInstruction,
  );
  const cta = orderState("cta_pe", since, signedOrders, gates, orderHash);
  const { draft, draftRef, gate: orderGate, signed } = cta;
  const consult = orderState("anticoagulation_consult", since, signedOrders, gates, orderHashes.anticoagulation_consult);
  const guideline = hero ? undefined : guidelineOrderset(thread);
  // Selectively prepared orders (a chosen protocol) join the guideline set so each gets its own card.
  const draftedKeys = hero
    ? []
    : events.flatMap((m) => (m.type === "order_draft" && typeof m.body.order_key === "string" ? [m.body.order_key] : []));
  const guidelineOrders = [...new Set([...(guideline?.orders ?? []), ...draftedKeys])].map((key) => ({
    key,
    state: orderState(key, events, signedOrders, gates, orderHashes[key]),
  }));
  const missingKeys = guidelineOrders.filter((o) => !o.state.draft).map((o) => o.key);
  const disclosures = disclosureCards(gates, events, verifiedRequests ?? {});
  const disclosureError = gates.some((g) => g.gate_type === "disclosure") ? verifyError : "";
  // One-click choices addressed to the ordering clinician, mirrored from the coordination feed.
  const byId = new Map(events.map((m) => [m.message_id, m]));
  const proposals = events.filter((m) => {
    if (m.type !== "proposal" || (!optionsOf(m).length && !isSigningCard(m))) return false;
    const to = targetOf(m, byId);
    return to === undefined || to === "provider";
  });
  const choose = (proposal: (typeof events)[number]) => (option: Parameters<typeof chooseOption>[0]["option"]) =>
    void run("choice", async () => {
      setChoiceNote(
        await chooseOption({
          threadId: id,
          proposal,
          option,
          answerToken: token,
          providerToken: token,
          orderset: guideline?.orderset,
        }),
      );
    });
  const guidelineMissing = missingKeys.length > 0;
  const comparisonFollowup = !hero && COMPARISON_FOLLOWUP_ACCESSIONS.has(thread.accession);
  const hasOrders = pe || guidelineOrders.length > 0 || proposals.length > 0;
  // Consequential actions need both the acknowledgment's Ed25519 receipt and the draft's signature to verify.
  const ackVerified = Boolean(ackId && !needsAck && verified === ackId);
  const isDraftVerified = (state: ReturnType<typeof orderState>) =>
    Boolean(state.draft && verifiedRequests[state.draft.message_id]);
  const signWith = (key: string, state: ReturnType<typeof orderState>) => () =>
    void run("order", async () => {
      if (!ackVerified) throw new Error("Verified accountable receipt required before signing.");
      const body = state.draft?.body;
      if (!state.gate?.subject_hash || !body || !isDraftVerified(state) || !eligibleProposal(body, key))
        throw new Error("Versioned proposal unavailable.");
      const hash = state.gate.subject_hash;
      const receipt = await signOrder(token, id, state.gate, body);
      setReceiptsByHash((prev) => ({ ...prev, [hash]: receipt }));
    });
  const ackPrompt = !ackId || needsAck
    ? "Acknowledge receipt before approving instructions or signing orders."
    : receiptCheck?.error
      ? "Receipt could not be verified. Instructions and orders stay locked until it is."
      : "Verifying receipt before instructions or orders can be approved.";
  // The provider agent's sign card signs its bound order in place, with the same gate as the order card.
  const signFollow = (proposal: (typeof events)[number]) => {
    const bound = recommendedOrder(proposal, events, gates, orderHashes, signedOrders);
    if (!bound) return undefined;
    const { key, state } = bound;
    return (
      <SignOrderFollow
        orderKey={key}
        state={state}
        ackReady={ackVerified}
        eligible={Boolean(isDraftVerified(state) && state.draft && eligibleProposal(state.draft.body, key))}
        busy={disabled}
        onSign={signWith(key, state)}
      />
    );
  };
  const confirmed = ackVerified;
  const options = CLINICAL_STRINGS.items["pe.symptom_check"].options;
  const trigger = safety?.body.trigger_message_id;
  const triggerIndex = events.findIndex((m) => m.message_id === trigger);
  const symptoms = [
    ...new Set(
      events
        .slice(triggerIndex >= 0 ? triggerIndex : Math.max(episodeIndex, 0))
        .filter((m) => m.type === "answer")
        .flatMap((m) => m.body.selected_option_ids ?? [m.body.selected_option_id])
        .map((id) => options.find((o) => o.id === id && o.red_flag)?.label)
        .filter(Boolean),
    ),
  ];
  const timer = context?.timer_status
    ? readable(humanize(context.timer_status, true))
    : needsAck
      ? thread.state === "ESCALATED"
        ? "Escalation timer fired"
        : "Awaiting accountable receipt"
      : "Receipt recorded";
  // The hero chart is known locally, so its header never waits on the chart request.
  const chartPatient = context?.patient ?? initialPatient ?? (hero ? heroPatient : undefined);
  const name = displayPatientName(chartPatient, thread.patient_ref);
  const dob = dobOf(chartPatient),
    mrn = mrnOf(chartPatient),
    ageSex = ageSexOf(chartPatient);
  const demographics = [
    readable(thread.accession),
    dob && "DOB " + dob,
    mrn && "MRN " + mrn,
  ].filter((part): part is string => Boolean(part));
  const due = clockUtc(context?.due_at);
  const ackEvent = ackId ? events.find((m) => m.message_id === ackId) : undefined;
  const ackedByMe =
    Boolean(ackId) &&
    (received?.id === ackId || ackEvent?.sender.participant_id === persona.participant_id);
  const personaLabel = persona.name + (persona.credential ? ", " + persona.credential : "");
  const signedReceipts = (
    <OrderSignedReceipts
      orders={signedOrders}
      receiptsByHash={receiptsByHash}
      context={context?.ehr_readback}
      patient={thread.patient_ref}
    />
  );
  const traceButton = (
    <button type="button" className="trace-trigger" onClick={() => setDrawer({ ref: "" })}>
      Agent activity &amp; verification
    </button>
  );
  const { version: ctaVersion, readback: ctaReadback } = readbackFor(cta, receiptsByHash, context?.ehr_readback);
  const ctaSigned = signed && !orderGate;
  // A signature on the relay is not an active EHR order. The acute episode completes only once the
  // EHR readback (chart, sign receipt, or same-host readback card) matches the signed CTA proposal.
  const ctaExpected = proposalExpectation(draft, draftRef, ctaVersion, thread.patient_ref);
  const ctaEhrActive =
    signed &&
    Boolean(draftRef) &&
    ((Boolean(ctaReadback?.source ?? ctaReadback?.fhir_source) &&
      readbackMatchesProposal(ctaReadback?.resource ?? ctaReadback?.order, ctaExpected)) ||
      ehrConfirmedRef === draftRef);
  const tasksDone = active && ackVerified && !gates.length && !feed.error;
  const complete = tasksDone && (!pe || (delivered && signed && ctaEhrActive));
  const awaitingActivation = tasksDone && pe && delivered && signed && !ctaEhrActive;
  const orderCard = (
    key: string,
    state: ReturnType<typeof orderState>,
    cautions: string[],
    opts?: { secondaryAction?: boolean; cautionHeading?: string },
  ) => (
    <OrderCard
      key={key}
      orderKey={key}
      state={state}
      cautions={cautions}
      interval={ORDER_INTERVALS[key]}
      disabled={disabled}
      ackReady={ackVerified}
      draftVerified={isDraftVerified(state)}
      {...readbackFor(state, receiptsByHash, context?.ehr_readback)}
      patient={thread.patient_ref}
      sign={signWith(key, state)}
      open={(ref) => setDrawer({ ref })}
      secondaryAction={opts?.secondaryAction}
      cautionHeading={opts?.cautionHeading}
    />
  );
  const panel = (key: CaseTab) => ({
    role: "tabpanel",
    id: `case-panel-${key}`,
    "aria-labelledby": `case-tab-${key}`,
    hidden: tab !== key,
    className: "case-panel",
  });
  const questions = (
    <Questions
      id={id}
      token={token}
      focusRequest={focusRequest}
      showPresets={tab === "assistant"}
      accession={thread.accession}
      context={context}
      offline={offline || context?.llm_chaos_offline === true}
      onProvenance={onProvenance}
      open={(ref, detail) => setDrawer({ ref, detail })}
    />
  );
  return (
    <div className="case" data-confirmed={confirmed ? "true" : "false"}>
      {feed.error && (
        <p className="error" role="alert">
          Case update unavailable. {feed.error}
        </p>
      )}
      {complete && (
        <div role="status" className="complete">
          No pending clinician tasks
        </div>
      )}
      {awaitingActivation && (
        <div role="status" className="muted" data-testid="awaiting-ehr-activation">
          Order signed. Awaiting EHR activation confirmation.
        </div>
      )}
      <header className="patient-header">
        <div className="patient-line">
          <h2 className="patient-name">
            {name}
            {ageSex && <small> · {ageSex}</small>}
          </h2>
          {active && (
            <span className={"category cat" + cat}>
              Cat {cat} · {CATEGORY_LABEL[cat]}
            </span>
          )}
        </div>
        <p className="demographics-line" title={demographics.join(" · ")}>
          {demographics.join(" · ")}
        </p>
      </header>
      {!active && <p className="muted">{isOpenThread(thread) ? "Clinical summary syncing…" : "Clinical summary ready for review."}</p>}
      {!active && focusRequest > 0 && questions}
      {active && (
        <>
          <div className="segmented-tabs" role="tablist" aria-label="View sections">
            {TABS.map(([key, label]) => (
              <button
                key={key}
                id={`case-tab-${key}`}
                type="button"
                role="tab"
                aria-selected={tab === key}
                aria-controls={`case-panel-${key}`}
                className={"seg-tab" + (tab === key ? " active" : "")}
                onClick={() => setTab(key)}
              >
                {label}
              </button>
            ))}
          </div>
          <div {...panel("alert")}>
            <section className="panel finding-card compact">
              <h3>{FINDING_HEADING[cat]}</h3>
              <dl className="finding-rows">
                <div className="finding-row">
                  <dt>Modality</dt>
                  <dd>{readable(studyModality(thread.accession, finding?.body))}</dd>
                </div>
                <div className="finding-row">
                  <dt>Finding</dt>
                  <dd>
                    {finding?.body.summary
                      ? <ClinicalText text={readable(finding.body.summary)} />
                      : cat === 1
                        ? "Critical clinical alert"
                        : CATEGORY_LABEL[cat] + " finding"}
                  </dd>
                </div>
              </dl>
              {emergency && symptoms.length > 0 && (
                <p className="symptoms">Reported symptoms · {symptoms.join(", ")}</p>
              )}
              <p className="muted">
                Escalation status · {timer}
                {needsAck && due && " · Due " + due}
              </p>
            </section>
            <section className="panel receipt-card compact">
              <h3>Receipt</h3>
              {needsAck && received?.target !== target && (
                <>
                  {allowed ? (
                    <p className="receipt-actor">Receiving Clinician · {personaLabel}</p>
                  ) : (
                    <p className="muted">
                      Category {gate?.category ?? cat} requires a named MD, DO, PA, or NP.
                    </p>
                  )}
                  <button
                    className="primary block"
                    disabled={disabled || !target}
                    onClick={() =>
                      void run("receipt", async () => {
                        const r = await act(
                          token,
                          id,
                          {
                            action: "acknowledge",
                            target_message_id: target,
                            target_id: target,
                            gate_type:
                              target === safety?.message_id
                                ? "safety_net_ack"
                                : (gate?.gate_type ?? "finding_ack"),
                          },
                          "ack:" + target,
                        );
                        if (!r.ack_id) throw new Error("Acknowledgment returned without a receipt ID.");
                        setReceived({ target: target!, id: r.ack_id });
                      })
                    }
                  >
                    Acknowledge Receipt
                  </button>
                </>
              )}
              {ackId && (!needsAck || ackId === received?.id) && (
                <>
                  {ackedByMe && <p className="receipt-actor">Acknowledged by {personaLabel}</p>}
                  <p className={verified === ackId ? "success" : "muted"} role="status">
                    {receiptCheck?.error || receiptCheck?.text || "Verifying receipt…"}
                  </p>
                </>
              )}
              {!needsAck && !ackId && <p className="muted">No receipt required.</p>}
            </section>
            {signedReceipts}
          </div>
          {tab !== "action" && questions}
          <div {...panel("assistant")}>
            {tab === "assistant" && traceButton}
          </div>
          <div {...panel("action")}>
            {signedReceipts}
            {hasOrders && !ackVerified && (
              <div className="inline-prompt" role="note">
                <p>{ackPrompt}</p>
                <button type="button" className="link" onClick={() => setTab("alert")}>
                  Go to Alert
                </button>
              </div>
            )}
            {proposals.length > 0 && (
              <section className="panel option-mirror" data-testid="option-cards">
                {proposals.map((p) => (
                  <OptionCard
                    key={p.message_id}
                    proposal={p}
                    answer={answerTo(events, p)}
                    busy={Boolean(processing)}
                    disabled={disabled}
                    onChoose={choose(p)}
                    policy={policy}
                    onPolicy={setPolicy}
                    followUp={signFollow(p)}
                  />
                ))}
                {choiceNote && <p role="status">{choiceNote}</p>}
              </section>
            )}
            {disclosures.map(({ gate: g, match }) => (
              <DisclosureCard
                key={g.target_id + ":" + g.subject_hash}
                gate={g}
                match={match}
                disabled={disabled}
                onApprove={() =>
                  void run("disclosure", async () => {
                    await approveDisclosure(token, id, g, match.summary, match.studyUid, match.sourceRefs);
                  })
                }
              />
            ))}
            {disclosureError && <p className="muted">Signature check unavailable. {disclosureError}</p>}
            {pe ? (
              <>
                <section className="panel approval-card" data-testid={instructionId}>
                  <h3>Emergency department instruction</h3>
                  <blockquote className="approval-section">{instructionSubject.rendered_text}</blockquote>
                  {delivered && !instructionGate ? (
                    <p className="success">Instruction sent</p>
                  ) : (
                    <button
                      className="primary block"
                      disabled={disabled || !ackVerified || !expectedInstruction}
                      onClick={() =>
                        void run("instruction", () =>
                          sendInstruction(token, id, episode!, instructionGate, instructionApproved, delivered),
                        )
                      }
                    >
                      Approve instruction
                    </button>
                  )}
                </section>
                <section
                  className={"panel approval-card " + (ctaSigned ? "is-signed" : "is-draft-unsigned")}
                  data-testid="cta_pe"
                  data-order-state={ctaSigned ? "signed" : "draft"}
                >
                  <div className="approval-head">
                    <div className="approval-title-row">
                      <h3>CTA Pulmonary Arteries</h3>
                      <span className={"order-status-pill " + (ctaSigned ? "is-signed" : "is-draft")}>
                        {ctaSigned ? "Signed order" : "Draft order"}
                      </span>
                    </div>
                    <span className="metadata">Priority: stat</span>
                  </div>
                  <div className={"approval-section cautions" + (ctaSigned ? "" : " caution-subtle")}>
                    <strong className="caution-heading">Order cautions</strong>
                    <p>{ORDER_CAUTIONS.cta_pe}</p>
                    <p>{ORDER_CAUTIONS.contrast_premedication}</p>
                  </div>
                  {!draft && <p role="status">{prepareError || "Awaiting the versioned order proposal."}</p>}
                  {!draft && prepareError && episode && (
                    <button disabled={disabled} onClick={() => void prepare(episode, true)}>
                      Retry draft order
                    </button>
                  )}
                  {draft && (!isDraftVerified(cta) || !eligibleDraft(draft.body)) && (
                    <p role="alert">Draft details changed. Review the source order.</p>
                  )}
                  {(!signed || orderGate) && (
                    <button
                      className="primary block"
                      disabled={disabled || !ackVerified || !orderGate || !draft || !isDraftVerified(cta) || !eligibleDraft(draft.body)}
                      onClick={signWith("cta_pe", cta)}
                    >
                      Sign order
                    </button>
                  )}
                  {(signed || ctaVersion || ctaReadback) && (
                    <ReadbackCard
                      version={ctaVersion}
                      value={ctaReadback}
                      draftRef={draftRef}
                      display={draft?.body.display ? readable(draft.body.display) : "CTA Pulmonary Arteries"}
                      signed={signed}
                      patient={thread.patient_ref}
                      code={ctaExpected.code}
                      system={ctaExpected.system}
                      priority={ctaExpected.priority}
                      open={(ref) => setDrawer({ ref })}
                      onVerified={onCtaVerified}
                    />
                  )}
                </section>
                {orderCard("anticoagulation_consult", consult, [ORDER_CAUTIONS.anticoagulation_consult], {
                  secondaryAction: true,
                  cautionHeading: "POD5 Bleeding-Risk Caution",
                })}
              </>
            ) : guidelineOrders.length > 0 ? (
              <>
                {guidelineMissing && (
                  <section className="panel approval-card" data-testid="guideline-orders">
                    <h3>Guideline order drafts</h3>
                    <p className="muted">
                      Prepare the guideline order proposals for this finding. Each proposal needs its own
                      signature after accountable receipt.
                    </p>
                    {prepareError && <p role="alert">{prepareError}</p>}
                    <button
                      className="primary block"
                      disabled={!allowed || Boolean(processing || feed.error)}
                      onClick={() => void prepare("orderset:" + guideline!.orderset, true, guideline!.orderset)}
                    >
                      Prepare guideline order drafts
                    </button>
                    {missingKeys.length > 1 && (
                      <div className="prepare-only" role="group" aria-label="Prepare a single order">
                        {missingKeys.map((key) => (
                          <button
                            key={key}
                            type="button"
                            disabled={!allowed || Boolean(processing || feed.error)}
                            onClick={() =>
                              void prepare(`orderset:${guideline!.orderset}:${key}`, true, guideline!.orderset, [key])
                            }
                          >
                            Prepare {humanize(key, true)} only
                          </button>
                        ))}
                      </div>
                    )}
                  </section>
                )}
                {guidelineOrders.map(({ key, state }) =>
                  orderCard(key, state, (state.draft?.body.cautions ?? []).filter(Boolean)),
                )}
              </>
            ) : comparisonFollowup ? (
              <div className="inline-prompt" role="note" data-testid="comparison-followup-note">
                <p>
                  This is a comparison multiphasic liver MRI. Specialty follow-up is coordinated after
                  receipt is acknowledged on the Alert tab, so there are no orders to sign here.
                </p>
                {!ackVerified && (
                  <button type="button" className="link" onClick={() => setTab("alert")}>
                    Go to Alert
                  </button>
                )}
              </div>
            ) : (
              <p className="muted">No pending orders or patient instructions for this case.</p>
            )}
            {tab === "action" && traceButton}
          </div>
        </>
      )}
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {processing && <p role="status">Submitting…</p>}
      {drawer && (
        <AgentTraceDrawer
          id={id}
          token={token}
          envelopes={events}
          focus={drawer.ref}
          detail={drawer.detail}
          close={() => setDrawer(undefined)}
        />
      )}
    </div>
  );
}
