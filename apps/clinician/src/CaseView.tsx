import { useCallback, useEffect, useRef, useState } from "react";
import {
  CLINICAL_STRINGS,
  ORDER_CAUTIONS,
  computeSubjectHash,
  formatCommunicationReceipt,
  verifyDetachedEd25519Jws,
} from "../../shared";
import {
  api,
  canReceive,
  isHero,
  keys,
  messages,
  part,
  patientName,
  providerPath,
  reason,
  threadPath,
  type Context,
  type Persona,
  type Readback,
  type Receipt,
  type Thread,
} from "./api";
import {
  act,
  eligibleDraft,
  instructionId,
  instructionSubject,
  sendInstruction,
  signOrder,
} from "./approvals";
import { AgentTraceDrawer } from "./AgentTraceDrawer";
import { readable } from "./evidence";
import { PatientLink } from "./PatientLink";
import { receiptGate } from "./receiptGate";
import { ReadbackCard } from "./ReadbackCard";
import { Questions } from "./Questions";
import { useFeed, useThreadSocket } from "./sync";

type CaseTab = "alert" | "assistant" | "action";

const TABS: readonly [CaseTab, string][] = [
  ["alert", "Alert"],
  ["assistant", "Assistant"],
  ["action", "Action"],
];
const CATEGORY_LABEL = { 1: "Critical", 2: "Urgent", 3: "Follow-up" } as const;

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
        role: actorRole,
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
};
export function CaseView({ id, token, persona, offline, onProvenance, standalone, links }: Props) {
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
      const latestOrder = events
        .filter((m) => m.type === "order_draft" && m.body.order_key === "cta_pe")
        .at(-1);
      const orderHash = latestOrder ? await computeSubjectHash(latestOrder.body) : undefined;
      return { thread, events, orderHash };
    },
    [id, token],
  );
  const loadContext = useCallback(
    (s: AbortSignal) => api<Context>(providerPath(id) + "/context", token, undefined, s),
    [id, token],
  );
  const feed = useFeed(load),
    chart = useFeed(loadContext);
  useThreadSocket(token, id, feed.refresh);
  const [tab, setTab] = useState<CaseTab>("alert");
  const [drawer, setDrawer] = useState<{ ref: string; detail?: string }>();
  const [processing, setProcessing] = useState(""),
    [error, setError] = useState("");
  const [received, setReceived] = useState<{ target: string; id: string }>();
  const [verified, setVerified] = useState("");
  const [version, setVersion] = useState<string>();
  const [readback, setReadback] = useState<Readback>();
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
    async (episode: string, retry: boolean) => {
      let requestId = prepareRequests.current.get(episode);
      if (requestId && !retry) return;
      if (!requestId) {
        requestId = crypto.randomUUID();
        prepareRequests.current.set(episode, requestId);
      }
      setPrepareError("");
      try {
        await api(providerPath(id) + "/draft-orders", token, {
          orderset: "pe",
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
  const { thread, events, orderHash } = feed.data;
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
  const draft = since.filter((m) => m.type === "order_draft" && m.body.order_key === "cta_pe").at(-1);
  const draftRef = draft?.body.fhir_draft_ref ?? "";
  const orderTargets = ["cta_pe", draft?.message_id, draftRef, draftRef.split("/")[1]];
  const orderGate = gates.find(
    (g) => g.gate_type === "order_draft" && orderTargets.includes(g.target_id),
  );
  const signed =
    !!draft &&
    events
      .slice(events.indexOf(draft) + 1)
      .some(
        (m) =>
          m.type === "approval" &&
          m.body.gate_type === "order_draft" &&
          m.body.decision === "approved" &&
          m.body.subject_hash === orderHash &&
          orderTargets.includes(m.body.target_id),
      );
  const ackReady = Boolean(ackId && !needsAck);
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
    ? readable(context.timer_status)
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
  const name = hero ? "Maribel Rivera" : patientName(context?.patient?.name);
  const dob = hero ? "1958-03-14" : (context?.patient?.dob ?? "Unavailable");
  const mrn = hero ? "SYN-MRN-000001" : (context?.patient?.mrn ?? "Unavailable");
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
            {hero && <small> · 68F</small>}
          </h2>
          {active && (
            <span className={"category cat" + cat}>
              Cat {cat} · {CATEGORY_LABEL[cat]}
            </span>
          )}
        </div>
        <p className="demographics-line">
          {thread.accession} · DOB {dob} · MRN {mrn}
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
              <h3>{finding?.body.summary ? readable(finding.body.summary) : "Critical clinical alert"}</h3>
              {emergency && symptoms.length > 0 && (
                <p className="symptoms">Reported symptoms · {symptoms.join(", ")}</p>
              )}
              <p className="muted">
                Escalation status · {timer}
                {needsAck && context?.due_at && " · Due " + context.due_at}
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
              context={context}
              offline={offline || context?.llm_chaos_offline === true}
              onProvenance={onProvenance}
              open={(ref, detail) => setDrawer({ ref, detail })}
            />
            {traceButton}
          </div>
          <div {...panel("action")}>
            {pe && !ackReady && (
              <div className="inline-prompt" role="note">
                <p>Acknowledge receipt before approving instructions or signing orders.</p>
                <button type="button" className="link" onClick={() => setTab("alert")}>
                  Go to Alert
                </button>
              </div>
            )}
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
                          const r = await signOrder(token, id, orderGate, draft.body);
                          setReadback(r.ehr_readback);
                          setVersion(r.fhir_version_ref);
                        })
                      }
                    >
                      Sign order
                    </button>
                  )}
                  {(signed || version || readback || context?.ehr_readback) && (
                    <ReadbackCard
                      version={version}
                      value={context?.ehr_readback ?? readback}
                      draftRef={draftRef}
                      patient={thread.patient_ref}
                      open={(ref) => setDrawer({ ref })}
                    />
                  )}
                </section>
              </>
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
