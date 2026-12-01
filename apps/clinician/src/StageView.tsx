import { useCallback, useEffect, useRef, useState } from "react";
import { REPLAY_BADGE } from "../../shared/clinical-strings";
import { AgentWire, type ReadingMode, type WireStats } from "./AgentWire";
import {
  api,
  config,
  createHero,
  heroAccession,
  isHero,
  list,
  messages,
  part,
  personas,
  providerPath,
  reason,
  RequestFailure,
  type Persona,
  type Thread,
} from "./api";
import { POLICY_PRESETS, type PolicyPreset } from "./OptionCards";
import { PhoneStatusBar } from "./StatusBar";
import { TimeWarpBar } from "./TimeWarpBar";
import { setScenarioVariant, type ScenarioVariant, type Side } from "./wire";

// At 1520px and wider the feed docks inline; narrower stages get a slide-over drawer so PACS keeps 660px+.
const WIRE_DOCK_QUERY = "(min-width: 1520px)";
const DEMO_CASES_READ = 40;
const VARIANTS: readonly { id: ScenarioVariant; label: string }[] = [
  { id: "3A", label: "3A: Known Outside Mets" },
  { id: "3B", label: "3B: New First-Time Cancer" },
];

function devLogin(persona: Pick<Persona, "participant_id" | "role" | "name" | "credential">) {
  return api<{ token: string }>("/v1/dev/login", "", {
    participant_id: persona.participant_id,
    role: persona.role,
    actor_type: "human",
    actor_display: persona.name,
    ...(persona.credential ? { actor_credential: persona.credential } : {}),
  }).then((login) => {
    if (!login.token) throw new Error(`${persona.name} sign-in returned no session.`);
    return login.token;
  });
}

const RADIOLOGIST = { participant_id: "demo-radiologist", role: "radiologist", name: "Dr. Marcus Chen", credential: "MD" } as const;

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

type CaseId = "a" | "b" | "c" | "d";

interface StageCaseSpec {
  id: CaseId;
  label: string;
  shortLabel: string;
  accession: string;
  studyUid: string;
  scenarioId: string;
  patientRef: string;
  category: 1 | 2 | 3;
  summary: string;
}

export function stageThreadParticipants(caseId: StageCaseSpec["id"], threadId: string) {
  return [
    { participant_id: "demo-radiologist", role: "radiologist", actor_type: "human" },
    { participant_id: "demo-provider", role: "ordering_provider", actor_type: "human" },
    ...["demo-covering-do", "demo-covering-pa", "demo-covering-np"].map((participant_id) => ({
      participant_id,
      role: "covering_provider",
      actor_type: "human",
    })),
    { participant_id: "demo-technologist", role: "technologist", actor_type: "human" },
    ...(caseId === "a"
      ? [{ participant_id: `demo-patient-${threadId.slice(0, 8)}`, role: "patient", actor_type: "human" }]
      : []),
    { participant_id: "radiologist-agent", role: "radiologist", actor_type: "agent" },
    { participant_id: "provider-agent", role: "ordering_provider", actor_type: "agent" },
    { participant_id: "technologist-agent", role: "technologist", actor_type: "agent" },
    { participant_id: "demo-navigator", role: "care_navigator", actor_type: "human" },
    { participant_id: "navigator-agent", role: "care_navigator", actor_type: "agent" },
  ];
}

const STAGE_CASES: readonly StageCaseSpec[] = [
  {
    id: "a",
    label: "Case A · Maribel",
    shortLabel: "Case A",
    accession: heroAccession,
    studyUid: "2.25.106828933299230927860245623211830043018",
    scenarioId: "hero.dvt-pe",
    patientRef: "Patient/syn-patient-casea",
    category: 2,
    summary: "Acute right popliteal vein DVT",
  },
  {
    id: "b",
    label: "Case B · Desmond",
    shortLabel: "Case B",
    accession: "SYN-ACC-B001",
    studyUid: "2.25.193699809292390621605462878773911168288",
    scenarioId: "critical.two-party",
    patientRef: "Patient/syn-patient-caseb",
    category: 1,
    summary: "Acute bilateral central pulmonary embolism; RV risk stratification advised",
  },
  {
    id: "c",
    label: "Case C · Corinne",
    shortLabel: "Case C",
    accession: "SYN-ACC-C001",
    studyUid: "2.25.32816404978747237876866242326013674973",
    scenarioId: "followup.incidental",
    patientRef: "Patient/syn-patient-casec",
    category: 3,
    summary: "Indeterminate right adrenal nodule requiring follow-up",
  },
  {
    id: "d",
    label: "Case D · Leonard",
    shortLabel: "Case D",
    accession: "SYN-ACC-D002",
    studyUid: "2.25.339812623941248221255554995207735409444",
    scenarioId: "followup.incidental",
    patientRef: "Patient/syn-patient-cased",
    category: 2,
    summary: "Arterial-phase hyperenhancing hepatic observation on multiphasic liver MRI",
  },
];

const CASE_BY_ID: Record<CaseId, StageCaseSpec> = {
  a: STAGE_CASES[0],
  b: STAGE_CASES[1],
  c: STAGE_CASES[2],
  d: STAGE_CASES[3],
};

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
  const viewerUrlFor = (spec: StageCaseSpec, embed = true, threadId?: string) =>
    `${viewerOrigin}/openpacs?StudyInstanceUIDs=${spec.studyUid}` +
    (threadId ? `&thread_id=${part(threadId)}` : "") +
    (embed ? `&embed=1&stage_origin=${encodeURIComponent(window.location.origin)}` : "");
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
  const [status, setStatusText] = useState({ text: "", error: false });
  const setStatus = (text: string, error = false) => setStatusText({ text, error });
  const [viewerSrc, setViewerSrc] = useState(() => viewerUrlFor(initialSpec));
  const [clinicianSrc, setClinicianSrc] = useState(() =>
    initialCase === "a"
      ? `${clinicianOrigin}/?embed=1`
      : `${clinicianOrigin}/?accession=${part(initialSpec.accession)}&embed=1`,
  );
  const [patientSrc, setPatientSrc] = useState(() => patientUrlFor(initialSpec, true));
  const [patientCase, setPatientCase] = useState<CaseId>(initialCase);
  const [activeThread, setActiveThread] = useState("");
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
  // Synchronous latches: two clicks in one frame both see the same render-state `busy`.
  const caseInFlight = useRef(false);
  const chaosInFlight = useRef(false);
  const [demoMode, setDemoMode] = useState(config.DEMO_MODE);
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
      if (e.metaKey || e.ctrlKey || e.shiftKey || isTyping(e.target)) return;
      const key = e.key === "Escape" ? "Escape" : (KEY_CODES[e.code] ?? (/^[0-3]$/.test(e.key) ? e.key : null));
      if (!key) return;
      e.preventDefault();
      applyKey(key);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [applyKey]);

  // Messages from embedded panes: focus emphasis and forwarded shortcut keys.
  useEffect(() => {
    const trusted = new Set([viewerOrigin, clinicianOrigin, patientOrigin]);
    const onMessage = (e: MessageEvent) => {
      if (!trusted.has(e.origin)) return;
      const data = e.data as { type?: unknown; pane?: unknown; key?: unknown } | null;
      if (!data || typeof data !== "object") return;
      if (data.type === "hilum:pane-focus" && isPane(data.pane)) setFocused(data.pane);
      else if (data.type === "hilum:stage-key" && typeof data.key === "string") applyKey(data.key);
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [applyKey, viewerOrigin, clinicianOrigin, patientOrigin]);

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
  // Clinical-only cases keep the patient portal idle until a patient is enrolled on the thread and a
  // person approves outreach or disclosure. An approved disclosure without a patient stays a note.
  const patientLive =
    (activeCase === "a" && patientCase === "a") || Boolean(stats?.patientEnrolled && stats.patientLive);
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
    setToken(session);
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

  // Case A binds the feed to the existing hero thread without creating anything on load.
  useEffect(() => {
    if (initialCase !== "a") return;
    const ctl = new AbortController();
    void (async () => {
      try {
        const session = await devLogin(personas[0]);
        if (ctl.signal.aborted) return;
        setToken((current) => current || session);
        const hero = list<Thread>(await api("/v1/threads?accession=" + part(heroAccession), session, undefined, ctl.signal), "threads")
          .filter((t) => isHero(t) && t.state !== "CLOSED" && t.state !== "EXPIRED")
          .sort((a, b) => (b.updated_at ?? "").localeCompare(a.updated_at ?? ""))[0];
        if (hero && !ctl.signal.aborted) setActiveThread((current) => current || hero.thread_id);
      } catch (e) {
        if (!ctl.signal.aborted) setStatus("Coordination feed unavailable: " + reason(e), true);
      }
    })();
    return () => ctl.abort();
  }, []);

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

  async function chooseVariant(next: ScenarioVariant) {
    if (!activeThread) {
      setStatus("Select Case D first.", true);
      return;
    }
    const seq = ++variantSeq.current;
    setVariantPending(true);
    try {
      let threadId = activeThread;
      if (activeCase === "d" && variant !== undefined && variant !== next) {
        const radAuth = await ensureRadToken();
        const newThreadId = crypto.randomUUID();
        const spec = CASE_BY_ID.d;
        await api<Thread>("/v1/threads", radAuth, {
          thread_id: newThreadId,
          accession: spec.accession,
          scenario_id: spec.scenarioId,
          patient_ref: spec.patientRef,
          category: spec.category,
          participants: stageThreadParticipants("d", newThreadId),
        });
        await postStageFinding(radAuth, newThreadId, spec);
        threadId = newThreadId;
        if (seq !== variantSeq.current) return;
        setActiveThread(newThreadId);
        setViewerSrc(viewerUrlFor(spec, true, newThreadId));
        setClinicianSrc(`${clinicianOrigin}/?thread_id=${part(newThreadId)}&embed=1`);
        setPatientSrc(patientUrlFor(spec, true, newThreadId));
        setPatientCase("d");
        setReloadKey((k) => k + 1);
      }
      const auth = await ensureToken();
      const note = await setScenarioVariant(auth, threadId, CASE_BY_ID[activeCase].accession, next, policy);
      if (seq !== variantSeq.current) return;
      setVariant(next);
      pacsFrameRef.current?.contentWindow?.postMessage({ type: "hilum:scenario-variant", variant: next }, viewerOrigin);
      setStatus(note);
    } catch (e) {
      if (seq === variantSeq.current) setStatus(reason(e), true);
    } finally {
      if (seq === variantSeq.current) setVariantPending(false);
    }
  }

  // Case C and Case D forward the institutional preset to the radiologist agent. On Case C an
  // approved order also re-runs scheduling under the new preset. Before approval that is a 409
  // APPROVAL_REQUIRED, which is expected; any other refusal (such as a closed thread) is shown.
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

  useEffect(() => {
    const ctl = new AbortController();
    void api<{ mode?: string; demo_mode?: string }>("/v1/demo/mode", "", undefined, ctl.signal).then(
      (res) => {
        if (!ctl.signal.aborted) setDemoMode(res.demo_mode ?? res.mode ?? config.DEMO_MODE);
      },
      () => undefined,
    );
    void (async () => {
      try {
        const res = await api<{ llm_chaos_offline?: boolean; offline?: boolean }>(
          "/v1/demo/chaos",
          "",
          undefined,
          ctl.signal,
        );
        if (!ctl.signal.aborted) {
          setChaosOffline(Boolean(res.llm_chaos_offline || res.offline));
        }
      } catch (e) {
        if (!ctl.signal.aborted) {
          setStatus("Mode status unavailable: " + reason(e), true);
        }
      }
    })();
    return () => ctl.abort();
  }, []);

  async function toggleChaos() {
    if (chaosInFlight.current || caseInFlight.current) return;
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
      setStatus(next ? "Chaos offline enabled" : demoMode === "replay" ? "Replay AI restored" : "Live AI restored");
    } catch (e) {
      setStatus(reason(e), true);
    } finally {
      chaosInFlight.current = false;
      setBusy(false);
    }
  }

  const ensureRadToken = () => tokenFor("rad");

  // The stage finding is idempotent per thread, so re-posting it to repair a thread is safe.
  const postStageFinding = (radAuth: string, threadId: string, spec: StageCaseSpec) =>
    api("/v1/human/actions", radAuth, {
      thread_id: threadId,
      action: "post",
      type: "finding",
      visibility: { scope: "clinical_only" },
      idempotency_key: `stage-finding:${threadId}`,
      body: {
        study_instance_uid: spec.studyUid,
        accession: spec.accession,
        category: spec.category,
        summary: spec.summary,
      },
    });

  async function selectCase(caseId: CaseId, forceReset = false) {
    if (caseInFlight.current || chaosInFlight.current) return;
    caseInFlight.current = true;
    const spec = CASE_BY_ID[caseId];
    // The presenter's Reading Study / Between Studies choice carries across case switches.
    // A new case or a reset thread starts without a scenario variant, and drops any pending one.
    if (caseId !== activeCase || forceReset) {
      variantSeq.current += 1;
      policySeq.current += 1;
      setVariantPending(false);
      setVariant(undefined);
    }
    setActiveCase(caseId);
    setBusy(true);
    setStatus("");
    try {
      const auth = await ensureToken();
      const threads = list<Thread>(
        await api("/v1/threads?accession=" + part(spec.accession), auth),
        "threads",
      )
        .filter(
          (t) =>
            t.accession === spec.accession &&
            t.patient_ref === spec.patientRef &&
            t.scenario_id === spec.scenarioId &&
            t.category === spec.category &&
            t.state !== "CLOSED" &&
            t.state !== "EXPIRED" &&
            (spec.id !== "a" || t.participants?.some((p) => p.role === "patient")),
        )
        // Newest first, the same rule the patient portal uses, so both phones bind to one thread.
        .sort((a, b) => (b.updated_at ?? "").localeCompare(a.updated_at ?? ""));
      let thread: Thread | undefined = forceReset ? undefined : threads[0];
      if (!thread) {
        if (spec.id === "a" && !forceReset) {
          thread = await createHero(auth, personas[0]);
        } else {
          const radAuth = await ensureRadToken();
          const threadId = crypto.randomUUID();
          thread = await api<Thread>("/v1/threads", radAuth, {
            thread_id: threadId,
            accession: spec.accession,
            scenario_id: spec.scenarioId,
            patient_ref: spec.patientRef,
            category: spec.category,
            participants: stageThreadParticipants(spec.id, threadId),
          });
          await postStageFinding(radAuth, thread.thread_id, spec);
        }
      } else if (spec.id !== "a") {
        // A reused clinical-only thread whose finding post never landed gets the same envelope again.
        const existing = await messages(thread.thread_id, auth, new AbortController().signal);
        if (!existing.some((m) => m.type === "finding")) {
          await postStageFinding(await ensureRadToken(), thread.thread_id, spec);
        }
      }
      setViewerSrc(viewerUrlFor(spec, true, thread.thread_id));
      setClinicianSrc(`${clinicianOrigin}/?thread_id=${part(thread.thread_id)}&embed=1`);
      setPatientSrc(patientUrlFor(spec, true, thread.thread_id));
      setPatientCase(spec.id);
      setActiveThread(thread.thread_id);
      setReloadKey((k) => k + 1);
      setStatus(`${spec.shortLabel} ready`);
    } catch (e) {
      setViewerSrc(viewerUrlFor(spec));
      setClinicianSrc(`${clinicianOrigin}/?accession=${part(spec.accession)}&embed=1`);
      setPatientSrc(patientUrlFor(spec, true));
      setPatientCase(spec.id);
      setActiveThread("");
      setReloadKey((k) => k + 1);
      setStatus(reason(e), true);
    } finally {
      caseInFlight.current = false;
      setBusy(false);
    }
  }

  // A ?case=b|c|d deep link binds the clinician pane to that case's thread, not an accession lookup.
  const initialSelect = useRef(false);
  useEffect(() => {
    if (initialSelect.current || initialCase === "a") return;
    initialSelect.current = true;
    void selectCase(initialCase);
    // Runs once on mount; selectCase reads the latest state when it is called.
  }, []);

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
    <div className="stage-shell" data-testid="stage-shell">
      <header className="stage-bar">
        <div className="stage-brand">
          <img src="/mark.svg" alt="" width={18} height={18} decoding="async" />
          <strong>OpenPACS + Hilum</strong>
          <span className="stage-tag">3-Pane Stage</span>
          {demoMode === "replay" && (
            <span className="badge replay" data-testid="stage-replay-badge">
              {REPLAY_BADGE}
            </span>
          )}
          {status.text && (
            <span
              className={"stage-status" + (status.error ? " is-error" : "")}
              role={status.error ? "alert" : "status"}
            >
              {status.text}
            </span>
          )}
        </div>
        <div className="stage-controls">
          <div className="stage-cases" role="group" aria-label="Stage case switcher" data-testid="stage-case-switcher">
            {STAGE_CASES.map((c) => (
              <button
                key={c.id}
                type="button"
                className={"stage-case-pill" + (activeCase === c.id ? " is-active" : "")}
                data-testid={`stage-case-${c.id}`}
                aria-pressed={activeCase === c.id}
                disabled={busy}
                onClick={() => void selectCase(c.id, false)}
              >
                {c.label}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="stage-btn"
            disabled={busy}
            title={`Reset ${CASE_BY_ID[activeCase].label}`}
            onClick={() => void selectCase(activeCase, true)}
          >
            Reset
          </button>
          <button
            type="button"
            className={"stage-btn " + (chaosOffline ? "stage-btn-chaos" : "stage-btn-live")}
            disabled={busy}
            aria-pressed={chaosOffline}
            onClick={() => void toggleChaos()}
          >
            {chaosOffline ? "Chaos Offline" : demoMode === "replay" ? "Replay AI" : "Live AI"}
          </button>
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
              <a href={patientUrlFor(CASE_BY_ID[activeCase], false, activeThread || undefined)} target="_blank" rel="noreferrer">
                Patient
              </a>
            )}
          </div>
        </div>
      </header>
      <div className="stage-subbar" data-testid="stage-subbar">
        <div className="stage-mode" role="group" aria-label="Reading mode">
          <button
            type="button"
            className={"stage-mode-pill" + (mode === "reading" ? " is-active" : "")}
            aria-pressed={mode === "reading"}
            onClick={() => setMode("reading")}
          >
            Reading Study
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
        <span className="stage-counter" data-testid="stage-counter" aria-live="polite">
          <strong>Cases read: {casesRead}</strong>
          <span>| {handled.size} background exchanges handled without phone interruption</span>
          {mode === "reading" && Boolean(stats?.held) && <span className="stage-counter-held">{stats?.held} waiting</span>}
        </span>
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
        <TimeWarpBar
          threadId={activeThread}
          getToken={ensureToken}
          outcomes={activeCase === "d" && variant === "3B"}
          onStatus={setStatus}
        />
        {activeCase === "d" && (
          <div className="stage-variants" role="group" aria-label="Case D scenario">
            {VARIANTS.map((v) => (
              <button
                key={v.id}
                type="button"
                className={"stage-sub-pill" + (variant === v.id ? " is-active" : "")}
                aria-pressed={variant === v.id}
                disabled={busy || variantPending}
                onClick={() => void chooseVariant(v.id)}
              >
                {v.label}
              </button>
            ))}
          </div>
        )}
        {activeCase === "c" && (
          <div className="stage-variants" role="group" aria-label="Illustrative institutional policy preset">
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
      </div>
      <div className={"stage-grid " + layout + (wireDisplay === "inline" ? " wire-inline" : "")}>
        <section
          className={paneClass("pacs", "stage-workstation")}
          aria-label="OpenPACS workstation"
          onPointerDown={() => setFocused("pacs")}
        >
          <div className="stage-pane-caption">
            <span className="stage-caption-label">OpenPACS Workstation</span>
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
            <span className="stage-caption-label">Clinician</span>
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
            <span className="stage-caption-label">Patient</span>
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
                  <p>Patient Portal Idle -- Clinical team coordinating first</p>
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
      {wireDisplay === "drawer" && !drawerOpen && (
        <button
          type="button"
          className={"stage-wire-pill" + (stats?.unread ? " has-unread" : "")}
          data-testid="stage-wire-pill"
          onClick={() => setDrawerOpen(true)}
        >
          <span className="stage-wire-pill-dot" aria-hidden="true" />
          {stats?.unread ? `${stats.unread} new · Coordination feed` : "Coordination feed"}
        </button>
      )}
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
        <span className="stage-dock-hint" aria-hidden="true">
          1 2 3 solo · 0 restore
        </span>
      </nav>
    </div>
  );
}
