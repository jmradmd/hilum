import { useCallback, useEffect, useRef, useState, type FormEvent, type KeyboardEvent as ReactKeyboardEvent, type MutableRefObject } from "react";
import { CLINICAL_STRINGS, REGULATORY_NOTICE, REPLAY_BADGE, SN_EMERGENCY_NOW, SYNTHETIC_BADGE } from "../../shared/clinical-strings";
import { CompanionLauncher } from "./CompanionLauncher";
import { HilumMark } from "./HilumMark";
import { CareTeamInstructionCard, CheckIn } from "./CheckIn";
import { ContactText, SafeTelLink } from "./SafeTelLink";
import { readConfig, type Config } from "./config";
import { deliveredInstructions, needsCheckInResponse, readReply } from "./gateway";
import { linkPath } from "./outbox";
import { screenFreeTextRedFlags } from "./safety";

const TOKEN_PATTERN = /^[A-Za-z0-9_-]+$/;
const ACTIVE_CHECKIN_PATH = "/p/v1/demo/active-checkin";
const CODE_FALLBACK_MESSAGE = "Enter the check-in code from your text message below.";

type CaseKey = "a" | "b" | "c" | "d";
const CASE_NAMES: Record<CaseKey, { name: string; initial: string }> = {
  a: { name: "Maribel", initial: "M" },
  b: { name: "Desmond", initial: "D" },
  c: { name: "Corinne", initial: "C" },
  d: { name: "Leonard", initial: "L" },
};

function parseCaseKey(): CaseKey | null {
  const raw = new URLSearchParams(window.location.search).get("case")?.trim().toLowerCase();
  if (raw === "a" || raw === "b" || raw === "c" || raw === "d") return raw;
  return !parseToken() || window.history.state?.fromPortal === true ? "a" : null;
}

function parseToken() {
  const { pathname, search } = window.location;
  const value = pathname.match(/^\/l\/([A-Za-z0-9_-]+)\/?$/)?.[1] ?? new URLSearchParams(search).get("token");
  return value && TOKEN_PATTERN.test(value) ? value : "";
}

function keepQuery(path: string, caseKey: CaseKey, embedded = false) {
  const current = new URLSearchParams(window.location.search);
  const params = new URLSearchParams();
  if (caseKey !== "a") params.set("case", caseKey);
  if (current.get("unstarted") === "1") params.set("unstarted", "1");
  const threadId = current.get("thread_id");
  if (threadId) params.set("thread_id", threadId);
  const pin = current.get("pin");
  if (pin) params.set("pin", pin);
  if (embedded) params.set("embed", "1");
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

const LOOPBACK_ORIGIN = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$/i;

export function resolveStageParentOrigin(referrer = document.referrer, loc: Pick<Location, "origin" | "protocol" | "hostname"> = window.location): string | null {
  if (referrer) {
    try {
      const origin = new URL(referrer).origin;
      if (LOOPBACK_ORIGIN.test(origin) || origin === loc.origin) return origin;
      return null;
    } catch {
      return null;
    }
  }
  if (LOOPBACK_ORIGIN.test(loc.origin)) {
    return `${loc.protocol}//${loc.hostname}:3100`;
  }
  return null;
}

type CheckInData = Record<string, unknown>;
type OpenCheckIn = (token: string, initialData?: CheckInData, focusCompanion?: boolean, initialQuestion?: string) => void;

const HOME_COMPANION_PROMPTS = ["What happens next?", "Where do I go?"] as const;

function submitHomeOnEnter(e: ReactKeyboardEvent<HTMLTextAreaElement>) {
  if (e.key !== "Enter" || e.shiftKey || e.altKey || e.ctrlKey || e.metaKey || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
  e.preventDefault();
  if (e.currentTarget.value.trim()) e.currentTarget.form?.requestSubmit();
}

type Tile = { id: string; label: string; icon: string; target: "checkin" | "results" | "info" };

const RESULTS_NOTE = "Imaging results in review";
const RESULTS_ICON = "M7 4h10v16H7zM10 9h4M10 13h4";

const TILES: readonly Tile[] = [
  { id: "appointments", label: "Appointments", icon: "M7 3v3m10-3v3M4 9h16M5 6h14a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1z", target: "info" },
  { id: "messages", label: "Messages", icon: "M4 6h16v10H8l-4 3V6z", target: "checkin" },
  { id: "results", label: "Test Results", icon: RESULTS_ICON, target: "results" },
  { id: "medications", label: "Medications", icon: "M8 12l4-4a3 3 0 0 1 4 4l-4 4a3 3 0 0 1-4-4zm2-2l4 4", target: "info" },
  { id: "checkin", label: "Care Check-In", icon: "M9 12l2 2 4-4m5 2a8 8 0 1 1-16 0 8 8 0 0 1 16 0z", target: "checkin" },
  { id: "companion", label: "Care Companion", icon: "M12 4a8 8 0 0 1 7 11.8L20 20l-4.2-1A8 8 0 1 1 12 4z", target: "checkin" },
];

const STAGE_KEYS = ["1", "2", "3", "0"];
const STAGE_CODES: Record<string, string> = { Digit1: "1", Digit2: "2", Digit3: "3", Digit0: "0" };

function StatusBar() {
  return <div className="status-bar" aria-hidden="true">
    <span className="status-time">9:41</span>
    <span className="status-icons">
      <svg viewBox="0 0 15 11" width="15" height="11" fill="currentColor">
        <rect x="0" y="7" width="2.5" height="4" rx="0.7" />
        <rect x="4" y="5" width="2.5" height="6" rx="0.7" />
        <rect x="8" y="2.5" width="2.5" height="8.5" rx="0.7" />
        <rect x="12" y="0" width="2.5" height="11" rx="0.7" />
      </svg>
      <svg viewBox="0 0 16 12" width="14" height="11" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round">
        <path d="M1.5 4.2C5.2 1.1 10.8 1.1 14.5 4.2" />
        <path d="M4.1 7C6.3 5.1 9.7 5.1 11.9 7" />
        <circle cx="8" cy="10" r="1.1" fill="currentColor" stroke="none" />
      </svg>
      <svg viewBox="0 0 24 12" width="22" height="11" fill="none">
        <rect x="0.75" y="1.25" width="19.5" height="9.5" rx="2.5" stroke="currentColor" strokeWidth="1.4" />
        <rect x="2.6" y="3.1" width="15.8" height="5.8" rx="1.2" fill="currentColor" />
        <path d="M21.8 4.2V7.8" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
      </svg>
    </span>
  </div>;
}

function verifiedView(data: CheckInData) {
  return data.locked !== true && data.authenticated !== false && data.dob_verified !== false &&
    data.verified !== false && (data.verified === true || data.dob_verified === true);
}

// Updates come only from the same link that owns the DOB-verified cookie.
function usePatientUpdates(path: string | undefined, receive: (data: CheckInData) => void,
  onAccess: (status: number) => void, onUnavailable: () => void, alreadyLoaded = false) {
  const skipFirst = useRef(alreadyLoaded);
  useEffect(() => {
    if (!path) return;
    const url = path;
    const controller = new AbortController();
    let pending = false;
    async function poll() {
      if (pending) return;
      pending = true;
      try {
        const res = await fetch(url, { credentials: "include", cache: "no-store", signal: controller.signal });
        if (controller.signal.aborted) return;
        if ([401, 403, 423].includes(res.status)) return onAccess(res.status);
        if (!res.ok) throw new Error();
        const reply = await readReply(res);
        if (controller.signal.aborted) return;
        if (!verifiedView(reply)) return onAccess(reply.locked === true ? 423 : 401);
        receive(reply);
      } catch {
        if (!controller.signal.aborted) onUnavailable();
      } finally { pending = false; }
    }
    if (skipFirst.current) skipFirst.current = false;
    else void poll();
    const timer = setInterval(poll, 4000);
    window.addEventListener("online", poll);
    return () => { controller.abort(); clearInterval(timer); window.removeEventListener("online", poll); };
  }, [path, receive, onAccess, onUnavailable]);
}

function PortalHome({ onOpen, caseKey, config, sessionToken, redFlagsByToken, unattachedRedFlag, unattachedRedFlagCase, lastEnrollmentToken }: {
  onOpen: OpenCheckIn; caseKey: CaseKey; config: Config; sessionToken: string;
  redFlagsByToken: MutableRefObject<Map<string, string>>;
  unattachedRedFlag: MutableRefObject<string>;
  unattachedRedFlagCase: MutableRefObject<CaseKey | null>;
  lastEnrollmentToken: MutableRefObject<string>;
}) {
  const query = new URLSearchParams(window.location.search);
  const unstarted = query.get("unstarted") === "1";
  const [view, setView] = useState<CheckInData>();
  const clearView = useCallback(() => setView(undefined), []);
  usePatientUpdates(sessionToken && !unstarted ? linkPath(sessionToken) : undefined, setView, clearView, clearView);
  const thread = query.get("thread_id");
  const currentView = !unstarted && (!thread || view?.thread_id === thread) ? view : undefined;
  const instructions = currentView ? deliveredInstructions(currentView) : [];
  const counts: Partial<Record<string, number>> = {
    messages: instructions.length,
    checkin: currentView && needsCheckInResponse(currentView) ? 1 : 0,
  };
  const [code, setCode] = useState("");
  const [showCode, setShowCode] = useState(false);
  const [notice, setNotice] = useState("");
  const [codeMessage, setCodeMessage] = useState("");
  const [homeQuestion, setHomeQuestion] = useState("");
  const [homeUrgentAlert, setHomeUrgentAlert] = useState(() => {
    const boundToken = sessionToken || lastEnrollmentToken.current;
    if (boundToken) return Boolean(redFlagsByToken.current.get(boundToken));
    return Boolean(unattachedRedFlag.current && (!unattachedRedFlagCase.current || unattachedRedFlagCase.current === caseKey));
  });
  const [companionCollapsed, setCompanionCollapsed] = useState(false);
  const [opening, setOpening] = useState(false);
  const [focusCode, setFocusCode] = useState(0);
  const inFlight = useRef(false);
  const companionIntent = useRef(false);
  const pendingQuestion = useRef("");
  const mounted = useRef(true);
  const questionInput = useRef<HTMLTextAreaElement>(null);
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

  function recordPortalRedFlag(text: string) {
    const boundToken = sessionToken || lastEnrollmentToken.current;
    if (boundToken) {
      redFlagsByToken.current.set(boundToken, text);
    } else {
      unattachedRedFlag.current = text;
      unattachedRedFlagCase.current = caseKey;
    }
    pendingQuestion.current = "";
  }

  function resolveHandoffQuestion(targetToken: string) {
    const tokenRed = redFlagsByToken.current.get(targetToken);
    if (tokenRed) return tokenRed;
    const bareHomeRed = !sessionToken && !lastEnrollmentToken.current && (!unattachedRedFlagCase.current || unattachedRedFlagCase.current === caseKey)
      ? unattachedRedFlag.current
      : "";
    if (bareHomeRed) return bareHomeRed;
    return pendingQuestion.current;
  }

  async function openActiveCheckIn(focusCompanion = false, initialQuestion = "") {
    if (inFlight.current) return;
    companionIntent.current = focusCompanion;
    const isRed = screenFreeTextRedFlags(initialQuestion).matched;
    if (isRed) {
      recordPortalRedFlag(initialQuestion);
    } else {
      pendingQuestion.current = initialQuestion;
    }
    if (unstarted) {
      revealCode(CODE_FALLBACK_MESSAGE);
      return;
    }
    inFlight.current = true;
    setOpening(true);
    setNotice("");
    try {
      const endpoint = sessionToken ? linkPath(sessionToken) : keepQuery(ACTIVE_CHECKIN_PATH, caseKey);
      const response = await fetch(endpoint, { method: sessionToken ? "GET" : "POST", credentials: "include", cache: "no-store" });
      if (!response.ok) throw new Error("Check-in is not available");
      const reply = await readReply(response);
      const token = sessionToken || reply.token;
      if (typeof token !== "string" || !TOKEN_PATTERN.test(token)) throw new Error("Check-in is not available");
      if (!mounted.current) return;
      onOpen(token, reply, focusCompanion, resolveHandoffQuestion(token));
    } catch {
      if (mounted.current) revealCode(CODE_FALLBACK_MESSAGE);
    } finally {
      inFlight.current = false;
      if (mounted.current) setOpening(false);
    }
  }

  function submitHomeQuestion(raw: string) {
    const trimmed = raw.trim();
    if (!trimmed) return;
    // Screen every free-text input locally before any in-flight guard, check-in open, or companion request.
    const isRed = screenFreeTextRedFlags(trimmed).matched;
    if (isRed) {
      setHomeUrgentAlert(true);
      recordPortalRedFlag(trimmed);
    }
    if (inFlight.current) {
      if (isRed) setHomeQuestion("");
      return;
    }
    setHomeQuestion("");
    void openActiveCheckIn(true, trimmed);
  }

  function handleHomeCompanionSubmit(event: FormEvent) {
    event.preventDefault();
    submitHomeQuestion(homeQuestion);
  }

  function submitCode(event: FormEvent) {
    event.preventDefault();
    const value = code.trim();
    if (!TOKEN_PATTERN.test(value)) {
      setCodeMessage("Check the code and try again.");
      return;
    }
    onOpen(value, undefined, companionIntent.current, resolveHandoffQuestion(value));
  }

  return <div className="home">
    <h1 className="greeting">Hi, {CASE_NAMES[caseKey].name}</h1>

    <CareTeamInstructionCard instructions={instructions} config={config} />

    {!unstarted && <section className="urgent-alert" aria-labelledby="urgent-heading">
      <div className="urgent-title">
        <svg className="urgent-icon" aria-hidden="true" focusable="false" viewBox="0 0 24 24" width="18" height="18"
          fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
          <circle cx="12" cy="12" r="9" />
          <path d="M12 7.5v5M12 16.2v.1" />
        </svg>
        <h2 id="urgent-heading">Urgent: tell us how you feel right now.</h2>
      </div>
      <button type="button" className="urgent-cta" disabled={opening} aria-busy={opening} onClick={() => void openActiveCheckIn()}>
        {opening ? "Opening check-in..." : "Start Urgent Symptom Check"}
      </button>
    </section>}

    <section className="card companion-home-card" data-testid="home-companion-card" aria-label="Care Companion">
      <div className="companion-home-head">
        <div className="companion-home-head-row">
          <h2 className="companion-home-title">Care Companion</h2>
          <button type="button" className="companion-minimize" data-testid="minimize-companion-btn"
            aria-label={companionCollapsed ? "Expand Care Companion" : "Minimize Care Companion"}
            aria-expanded={!companionCollapsed} onClick={() => setCompanionCollapsed(v => !v)}>
            {companionCollapsed ? "Show" : "Hide"}
          </button>
        </div>
        {!companionCollapsed && <p className="companion-home-sub">Ask about your visit, parking, or next steps.</p>}
      </div>
      {homeUrgentAlert && <div className="companion-home-urgent" role="alert" data-testid="home-urgent-alert">
        <p>You mentioned symptoms that could be urgent. If this is an emergency, call 911 now.</p>
        <SafeTelLink phone="911" label={SN_EMERGENCY_NOW.button_label} config={config} className="dial companion-home-dial" />
      </div>}
      {!companionCollapsed && <>
        <div className="companion-home-chips" role="group" aria-label="Quick questions">
          {HOME_COMPANION_PROMPTS.map(prompt => <button type="button" key={prompt} className="companion-chip"
            disabled={opening} onClick={() => submitHomeQuestion(prompt)}>{prompt}</button>)}
        </div>
        <form className="companion-home-form" onSubmit={handleHomeCompanionSubmit}>
          <textarea ref={questionInput} id="home-companion-question" aria-label="Ask Care Companion"
            placeholder="Ask a question about your visit or next steps..."
            rows={2} value={homeQuestion} enterKeyHint="send"
            onKeyDown={submitHomeOnEnter} onChange={e => setHomeQuestion(e.target.value)} />
          <button type="submit" className="companion-home-send" disabled={!homeQuestion.trim() || opening}>
            {opening ? "..." : "Send"}
          </button>
        </form>
      </>}
    </section>

    <section className="tile-grid" aria-label="Portal shortcuts">
      {TILES.map(tile => <button type="button" key={tile.id} className="portal-tile"
        disabled={opening && tile.target === "checkin"} onClick={() => {
          if (tile.target === "checkin") void openActiveCheckIn(tile.id === "companion");
          else if (tile.target === "results") setNotice(RESULTS_NOTE);
          else setNotice(`Open your check-in to view ${tile.label.toLowerCase()}.`);
        }}>
        <span className="tile-icon">
          <svg aria-hidden="true" viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
            <path d={tile.icon} />
          </svg>
          {Boolean(counts[tile.id]) && <span className="tile-badge">{counts[tile.id]}</span>}
        </span>
        <span className="tile-label">{tile.label}</span>
      </button>)}
    </section>

    <section className="updates-feed" aria-labelledby="updates-heading">
      <h2 id="updates-heading" className="feed-title">Your Updates</h2>
      {notice && <p className="portal-notice" role="status">{notice}</p>}
      <article className="portal-card">
        <span className="card-icon" aria-hidden="true">
          <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
            <path d={RESULTS_ICON} />
          </svg>
        </span>
        <div className="card-text">
          <p className="card-sender">Test Results</p>
          <p className="card-note">{RESULTS_NOTE}</p>
        </div>
      </article>
    </section>

    <section className="code-area" aria-label="Check-in code">
      {!showCode && <button type="button" className="code-link" onClick={() => revealCode()}>Have a code?</button>}
      {showCode && <form className="code-entry" noValidate onSubmit={submitCode}>
        <label htmlFor="check-code">Check-in code</label>
        {codeMessage && <p id="check-code-message" className="code-message" role="alert">{codeMessage}</p>}
        <input ref={codeInput} id="check-code" value={code} onChange={e => setCode(e.target.value)}
          aria-describedby={codeMessage ? "check-code-message" : undefined}
          pattern="[a-zA-Z0-9_\-]+" autoComplete="off" autoCapitalize="none" required />
        <button className="secondary">Continue</button>
      </form>}
    </section>
    <CompanionLauncher input={questionInput} home collapsed={companionCollapsed}
      onExpand={() => {
        setCompanionCollapsed(false);
        requestAnimationFrame(() => questionInput.current?.focus());
      }}
      onOpenNotice={notice ? () => void openActiveCheckIn(true) : undefined} />
  </div>;
}

function Enrollment({ token, initialData, config, onReplay, focusCompanion, initialCompanionQuestion, onConsumeInitialQuestion }: {
  token: string; initialData?: CheckInData; config: Config; onReplay: () => void; focusCompanion: boolean;
  initialCompanionQuestion?: string; onConsumeInitialQuestion?: () => void;
}) {
  const hydrated = !!initialData && verifiedView(initialData);
  const [stage, setStage] = useState<"loading" | "dob" | "ready" | "locked" | "unavailable">(hydrated ? "ready" : "loading");
  const [data, setData] = useState<CheckInData>(() => hydrated && initialData ? initialData : {});
  const [dob, setDob] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [urgent, setUrgent] = useState(false);
  const path = linkPath(token);
  const rememberEmergency = useCallback(() => setUrgent(true), []);
  const apply = useCallback((value: CheckInData) => {
    if (value.demo_mode === "replay") onReplay();
    setData(value);
    setError("");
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
        if (verifiedView(reply)) {
          apply(reply);
          setStage("ready");
        } else setStage("dob");
      } catch { if (!controller.signal.aborted) setStage("unavailable"); }
    }
    void lookup();
    return () => controller.abort();
  }, [path, refresh, apply, access, onReplay, hydrated]);

  const unavailable = useCallback(() => setError("Updates are unavailable. Trying again."), []);
  usePatientUpdates(stage === "ready" ? path : undefined, apply, access, unavailable, hydrated);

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
      if (!verifiedView(reply)) { setError("Check your date of birth and try again."); return; }
      apply(reply);
      setDob("");
      setStage("ready");
    } catch { setError("We could not open your check-in. Please try again."); }
    finally { setBusy(false); }
  }

  if (stage === "ready") return <>
    <CheckIn token={token} config={config} data={data} onAccess={access} onEmergency={rememberEmergency}
      focusCompanion={focusCompanion} initialCompanionQuestion={initialCompanionQuestion}
      onConsumeInitialQuestion={onConsumeInitialQuestion} />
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

function homeSessionToken(): string {
  const value = window.history.state?.checkInToken;
  return typeof value === "string" && TOKEN_PATTERN.test(value) ? value : "";
}

export default function App() {
  const [config] = useState(() => readConfig(window.__OPENPACS_PATIENT_CONFIG__));
  const [isEmbedded] = useState(() => new URLSearchParams(window.location.search).get("embed") === "1");
  const [caseKey, setCaseKey] = useState(parseCaseKey);
  const [token, setToken] = useState(parseToken);
  const [homeToken, setHomeToken] = useState(homeSessionToken);
  const [focusCompanion, setFocusCompanion] = useState(false);
  const [initialQuestion, setInitialQuestion] = useState("");
  const [initialData, setInitialData] = useState<CheckInData | undefined>();
  const [replay, setReplay] = useState(config.demoMode === "replay");
  const [large, setLarge] = useState(false);
  const onReplay = useCallback(() => setReplay(true), []);
  const redFlagsByTokenRef = useRef<Map<string, string>>(new Map());
  const unattachedRedFlagRef = useRef("");
  const unattachedRedFlagCaseRef = useRef<CaseKey | null>(null);
  const lastEnrollmentTokenRef = useRef<string>(parseToken() || homeSessionToken());
  const clearInitialQuestion = useCallback(() => {
    setInitialQuestion("");
    if (token) redFlagsByTokenRef.current.delete(token);
    if (!lastEnrollmentTokenRef.current && unattachedRedFlagRef.current) {
      unattachedRedFlagRef.current = "";
      unattachedRedFlagCaseRef.current = null;
    }
  }, [token]);
  const scrollArea = useRef<HTMLDivElement>(null);

  const resetScroll = useCallback(() => {
    window.scrollTo(0, 0);
    if (scrollArea.current) scrollArea.current.scrollTop = 0;
  }, []);

  // Inside the /stage frame, report pane focus and forward Alt+1/2/3/0 to the parent.
  useEffect(() => {
    if (!isEmbedded || !window.parent || window.parent === window) return;
    const targetOrigin = resolveStageParentOrigin();
    if (!targetOrigin) return;
    const parent = window.parent;
    const onPointerDown = () => parent.postMessage({ type: "hilum:pane-focus", pane: "patient" }, targetOrigin);
    const onKeyDown = (e: KeyboardEvent) => {
      if (!e.altKey || e.ctrlKey || e.metaKey) return;
      const key = STAGE_CODES[e.code] ?? (STAGE_KEYS.includes(e.key) ? e.key : undefined);
      if (!key) return;
      e.preventDefault();
      parent.postMessage({ type: "hilum:stage-key", key }, targetOrigin);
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
      const nextCase = parseCaseKey();
      const nextToken = parseToken();
      const nextHomeToken = homeSessionToken();
      if (unattachedRedFlagCaseRef.current && nextCase && nextCase !== unattachedRedFlagCaseRef.current) {
        unattachedRedFlagRef.current = "";
        unattachedRedFlagCaseRef.current = null;
      }
      if (nextToken) {
        lastEnrollmentTokenRef.current = nextToken;
      } else if (nextHomeToken) {
        lastEnrollmentTokenRef.current = nextHomeToken;
      }
      setInitialData(undefined);
      setFocusCompanion(false);
      setInitialQuestion(nextToken ? (redFlagsByTokenRef.current.get(nextToken) ?? "") : "");
      setCaseKey(nextCase);
      setToken(nextToken);
      setHomeToken(nextHomeToken);
    }
    window.addEventListener("popstate", sync);
    return () => window.removeEventListener("popstate", sync);
  }, []);

  const openCheckIn = useCallback<OpenCheckIn>((next, data, companion = false, question = "") => {
    const incomingRed = screenFreeTextRedFlags(question).matched;
    const unattachedRed = !lastEnrollmentTokenRef.current && (!unattachedRedFlagCaseRef.current || unattachedRedFlagCaseRef.current === caseKey)
      ? unattachedRedFlagRef.current
      : "";
    let resolvedQuestion = question;
    if (incomingRed) {
      redFlagsByTokenRef.current.set(next, question);
      unattachedRedFlagRef.current = "";
      unattachedRedFlagCaseRef.current = null;
      resolvedQuestion = question;
    } else if (redFlagsByTokenRef.current.has(next)) {
      resolvedQuestion = redFlagsByTokenRef.current.get(next)!;
    } else if (unattachedRed) {
      redFlagsByTokenRef.current.set(next, unattachedRed);
      unattachedRedFlagRef.current = "";
      unattachedRedFlagCaseRef.current = null;
      resolvedQuestion = unattachedRed;
    }
    lastEnrollmentTokenRef.current = next;
    window.history.replaceState({ ...window.history.state, checkInToken: next }, "");
    window.history.pushState({ fromPortal: true }, "", keepQuery("/l/" + encodeURIComponent(next), caseKey ?? "a", isEmbedded));
    setInitialData(data);
    setFocusCompanion(companion);
    setInitialQuestion(resolvedQuestion);
    setToken(next);
    resetScroll();
  }, [isEmbedded, caseKey, resetScroll]);

  const goHome = () => {
    if (!caseKey) return;
    if (token) lastEnrollmentTokenRef.current = token;
    window.history.pushState({ checkInToken: token }, "", keepQuery("/", caseKey, isEmbedded));
    setHomeToken(token);
    setInitialData(undefined);
    setInitialQuestion("");
    setToken("");
    resetScroll();
  };

  const toggleLarge = () => { document.documentElement.classList.toggle("large-print", !large); setLarge(!large); };

  return <main data-testid="page-shell" className={isEmbedded ? "embedded-shell" : "phone-shell"}>
    <StatusBar />
    <header className="app-bar portal-header">
      <div className="bar-lead">
        {token && caseKey
          ? <button type="button" className="bar-back" onClick={goHome}>
              <svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" width="18" height="18" fill="none"
                stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M15 18l-6-6 6-6" />
              </svg>
              <span className="bar-back-label">Back</span>
            </button>
          : <HilumMark />}
        <span className="bar-title">{token ? "Care Check-In" : "Patient Care Portal"}</span>
      </div>
      <div className="bar-actions">
        <button type="button" className="font-toggle" aria-label={large ? "Use standard print" : "Use large print"}
          aria-pressed={large} onClick={toggleLarge}>Aa</button>
        {caseKey && <span className="avatar patient-avatar" aria-hidden="true">{CASE_NAMES[caseKey].initial}</span>}
      </div>
    </header>
    <div className="phone-scroll" ref={scrollArea}>
      {token
        ? <>
            <div className="subhead">
              <h1>Patient check-in</h1>
              <p className="emergency-strip">Call 911 if you have an emergency.</p>
            </div>
            <Enrollment key={token} token={token} initialData={initialData} config={config} onReplay={onReplay}
              focusCompanion={focusCompanion} initialCompanionQuestion={initialQuestion}
              onConsumeInitialQuestion={clearInitialQuestion} />
          </>
        : <PortalHome key={homeToken} sessionToken={homeToken} onOpen={openCheckIn} caseKey={caseKey ?? "a"} config={config}
            redFlagsByToken={redFlagsByTokenRef} unattachedRedFlag={unattachedRedFlagRef}
            unattachedRedFlagCase={unattachedRedFlagCaseRef} lastEnrollmentToken={lastEnrollmentTokenRef} />}
      <footer className="app-footer">
        <span className="badge synthetic">{SYNTHETIC_BADGE}</span>
        {replay && <span className="badge replay">{REPLAY_BADGE}</span>}
        {!isEmbedded && <span>{REGULATORY_NOTICE}</span>}
      </footer>
    </div>
  </main>;
}
