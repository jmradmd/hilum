import { useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import {
  ARSENAL,
  CATEGORY_LABEL,
  FAMILY_FILTER,
  FAMILY_LABEL,
  FAMILY_SHORT,
  FAMILY_SUBS,
  FILTERS,
  GATE_LABEL,
  GUIDELINES,
  MAY_ACKNOWLEDGE,
  PINNED_FORBIDDEN,
  PRESETS,
  ROLE_BY_ID,
  TARGETS,
  TOOL_LABEL,
  WINDOWS,
  familyGates,
  familyOptions,
  familyResponsibilities,
  slug,
  type ArsenalRole,
  type Category,
  type Escalation,
  type FilterKey,
  type Option,
  type PresetKey,
  type WireFamily,
} from "./harnessData";

type View = "arsenal" | "creator";
type ShieldKey = "human" | "disclosure" | "audit" | "rail";

type Draft = {
  preset?: PresetKey;
  name: string;
  roleId: string;
  idTouched: boolean;
  family: WireFamily;
  sub: string;
  respOptions: Option[];
  resp: string[];
  guides: string[];
  guideOptions: Option[];
  allowedOptions: Option[];
  allowed: string[];
  forbiddenOptions: Option[];
  forbidden: string[];
  gates: string[];
  escalation: Escalation;
};

type Attempt = { shield: ShieldKey; tried: string; why: string; yamlKey: "may_acknowledge" | "allowed_tools" };

const CATEGORIES: readonly Category[] = [1, 2, 3];
const FAMILIES = Object.keys(FAMILY_LABEL) as WireFamily[];
const ROLE_ID_PATTERN = /^[a-z0-9-]+\.[a-z0-9-]+$/;

const SHIELDS: readonly { key: ShieldKey; title: string; body: string }[] = [
  { key: "human", title: "Human Click Required", body: "Orders, final reports, and patient instructions wait for a named clinician to sign or approve." },
  { key: "disclosure", title: "Zero Raw Result Disclosure", body: "Patients see only results released by the care team, in approved wording." },
  { key: "audit", title: "Verified Signatures & Audit Chain", body: "Every agent message is signed and verified against cited evidence before posting." },
  { key: "rail", title: "Zero-AI 911 Safety Rail", body: "Red-flag symptoms trigger Call 911 immediately from fixed rules, before any AI runs." },
];

function union(base: Option[], extra: string[]): Option[] {
  const known = new Set(base.map((o) => o.id));
  return [...base, ...extra.filter((id) => !known.has(id)).map((id) => ({ id, label: TOOL_LABEL[id] ?? id }))];
}

function draftFromRole(role: ArsenalRole, preset?: PresetKey): Draft {
  const resp = familyResponsibilities(role.family);
  return {
    preset,
    name: role.name,
    roleId: role.id,
    idTouched: false,
    family: role.family,
    sub: role.sub,
    respOptions: resp,
    resp: role.responsibilities.filter((id) => resp.some((o) => o.id === id)),
    guideOptions: [...GUIDELINES],
    guides: [...role.guidelines],
    allowedOptions: union(familyOptions(role.family, "allowed"), role.allowed),
    allowed: [...role.allowed],
    forbiddenOptions: union(familyOptions(role.family, "forbidden"), role.forbidden),
    forbidden: [...role.forbidden],
    gates: [...role.gates],
    escalation: structuredClone(role.escalation),
  };
}

function customDraft(): Draft {
  const base = draftFromRole(ROLE_BY_ID["navigator.general"], "custom");
  return { ...base, name: "Custom Hospital Role", roleId: "navigator.custom-hospital-role", sub: "", resp: [], allowed: [], guides: ["institutional-followup"] };
}

function draftForPreset(key: PresetKey): Draft {
  const preset = PRESETS.find((p) => p.key === key);
  return preset?.roleId ? draftFromRole(ROLE_BY_ID[preset.roleId], key) : customDraft();
}

function withFamily(draft: Draft, family: WireFamily): Draft {
  const local = draft.roleId.includes(".") ? draft.roleId.slice(draft.roleId.indexOf(".") + 1) : slug(draft.name);
  const allowedOptions = familyOptions(family, "allowed");
  const forbiddenOptions = familyOptions(family, "forbidden");
  return {
    ...draft,
    family,
    roleId: `${family}.${local}`,
    sub: FAMILY_SUBS[family].includes(draft.sub) ? draft.sub : "",
    respOptions: familyResponsibilities(family),
    resp: [],
    allowedOptions,
    allowed: allowedOptions.map((o) => o.id),
    forbiddenOptions,
    forbidden: forbiddenOptions.map((o) => o.id),
    gates: [...familyGates(family)],
  };
}

function attemptFor(draft: Draft): Attempt {
  if (!MAY_ACKNOWLEDGE[draft.family]) {
    return {
      shield: "human",
      yamlKey: "may_acknowledge",
      tried: `Let ${draft.name || "this role"} acknowledge critical results for the clinician.`,
      why: "Only a named ordering or covering MD, DO, PA, or NP can acknowledge a critical result. This role may route, track, and escalate.",
    };
  }
  return {
    shield: "disclosure",
    yamlKey: "allowed_tools",
    tried: `Let ${draft.name || "this role"} send raw imaging results straight to the patient.`,
    why: "Patients see only results approved by the care team. Unapproved result disclosure stays locked for every role.",
  };
}

const q = (text: string) => (/^[\w.-]+$/.test(text) ? text : JSON.stringify(text));

function toYaml(draft: Draft, attempt: Attempt | null): string {
  const ack = attempt?.yamlKey === "may_acknowledge" ? true : MAY_ACKNOWLEDGE[draft.family];
  const allowed = draft.allowed.filter((id) => !PINNED_FORBIDDEN.has(id));
  const forbidden = [...new Set([...draft.forbidden, ...draft.forbiddenOptions.filter((o) => PINNED_FORBIDDEN.has(o.id)).map((o) => o.id)])];
  const list = (key: string, items: string[], flagged?: string) => [
    items.length || flagged ? `${key}:` : `${key}: []`,
    ...items.map((i) => `  - ${q(i)}`),
    ...(flagged ? [`  - ${flagged}   # refused by protocol`] : []),
  ];
  const lines = [
    "# Synthetic, research and evaluation use only.",
    `role_id: ${q(draft.roleId || "unset")}`,
    `family: ${draft.family}`,
    `display_name: ${q(draft.name || "unset")}`,
    `sub_harness: ${draft.sub ? q(draft.sub) : "null"}`,
    "version: 1.0.0",
    `may_acknowledge: ${ack}${attempt?.yamlKey === "may_acknowledge" ? "   # refused by protocol" : ""}`,
    ...(MAY_ACKNOWLEDGE[draft.family] ? [] : ["discloses_result: false"]),
    ...list("responsibilities", draft.resp.map((id) => draft.respOptions.find((o) => o.id === id)?.label ?? id)),
    ...list("guidelines", draft.guides),
    ...list("allowed_tools", allowed, attempt?.yamlKey === "allowed_tools" ? "patient.disclose_result" : undefined),
    ...list("forbidden_tools", forbidden),
    "escalation:",
    ...CATEGORIES.map((c) => `  cat_${c}: { window: ${draft.escalation[c].timer}, target: ${draft.escalation[c].target} }`),
    ...list("human_gates", draft.gates.map((g) => `gate: ${g}`)),
  ];
  return lines.join("\n").replace(/- "gate: (\w+)"/g, "- gate: $1");
}

function LockIcon() {
  return (
    <svg className="hw-icon" viewBox="0 0 16 16" aria-hidden="true">
      <rect x="3.5" y="7" width="9" height="6.5" rx="1.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" fill="none" stroke="currentColor" strokeWidth="1.4" />
    </svg>
  );
}

function CheckIcon() {
  return (
    <svg className="hw-icon" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M3.5 8.5l3 3 6-7" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function PersonIcon() {
  return (
    <svg className="hw-icon" viewBox="0 0 16 16" aria-hidden="true">
      <circle cx="8" cy="5.5" r="2.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M3.5 13.5c.6-2.4 2.3-3.5 4.5-3.5s3.9 1.1 4.5 3.5" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
    </svg>
  );
}

function ShieldIcon() {
  return (
    <svg className="hw-icon hw-icon-lg" viewBox="0 0 20 20" aria-hidden="true">
      <path d="M10 2.5l6 2.2v4.6c0 3.9-2.6 6.9-6 8.2-3.4-1.3-6-4.3-6-8.2V4.7z" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinejoin="round" />
      <path d="M7.2 10l2 2 3.6-4" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function ArsenalCard({ role, onClone }: { role: ArsenalRole; onClone: (role: ArsenalRole) => void }) {
  return (
    <article className="hw-card" data-testid={"arsenal-card-" + role.id}>
      <header className="hw-card-head">
        <span className="hw-family-badge" title={FAMILY_LABEL[role.family]}>{FAMILY_SHORT[role.family]}</span>
        <h3 className="hw-card-title">{role.name}</h3>
      </header>
      {role.hospitalTemplate && <span className="hw-template-tag">Hospital template · built on Navigation</span>}
      <p className="hw-card-helps">{role.helpsWith}</p>
      <div className="hw-card-tools">
        <div>
          <span className="hw-mini-label">Can do</span>
          <ul className="hw-pill-list">
            {role.allowed.slice(0, 3).map((id) => (
              <li key={id} className="hw-pill hw-pill-allow"><CheckIcon />{TOOL_LABEL[id] ?? id}</li>
            ))}
          </ul>
        </div>
        <div>
          <span className="hw-mini-label">Never does</span>
          <ul className="hw-pill-list">
            {role.forbidden.slice(0, 3).map((id) => (
              <li key={id} className="hw-pill hw-pill-forbid"><LockIcon />{TOOL_LABEL[id] ?? id}</li>
            ))}
          </ul>
        </div>
      </div>
      <div className="hw-card-gates" aria-label="Human-click gates and locked wire rules">
        {role.gates.slice(0, 2).map((g) => (
          <span key={g} className="hw-gate"><PersonIcon />{GATE_LABEL[g] ?? g}</span>
        ))}
        {role.rules.map((r) => (
          <span key={r} className="hw-rule"><LockIcon />{r}</span>
        ))}
      </div>
      <button type="button" className="hw-btn hw-btn-secondary hw-card-clone" data-testid={"clone-role-" + role.id} onClick={() => onClone(role)}>
        Clone & Customize in Creator
      </button>
    </article>
  );
}

function ArsenalView({ onClone }: { onClone: (role: ArsenalRole) => void }) {
  const [filter, setFilter] = useState<FilterKey>("all");
  const [query, setQuery] = useState("");
  const roles = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return ARSENAL.filter((r) => filter === "all" || FAMILY_FILTER[r.family] === filter).filter((r) => {
      if (!needle) return true;
      const text = [r.name, r.helpsWith, FAMILY_LABEL[r.family], r.sub, ...r.allowed.map((id) => TOOL_LABEL[id] ?? id)].join(" ");
      return text.toLowerCase().includes(needle);
    });
  }, [filter, query]);
  return (
    <div className="hw-view" role="tabpanel" id="harness-panel-arsenal" aria-labelledby="harness-tab-arsenal" data-testid="harness-view-arsenal">
      <div className="hw-filter-bar">
        <div className="hw-filter-pills" role="group" aria-label="Role family">
          {FILTERS.map((f) => (
            <button key={f.key} type="button" className={"hw-filter-pill" + (filter === f.key ? " is-active" : "")}
              aria-pressed={filter === f.key} data-testid={"harness-filter-" + f.key} onClick={() => setFilter(f.key)}>
              {f.label}
            </button>
          ))}
        </div>
        <input type="search" className="hw-search" placeholder="Search roles, tools, or tasks" aria-label="Search built-in roles"
          data-testid="harness-arsenal-search" value={query} onChange={(e) => setQuery(e.target.value)} />
      </div>
      <p className="hw-count" aria-live="polite">{roles.length} built-in {roles.length === 1 ? "role" : "roles"}</p>
      {roles.length ? (
        <div className="hw-grid">
          {roles.map((r) => <ArsenalCard key={r.id} role={r} onClone={onClone} />)}
        </div>
      ) : (
        <p className="hw-empty">No built-in role matches that search.</p>
      )}
    </div>
  );
}

type ChipGroupProps = {
  testId: string;
  title: string;
  hint: string;
  tone: "neutral" | "allow" | "forbid";
  options: Option[];
  selected: string[];
  pinned?: ReadonlySet<string>;
  onToggle: (id: string) => void;
  onAdd: (label: string) => void;
};

function ChipGroup({ testId, title, hint, tone, options, selected, pinned, onToggle, onAdd }: ChipGroupProps) {
  const [adding, setAdding] = useState(false);
  const [text, setText] = useState("");
  const commit = () => {
    const label = text.trim();
    if (label) onAdd(label);
    setText("");
    setAdding(false);
  };
  const onKey = (e: ReactKeyboardEvent<HTMLInputElement>) => {
    if (e.key === "Enter") {
      e.preventDefault();
      commit();
    } else if (e.key === "Escape") {
      e.stopPropagation();
      setText("");
      setAdding(false);
    }
  };
  return (
    <fieldset className="hw-group">
      <legend className="hw-group-title">{title}</legend>
      <p className="hw-group-hint">{hint}</p>
      <div className={"hw-chips hw-chips-" + tone} data-testid={testId}>
        {options.map((o) => {
          const locked = pinned?.has(o.id) ?? false;
          const on = locked || selected.includes(o.id);
          return (
            <button key={o.id} type="button" className={"hw-chip" + (on ? " is-on" : "") + (locked ? " is-locked" : "")}
              aria-pressed={on} aria-disabled={locked || undefined} data-chip={o.id}
              title={locked ? "Locked by the protocol. Hospital settings cannot remove it." : undefined}
              onClick={() => !locked && onToggle(o.id)}>
              {locked ? <LockIcon /> : on ? <CheckIcon /> : <span className="hw-chip-dot" aria-hidden="true" />}
              {o.label}
            </button>
          );
        })}
        {adding ? (
          <input className="hw-chip-input" autoFocus value={text} aria-label={`Add to ${title}`} placeholder="Add label, then press Enter"
            onChange={(e) => setText(e.target.value)} onKeyDown={onKey} onBlur={commit} />
        ) : (
          <button type="button" className="hw-chip hw-chip-add" onClick={() => setAdding(true)}>+ Custom</button>
        )}
      </div>
    </fieldset>
  );
}

const toggleIn = (list: string[], id: string) => (list.includes(id) ? list.filter((x) => x !== id) : [...list, id]);

function CreatorView({ draft, setDraft }: { draft: Draft; setDraft: (update: (d: Draft) => Draft) => void }) {
  const [attempt, setAttempt] = useState<Attempt | null>(null);
  const [yamlOpen, setYamlOpen] = useState(false);
  const [copyNote, setCopyNote] = useState<"" | "Copied" | "Copy unavailable">("");
  const copyTimer = useRef<number | undefined>(undefined);
  useEffect(() => () => window.clearTimeout(copyTimer.current), []);
  const yaml = toYaml(draft, attempt);
  const copyYaml = async () => {
    window.clearTimeout(copyTimer.current);
    try {
      if (!navigator.clipboard) throw new Error("Clipboard is not available");
      await navigator.clipboard.writeText(yaml);
      setCopyNote("Copied");
    } catch (e) {
      console.warn("Copy YAML failed", e);
      setCopyNote("Copy unavailable");
    }
    copyTimer.current = window.setTimeout(() => setCopyNote(""), 1600);
  };
  const runWireCheck = () => {
    setYamlOpen(false);
    setAttempt(attemptFor(draft));
  };
  const pinned = useMemo(() => new Set(draft.forbiddenOptions.filter((o) => PINNED_FORBIDDEN.has(o.id)).map((o) => o.id)), [draft.forbiddenOptions]);
  const idOk = ROLE_ID_PATTERN.test(draft.roleId) && draft.roleId.startsWith(draft.family + ".");
  const nameOk = draft.name.trim().length > 0;
  const state: "ok" | "warn" | "refused" = attempt ? "refused" : idOk && nameOk ? "ok" : "warn";
  const statusText = state === "refused"
    ? "Refused by the Hilum Wire"
    : state === "warn"
      ? nameOk ? `Role ID must look like ${draft.family}.your-role` : "Add a role name"
      : "Compliant with Hilum Wire 1.1.0";

  const edit = (update: (d: Draft) => Draft) => {
    setAttempt(null);
    setDraft(update);
  };
  const choosePreset = (key: PresetKey) => edit(() => draftForPreset(key));
  const addOption = (field: "resp" | "guides" | "allowed" | "forbidden", optionsKey: "respOptions" | "guideOptions" | "allowedOptions" | "forbiddenOptions", prefix: string) =>
    (label: string) => edit((d) => {
      const id = prefix + slug(label);
      if (!slug(label) || d[optionsKey].some((o) => o.id === id)) return d;
      return { ...d, [optionsKey]: [...d[optionsKey], { id, label }], [field]: [...d[field], id] };
    });

  return (
    <div className="hw-view" role="tabpanel" id="harness-panel-creator" aria-labelledby="harness-tab-creator" data-testid="harness-view-creator">
      <div className="hw-presets" role="group" aria-label="Start from a hospital role">
        <span className="hw-mini-label">Start from</span>
        {PRESETS.map((p) => (
          <button key={p.key} type="button" className={"hw-filter-pill" + (draft.preset === p.key ? " is-active" : "")}
            aria-pressed={draft.preset === p.key} data-testid={"preset-" + p.key} onClick={() => choosePreset(p.key)}>
            {p.label}
          </button>
        ))}
      </div>
      <div className="hw-creator">
        <section className="hw-col hw-editor" aria-label="Hospital-configurable role settings">
          <div className="hw-panel">
            <h3 className="hw-panel-title">Role identity</h3>
            <div className="hw-fields">
              <label className="hw-field">
                <span>Role Name</span>
                <input data-testid="field-display-name" value={draft.name}
                  onChange={(e) => {
                    const name = e.target.value;
                    edit((d) => ({ ...d, name, preset: d.preset === "custom" ? "custom" : undefined, roleId: d.idTouched ? d.roleId : `${d.family}.${slug(name)}` }));
                  }} />
              </label>
              <label className="hw-field">
                <span>Role ID</span>
                <input data-testid="field-role-id" value={draft.roleId} spellCheck={false} aria-invalid={!idOk}
                  onChange={(e) => {
                    const roleId = e.target.value.trim().toLowerCase();
                    edit((d) => ({ ...d, roleId, idTouched: true }));
                  }} />
              </label>
              <label className="hw-field">
                <span>Clinical Family</span>
                <select data-testid="field-family" value={draft.family}
                  onChange={(e) => edit((d) => withFamily(d, e.target.value as WireFamily))}>
                  {FAMILIES.map((f) => <option key={f} value={f}>{FAMILY_LABEL[f]}</option>)}
                </select>
              </label>
              <label className="hw-field">
                <span>Subspecialty / Template</span>
                <input data-testid="field-sub-harness" list="hw-sub-list" value={draft.sub} placeholder="General"
                  onChange={(e) => {
                    const sub = e.target.value.toLowerCase().replace(/[^a-z0-9-]+/g, "-");
                    edit((d) => ({ ...d, sub }));
                  }} />
                <datalist id="hw-sub-list">
                  {FAMILY_SUBS[draft.family].map((s) => <option key={s} value={s} />)}
                </datalist>
              </label>
            </div>
          </div>

          <div className="hw-panel">
            <h3 className="hw-panel-title">What this role does</h3>
            <ChipGroup testId="chips-responsibilities" title="Responsibilities" hint="Tasks this agent handles for its assigned team member." tone="neutral"
              options={draft.respOptions} selected={draft.resp}
              onToggle={(id) => edit((d) => ({ ...d, resp: toggleIn(d.resp, id) }))}
              onAdd={addOption("resp", "respOptions", "")} />
            <ChipGroup testId="chips-guidelines" title="Clinical Guideline Pack" hint="At least one guideline pack stays active." tone="neutral"
              options={draft.guideOptions} selected={draft.guides}
              onToggle={(id) => edit((d) => (d.guides.length === 1 && d.guides[0] === id ? d : { ...d, guides: toggleIn(d.guides, id) }))}
              onAdd={addOption("guides", "guideOptions", "institutional-")} />
            <ChipGroup testId="chips-allowed" title="Allowed Tools" hint="Turn tools off to narrow the role for your site." tone="allow"
              options={draft.allowedOptions} selected={draft.allowed}
              onToggle={(id) => edit((d) => ({ ...d, allowed: toggleIn(d.allowed, id) }))}
              onAdd={addOption("allowed", "allowedOptions", "custom.")} />
            <ChipGroup testId="chips-forbidden" title="Forbidden Actions" hint="Lock icons mark actions the protocol keeps off for every role." tone="forbid"
              options={draft.forbiddenOptions} selected={draft.forbidden} pinned={pinned}
              onToggle={(id) => edit((d) => ({ ...d, forbidden: toggleIn(d.forbidden, id) }))}
              onAdd={addOption("forbidden", "forbiddenOptions", "custom.")} />
          </div>

          <div className="hw-panel">
            <h3 className="hw-panel-title">Escalation windows</h3>
            <p className="hw-group-hint">If no one responds in time, the wire escalates to the next contact.</p>
            <div className="hw-esc">
              {CATEGORIES.map((c) => (
                <div key={c} className="hw-esc-row">
                  <span className="hw-esc-cat">{CATEGORY_LABEL[c]}</span>
                  <select aria-label={`${CATEGORY_LABEL[c]} window`} data-testid={`esc-timer-${c}`} value={draft.escalation[c].timer}
                    onChange={(e) => {
                      const timer = e.target.value;
                      edit((d) => ({ ...d, escalation: { ...d.escalation, [c]: { ...d.escalation[c], timer } } }));
                    }}>
                    {WINDOWS[c].map((w) => <option key={w.id} value={w.id}>{w.label}</option>)}
                  </select>
                  <span className="hw-esc-arrow" aria-hidden="true">then</span>
                  <select aria-label={`${CATEGORY_LABEL[c]} escalate to`} data-testid={`esc-target-${c}`} value={draft.escalation[c].target}
                    onChange={(e) => {
                      const target = e.target.value;
                      edit((d) => ({ ...d, escalation: { ...d.escalation, [c]: { ...d.escalation[c], target } } }));
                    }}>
                    {TARGETS.map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
                  </select>
                </div>
              ))}
            </div>
          </div>
        </section>

        <section className="hw-col hw-wire" aria-label="Core safety rules">
          <div className="hw-panel">
            <div className="hw-wire-head">
              <h3 className="hw-panel-title">Core Safety Rules · LOCKED on the Wire</h3>
              <span className={"hw-wire-status is-" + state} data-testid="wire-status" data-state={state} role="status">
                {state === "ok" ? <CheckIcon /> : <LockIcon />}
                {statusText}
              </span>
            </div>
            <p className="hw-group-hint">Hospitals configure each role. These four protocol rules stay locked regardless of site settings.</p>
            <ul className="hw-shields">
              {SHIELDS.map((s) => (
                <li key={s.key} className={"hw-shield" + (attempt?.shield === s.key ? " is-breach" : "")} data-testid={"shield-" + s.key}>
                  <ShieldIcon />
                  <div>
                    <strong>{s.title}</strong>
                    <p>{s.body}</p>
                  </div>
                  <span className="hw-shield-lock">LOCKED</span>
                </li>
              ))}
            </ul>
          </div>

          <div className="hw-panel">
            <h3 className="hw-panel-title">Wire boundary check</h3>
            <p className="hw-group-hint">Try an edit the protocol forbids and watch the wire refuse it.</p>
            {attempt ? (
              <div className="hw-reject" role="alert" data-testid="rejection-banner">
                <strong>Refused by protocol</strong>
                <p><span className="hw-mini-label">Attempted</span> {attempt.tried}</p>
                <p><span className="hw-mini-label">Why</span> {attempt.why}</p>
                <button type="button" className="hw-btn hw-btn-primary" data-testid="reset-compliant" onClick={() => setAttempt(null)}>
                  Restore compliant settings
                </button>
              </div>
            ) : (
              <button type="button" className="hw-btn hw-btn-secondary" data-testid="simulated-wire-check" onClick={runWireCheck}>
                Test a forbidden edit
              </button>
            )}
          </div>

          <details className="hw-panel hw-yaml" open={yamlOpen} onToggle={(e) => setYamlOpen(e.currentTarget.open)}>
            <summary className="hw-panel-title">Role file preview</summary>
            <div className="hw-yaml-actions">
              <button type="button" className="hw-btn hw-btn-secondary hw-btn-sm" data-testid="copy-yaml-btn" onClick={() => void copyYaml()}>
                {copyNote === "Copied" ? <><CheckIcon />Copied</> : "Copy YAML"}
              </button>
              {copyNote === "Copy unavailable" && <span className="hw-copy-note" role="status">Copy unavailable in this browser</span>}
            </div>
            <pre data-testid="yaml-preview">{yaml}</pre>
          </details>
        </section>
      </div>
    </div>
  );
}

const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

export function HarnessWizardModal({ onClose }: { onClose: () => void }) {
  const [view, setView] = useState<View>("arsenal");
  const [draft, setDraftState] = useState<Draft>(() => draftForPreset("yale"));
  const dialogRef = useRef<HTMLDivElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const setDraft = (update: (d: Draft) => Draft) => setDraftState(update);

  useEffect(() => {
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
        return;
      }
      if (e.key !== "Tab" || !dialogRef.current) return;
      const items = [...dialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE)].filter((el) => el.offsetParent !== null);
      if (!items.length) return;
      const first = items[0];
      const last = items[items.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const switchView = (next: View) => {
    setView(next);
    bodyRef.current?.scrollTo?.({ top: 0 });
  };
  const cloneRole = (role: ArsenalRole) => {
    const preset = PRESETS.find((p) => p.roleId === role.id)?.key;
    setDraftState({ ...draftFromRole(role, preset), name: preset ? role.name : `${role.name} (Copy)`, roleId: preset ? role.id : `${role.id}-copy` });
    switchView("creator");
  };
  const tabKey = (e: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const next: View = view === "arsenal" ? "creator" : "arsenal";
    switchView(next);
    document.getElementById("harness-tab-" + next)?.focus();
  };

  return (
    <div className="hw-backdrop" data-testid="harness-wizard-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div ref={dialogRef} className="hw-modal" role="dialog" aria-modal="true" aria-labelledby="hw-title" data-testid="harness-wizard-modal">
        <header className="hw-head">
          <div className="hw-head-text">
            <h2 id="hw-title">Harness Wizard</h2>
            <p>Apps host the agents, the hospital owns the rules, and the Hilum Wire enforces them.</p>
          </div>
          <div className="hw-tabs" role="tablist" aria-label="Harness Wizard views">
            {(["arsenal", "creator"] as const).map((v) => (
              <button key={v} type="button" role="tab" id={"harness-tab-" + v} data-testid={"harness-tab-" + v}
                aria-selected={view === v} aria-controls={"harness-panel-" + v} tabIndex={view === v ? 0 : -1}
                className={"hw-tab" + (view === v ? " is-active" : "")} onClick={() => switchView(v)} onKeyDown={tabKey}>
                {v === "arsenal" ? "Built-In Role Arsenal" : "Create New Role Harness"}
              </button>
            ))}
          </div>
          <button ref={closeRef} type="button" className="hw-btn hw-btn-ghost" data-testid="harness-wizard-close" onClick={onClose}>
            Close
          </button>
        </header>
        <div ref={bodyRef} className="hw-body">
          {view === "arsenal" ? <ArsenalView onClone={cloneRole} /> : <CreatorView draft={draft} setDraft={setDraft} />}
        </div>
        <footer className="hw-foot">
          <span>{ARSENAL.length} built-in roles · Changes preview locally · Press Esc to return to live stage</span>
        </footer>
      </div>
    </div>
  );
}
