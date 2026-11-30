import { useEffect, useState } from 'react';
import { authHeaders } from './api';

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
            if (!data) continue;
            const frame = JSON.parse(data),
              records = frame.traces ?? frame.trace ?? frame;
            setRows((prev) =>
              [
                ...new Map(
                  [...prev, ...(Array.isArray(records) ? records : [records])].map((r) => [
                    r.trace_id ?? r.trace_hash ?? JSON.stringify(r),
                    r,
                  ])
                ).values(),
              ].slice(-50)
            );
            cursor =
              lines
                .find((l) => l.startsWith('id:'))
                ?.slice(3)
                .trim() ?? cursor;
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
          {r.cited_refs?.length > 0 && <p>{r.cited_refs.join(', ')}</p>}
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
