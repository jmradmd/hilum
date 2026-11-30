import { useEffect, useState } from "react";
import { CHAOS_OFFLINE_BADGE, JUDGE_PRESETS } from "../../shared";
import { api, list, providerPath, reason, type Answer, type Context } from "./api";
import { matchLabel, readable } from "./evidence";

export function Questions({
  id,
  token,
  context,
  offline,
  open,
  onProvenance,
}: {
  id: string;
  token: string;
  context?: Context;
  offline: boolean;
  open: (ref: string, detail: string) => void;
  onProvenance: (model?: string, fallback?: boolean) => void;
}) {
  const [input, setInput] = useState(""),
    [pending, setPending] = useState(false),
    [error, setError] = useState("");
  const [result, setResult] = useState<{
    question: string;
    reply: Answer;
    offline: boolean;
    model?: string;
  }>();
  const missingModel = !result?.offline && !result?.model ? result?.reply.trigger_id : undefined;
  useEffect(() => {
    if (!missingModel) return;
    const ctl = new AbortController();
    async function loadModel() {
      type Row = { trigger_id?: string; in_reply_to?: string; model?: string };
      const raw = await api<unknown>(providerPath(id) + "/traces", token, undefined, ctl.signal);
      const model = list<Row>(raw, "traces", "agent_traces").find(
        (r) => (r.trigger_id === missingModel || r.in_reply_to === missingModel) && r.model,
      )?.model;
      if (model && !ctl.signal.aborted) {
        setResult((current) =>
          current?.reply.trigger_id === missingModel && current ? { ...current, model } : current,
        );
        onProvenance(model);
      }
    }
    void loadModel().catch((e) => {
      if (!ctl.signal.aborted) setError("Model details unavailable. " + reason(e));
    });
    return () => ctl.abort();
  }, [missingModel, id, token, onProvenance]);
  async function ask(question: string) {
    if (!question.trim() || pending) return;
    setPending(true);
    setError("");
    try {
      const reply = await api<Answer>(providerPath(id) + "/ask", token, {
        client_request_id: crypto.randomUUID(),
        question: question.trim(),
      });
      if (reply.timed_out) throw new Error("The answer timed out. Ask again.");
      if (typeof reply.answer !== "string" || !Array.isArray(reply.cited_refs))
        throw new Error("Answer unavailable.");
      const model = reply.model ?? reply.provenance?.model ?? context?.model;
      const deterministic =
        reply.llm_chaos_offline ?? (offline || reply.provenance?.kind === "deterministic");
      setResult({ question, reply, offline: deterministic, model });
      onProvenance(
        model,
        reply.llm_chaos_offline ??
          (reply.provenance ? reply.provenance.kind === "deterministic" : undefined),
      );
    } catch (e) {
      setError(reason(e));
    } finally {
      setPending(false);
    }
  }
  return (
    <section className="panel assistant-panel">
      <div className="spread">
        <h2>Clinical Assistant</h2>
      </div>
      <form
        className="ask-form"
        onSubmit={(e) => {
          e.preventDefault();
          void ask(input);
        }}
      >
        <input
          aria-label="Custom clinical question"
          placeholder="Ask about this patient, imaging, or clinical context…"
          value={input}
          onChange={(e) => setInput(e.target.value)}
        />
        <button className="primary" disabled={pending || !input.trim()}>
          Ask
        </button>
      </form>
      <div className="presets" aria-label="Quick clinical prompts">
        <span className="presets-label">Quick ask</span>
        {(["Medication", "Imaging"] as const).map((k) => (
          <button
            type="button"
            disabled={pending}
            key={k}
            title={JUDGE_PRESETS[k]}
            onClick={() => void ask(JUDGE_PRESETS[k])}
          >
            {k}
          </button>
        ))}
      </div>
      {pending && <p role="status">Looking up the answer…</p>}
      {error && <p role="alert">{error}</p>}
      {result && (
        <article className="inset assistant-reply">
          <p className="reply-question">{readable(result.question)}</p>
          <p className="reply-answer">{readable(result.reply.answer)}</p>
          <div className="reply-footer">
            {result.reply.cited_refs.length > 0 && (
              <button
                type="button"
                className="pill"
                data-fhir-ref={result.reply.cited_refs
                  .map((c) => (typeof c === "string" ? c : c.ref))
                  .join(",")}
                onClick={() =>
                  open(
                    result.reply.cited_refs
                      .map((c) => (typeof c === "string" ? c : c.ref))
                      .join(", "),
                    result.reply.answer,
                  )
                }
              >
                Record match
              </button>
            )}
            <details className="sources-expander">
              <summary>Sources &amp; trace</summary>
              <div className="sources-body">
                <div className="row metadata">
                  <span className="badge">
                    {result.offline
                      ? CHAOS_OFFLINE_BADGE
                      : result.model
                        ? "AI draft · " + readable(result.model)
                        : "Draft answer"}
                  </span>
                  <span>
                    {result.reply.hops} peer {result.reply.hops === 1 ? "hop" : "hops"}
                  </span>
                  <span>{result.reply.elapsed_ms} ms</span>
                </div>
                {result.reply.cited_refs.length > 0 && (
                  <ul className="citations">
                    {result.reply.cited_refs.map((citation, i) => {
                      const ref = typeof citation === "string" ? citation : citation.ref;
                      const match =
                        [...(result.reply.record_matches ?? []), ...(context?.record_matches ?? [])].find(
                          (m) => m.ref === ref,
                        ) ?? (typeof citation === "string" ? { ref } : citation);
                      return (
                        <li key={i} data-fhir-ref={ref}>
                          <span>{matchLabel(match)}</span>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            </details>
          </div>
        </article>
      )}
    </section>
  );
}
