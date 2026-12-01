import { useEffect, useLayoutEffect, useReducer, useRef, useState, type FormEvent } from "react";
import { createPortal, flushSync } from "react-dom";
// English constants: server replies are compared with these, and the 911 dispatcher card stays English.
import { CLINICAL_STRINGS, COMPANION_BANNERS, PE_SYMPTOM_CHECK } from "../../shared/clinical-strings";
import { ContactText, SafeTelLink } from "./SafeTelLink";
import type { Config } from "./config";
import { buildEmsSummaryLines, CASE_A_FACTS, record } from "./emsCard";
import { hasEmergency, notices, pendingConfirmId, readReply, reportedOptions } from "./gateway";
import { linkPath, optionKey, OutboxQueue } from "./outbox";
import type { PatientStrings } from "./i18n";
import { emergencyNumber, isPatientText, screenFreeTextRedFlags } from "./safety";

type Option = typeof PE_SYMPTOM_CHECK.options[number];
type CompanionEntry = { question: string; answer: string };

export function CheckIn({ token, config, data, onAccess, onEmergency, strings = CLINICAL_STRINGS, locale = "en" }: {
  token: string; config: Config; data: Record<string, unknown>; onAccess: (status: number) => void; onEmergency: () => void;
  strings?: PatientStrings; locale?: string;
}) {
  // Patient-visible copy in the patient's language. Ids and red_flag flags are the English ones.
  const symptomCheck = strings.items["pe.symptom_check"];
  const confirmItem = strings.items["pe.symptom_confirm"];
  const emergencyNow = strings.items["sn.emergency_now"];
  const ui = strings.patient_ui;
  const [outbox] = useState(() => new OutboxQueue(token));
  const [, redraw] = useReducer(n => n + 1, 0);
  const [selected, setSelected] = useState<string[]>(() => [...new Set([...reportedOptions(data), ...outbox.history
    .filter(e => e.item === "pe.symptom_check" && e.option).map(e => e.option!)])]);
  const [localEmergency, setLocalEmergency] = useState(() => outbox.history.some(e => e.urgent));
  const [localCircuit, setLocalCircuit] = useState(() => outbox.historyUnknown || outbox.history.some(e => e.urgent || e.possible));
  const [confirm, setConfirm] = useState(() => outbox.history.filter(e => e.possible && !outbox.history.some(choice => choice.after === e.key)).at(-1)?.key);
  const [summary, setSummary] = useState(false);
  const [expanded, setExpanded] = useState(false);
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
  const pausedForEmergency = localCircuit || emergency || serverPaused || Boolean(serverConfirm)
    || data.companion_banner === COMPANION_BANNERS.paused_emergency
    || (data.circuit_breaker_open === true && data.companion_banner !== COMPANION_BANNERS.offline && !chaosOffline);
  const circuitBreakerOpen = pausedForEmergency || data.circuit_breaker_open === true;
  const delivered = notices(data, strings);
  const closed = delivered.includes(strings.items["notice.thread_closed"].text)
    || delivered.includes(strings.items["notice.handoff_human"].text);
  // The companion answers in English only and its guards are English, so other languages do not get it.
  const canAsk = locale === "en" && !circuitBreakerOpen && !chaosOffline && !closed && data.companion_enabled !== false;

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

  useLayoutEffect(() => {
    if (!emergency) return;
    if (!urgentCard.isConnected) cardSlot.current?.append(urgentCard);
    return () => urgentCard.remove();
  }, [emergency, urgentCard]);

  function openEmergency() {
    // Prepare the card off-document at verification. The tap only attaches it.
    if (!urgentCard.isConnected) cardSlot.current?.append(urgentCard);
    activeQuestion.current?.abort();
    flushSync(() => { setLocalEmergency(true); setLocalCircuit(true); setAfterText(""); setCompanionHistory([]); });
    if (!emergency) requestAnimationFrame(() => urgentCard.scrollIntoView({ block: "nearest" }));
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
    for (const option of symptomCheck.options.filter(opt => selected.includes(opt.id))) {
      const key = outbox.enqueue({ item_id: "pe.symptom_check", selected_option_id: option.id, red_flag: option.red_flag }, option.id);
      if (!option.red_flag) { setLastSent(key); setAfterText(symptomCheck.after_text.none); }
    }
    outbox.retry();
  }

  function submitReport(text: string) {
    const result = screenFreeTextRedFlags(text);
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const id = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    if (result.openCompanionCircuit) {
      activeQuestion.current?.abort();
      flushSync(() => { setLocalCircuit(true); setCompanionHistory([]); setConfirm(optionKey(token, "pe.symptom_check", id)); });
    }
    const key = outbox.enqueue({ item_id: "pe.symptom_check", type: "symptom_report", text,
      possible_red_flag: result.matched, matched_terms: result.matchedTerms,
      ...(locale !== "en" && { locale }) }, id);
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

  async function ask(event: FormEvent) {
    event.preventDefault();
    const text = question.trim();
    if (!text || !canAsk || activeQuestion.current) return;
    if (screenFreeTextRedFlags(text).matched) { submitReport(text); setQuestion(""); return; }
    const controller = new AbortController();
    activeQuestion.current = controller;
    setAsking(true); setQuestionError("");
    try {
      const res = await fetch(linkPath(token) + "/companion", { method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(locale === "en" ? { text } : { text, locale }), signal: controller.signal });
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
      if (!controller.signal.aborted) setQuestionError(ui.question_error);
    } finally { activeQuestion.current = null; setAsking(false); }
  }

  const receipt = outbox.allConfirmed && outbox.history.some(e => e.urgent) ||
    data.care_team_alerted === true && outbox.history.every(e => !e.body);
  const reported = new Set([...selected, ...reportedOptions(data)]);
  // English labels: the card is read to an English-speaking 911 dispatcher.
  const selectedLabels = PE_SYMPTOM_CHECK.options.filter(opt => reported.has(opt.id)).map(opt => opt.label);
  const rawEms = data.ems_facts ?? data.ems_summary_card ?? data.ems_card ?? data.verified_facts;
  const facts = rawEms === undefined && config.standalone ? CASE_A_FACTS : rawEms;
  const sent = lastSent && outbox.history.some(e => e.key === lastSent && !e.body);
  return <>
    <div ref={cardSlot} />
    {createPortal(<>
      <h2 id="urgent-title" role="alert">{emergencyNow.title}</h2>
      <p>{emergencyNow.instruction}</p>
      <SafeTelLink phone={emergencyNumber()} label={emergencyNow.button_label} config={config} className="dial" />
      <p className="receipt" role="status">{receipt ? emergencyNow.status_confirmed : emergencyNow.status_sending}</p>
      <button className="summary-toggle" aria-expanded={summary} onClick={() => setSummary(!summary)}>{strings.ems_summary_card.button_label}</button>
      {summary && <ul data-testid="ems-summary-card" lang="en" dir="ltr">{buildEmsSummaryLines(facts, selectedLabels, receipt).map(line => <li key={line}>{line}</li>)}</ul>}
    </>, urgentCard)}
    {pausedForEmergency || circuitBreakerOpen || chaosOffline ? <p className="assistant-status" role="status" data-testid="companion-status">
      {pausedForEmergency ? strings.companion_banners.paused_emergency : strings.companion_banners.offline}</p> : null}
    {delivered.map(text => <section className="sheet" key={text}><ContactText text={text} config={config} /></section>)}
    {activeConfirm && <section className="sheet" aria-labelledby="confirm-prompt">
      <h2 id="confirm-prompt">{confirmItem.prompt}</h2>
      {confirmItem.options.map(opt => <button className={opt.red_flag ? "primary" : "secondary"} key={opt.id}
        onClick={() => answerConfirm(opt)}>{opt.label}</button>)}
    </section>}
    {!closed && <section className="sheet">
      <fieldset><legend>{symptomCheck.prompt}</legend>
        <div className="options">{symptomCheck.options.map(option => <label className="option" key={option.id}>
          <input type="checkbox" checked={selected.includes(option.id)} onChange={e => choose(option, e.target.checked)} />
          {option.label}</label>)}</div>
      </fieldset>
      <button className="primary" onClick={submitSelection} disabled={!selected.length}>{ui.send_response}</button>
      <a className="explain" href="#own-words" aria-expanded={expanded} onClick={event => {
        event.preventDefault(); setExpanded(!expanded);
      }}>{symptomCheck.free_text_link.label}</a>
      {expanded && <form id="own-words" onSubmit={e => { e.preventDefault(); if (report.trim()) submitReport(report.trim()); }}>
        <label htmlFor="report">{symptomCheck.free_text_link.prompt}</label>
        <textarea id="report" required value={report} onChange={e => setReport(e.target.value)} />
        <button className="secondary" disabled={!report.trim()}>{ui.send_to_care_team}</button>
      </form>}
      {sent && (afterText || !emergency && !activeConfirm) && <p role="status">{afterText || ui.response_sent}</p>}
      {lastSent && !sent && !emergency && <p role="status">{ui.sending}</p>}
    </section>}
    {outbox.deliveryDelayed && !outbox.allConfirmed && <p role="status">{ui.waiting_connection}</p>}
    {outbox.storageIssue && <p role="status">{ui.storage_issue}</p>}
    {outbox.rejected && <p role="alert">{ui.rejected} <ContactText text={strings.items["notice.handoff_human"].text} config={config} /></p>}
    {canAsk && <form className="sheet" data-testid="companion-drawer" onSubmit={ask}>
      <label htmlFor="question">{ui.companion_label}</label>
      <p className="companion-hint">{ui.companion_hint}</p>
      {companionHistory.length > 0 && <div className="companion-history" data-testid="companion-answer" role="status">
        {companionHistory.map((item, idx) => <div className="companion-turn" key={idx}>
          <p className="companion-q">{item.question}</p>
          <p className="companion-a"><ContactText text={item.answer} config={config} /></p>
        </div>)}
      </div>}
      <textarea id="question" value={question} required onChange={e => setQuestion(e.target.value)} />
      <button className="secondary" disabled={!question.trim() || asking}>{asking ? ui.asking : ui.ask_button}</button>
      {questionError && <p role="alert">{questionError}</p>}
    </form>}
  </>;
}
