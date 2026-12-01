import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { humanize, isOpenThread, messages, reason, type Thread } from "./api";
import { readable } from "./evidence";
import { NOT_STARTED, type ClinicalSession } from "./inbox";
import { useFeed } from "./sync";
import { postInterject } from "./wire";

type Resolve = (row: ClinicalSession) => Promise<Thread>;

function Conversation({ row, token, resolve, openChart, startable }: {
  row: ClinicalSession; token: string; resolve: Resolve; openChart: (thread: Thread) => void; startable: boolean;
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
  const waiting = !row.thread && !startable;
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
  const notes = (feed.data ?? []).filter(m => m.thread_id === id).flatMap(m => {
    const text = m.body.text || m.body.summary || m.body.note || m.body.rendered_text;
    return text ? [{ id: m.message_id, sender: humanize(m.sender.role, true), text: readable(text) }] : [];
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
        <button type="button" className="link" disabled={busy} onClick={() => void act(false)}>Open full chart</button>
      </div>
      <div ref={log} className="chat-messages" role="log" aria-label="Recent messages">
        {notes.map(n => <p key={n.id}><strong>{n.sender}</strong> {n.text}</p>)}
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

export function ClinicianChat({
  sessions, token, autoExpand, activeId, unread, resolve, openChart, markRead, personaId, startable = true,
}: {
  sessions: ClinicalSession[]; token: string; personaId: string; autoExpand: boolean; activeId?: string; startable?: boolean;
  unread: (row: ClinicalSession) => boolean; resolve: Resolve;
  openChart: (thread: Thread) => void; markRead: (thread: Thread) => void;
}) {
  const [chatOpen, setChatOpen] = useState(false);
  const [selected, select] = useState("");
  const announced = useRef(new Set<string>());
  const urgentSessions = sessions.filter(s => s.status === "Urgent" && s.thread && isOpenThread(s.thread));
  const dismissalKey = (id: string) => `daylight.chat.dismissed.${personaId}.${id}`;
  useEffect(() => {
    if (!autoExpand) return;
    const next = urgentSessions.find(s => {
      const id = s.thread!.thread_id;
      return !announced.current.has(id) && !sessionStorage.getItem(dismissalKey(id));
    });
    if (next) {
      for (const session of urgentSessions) announced.current.add(session.thread!.thread_id);
      select(next.key);
      setChatOpen(true);
    }
  }, [urgentSessions, autoExpand, personaId]);
  function close() {
    for (const session of urgentSessions) sessionStorage.setItem(dismissalKey(session.thread!.thread_id), "1");
    setChatOpen(false);
  }
  const row = sessions.find(s => s.key === selected)
    ?? (activeId ? sessions.find(s => s.thread?.thread_id === activeId) : undefined)
    ?? sessions[0];
  useEffect(() => {
    if (chatOpen && row.thread) markRead(row.thread);
  }, [chatOpen, row.thread, markRead]);
  const unreadCount = sessions.filter(s => s.thread && unread(s)).length;
  const urgent = urgentSessions.length > 0;
  return (
    <>
      <button type="button" className={["clinician-chat-launcher", urgent && "is-urgent",
        unreadCount > 0 && "has-unread", chatOpen && "is-open"].filter(Boolean).join(" ")}
        data-testid="clinician-chat-launcher" aria-expanded={chatOpen} aria-controls="clinician-chat-drawer"
        onClick={() => chatOpen ? close() : setChatOpen(true)}>
        <img src="/mark.svg" alt="" width={14} height={14} /> Hilum Chat
        {urgent || unreadCount > 0 ? <span className="chat-count" aria-label={urgent ? "Urgent alert" : unreadCount + " unread"}>
          {urgent ? "!" : unreadCount}
        </span> : null}
      </button>
      <section id="clinician-chat-drawer" data-testid="clinician-chat-drawer" className="clinician-chat-drawer"
        role="region" aria-label="Hilum clinical chat" hidden={!chatOpen}>
        {chatOpen && <>
          <div className="chat-sessions" role="group" aria-label="Clinical conversations">
            {sessions.map(s => (
              <button key={s.key} type="button" aria-pressed={s.key === row.key} onClick={() => select(s.key)}>
                <span>{unread(s) && <span className="unread-dot" aria-label="Unread" />}{s.name}</span>
                <span className={"inbox-chip priority-" + s.rank}>{s.status}</span>
              </button>
            ))}
          </div>
          <Conversation key={row.key} row={row} token={token} resolve={resolve} startable={startable}
            openChart={thread => { close(); openChart(thread); }} />
        </>}
      </section>
    </>
  );
}
