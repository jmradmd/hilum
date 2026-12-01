import { useCallback, useEffect, useState } from "react";
import { CHAOS_OFFLINE_BADGE, RegulatoryBar } from "../../shared";
import {
  ageSexOf,
  api,
  canReceive,
  CATEGORY_LABEL,
  clockUtc,
  config,
  createHero,
  dedupeThreads,
  displayPatientName,
  heroAccession,
  heroPatient,
  humanize,
  isHero,
  isOpenThread,
  list,
  part,
  personas,
  reason,
  withEmbed,
  type ChartPatient,
  type Persona,
  type Thread,
} from "./api";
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

function InboxCard({ thread, patient, open }: { thread: Thread; patient?: ChartPatient; open: () => void }) {
  const chart = patient ?? (isHero(thread) ? heroPatient : undefined);
  const ageSex = ageSexOf(chart);
  const time = clockUtc(thread.updated_at);
  return (
    <div role="listitem">
      <button type="button" className="inbox-card" onClick={open}>
        <span className="inbox-card-top">
          <strong className="inbox-patient">
            {displayPatientName(chart, thread.patient_ref)}
            {ageSex && <small> · {ageSex}</small>}
          </strong>
          <span className={"category cat" + thread.category}>Cat {thread.category}</span>
        </span>
        <span className="inbox-card-meta">
          {[readable(thread.accession), CATEGORY_LABEL[thread.category], isOpenThread(thread) ? "" : humanize(thread.state, true), time]
            .filter(Boolean)
            .join(" · ")}
        </span>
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
}: {
  token: string;
  persona: Persona;
  offline: boolean;
  onProvenance: (model?: string, fallback?: boolean) => void;
  onUnreadCount: (count: number) => void;
}) {
  const params = new URLSearchParams(location.search),
    accession = params.get("accession"),
    requested = params.get("thread_id"),
    embedded = params.get("embed") === "1";
  // Lookup owns its own view. Otherwise a deep link or the stage embed opens the detail view
  // until the clinician goes back to the list.
  const [selected, select] = useState(requested ?? ""),
    [detail, setDetail] = useState(Boolean(requested || embedded)),
    [creating, setCreating] = useState(false),
    [err, setErr] = useState("");
  const [links] = useState(() => new Map<string, Promise<string>>());
  const load = useCallback(
    async (signal: AbortSignal) => {
      const [threads, inbox] = await Promise.allSettled([
        api<unknown>(
          "/v1/threads" + (accession ? "?accession=" + part(accession) : ""),
          token,
          undefined,
          signal,
        ),
        api<unknown>("/pr/v1/inbox", token, undefined, signal),
      ]);
      if (threads.status === "rejected") throw threads.reason;
      const all = list<Thread>(threads.value, "threads");
      const rows =
        inbox.status === "fulfilled" ? list<InboxRow>(inbox.value, "threads", "inbox", "items") : [];
      const ranks = new Map(rows.map((r, i) => [r.thread_id, i]));
      // Keep the chart patient the provider inbox already resolved for each thread.
      const patients = new Map<string, ChartPatient>();
      for (const r of rows) if (r.patient && typeof r.patient === "object") patients.set(r.thread_id, r.patient);
      const sorted = all
        .filter((t) => !accession || t.accession === accession)
        .sort(
          (a, b) =>
            a.category - b.category ||
            (ranks.get(a.thread_id) ?? Infinity) - (ranks.get(b.thread_id) ?? Infinity) ||
            b.updated_at.localeCompare(a.updated_at),
        );
      return { threads: sorted, patients };
    },
    [accession, token],
  );
  const feed = useFeed(load);
  const threads = feed.data?.threads ?? [];
  const patients = feed.data?.patients;
  // One card per accession; older or expired episodes collapse below the active list.
  const { primary, earlier } = dedupeThreads(threads);
  const chosen = threads.find((t) => t.thread_id === selected);
  const activeId = accession
    ? (chosen ?? threads[0])?.thread_id
    : detail
      ? selected || (primary.find(isHero) ?? primary[0])?.thread_id
      : undefined;
  const actionable = primary.filter(isOpenThread).length;
  useEffect(() => {
    onUnreadCount(actionable);
  }, [actionable, onUnreadCount]);
  async function openCase() {
    setCreating(true);
    setErr("");
    try {
      const found = list<Thread>(
        await api("/v1/threads?accession=" + part(heroAccession), token),
        "threads",
      ).find((t) => t.accession === heroAccession);
      const t = found ?? (await createHero(token, persona));
      select(t.thread_id);
      feed.refresh();
    } catch (e) {
      setErr(reason(e));
      feed.refresh();
    } finally {
      setCreating(false);
    }
  }
  function open(id: string) {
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
      links={links}
      standalone={Boolean(accession || requested)}
      initialPatient={patients?.get(activeId)}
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
  if (accession)
    return (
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
              <button className="primary" disabled={creating} onClick={openCase}>
                Open case
              </button>
            )}
            {err && <p role="alert">{err}</p>}
          </section>
        )}
        {caseView}
      </>
    );
  if (detail && (activeId || selected))
    return (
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
  return (
    <>
      {status}
      {feed.data && threads.length === 0 && !feed.error && (
        <section className="panel empty">
          <p>Waiting on radiology. Nothing for you to do yet.</p>
        </section>
      )}
      {primary.length > 0 && (
        <div className="inbox-list" role="list" aria-label="Active clinical messages">
          {primary.map((t) => (
            <InboxCard key={t.thread_id} thread={t} patient={patients?.get(t.thread_id)} open={() => open(t.thread_id)} />
          ))}
        </div>
      )}
      {earlier.length > 0 && (
        <details className="inbox-earlier">
          <summary>Earlier episodes ({earlier.length})</summary>
          <div className="inbox-list" role="list" aria-label="Earlier episodes">
            {earlier.map((t) => (
              <InboxCard key={t.thread_id} thread={t} patient={patients?.get(t.thread_id)} open={() => open(t.thread_id)} />
            ))}
          </div>
        </details>
      )}
    </>
  );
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
  const nav: [string, string, string, string][] = [
    ["Inbox", withEmbed("/", embedded), "inbox", "Clinical Inbox"],
    ["Lookup", withEmbed("/?accession=" + heroAccession, embedded), "lookup", "Accession Lookup"],
    ["Navigator", withEmbed("/?view=navigator", embedded), "navigator", "Navigator"],
    ["Agents", withEmbed("/?view=directory", embedded), "agents", "Agent Directory"],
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
        {token &&
          (view === "navigator" ? (
            <NavigatorView token={token} persona={persona} onSwitchPersona={change} />
          ) : view === "directory" ? (
            <DirectoryView token={token} persona={persona} />
          ) : (
            <Inbox
              token={token}
              persona={persona}
              offline={chaosOffline}
              onProvenance={reportProvenance}
              onUnreadCount={setUnread}
            />
          ))}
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
const STAGE_KEY_CODES: Record<string, string> = { Digit1: "1", Digit2: "2", Digit3: "3", Digit0: "0" };
const STAGE_KEYS = new Set(["1", "2", "3", "0"]);

export default function App() {
  const params = new URLSearchParams(location.search);
  const isStage = location.pathname.startsWith("/stage") || params.get("view") === "stage";
  const embedded = params.get("embed") === "1";
  const [id, setId] = useState(
    () => sessionStorage.getItem("daylight.persona") ?? personas[0].participant_id,
  );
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
