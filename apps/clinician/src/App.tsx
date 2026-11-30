import { useCallback, useEffect, useState } from "react";
import { CHAOS_OFFLINE_BADGE, RegulatoryBar } from "../../shared";
import {
  api,
  canReceive,
  config,
  createHero,
  heroAccession,
  isHero,
  list,
  part,
  personas,
  reason,
  type Persona,
  type Thread,
} from "./api";
import { CaseView } from "./CaseView";
import { DirectoryView } from "./DirectoryView";
import { NavigatorView } from "./NavigatorView";
import { StageView } from "./StageView";
import { PhoneStatusBar } from "./StatusBar";
import { readable } from "./evidence";
import { useFeed } from "./sync";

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
  const [selected, select] = useState(requested ?? ""),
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
        inbox.status === "fulfilled"
          ? list<{ thread_id: string }>(inbox.value, "threads", "inbox", "items")
          : [];
      const ranks = new Map(rows.map((r, i) => [r.thread_id, i]));
      return all
        .filter(
          (t) => (!accession || t.accession === accession) && (!requested || requested === t.thread_id),
        )
        .sort(
          (a, b) =>
            a.category - b.category ||
            (ranks.get(a.thread_id) ?? Infinity) - (ranks.get(b.thread_id) ?? Infinity) ||
            b.updated_at.localeCompare(a.updated_at),
        );
    },
    [accession, requested, token],
  );
  const feed = useFeed(load);
  const threads = feed.data ?? [],
    thread = threads.find((t) => t.thread_id === selected) ?? threads[0];
  useEffect(() => {
    const actionable = threads.filter((t) => t.state !== "CLOSED").length;
    onUnreadCount(actionable);
  }, [threads, onUnreadCount]);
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
  return (
    <>
      {accession && (
        <form className="lookup" action="/">
          {embedded && <input type="hidden" name="embed" value="1" />}
          <label htmlFor="accession">Accession {readable(accession)}</label>
          <div className="lookup-row">
            <input name="accession" id="accession" required defaultValue={accession} />
            <button className="primary">Look up</button>
          </div>
        </form>
      )}
      {feed.error && (
        <p className="error" role="alert">
          Inbox update unavailable. {feed.error}
        </p>
      )}
      {!feed.data && !feed.error && <p role="status">Loading cases…</p>}
      {feed.data && !thread && !feed.error && (
        <section className="panel empty">
          <p>
            {accession || requested
              ? "No accessible case found."
              : "Waiting on radiology. Nothing for you to do yet."}
          </p>
          {accession === heroAccession && !requested && canReceive(persona) && (
            <button className="primary" disabled={creating} onClick={openCase}>
              Open case
            </button>
          )}
          {err && <p role="alert">{err}</p>}
        </section>
      )}
      {threads.length > 1 && (
        <div className="inbox-switcher">
          <label className="case-picker">
            Case{" "}
            <select value={thread?.thread_id} onChange={(e) => select(e.target.value)}>
              {threads.map((t) => (
                <option key={t.thread_id} value={t.thread_id}>
                  {t.accession} · Category {t.category} · {t.thread_id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          <div className="inbox-list" role="list" aria-label="Active clinical messages">
            {threads.slice(0, 4).map((t) => {
              const current = t.thread_id === thread?.thread_id;
              return (
                <button
                  key={t.thread_id}
                  type="button"
                  role="listitem"
                  className={"inbox-card" + (current ? " active" : "")}
                  onClick={() => select(t.thread_id)}
                >
                  <span className={"urgency-bar cat" + t.category} aria-hidden="true" />
                  <span className="inbox-card-body">
                    <span className="spread">
                      <strong className="inbox-patient">
                        {isHero(t) ? "Maribel Rivera | Synthetic" : `${t.accession} | Synthetic`}
                      </strong>
                      <span className={"category cat" + t.category}>
                        Cat {t.category} · {t.category === 1 ? "Critical" : t.category === 2 ? "Urgent" : "Follow-up"}
                      </span>
                    </span>
                    <span className="metadata">
                      {t.accession} · {t.updated_at ? t.updated_at.slice(11, 19) + " UTC" : "Active"}
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
        </div>
      )}
      {thread && (
        <CaseView
          key={thread.thread_id}
          token={token}
          persona={persona}
          id={thread.thread_id}
          offline={offline}
          onProvenance={onProvenance}
          links={links}
          standalone={Boolean(accession || requested)}
        />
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
  const withEmbed = (url: string) => {
    if (!embedded) return url;
    return url.includes("?") ? `${url}&embed=1` : `${url}?embed=1`;
  };
  const nav: [string, string, string, string][] = [
    ["Inbox", withEmbed("/"), "inbox", "Clinical Inbox"],
    ["Lookup", withEmbed("/?accession=" + heroAccession), "lookup", "Accession Lookup"],
    ["Navigator", withEmbed("/?view=navigator"), "navigator", "Navigator"],
    ["Agents", withEmbed("/?view=directory"), "agents", "Agent Directory"],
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
      <header className="mast">
        <div className="mast-top">
          <div className="brand">
            <img src="/mark.svg" alt="" width={22} height={22} decoding="async" />
            <h1 className="mast-title">{title}</h1>
          </div>
          {chaosOffline && (
            <span className="badge chaos mast-chaos-badge" data-testid="badge-chaos-offline">
              {CHAOS_OFFLINE_BADGE}
            </span>
          )}
        </div>
        <div className="identity">
          <span>
            Signed-in:{" "}
            <strong>
              {persona.name}
              {persona.credential ? ", " + persona.credential : ""}
            </strong>
          </span>
          <select
            className="persona-select"
            aria-label="Clinical persona"
            value={persona.participant_id}
            onChange={(e) => change(e.target.value)}
          >
            {personas.map((p) => (
              <option key={p.participant_id} value={p.participant_id}>
                {p.name}
                {p.credential ? ", " + p.credential : ""} · {p.role.replaceAll("_", " ")}
              </option>
            ))}
          </select>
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
    const post = (message: Record<string, string>) => window.parent?.postMessage(message, "*");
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
