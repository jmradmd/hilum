import { useEffect, useState } from "react";
import { config, type EhrOrder, type Readback } from "./api";
import { readable } from "./evidence";

export function ReadbackCard({
  value,
  version,
  draftRef,
  patient,
  open,
}: {
  value?: Readback;
  version?: string;
  draftRef: string;
  patient: string;
  open: (ref: string) => void;
}) {
  const [local, setLocal] = useState<Readback>(),
    [failed, setFailed] = useState(false),
    [retry, setRetry] = useState(0);
  const ref = version?.match(/^ServiceRequest\/([\w.-]+)\/_history\/([\w.-]+)$/);
  const localDemo =
    ["demo", "test"].includes(config.APP_PROFILE) &&
    ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  // A version-only receipt can be resolved against the documented same-host demo HAPI.
  // Browser credentials and the clinical session token stay on their own origins.
  const localUrl = localDemo && ref && !value ? "http://127.0.0.1:8888/fhir/" + version : "";
  useEffect(() => {
    setLocal(undefined);
    setFailed(false);
    if (!localUrl) return;
    const ctl = new AbortController();
    async function read() {
      const res = await fetch(localUrl, {
        signal: ctl.signal,
        credentials: "omit",
        referrerPolicy: "no-referrer",
        redirect: "error",
        cache: "no-store",
        headers: { Accept: "application/fhir+json" },
      });
      if (!res.ok) throw new Error("Readback unavailable.");
      const resource: EhrOrder = await res.json();
      if (!ctl.signal.aborted) setLocal({ source: "WintEHR HAPI R4", resource });
    }
    void read().catch(() => {
      if (!ctl.signal.aborted) setFailed(true);
    });
    return () => ctl.abort();
  }, [localUrl, retry]);
  const record = value ?? local,
    r = record?.resource ?? record?.order,
    source = record?.source ?? record?.fhir_source;
  const matches =
    r?.resourceType === draftRef.split("/")[0] &&
    r?.id &&
    r?.status === "active" &&
    r.intent === "order" &&
    r.meta?.versionId &&
    (!version || (r.id === ref?.[1] && r.meta.versionId === ref?.[2])) &&
    r.subject?.reference === patient &&
    r.basedOn?.some((b) => b.reference === draftRef);
  if (!r || !matches || !source)
    return (
      <section className="readback">
        <h3>Live EHR Readback</h3>
        <p role="status">
          {failed
            ? "EHR readback unavailable."
            : record
              ? "The EHR response could not be matched to this proposal."
              : "Awaiting active order confirmation from the EHR."}
        </p>
        {failed && <button onClick={() => setRetry((n) => n + 1)}>Retry readback</button>}
      </section>
    );
  return (
    <section className="readback">
      <h3>Live EHR Readback</h3>
      <dl>
        <dt>Source</dt>
        <dd>{readable(source)}</dd>
        <dt>Active order ID</dt>
        <dd>{readable(r.id)}</dd>
        <dt>Version</dt>
        <dd>{r.meta.versionId}</dd>
        <dt>Based on</dt>
        <dd>
          <button className="link" data-fhir-ref={draftRef} onClick={() => open(draftRef)}>
            View original CTA proposal
          </button>
        </dd>
      </dl>
    </section>
  );
}
