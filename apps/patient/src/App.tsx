import { useCallback, useEffect, useState, type FormEvent } from "react";
import { CLINICAL_STRINGS, REGULATORY_NOTICE, REPLAY_BADGE, SN_EMERGENCY_NOW, SYNTHETIC_BADGE } from "../../shared/clinical-strings";
import { CheckIn } from "./CheckIn";
import { ContactText, SafeTelLink } from "./SafeTelLink";
import { readConfig, type Config } from "./config";
import { readReply } from "./gateway";
import { linkPath } from "./outbox";

function parseToken() {
  const { pathname, search } = window.location;
  const value = pathname.match(/^\/l\/([A-Za-z0-9_-]+)\/?$/)?.[1] ?? new URLSearchParams(search).get("token");
  return value && /^[A-Za-z0-9_-]+$/.test(value) ? value : "";
}

function CodeEntry() {
  const [code, setCode] = useState("");
  return <form className="sheet" onSubmit={event => {
    event.preventDefault();
    window.location.assign("/l/" + encodeURIComponent(code.trim()));
  }}>
    <h2>Open your check-in</h2>
    <label htmlFor="check-code">Check-in code</label>
    <input id="check-code" value={code} onChange={e => setCode(e.target.value)}
      pattern="[a-zA-Z0-9_\-]+" autoComplete="off" autoCapitalize="none" required />
    <button className="primary">Continue</button>
  </form>;
}

function Enrollment({ token, config, onReplay }: { token: string; config: Config; onReplay: () => void }) {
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
      } catch { if (!controller.signal.aborted) setError("Updates are unavailable. Trying again."); }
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
    {stage === "loading" && <p role="status">Opening your check-in...</p>}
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
  const [token] = useState(parseToken);
  const [replay, setReplay] = useState(config.demoMode === "replay");
  const [large, setLarge] = useState(false);
  const onReplay = useCallback(() => setReplay(true), []);
  return <main data-testid="page-shell">
    <header>
      <div className="masthead"><div className="identity"><img width="28" height="28" src="/check-in.svg" alt="" />Patient services</div>
        <button className="font-toggle" aria-label={large ? "Use standard print" : "Use large print"} aria-pressed={large}
          onClick={() => { document.documentElement.classList.toggle("large-print", !large); setLarge(!large); }}>Aa</button></div>
      <h1>Patient check-in</h1>
      <div className="badges"><span className="badge synthetic">{SYNTHETIC_BADGE}</span>
        {replay && <span className="badge replay">{REPLAY_BADGE}</span>}</div>
      <p className="regulatory">{REGULATORY_NOTICE}</p>
    </header>
    {token ? <Enrollment token={token} config={config} onReplay={onReplay} /> : <CodeEntry />}
  </main>;
}
