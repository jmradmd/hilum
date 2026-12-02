import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { CHAOS_OFFLINE_BADGE, RegulatoryBar } from "../../shared";
import {
  api,
  canReceive,
  CATEGORY_LABEL,
  clockUtc,
  config,
  dedupeThreads,
  heroAccession,
  humanize,
  isHero,
  isOpenThread,
  list,
  part,
  personas,
  reason,
  RequestFailure,
  threadPath,
  withEmbed,
  type ChartPatient,
  type Persona,
  type Thread,
} from "./api";
import { CASE_BY_ID, type CaseId } from "./cases";
import { caseResolver, indexSessions, NOT_STARTED_STATUS, type ClinicalSession } from "./inbox";
import { ClinicianChat } from "./ClinicianChat";
import { CaseView } from "./CaseView";
import { DirectoryView } from "./DirectoryView";
import { NavigatorView } from "./NavigatorView";
import { StageView, trustedLocalOrigin } from "./StageView";
import { PhoneStatusBar } from "./StatusBar";
import { readable } from "./evidence";
import { useFeed } from "./sync";

const SHORT_PERSONA_LABELS: Record<string, string> = {
  "demo-provider": "Dr. Rostova",
  "demo-covering-do": "Dr. Lee",
  "demo-covering-pa": "A. Rivera, PA",
  "demo-covering-np": "S. Carter, NP",
  "demo-navigator": "Care Nav",
  "demo-technologist": "Tech",
};

function shortPersonaLabel(p: Persona) {
  return SHORT_PERSONA_LABELS[p.participant_id] ?? p.name;
}

type InboxRow = { thread_id: string; patient?: ChartPatient };

// /stage opens the clinician pane on ?embed=1&unstarted=a|b|c|d&episode=N before any episode exists.
function unstartedCase(params: URLSearchParams): CaseId | undefined {
  const raw = params.get("unstarted");
  return params.get("embed") === "1" && (raw === "a" || raw === "b" || raw === "c" || raw === "d") ? raw : undefined;
}

// Calm placeholder for the selected stage case: nothing is created, acknowledged or alerted yet.
function UnstartedCase({ caseId }: { caseId: CaseId }) {
  const spec = CASE_BY_ID[caseId];
  const row = indexSessions([]).sessions.find((s) => s.key === caseId);
  return (
    <section className="panel unstarted-case" data-testid="unstarted-case" aria-label="Upcoming study">
      <div className="unstarted-head">
        <strong>{row?.name ?? "Patient"}</strong>
        {row?.ageSex && <small> · {row.ageSex}</small>}
      </div>
      <p className="unstarted-study">{spec.study}</p>
      <p className="muted">Radiology read in progress. Results appear here once the radiologist sends them.</p>
    </section>
  );
}

function InboxCard({ row, unread, open }: { row: ClinicalSession; unread: boolean; open: () => void }) {
  return (
    <div role="listitem">
      <button type="button" className={"inbox-card" + (row.thread && row.status === "Urgent" ? " urgent" : "")}
        data-testid={"inbox-row-" + row.key} onClick={open}>
        <span className="inbox-card-top">
          <strong className="inbox-patient">
            {unread && <span className="unread-dot" aria-label="Unread" />}
            {row.name}{row.ageSex && <small> · {row.ageSex}</small>}
          </strong>
          <span className={"inbox-chip priority-" + row.rank}>{row.status}</span>
        </span>
        <span className="inbox-study">{row.study} <span className={"category " + (row.thread ? "cat" + row.category : "cat-pending")}>Cat {row.category}</span></span>
        {row.summary ? <span className="inbox-finding">{row.summary}</span>
          : row.status === NOT_STARTED_STATUS && <span className="inbox-finding">Pending radiology read</span>}
        {row.time && <small className="inbox-card-meta">{row.thread ? "Updated" : "Study"} · {row.time}</small>}
      </button>
    </div>
  );
}

function Inbox({
  token,
  persona,
  offline,
  onProvenance,
  onUnreadCount,
  children,
}: {
  token: string;
  persona: Persona;
  offline: boolean;
  onProvenance: (model?: string, fallback?: boolean) => void;
  onUnreadCount: (count: number) => void;
  children?: ReactNode;
}) {
  const params = new URLSearchParams(location.search),
    accession = params.get("accession"),
    requested = params.get("thread_id"),
    embedded = params.get("embed") === "1",
    unstarted = unstartedCase(params);
  // Lookup owns its own view. A standalone deep link (or an explicit chart open from ClinicianChat)
  // opens the detail view until the clinician goes back to the list. Inside /stage on dispatch
  // (`?thread_id=<id>&embed=1`), the pane stays on the inbox so the dispatched case is seen arriving
  // at the top; a row click opens it.
  const openOnLoad = Boolean(requested && (!embedded || params.get("focus") === "assistant"));
  const [selected, select] = useState(openOnLoad ? requested ?? "" : ""),
    [detail, setDetail] = useState(openOnLoad),
    [creating, setCreating] = useState(false),
    [err, setErr] = useState("");
  // An unstarted stage episode has no thread yet, so it never reads or binds an earlier one.
  // The thread named in the URL joins the index even before the thread list includes it.
  const load = useCallback(async (signal: AbortSignal) => {
    if (unstarted) return [];
    const rows = list<Thread>(await api("/v1/threads", token, undefined, signal), "threads");
    if (!requested || rows.some(t => t.thread_id === requested)) return rows;
    try {
      return [...rows, await api<Thread>(threadPath(requested), token, undefined, signal)];
    } catch (e) {
      // A persona outside the thread cannot read it; its inbox still lists everything else.
      if (e instanceof RequestFailure && [403, 404].includes(e.status)) return rows;
      throw e;
    }
  }, [token, unstarted, requested]);
  const loadPatients = useCallback(async (signal: AbortSignal) => {
    if (unstarted) return new Map<string, ChartPatient>();
    const rows = list<InboxRow>(await api("/pr/v1/inbox", token, undefined, signal), "threads", "inbox", "items");
    return new Map(rows.flatMap(r => r.patient ? [[r.thread_id, r.patient] as const] : []));
  }, [token, unstarted]);
  const feed = useFeed(load);
  const patients = useFeed(loadPatients).data;
  const all = feed.data ?? [];
  const indexed = indexSessions(all, patients, requested);
  const earlier = indexed.earlier;
  // Before the radiologist sends a finding, the inbox never previews it.
  const sessions = unstarted
    ? indexed.sessions.map((row) => ({ ...row, status: NOT_STARTED_STATUS, rank: 4, summary: undefined }))
    : indexed.sessions;
  const threads = accession ? all.filter(t => t.accession === accession)
    .sort((a, b) => Number(isOpenThread(b)) - Number(isOpenThread(a)) || b.updated_at.localeCompare(a.updated_at)) : all;
  const chosen = threads.find(t => t.thread_id === selected);
  // On initial stage load, follow the same newest open hero episode as the viewer.
  const hero = embedded && !unstarted && detail && !selected
    ? dedupeThreads(all.filter(t => isHero(t) && isOpenThread(t))).primary[0] : undefined;
  const activeId = accession ? (chosen ?? threads[0])?.thread_id
    : detail ? selected || hero?.thread_id
    : undefined;
  const [seen, setSeen] = useState(() => new Map<string, string>());
  const markRead = useCallback((t: Thread) => setSeen(previous => {
    if (previous.get(t.thread_id) === t.updated_at) return previous;
    return new Map(previous).set(t.thread_id, t.updated_at);
  }), []);
  const current = all.find(t => t.thread_id === activeId);
  useEffect(() => {
    if (current && !children) markRead(current);
  }, [current, children, markRead]);
  // Only a dispatched episode can be unread; a placeholder chart stays neutral until its finding arrives.
  const unread = (s: ClinicalSession) =>
    Boolean(s.thread && isOpenThread(s.thread) && seen.get(s.thread.thread_id) !== s.thread.updated_at);
  const count = sessions.filter(s => s.thread && unread(s)).length;
  useEffect(() => { onUnreadCount(count); }, [count, onUnreadCount]);
  // Inside /stage the radiologist starts every episode from OpenPACS; the clinician pane only opens one.
  const resolve = useMemo(() => caseResolver(token, persona, feed.refresh, !embedded),
    [token, persona, feed.refresh, embedded]);
  const selection = useRef(0);
  const [focusRequest, setFocusRequest] = useState(params.get("focus") === "assistant" ? 1 : 0);
  async function openRow(row: ClinicalSession) {
    const attempt = ++selection.current;
    setErr("");
    setCreating(true);
    try {
      const thread = await resolve(row);
      if (selection.current === attempt) open(thread.thread_id);
    } catch (e) {
      if (selection.current === attempt) setErr(reason(e));
    } finally {
      if (selection.current === attempt) setCreating(false);
    }
  }
  function open(id: string, focus = false) {
    selection.current++;
    setCreating(false);
    setFocusRequest(n => focus ? n + 1 : 0);
    select(id);
    setDetail(true);
  }
  function back() {
    select("");
    setDetail(false);
  }
  const caseView = activeId && (
    <CaseView
      key={activeId}
      token={token}
      persona={persona}
      id={activeId}
      offline={offline}
      onProvenance={onProvenance}
      focusRequest={focusRequest}
      initialPatient={patients?.get(activeId) ?? sessions.find(s => s.thread?.thread_id === activeId)?.chart}
    />
  );
  const status = (
    <>
      {feed.error && (
        <p className="error" role="alert">
          Inbox update unavailable. {feed.error}
        </p>
      )}
      {!feed.data && !feed.error && !activeId && <p role="status">Loading cases…</p>}
    </>
  );
  const chat = <ClinicianChat sessions={sessions} history={earlier} activeId={activeId} unread={unread} resolve={resolve} markRead={markRead}
    token={token} personaId={persona.participant_id} autoExpand={!embedded && !requested && !accession && !children}
    startable={!embedded}
    openChart={thread => {
      if (children || accession) {
        location.assign(withEmbed("/?thread_id=" + part(thread.thread_id) + "&focus=assistant", embedded));
      } else {
        open(thread.thread_id, true);
      }
    }} />;
  let content;
  if (children) content = children;
  else if (accession) content = (
      <>
        <form className="lookup" action="/">
          {embedded && <input type="hidden" name="embed" value="1" />}
          <label htmlFor="accession">Accession number</label>
          <div className="lookup-row">
            <input name="accession" id="accession" required defaultValue={accession} />
            <button className="primary">Look up</button>
          </div>
          {threads.length > 0 && (
            <label className="case-picker">
              Case
              <select aria-label="Case" value={activeId} onChange={(e) => select(e.target.value)}>
                {threads.map((t) => (
                  <option key={t.thread_id} value={t.thread_id}>
                    {[
                      `Cat ${t.category} ${CATEGORY_LABEL[t.category]}`,
                      humanize(t.state, true),
                      clockUtc(t.updated_at),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </option>
                ))}
              </select>
            </label>
          )}
        </form>
        {status}
        {feed.data && !activeId && !feed.error && (
          <section className="panel empty">
            <p>No accessible case found.</p>
            {accession === heroAccession && canReceive(persona) && (
              <button className="primary" disabled={creating} onClick={() => void openRow(sessions.find(s => s.key === "a")!)}>
                Open case
              </button>
            )}
            {err && <p role="alert">{err}</p>}
          </section>
        )}
        {caseView}
      </>
    );
  else if (detail && activeId) content = (
      <>
        <div className="back-bar">
          <button type="button" className="back-button" onClick={back}>
            ← All Cases
          </button>
        </div>
        {status}
        {caseView}
      </>
    );
  else content = (
    <>
      {status}
      {unstarted && <UnstartedCase caseId={unstarted} />}
      {err && <p role={unstarted ? "status" : "alert"}>{err}</p>}
      <div className="inbox-list" role="list" aria-label="Active clinical messages" aria-busy={creating}>
        {sessions.map(row => <InboxCard key={row.key} row={row} unread={unread(row)} open={() => void openRow(row)} />)}
      </div>
      {earlier.length > 0 && (
        <details className="inbox-earlier">
          <summary>Earlier episodes ({earlier.length})</summary>
          <div className="inbox-list" role="list" aria-label="Earlier episodes">
            {earlier.map(row => (
              <InboxCard key={row.key} row={row} unread={false} open={() => open(row.thread!.thread_id)} />
            ))}
          </div>
        </details>
      )}
    </>
  );
  return <>{content}{chat}</>;
}

function NavIcon({ kind }: { kind: string }) {
  if (kind === "inbox")
    return (
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
        <path d="M4 5h16v14H4z" />
        <path d="M4 13h5l2 3h2l2-3h5" />
      </svg>
    );
  if (kind === "lookup")
    return (
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
        <circle cx="11" cy="11" r="7" />
        <path d="M20 20l-3.5-3.5" />
      </svg>
    );
  if (kind === "navigator")
    return (
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
        <path d="M9 11l3 3L22 4" />
        <path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11" />
      </svg>
    );
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <circle cx="9" cy="7" r="3" />
      <circle cx="17" cy="9" r="2.5" />
      <path d="M3 19c0-3 3-5 6-5s6 2 6 5" />
      <path d="M15 19c0-2 2-3.5 4.5-3.5S22 17 22 19" />
    </svg>
  );
}

function Session({
  persona,
  change,
  embedded,
}: {
  persona: Persona;
  change: (id: string) => void;
  embedded: boolean;
}) {
  const [token, setToken] = useState(""),
    [error, setError] = useState(""),
    [retry, setRetry] = useState(0);
  const [model, setModel] = useState("");
  const [fallback, setFallback] = useState(false);
  const [unread, setUnread] = useState(0);
  const reportProvenance = useCallback((name?: string, deterministic?: boolean) => {
    if (name) setModel(readable(name));
    if (deterministic !== undefined) setFallback(deterministic);
  }, []);
  useEffect(() => {
    if (!["demo", "test"].includes(config.APP_PROFILE)) {
      setError("A demo clinician session is unavailable in this profile.");
      return;
    }
    const ctl = new AbortController();
    const payload = {
      participant_id: persona.participant_id,
      role: persona.role,
      actor_type: "human",
      actor_display: persona.name,
      ...(persona.credential ? { actor_credential: persona.credential } : {}),
    };
    setError("");
    void api<{ token: string }>("/v1/dev/login", "", payload, ctl.signal)
      .then((r) => {
        if (!r.token) throw new Error("Sign-in returned no session.");
        if (!ctl.signal.aborted) setToken(r.token);
      })
      .catch((e) => {
        if (!ctl.signal.aborted) setError(reason(e));
      });
    return () => ctl.abort();
  }, [persona, retry]);
  const params = new URLSearchParams(location.search);
  const view = params.get("view");
  const lookup = params.has("accession");
  const title =
    view === "directory"
      ? "Agent Directory"
      : view === "navigator"
        ? "Navigator"
        : lookup
          ? "Accession Lookup"
          : "Clinical Inbox";
  // The agent directory is a developer view; embedded /stage hides it unless ?dev=1.
  const showAgents = !embedded || params.get("dev") === "1";
  const nav: [string, string, string, string][] = [
    ["Inbox", withEmbed("/", embedded), "inbox", "Clinical Inbox"],
    ["Lookup", withEmbed("/?accession=" + heroAccession, embedded), "lookup", "Accession Lookup"],
    ["Navigator", withEmbed("/?view=navigator", embedded), "navigator", "Navigator"],
    ...(showAgents ? [["Agents", withEmbed("/?view=directory", embedded), "agents", "Agent Directory"] as [string, string, string, string]] : []),
  ];
  const modeLoad = useCallback(
    async (signal: AbortSignal) => {
      if (!token) return { chaos: false, mode: config.DEMO_MODE };
      const [chaosRes, modeRes] = await Promise.allSettled([
        api<{ llm_chaos_offline?: boolean; offline?: boolean }>("/v1/demo/chaos", token, undefined, signal),
        api<{ mode?: string; demo_mode?: string }>("/v1/demo/mode", token, undefined, signal),
      ]);
      const chaosVal =
        chaosRes.status === "fulfilled" &&
        (chaosRes.value.llm_chaos_offline === true || chaosRes.value.offline === true);
      const modeVal =
        modeRes.status === "fulfilled"
          ? (modeRes.value.demo_mode ?? modeRes.value.mode ?? config.DEMO_MODE)
          : config.DEMO_MODE;
      return { chaos: chaosVal, mode: modeVal };
    },
    [token],
  );
  const chaos = useFeed(modeLoad);
  const activeMode = chaos.data?.mode ?? config.DEMO_MODE;
  const chaosOffline = Boolean(chaos.data?.chaos || fallback);
  return (
    <div data-testid="page-shell" className={"shell" + (embedded ? " embedded" : "")}>
      <PhoneStatusBar tone="navy" />
      <header className={"mast" + (chaosOffline ? " has-chaos" : "")}>
        <div className="brand">
          <img src="/mark.svg" alt="" width={20} height={20} decoding="async" />
          <h1 className="mast-title">{title}</h1>
        </div>
        <div className="mast-actions">
          {chaosOffline && (
            <span
              className="badge chaos mast-chaos-badge"
              data-testid="badge-chaos-offline"
              title={CHAOS_OFFLINE_BADGE}
            >
              {CHAOS_OFFLINE_BADGE}
            </span>
          )}
          <span className="persona-pill">
            <span className="persona-pill-label" aria-hidden="true">
              {shortPersonaLabel(persona)} ▾
            </span>
            <select
              className="persona-select"
              aria-label="Clinical persona"
              value={persona.participant_id}
              onChange={(e) => change(e.target.value)}
            >
              {personas.map((p) => (
                <option key={p.participant_id} value={p.participant_id}>
                  {shortPersonaLabel(p)}
                </option>
              ))}
            </select>
          </span>
        </div>
      </header>
      <main className="phone-main">
        {error && (
          <p className="error" role="alert">
            {error} <button onClick={() => setRetry((n) => n + 1)}>Retry sign-in</button>
          </p>
        )}
        {!token && !error && <p role="status">Signing in...</p>}
        {token && (
          <Inbox token={token} persona={persona} offline={chaosOffline} onProvenance={reportProvenance} onUnreadCount={setUnread}>
            {view === "navigator" ? <NavigatorView token={token} persona={persona} onSwitchPersona={change} />
              : view === "directory" ? <DirectoryView token={token} persona={persona} /> : null}
          </Inbox>
        )}
        <footer className="reg-footer">
          {/* Chaos state lives in the mast badge only, so the footer never duplicates it. */}
          <RegulatoryBar
            demoMode={activeMode}
            chaosOffline={false}
            activeModel={chaosOffline ? null : model}
            rightSlot={<span className="reg-version">Hilum v1.1</span>}
          />
        </footer>
      </main>
      <nav aria-label="Workspace" className="bottom-nav">
        {nav.map(([label, url, icon, pageTitle]) => (
          <a href={url} key={label} aria-current={pageTitle === title ? "page" : undefined}>
            <span className="nav-icon-wrap">
              <NavIcon kind={icon} />
              {icon === "inbox" && unread > 0 && <b className="nav-count">{unread}</b>}
            </span>
            <span className="nav-label">{label}</span>
          </a>
        ))}
      </nav>
    </div>
  );
}
const PERSONA_CASE_KEY = "daylight.persona.case";
const STAGE_KEY_CODES: Record<string, string> = { Digit1: "1", Digit2: "2", Digit3: "3", Digit0: "0" };
const STAGE_KEYS = new Set(["1", "2", "3", "0"]);

export default function App() {
  const params = new URLSearchParams(location.search);
  const isStage = location.pathname.startsWith("/stage") || params.get("view") === "stage";
  const embedded = params.get("embed") === "1";
  const [id, setId] = useState(() => {
    const stored = sessionStorage.getItem("daylight.persona");
    // Every fresh /stage case opens as the ordering provider. A persona picked during the case is
    // kept until the stage moves to another episode or thread.
    const unstarted = unstartedCase(params);
    const caseKey = !embedded || isStage ? ""
      : params.get("thread_id") ? "thread:" + params.get("thread_id")
      : unstarted ? `unstarted:${unstarted}:${params.get("episode") ?? ""}`
      : "";
    if (caseKey && sessionStorage.getItem(PERSONA_CASE_KEY) !== caseKey) {
      sessionStorage.setItem(PERSONA_CASE_KEY, caseKey);
      if (typeof sessionStorage.removeItem === "function") sessionStorage.removeItem("daylight.persona");
      else sessionStorage.setItem("daylight.persona", personas[0].participant_id);
      return personas[0].participant_id;
    }
    return stored ?? personas[0].participant_id;
  });
  useEffect(() => {
    if (!embedded || isStage || window.parent === window) return;
    // Post only to a loopback /stage parent; an untrusted framer gets no focus or key signals.
    const parentOrigin = trustedLocalOrigin(
      document.referrer || `${location.protocol}//${location.hostname}:3100`,
    );
    if (!parentOrigin) return;
    const post = (message: Record<string, string>) => window.parent?.postMessage(message, parentOrigin);
    const onPointerDown = () => post({ type: "hilum:pane-focus", pane: "clinician" });
    const onKeyDown = (e: KeyboardEvent) => {
      if (!e.altKey || e.metaKey || e.ctrlKey) return;
      // macOS Option+digit yields symbols in e.key, so prefer the physical e.code.
      const key = STAGE_KEY_CODES[e.code] ?? (STAGE_KEYS.has(e.key) ? e.key : null);
      if (!key) return;
      e.preventDefault();
      post({ type: "hilum:stage-key", key });
    };
    window.addEventListener("pointerdown", onPointerDown, { passive: true });
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [embedded, isStage]);
  if (isStage) return <StageView />;
  const active = personas.find((p) => p.participant_id === id) ?? personas[0];
  return (
    <Session
      key={id}
      persona={active}
      embedded={embedded}
      change={(next) => {
        sessionStorage.setItem("daylight.persona", next);
        setId(next);
      }}
    />
  );
}
