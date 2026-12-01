import { useEffect, useRef, useState } from "react";
import { CHAOS_OFFLINE_BADGE, JUDGE_PRESETS } from "../../shared";
import { api, heroAccession, list, providerPath, reason, type Answer, type Context } from "./api";
import { ClinicalText } from "./ClinicalText";
import { matchLabel, readable } from "./evidence";

// Case A keeps the approved judge presets verbatim. Other synthetic cases get prompts that
// match their own chart and imaging (CTA chest, CT abdomen, multiphasic liver MRI).
const CASE_PROMPTS: Record<string, readonly (readonly [string, string])[]> = {
  "SYN-ACC-B001": [
    ["Medication", "Why was apixaban held?"],
    ["Labs", "What are the latest troponin and NT-proBNP results?"],
    ["Imaging", "Which CTA series best demonstrates the central pulmonary emboli, and is there CT evidence of right heart enlargement?"],
  ],
  "SYN-ACC-C001": [
    ["Medication", "Why is metformin on hold?"],
    ["Labs", "What is her latest eGFR?"],
    ["Imaging", "Which CT series shows the right adrenal nodule?"],
  ],
  "SYN-ACC-D002": [
    ["Labs", "How has his AFP trended?"],
    ["Medication", "What antiviral therapy is he taking?"],
    ["Imaging", "How does the liver observation compare with the prior MRI?"],
  ],
};
// Any other non-hero accession gets chart-safe prompts so Case A wording never leaks onto it.
const GENERIC_PROMPTS: readonly (readonly [string, string])[] = [
  ["History", "What is the pertinent clinical history for this exam?"],
  ["Imaging", "Which series shows the key finding?"],
];
export function quickPrompts(accession?: string): readonly (readonly [string, string])[] {
  if (!accession || accession === heroAccession)
    return (["Medication", "Imaging"] as const).map((k) => [k, JUDGE_PRESETS[k]] as const);
  return CASE_PROMPTS[accession] ?? GENERIC_PROMPTS;
}

export function Questions({
  id,
  token,
  accession,
  context,
  offline,
  open,
  onProvenance,
  focusRequest,
  showPresets = true,
}: {
  id: string;
  token: string;
  accession?: string;
  context?: Context;
  focusRequest?: number;
  // Quick-ask chips belong to the Assistant tab; the Alert tab keeps only the question box.
  showPresets?: boolean;
  offline: boolean;
  open: (ref: string, detail: string) => void;
  onProvenance: (model?: string, fallback?: boolean) => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (focusRequest) inputRef.current?.focus();
  }, [focusRequest]);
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
  // A chip only fills the question box; nothing is sent until the clinician presses Ask.
  function fill(prompt: string) {
    setInput(prompt);
    inputRef.current?.focus();
  }
  async function ask(question: string) {
    if (!question.trim() || pending) return;
    setPending(true);
    setError("");
    setInput("");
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
      // Give a failed question back so the clinician can retry it.
      setInput((current) => current || question);
    } finally {
      setPending(false);
    }
  }
  return (
    <section className="panel assistant-panel" aria-label="Clinical assistant">
      <form
        className="ask-form"
        onSubmit={(e) => {
          e.preventDefault();
          void ask(input);
        }}
      >
        <input
          ref={inputRef}
          aria-label="Custom clinical question"
          placeholder="Ask about chart, meds, or imaging…"
          value={input}
          onChange={(e) => setInput(e.target.value)}
        />
        <button className="primary" disabled={pending || !input.trim()}>
          Ask
        </button>
      </form>
      {showPresets && (
        <div className="presets" aria-label="Quick clinical prompts">
          <span className="presets-label">Quick ask</span>
          {quickPrompts(accession).map(([label, prompt]) => (
            <button type="button" disabled={pending} key={label} title={prompt} onClick={() => fill(prompt)}>
              {label}
            </button>
          ))}
        </div>
      )}
      {pending && <p role="status">Looking up the answer…</p>}
      {error && <p role="alert">{error}</p>}
      {result && (
        <article className="assistant-reply">
          {/* The clinician's own words are shown exactly as typed. */}
          <p className="reply-question">{result.question}</p>
          <p className="reply-answer"><ClinicalText text={readable(result.reply.answer)} /></p>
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
