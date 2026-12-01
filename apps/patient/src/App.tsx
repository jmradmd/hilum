import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { CheckIn } from "./CheckIn";
import { ContactText, SafeTelLink } from "./SafeTelLink";
import { emergencyNumber } from "./safety";
import { availableLocales, LANGUAGE_NAMES, readRequestedLocale, rememberLocale, resolveLocale, stringsFor, textDirection, type PatientStrings } from "./i18n";
import { readConfig, type Config } from "./config";
import { readReply } from "./gateway";
import { linkPath } from "./outbox";

function parseToken() {
  const { pathname, search } = window.location;
  const value = pathname.match(/^\/l\/([A-Za-z0-9_-]+)\/?$/)?.[1] ?? new URLSearchParams(search).get("token");
  return value && /^[A-Za-z0-9_-]+$/.test(value) ? value : "";
}

type Tile = { id: string; label: string; badge?: number; icon: string; target: "checkin" | "results" | "info" };

const TILES: readonly Tile[] = [
  { id: "appointments", label: "Appointments", icon: "M7 3v3m10-3v3M4 9h16M5 6h14a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1z", target: "info" },
  { id: "messages", label: "Messages", badge: 1, icon: "M4 6h16v10H8l-4 3V6z", target: "checkin" },
  { id: "results", label: "Test Results", icon: "M7 4h10v16H7zM10 9h4M10 13h4", target: "results" },
  { id: "medications", label: "Medications", icon: "M8 12l4-4a3 3 0 0 1 4 4l-4 4a3 3 0 0 1-4-4zm2-2l4 4", target: "info" },
  { id: "checkin", label: "Care Check-In", badge: 1, icon: "M9 12l2 2 4-4m5 2a8 8 0 1 1-16 0 8 8 0 0 1 16 0z", target: "checkin" },
  { id: "companion", label: "Care Companion", icon: "M12 4a8 8 0 0 1 7 11.8L20 20l-4.2-1A8 8 0 1 1 12 4z", target: "checkin" },
];

function PortalHome() {
  const [code, setCode] = useState("");
  const [showCode, setShowCode] = useState(true);
  const [notice, setNotice] = useState("");
  const codeInput = useRef<HTMLInputElement>(null);

  function openCheckInPrompt() {
    setShowCode(true);
    setNotice("");
    requestAnimationFrame(() => codeInput.current?.focus());
  }

  return <>
    <section className="portal-band" aria-label="Portal shortcuts">
      <div className="tile-grid">
        {TILES.map(tile => <button type="button" key={tile.id} className="portal-tile" onClick={() => {
          if (tile.target === "checkin") openCheckInPrompt();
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
          <span className="avatar clinician" aria-hidden="true">ER</span>
          <div>
            <p className="card-sender">Care Team</p>
            <p className="card-meta">Action requested</p>
          </div>
        </div>
        <p className="speech-bubble">Your care team sent a quick symptom check-in</p>
        <button type="button" className="primary" onClick={openCheckInPrompt}>Open Check-In</button>
        {showCode && <form className="code-entry" onSubmit={event => {
          event.preventDefault();
          window.location.assign("/l/" + encodeURIComponent(code.trim()));
        }}>
          <label htmlFor="check-code">Check-in code</label>
          <input ref={codeInput} id="check-code" value={code} onChange={e => setCode(e.target.value)}
            pattern="[a-zA-Z0-9_\-]+" autoComplete="off" autoCapitalize="none" required />
          <button className="secondary">Continue</button>
        </form>}
      </article>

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
  </>;
}

function Enrollment({ token, config, onReplay, strings, locale }: {
  token: string; config: Config; onReplay: () => void; strings: PatientStrings; locale: string;
}) {
  const ui = strings.patient_ui;
  const emergencyNow = strings.items["sn.emergency_now"];
  const [stage, setStage] = useState<"loading" | "dob" | "ready" | "locked" | "unavailable">("loading");
  const [data, setData] = useState<Record<string, unknown>>({});
  const [dob, setDob] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [urgent, setUrgent] = useState(false);
  const path = linkPath(token);
  const rememberEmergency = useCallback(() => setUrgent(true), []);
  const apply = useCallback((value: Record<string, unknown>) => {
    if (value.demo_mode === "replay") onReplay();
    setData(old => ({ ...old, ...value }));
  }, [onReplay]);

  const access = useCallback((status: number) => {
    setStage(status === 423 ? "locked" : "dob");
    setData({});
    setDob("");
  }, []);

  useEffect(() => {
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
  }, [path, refresh, apply, access, onReplay]);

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
      } catch { if (!controller.signal.aborted) setError(ui.updates_error); }
      finally { pending = false; }
    }
    void poll();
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
        setError([401, 403, 422].includes(response.status) ? ui.dob_error : ui.retry_error);
        return;
      }
      const reply = await readReply(response);
      if (reply.locked === true) return access(423);
      if (reply.verified === false || reply.dob_verified === false) { setError(ui.dob_error); return; }
      apply(reply);
      setDob("");
      setStage("ready");
    } catch { setError(ui.open_error); }
    finally { setBusy(false); }
  }

  if (stage === "ready") return <>
    <CheckIn token={token} config={config} data={data} onAccess={access} onEmergency={rememberEmergency}
      strings={strings} locale={locale} />
    {error && <p role="status">{error}</p>}
  </>;
  return <>
    {urgent && <section className="emergency" role="alert"><h2>{emergencyNow.title}</h2>
      <p>{emergencyNow.instruction}</p><SafeTelLink phone={emergencyNumber()} config={config} label={emergencyNow.button_label} className="dial" />
    </section>}
    {stage === "loading" && <p role="status">{ui.opening}</p>}
    {stage === "unavailable" && <section className="sheet"><h2>{ui.unavailable_title}</h2>
      <button className="primary" onClick={() => { setStage("loading"); setRefresh(n => n + 1); }}>{ui.try_again}</button></section>}
    {stage === "locked" && <section className="sheet" role="alert">
      <ContactText text={strings.items["notice.handoff_human"].text} config={config} /></section>}
    {stage === "dob" && <form onSubmit={verify} className="sheet">
      <h2>{ui.dob_title}</h2>
      <label htmlFor="dob-input">{ui.dob_label}</label>
      <input id="dob-input" type="date" autoComplete="bday" value={dob} required onChange={e => setDob(e.target.value)} />
      {error && <p role="alert">{error}</p>}
      <button className="primary" disabled={busy}>{ui.continue}</button>
    </form>}
  </>;
}

export default function App() {
  const [config] = useState(() => readConfig(window.__OPENPACS_PATIENT_CONFIG__));
  const [token] = useState(parseToken);
  const [replay, setReplay] = useState(config.demoMode === "replay");
  const [large, setLarge] = useState(false);
  const onReplay = useCallback(() => setReplay(true), []);
  const goHome = () => window.location.assign("/");
  // The check-in link may carry ?lang=ja. Only clinically approved languages are offered.
  const [locale, setLocale] = useState(() => resolveLocale(readRequestedLocale()));
  const strings = stringsFor(locale);
  const ui = strings.patient_ui;
  const locales = availableLocales();
  useEffect(() => {
    document.documentElement.lang = locale;
    document.documentElement.dir = textDirection(locale);
  }, [locale]);
  const chooseLocale = (next: string) => { rememberLocale(next); setLocale(next); };
  const largePrint = <button type="button" className="font-toggle" aria-label={large ? ui.large_print_off : ui.large_print_on}
    aria-pressed={large} onClick={() => { document.documentElement.classList.toggle("large-print", !large); setLarge(!large); }}>Aa</button>;
  return <main data-testid="page-shell">
    <header className="portal-header">
      {token ? <div className="app-bar sub-bar">
        <button type="button" className="bar-pill" onClick={goHome}>{ui.back}</button>
        <div className="bar-center">
          <span className="avatar patient-avatar" aria-hidden="true">M</span>
          <span className="bar-title">{ui.check_in_title}</span>
        </div>
        <div className="bar-actions">
          {largePrint}
          <button type="button" className="bar-pill" onClick={goHome}>{ui.close}</button>
        </div>
      </div> : <div className="app-bar">
        <div className="identity">
          <span className="avatar patient-avatar" aria-hidden="true">M</span>
          <div className="brand-stack">
            <span className="bar-title">Patient Care Portal</span>
            <span className="hilum-pill">Powered by Hilum</span>
          </div>
        </div>
        {largePrint}
      </div>}
      <div className="subhead">
        <h1>{token ? ui.page_heading : "Welcome, Maribel"}</h1>
        {token && locales.length > 1 && <label className="language-switch">
          <span>{ui.language}</span>
          <select value={locale} onChange={e => chooseLocale(e.target.value)}>
            {locales.map(code => <option key={code} value={code} lang={code}>{LANGUAGE_NAMES[code] ?? code}</option>)}
          </select>
        </label>}
        <div className="badges">
          <span className="badge synthetic">{strings.synthetic_badge}</span>
          {replay && <span className="badge replay">{strings.replay_badge}</span>}
          {token && <span className="hilum-chip">Powered by Hilum</span>}
        </div>
        <p className="regulatory">{strings.regulatory_notice}</p>
        {token && <p className="emergency-strip">{ui.emergency_strip}</p>}
      </div>
    </header>
    {token ? <Enrollment token={token} config={config} onReplay={onReplay} strings={strings} locale={locale} /> : <PortalHome />}
  </main>;
}
