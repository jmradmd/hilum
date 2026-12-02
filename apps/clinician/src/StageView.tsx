import { useCallback, useEffect, useRef, useState } from "react";
import { REGULATORY_NOTICE, REPLAY_BADGE, SYNTHETIC_BADGE } from "../../shared/clinical-strings";
import { AgentWire, type ReadingMode, type WireStats } from "./AgentWire";
import { api, config, part, personas, providerPath, reason, RequestFailure } from "./api";
import { HarnessWizardModal } from "./HarnessWizardModal";
import { CASE_BY_ID, STAGE_CASES, RADIOLOGIST, devLogin, type CaseId, type StageCaseSpec } from "./cases";
// StageView no longer creates threads; OpenPACS does on a confirmed dispatch. The helpers stay exported.
export { createStageThread, stageThreadParticipants } from "./cases";
import { POLICY_PRESETS, type PolicyPreset } from "./OptionCards";
import { PhoneStatusBar } from "./StatusBar";
import { TimeWarpBar } from "./TimeWarpBar";
import { setScenarioVariant, type ScenarioVariant, type Side } from "./wire";

// At 1520px+ wide and 680px+ tall the feed docks along the bottom broadcast row; narrower or shorter stages use a slide-over drawer.
const WIRE_DOCK_QUERY = "(min-width: 1520px) and (min-height: 680px)";
const DEMO_CASES_READ = 40;
const VARIANTS: readonly { id: ScenarioVariant; label: string }[] = [
  { id: "3A", label: "3A: Known Outside Cancer" },
  { id: "3B", label: "3B: First-Time Cancer" },
];
const MODE_POLL_MS = 10_000;
// While mode status is unreadable, retry fast so a brief reconnect clears the error within seconds.
const MODE_RETRY_MS = 2_000;
const MODE_UNAVAILABLE = "Mode status unavailable: ";
let stageBootSeq = 0;

function freshEpisodeNonce() {
  return Date.now() * 100 + (++stageBootSeq % 100);
}

// What the radiologist agent reports about its own runtime on /r/v1/models.
export type AgentRuntimeMode = "live" | "replay" | "unknown" | "unavailable";

export function agentRuntimeOf(res: unknown): AgentRuntimeMode {
  if (!res || typeof res !== "object") return "unknown";
  const top = res as { mode?: unknown; from_replay?: unknown; agent_runtime?: unknown; models?: unknown };
  if (top.from_replay === true || top.mode === "replay" || top.agent_runtime === "replay") return "replay";
  if (top.mode === "live" || top.mode === "native" || top.agent_runtime === "live" || top.agent_runtime === "native") {
    return "live";
  }
  const models = Array.isArray(top.models) ? (top.models as { mode?: unknown; from_replay?: unknown; selected?: unknown }[]) : [];
  const chosen = models.filter((m) => m && m.selected === true);
  const rows = chosen.length ? chosen : models;
  if (rows.some((m) => m?.from_replay === true || m?.mode === "replay")) return "replay";
  if (rows.some((m) => m?.mode === "live" || m?.mode === "native")) return "live";
  return "unknown";
}

// Coordination service mode and agent runtime disagree: an agent answers from replay while the
// service claims live (or cannot be read), or the service replays while the agent runs live.
export function modesDisagree(serviceMode: string, agent: AgentRuntimeMode) {
  if (serviceMode === "live") return agent === "replay" || agent === "unavailable";
  if (serviceMode === "replay") return agent === "live";
  return false;
}

function resolveOrigin(candidate: string | null | undefined, fallback: string) {
  if (!candidate) return fallback;
  const trimmed = candidate.trim();
  if (!/^https?:\/\/[^\s/]+/i.test(trimmed)) return fallback;
  return new URL(trimmed).origin;
}

const LOOPBACK_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]", "::1"]);

// The http(s) origin of `candidate` when it names a loopback host or this page's own host, else null.
// Query strings and referrers are attacker-controlled, so anything else must never become a trusted origin.
export function trustedLocalOrigin(candidate: string | null | undefined): string | null {
  if (!candidate) return null;
  let url: URL;
  try {
    url = new URL(candidate.trim());
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  const host = url.hostname.toLowerCase();
  if (!LOOPBACK_HOSTS.has(host) && host !== location.hostname.toLowerCase()) return null;
  return url.origin;
}

function resolveViewerOrigin() {
  const fallback = `${location.protocol}//${location.hostname}:3000`;
  return trustedLocalOrigin(new URLSearchParams(location.search).get("viewer")) ?? fallback;
}

function resolvePatientOrigin() {
  const fallback = `${location.protocol}//${location.hostname}:3200`;
  return resolveOrigin(config.PUBLIC_PATIENT_BASE_URL, fallback);
}

type PaneId = "pacs" | "clinician" | "patient";
type Visibility = Record<PaneId, boolean>;

const PANES: readonly PaneId[] = ["pacs", "clinician", "patient"];
const PANE_LABEL: Record<PaneId, string> = { pacs: "PACS", clinician: "Clinician", patient: "Patient" };
const PANE_SHORTCUT: Record<PaneId, string> = { pacs: "1", clinician: "2", patient: "3" };
const ALL_VISIBLE: Visibility = { pacs: true, clinician: true, patient: true };
const KEY_CODES: Record<string, string> = { Digit1: "1", Digit2: "2", Digit3: "3", Digit0: "0" };
const RESIZE_PULSE_MS = [0, 60, 180];

function isPane(value: unknown): value is PaneId {
  return value === "pacs" || value === "clinician" || value === "patient";
}

function isTyping(target: EventTarget | null) {
  const el = (target instanceof HTMLElement ? target : null) ?? (document.activeElement as HTMLElement | null);
  if (!el) return false;
  return el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName);
}

export function StageView() {
  const viewerOrigin = resolveViewerOrigin();
  const patientOrigin = resolvePatientOrigin();
  const clinicianOrigin = location.origin;
  const initialCase = (() => {
    const raw = (new URLSearchParams(location.search).get("case") || "a").trim().toLowerCase();
    return raw === "b" || raw === "c" || raw === "d" ? raw : "a";
  })();
  const initialSpec = CASE_BY_ID[initialCase];
  // The embed flag tells OpenPACS it runs inside /stage; the standalone link opens the full viewer.
  // An embedded viewer never carries a thread: OpenPACS starts the episode and reports it back.
  const viewerUrlFor = (spec: StageCaseSpec, embed = true, episode = 0) =>
    `${viewerOrigin}/openpacs?StudyInstanceUIDs=${spec.studyUid}` +
    (embed ? `&embed=1&stage_origin=${encodeURIComponent(window.location.origin)}&episode=${episode}` : "");
  const unstartedClinicianUrl = (spec: StageCaseSpec, episode: number) =>
    `${clinicianOrigin}/?embed=1&unstarted=${spec.id}&episode=${episode}`;
  const startedClinicianUrl = (threadId: string) => `${clinicianOrigin}/?thread_id=${part(threadId)}&embed=1`;
  const unstartedPatientUrl = (episode: number) => `${patientOrigin}/?embed=1&unstarted=1&episode=${episode}`;
  const patientUrlFor = (spec: StageCaseSpec, embed: boolean, threadId?: string) => {
    const qs = new URLSearchParams();
    if (spec.id !== "a") qs.set("case", spec.id);
    if (threadId) qs.set("thread_id", threadId);
    if (embed) qs.set("embed", "1");
    const s = qs.toString();
    return s ? `${patientOrigin}/?${s}` : `${patientOrigin}/`;
  };

  const [activeCase, setActiveCase] = useState<CaseId>(initialCase);
  const [token, setToken] = useState("");
  const [chaosOffline, setChaosOffline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatusText] = useState({ text: `${initialSpec.shortLabel} ready`, error: false });
  const setStatus = (text: string, error = false) => setStatusText({ text, error });
  // Every stage mount/reload, case selection, Reset and Case D variant switch opens a fresh,
  // unstarted episode with a unique nonce so embedded panes reset stale session state cleanly.
  const [initialEpisode] = useState(freshEpisodeNonce);
  const [episodeNonce, setEpisodeNonce] = useState(initialEpisode);
  const episodeRef = useRef(initialEpisode);
  const [viewerSrc, setViewerSrc] = useState(() => viewerUrlFor(initialSpec, true, initialEpisode));
  const [clinicianSrc, setClinicianSrc] = useState(() => unstartedClinicianUrl(initialSpec, initialEpisode));
  const [patientSrc, setPatientSrc] = useState(() =>
    initialCase === "a" ? unstartedPatientUrl(initialEpisode) : patientUrlFor(initialSpec, true),
  );
  const [activeThread, setActiveThread] = useState("");
  const [patientEnrolled, setPatientEnrolled] = useState(false);
  const [reloadKey, setReloadKey] = useState(0);

  // AgentWire, reading buffer and scenario controls.
  const [mode, setMode] = useState<ReadingMode>("reading");
  const [casesRead, setCasesRead] = useState(0);
  const [handled, setHandled] = useState<ReadonlySet<string>>(() => new Set());
  const [wireStats, setWireStats] = useState<WireStats>();
  const [wide, setWide] = useState(() => window.matchMedia(WIRE_DOCK_QUERY).matches);
  const [docked, setDocked] = useState(true);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [policy, setPolicy] = useState<PolicyPreset>("ACR");
  const [variant, setVariant] = useState<ScenarioVariant>();
  const [variantPending, setVariantPending] = useState(false);
  // Only the latest variant or policy request may update the stage; older replies are dropped.
  const variantSeq = useRef(0);
  const policySeq = useRef(0);
  // Synchronous latch: two clicks in one frame both see the same render-state `busy`.
  const chaosInFlight = useRef(false);
  const [demoMode, setDemoMode] = useState(config.DEMO_MODE);
  const [agentMode, setAgentMode] = useState<AgentRuntimeMode>("unknown");
  const [modeTick, setModeTick] = useState(0);
  const [demoOpen, setDemoOpen] = useState(false);
  // The Harness Wizard overlays the stage. Every pane stays mounted underneath, so closing it
  // returns to the exact live case state.
  const [wizardOpen, setWizardOpen] = useState(false);
  const wizardOpenRef = useRef(false);
  wizardOpenRef.current = wizardOpen;
  const wizardButton = useRef<HTMLButtonElement>(null);
  const closeWizard = useCallback(() => {
    setWizardOpen(false);
    window.requestAnimationFrame(() => wizardButton.current?.focus());
  }, []);
  const demoWrap = useRef<HTMLDivElement>(null);
  const demoButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!demoOpen) return;
    const outside = (event: PointerEvent) => {
      if (!event.composedPath().includes(demoWrap.current!)) setDemoOpen(false);
    };
    const blurred = () => setDemoOpen(false); // Pointer moved into an embedded frame.
    document.addEventListener("pointerdown", outside);
    window.addEventListener("blur", blurred);
    return () => {
      document.removeEventListener("pointerdown", outside);
      window.removeEventListener("blur", blurred);
    };
  }, [demoOpen]);
  const tokens = useRef(new Map<Side, Promise<string>>());

  // Pane layout state. Visibility and solo are CSS-only: iframes never unmount or reload.
  const [visible, setVisible] = useState<Visibility>(ALL_VISIBLE);
  const [solo, setSolo] = useState<PaneId | null>(null);
  const [focused, setFocused] = useState<PaneId | null>(null);

  const pacsFrameRef = useRef<HTMLIFrameElement>(null);
  const clinicianFrameRef = useRef<HTMLIFrameElement>(null);
  const patientFrameRef = useRef<HTMLIFrameElement>(null);

  const isVisible = (p: PaneId) => (solo !== null ? solo === p : visible[p]);
  const effective: Visibility = { pacs: isVisible("pacs"), clinician: isVisible("clinician"), patient: isVisible("patient") };
  const visibleCount = PANES.filter((p) => effective[p]).length;
  const phonesVisible = Number(effective.clinician) + Number(effective.patient);
  const layout = !effective.pacs
    ? "layout-phones"
    : phonesVisible === 2
      ? "layout-full"
      : phonesVisible === 1
        ? "layout-pacs-one"
        : "layout-pacs-only";

  const applyKey = useCallback((key: string) => {
    // Pane shortcuts never act on the stage hidden under the Harness Wizard.
    if (wizardOpenRef.current) return;
    if (key === "1") setSolo("pacs");
    else if (key === "2") setSolo("clinician");
    else if (key === "3") setSolo("patient");
    else if (key === "0" || key === "Escape") {
      // Restore clears both Solo and any pane hidden from the dock.
      setSolo(null);
      setVisible(ALL_VISIBLE);
    }
  }, []);

  const togglePane = (pane: PaneId) => {
    const base: Visibility = solo !== null ? { pacs: false, clinician: false, patient: false, [solo]: true } : visible;
    const next: Visibility = { ...base, [pane]: !base[pane] };
    if (!PANES.some((p) => next[p])) return;
    setSolo(null);
    setVisible(next);
  };

  const showAll = () => {
    setSolo(null);
    setVisible(ALL_VISIBLE);
  };

  const toggleSolo = (pane: PaneId) => setSolo((current) => (current === pane ? null : pane));

  // Keyboard shortcuts: 1/2/3 solo a pane, 0 or Escape restores. Alt+digit also works (macOS Option).
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (wizardOpenRef.current) return; // The wizard handles its own keys, including Escape.
      if (demoOpen && e.key === "Escape") {
        setDemoOpen(false);
        demoButton.current?.focus();
        return;
      }
      if (e.metaKey || e.ctrlKey || e.shiftKey || isTyping(e.target)) return;
      const key = e.key === "Escape" ? "Escape" : (KEY_CODES[e.code] ?? (/^[0-3]$/.test(e.key) ? e.key : null));
      if (!key) return;
      e.preventDefault();
      applyKey(key);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [applyKey, demoOpen]);

  // Messages from embedded panes: focus emphasis, forwarded shortcut keys, and OpenPACS episode events.
  useEffect(() => {
    const trusted = new Set([viewerOrigin, clinicianOrigin, patientOrigin]);
    const onMessage = (e: MessageEvent) => {
      if (!trusted.has(e.origin)) return;
      const data = e.data as {
        type?: unknown;
        pane?: unknown;
        key?: unknown;
        caseId?: unknown;
        threadId?: unknown;
        patientEnrolled?: unknown;
      } | null;
      if (!data || typeof data !== "object") return;
      const fromPacs = e.origin === viewerOrigin && Boolean(e.source) && e.source === pacsFrameRef.current?.contentWindow;
      if (data.type === "hilum:episode-started") {
        if (fromPacs && typeof data.threadId === "string" && data.threadId) {
          episodeStarted(data.threadId, data.caseId, data.patientEnrolled === true);
        }
      } else if (data.type === "hilum:select-case" && (e.origin === viewerOrigin || e.origin === clinicianOrigin)) {
        if (data.caseId === "a" || data.caseId === "b" || data.caseId === "c" || data.caseId === "d") {
          selectCase(data.caseId, false);
        }
      } else if (data.type === "hilum:pane-focus" && isPane(data.pane)) setFocused(data.pane);
      else if (data.type === "hilum:stage-key" && typeof data.key === "string") applyKey(data.key);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  });

  // Cross-origin iframe clicks never reach this document, but they blur the window and move
  // document.activeElement onto the iframe. While the stage window stays blurred, keep
  // watching so a jump from one iframe straight into another still moves the emphasis.
  // Only a change of activeElement moves the emphasis. Cornerstone canvases cancel pointerdown,
  // so a PACS click leaves activeElement on the previous iframe and relies on hilum:pane-focus,
  // which a stale poll must not overwrite.
  useEffect(() => {
    let watch: number | undefined;
    let lastActive: Element | null = document.activeElement;
    const sync = () => {
      const active = document.activeElement;
      if (!active || active === lastActive) return;
      lastActive = active;
      if (active === pacsFrameRef.current) setFocused("pacs");
      else if (active === clinicianFrameRef.current) setFocused("clinician");
      else if (active === patientFrameRef.current) setFocused("patient");
    };
    const onBlur = () => {
      window.setTimeout(sync, 0);
      window.clearInterval(watch);
      watch = window.setInterval(sync, 250);
    };
    const onFocus = () => {
      window.clearInterval(watch);
      lastActive = document.activeElement;
    };
    window.addEventListener("blur", onBlur);
    window.addEventListener("focus", onFocus);
    return () => {
      window.clearInterval(watch);
      window.removeEventListener("blur", onBlur);
      window.removeEventListener("focus", onFocus);
    };
  }, []);

  // PACS resize pulse: the WebGL viewer may miss container resizes, so nudge it after layout settles.
  const pacsVisible = effective.pacs;
  const stats = wireStats && wireStats.threadId === activeThread ? wireStats : undefined;
  const wireDisplay: "inline" | "drawer" = wide && docked && solo === null ? "inline" : "drawer";
  // The dock's Coordination Feed toggle: an inline feed collapses, a drawer opens or closes.
  const feedShown = wireDisplay === "inline" || drawerOpen;
  const toggleFeed = () => {
    if (wireDisplay === "inline") {
      setDocked(false);
      setDrawerOpen(false);
    } else setDrawerOpen((v) => !v);
  };
  // Case A shows the calm portal home until the episode starts. Clinical-only cases keep the patient
  // portal idle until a patient is enrolled on the thread and a person approves outreach or disclosure.
  // An approved disclosure without a patient stays a note.
  const patientLive = activeCase === "a" || Boolean(stats?.patientEnrolled && stats.patientLive);
  const disclosureWaiting = activeCase !== "a" && Boolean(stats?.patientLive && !stats.patientEnrolled);
  useEffect(() => {
    if (!pacsVisible) return;
    const timers = RESIZE_PULSE_MS.map((ms) =>
      window.setTimeout(() => {
        pacsFrameRef.current?.contentWindow?.postMessage({ type: "hilum:stage-resize" }, viewerOrigin);
      }, ms),
    );
    return () => timers.forEach((t) => window.clearTimeout(t));
  }, [pacsVisible, solo, visible, wireDisplay, patientLive, viewerOrigin]);

  useEffect(() => {
    const query = window.matchMedia(WIRE_DOCK_QUERY);
    const onChange = () => setWide(query.matches);
    onChange();
    query.addEventListener("change", onChange);
    return () => query.removeEventListener("change", onChange);
  }, []);

  const ensureToken = useCallback(async () => {
    if (token) return token;
    const session = await devLogin(personas[0]);
    setToken((current) => current || session);
    return session;
  }, [token]);

  // Answers post as the human that each proposal addresses. Sessions are cached per side.
  const tokenFor = useCallback(
    (side: Side) => {
      const cached = tokens.current.get(side);
      if (cached) return cached;
      const persona =
        side === "rad"
          ? RADIOLOGIST
          : side === "tech"
            ? personas.find((p) => p.role === "technologist")
            : side === "scheduler"
              ? personas.find((p) => p.role === "care_navigator")
              : undefined;
      const pending = persona ? devLogin(persona) : ensureToken();
      tokens.current.set(side, pending);
      pending.catch(() => tokens.current.delete(side));
      return pending;
    },
    [ensureToken],
  );

  const onWireStats = useCallback((next: WireStats) => {
    setWireStats(next);
    setHandled((prev) => {
      if (next.exchangeIds.every((id) => prev.has(id))) return prev;
      const merged = new Set(prev);
      next.exchangeIds.forEach((id) => merged.add(id));
      return merged;
    });
  }, []);

  // A Cat 1 or safety-net breakthrough opens the drawer even while reading, but only one that arrives
  // after the first snapshot of the thread. History on load never covers the phones.
  const breakthroughId = stats?.breakthroughId;
  const statsThread = stats?.threadId;
  const baseline = useRef<{ thread: string; id?: string }>();
  useEffect(() => {
    if (!statsThread) return;
    const prev = baseline.current;
    baseline.current = { thread: statsThread, id: breakthroughId };
    if (prev?.thread === statsThread && breakthroughId && prev.id !== breakthroughId) setDrawerOpen(true);
  }, [statsThread, breakthroughId]);

  // Clears every pane to an unstarted episode for `spec`. Nothing is written: no thread, no finding.
  function openEpisode(spec: StageCaseSpec, keepViewer: boolean) {
    const nextEpisode = episodeRef.current + 1;
    episodeRef.current = nextEpisode;
    setEpisodeNonce(nextEpisode);
    setActiveThread("");
    setPatientEnrolled(false);
    if (!keepViewer) setViewerSrc(viewerUrlFor(spec, true, nextEpisode));
    setClinicianSrc(unstartedClinicianUrl(spec, nextEpisode));
    setPatientSrc(spec.id === "a" ? unstartedPatientUrl(nextEpisode) : patientUrlFor(spec, true));
    return nextEpisode;
  }

  // OpenPACS confirmed a dispatch (or signed Case C) and reports the thread it created.
  function episodeStarted(threadId: string, caseId: unknown, enrolled: boolean) {
    if (threadId === activeThread) return;
    const spec = CASE_BY_ID[activeCase];
    if (caseId !== undefined && caseId !== activeCase) return;
    setActiveThread(threadId);
    setPatientEnrolled(enrolled);
    setClinicianSrc(startedClinicianUrl(threadId));
    if (activeCase === "a") {
      setPatientSrc(enrolled ? `${patientOrigin}/?thread_id=${part(threadId)}&embed=1` : unstartedPatientUrl(episodeRef.current));
    } else {
      setPatientSrc(patientUrlFor(spec, true, threadId));
    }
    setStatus(`${spec.shortLabel} started`);
    const episode = episodeRef.current;
    void (async () => {
      try {
        const auth = await ensureToken();
        // A variant or preset chosen before the start now binds to the new thread.
        const pendingVariant = activeCase === "d" ? variant : undefined;
        const pendingPolicy = activeCase === "c" && policy !== "ACR";
        if (!pendingVariant && !pendingPolicy) return;
        const note = await setScenarioVariant(auth, threadId, spec.accession, pendingVariant ?? null, policy);
        if (episode === episodeRef.current) setStatus(note);
      } catch (e) {
        if (episode === episodeRef.current) setStatus(reason(e), true);
      }
    })();
  }

  // Works before or after the episode starts: the variant switch always opens a fresh, unstarted
  // Case D episode. OpenPACS keeps its frame and resets its own episode on the message.
  async function chooseVariant(next: ScenarioVariant) {
    if (activeCase !== "d") {
      setStatus("Select Case D first.", true);
      return;
    }
    const seq = ++variantSeq.current;
    const spec = CASE_BY_ID.d;
    openEpisode(spec, true);
    setVariant(next);
    setVariantPending(true);
    pacsFrameRef.current?.contentWindow?.postMessage(
      { type: "hilum:scenario-variant", variant: next, threadId: "", resetEpisode: true },
      viewerOrigin,
    );
    try {
      const auth = await ensureToken();
      const note = await setScenarioVariant(auth, null, spec.accession, next, policy);
      if (seq === variantSeq.current) setStatus(note);
    } catch (e) {
      if (seq === variantSeq.current) setStatus(reason(e), true);
    } finally {
      if (seq === variantSeq.current) setVariantPending(false);
    }
  }

  // Case C and Case D forward the institutional preset to the radiologist agent. On Case C an
  // approved order also re-runs scheduling under the new preset. Before approval that is a 409
  // APPROVAL_REQUIRED, which is expected; any other refusal (such as a closed thread) is shown.
  // Before the episode starts the preset stays local and binds when OpenPACS reports the thread.
  async function choosePolicy(next: PolicyPreset) {
    if (stats?.closed) return;
    const prev = policy;
    const seq = ++policySeq.current;
    setPolicy(next);
    if (!activeThread || (activeCase !== "c" && activeCase !== "d")) return;
    try {
      const auth = await ensureToken();
      const note = await setScenarioVariant(
        auth,
        activeThread,
        CASE_BY_ID[activeCase].accession,
        activeCase === "d" ? variant : null,
        next,
      );
      if (seq !== policySeq.current) return;
      if (activeCase === "c") {
        try {
          await api(providerPath(activeThread) + "/request-scheduling", auth, { policy_preset: next });
        } catch (e) {
          if (!(e instanceof RequestFailure && e.status === 409 && e.code === "APPROVAL_REQUIRED")) throw e;
        }
      }
      if (seq === policySeq.current) setStatus(note);
    } catch (e) {
      if (seq === policySeq.current) {
        setPolicy(prev);
        setStatus(reason(e), true);
      }
    }
  }

  // Coordination service mode, chaos state and the radiologist agent's runtime, re-read every 10
  // seconds so the badge never claims Live AI while an agent answers from replay.
  const modeFailing = useRef(false);
  useEffect(() => {
    const ctl = new AbortController();
    let retry: number | undefined;
    const poll = async () => {
      window.clearTimeout(retry);
      const [modeRes, chaosRes, modelsRes] = await Promise.allSettled([
        api<{ mode?: string; demo_mode?: string }>("/v1/demo/mode", "", undefined, ctl.signal),
        api<{ llm_chaos_offline?: boolean; offline?: boolean }>("/v1/demo/chaos", "", undefined, ctl.signal),
        api<unknown>("/r/v1/models", "", undefined, ctl.signal),
      ]);
      if (ctl.signal.aborted) return;
      if (modeRes.status === "fulfilled") {
        setDemoMode(modeRes.value.demo_mode ?? modeRes.value.mode ?? config.DEMO_MODE);
      }
      if (chaosRes.status === "fulfilled") {
        setChaosOffline(Boolean(chaosRes.value.llm_chaos_offline || chaosRes.value.offline));
        if (modeFailing.current) {
          modeFailing.current = false;
          // Clear only our own sticky error; any newer status stays.
          setStatusText((s) => (s.error && s.text.startsWith(MODE_UNAVAILABLE) ? { text: "", error: false } : s));
        }
      } else if (!modeFailing.current) {
        modeFailing.current = true;
        setStatus(MODE_UNAVAILABLE + reason(chaosRes.reason), true);
      }
      setAgentMode(modelsRes.status === "fulfilled" ? agentRuntimeOf(modelsRes.value) : "unavailable");
      window.clearTimeout(retry);
      if (modeFailing.current) retry = window.setTimeout(() => void poll(), MODE_RETRY_MS);
    };
    void poll();
    const timer = window.setInterval(() => void poll(), MODE_POLL_MS);
    return () => {
      ctl.abort();
      window.clearInterval(timer);
      window.clearTimeout(retry);
    };
  }, [modeTick]);

  async function toggleChaos() {
    if (chaosInFlight.current) return;
    chaosInFlight.current = true;
    setBusy(true);
    setStatus("");
    try {
      const auth = await ensureToken();
      const next = !chaosOffline;
      const res = await api<{ llm_chaos_offline?: boolean }>("/v1/demo/chaos", auth, {
        llm_chaos_offline: next,
      });
      setChaosOffline(Boolean(res.llm_chaos_offline ?? next));
      setReloadKey((k) => k + 1);
      setModeTick((n) => n + 1);
      setStatus(next ? "Chaos offline enabled" : demoMode === "replay" ? "Replay AI restored" : "Live AI restored");
    } catch (e) {
      setStatus(reason(e), true);
    } finally {
      chaosInFlight.current = false;
      setBusy(false);
    }
  }

  // Selecting a case or pressing Reset only loads the study and clears every pane. The radiologist
  // starts the episode from OpenPACS; nothing here creates a thread or posts a finding.
  function selectCase(caseId: CaseId, forceReset = false) {
    if (chaosInFlight.current) return;
    const spec = CASE_BY_ID[caseId];
    // The presenter's Reading Study / Between Studies choice carries across case switches.
    // A new case or a reset starts without a scenario variant, and drops any pending one.
    if (caseId !== activeCase || forceReset) {
      variantSeq.current += 1;
      policySeq.current += 1;
      setVariantPending(false);
      setVariant(undefined);
    }
    setActiveCase(caseId);
    openEpisode(spec, false);
    setStatus(`${spec.shortLabel} ready`);
  }

  const mixedMode = modesDisagree(demoMode, agentMode);

  const paneClass = (pane: PaneId, base: string) =>
    [base, "stage-pane", `pane-${pane}`, !effective[pane] && "is-hidden", focused === pane && "is-focused"]
      .filter(Boolean)
      .join(" ");

  const soloButton = (pane: PaneId) => {
    const active = solo === pane;
    return (
      <button
        type="button"
        className={"stage-solo-btn" + (active ? " is-active" : "")}
        data-testid={`stage-solo-${pane}`}
        title={active ? "Restore all panes (0 or Esc)" : `Solo ${PANE_LABEL[pane]} (${PANE_SHORTCUT[pane]})`}
        onClick={() => toggleSolo(pane)}
      >
        {active ? "Restore" : "Solo"}
      </button>
    );
  };

  return (
    <div className="stage-shell" data-testid="stage-shell" data-episode={episodeNonce}>
      <header className="stage-bar" data-testid="stage-bar">
        <div className="stage-brand">
          <img src="/mark.svg" alt="Hilum" width={18} height={18} />
          <div className="stage-cases" role="group" aria-label="Stage case switcher" data-testid="stage-case-switcher">
            {STAGE_CASES.map((c) => (
              <button
                key={c.id}
                type="button"
                className={"stage-case-pill" + (activeCase === c.id ? " is-active" : "")}
                data-testid={`stage-case-${c.id}`}
                aria-pressed={activeCase === c.id}
                title={c.label}
                disabled={busy}
                onClick={() => selectCase(c.id, false)}
              >
                {activeCase === c.id ? c.label : c.shortLabel}
              </button>
            ))}
          </div>
          {activeCase === "d" && (
            <div className="stage-case-variants" role="group" aria-label="Case D scenario">
              {VARIANTS.map((v) => (
                <button
                  key={v.id}
                  type="button"
                  className={"stage-case-pill" + (variant === v.id ? " is-active" : "")}
                  aria-pressed={variant === v.id}
                  aria-label={v.label}
                  title={v.label}
                  disabled={busy || variantPending}
                  onClick={() => void chooseVariant(v.id)}
                >
                  {v.label}
                </button>
              ))}
            </div>
          )}
        </div>
        {status.error
          ? <span className="stage-status is-error" role="alert">{status.text}</span>
          : <span className="stage-status sr-only" role="status">{status.text}</span>}
        <div className="stage-controls">
          <div className="stage-mode" role="group" aria-label="Reading mode">
            <button
              type="button"
              className={"stage-mode-pill" + (mode === "reading" ? " is-active" : "")}
              aria-pressed={mode === "reading"}
              onClick={() => setMode("reading")}
            >
              Reading<span className="sr-only"> Study</span>
            </button>
            <button
              type="button"
              className={"stage-mode-pill" + (mode === "between" ? " is-active" : "")}
              aria-pressed={mode === "between"}
              onClick={() => setMode("between")}
            >
              Between Studies
            </button>
          </div>
          <span className="stage-counter" data-testid="stage-counter" data-cases-read={casesRead} data-handled={handled.size} aria-live="polite">
            {casesRead} read · {handled.size} handled
            {mode === "reading" && Boolean(stats?.held) && <span className="stage-counter-held">{stats?.held} waiting</span>}
          </span>
          <button
            type="button"
            ref={wizardButton}
            className="stage-btn stage-btn-wizard"
            data-testid="stage-harness-wizard-btn"
            aria-haspopup="dialog"
            aria-expanded={wizardOpen}
            onClick={() => {
              setDemoOpen(false);
              setWizardOpen(true);
            }}
          >
            Harness Wizard
          </button>
          <div className="stage-demo-wrap" ref={demoWrap}>
            <button type="button" ref={demoButton} className="stage-btn stage-btn-demo" data-testid="stage-demo-popover-btn"
              aria-expanded={demoOpen} aria-controls="stage-demo-popover" onClick={() => setDemoOpen(!demoOpen)}>
              Demo ▾
            </button>
            <div id="stage-demo-popover" className="stage-demo-popover" data-testid="stage-demo-popover" hidden={!demoOpen}>
              <div className="stage-simulation" role="group" aria-label="Simulated cases read">
                <button type="button" className="stage-sub-btn" onClick={() => setCasesRead((n) => n + 1)}>
                  +1 case
                </button>
                <button
                  type="button"
                  className="stage-sub-btn"
                  title={`Jump to ${DEMO_CASES_READ} cases read`}
                  onClick={() => setCasesRead(DEMO_CASES_READ)}
                >
                  {DEMO_CASES_READ}
                </button>
              </div>
              <TimeWarpBar
                threadId={activeThread}
                getToken={ensureToken}
                outcomes={activeCase === "d" && variant === "3B"}
                onStatus={setStatus}
              />
              {activeCase === "c" && (
                <div className="stage-variants" role="group" aria-label="Follow-up policy preset">
                  <span className="stage-preset-caption">Illustrative institutional policy preset</span>
                  {POLICY_PRESETS.map((p) => (
                    <button
                      key={p.id}
                      type="button"
                      className={"stage-sub-pill" + (policy === p.id ? " is-active" : "")}
                      aria-pressed={policy === p.id}
                      title={p.note}
                      disabled={Boolean(stats?.closed)}
                      onClick={() => void choosePolicy(p.id)}
                    >
                      {p.label}
                    </button>
                  ))}
                </div>
              )}
              <div className="stage-links" aria-label="Standalone app links">
                <a href={viewerUrlFor(CASE_BY_ID[activeCase], false)} target="_blank" rel="noreferrer">
                  PACS
                </a>
                <a
                  href={
                    activeThread
                      ? `${clinicianOrigin}/?thread_id=${part(activeThread)}`
                      : activeCase === "a"
                        ? `${clinicianOrigin}/`
                        : `${clinicianOrigin}/?accession=${part(CASE_BY_ID[activeCase].accession)}`
                  }
                  target="_blank"
                  rel="noreferrer"
                >
                  Clinician
                </a>
                {activeCase !== "a" && !stats?.patientEnrolled ? (
                  // No patient is enrolled on a clinical-only case, so the portal has no thread to open.
                  <span
                    className="pill disabled"
                    aria-disabled="true"
                    title="Patient portal stays idle until patient enrollment."
                  >
                    Patient
                  </span>
                ) : (
                  <a
                    href={patientUrlFor(
                      CASE_BY_ID[activeCase],
                      false,
                      activeThread && (activeCase !== "a" || patientEnrolled) ? activeThread : undefined,
                    )}
                    target="_blank"
                    rel="noreferrer"
                  >
                    Patient
                  </a>
                )}
              </div>
            </div>
          </div>
        </div>
        <div className="stage-actions">
          <button
            type="button"
            className="stage-btn"
            disabled={busy}
            title={`Reset ${CASE_BY_ID[activeCase].label}`}
            onClick={() => selectCase(activeCase, true)}
          >
            Reset
          </button>
          <button
            type="button"
            className={"stage-btn " + (chaosOffline || (demoMode === "replay" && !mixedMode) ? "stage-btn-chaos" : mixedMode ? "stage-btn-mixed" : "stage-btn-live")}
            data-testid={mixedMode && !chaosOffline ? "stage-mixed-mode-badge" : undefined}
            aria-label={!chaosOffline && !mixedMode && demoMode === "replay" ? "Replay AI" : undefined}
            title={mixedMode && !chaosOffline ? "Coordination service and radiologist agent report different AI modes" : undefined}
            disabled={busy}
            aria-pressed={chaosOffline}
            onClick={() => void toggleChaos()}
          >
            {chaosOffline ? (
              "Chaos Offline"
            ) : mixedMode ? (
              "Mixed / Replay"
            ) : demoMode === "replay" ? (
              // One replay indicator: the mode button itself carries the approved replay badge text.
              <span data-testid="stage-replay-badge">{REPLAY_BADGE}</span>
            ) : (
              "Live AI"
            )}
          </button>
        </div>
      </header>
      <div className={"stage-grid " + layout + (wireDisplay === "inline" ? " wire-inline" : "")}>
        <section
          className={paneClass("pacs", "stage-workstation")}
          aria-label="OpenPACS workstation"
          onPointerDown={() => setFocused("pacs")}
        >
          <div className="stage-pane-caption">
            <span className="stage-caption-title">
              <span className="stage-role-dot" aria-hidden="true" />
              <span className="stage-caption-label">OpenPACS</span>
              <span className="stage-caption-role">Radiologist</span>
            </span>
            {soloButton("pacs")}
          </div>
          <iframe
            ref={pacsFrameRef}
            key={`viewer-${reloadKey}`}
            title="OpenPACS Viewer"
            src={viewerSrc}
            className="stage-iframe"
            allow="microphone; clipboard-read; clipboard-write"
          />
        </section>
        <AgentWire
          threadId={activeThread}
          caseLabel={CASE_BY_ID[activeCase].label}
          token={token}
          tokenFor={tokenFor}
          mode={mode}
          casesRead={casesRead}
          exchanges={handled.size}
          display={wireDisplay}
          open={drawerOpen}
          canDock={wide && solo === null}
          onCollapse={() => {
            setDocked(false);
            setDrawerOpen(false);
          }}
          onDock={() => {
            setDocked(true);
            setDrawerOpen(false);
          }}
          policy={policy}
          onPolicy={stats?.closed ? undefined : (p) => void choosePolicy(p)}
          onStats={onWireStats}
          onStatus={setStatus}
          demoMode={demoMode}
        />
        <section
          className={paneClass("clinician", "stage-phone-col")}
          aria-label="Clinician phone"
          onPointerDown={() => setFocused("clinician")}
        >
          <div className="stage-pane-caption stage-phone-caption">
            <span className="stage-caption-title">
              <span className="stage-role-dot" aria-hidden="true" />
              <span className="stage-caption-label">Clinician</span>
            </span>
            {soloButton("clinician")}
          </div>
          <div className="stage-phone">
            <PhoneStatusBar tone="navy" className="stage-phone-status" />
            <iframe
              ref={clinicianFrameRef}
              key={`clinician-${reloadKey}`}
              title="Clinician Mobile EHR"
              src={clinicianSrc}
              className="stage-iframe"
            />
          </div>
        </section>
        <section
          className={paneClass("patient", "stage-phone-col")}
          aria-label="Patient phone"
          onPointerDown={() => setFocused("patient")}
        >
          <div className="stage-pane-caption stage-phone-caption">
            <span className="stage-caption-title">
              <span className="stage-role-dot" aria-hidden="true" />
              <span className="stage-caption-label">Patient</span>
            </span>
            {soloButton("patient")}
          </div>
          <div className="stage-phone">
            <PhoneStatusBar tone="teal" className="stage-phone-status" />
            {patientLive ? (
              <iframe
                ref={patientFrameRef}
                key={`patient-${reloadKey}`}
                title="Patient Care Portal"
                src={patientSrc}
                className="stage-iframe"
              />
            ) : (
              <div className="stage-patient-idle" data-testid="stage-patient-idle">
                <div className="stage-patient-idle-head">Patient Portal</div>
                <div className="stage-patient-idle-body">
                  <span className="stage-patient-idle-dot" aria-hidden="true" />
                  <p>Patient Portal Idle · Clinical team coordinating first</p>
                  {disclosureWaiting && (
                    <p className="stage-patient-idle-note" role="status">
                      Summary approved by the care team. No patient is enrolled on this case yet.
                    </p>
                  )}
                </div>
              </div>
            )}
          </div>
        </section>
      </div>
      {/* One slim footer for the whole stage: the notices sit left of the pane dock, so the panes keep their height. */}
      <footer className="stage-footer" data-testid="stage-footer">
        <div className="stage-footer-notice" role="region" aria-label="Regulatory and synthetic data notice">
          <span className="badge synthetic" data-testid="stage-synthetic-badge">
            {SYNTHETIC_BADGE}
          </span>
          <span className="stage-footer-text" data-testid="stage-regulatory-notice">
            {REGULATORY_NOTICE}
          </span>
        </div>
        <nav className="stage-dock" aria-label="Stage panes">
          {PANES.map((pane) => {
            const shown = effective[pane];
            const last = shown && visibleCount === 1;
            return (
              <button
                key={pane}
                type="button"
                className={"stage-dock-toggle" + (focused === pane ? " has-focus" : "")}
                data-testid={`stage-toggle-${pane}`}
                aria-pressed={shown}
                disabled={last}
                title={last ? "At least one pane stays visible" : `${shown ? "Hide" : "Show"} ${PANE_LABEL[pane]}`}
                onClick={() => togglePane(pane)}
              >
                <span className="stage-dock-state" aria-hidden="true" />
                {PANE_LABEL[pane]}
                <span className="stage-dock-focus" aria-hidden="true" />
              </button>
            );
          })}
          <button type="button" className="stage-dock-all" data-testid="stage-show-all" onClick={showAll}>
            Show All
          </button>
          {/* Clinical coordination between Radiology and the ordering team; never part of the patient pane. */}
          <button
            type="button"
            className={"stage-wire-pill" + (stats?.unread ? " has-unread" : "")}
            data-testid="stage-wire-pill"
            aria-pressed={feedShown}
            title={feedShown ? "Hide the coordination feed" : "Show the coordination feed"}
            onClick={toggleFeed}
          >
            <span className="stage-wire-pill-dot" aria-hidden="true" />
            Coordination Feed
            {stats?.unread ? <span className="stage-wire-pill-count">{stats.unread}</span> : null}
          </button>
          <span className="stage-dock-hint" aria-hidden="true">
            1 2 3 solo · 0 restore
          </span>
        </nav>
      </footer>
      {wizardOpen && <HarnessWizardModal onClose={closeWizard} />}
    </div>
  );
}
