import { useCallback, useEffect, useState } from "react";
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

  return (
    <div className="stage-shell" data-testid="stage-shell">
      <header className="stage-bar">
        <div className="stage-brand">
          <img src="/mark.svg" alt="" width={18} height={18} />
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
      <div className="stage-grid">
        <section className="stage-workstation" aria-label="OpenPACS workstation">
          <div className="stage-pane-caption">
            <span>OpenPACS Workstation</span>
            <span>:3000</span>
          </div>
          <iframe
            key={`viewer-${reloadKey}`}
            title="OpenPACS Viewer"
            src={viewerSrc}
            className="stage-iframe"
            allow="microphone; clipboard-read; clipboard-write"
          />
        </section>
        <section className="stage-phone-col" aria-label="Clinician phone">
          <div className="stage-phone">
            <PhoneStatusBar tone="teal" className="stage-phone-status" />
            <iframe
              key={`clinician-${reloadKey}`}
              title="Clinician Mobile EHR"
              src={clinicianSrc}
              className="stage-iframe"
            />
          </div>
        </section>
        <section className="stage-phone-col" aria-label="Patient phone">
          <div className="stage-phone">
            <PhoneStatusBar tone="light" className="stage-phone-status" />
            <iframe
              key={`patient-${reloadKey}`}
              title="Patient Care Portal"
              src={patientSrc}
              className="stage-iframe"
            />
          </div>
        </section>
      </div>
    </div>
  );
}
