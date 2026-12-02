import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { humanize, isOpenThread, messages, reason, type Thread } from "./api";
import { ClinicalText } from "./ClinicalText";
import { readable } from "./evidence";
import { NOT_STARTED, type ClinicalSession } from "./inbox";
import { useFeed } from "./sync";
import { isTimerChurn, postInterject } from "./wire";

type Resolve = (row: ClinicalSession) => Promise<Thread>;

export const NO_CHART_THREAD = "No active radiology thread for this chart yet.";

function Conversation({ row, token, resolve, openChart, startable, lockedTo }: {
  row: ClinicalSession; token: string; resolve: Resolve; openChart: (thread: Thread) => void; startable: boolean;
  // Inside a chart the drawer belongs to that one thread; nothing else may be opened or posted.
  lockedTo?: string;
}) {
  const id = row.thread?.thread_id;
  const load = useCallback((signal: AbortSignal) => id ? messages(id, token, signal) : Promise.resolve([]), [id, token]);
  const feed = useFeed(load);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  // Without an episode, browsing works but nothing is posted or started from this drawer.
  const waiting = !row.thread && (!startable || Boolean(lockedTo));
  async function act(post: boolean) {
    if (busy || (post && !draft.trim())) return;
    if (waiting) {
      setError(NOT_STARTED);
      return;
    }
    setBusy(true);
    setError("");
    try {
      const thread = await resolve(row);
      if (lockedTo && thread.thread_id !== lockedTo) throw new Error(NO_CHART_THREAD);
      if (post) {
        await postInterject(token, thread.thread_id, draft.trim());
        setDraft("");
        feed.refresh();
      } else if (mounted.current) {
        openChart(thread);
      }
    } catch (e) {
      setError(reason(e));
    } finally {
      setBusy(false);
    }
  }
  // Network timer bookkeeping stays in the audit trail, not in the clinician's conversation.
  const notes = (feed.data ?? []).filter(m => m.thread_id === id && !isTimerChurn(m)).flatMap(m => {
    const text = m.body.text || m.body.summary || m.body.note || m.body.rendered_text;
    const sender = m.sender.actor_type === "system" ? "Hilum network" : humanize(m.sender.role, true);
    return text ? [{ id: m.message_id, sender, text: readable(text) }] : [];
  }).slice(-5);
  const log = useRef<HTMLDivElement>(null);
  const latest = notes.at(-1)?.id;
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [latest]);
  const closed = row.thread && !isOpenThread(row.thread);
  return (
    <div className="chat-conversation" aria-label={row.name + " conversation"}>
      <div className="chat-chart"><strong>{row.name}</strong>
        {!lockedTo && <button type="button" className="link" disabled={busy} onClick={() => void act(false)}>Open full chart</button>}
      </div>
      <div ref={log} className="chat-messages" role="log" aria-label="Recent messages">
        {notes.map(n => <p key={n.id}><strong>{n.sender}</strong> <ClinicalText text={n.text} /></p>)}
        {!notes.length && !feed.error && <p>{id && !feed.data ? "Loading messages…" : waiting ? "Not started yet." : "No messages yet."}</p>}
      </div>
      {(error || feed.error) && <p role={error === NOT_STARTED ? "status" : "alert"}>{error || feed.error}</p>}
      <form onSubmit={(event: FormEvent) => { event.preventDefault(); void act(true); }}>
        <input aria-label="Message care team" placeholder="Type a note or clinical reply..." value={draft}
          onChange={e => setDraft(e.target.value)} disabled={busy || closed || waiting} />
        <button className="primary" disabled={busy || closed || waiting || !draft.trim()}>Post</button>
      </form>
    </div>
  );
}

function HilumMark() {
  return <img src="/mark.svg" alt="" width={20} height={20} decoding="async" />;
}

export function ClinicianChat({
  sessions, history = [], token, autoExpand, activeId, unread, resolve, openChart, markRead, personaId, startable = true,
}: {
  sessions: ClinicalSession[]; history?: ClinicalSession[]; token: string; personaId: string; autoExpand: boolean;
  activeId?: string; startable?: boolean;
  unread: (row: ClinicalSession) => boolean; resolve: Resolve;
  openChart: (thread: Thread) => void; markRead: (thread: Thread) => void;
}) {
  const [chatOpen, setChatOpen] = useState(false);
  const [selected, select] = useState("");
  const announced = useRef(new Set<string>());
  // Inside a chart the drawer is locked to that chart's thread: no prior selection, no fallback,
  // no urgent switch to another patient, and no multi-patient list.
  const locked = Boolean(activeId);
  const chartRow = activeId
    ? [...sessions, ...history].find(s => s.thread?.thread_id === activeId)
    : undefined;
  // Only an open Cat 1 critical episode auto-opens the drawer or marks the launcher urgent.
  const urgentSessions = sessions.filter(s => s.rank === 0 && s.thread && isOpenThread(s.thread));
  const dismissalKey = (id: string) => `daylight.chat.dismissed.${personaId}.${id}`;
  useEffect(() => {
    if (!autoExpand || locked) return;
    const next = urgentSessions.find(s => {
      const id = s.thread!.thread_id;
      return !announced.current.has(id) && !sessionStorage.getItem(dismissalKey(id));
    });
    if (next) {
      for (const session of urgentSessions) announced.current.add(session.thread!.thread_id);
      select(next.key);
      setChatOpen(true);
    }
  }, [urgentSessions, autoExpand, personaId, locked]);
  function close() {
    // Closing dismisses only the urgent conversations this drawer could show.
    const shown = locked ? urgentSessions.filter(s => s.thread?.thread_id === activeId) : urgentSessions;
    for (const session of shown) sessionStorage.setItem(dismissalKey(session.thread!.thread_id), "1");
    setChatOpen(false);
  }
  const row = locked ? chartRow : sessions.find(s => s.key === selected) ?? sessions[0];
  const rowThread = row?.thread;
  useEffect(() => {
    if (chatOpen && rowThread) markRead(rowThread);
  }, [chatOpen, rowThread, markRead]);
  // Inside a chart the badge speaks for that chart only.
  const scope = locked ? (chartRow ? [chartRow] : []) : sessions;
  const unreadCount = scope.filter(s => s.thread && unread(s)).length;
  const urgent = scope.some(s => s.rank === 0 && s.thread && isOpenThread(s.thread));
  const badge = urgent ? "urgent alert" : unreadCount ? `${unreadCount} unread` : "";
  return (
    <>
      <button type="button" className={["clinician-chat-launcher", urgent && "is-urgent",
        unreadCount > 0 && "has-unread", chatOpen && "is-open"].filter(Boolean).join(" ")}
        data-testid="clinician-chat-launcher" aria-label="Hilum Chat" title={badge ? `Hilum Chat · ${badge}` : "Hilum Chat"}
        data-badge={badge || undefined} aria-expanded={chatOpen} aria-controls="clinician-chat-drawer"
        onClick={() => chatOpen ? close() : setChatOpen(true)}>
        <HilumMark />
        {badge && <span className="chat-dot" aria-hidden="true" />}
      </button>
      <section id="clinician-chat-drawer" data-testid="clinician-chat-drawer" className="clinician-chat-drawer"
        role="region" aria-label="Hilum clinical chat" hidden={!chatOpen}>
        {chatOpen && <>
          {!locked && (
            <div className="chat-sessions" role="group" aria-label="Clinical conversations">
              {sessions.map(s => (
                <button key={s.key} type="button" aria-pressed={s.key === row?.key} onClick={() => select(s.key)}>
                  <span>{unread(s) && <span className="unread-dot" aria-label="Unread" />}{s.name}</span>
                  <span className={"inbox-chip priority-" + s.rank}>{s.status}</span>
                </button>
              ))}
            </div>
          )}
          {row ? (
            <Conversation key={row.key} row={row} token={token} resolve={resolve} startable={startable}
              lockedTo={activeId} openChart={thread => { close(); openChart(thread); }} />
          ) : (
            <div className="chat-conversation chat-empty" role="status" data-testid="chat-no-thread">
              <p>{locked ? NO_CHART_THREAD : "No conversations yet."}</p>
            </div>
          )}
        </>}
      </section>
    </>
  );
}
