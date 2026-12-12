import { useEffect, useLayoutEffect, useReducer, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { createPortal, flushSync } from "react-dom";
import { CLINICAL_STRINGS, COMPANION_BANNERS, EMS_SUMMARY_CARD, PE_SYMPTOM_CHECK, SN_EMERGENCY_NOW } from "../../shared/clinical-strings";
import { CompanionLauncher } from "./CompanionLauncher";
import { ContactText, SafeTelLink } from "./SafeTelLink";
import type { Config } from "./config";
import { buildEmsSummaryLines, namedSymptom, record } from "./emsCard";
import { checkInClosed, confirmedReportSymptoms, deliveredInstructions, hasEmergency, hasNegativeConfirm, notices, pendingConfirmId, readReply, reportedOptions } from "./gateway";
import { linkPath, optionKey, OutboxQueue } from "./outbox";
import { isPatientText, screenFreeTextRedFlags } from "./safety";

const confirmItem = CLINICAL_STRINGS.items["pe.symptom_confirm"];
type Option = typeof PE_SYMPTOM_CHECK.options[number];
type CompanionEntry = { question: string; answer: string };

function submitOnEnter(e: KeyboardEvent<HTMLTextAreaElement>) {
  if (e.key !== "Enter" || e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
  e.preventDefault();
  if (e.currentTarget.value.trim()) e.currentTarget.form?.requestSubmit();
}

export function CareTeamInstructionCard({ instructions, config }: { instructions: string[]; config: Config }) {
  if (!instructions.length) return null;
  return <section className="care-team-instruction" data-testid="care-team-instruction-card"
    role="status" aria-labelledby="care-team-heading">
    <h2 id="care-team-heading">Message from Your Care Team</h2>
    {instructions.map((text, index) => <p key={index}><ContactText text={text} config={config} /></p>)}
  </section>;
}

export function CheckIn({ token, config, data, onAccess, onEmergency, focusCompanion, initialCompanionQuestion, onConsumeInitialQuestion }: {
  token: string; config: Config; data: Record<string, unknown>; onAccess: (status: number) => void; onEmergency: () => void;
  focusCompanion: boolean; initialCompanionQuestion?: string; onConsumeInitialQuestion?: () => void;
}) {
  const [outbox] = useState(() => new OutboxQueue(token));
  const [, redraw] = useReducer(n => n + 1, 0);
  const [selected, setSelected] = useState<string[]>(() => [...new Set([
    ...(outbox.checklistOccurrence === "" ? reportedOptions(data) : []),
    ...outbox.history.filter(e => e.item === "pe.symptom_check" && e.option
      && (e.occurrence ?? "") === outbox.checklistOccurrence).map(e => e.option!),
  ])]);
  const [localEmergency, setLocalEmergency] = useState(() => outbox.history.some(e => e.urgent));
  const [localCircuit, setLocalCircuit] = useState(() => outbox.historyUnknown || outbox.history.some(e => e.urgent || e.possible));
  const [confirm, setConfirm] = useState(() => outbox.history.filter(e => e.possible && !outbox.history.some(choice => choice.after === e.key)).at(-1)?.key);
  const [summary, setSummary] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const [editingChecklist, setEditingChecklist] = useState(() => outbox.checklistOccurrence !== "" && !outbox.checklistSubmitted);
  const [report, setReport] = useState("");
  const [question, setQuestion] = useState("");
  const [companionHistory, setCompanionHistory] = useState<CompanionEntry[]>([]);
  const [asking, setAsking] = useState(false);
  const [questionError, setQuestionError] = useState("");
  const [networkOffline, setNetworkOffline] = useState(!navigator.onLine);
  const [serverOffline, setServerOffline] = useState(false);
  const [serverPaused, setServerPaused] = useState(false);
  const [lastSent, setLastSent] = useState("");
  const [afterText, setAfterText] = useState("");
  const activeQuestion = useRef<AbortController | null>(null);
  const handledInitial = useRef<string>("");
  const questionInput = useRef<HTMLTextAreaElement>(null);
  const confirmPrompt = useRef<HTMLHeadingElement>(null);
  const reportSymptoms = useRef(new Map<string, string>());
  const cardSlot = useRef<HTMLDivElement>(null);
  const [urgentCard] = useState(() => {
    const card = document.createElement("section");
    card.className = "emergency";
    card.setAttribute("aria-labelledby", "urgent-title");
    return card;
  });
  const emergency = localEmergency || hasEmergency(data);
  const serverConfirm = !emergency ? pendingConfirmId(data) : undefined;
  const activeConfirm = emergency ? undefined
    : confirm ?? (serverConfirm && !outbox.history.some(e => e.after === "server:" + serverConfirm)
      ? "server:" + serverConfirm : undefined);
  const chaosOffline = data.chaos_offline === true || data.llm_chaos_offline === true || networkOffline || serverOffline;
  const negativeConfirm = !emergency && !activeConfirm
    && (outbox.history.some(e => e.item === "pe.symptom_confirm" && e.option === "no") || hasNegativeConfirm(data));
  const pausedForEmergency = !negativeConfirm && (localCircuit || emergency || serverPaused || Boolean(serverConfirm)
    || data.companion_banner === COMPANION_BANNERS.paused_emergency
    || (data.circuit_breaker_open === true && data.companion_banner !== COMPANION_BANNERS.offline && !chaosOffline));
  const circuitBreakerOpen = pausedForEmergency || negativeConfirm || localCircuit || data.circuit_breaker_open === true;
  const delivered = notices(data);
  const instructions = deliveredInstructions(data);
  const closed = checkInClosed(delivered);
  const canAsk = !circuitBreakerOpen && !chaosOffline && !closed && data.companion_enabled !== false;
  const prevInstructionCount = useRef(instructions.length);

  useEffect(() => {
    if (instructions.length > prevInstructionCount.current) {
      setEditingChecklist(false);
    }
    prevInstructionCount.current = instructions.length;
  }, [instructions.length]);

  useEffect(() => {
    if (focusCompanion && !initialCompanionQuestion?.trim()) {
      questionInput.current?.focus({ preventScroll: true });
      questionInput.current?.scrollIntoView({ block: "center" });
    }
  }, [focusCompanion, initialCompanionQuestion]);

  useEffect(() => {
    const pending = initialCompanionQuestion?.trim();
    if (!pending || handledInitial.current === pending) return;
    handledInitial.current = pending;
    onConsumeInitialQuestion?.();
    if (screenFreeTextRedFlags(pending).matched) {
      submitReport(pending);
      return;
    }
    if (canAsk) void sendCompanionText(pending);
  }, [initialCompanionQuestion]);

  useEffect(() => {
    const unsubscribe = outbox.subscribe(() => {
      if (outbox.accessStatus) onAccess(outbox.accessStatus);
      else redraw();
    });
    outbox.start();
    const connection = () => setNetworkOffline(!navigator.onLine);
    window.addEventListener("online", connection);
    window.addEventListener("offline", connection);
    return () => {
      unsubscribe();
      outbox.stop();
      window.removeEventListener("online", connection);
      window.removeEventListener("offline", connection);
    };
  }, [outbox, onAccess]);

  useEffect(() => {
    if (!canAsk) { activeQuestion.current?.abort(); setCompanionHistory([]); }
    return () => { activeQuestion.current?.abort(); };
  }, [canAsk]);
  useEffect(() => { if (emergency) onEmergency(); }, [emergency, onEmergency]);
  useEffect(() => { if (data.chaos_offline === false || data.llm_chaos_offline === false) setServerOffline(false); }, [data]);

  const urgentKey = outbox.history.filter(e => e.urgent).at(-1)?.key ?? "";
  useLayoutEffect(() => {
    if (!emergency) { urgentCard.remove(); return; }
    if (!urgentCard.isConnected) cardSlot.current?.append(urgentCard);
    const frame = requestAnimationFrame(() => {
      urgentCard.scrollIntoView({ block: "start" });
      if (!urgentCard.contains(document.activeElement))
        urgentCard.querySelector<HTMLHeadingElement>("#urgent-title")?.focus({ preventScroll: true });
    });
    return () => { cancelAnimationFrame(frame); };
  }, [emergency, urgentCard, urgentKey]);
  useLayoutEffect(() => () => { urgentCard.remove(); }, [urgentCard]);

  useLayoutEffect(() => {
    if (!activeConfirm) return;
    const frame = requestAnimationFrame(() => {
      const prompt = confirmPrompt.current;
      prompt?.scrollIntoView({ block: "start" });
      if (!prompt?.parentElement?.contains(document.activeElement)) prompt?.focus({ preventScroll: true });
    });
    return () => cancelAnimationFrame(frame);
  }, [activeConfirm]);

  function openEmergency() {
    // Prepare the card off-document at verification. The tap only attaches it.
    if (!urgentCard.isConnected) cardSlot.current?.append(urgentCard);
    activeQuestion.current?.abort();
    flushSync(() => { setLocalEmergency(true); setLocalCircuit(true); setAfterText(""); setCompanionHistory([]); });
  }

  function choose(option: Option, checked: boolean) {
    if (!checked) {
      setSelected(previous => previous.filter(id => id !== option.id));
      return;
    }
    if (option.red_flag) openEmergency();
    setSelected(previous => option.red_flag ? [...new Set([...previous.filter(id => id !== "none"), option.id])] : ["none"]);
    if (option.red_flag) {
      outbox.enqueue({ item_id: "pe.symptom_check", selected_option_id: option.id, red_flag: true }, option.id);
    }
  }

  function submitSelection() {
    if (!selected.length) return;
    for (const option of PE_SYMPTOM_CHECK.options.filter(opt => selected.includes(opt.id))) {
      const key = outbox.enqueue({ item_id: "pe.symptom_check", selected_option_id: option.id, red_flag: option.red_flag }, option.id);
      if (!option.red_flag) { setLastSent(key); setAfterText(PE_SYMPTOM_CHECK.after_text.none); }
    }
    outbox.submitChecklist();
    setEditingChecklist(false);
    outbox.retry();
  }

  function submitReport(text: string) {
    const result = screenFreeTextRedFlags(text);
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const id = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    if (result.openCompanionCircuit) {
      activeQuestion.current?.abort();
      const key = optionKey(token, "pe.symptom_check", id);
      flushSync(() => { setLocalCircuit(true); setCompanionHistory([]); setConfirm(key); });
      const symptom = namedSymptom(text);
      if (symptom) reportSymptoms.current.set(key, symptom);
    }
    const key = outbox.enqueue({ item_id: "pe.symptom_check", type: "symptom_report", text,
      possible_red_flag: result.matched, matched_terms: result.matchedTerms }, id);
    setLastSent(key);
    setAfterText("");
    setReport("");
  }

  function answerConfirm(option: typeof confirmItem.options[number]) {
    if (!activeConfirm) return;
    if (option.red_flag) openEmergency();
    const id = activeConfirm.slice(activeConfirm.lastIndexOf(":") + 1) + ":" + option.id;
    setLastSent(outbox.enqueue({ item_id: "pe.symptom_confirm", selected_option_id: option.id,
      red_flag: option.red_flag }, id, activeConfirm));
    setAfterText(option.red_flag ? "" : confirmItem.after_text.no);
    const history = outbox.history;
    setConfirm(history.find(e => e.possible && !history.some(choice => choice.after === e.key))?.key);
  }

  async function sendCompanionText(rawText: string) {
    const text = rawText.trim();
    if (!text) return;
    if (screenFreeTextRedFlags(text).matched) { submitReport(text); setQuestion(""); return; }
    if (!canAsk || activeQuestion.current) return;
    const controller = new AbortController();
    activeQuestion.current = controller;
    setAsking(true); setQuestionError("");
    try {
      const res = await fetch(linkPath(token) + "/companion", { method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }), signal: controller.signal });
      if ([401, 423].includes(res.status)) return onAccess(res.status);
      const body = await readReply(res);
      if (controller.signal.aborted) return;
      const errCode = record(body.error).code;
      if (body.emergency === true || body.emergency_now === true) { openEmergency(); setServerPaused(true); setQuestion(""); return; }
      const redFlagPause = body.possible_red_flag === true || Boolean(body.confirm_item)
        || body.companion_banner === COMPANION_BANNERS.paused_emergency;
      const chaosOff = body.chaos_offline === true || body.llm_chaos_offline === true
        || res.status === 503 || errCode === "LLM_CHAOS_OFFLINE";
      if (redFlagPause) {
        setServerPaused(true); setCompanionHistory([]); setQuestion("");
        if (body.confirm_item) setConfirm("server:companion");
        return;
      }
      if (chaosOff) {
        setServerOffline(true); setCompanionHistory([]); return;
      }
      if (body.circuit_breaker_open === true) {
        setServerPaused(true); setCompanionHistory([]); setQuestion("");
        return;
      }
      if (res.status === 403) return onAccess(403);
      const answerText = typeof body.answer === "string" ? body.answer : typeof body.reply === "string" ? body.reply : "";
      if (!res.ok || body.discloses_result === true || !isPatientText(answerText)) throw new Error();
      setCompanionHistory(previous => [...previous, { question: text, answer: answerText }]);
      setQuestion("");
    } catch {
      if (!controller.signal.aborted) setQuestionError("We could not answer your question right now. Please try again.");
    } finally { activeQuestion.current = null; setAsking(false); }
  }

  async function ask(event: FormEvent) {
    event.preventDefault();
    await sendCompanionText(question);
  }

  const urgentEntries = outbox.history.filter(e => e.urgent);
  const receipt = urgentEntries.length > 0
    ? urgentEntries.every(e => !e.body)
    : data.care_team_alerted === true;
  const reported = new Set([...selected, ...reportedOptions(data)]);
  for (const entry of urgentEntries) {
    if (entry.item === "pe.symptom_check" && entry.option) reported.add(entry.option);
  }
  const selectedLabels = PE_SYMPTOM_CHECK.options.filter(opt => reported.has(opt.id)).map(opt => opt.label);
  const facts = data.ems_facts ?? data.ems_summary_card ?? data.ems_card ?? data.verified_facts;
  // An older server receipt cannot confirm a newly pending emergency in the expanded card.
  const summaryFacts = summary && urgentEntries.length && !receipt
    ? { ...record(facts), care_team_alerted: false } : facts;
  const symptomLabels = [...selectedLabels, ...confirmedReportSymptoms(data)];
  for (const entry of outbox.history) {
    const symptom = entry.option === "yes" && entry.after && reportSymptoms.current.get(entry.after);
    if (symptom) symptomLabels.push(symptom);
  }
  const sent = lastSent && outbox.history.some(e => e.key === lastSent && !e.body);
  const summarySymptoms = [...new Set(symptomLabels)];
  const checklistCollapsed = !editingChecklist && (outbox.checklistSubmitted || instructions.length > 0);
  return <>
    <div ref={cardSlot} />
    {createPortal(<>
      <h2 id="urgent-title" role="alert" tabIndex={-1}>{SN_EMERGENCY_NOW.title}</h2>
      <p>{SN_EMERGENCY_NOW.instruction}</p>
      <SafeTelLink phone="911" label={SN_EMERGENCY_NOW.button_label} config={config} className="dial" />
      <p className="receipt" role="status">{receipt ? SN_EMERGENCY_NOW.status_confirmed : SN_EMERGENCY_NOW.status_sending}</p>
      <button className="summary-toggle" aria-expanded={summary} onClick={() => setSummary(!summary)}>{EMS_SUMMARY_CARD.button_label}</button>
      {summary && <ul data-testid="ems-summary-card">{buildEmsSummaryLines(summaryFacts, symptomLabels, receipt).map(line => <li key={line}>{line}</li>)}</ul>}
    </>, urgentCard)}
    <CareTeamInstructionCard instructions={instructions} config={config} />
    {pausedForEmergency || circuitBreakerOpen || chaosOffline ? <p className="assistant-status" role="status" data-testid="companion-status">
      {pausedForEmergency
        ? COMPANION_BANNERS.paused_emergency
        : chaosOffline
          ? COMPANION_BANNERS.offline
          : negativeConfirm
            ? "Assistant paused while your care team reviews your response."
            : COMPANION_BANNERS.offline}</p> : null}
    {delivered.map(text => <section className="sheet" key={text}><ContactText text={text} config={config} /></section>)}
    {activeConfirm && <section className="sheet" aria-labelledby="confirm-prompt">
      <h2 ref={confirmPrompt} id="confirm-prompt" tabIndex={-1}>{confirmItem.prompt}</h2>
      {confirmItem.options.map(opt => <button className={opt.red_flag ? "primary" : "secondary"} key={opt.id}
        onClick={() => answerConfirm(opt)}>{opt.label}</button>)}
    </section>}
    {!closed && (checklistCollapsed
      ? <section className="sheet checklist-summary" data-testid="symptom-checklist-summary">
          <div className="checklist-summary-head">
            <h2>{summarySymptoms.length ? "Symptoms submitted" : "Symptom check-in"}</h2>
            <button type="button" className="checklist-toggle" onClick={() => {
              if (summarySymptoms.length) {
                outbox.beginChecklistUpdate();
                setSelected([]);
                setLastSent("");
                setAfterText("");
              }
              setEditingChecklist(true);
            }}>
              {summarySymptoms.length ? "Update" : "Show checklist"}
            </button>
          </div>
          {summarySymptoms.length > 0 && <p className="checklist-summary-items">{summarySymptoms.join(", ")}</p>}
          {sent && (afterText || !emergency && !activeConfirm) && <p role="status">{afterText || "Response sent."}</p>}
          {lastSent && !sent && !emergency && <p role="status">Sending your response...</p>}
        </section>
      : <section className="sheet">
          <fieldset><legend>{PE_SYMPTOM_CHECK.prompt}</legend>
            <div className="options">{PE_SYMPTOM_CHECK.options.map(option => <label className="option" key={option.id}>
              <input type="checkbox" checked={selected.includes(option.id)} onChange={e => choose(option, e.target.checked)} />
              {option.label}</label>)}</div>
          </fieldset>
          <button className="primary" onClick={submitSelection} disabled={!selected.length}>Send response</button>
          <button type="button" className="explain" role="link" aria-controls="own-words" aria-expanded={expanded}
            onClick={() => setExpanded(!expanded)}>{PE_SYMPTOM_CHECK.free_text_link.label}</button>
          {expanded && <form id="own-words" onSubmit={e => { e.preventDefault(); if (report.trim()) submitReport(report.trim()); }}>
            <label htmlFor="report">{PE_SYMPTOM_CHECK.free_text_link.prompt}</label>
            <textarea id="report" required value={report} enterKeyHint="send" onKeyDown={submitOnEnter} onChange={e => setReport(e.target.value)} />
            <button className="secondary" disabled={!report.trim()}>Send to care team</button>
          </form>}
          {sent && (afterText || !emergency && !activeConfirm) && <p role="status">{afterText || "Response sent."}</p>}
          {lastSent && !sent && !emergency && <p role="status">Sending your response...</p>}
        </section>)}
    {outbox.deliveryDelayed && !outbox.allConfirmed && <p role="status">Waiting for a connection. Keep this page open.</p>}
    {outbox.storageIssue && <p role="status">This browser could not save your check-in. Keep this page open.</p>}
    {outbox.rejected && <p role="alert">We could not send your response. <ContactText text={CLINICAL_STRINGS.items["notice.handoff_human"].text} config={config} /></p>}
    {canAsk && <form className="sheet" data-testid="companion-drawer" onSubmit={ask}>
      <label htmlFor="question">Questions about your visit?</label>
      <p className="companion-hint">Ask about parking, check-in, or what to expect at your visit. For urgent symptoms, use the checklist above or call 911.</p>
      {companionHistory.length > 0 && <div className="companion-history" data-testid="companion-answer" role="status">
        {companionHistory.map((item, idx) => <div className="companion-turn" key={idx}>
          <p className="companion-q">{item.question}</p>
          <p className="companion-a"><ContactText text={item.answer} config={config} /></p>
        </div>)}
      </div>}
      <textarea id="question" ref={questionInput} value={question} required enterKeyHint="send" onKeyDown={submitOnEnter} onChange={e => setQuestion(e.target.value)} />
      <button className="secondary" disabled={!question.trim() || asking}>{asking ? "Getting answer..." : "Ask a question"}</button>
      {questionError && <p role="alert">{questionError}</p>}
    </form>}
    {canAsk && <CompanionLauncher input={questionInput} replies={companionHistory.length} />}
  </>;
}
