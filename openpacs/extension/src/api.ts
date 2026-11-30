export class HttpError extends Error {
  constructor(public status: number) {
    super('Request failed (HTTP ' + status + ').');
  }
}

export const demoRadiologist = 'demo-radiologist';
let demoSession: Promise<string> | undefined;
let expires = 0;

export async function authHeaders(): Promise<Record<string, string>> {
  const configured = window.config?.openpacs?.getAccessToken;
  if (configured) return { Authorization: 'Bearer ' + (await configured()) };
  if (!demoSession || Date.now() >= expires) {
    expires = Date.now() + 45 * 60_000;
    demoSession = (async () => {
      const mode = await fetch('/v1/demo/mode', { signal: AbortSignal.timeout(4000) });
      if (mode.status === 404) return '';
      if (!mode.ok) throw new HttpError(mode.status);
      const response = await fetch('/v1/dev/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: AbortSignal.timeout(4000),
        body: JSON.stringify({
          role: 'radiologist',
          participant_id: demoRadiologist,
          actor_type: 'human',
          actor_display: 'Dr. Chen',
          actor_credential: 'MD',
        }),
      });
      if (!response.ok) throw new HttpError(response.status);
      const { token } = await response.json();
      if (!token) throw Error('Radiologist session unavailable.');
      return token;
    })().catch((error) => {
      demoSession = undefined;
      throw error;
    });
  }
  const token = await demoSession;
  return token ? { Authorization: 'Bearer ' + token } : {};
}

export async function api(path: string, body?: unknown, signal?: AbortSignal) {
  const headers = await authHeaders();
  const response = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    signal: signal ?? AbortSignal.timeout(15000),
    headers: body === undefined ? headers : { ...headers, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const failure = new HttpError(response.status);
    const payload = await response.json().catch(() => null);
    if (payload?.error?.code)
      failure.message = payload.error.code + ' · ' + (payload.error.message ?? 'Request declined.');
    throw failure;
  }
  return response.status === 204 ? {} : response.json();
}

export type ModelOption = { provider: string; model: string; key: string };
export type Status = {
  replay: boolean;
  offline: boolean;
  model: string;
  provider: string;
  models: ModelOption[];
};
let status: Status = { replay: false, offline: false, model: '', provider: '', models: [] };
const subscribers = new Set<(s: Status) => void>();
let timer: ReturnType<typeof setTimeout>;
let polling: Promise<void> | undefined;
function publish(update: Partial<Status>) {
  status = { ...status, ...update };
  subscribers.forEach((fn) => fn(status));
}
export async function refreshAfterChange(update: Partial<Status>) {
  await polling;
  publish(update);
  await refreshStatus();
}
export function refreshStatus() {
  return (polling ??= (async () => {
    await Promise.allSettled([
      fetch('/v1/demo/mode', { signal: AbortSignal.timeout(4000) }).then(async (response) => {
        if (!response.ok) return;
        const mode = await response.json();
        publish({ replay: (mode.demo_mode ?? mode.mode) === 'replay' });
      }),
      api('/v1/demo/chaos').then(
        (chaos) => {
          const flag = chaos.llm_chaos_offline ?? chaos.offline;
          if (typeof flag === 'boolean') publish({ offline: flag });
        },
        () => undefined
      ),
      api('/r/v1/models').then(
        (m) => {
          const raw = Array.isArray(m.models) ? m.models : [];
          const models: ModelOption[] = raw
            .map((x) => {
              if (typeof x === 'string') return { provider: 'openai', model: x, key: 'openai/' + x };
              const model = x?.model ?? x?.id ?? x?.name ?? '';
              const provider = x?.provider ?? (model.includes('/') ? model.split('/')[0] : 'openai');
              return model ? { provider, model, key: provider + '/' + model } : null;
            })
            .filter(Boolean) as ModelOption[];
          const selectedEntry = raw.find((x) => x && typeof x === 'object' && x.selected);
          const chosen = m.active_model ?? m.selected_model ?? m.active ?? selectedEntry;
          const chosenModel =
            typeof chosen === 'string'
              ? chosen
              : (chosen?.model ?? chosen?.id ?? models[0]?.model ?? '');
          const chosenProvider =
            (typeof chosen === 'object' && chosen?.provider) ||
            models.find((o) => o.model === chosenModel)?.provider ||
            models[0]?.provider ||
            'openai';
          const flag =
            m.offline ?? m.chaos_offline ?? m.llm_chaos_offline ?? m.chaos_active ?? m.chaos;
          publish({
            models,
            model: chosenModel,
            provider: chosenProvider,
            offline: typeof flag === 'boolean' ? flag : status.offline,
          });
        },
        () => publish({ model: '', provider: '', models: [] })
      ),
    ]);
  })().finally(() => {
    polling = undefined;
    clearTimeout(timer);
    if (subscribers.size) timer = setTimeout(refreshStatus, 10000);
  }));
}
export function subscribeStatus(fn: (s: Status) => void) {
  subscribers.add(fn);
  fn(status);
  if (subscribers.size === 1) void refreshStatus();
  return () => {
    subscribers.delete(fn);
    if (!subscribers.size) clearTimeout(timer);
  };
}

export async function resolvePatientBaseUrl(origin = location.origin): Promise<string> {
  const pick = (...vals: unknown[]) =>
    vals.find((v): v is string => typeof v === 'string' && v.trim().length > 0)?.trim();
  const win = typeof window !== 'undefined' ? (window as any) : undefined;
  let configured = pick(
    win?.config?.openpacs?.publicPatientBaseUrl,
    win?.config?.openpacs?.PUBLIC_PATIENT_BASE_URL,
    win?.config?.openpacs?.patientBaseUrl,
    win?.__OPENPACS_CLINICIAN_CONFIG__?.PUBLIC_PATIENT_BASE_URL,
    win?.PUBLIC_PATIENT_BASE_URL
  );
  if (!configured && typeof fetch === 'function') {
    try {
      const r = await fetch('/openpacs-env.json', { cache: 'no-store' });
      if (r.ok) {
        const data = await r.json();
        configured = pick(data?.publicPatientBaseUrl, data?.PUBLIC_PATIENT_BASE_URL);
        if (configured && win?.config?.openpacs) {
          win.config.openpacs.publicPatientBaseUrl = configured;
          win.config.openpacs.PUBLIC_PATIENT_BASE_URL = configured;
        }
      }
    } catch {
      // DETERMINISTIC_FALLBACK: fall back to host port 3200 when /openpacs-env.json is unavailable.
    }
  }
  if (configured) return configured;
  const base = new URL(origin);
  base.port = '3200';
  return base.origin;
}

export function serializeMeasurements(items: any[]) {
  return items.flatMap((m) => {
    const isLengthTool = typeof m.tool === 'string' && /^length$/i.test(m.tool.trim());
    let value = typeof m.value === 'number' && Number.isFinite(m.value) ? m.value : undefined;
    if (value === undefined && isLengthTool && Array.isArray(m.world_points) && m.world_points.length === 2) {
      const [p1, p2] = m.world_points;
      if (Array.isArray(p1) && Array.isArray(p2) && p1.length >= 3 && p2.length >= 3) {
        value = Math.round(Math.hypot(p2[0] - p1[0], p2[1] - p1[1], p2[2] - p1[2]) * 100) / 100;
      }
    }
    const origin =
      m.origin === 'human' || m.origin === 'human_accepted' ? m.origin : 'agent_proposed';
    const accepted =
      typeof m.accepted === 'boolean' ? m.accepted : origin === 'human' || origin === 'human_accepted';
    if (value === undefined && accepted) {
      return [];
    }
    const unit = typeof m.unit === 'string' && m.unit.trim() ? m.unit.trim().slice(0, 16) : 'mm';
    const label = String(m.label || m.concept_name || m.tool || 'Measurement').trim().slice(0, 64) || 'Measurement';
    const out: Record<string, unknown> = {
      ...(typeof m.id === 'string' && m.id.trim() ? { id: m.id.trim().slice(0, 64) } : {}),
      label,
      value: value ?? 0,
      unit,
      origin,
      accepted,
    };
    if (typeof m.unit_code === 'string' && m.unit_code.trim()) out.unit_code = m.unit_code.trim().slice(0, 16);
    if (typeof m.tracking_id === 'string' && m.tracking_id.trim()) out.tracking_id = m.tracking_id.trim().slice(0, 64);
    if (typeof m.tracking_uid === 'string' && m.tracking_uid.trim()) out.tracking_uid = m.tracking_uid.trim();
    if (typeof m.referenced_sop_instance_uid === 'string' && m.referenced_sop_instance_uid.trim()) {
      out.referenced_sop_instance_uid = m.referenced_sop_instance_uid.trim();
      if (typeof m.referenced_sop_class_uid === 'string' && m.referenced_sop_class_uid.trim()) {
        out.referenced_sop_class_uid = m.referenced_sop_class_uid.trim();
      }
      if (Number.isInteger(m.frame_number) && m.frame_number >= 1) {
        out.frame_number = m.frame_number;
      }
    }
    return [out];
  });
}
