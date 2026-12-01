import { useEffect, useRef, useState } from "react";
import { reason, RequestFailure } from "./api";
import { timeWarp, warpHistory, type OutcomeHint, type WarpMilestone } from "./wire";

const MILESTONES: readonly { id: WarpMilestone; label: string }[] = [
  { id: "+10m", label: "+10m" },
  { id: "+5m_snooze", label: "+5m snooze" },
  { id: "+3h", label: "+3h" },
  { id: "+6h", label: "+6h" },
  { id: "+24h", label: "+24h" },
  { id: "+48h", label: "+48h" },
];

// Scenario 3B referrer responses. Each advances simulated time and tells the agents which outcome to play.
export const REFERRER_OUTCOMES: readonly { id: OutcomeHint; label: string; milestone: WarpMilestone }[] = [
  { id: "aware_no_call", label: "3h: Aware, No Call Needed", milestone: "+3h" },
  { id: "available_now", label: "Available Now (555-0198)", milestone: "+3h" },
  { id: "callback_window", label: "Callback 1-3 PM", milestone: "+3h" },
];

export function TimeWarpBar({
  threadId,
  getToken,
  outcomes,
  onStatus,
}: {
  threadId: string;
  getToken: () => Promise<string>;
  outcomes?: boolean;
  onStatus: (text: string, error?: boolean) => void;
}) {
  const [elapsed, setElapsed] = useState("");
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<OutcomeHint>();
  const [available, setAvailable] = useState(true);
  const activeThread = useRef(threadId);
  activeThread.current = threadId;

  useEffect(() => {
    setAvailable(true);
    setElapsed("");
    setOutcome(undefined);
    if (!threadId) return;
    const ctl = new AbortController();
    void (async () => {
      try {
        const res = await warpHistory(await getToken(), threadId, ctl.signal);
        const last = res.milestones?.at(-1);
        if (!ctl.signal.aborted && last) setElapsed(last.simulated_elapsed_label);
      } catch (e) {
        if (!ctl.signal.aborted && ((e instanceof RequestFailure && e.status === 404) || /\b404\b/.test(reason(e)))) {
          setAvailable(false);
        } else if (!ctl.signal.aborted) {
          setElapsed("");
        }
      }
    })();
    return () => ctl.abort();
    // getToken is stable per stage session; history reloads only for a new thread.
  }, [threadId]);

  if (!available) return null;

  async function warp(milestone: WarpMilestone, hint?: OutcomeHint) {
    const startedThread = threadId;
    if (busy || !startedThread) return;
    setBusy(true);
    try {
      const res = await timeWarp(await getToken(), startedThread, milestone, hint);
      if (activeThread.current !== startedThread) return;
      setElapsed(res.simulated_elapsed_label);
      if (hint) setOutcome(hint);
      onStatus(`Simulated ${res.simulated_elapsed_label}`);
    } catch (e) {
      if (activeThread.current === startedThread) onStatus("Time warp unavailable: " + reason(e), true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="time-warp" role="group" aria-label="Simulated time" data-testid="time-warp-bar">
      <span className="time-warp-label">Time</span>
      {MILESTONES.map((m) => (
        <button
          key={m.id}
          type="button"
          className="wire-pill"
          disabled={busy || !threadId}
          onClick={() => void warp(m.id)}
        >
          {m.label}
        </button>
      ))}
      <span className={"time-warp-badge" + (elapsed ? " is-warped" : "")} data-testid="simulated-elapsed" aria-live="polite">
        {elapsed || "Real time"}
      </span>
      {outcomes && (
        <span className="time-warp-outcomes" role="group" aria-label="Referrer response">
          {REFERRER_OUTCOMES.map((o) => (
            <button
              key={o.id}
              type="button"
              className={"wire-pill" + (outcome === o.id ? " is-active" : "")}
              aria-pressed={outcome === o.id}
              disabled={busy || !threadId}
              onClick={() => void warp(o.milestone, o.id)}
            >
              {o.label}
            </button>
          ))}
        </span>
      )}
    </div>
  );
}
