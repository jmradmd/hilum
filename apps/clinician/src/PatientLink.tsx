import { useEffect, useMemo, useState } from "react";
import QRCode from "qrcode";
import { api, caseKeyOf, config, dobOf, isHero, reason, type Context, type Thread } from "./api";

// Non-hero synthetic cases carry ?case= so the portal opens the matching patient context.
function patientUrl(token: string, caseKey?: string) {
  const base = new URL(config.PUBLIC_PATIENT_BASE_URL);
  if (!["https:", "http:"].includes(base.protocol) || !/^[A-Za-z0-9_-]+$/.test(token))
    throw new Error("Invalid check-in link.");
  return base.href.replace(/\/$/, "") + "/l/" + token + (caseKey ? "?case=" + caseKey : "");
}
function Qr({ url }: { url: string }) {
  const { path, size } = useMemo(() => {
    const { modules } = QRCode.create(url, { errorCorrectionLevel: "M" });
    const commands = [];
    for (let y = 0; y < modules.size; y++)
      for (let x = 0; x < modules.size; x++) {
        if (modules.get(y, x)) commands.push(`M${x + 4} ${y + 4}h1v1h-1z`);
      }
    return { size: modules.size + 8, path: commands.join("") };
  }, [url]);
  return (
    <svg
      className="qr"
      role="img"
      aria-label="Patient check-in QR code"
      viewBox={`0 0 ${size} ${size}`}
      shapeRendering="crispEdges"
    >
      <rect width={size} height={size} fill="white" />
      <path d={path} fill="black" />
    </svg>
  );
}
export function PatientLink({
  thread,
  context,
  token,
  allowed,
  links,
}: {
  thread: Thread;
  context?: Context;
  token: string;
  allowed: boolean;
  links: Map<string, Promise<string>>;
}) {
  const [url, setUrl] = useState(""),
    [error, setError] = useState(""),
    [retry, setRetry] = useState(0);
  const id = thread.thread_id,
    party = thread.participants.find(
      (p) => p.role === "patient" && p.actor_type === "human",
    )?.participant_id;
  const dob = dobOf(context?.patient) ?? (isHero(thread) ? "1958-03-14" : undefined);
  const caseKey = isHero(thread) ? undefined : caseKeyOf(thread.patient_ref);
  const provided = context?.enrollment_token || context?.patient_link?.match(/\/l\/([\w-]+)$/)?.[1];
  useEffect(() => {
    let current = true;
    async function load() {
      if (provided) return patientUrl(provided, caseKey);
      if (!allowed || !party || !dob) throw new Error("Check-in link unavailable.");
      let job = links.get(id);
      if (!job) {
        job = api<{ token: string }>("/v1/enrollments", token, {
          thread_id: id,
          party_id: party,
          dob,
        }).then((r) => patientUrl(r.token, caseKey));
        links.set(id, job);
      }
      try {
        return await job;
      } catch (e) {
        if (links.get(id) === job) links.delete(id);
        throw e;
      }
    }
    setError("");
    setUrl("");
    void load().then(
      (value) => {
        if (current) setUrl(value);
      },
      (e) => {
        if (current) setError(reason(e));
      },
    );
    return () => {
      current = false;
    };
  }, [id, party, dob, caseKey, allowed, token, provided, links, retry]);
  return (
    <aside className="checkin">
      <h3>Patient check-in</h3>
      {url ? (
        <>
          <Qr url={url} />
          <a href={url} target="_blank" rel="noreferrer">
            Open check-in link ↗
          </a>
        </>
      ) : error ? (
        <>
          <p>{error}</p>
          {allowed && <button onClick={() => setRetry((n) => n + 1)}>Retry check-in link</button>}
        </>
      ) : (
        <p>Loading link…</p>
      )}
    </aside>
  );
}
