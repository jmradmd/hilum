import { useCallback, useEffect, useRef, useState } from "react";
import {
  CLINICAL_STRINGS,
  ORDER_CAUTIONS,
  computeSubjectHash,
  formatCommunicationReceipt,
  verifyDetachedEd25519Jws,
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
  keys,
  messages,
  mrnOf,
  part,
  providerPath,
  reason,
  threadPath,
  type ChartPatient,
  type Context,
  type Persona,
  type Readback,
  type Receipt,
  type Thread,
} from "./api";
import {
  act,
  approveDisclosure,
  eligibleDraft,
  eligibleProposal,
  guidelineOrderset,
  instructionId,
  instructionSubject,
  ORDER_INTERVALS,
  sendInstruction,
  signOrder,
} from "./approvals";
import { OrderCard, orderState, readbackFor } from "./OrderCard";
import { chooseOption, OptionCard, SignOrderFollow, signOrderKey, type PolicyPreset } from "./OptionCards";
import { AgentTraceDrawer } from "./AgentTraceDrawer";
import { readable } from "./evidence";
import { PatientLink } from "./PatientLink";
import { receiptGate } from "./receiptGate";
import { ReadbackCard } from "./ReadbackCard";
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
// Case D is a comparison study: follow-up is coordinated after receipt, not from an orderset.
const COMPARISON_FOLLOWUP_ACCESSIONS = new Set(["SYN-ACC-D002"]);

function VerifiedReceipt({
  id,
  ack,
  token,
  category,
  onVerify,
}: {
  id: string;
  ack: string;
  token: string;
  category: 1 | 2 | 3;
  onVerify: (ack: string) => void;
}) {
  const load = useCallback(
    async (signal: AbortSignal) => {
      const [r, jwks] = await Promise.all([
        api<Receipt>(
          "/ext/openpacs/v1/threads/" + part(id) + "/acknowledgment-identity/" + part(ack),
          token,
          undefined,
          signal,
        ),
        keys(token, signal),
      ]);
      const key = jwks.keys.find((k) => k.kid === r.signature?.kid);
      const actorName = r.actor_display ?? r.name ?? "";
      const actorRole = r.actor_role ?? r.role ?? "";
      const actorCredential = r.actor_credential ?? r.credential;
      const ackTimestamp = r.acknowledged_at ?? r.created_at ?? new Date().toISOString();
      if (
        !key ||
        r.thread_id !== id ||
        r.ack_id !== ack ||
        r.category !== category ||
        !canReceive({
          name: actorName,
          participant_id: "",
          role: actorRole,
          credential: actorCredential,
          may_acknowledge: true,
        }) ||
        !(await verifyDetachedEd25519Jws(r, key))
      )
        throw new Error("Receipt could not be verified.");
      const date = new Date(ackTimestamp).toISOString();
      return formatCommunicationReceipt({
        cat: r.category,
        name: actorName,
        credential: actorCredential!,
        role: humanize(actorRole),
        date: date.slice(0, 10),
        time: date.slice(11, 19) + " UTC",
        ack_id: ack,
      });
    },
    [id, ack, token, category],
  );
  const check = useFeed(load, 30000);
  useEffect(() => {
    onVerify(check.data && !check.error ? ack : "");
  }, [ack, check.data, check.error, onVerify]);
  return (
    <p className={check.data && !check.error ? "success" : "muted"} role="status">
      {check.error || check.data || "Verifying receipt…"}
    </p>
  );
}

type Props = {
  id: string;
  token: string;
  persona: Persona;
  offline: boolean;
  onProvenance: (model?: string, fallback?: boolean) => void;
  standalone: boolean;
  links: Map<string, Promise<string>>;
  // Inbox patient row, so the header shows demographics before the chart context resolves.
  initialPatient?: ChartPatient;
};
export function CaseView({ id, token, persona, offline, onProvenance, standalone, links, initialPatient }: Props) {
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
      // Only a signature-verified disclosure request can back an approval card.
      const requests = events.filter((m) => m.type === "approval_request" && m.body.gate_type === "disclosure");
      let verified: Record<string, boolean> = {},
        verifyError = "";
      if (requests.length)
        try {
          verified = await verifyAll(requests, token, signal);
        } catch (e) {
          if (signal.aborted) throw e;
          verifyError = reason(e);
        }
      return { thread, events, orderHashes, orderHash: orderHashes.cta_pe, verified, verifyError };
    },
    [id, token],
  );
  const loadContext = useCallback(
    (s: AbortSignal) => api<Context>(providerPath(id) + "/context", token, undefined, s),
    [id, token],
  );
  // The chart context is heavy (FHIR read plus claims): poll it slowly, and refresh it when the
  // thread category or the number of open gates changes.
  const feed = useFeed(load),
    chart = useFeed(loadContext, 30000);
  useThreadSocket(token, id, feed.refresh);
  const chartKey = feed.data ? `${feed.data.thread.category}|${feed.data.thread.open_gates.length}` : "";
  const lastChartKey = useRef("");
  useEffect(() => {
    if (!chartKey) return;
    if (lastChartKey.current && lastChartKey.current !== chartKey) chart.refresh();
    lastChartKey.current = chartKey;
  }, [chartKey, chart.refresh]);
  const [tab, setTab] = useState<CaseTab>("alert");
  const [drawer, setDrawer] = useState<{ ref: string; detail?: string }>();
  const [processing, setProcessing] = useState(""),
    [error, setError] = useState("");
  const [received, setReceived] = useState<{ target: string; id: string }>();
  const [verified, setVerified] = useState("");
  const [choiceNote, setChoiceNote] = useState("");
  const [policy, setPolicy] = useState<PolicyPreset>("ACR");
  const [signedOrders, setSignedOrders] = useState<
    Record<string, { version?: string; readback?: Readback }>
  >({});
  const recordSigned = (key: string, r: { fhir_version_ref?: string; ehr_readback?: Readback }) =>
    setSignedOrders((prev) => ({ ...prev, [key]: { version: r.fhir_version_ref, readback: r.ehr_readback } }));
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
  if (!feed.data) return <p role="status">{feed.error || "Loading case…"}</p>;
  const { thread, events, orderHash, orderHashes, verified: verifiedRequests, verifyError } = feed.data;
  const context = chart.data;
  const last = (type: string) => events.filter((m) => m.type === type).at(-1);
  const finding = last("finding"),
    safety = last("safety_net"),
    gates = thread.open_gates;
  const safetyGate = gates
    .filter(
      (g) => g.gate_type.includes("safety_net") || (g.category === 1 && g.gate_type.includes("ack")),
    )
    .at(-1);
  const emergency = Boolean(safetyGate || safety || thread.category === 1);
  const cat = emergency ? 1 : thread.category;
  const receipt = receiptGate(thread, events);
  const gate = receipt.gate;
  const target = gate?.target_id;
  const ackId = receipt.ack ?? (received?.target === target ? received?.id : undefined);
  const needsAck = receipt.pending;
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
  const cta = orderState("cta_pe", since, events, gates, orderHash);
  const { draft, draftRef, gate: orderGate, signed } = cta;
  const consult = orderState("anticoagulation_consult", since, events, gates, orderHashes.anticoagulation_consult);
  const guideline = hero ? undefined : guidelineOrderset(thread);
  // Selectively prepared orders (a chosen protocol) join the guideline set so each gets its own card.
  const draftedKeys = hero
    ? []
    : events.flatMap((m) => (m.type === "order_draft" && typeof m.body.order_key === "string" ? [m.body.order_key] : []));
  const guidelineOrders = [...new Set([...(guideline?.orders ?? []), ...draftedKeys])].map((key) => ({
    key,
    state: orderState(key, events, events, gates, orderHashes[key]),
  }));
  const missingKeys = guidelineOrders.filter((o) => !o.state.draft).map((o) => o.key);
  const disclosures = disclosureCards(gates, events, verifiedRequests ?? {});
  const disclosureError = gates.some((g) => g.gate_type === "disclosure") ? verifyError : "";
  // One-click choices addressed to the ordering clinician, mirrored from the coordination feed.
  const byId = new Map(events.map((m) => [m.message_id, m]));
  const proposals = events.filter((m) => {
    if (m.type !== "proposal" || optionsOf(m).length === 0) return false;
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
  const signWith = (key: string, state: ReturnType<typeof orderState>) => () =>
    void run("order", async () => {
      const body = state.draft?.body;
      if (!state.gate || !body || !eligibleProposal(body, key)) throw new Error("Versioned proposal unavailable.");
      recordSigned(key, await signOrder(token, id, state.gate, body));
    });
  const ackReady = Boolean(ackId && !needsAck);
  // The provider agent's sign card signs its bound order in place, with the same gate as the order card.
  const signFollow = (proposal: (typeof events)[number]) => {
    const key = signOrderKey(proposal);
    if (!key) return undefined;
    const state = orderState(key, events, events, gates, orderHashes[key]);
    return (
      <SignOrderFollow
        orderKey={key}
        state={state}
        ackReady={ackReady}
        eligible={Boolean(state.draft && eligibleProposal(state.draft.body, key))}
        busy={disabled}
        onSign={signWith(key, state)}
      />
    );
  };
  const confirmed = Boolean(ackReady && (!ackId || !verified || ackId === verified));
  const complete = active && ackReady && !gates.length && (!pe || (delivered && signed)) && !feed.error;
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
  const link = (context || chart.error) && (
    <PatientLink thread={thread} token={token} context={context} allowed={allowed} links={links} />
  );
  if (!active && !standalone)
    return (
      <section className="empty panel">
        <p>{feed.error || "Waiting on radiology. Nothing for you to do yet."}</p>
      </section>
    );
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
  const traceButton = (
    <button type="button" className="trace-trigger" onClick={() => setDrawer({ ref: "" })}>
      Agent activity &amp; verification
    </button>
  );
  const ctaVersion = signedOrders.cta_pe?.version;
  const ctaReadback = readbackFor(draftRef, signedOrders.cta_pe?.readback, context?.ehr_readback);
  const orderCard = (key: string, state: ReturnType<typeof orderState>, cautions: string[]) => (
    <OrderCard
      key={key}
      orderKey={key}
      state={state}
      cautions={cautions}
      interval={ORDER_INTERVALS[key]}
      disabled={disabled}
      ackReady={ackReady}
      version={signedOrders[key]?.version}
      readback={readbackFor(state.draftRef, signedOrders[key]?.readback, context?.ehr_readback)}
      patient={thread.patient_ref}
      sign={signWith(key, state)}
      open={(ref) => setDrawer({ ref })}
    />
  );
  const panel = (key: CaseTab) => ({
    role: "tabpanel",
    id: `case-panel-${key}`,
    "aria-labelledby": `case-tab-${key}`,
    hidden: tab !== key,
    className: "case-panel",
  });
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
        <p className="demographics-line">
          {demographics.map((part, i) => (
            <span key={part}>
              {i > 0 && " · "}
              <span className="nowrap">{part}</span>
            </span>
          ))}
        </p>
        {tab === "alert" && thread.participants.some((p) => p.role === "patient") && link && (
          <details className="qr-expander">
            <summary>Patient QR &amp; check-in link</summary>
            <div className="qr-expander-body">{link}</div>
          </details>
        )}
      </header>
      {!active && <p className="muted">Waiting on radiology. Nothing for you to do yet.</p>}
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
            <section className="panel finding-card">
              <h3>
                {finding?.body.summary
                  ? readable(finding.body.summary)
                  : cat === 1
                    ? "Critical clinical alert"
                    : CATEGORY_LABEL[cat] + " finding"}
              </h3>
              {emergency && symptoms.length > 0 && (
                <p className="symptoms">Reported symptoms · {symptoms.join(", ")}</p>
              )}
              <p className="muted">
                Escalation status · {timer}
                {needsAck && due && " · Due " + due}
              </p>
            </section>
            <section className="panel receipt-card">
              <h3>Accountable receipt</h3>
              {needsAck && received?.target !== target && (
                <>
                  {allowed ? (
                    <p className="receipt-actor">Accountable clinician · {personaLabel}</p>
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
                  <VerifiedReceipt
                    key={ackId}
                    id={id}
                    token={token}
                    ack={ackId}
                    category={gate?.category ?? cat}
                    onVerify={setVerified}
                  />
                </>
              )}
              {!needsAck && !ackId && <p className="muted">No receipt required.</p>}
            </section>
          </div>
          <div {...panel("assistant")}>
            <Questions
              id={id}
              token={token}
              accession={thread.accession}
              context={context}
              offline={offline || context?.llm_chaos_offline === true}
              onProvenance={onProvenance}
              open={(ref, detail) => setDrawer({ ref, detail })}
            />
            {traceButton}
          </div>
          <div {...panel("action")}>
            {hasOrders && !ackReady && (
              <div className="inline-prompt" role="note">
                <p>Acknowledge receipt before approving instructions or signing orders.</p>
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
                      disabled={disabled || !ackReady || !expectedInstruction}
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
                <section className="panel approval-card" data-testid="cta_pe">
                  <div className="approval-head">
                    <h3>CTA Pulmonary Arteries</h3>
                    <span className="metadata">
                      {signed && !orderGate ? "Signed order" : "Draft order"} · Priority: stat
                    </span>
                  </div>
                  <div className="approval-section cautions">
                    <strong>Order cautions</strong>
                    <p>{ORDER_CAUTIONS.cta_pe}</p>
                    <p>{ORDER_CAUTIONS.contrast_premedication}</p>
                  </div>
                  {!draft && <p role="status">{prepareError || "Awaiting the versioned order proposal."}</p>}
                  {!draft && prepareError && episode && (
                    <button disabled={disabled} onClick={() => void prepare(episode, true)}>
                      Retry draft order
                    </button>
                  )}
                  {draft && !eligibleDraft(draft.body) && (
                    <p role="alert">Draft details changed. Review the source order.</p>
                  )}
                  {(!signed || orderGate) && (
                    <button
                      className="primary block"
                      disabled={disabled || !ackReady || !orderGate || !draft || !eligibleDraft(draft.body)}
                      onClick={() =>
                        void run("order", async () => {
                          if (!orderGate || !draft || !eligibleDraft(draft.body))
                            throw new Error("Versioned proposal unavailable.");
                          recordSigned("cta_pe", await signOrder(token, id, orderGate, draft.body));
                        })
                      }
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
                      open={(ref) => setDrawer({ ref })}
                    />
                  )}
                </section>
                {orderCard("anticoagulation_consult", consult, [ORDER_CAUTIONS.anticoagulation_consult])}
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
                {!ackReady && (
                  <button type="button" className="link" onClick={() => setTab("alert")}>
                    Go to Alert
                  </button>
                )}
              </div>
            ) : (
              <p className="muted">No pending orders or patient instructions for this case.</p>
            )}
            {traceButton}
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
