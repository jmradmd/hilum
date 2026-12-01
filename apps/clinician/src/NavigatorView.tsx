import { useCallback, useEffect, useState } from "react";
import {
  acceptHandoff,
  ageSexOf,
  api,
  displayPatientName,
  humanize,
  list,
  messages,
  milestoneActions,
  navigatorReadOffline,
  part,
  postMilestone,
  reason,
  withEmbed,
  type ChartPatient,
  type Milestone,
  type Persona,
  type Thread,
} from "./api";
import { readable } from "./evidence";
import { useFeed } from "./sync";

type CheckEntry = string | { id?: string; label?: string; text?: string; checked?: boolean; done?: boolean };
type RawChecklist = CheckEntry[] | Record<string, string | number | boolean>;
type QueueItem = Partial<Pick<Thread, "accession" | "category" | "patient_ref" | "state">> & {
  thread_id: string;
  status?: string;
  handoff_accepted?: boolean;
  barriers?: (string | { kind?: string; label?: string; text?: string })[];
  checklist?: RawChecklist;
  possible_red_flag?: boolean;
  summary?: string;
};

const defaultPrep = [
  { id: "contrast_allergy", label: "Contrast allergy history check", checked: false },
  { id: "renal_function", label: "Renal function / eGFR check", checked: false },
  { id: "iv_access", label: "IV access readiness", checked: false },
  { id: "transport_arrival", label: "Transport & arrival slot", checked: false },
];

export function normalizeChecklist(raw?: RawChecklist, details?: Record<string, string | number | boolean>) {
  if (Array.isArray(raw) && raw.length > 0) {
    return raw.map((entry, idx) =>
      typeof entry === "string"
        ? { id: "item-" + idx, label: readable(entry), checked: false }
        : {
            id: entry.id ?? "item-" + idx,
            label: readable(entry.label ?? entry.text ?? entry.id ?? "Preparation item"),
            checked: Boolean(entry.checked ?? entry.done),
          },
    );
  }
  const dict = raw && !Array.isArray(raw) && Object.keys(raw).length > 0 ? raw : details;
  if (dict && Object.keys(dict).length > 0) {
    return Object.entries(dict).map(([key, val]) => ({
      id: key,
      label: readable(
        typeof val === "string" ? `${key.replaceAll("_", " ")}: ${val}` : key.replaceAll("_", " "),
      ),
      checked: val === true,
    }));
  }
  return defaultPrep;
}

function formatBarrier(b: string | { kind?: string; label?: string; text?: string }) {
  if (typeof b === "string") return readable(b.replaceAll("_", " "));
  return readable([b.kind?.replaceAll("_", " ") ?? b.label, b.text].filter(Boolean).join(": "));
}

export async function loadQueue(token: string, signal: AbortSignal) {
  const [queue, inbox] = await Promise.allSettled([
    api<unknown>("/nav/v1/queue", token, undefined, signal),
    api<unknown>("/v1/threads", token, undefined, signal),
  ]);
  if (queue.status === "rejected" && !navigatorReadOffline(queue.reason)) throw queue.reason;
  const threads = inbox.status === "fulfilled" ? list<Thread>(inbox.value, "threads") : [];
  if (queue.status === "rejected") {
    if (inbox.status === "rejected") {
      throw new Error("Navigation service unavailable. Inbox unavailable: " + reason(inbox.reason));
    }
    return { offline: true, warning: "", cases: threads.filter((t) => t.state !== "CLOSED") };
  }
  const byId = new Map(threads.map((t) => [t.thread_id, t]));
  const queued = list<QueueItem>(queue.value, "items", "queue").map((item) => {
    if (!item.thread_id) throw new Error("Navigation case is missing its thread ID.");
    return { ...byId.get(item.thread_id), ...item };
  });
  return {
    offline: false,
    cases: queued,
    warning: inbox.status === "rejected" ? "Inbox details unavailable: " + reason(inbox.reason) : "",
  };
}

// Patient demographics come from the provider inbox; navigation keeps working without them.
async function loadPatients(token: string, signal: AbortSignal) {
  const rows = list<{ thread_id: string; patient?: ChartPatient }>(
    await api<unknown>("/pr/v1/inbox", token, undefined, signal),
    "threads",
  );
  return new Map(rows.filter((r) => r.patient).map((r) => [r.thread_id, r.patient!]));
}

function CaseCard({
  item,
  patient,
  token,
  offline,
  operatorAllowed,
  refresh,
}: {
  item: QueueItem;
  patient?: ChartPatient;
  token: string;
  offline: boolean;
  operatorAllowed: boolean;
  refresh: () => void;
}) {
  const id = item.thread_id;
  const load = useCallback((signal: AbortSignal) => messages(id, token, signal), [id, token]);
  const history = useFeed(load, 7000);
  const events = history.data ?? [];
  const proposals = events.filter((m) => m.type === "proposal");
  const latestDetails = proposals
    .map((m) => (m.body.details && typeof m.body.details === "object" ? m.body.details : undefined))
    .filter(Boolean)
    .at(-1);
  const handoff = events
    .filter((m) => m.type === "handoff" && ["care_navigator", "technologist"].includes(m.body.to_role ?? ""))
    .at(-1);
  const milestone = events
    .filter((m) => m.type === "status" && Object.hasOwn(milestoneActions, m.body.code ?? ""))
    .at(-1);
  const status = item.status ?? milestone?.body.code ?? item.state;
  const barriers = [
    ...new Set([
      ...(item.barriers ?? []).map(formatBarrier),
      ...proposals.flatMap((m) => (m.body.barriers ?? []).map(formatBarrier)),
    ]),
  ].filter(Boolean);
  const summary = item.summary ?? handoff?.body.summary;
  const raised = item.possible_red_flag === true || events.some((m) => m.body.possible_red_flag === true);
  const [seenFlag, setSeenFlag] = useState(false);
  useEffect(() => {
    if (raised) setSeenFlag(true);
  }, [raised]);
  const [checked, setChecked] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [notice, setNotice] = useState("");
  const [acceptedFor, setAcceptedFor] = useState<string>();
  const handoffId = handoff?.message_id ?? id;
  const accepted =
    (item.handoff_accepted ?? (handoff?.body.status === "accepted" || item.status === "handoff_accepted")) ||
    acceptedFor === handoffId;
  const checklist = normalizeChecklist(item.checklist, latestDetails);
  const ageSex = ageSexOf(patient);

  async function record(code: Milestone | "handoff") {
    if (busy || offline || !operatorAllowed) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (code === "handoff") {
        await acceptHandoff(token, id);
        setAcceptedFor(handoffId);
      } else {
        const result = await postMilestone(token, id, code);
        const emitted = result.scan_complete_emitted === true || Boolean(result.notice);
        setNotice(
          code === "exam_completed" && emitted
            ? "Scan complete notice sent (555-0100)"
            : "Recorded: " + humanize(code),
        );
      }
    } catch (e) {
      setError(reason(e));
    } finally {
      setBusy(false);
      refresh();
      history.refresh();
    }
  }
  return (
    <article className="panel" data-testid="navigator-case-card">
      <header className="spread">
        <div>
          <h2>
            {displayPatientName(patient, item.patient_ref)}
            {ageSex && <small> · {ageSex}</small>}
          </h2>
          {item.accession && <p className="metadata">{readable(item.accession)}</p>}
        </div>
        <a className="link" href={withEmbed("/?thread_id=" + part(id))}>
          View case
        </a>
      </header>
      <div className="chip-row">
        {item.category && <span className={"category cat" + item.category}>Category {item.category}</span>}
        <span className="pill" data-testid="nav-milestone">
          {status ? readable(humanize(status, true)) : "No milestone recorded"}
        </span>
        {(raised || seenFlag) && (
          <strong className="category critical" role="alert" data-testid="nav-red-flag">
            Urgent symptom flag raised · clinician review required
          </strong>
        )}
      </div>
      {summary && <p>{readable(summary)}</p>}
      <div className="cards">
        <section className="inset" data-testid="nav-barriers">
          <h3>Care barriers</h3>
          <p className="metadata">Clinician-only proposals</p>
          {barriers.length ? (
            <ul>
              {barriers.map((b) => (
                <li key={b}>{b}</li>
              ))}
            </ul>
          ) : (
            <p>{history.data && !history.error ? "No barriers reported." : "No barrier details available yet."}</p>
          )}
        </section>
        <fieldset className="prep-list" data-testid="nav-checklist">
          <legend>CT-Prep &amp; Arrival Checklist</legend>
          {checklist.map((entry) => (
            <label key={entry.id}>
              <input
                type="checkbox"
                checked={checked[entry.id] ?? entry.checked}
                onChange={(e) => setChecked({ ...checked, [entry.id]: e.target.checked })}
              />
              {entry.label}
            </label>
          ))}
          <small className="muted">Checkmarks are local to this view.</small>
        </fieldset>
      </div>
      {history.error && <p role="status">Thread updates unavailable. {readable(history.error)}</p>}
      <div className="chip-row" role="group" aria-label="Handoff and exam milestones">
        {accepted ? (
          <strong className="success">Handoff accepted</strong>
        ) : (
          <button
            className="primary"
            data-testid="nav-handoff-accept"
            disabled={busy || offline || !operatorAllowed}
            onClick={() => void record("handoff")}
          >
            Accept handoff
          </button>
        )}
        {(Object.keys(milestoneActions) as Milestone[]).map((code) => (
          <button
            key={code}
            data-testid={"nav-status-" + code}
            disabled={busy || offline || !operatorAllowed}
            onClick={() => void record(code)}
          >
            {milestoneActions[code]}
          </button>
        ))}
      </div>
      {notice && (
        <p className="success" role="status">
          {notice}
        </p>
      )}
      {error && <p role="alert">Action not confirmed. {readable(error)}</p>}
    </article>
  );
}

export function NavigatorView({
  token,
  persona,
  onSwitchPersona,
}: {
  token: string;
  persona?: Persona;
  onSwitchPersona?: (participantId: string) => void;
}) {
  const operatorAllowed = !persona || ["care_navigator", "technologist"].includes(persona.role);
  const load = useCallback((signal: AbortSignal) => loadQueue(token, signal), [token]);
  const { data, error, refresh } = useFeed(load, 7000);
  const loadNames = useCallback((signal: AbortSignal) => loadPatients(token, signal), [token]);
  const patients = useFeed(loadNames, 30000).data;
  return (
    <div className="workspace-stack">
      <section className="inset" aria-label="Scope and safety" data-testid="scope-banner">
        <h2>Scope &amp; Safety</h2>
        <p>
          Care Navigators and Radiology Technologists coordinate scheduling, patient barriers and exam
          milestones. They never close a Category 1 or Category 2
          clinician accountability gate. Accountable receipt requires a named ordering or covering MD, DO, PA
          or NP.
        </p>
        {!operatorAllowed && onSwitchPersona && (
          <div className="chip-row">
            <span className="muted">Switch active persona to execute navigation or exam milestones:</span>
            <button type="button" onClick={() => onSwitchPersona("demo-navigator")}>
              Switch to Taylor Brooks · care navigator
            </button>
            <button type="button" onClick={() => onSwitchPersona("demo-technologist")}>
              Switch to Morgan Diaz · technologist
            </button>
          </div>
        )}
      </section>
      {error ? (
        <p className="error" role="alert">
          Queue unavailable. {readable(error)}
        </p>
      ) : !data ? (
        <p role="status">Loading navigation cases...</p>
      ) : (
        <>
          {data.offline && (
            <p className="inset" role="status">
              Navigation service unavailable · showing active clinical cases from the inbox.
            </p>
          )}
          {data.warning && <p role="status">{readable(data.warning)}</p>}
          {!data.cases.length && <p className="panel">No cases awaiting navigation.</p>}
          {data.cases.map((item) => (
            <CaseCard
              key={item.thread_id}
              item={item}
              patient={patients?.get(item.thread_id)}
              token={token}
              offline={data.offline}
              operatorAllowed={operatorAllowed}
              refresh={refresh}
            />
          ))}
        </>
      )}
    </div>
  );
}
