import { useEffect, useRef, useState } from "react";
import { config, type EhrOrder, type Readback } from "./api";
import { readable } from "./evidence";

const MAX_EMPTY_POLLS = 10;

export function orderVersion(order?: EhrOrder) {
  return order?.resourceType && order.id && order.meta?.versionId
    ? `${order.resourceType}/${order.id}/_history/${order.meta.versionId}`
    : undefined;
}

export function basedOnDraft(order: EhrOrder | undefined, draftRef: string, version?: string) {
  const logical = /^(ServiceRequest\/[\w.-]+)\/_history\/[\w.-]+$/.exec(draftRef)?.[1];
  if (!logical || !order || (version !== undefined && orderVersion(order) !== version)) return false;
  const refs = order.basedOn?.map((b) => b.reference) ?? [];
  if (refs.some((r) => r?.startsWith(logical + "/_history/") && r !== draftRef)) return false;
  // HAPI can drop the draft version. Only its exact activation receipt disambiguates a bare ref.
  return refs.includes(draftRef) || (version !== undefined && refs.includes(logical));
}

export function ReadbackCard({
  value,
  version,
  draftRef,
  display,
  signed = false,
  patient,
  open,
}: {
  value?: Readback;
  version?: string;
  draftRef: string;
  display: string;
  signed?: boolean;
  patient: string;
  open: (ref: string) => void;
}) {
  const [local, setLocal] = useState<Readback>(),
    [failed, setFailed] = useState(false),
    [retry, setRetry] = useState(0);
  const emptyPolls = useRef(0);
  const ref = version?.match(/^ServiceRequest\/([\w.-]+)\/_history\/([\w.-]+)$/);
  const localDemo =
    ["demo", "test"].includes(config.APP_PROFILE) &&
    ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  const logicalDraft = draftRef.split("/_history/")[0];
  // A version-only receipt can be resolved against the documented same-host demo HAPI.
  // Without a receipt (for example after a reload), search for the active order based on this draft.
  // Browser credentials and the clinical session token stay on their own origins.
  const hapi = "http://127.0.0.1:8888/fhir/";
  const localUrl =
    !localDemo || value
      ? ""
      : ref
        ? hapi + version
        : signed && /^[A-Za-z]+\/[\w.-]+$/.test(logicalDraft)
          ? hapi +
            logicalDraft.split("/")[0] +
            "?based-on=" +
            encodeURIComponent(logicalDraft) +
            "&status=active&_sort=-_lastUpdated&_count=1"
          : "";
  useEffect(() => {
    emptyPolls.current = 0;
  }, [localUrl]);
  useEffect(() => {
    setLocal(undefined);
    setFailed(false);
    if (!localUrl) return;
    const ctl = new AbortController();
    let timer: number | undefined;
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
      const payload: (EhrOrder & { entry?: { resource?: EhrOrder }[] }) | null = await res.json();
      const resource = payload?.resourceType === "Bundle" ? payload.entry?.[0]?.resource : payload;
      if (ctl.signal.aborted) return;
      // Activation can land a moment after the approval; poll briefly until it appears.
      if (!resource) {
        if (emptyPolls.current >= MAX_EMPTY_POLLS) setFailed(true);
        else {
          emptyPolls.current += 1;
          timer = window.setTimeout(() => setRetry((n) => n + 1), 3000);
        }
      } else {
        emptyPolls.current = 0;
        setLocal({ source: "WintEHR HAPI R4", resource });
      }
    }
    void read().catch(() => {
      if (!ctl.signal.aborted) setFailed(true);
    });
    return () => {
      ctl.abort();
      window.clearTimeout(timer);
    };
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
    r.subject?.reference === patient &&
    basedOnDraft(r, draftRef, version);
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
        {failed && (
          <button
            onClick={() => {
              emptyPolls.current = 0;
              setRetry((n) => n + 1);
            }}
          >
            Retry readback
          </button>
        )}
      </section>
    );
  return (
    <section className="readback">
      <h3>Live EHR Readback</h3>
      <dl>
        <dt>Source</dt>
        <dd>{readable(source)}</dd>
        <dt>Active order</dt>
        <dd>{readable(display)}</dd>
        <dt>Order ID</dt>
        <dd>{readable(r.id)}</dd>
        <dt>Version</dt>
        <dd>{r.meta.versionId}</dd>
        <dt>Based on</dt>
        <dd>
          <button className="link" data-fhir-ref={draftRef} onClick={() => open(draftRef)}>
            View original proposal
          </button>
        </dd>
      </dl>
    </section>
  );
}
