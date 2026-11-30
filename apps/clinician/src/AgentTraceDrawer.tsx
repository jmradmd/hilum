import { useEffect, useRef, useState } from "react";
import { verifyDetachedEd25519Jws } from "../../shared";
import { api, keys, part, providerPath, reason, type Message } from "./api";

type Trace = {
  trace_id: string;
  role: string;
  tool_name: string;
  duration_ms: number;
  kid?: string;
  grounding_gate?: string;
  status?: string;
  cited_refs?: unknown[];
  created_at?: string;
  thread_id?: string;
};
type Audit = {
  ok: boolean;
  length: number;
  head_hash: string;
  first_broken_index?: number;
  reason?: string;
};
interface Props {
  id: string;
  token: string;
  envelopes: Message[];
  focus: string;
  detail?: string;
  close: () => void;
}

async function streamTraces(
  id: string,
  token: string,
  signal: AbortSignal,
  add: (rows: Trace[]) => void,
) {
  const res = await fetch(providerPath(id) + "/traces?stream=1", {
    signal,
    cache: "no-store",
    headers: { Authorization: "Bearer " + token, Accept: "text/event-stream" },
  });
  if (!res.ok || !res.body || !res.headers.get("content-type")?.includes("text/event-stream"))
    throw new Error("Trace stream unavailable.");
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const chunk = await reader.read();
      if (chunk.done) throw new Error("Trace stream disconnected.");
      buffer += chunk.value;
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
        const event = buffer.slice(0, boundary.index);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        const data = event
          .split(/\r?\n/)
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trimStart())
          .join("\n");
        if (!data) continue;
        const value = JSON.parse(data);
        const rows: Trace[] = Array.isArray(value)
          ? value
          : (value.traces ?? value.agent_traces ?? [value.trace ?? value]);
        add(rows.filter((r) => r.trace_id && (!r.thread_id || r.thread_id === id)));
      }
    }
  } finally {
    reader.releaseLock();
  }
}

export function AgentTraceDrawer({ id, token, envelopes, focus, detail, close }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [traces, setTraces] = useState<Trace[]>([]);
  const [streamError, setStreamError] = useState("");
  const [sig, setSig] = useState<Record<string, boolean>>({});
  const [sigError, setSigError] = useState("");
  const [audit, setAudit] = useState<Audit>();
  const [checking, setChecking] = useState(false);
  const [auditError, setAuditError] = useState("");
  useEffect(() => {
    const d = dialog.current!;
    d.showModal();
    return () => d.close();
  }, []);
  useEffect(() => {
    const ctl = new AbortController();
    let timer = 0;
    function connect() {
      void streamTraces(id, token, ctl.signal, (rows) => {
        setStreamError("");
        setTraces((old) =>
          [...new Map([...old, ...rows].map((r) => [r.trace_id, r])).values()].sort((a, b) =>
            (a.created_at ?? "").localeCompare(b.created_at ?? ""),
          ),
        );
      }).catch((e) => {
        if (!ctl.signal.aborted) {
          setStreamError(reason(e));
          timer = window.setTimeout(connect, 3000);
        }
      });
    }
    connect();
    return () => {
      ctl.abort();
      clearTimeout(timer);
    };
  }, [id, token]);
  useEffect(() => {
    const ctl = new AbortController();
    async function verify() {
      const jwks = await keys(token, ctl.signal);
      const result = await Promise.all(
        envelopes.map(async (m) => {
          const key = jwks.keys.find((k) => k.kid === m.signature?.kid);
          return [m.message_id, Boolean(key && (await verifyDetachedEd25519Jws(m, key)))] as const;
        }),
      );
      if (!ctl.signal.aborted) {
        setSig(Object.fromEntries(result));
        setSigError("");
      }
    }
    void verify().catch((e) => {
      if (!ctl.signal.aborted) {
        setSig({});
        setSigError(reason(e));
      }
    });
    return () => ctl.abort();
  }, [envelopes, token]);
  async function verifyAudit() {
    setAudit(undefined);
    setAuditError("");
    setChecking(true);
    try {
      const response = await api<Audit>("/v1/audit/verify?thread_id=" + part(id), token);
      if (
        typeof response.ok !== "boolean" ||
        !Number.isInteger(response.length) ||
        !/^[0-9a-f]{64}$/.test(response.head_hash)
      )
        throw new Error("Invalid audit response.");
      setAudit(response);
    } catch (e) {
      setAuditError(reason(e));
    } finally {
      setChecking(false);
    }
  }
  return (
    <dialog ref={dialog} onCancel={close} aria-labelledby="trace-title" data-testid="agent-trace-drawer">
      <header className="spread">
        <h2 id="trace-title">Agent activity &amp; verification</h2>
        <button onClick={close} autoFocus>
          Close
        </button>
      </header>
      {focus && (
        <section className="inset">
          <h3>Record match</h3>
          <code>{focus}</code>
          {detail && <p>{detail}</p>}
        </section>
      )}
      <h3>Agent traces</h3>
      {streamError && <p role="status">{streamError} Reconnecting.</p>}
      {!traces.length && <p>Waiting for activity.</p>}
      <ol className="log">
        {traces.map((r) => (
          <li key={r.trace_id}>
            <strong>
              {r.role} · {r.tool_name}
            </strong>{" "}
            · {r.duration_ms} ms
            <div>
              grounding_gate:{" "}
              {r.grounding_gate ??
                (r.tool_name === "grounding_gate" || r.status === "UNLOCKED"
                  ? r.status
                  : "unreported")}
            </div>
            <div>
              kid: <code>{r.kid ?? "unassigned"}</code>
            </div>
            {(r.cited_refs ?? []).map((ref, i) => (
              <code key={i}>{typeof ref === "string" ? ref : JSON.stringify(ref)}</code>
            ))}
          </li>
        ))}
      </ol>
      <h3>Signed envelopes</h3>
      {sigError && <p role="alert">{sigError}</p>}
      {envelopes.map((m) => (
        <details key={m.message_id}>
          <summary>
            {m.sender.role} · {m.type} ·{" "}
            {sig[m.message_id] === undefined
              ? "Checking"
              : sig[m.message_id]
                ? "Verified"
                : "Unverified"}
          </summary>
          <p>
            Ed25519 kid <code>{m.signature?.kid}</code>
          </p>
          <p>
            Binding <code>{m.idempotency_key}</code>
          </p>
          <pre>{JSON.stringify(m, null, 2)}</pre>
        </details>
      ))}
      <section>
        <h3>Audit chain</h3>
        <button onClick={verifyAudit} disabled={checking}>
          Verify Audit Chain
        </button>
        {audit && (
          <div role="status">
            <strong>{audit.ok ? "Verified" : "Verification failed"}</strong>
            <div>
              ok: {String(audit.ok)} · length: {audit.length}
            </div>
            <code>head_hash: {audit.head_hash}</code>
            {audit.reason && (
              <p>
                {audit.reason} · index {audit.first_broken_index}
              </p>
            )}
            {envelopes
              .filter((m) => m.idempotency_key?.startsWith("tr:"))
              .map((m) => (
                <code key={m.message_id}>{m.idempotency_key}</code>
              ))}
          </div>
        )}
        {auditError && <p role="alert">{auditError}</p>}
      </section>
    </dialog>
  );
}
