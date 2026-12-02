import { useCallback, useState } from "react";
import {
  api,
  humanize,
  list,
  navigatorReadOffline,
  navigatorUnavailable,
  part,
  personas,
  reason,
  withEmbed,
  type Participant,
  type Persona,
  type Thread,
} from "./api";
import { readable } from "./evidence";
import { useFeed } from "./sync";

export const roleFamilies = [
  {
    id: "radiologist",
    name: "Radiologist",
    roles: ["radiologist"],
    scope:
      "Built-in study protocoling across subspecialties, voice hanging layouts, and preliminary report receipt.",
    options: [
      { label: "Abdominal", slug: "abdominal" },
      { label: "Chest", slug: "chest" },
      { label: "Neuro", slug: "neuro" },
      { label: "MSK", slug: "msk" },
      { label: "IR", slug: "ir" },
      { label: "Breast", slug: "breast" },
    ],
  },
  {
    id: "ordering_provider",
    name: "MD / DO (Ordering & Covering Physician)",
    roles: ["ordering_provider", "covering_provider"],
    scope: "Named physician accountable receipt, instruction approval, and EHR order signing.",
    options: [
      { label: "ED", slug: "ed" },
      { label: "Hospitalist", slug: "hospitalist" },
      { label: "Ortho", slug: "ortho" },
      { label: "Oncology", slug: "oncology" },
      { label: "PCP", slug: "pcp" },
    ],
  },
  {
    id: "np_pa",
    name: "NP / PA (Specialty Clinician)",
    roles: ["covering_provider", "np_pa"],
    scope: "Named NP or PA accountable receipt and clinical order co-management.",
    options: [
      { label: "ED", slug: "ed" },
      { label: "Ortho", slug: "ortho" },
      { label: "Hospitalist", slug: "hospitalist" },
      { label: "Oncology", slug: "oncology" },
      { label: "Primary Care", slug: "primary_care" },
    ],
  },
  {
    id: "technologist",
    name: "Radiology Technologist",
    roles: ["technologist"],
    scope:
      "Modality preparation, contrast and safety checklist, arrival, exam start, and completion. No accountable receipt.",
    options: [
      { label: "CT", slug: "ct" },
      { label: "US", slug: "us" },
      { label: "MRI", slug: "mri" },
      { label: "X-Ray/Fluoro", slug: "xray_fluoro" },
    ],
  },
  {
    id: "scheduler",
    name: "Scheduler",
    roles: ["care_navigator", "scheduler"],
    scope:
      "Coordinate outpatient and urgent imaging slots, book appointments, and record no-shows. No accountable receipt.",
    options: [{ label: "Diagnostic Scheduling", slug: "" }],
  },
  {
    id: "care_navigator",
    name: "Patient Care Coordinator / Navigator",
    roles: ["care_navigator"],
    scope:
      "Accept delegated handoffs, review clinician-only Patient Advocate barriers, and coordinate transport. No accountable receipt.",
    options: [{ label: "Care Navigation & Barrier Support", slug: "" }],
  },
  {
    id: "patient",
    name: "Patient / Patient Proxy",
    roles: ["patient", "patient_proxy"],
    scope:
      "Plain-English check-in without result disclosure, logistics help based on case state, and a deterministic 911 emergency card.",
    options: [
      { label: "Patient", slug: "" },
      { label: "Authorized Proxy", slug: "" },
    ],
  },
] as const;

type Family = (typeof roleFamilies)[number];
export type Selection = Partial<Record<Family["id"], string[]>>;
type LiveSub = string | { id: string; label?: string; name?: string };
type LiveRole =
  | string
  | {
      id?: string;
      role?: string;
      role_id?: string;
      family_id?: string;
      family?: string;
      sub_harnesses?: LiveSub[] | Record<string, unknown>;
    };
export type Harness = { family: Family; wireId: string; options: { label: string; value: string }[] };

const normalized = (name: string) => name.toLowerCase().replace(/[^a-z0-9]/g, "");

function extractLiveRows(payload: unknown): LiveRole[] {
  if (Array.isArray(payload)) return payload as LiveRole[];
  if (payload && typeof payload === "object") {
    const obj = payload as Record<string, unknown>;
    if (Array.isArray(obj.roles)) return obj.roles as LiveRole[];
    if (Array.isArray(obj.families)) return obj.families as LiveRole[];
    if (obj.families && typeof obj.families === "object") {
      return Object.entries(obj.families as Record<string, Record<string, unknown>>).map(([id, val]) => ({
        id,
        ...(val && typeof val === "object" ? val : {}),
      }));
    }
  }
  throw new Error("Unexpected response format.");
}

function harnesses(rows?: LiveRole[]): Harness[] {
  return roleFamilies.map((family) => {
    const ids: string[] = [family.id, family.name];
    if (family.id === "ordering_provider") ids.push("md_do");
    if (family.id === "np_pa") ids.push("covering_provider");
    if (family.id === "patient") ids.push("patient_proxy");
    const getId = (row: LiveRole) =>
      typeof row === "string"
        ? row
        : (row.family_id ?? row.id ?? row.role_id ?? row.role ?? row.family ?? "");
    const live = rows?.find((row) => ids.some((id) => normalized(id) === normalized(getId(row))));
    if (rows && !live) throw new Error("Role catalog is missing the " + family.name + " family.");
    const rawSubs = typeof live === "object" ? live.sub_harnesses : undefined;
    const subList: LiveSub[] | undefined = Array.isArray(rawSubs)
      ? rawSubs
      : rawSubs && typeof rawSubs === "object"
        ? Object.keys(rawSubs)
        : undefined;
    return {
      family,
      wireId: live ? getId(live) : family.id,
      options: family.options.map(({ label, slug }) => {
        const sub = subList?.find(
          (s) =>
            normalized(typeof s === "string" ? s : (s.label ?? s.name ?? s.id)) === normalized(label) ||
            (slug !== "" && normalized(typeof s === "string" ? s : s.id) === normalized(slug)),
        );
        const resolved = typeof sub === "string" ? sub : sub?.id;
        return { label, value: resolved ?? slug };
      }),
    };
  });
}

export async function loadArsenal(token: string, signal: AbortSignal) {
  let payload: unknown;
  try {
    payload = await api("/nav/v1/arsenal/roles", token, undefined, signal);
  } catch (e) {
    if (!navigatorReadOffline(e)) throw e;
    return { harnesses: harnesses(), offline: true };
  }
  return { harnesses: harnesses(extractLiveRows(payload)), offline: false };
}

type Agent = {
  agent_id: string;
  agent_card?: { name?: string };
  role: string;
  participant_id: string;
  kid: string;
};
function RegisteredAgents({ token }: { token: string }) {
  const load = useCallback(
    async (signal: AbortSignal) => {
      const result = await api<{ role_registry_hash?: string }>("/v1/directory/agents", token, undefined, signal);
      const agents = list<Agent>(result, "agents");
      if (agents.some((a) => !a.agent_id || !a.participant_id || !a.role || !a.kid))
        throw new Error("Agent registration is missing an identity or signing key.");
      return { agents, hash: result.role_registry_hash };
    },
    [token],
  );
  const { data, error } = useFeed(load, 7000);
  return (
    <section className="workspace-section">
      <h2>Registered agents</h2>
      {error ? (
        <p role="alert">Agent directory unavailable. {readable(error)}</p>
      ) : !data ? (
        <p role="status">Loading registered agents...</p>
      ) : (
        <>
          <p className="registry-pin" data-testid="role-registry-hash">
            Pinned role registry hash <code>{readable(data.hash || "Unavailable")}</code>
          </p>
          {data.agents.length === 0 && <p>No registered agents.</p>}
          <div className="cards">
            {data.agents.map((agent) => (
              <article className="panel" key={agent.agent_id} data-testid="agent-card">
                <header>
                  <h3>{readable(agent.agent_card?.name || agent.agent_id)}</h3>
                  <span className="metadata">{readable(agent.role.replaceAll("_", " "))}</span>
                </header>
                <dl className="agent-details">
                  <dt>Agent ID</dt>
                  <dd>{readable(agent.agent_id)}</dd>
                  <dt>Participant</dt>
                  <dd>{readable(agent.participant_id)}</dd>
                  <dt>Key fingerprint</dt>
                  <dd>
                    <code>{readable(agent.kid)}</code>
                  </dd>
                </dl>
                <div className="chip-row">
                  <span className="pill">Ed25519 / JCS</span>
                  <span className="pill">Human-only clinical sign-off</span>
                </div>
              </article>
            ))}
          </div>
        </>
      )}
    </section>
  );
}

function sandboxParticipants(selection: Selection, persona: Persona): Participant[] {
  const people = new Map<string, Participant>();
  const add = (role: string, participant_id: string) => {
    people.set(participant_id, { role, participant_id, actor_type: "human" });
  };
  add(persona.role, persona.participant_id);
  for (const family of roleFamilies) {
    const options = selection[family.id];
    if (!options) continue;
    if (family.id === "patient") {
      if (!options.length || options.includes("Patient")) add("patient", "demo-patient");
      if (options.includes("Authorized Proxy")) add("patient_proxy", "demo-patient-proxy");
    } else {
      const role = family.roles[0];
      const member =
        family.id === "scheduler"
          ? undefined
          : personas.find((p) => p.role === role && (family.id !== "np_pa" || p.credential === "NP"));
      add(role, member?.participant_id ?? "demo-" + family.id);
    }
  }
  return [...people.values()];
}

export async function launchSandbox(
  token: string,
  persona: Persona,
  catalog: Harness[],
  selection: Selection,
  category: Thread["category"],
) {
  const selected = catalog.filter(({ family }) => selection[family.id]);
  if (!selected.length) throw new Error("Select at least one role family.");
  const roles = selected.map(({ family, wireId }) =>
    family.id === "patient" && selection.patient?.includes("Authorized Proxy") && !selection.patient?.includes("Patient")
      ? "patient_proxy"
      : wireId,
  );
  const sub_harnesses: Record<string, string> = {};
  for (const { family, wireId, options } of selected) {
    const chosen = options.find((o) => selection[family.id]?.includes(o.label) && o.value !== "");
    if (chosen) sub_harnesses[wireId] = chosen.value;
  }
  let result: { thread_id: string };
  try {
    result = await api("/nav/v1/arsenal/spawn-sandbox", token, {
      roles,
      sub_harnesses,
      category,
      create_relay_thread: true,
    });
  } catch (e) {
    if (!navigatorUnavailable(e)) throw e;
    const id = crypto.randomUUID();
    result = await api("/v1/threads", token, {
      thread_id: id,
      accession: "SYN-ADHOC-" + id.slice(0, 8).toUpperCase(),
      scenario_id: "hero.dvt-pe",
      patient_ref: "Patient/syn-patient-casea",
      category,
      participants: sandboxParticipants(selection, persona),
    });
  }
  if (typeof result?.thread_id !== "string" || !result.thread_id) throw new Error("No case ID was returned.");
  return result.thread_id;
}

function Arsenal({
  catalog,
  offline,
  token,
  persona,
}: {
  catalog: Harness[];
  offline: boolean;
  token: string;
  persona: Persona;
}) {
  const [selection, setSelection] = useState<Selection>({});
  const [category, setCategory] = useState<Thread["category"]>(2);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [launched, setLaunched] = useState("");
  function toggle(id: Family["id"], option?: string) {
    setSelection((prev) => {
      const next = { ...prev },
        options = prev[id] ?? [];
      if (option) next[id] = options.includes(option) ? options.filter((s) => s !== option) : [option];
      else if (prev[id]) delete next[id];
      else next[id] = [];
      return next;
    });
  }
  async function launch() {
    if (busy) return;
    setBusy(true);
    setError("");
    setLaunched("");
    try {
      setLaunched(await launchSandbox(token, persona, catalog, selection, category));
    } catch (e) {
      setError(reason(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <>
      <section className="workspace-section">
        <h2>7-Family Healthcare Role Harness Arsenal</h2>
        {offline && (
          <p className="inset" role="status">
            Navigation service unavailable · showing the built-in role families.
          </p>
        )}
        <div className="cards" data-testid="role-arsenal-grid">
          {catalog.map(({ family }) => (
            <article className="panel" key={family.id} data-testid="role-family" data-family={family.id}>
              <header>
                <h3>{family.name}</h3>
                <span className="metadata">{family.roles.map((r) => humanize(r)).join(" / ")}</span>
              </header>
              <p>{family.scope}</p>
              <div className="chip-row">
                {family.options.map((o) => (
                  <span className="pill" key={o.label}>
                    {o.label}
                  </span>
                ))}
              </div>
            </article>
          ))}
        </div>
      </section>
      <section className="panel" data-testid="sandbox-launcher">
        <h2>Ad-hoc care thread</h2>
        <p>Choose the role families for this synthetic case. Add a specialty or modality as needed.</p>
        <fieldset className="launcher-controls" disabled={busy}>
          <legend className="metadata">Role and specialty selection</legend>
          {catalog.map(({ family, options }) => (
            <div key={family.id} className="family-choice">
              <label>
                <input
                  type="checkbox"
                  checked={Boolean(selection[family.id])}
                  onChange={() => toggle(family.id)}
                />{" "}
                {family.name}
              </label>
              {selection[family.id] && (
                <div className="chip-row" role="group" aria-label={family.name}>
                  {options.map(({ label }) => (
                    <button
                      key={label}
                      type="button"
                      className="choice-chip"
                      aria-pressed={selection[family.id]?.includes(label)}
                      onClick={() => toggle(family.id, label)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
              )}
            </div>
          ))}
          <label>
            Category{" "}
            <select value={category} onChange={(e) => setCategory(Number(e.target.value) as Thread["category"])}>
              {[1, 2, 3].map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </label>
        </fieldset>
        <button className="primary" disabled={busy || !Object.keys(selection).length} onClick={() => void launch()}>
          {busy ? "Launching..." : "Launch ad-hoc care thread"}
        </button>
        {error && <p role="alert">Launch not confirmed. {readable(error)}</p>}
        {launched && (
          <p className="complete" role="status">
            Care thread created.{" "}
            <a className="link" href={withEmbed("/?thread_id=" + part(launched))}>
              Open launched case
            </a>
          </p>
        )}
      </section>
    </>
  );
}

export function DirectoryView({ token, persona }: { token: string; persona: Persona }) {
  const load = useCallback((signal: AbortSignal) => loadArsenal(token, signal), [token]);
  const { data, error } = useFeed(load, 7000);
  return (
    <div className="workspace-stack">
      <RegisteredAgents token={token} />
      {error ? (
        <p className="error" role="alert">
          Role catalog unavailable. {readable(error)}
        </p>
      ) : data ? (
        <Arsenal catalog={data.harnesses} offline={data.offline} token={token} persona={persona} />
      ) : (
        <p role="status">Loading role catalog...</p>
      )}
    </div>
  );
}
