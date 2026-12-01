import { useEffect, useState } from 'react';
import { communicationDetail } from './jcsVerify';
import { api, serializeMeasurements } from './api';

export function Report({ viewer, thread, study, accession, run, busy, visible }) {
  const [receipt, setReceipt] = useState(''),
    [ackId, setAckId] = useState(''),
    [status, setStatus] = useState(''),
    [exported, setExported] = useState('');
  useEffect(() => {
    viewer.report.communication = '';
    setReceipt('');
    setAckId('');
    setStatus('');
    if (!visible || !thread) return;
    const c = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      try {
        const verified = await communicationDetail(thread, undefined, c.signal);
        if (!c.signal.aborted) {
          viewer.report.communication = verified.sentence;
          setReceipt(verified.sentence);
          setAckId(verified.ackId);
          setStatus('');
        }
      } catch {
        if (!c.signal.aborted) {
          viewer.report.communication = '';
          setReceipt('');
          setAckId('');
          setStatus('Acknowledgment could not be verified.');
        }
      }
      if (!c.signal.aborted) timer = setTimeout(read, 2500);
    };
    void read();
    return () => {
      c.abort();
      clearTimeout(timer);
    };
  }, [thread, visible, viewer]);
  return (
    <section>
      <h2>Preliminary</h2>
      {['Findings', 'Impression'].map((title) => (
        <label key={title}>
          {title}
          <textarea
            rows={3}
            value={viewer.report[title.toLowerCase()]}
            onChange={(e) => {
              viewer.report[title.toLowerCase()] = e.target.value;
              viewer.notify();
            }}
          />
        </label>
      ))}
      <h3>Communication</h3>
      <p>{status || receipt || 'Awaiting verified clinician acknowledgment.'}</p>
      {viewer.measurements().map((m) => (
        <div key={m.id}>
          {m.label ?? m.tool} · {m.origin === 'agent_proposed' ? 'Proposed' : 'Accepted'}
          {m.origin === 'agent_proposed' && (
            <button disabled={busy} onClick={() => run(async () => viewer.acceptMeasurement(m.id))}>
              Accept measurement
            </button>
          )}
        </div>
      ))}
      <button
        disabled={!study || busy}
        onClick={() =>
          run(async () => {
            const verified = thread ? await communicationDetail(thread) : { sentence: '', ackId: '' };
            const r = await api('/r/v1/reports/' + encodeURIComponent(study) + '/export', {
              findings: viewer.report.findings,
              impression: viewer.report.impression,
              measurements: serializeMeasurements(viewer.measurements()),
              ...(accession ? { accession } : {}),
              ...(thread ? { thread_id: thread } : {}),
              ...(verified.ackId || ackId ? { ack_id: verified.ackId || ackId } : {}),
              include_dicom_sr: true,
            });
            const sop = r.sop_instance_uid ?? r.dicom_sr?.SOPInstanceUID;
            setExported(sop ? 'Exported · ' + sop : 'Exported preliminary DICOM SR.');
          })
        }
      >
        Export DICOM SR
      </button>
      <p role="status">{exported}</p>
    </section>
  );
}
