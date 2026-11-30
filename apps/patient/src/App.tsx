import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { CLINICAL_STRINGS, REGULATORY_NOTICE, REPLAY_BADGE, SN_EMERGENCY_NOW, SYNTHETIC_BADGE } from "../../shared/clinical-strings";
import { CheckIn } from "./CheckIn";
import { ContactText, SafeTelLink } from "./SafeTelLink";
import { readConfig, type Config } from "./config";
import { readReply } from "./gateway";
import { linkPath } from "./outbox";

const TOKEN_PATTERN = /^[A-Za-z0-9_-]+$/;
const ACTIVE_CHECKIN_PATH = "/p/v1/demo/active-checkin";
const CODE_FALLBACK_MESSAGE = "Enter the check-in code from your text message below.";

function parseToken() {
  const { pathname, search } = window.location;
  const value = pathname.match(/^\/l\/([A-Za-z0-9_-]+)\/?$/)?.[1] ?? new URLSearchParams(search).get("token");
  return value && TOKEN_PATTERN.test(value) ? value : "";
}

const keepEmbed = (path: string, embedded: boolean) => embedded ? path + "?embed=1" : path;

type CheckInData = Record<string, unknown>;
type OpenCheckIn = (token: string, initialData?: CheckInData) => void;

type Tile = { id: string; label: string; badge?: number; icon: string; target: "checkin" | "results" | "info" };

const TILES: readonly Tile[] = [
  { id: "appointments", label: "Appointments", icon: "M7 3v3m10-3v3M4 9h16M5 6h14a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1z", target: "info" },
  { id: "messages", label: "Messages", badge: 1, icon: "M4 6h16v10H8l-4 3V6z", target: "checkin" },
  { id: "results", label: "Test Results", icon: "M7 4h10v16H7zM10 9h4M10 13h4", target: "results" },
  { id: "medications", label: "Medications", icon: "M8 12l4-4a3 3 0 0 1 4 4l-4 4a3 3 0 0 1-4-4zm2-2l4 4", target: "info" },
  { id: "checkin", label: "Care Check-In", badge: 1, icon: "M9 12l2 2 4-4m5 2a8 8 0 1 1-16 0 8 8 0 0 1 16 0z", target: "checkin" },
  { id: "companion", label: "Care Companion", icon: "M12 4a8 8 0 0 1 7 11.8L20 20l-4.2-1A8 8 0 1 1 12 4z", target: "checkin" },
];

const MARK_OUTER = "M37 32C37 31.52 37.22 31.07 37.6 30.78C41.26 27.92 43.8 24.11 45.3 19.73C46.45 16.39 44.68 12.75 41.33 11.6C37.99 10.45 34.35 12.22 33.2 15.57C31.21 21.35 28.39 25.5 21.8 25.5C21.08 25.5 20.89 25.17 20.65 24.6C19.59 22.01 19 19.4 19 16.4C19 9 24.4 4 32 4C47.2 4 57.3 16.6 57.3 32C57.3 47.4 47.2 60 32 60C24.4 60 19 55 19 47.6C19 44.6 19.59 41.99 20.65 39.4C20.89 38.83 21.08 38.5 21.8 38.5C28.39 38.5 31.21 42.65 33.2 48.43C34.35 51.78 37.99 53.55 41.33 52.4C44.68 51.25 46.45 47.61 45.3 44.27C43.8 39.89 41.26 36.08 37.6 33.22C37.22 32.93 37 32.48 37 32Z";
const MARK_INNER = "M6.7 32C6.7 30.09 8.24 28.55 10.15 28.55H21.8C30.4 28.55 33.54 23.93 36.08 16.56C36.68 14.81 38.59 13.88 40.34 14.48C42.09 15.08 43.02 16.99 42.42 18.74C41.04 22.74 39.05 25.77 35.72 28.38C34.6 29.25 33.95 30.58 33.95 32C33.95 33.42 34.6 34.75 35.72 35.62C39.05 38.23 41.04 41.26 42.42 45.26C43.02 47.01 42.09 48.92 40.34 49.52C38.59 50.12 36.68 49.19 36.08 47.44C33.54 40.07 30.4 35.45 21.8 35.45H10.15C8.24 35.45 6.7 33.91 6.7 32Z";

const STAGE_KEYS = ["1", "2", "3", "0"];
const STAGE_CODES: Record<string, string> = { Digit1: "1", Digit2: "2", Digit3: "3", Digit0: "0" };

function HeaderMark() {
  return <svg className="brand-mark" aria-hidden="true" focusable="false" viewBox="0 0 64 64" width="18" height="18" fill="none">
    <path fill="#F8FAFC" d={MARK_OUTER} />
    <path fill="#38BDF8" d={MARK_INNER} />
  </svg>;
}

function StatusBar({ checkIn }: { checkIn: boolean }) {
  return <div className={checkIn ? "status-bar checkin" : "status-bar"} aria-hidden="true">
    <span className="status-time">9:41</span>
    <span className="status-icons">
      <svg viewBox="0 0 18 12" width="18" height="12" fill="currentColor">
        <rect x="0" y="8" width="3" height="4" rx="1" />
        <rect x="5" y="5.5" width="3" height="6.5" rx="1" />
        <rect x="10" y="3" width="3" height="9" rx="1" />
        <rect x="15" y="0" width="3" height="12" rx="1" />
      </svg>
      <svg viewBox="0 0 16 12" width="16" height="12" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
        <path d="M1.5 4.2a9.5 9.5 0 0 1 13 0" />
        <path d="M4 6.9a6 6 0 0 1 8 0" />
        <circle cx="8" cy="10" r="1.2" fill="currentColor" stroke="none" />
      </svg>
      <svg viewBox="0 0 27 12" width="27" height="12" fill="none">
        <rect x=".75" y=".75" width="22" height="10.5" rx="3" stroke="currentColor" strokeWidth="1.2" opacity=".55" />
        <rect x="2.5" y="2.5" width="18.5" height="7" rx="1.6" fill="currentColor" />
        <path d="M24.8 4.2v3.6a1.9 1.9 0 0 0 0-3.6z" fill="currentColor" opacity=".55" />
      </svg>
    </span>
  </div>;
}

function PortalHome({ onOpen }: { onOpen: OpenCheckIn }) {
  const [code, setCode] = useState("");
  const [showCode, setShowCode] = useState(false);
  const [notice, setNotice] = useState("");
  const [codeMessage, setCodeMessage] = useState("");
  const [opening, setOpening] = useState(false);
  const [focusCode, setFocusCode] = useState(0);
  const inFlight = useRef(false);
  const mounted = useRef(true);
  const codeInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    if (focusCode) codeInput.current?.focus();
  }, [focusCode]);

  function revealCode(message = "") {
    setShowCode(true);
    setCodeMessage(message);
    setFocusCode(n => n + 1);
  }

  async function openActiveCheckIn() {
    if (inFlight.current) return;
    inFlight.current = true;
    setOpening(true);
    setNotice("");
    try {
      const response = await fetch(ACTIVE_CHECKIN_PATH, { method: "POST", credentials: "include", cache: "no-store" });
      if (!response.ok) throw new Error("Check-in is not available");
      const reply = await readReply(response);
      if (typeof reply.token !== "string" || !TOKEN_PATTERN.test(reply.token)) throw new Error("Check-in is not available");
      if (!mounted.current) return;
      onOpen(reply.token, reply);
    } catch {
      if (mounted.current) revealCode(CODE_FALLBACK_MESSAGE);
    } finally {
      inFlight.current = false;
      if (mounted.current) setOpening(false);
    }
  }

  function submitCode(event: FormEvent) {
    event.preventDefault();
    const value = code.trim();
    if (!TOKEN_PATTERN.test(value)) {
      setCodeMessage("Check the code and try again.");
      return;
    }
    onOpen(value);
  }

  return <>
    <section className="urgent-alert" aria-labelledby="urgent-heading">
      <span className="urgent-stripe" aria-hidden="true" />
      <div className="urgent-body">
        <div className="urgent-title">
          <svg className="urgent-icon" aria-hidden="true" viewBox="0 0 24 24" width="22" height="22" fill="none"
            stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M12 3.5 2.8 19.5h18.4L12 3.5z" />
            <path d="M12 10v4.2M12 17.2v.1" />
          </svg>
          <h2 id="urgent-heading">Urgent message from your care team</h2>
        </div>
        <p className="urgent-prompt">Please tell us how you are feeling right now.</p>
        <button type="button" className="urgent-cta" disabled={opening} aria-busy={opening} onClick={openActiveCheckIn}>
          {opening ? "Opening check-in..." : "Start Urgent Symptom Check"}
        </button>
      </div>
    </section>

    <section className="portal-band" aria-label="Portal shortcuts">
      <div className="tile-grid">
        {TILES.map(tile => <button type="button" key={tile.id} className="portal-tile"
          disabled={opening && tile.target === "checkin"} onClick={() => {
            if (tile.target === "checkin") void openActiveCheckIn();
            else if (tile.target === "results") setNotice("New imaging results are under care team review.");
            else setNotice(`${tile.label} details are available after opening your check-in.`);
          }}>
          <span className="tile-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
              <path d={tile.icon} />
            </svg>
            {tile.badge ? <span className="tile-badge" aria-label={`${tile.badge} unread`}>{tile.badge}</span> : null}
          </span>
          <span className="tile-label">{tile.label}</span>
        </button>)}
      </div>
    </section>

    <section className="updates-feed" aria-labelledby="updates-heading">
      <h2 id="updates-heading" className="feed-title">Your Updates</h2>
      {notice && <p className="portal-notice" role="status">{notice}</p>}

      <article className="portal-card">
        <div className="card-header">
          <span className="avatar results" aria-hidden="true">TR</span>
          <div>
            <p className="card-sender">Test Results</p>
            <p className="card-meta">Status update</p>
          </div>
        </div>
        <p className="card-note">New imaging results are under care team review</p>
      </article>
    </section>

    <section className="code-area" aria-label="Check-in code">
      {!showCode && <button type="button" className="code-link" onClick={() => revealCode()}>Have a text-message code?</button>}
      {showCode && <form className="code-entry" onSubmit={submitCode}>
        <label htmlFor="check-code">Check-in code</label>
        {codeMessage && <p id="check-code-message" className="code-message" role="alert">{codeMessage}</p>}
        <input ref={codeInput} id="check-code" value={code} onChange={e => setCode(e.target.value)}
          aria-describedby={codeMessage ? "check-code-message" : undefined}
          pattern="[a-zA-Z0-9_\-]+" autoComplete="off" autoCapitalize="none" required />
        <button className="secondary">Continue</button>
      </form>}
    </section>

    <footer className="portal-footer"><p>Powered by Hilum</p></footer>
  </>;
}

function Enrollment({ token, initialData, config, onReplay }: { token: string; initialData?: CheckInData; config: Config; onReplay: () => void }) {
  const hydrated = !!initialData && (initialData.verified === true || initialData.dob_verified === true);
  const [stage, setStage] = useState<"loading" | "dob" | "ready" | "locked" | "unavailable">(hydrated ? "ready" : "loading");
  const [data, setData] = useState<CheckInData>(() => hydrated && initialData ? initialData : {});
  const [dob, setDob] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [urgent, setUrgent] = useState(false);
  const skipFirstPoll = useRef(hydrated);
  const path = linkPath(token);
  const rememberEmergency = useCallback(() => setUrgent(true), []);
  const apply = useCallback((value: CheckInData) => {
    if (value.demo_mode === "replay") onReplay();
    setData(old => ({ ...old, ...value }));
  }, [onReplay]);

  const access = useCallback((status: number) => {
    setStage(status === 423 ? "locked" : "dob");
    setData({});
    setDob("");
  }, []);

  useEffect(() => {
    if (hydrated && initialData?.demo_mode === "replay") onReplay();
  }, [hydrated, initialData, onReplay]);

  useEffect(() => {
    // The active check-in reply already carries this token's verified view.
    if (hydrated && refresh === 0) return;
    const controller = new AbortController();
    async function lookup() {
      try {
        const response = await fetch(path, { credentials: "include", cache: "no-store", signal: controller.signal });
        if ([401, 403, 423].includes(response.status)) return access(response.status);
        if (!response.ok) throw new Error();
        const reply = await readReply(response);
        if (controller.signal.aborted) return;
        if (reply.demo_mode === "replay") onReplay();
        if (reply.locked === true) return access(423);
        if (reply.verified === true || reply.dob_verified === true) {
          apply(reply);
          setStage("ready");
        } else setStage("dob");
      } catch { if (!controller.signal.aborted) setStage("unavailable"); }
    }
    void lookup();
    return () => controller.abort();
  }, [path, refresh, apply, access, onReplay, hydrated]);

  // Only this token's authenticated view can receive later clinician deliveries.
  useEffect(() => {
    if (stage !== "ready") return;
    const controller = new AbortController();
    let pending = false;
    async function poll() {
      if (pending) return;
      pending = true;
      try {
        const res = await fetch(path, { credentials: "include", cache: "no-store", signal: controller.signal });
        if (controller.signal.aborted) return;
        if ([401, 403, 423].includes(res.status)) return access(res.status);
        if (!res.ok) throw new Error();
        const reply = await readReply(res);
        if (!controller.signal.aborted) {
          if (reply.locked === true) return access(423);
          if (reply.verified === false || reply.dob_verified === false) return access(401);
          apply(reply);
          setError("");
        }
      } catch { if (!controller.signal.aborted) setError("Updates are unavailable. Trying again."); }
      finally { pending = false; }
    }
    if (skipFirstPoll.current) skipFirstPoll.current = false;
    else void poll();
    const timer = setInterval(poll, 4000);
    window.addEventListener("online", poll);
    return () => { controller.abort(); clearInterval(timer); window.removeEventListener("online", poll); };
  }, [stage, path, apply, access]);

  async function verify(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const response = await fetch(path + "/verify-dob", { method: "POST", credentials: "include",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ dob }) });
      if (response.status === 423) return access(423);
      if (!response.ok) {
        setError([401, 403, 422].includes(response.status) ? "Check your date of birth and try again." : "Please try again.");
        return;
      }
      const reply = await readReply(response);
      if (reply.locked === true) return access(423);
      if (reply.verified === false || reply.dob_verified === false) { setError("Check your date of birth and try again."); return; }
      apply(reply);
      setDob("");
      setStage("ready");
    } catch { setError("Your check-in could not be opened. Please try again."); }
    finally { setBusy(false); }
  }

  if (stage === "ready") return <>
    <CheckIn token={token} config={config} data={data} onAccess={access} onEmergency={rememberEmergency} />
    {error && <p role="status">{error}</p>}
  </>;
  return <>
    {urgent && <section className="emergency" role="alert"><h2>{SN_EMERGENCY_NOW.title}</h2>
      <p>{SN_EMERGENCY_NOW.instruction}</p><SafeTelLink phone="911" config={config} label={SN_EMERGENCY_NOW.button_label} className="dial" />
    </section>}
    {stage === "loading" && <p className="loading-note" role="status">Opening your check-in...</p>}
    {stage === "unavailable" && <section className="sheet"><h2>Check-in unavailable</h2>
      <button className="primary" onClick={() => { setStage("loading"); setRefresh(n => n + 1); }}>Try again</button></section>}
    {stage === "locked" && <section className="sheet" role="alert">
      <ContactText text={CLINICAL_STRINGS.items["notice.handoff_human"].text} config={config} /></section>}
    {stage === "dob" && <form onSubmit={verify} className="sheet">
      <h2>Confirm your date of birth</h2>
      <label htmlFor="dob-input">Date of birth</label>
      <input id="dob-input" type="date" autoComplete="bday" value={dob} required onChange={e => setDob(e.target.value)} />
      {error && <p role="alert">{error}</p>}
      <button className="primary" disabled={busy}>Continue</button>
    </form>}
  </>;
}

export default function App() {
  const [config] = useState(() => readConfig(window.__OPENPACS_PATIENT_CONFIG__));
  const [isEmbedded] = useState(() => new URLSearchParams(window.location.search).get("embed") === "1");
  const [token, setToken] = useState(parseToken);
  const [initialData, setInitialData] = useState<CheckInData | undefined>();
  const [replay, setReplay] = useState(config.demoMode === "replay");
  const [large, setLarge] = useState(false);
  const onReplay = useCallback(() => setReplay(true), []);
  const scrollArea = useRef<HTMLDivElement>(null);

  const resetScroll = useCallback(() => {
    window.scrollTo(0, 0);
    if (scrollArea.current) scrollArea.current.scrollTop = 0;
  }, []);

  // Inside the /stage frame, report pane focus and forward Alt+1/2/3/0 to the parent.
  useEffect(() => {
    if (!isEmbedded || !window.parent || window.parent === window) return;
    const parent = window.parent;
    const onPointerDown = () => parent.postMessage({ type: "hilum:pane-focus", pane: "patient" }, "*");
    const onKeyDown = (e: KeyboardEvent) => {
      if (!e.altKey || e.ctrlKey || e.metaKey) return;
      const key = STAGE_CODES[e.code] ?? (STAGE_KEYS.includes(e.key) ? e.key : undefined);
      if (!key) return;
      e.preventDefault();
      parent.postMessage({ type: "hilum:stage-key", key }, "*");
    };
    window.addEventListener("pointerdown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("pointerdown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [isEmbedded]);

  useEffect(() => {
    function sync() {
      setInitialData(undefined);
      setToken(parseToken());
    }
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, []);

  const openCheckIn = useCallback<OpenCheckIn>((next, data) => {
    window.history.pushState(null, "", keepEmbed("/l/" + encodeURIComponent(next), isEmbedded));
    setInitialData(data);
    setToken(next);
    resetScroll();
  }, [isEmbedded, resetScroll]);

  const goHome = () => {
    window.history.pushState(null, "", keepEmbed("/", isEmbedded));
    setInitialData(undefined);
    setToken("");
    resetScroll();
  };

  const toggleLarge = () => { document.documentElement.classList.toggle("large-print", !large); setLarge(!large); };
  const fontToggle = <button type="button" className="font-toggle" aria-label={large ? "Use standard print" : "Use large print"}
    aria-pressed={large} onClick={toggleLarge}>Aa</button>;

  return <main data-testid="page-shell" className={isEmbedded ? "embedded-shell" : "phone-shell"}>
    <StatusBar checkIn={!!token} />
    <header className="portal-header">
      {token ? <div className="app-bar sub-bar">
        <button type="button" className="bar-pill" onClick={goHome}>Back</button>
        <div className="bar-center">
          <span className="avatar patient-avatar" aria-hidden="true">M</span>
          <span className="bar-title">Care Check-In</span>
        </div>
        <div className="bar-actions">
          {fontToggle}
          <button type="button" className="bar-pill" onClick={goHome}>Close</button>
        </div>
      </div> : <div className="app-bar">
        <div className="identity">
          <span className="avatar patient-avatar" aria-hidden="true">M</span>
          <span className="brand">
            <HeaderMark />
            <span className="bar-title">Patient Care Portal</span>
          </span>
        </div>
        {fontToggle}
      </div>}
    </header>
    <div className="phone-scroll" ref={scrollArea}>
      <div className="subhead">
        <h1>{token ? "Patient check-in" : "Welcome, Maribel"}</h1>
        {token && <p className="emergency-strip">Call 911 if you have an emergency.</p>}
      </div>
      {token
        ? <Enrollment key={token} token={token} initialData={initialData} config={config} onReplay={onReplay} />
        : <PortalHome onOpen={openCheckIn} />}
      <footer className="app-footer">
        <span className="badge synthetic">{SYNTHETIC_BADGE}</span>
        {replay && <span className="badge replay">{REPLAY_BADGE}</span>}
        <span>{REGULATORY_NOTICE}</span>
      </footer>
    </div>
  </main>;
}
