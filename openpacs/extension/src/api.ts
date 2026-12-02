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

async function failure(response: Response) {
  const error = new HttpError(response.status);
  const payload = await response.json().catch(() => null);
  if (payload?.error?.code)
    error.message = payload.error.code + ' · ' + (payload.error.message ?? 'Request declined.');
  return error;
}

export type Method = 'GET' | 'POST' | 'PUT';
export async function api(path: string, body?: unknown, signal?: AbortSignal, method?: Method) {
  const headers = await authHeaders();
  const response = await fetch(path, {
    method: method ?? (body === undefined ? 'GET' : 'POST'),
    signal: signal ?? AbortSignal.timeout(15000),
    headers: body === undefined ? headers : { ...headers, 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await failure(response);
  return response.status === 204 ? {} : response.json();
}
export function apiPut(path: string, body: unknown, signal?: AbortSignal) {
  return api(path, body, signal, 'PUT');
}

export type StreamEvent = (event: string, data: any) => void;
function parseData(raw: string) {
  try {
    return JSON.parse(raw);
  } catch {
    return raw;
  }
}
/**
 * POST that accepts either a `text/event-stream` reply (`event: step` progress, then
 * `event: result`) or a plain JSON reply. Multi-step vision passes outlive the 15 s default,
 * so this carries its own longer deadline.
 */
export async function streamPost(
  path: string,
  body: unknown,
  onEvent: StreamEvent,
  timeoutMs = 27000,
  signal?: AbortSignal
): Promise<any> {
  const deadline = AbortSignal.timeout(timeoutMs);
  const anySignal = (AbortSignal as any).any as ((s: AbortSignal[]) => AbortSignal) | undefined;
  const combined = signal && anySignal ? anySignal([deadline, signal]) : deadline;
  const headers = await authHeaders();
  const response = await fetch(path, {
    method: 'POST',
    signal: combined,
    headers: {
      ...headers,
      'Content-Type': 'application/json',
      Accept: 'text/event-stream, application/json',
    },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await failure(response);
  const type = response.headers.get('Content-Type') ?? '';
  if (!type.includes('text/event-stream')) {
    const result = response.status === 204 ? {} : await response.json();
    onEvent('result', result);
    return result;
  }
  let result: any,
    done = false,
    buffer = '';
  const dispatch = (block: string) => {
    let event = 'message';
    const data: string[] = [];
    for (const line of block.split(/\r?\n/)) {
      if (!line || line.startsWith(':')) continue;
      const colon = line.indexOf(':');
      const name = colon < 0 ? line : line.slice(0, colon);
      const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '');
      if (name === 'event') event = value;
      else if (name === 'data') data.push(value);
    }
    if (!data.length) return;
    const payload = parseData(data.join('\n'));
    if (event === 'error') {
      const err = payload?.error ?? payload;
      throw Error(
        (err?.code ?? 'STREAM_ERROR') + ' · ' + (err?.message ?? 'The assistant stopped early.')
      );
    }
    onEvent(event, payload);
    if (event === 'result') {
      result = payload;
      done = true;
    }
  };
  const drain = (final = false) => {
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = final ? '' : (blocks.pop() ?? '');
    for (const block of blocks) if (block.trim()) dispatch(block);
  };
  const reader = response.body?.getReader();
  if (!reader) {
    buffer = await response.text();
    drain(true);
  } else {
    const decoder = new TextDecoder();
    try {
      while (!done) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });
        drain();
      }
      if (!done) {
        buffer += decoder.decode();
        drain(true);
      }
    } finally {
      void reader.cancel().catch(() => undefined);
    }
  }
  if (!done) throw Error('STREAM_INCOMPLETE · The assistant ended without a result.');
  return result;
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

type ThreadSocketEntry = {
  listeners: Set<() => void>;
  close: () => void;
};
const threadSockets = new Map<string, ThreadSocketEntry>();

/**
 * Shared real-time relay WebSocket (`/v1/ws`) subscription per thread. Emits a coalesced
 * wake-up whenever a committed thread event lands, so Report and CockpitSidebar react in
 * ~100ms without waiting for the fallback poll. Gated on `window.WebSocket` so unit tests
 * without a browser socket stay isolated.
 */
export function subscribeThreadEvents(threadId: string, onEvent: () => void): () => void {
  const WS = typeof window !== 'undefined' ? (window as { WebSocket?: typeof WebSocket }).WebSocket : undefined;
  if (!threadId || typeof WS !== 'function' || typeof location === 'undefined') {
    return () => undefined;
  }
  let entry = threadSockets.get(threadId);
  if (!entry) {
    const listeners = new Set<() => void>();
    let closed = false;
    let attempts = 0;
    let connectedBefore = false;
    let socket: WebSocket | undefined;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    let debounceTimer: ReturnType<typeof setTimeout> | undefined;
    const notifyAll = () => {
      clearTimeout(debounceTimer);
      debounceTimer = setTimeout(() => {
        if (closed) return;
        for (const fn of listeners) fn();
      }, 60);
    };
    const connect = async () => {
      if (closed) return;
      let token = '';
      try {
        const headers = await authHeaders();
        const raw = headers.Authorization ?? '';
        token = raw.startsWith('Bearer ') ? raw.slice(7).trim() : '';
      } catch {
        // DETERMINISTIC_FALLBACK: fall back to periodic polling when auth token is unavailable.
        token = '';
      }
      if (closed || !token) return;
      let url: URL;
      try {
        url = new URL('/v1/ws', location.href);
        url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
      } catch {
        // DETERMINISTIC_FALLBACK: non-HTTP origin relies on periodic polling.
        return;
      }
      let ws: WebSocket;
      try {
        ws = new WS(url.href);
      } catch {
        // DETERMINISTIC_FALLBACK: socket construction unavailable; periodic polling continues.
        return;
      }
      socket = ws;
      ws.onopen = () => {
        if (closed || socket !== ws) return;
        ws.send(JSON.stringify({ type: 'auth', token }));
        ws.send(JSON.stringify({ type: 'subscribe', thread_id: threadId }));
      };
      ws.onmessage = (event) => {
        if (closed || socket !== ws) return;
        let type: unknown;
        try {
          type = JSON.parse(String(event.data)).type;
        } catch {
          // DETERMINISTIC_FALLBACK: ignore malformed socket frames and let polling recover.
          return;
        }
        if (type === 'authenticated') {
          attempts = 0;
          if (connectedBefore) notifyAll();
          connectedBefore = true;
          return;
        }
        notifyAll();
      };
      ws.onerror = () => {
        // DETERMINISTIC_FALLBACK: socket errors trigger close/backoff while polling keeps running.
      };
      ws.onclose = (event) => {
        if (closed || socket !== ws) return;
        socket = undefined;
        if (event?.code === 4401 || event?.code === 4403) return;
        const delay = Math.min(2000 * 2 ** attempts, 15000);
        attempts++;
        reconnectTimer = setTimeout(() => {
          void connect();
        }, delay);
      };
    };
    entry = {
      listeners,
      close() {
        closed = true;
        clearTimeout(reconnectTimer);
        clearTimeout(debounceTimer);
        if (socket) {
          socket.onopen = null;
          socket.onmessage = null;
          socket.onerror = null;
          socket.onclose = null;
          socket.close();
          socket = undefined;
        }
      },
    };
    threadSockets.set(threadId, entry);
    void connect();
  }
  entry.listeners.add(onEvent);
  const current = entry;
  return () => {
    current.listeners.delete(onEvent);
    if (current.listeners.size === 0 && threadSockets.get(threadId) === current) {
      threadSockets.delete(threadId);
      current.close();
    }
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

/**
 * DICOM UID as accepted by the radiologist service: dot-separated numeric components without
 * leading zeros, at most 64 characters.
 */
export function isDicomUid(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    value.length <= 64 &&
    /^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))+$/.test(value)
  );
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
    const uid = (value: unknown) => (typeof value === 'string' ? value.trim() : '');
    if (isDicomUid(uid(m.tracking_uid))) out.tracking_uid = uid(m.tracking_uid);
    // A SOP Class UID or frame is only meaningful with a valid SOP Instance UID; an invalid
    // instance drops the whole image reference instead of sending a partial one.
    if (isDicomUid(uid(m.referenced_sop_instance_uid))) {
      out.referenced_sop_instance_uid = uid(m.referenced_sop_instance_uid);
      if (isDicomUid(uid(m.referenced_sop_class_uid))) {
        out.referenced_sop_class_uid = uid(m.referenced_sop_class_uid);
      }
      if (Number.isInteger(m.frame_number) && m.frame_number >= 1 && m.frame_number <= 2147483647) {
        out.frame_number = m.frame_number;
      }
    }
    return [out];
  });
}
