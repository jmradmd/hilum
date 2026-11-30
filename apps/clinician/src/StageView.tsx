import { useCallback, useEffect, useRef, useState } from "react";
import { api, config, createHero, heroAccession, list, part, personas, reason, type Thread } from "./api";
import { PhoneStatusBar } from "./StatusBar";

function resolveOrigin(candidate: string | null | undefined, fallback: string) {
  if (!candidate) return fallback;
  const trimmed = candidate.trim();
  if (!/^https?:\/\/[^\s/]+/i.test(trimmed)) return fallback;
  return new URL(trimmed).origin;
}

function resolveViewerOrigin() {
  const fallback = `${location.protocol}//${location.hostname}:3000`;
  return resolveOrigin(new URLSearchParams(location.search).get("viewer"), fallback);
}

function resolvePatientOrigin() {
  const fallback = `${location.protocol}//${location.hostname}:3200`;
  return resolveOrigin(config.PUBLIC_PATIENT_BASE_URL, fallback);
}

const HERO_CASE_A_STUDY_UID = "2.25.106828933299230927860245623211830043018";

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
  const heroViewerUrl = `${viewerOrigin}/openpacs?StudyInstanceUIDs=${HERO_CASE_A_STUDY_UID}`;

  const [token, setToken] = useState("");
  const [chaosOffline, setChaosOffline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [viewerSrc, setViewerSrc] = useState(heroViewerUrl);
  const [clinicianSrc, setClinicianSrc] = useState(`${clinicianOrigin}/?embed=1`);
  const [patientSrc, setPatientSrc] = useState(`${patientOrigin}/?embed=1`);
  const [reloadKey, setReloadKey] = useState(0);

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
    else if (key === "0" || key === "Escape") setSolo(null);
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
  useEffect(() => {
    let watch: number | undefined;
    const sync = () => {
      const active = document.activeElement;
      if (!active) return;
      if (active === pacsFrameRef.current) setFocused("pacs");
      else if (active === clinicianFrameRef.current) setFocused("clinician");
      else if (active === patientFrameRef.current) setFocused("patient");
    };
    const onBlur = () => {
      window.setTimeout(sync, 0);
      window.clearInterval(watch);
      watch = window.setInterval(sync, 250);
    };
    const onFocus = () => window.clearInterval(watch);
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
  useEffect(() => {
    if (!pacsVisible) return;
    const timers = RESIZE_PULSE_MS.map((ms) =>
      window.setTimeout(() => {
        pacsFrameRef.current?.contentWindow?.postMessage({ type: "hilum:stage-resize" }, "*");
      }, ms),
    );
    return () => timers.forEach((t) => window.clearTimeout(t));
  }, [pacsVisible, solo, visible]);

  const ensureToken = useCallback(async () => {
    if (token) return token;
    const lead = personas[0];
    const login = await api<{ token: string }>("/v1/dev/login", "", {
      participant_id: lead.participant_id,
      role: lead.role,
      actor_type: "human",
      actor_display: lead.name,
      ...(lead.credential ? { actor_credential: lead.credential } : {}),
    });
    if (!login.token) throw new Error("Sign-in returned no session.");
    setToken(login.token);
    return login.token;
  }, [token]);

  useEffect(() => {
    const ctl = new AbortController();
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
          setStatus("Mode status unavailable: " + reason(e));
        }
      }
    })();
    return () => ctl.abort();
  }, []);

  async function toggleChaos() {
    if (busy) return;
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
      setStatus(next ? "Chaos offline enabled" : "Live AI restored");
    } catch (e) {
      setStatus(reason(e));
    } finally {
      setBusy(false);
    }
  }

  async function openCaseA() {
    if (busy) return;
    setBusy(true);
    setStatus("");
    try {
      const auth = await ensureToken();
      const existing = list<Thread>(
        await api("/v1/threads?accession=" + part(heroAccession), auth),
        "threads",
      ).find((t) => t.accession === heroAccession);
      const thread = existing ?? (await createHero(auth, personas[0]));
      setViewerSrc(heroViewerUrl);
      setClinicianSrc(`${clinicianOrigin}/?thread_id=${part(thread.thread_id)}&embed=1`);
      setPatientSrc(`${patientOrigin}/?embed=1`);
      setReloadKey((k) => k + 1);
      setStatus("Case A ready");
    } catch (e) {
      setViewerSrc(heroViewerUrl);
      setClinicianSrc(`${clinicianOrigin}/?accession=${part(heroAccession)}&embed=1`);
      setPatientSrc(`${patientOrigin}/?embed=1`);
      setReloadKey((k) => k + 1);
      setStatus(reason(e));
    } finally {
      setBusy(false);
    }
  }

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
          {status && (
            <span className="stage-status" role="status">
              {status}
            </span>
          )}
        </div>
        <div className="stage-controls">
          <button type="button" className="stage-btn" disabled={busy} onClick={() => void openCaseA()}>
            Open / Reset Case A
          </button>
          <button
            type="button"
            className={"stage-btn " + (chaosOffline ? "stage-btn-chaos" : "stage-btn-live")}
            disabled={busy}
            aria-pressed={chaosOffline}
            onClick={() => void toggleChaos()}
          >
            {chaosOffline ? "Chaos Offline" : "Live AI"}
          </button>
          <div className="stage-links" aria-label="Standalone app links">
            <a href={heroViewerUrl} target="_blank" rel="noreferrer">
              :3000
            </a>
            <a href={`${clinicianOrigin}/`} target="_blank" rel="noreferrer">
              :3100
            </a>
            <a href={`${patientOrigin}/`} target="_blank" rel="noreferrer">
              :3200
            </a>
          </div>
        </div>
      </header>
      <div className={"stage-grid " + layout}>
        <section
          className={paneClass("pacs", "stage-workstation")}
          aria-label="OpenPACS workstation"
          onPointerDown={() => setFocused("pacs")}
        >
          <div className="stage-pane-caption">
            <span className="stage-caption-label">
              OpenPACS Workstation <span className="stage-caption-port">· :3000</span>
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
        <section
          className={paneClass("clinician", "stage-phone-col")}
          aria-label="Clinician phone"
          onPointerDown={() => setFocused("clinician")}
        >
          <div className="stage-pane-caption stage-phone-caption">
            <span className="stage-caption-label">
              Clinician <span className="stage-caption-port">· :3100</span>
            </span>
            {soloButton("clinician")}
          </div>
          <div className="stage-phone">
            <PhoneStatusBar tone="teal" className="stage-phone-status" />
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
            <span className="stage-caption-label">
              Patient <span className="stage-caption-port">· :3200</span>
            </span>
            {soloButton("patient")}
          </div>
          <div className="stage-phone">
            <PhoneStatusBar tone="light" className="stage-phone-status" />
            <iframe
              ref={patientFrameRef}
              key={`patient-${reloadKey}`}
              title="Patient Care Portal"
              src={patientSrc}
              className="stage-iframe"
            />
          </div>
        </section>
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
        <span className="stage-dock-hint" aria-hidden="true">
          1 2 3 solo · 0 restore
        </span>
      </nav>
    </div>
  );
}
