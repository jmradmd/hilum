import { useEffect, useState } from 'react';
import { authHeaders } from './api';

function refText(ref: any): string {
  const value = typeof ref === 'string' ? ref : (ref?.ref ?? ref?.reference ?? '');
  return typeof value === 'string' ? value : '';
}

export function AgentActivity({ threadId }: { threadId: string }) {
  const [open, setOpen] = useState(false),
    [rows, setRows] = useState<any[]>([]),
    [status, setStatus] = useState('');
  useEffect(() => {
    setRows([]);
    setStatus('');
    if (!open || !threadId) return;
    const controller = new AbortController();
    let retry: ReturnType<typeof setTimeout>,
      cursor = '';
    const run = async () => {
      try {
        const response = await fetch(
          '/r/v1/threads/' + encodeURIComponent(threadId) + '/traces?stream=1',
          {
            headers: {
              ...(await authHeaders()),
              Accept: 'text/event-stream',
              ...(cursor ? { 'Last-Event-ID': cursor } : {}),
            },
            signal: controller.signal,
          }
        );
        if (!response.ok || !response.body) throw Error('Activity unavailable.');
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let pending = '';
        setStatus('');
        while (!controller.signal.aborted) {
          const { done, value } = await reader.read();
          if (done) break;
          pending += value;
          let boundary;
          while ((boundary = /\r?\n\r?\n/.exec(pending))) {
            const lines = pending.slice(0, boundary.index).split(/\r?\n/);
            pending = pending.slice(boundary.index + boundary[0].length);
            const data = lines
              .filter((l) => l.startsWith('data:'))
              .map((l) => l.slice(5).trimStart())
              .join('\n');
            cursor =
              lines
                .find((l) => l.startsWith('id:'))
                ?.slice(3)
                .trim() ?? cursor;
            if (!data) continue;
            let frame;
            try {
              frame = JSON.parse(data);
            } catch {
              continue; // Skip a malformed frame instead of dropping the stream.
            }
            if (!frame || typeof frame !== 'object') continue;
            const records = frame.traces ?? frame.trace ?? frame;
            setRows((prev) =>
              [
                ...new Map(
                  [...prev, ...(Array.isArray(records) ? records : [records])]
                    .filter((r) => r && typeof r === 'object')
                    .map((r) => [
                    r.trace_id ?? r.trace_hash ?? JSON.stringify(r),
                    r,
                  ])
                ).values(),
              ].slice(-50)
            );
          }
        }
      } catch (error) {
        if (!controller.signal.aborted) setStatus('Activity unavailable.');
      }
      if (!controller.signal.aborted) retry = setTimeout(run, 5000);
    };
    void run();
    return () => {
      controller.abort();
      clearTimeout(retry);
    };
  }, [threadId, open]);
  return (
    <details onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>Agent activity</summary>
      {rows.map((r, i) => (
        <div className="trace" key={r.trace_id ?? i}>
          <strong>{r.tool_name}</strong> {r.duration_ms != null && <span>{r.duration_ms} ms</span>}
          {r.grounding_gate && <p>Grounding gate · {String(r.grounding_gate)}</p>}
          {Array.isArray(r.cited_refs) && r.cited_refs.some(refText) && (
            <p>{r.cited_refs.map(refText).filter(Boolean).join(', ')}</p>
          )}
          {r.kid && <code>{r.kid}</code>}
        </div>
      ))}
      {status ||
        (!rows.length && (
          <small>{threadId ? 'Waiting for activity.' : 'Select a finding to view activity.'}</small>
        ))}
    </details>
  );
}
