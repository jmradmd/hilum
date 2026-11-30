import { generateNonce, signEnvelope } from "./crypto.ts";
import type { HilumJwk } from "./crypto.ts";
import { canonicalize } from "./jcs.ts";
import type {
  Acknowledgment, Authn, DraftProvenance, JsonObject, JsonValue, MessageType,
  Sender, SignedEnvelope, Thread, UnsignedEnvelope, Visibility,
} from "./types.ts";

export interface HilumClientOptions {
  token?: string;
  privateJwk?: HilumJwk;
  sender?: Sender;
  authn?: Authn;
  fetchImpl?: typeof fetch;
  WebSocketImpl?: typeof WebSocket;
  websocketAuthTimeoutMs?: number;
}

export interface SendMessageOptions {
  visibility?: Visibility;
  in_reply_to?: string;
  idempotency_key?: string;
  ack?: Acknowledgment;
  provenance?: DraftProvenance;
}

type Query = Record<string, string | number | undefined>;

export class HilumHttpError extends Error {
  readonly response: Response;

  constructor(response: Response) {
    super(`Hilum request failed with HTTP ${response.status}`);
    this.name = "HilumHttpError";
    this.response = response;
  }

  get status(): number {
    return this.response.status;
  }
}

export class HilumClient {
  private readonly baseUrl: string;
  private readonly options: HilumClientOptions;
  private readonly fetchImpl: typeof fetch;
  private readonly sequences = new Map<string, number>();
  private readonly sequenceLocks = new Map<string, Promise<void>>();

  constructor(baseUrl: string, options: HilumClientOptions = {}) {
    const url = new URL(baseUrl);
    if (!["http:", "https:"].includes(url.protocol) || url.search || url.hash) {
      throw new TypeError("Expected an HTTP(S) relay base URL without a query or fragment");
    }
    this.baseUrl = url.href.replace(/\/+$/, "");
    this.options = {
      ...options,
      sender: options.sender && { ...options.sender },
      authn: options.authn && { ...options.authn },
      privateJwk: options.privateJwk && { ...options.privateJwk },
    };
    this.fetchImpl = options.fetchImpl ?? globalThis.fetch.bind(globalThis);
  }

  private url(path: string, query: Query = {}): URL {
    const url = new URL(this.baseUrl + path);
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined) url.searchParams.set(key, String(value));
    }
    return url;
  }

  private async request<T>(
    method: string, path: string, query?: Query, body?: JsonObject | SignedEnvelope,
  ): Promise<T> {
    const headers = new Headers();
    if (this.options.token !== undefined) headers.set("Authorization", "Bearer " + this.options.token);
    if (body !== undefined) headers.set("Content-Type", "application/json");
    const response = await this.fetchImpl(this.url(path, query), {
      method,
      headers,
      redirect: "error",
      body: body === undefined ? undefined : canonicalize(body),
    });
    if (!response.ok) throw new HilumHttpError(response);
    const text = await response.text();
    return (text ? JSON.parse(text) : null) as T;
  }

  private threadPath(threadId: string): string {
    return "/v1/threads/" + encodeURIComponent(threadId);
  }

  healthz(): Promise<JsonObject> {
    return this.request("GET", "/healthz");
  }

  readyz(): Promise<JsonObject> {
    return this.request("GET", "/readyz");
  }

  getAgentCard(): Promise<JsonObject> {
    return this.request("GET", "/.well-known/agent-card.json");
  }

  getJwks(): Promise<{ keys: HilumJwk[] }> {
    return this.request("GET", "/v1/jwks");
  }

  listAgents(): Promise<JsonValue> {
    return this.request("GET", "/v1/directory/agents");
  }

  registerAgent(registration: JsonObject): Promise<JsonObject> {
    return this.request("POST", "/v1/directory/agents", undefined, registration);
  }

  createThread(thread: JsonObject): Promise<Thread> {
    return this.request("POST", "/v1/threads", undefined, thread);
  }

  listThreads(filters: {
    accession?: string;
    participant_id?: string;
    state?: string;
    patient_ref?: string;
  } = {}): Promise<JsonValue> {
    return this.request("GET", "/v1/threads", filters);
  }

  getThread(threadId: string): Promise<Thread> {
    return this.request("GET", this.threadPath(threadId));
  }

  /** Share a client among concurrent sends by the same sender. */
  async sendMessage(
    threadId: string, messageType: MessageType, body: JsonObject, options: SendMessageOptions = {},
  ): Promise<JsonObject> {
    const { privateJwk, sender, authn } = this.options;
    if (!privateJwk || !sender || !authn) throw new TypeError("sendMessage requires a privateJwk, sender, and authn");
    const { visibility = { scope: "clinical_only" }, in_reply_to, idempotency_key, ack, provenance } = options;
    const roles = visibility.roles;
    const audience = visibility.scope + (roles?.length ? ":" + [...roles].sort().join(",") : "");
    const key = JSON.stringify([threadId, audience]);
    const messageId = globalThis.crypto.randomUUID();
    const fields = JSON.parse(canonicalize({
      contract_version: "1.1.0",
      message_id: messageId,
      thread_id: threadId,
      type: messageType,
      sender,
      authn,
      visibility,
      idempotency_key: idempotency_key ?? messageId,
      body,
      ...(in_reply_to === undefined ? {} : { in_reply_to }),
      ...(ack === undefined ? {} : { ack }),
      ...(provenance === undefined ? {} : { provenance }),
    })) as Omit<UnsignedEnvelope, "sequence" | "nonce" | "created_at">;

    const previous = this.sequenceLocks.get(key);
    let release!: () => void;
    const current = new Promise<void>(resolve => { release = resolve; });
    this.sequenceLocks.set(key, current);
    await previous;
    try {
      const sequence = (this.sequences.get(key) ?? 0) + 1;
      const signed = await signEnvelope({
        ...fields, sequence, nonce: generateNonce(), created_at: new Date().toISOString(),
      }, privateJwk);
      // A response may be lost after the relay has accepted the sequence.
      this.sequences.set(key, sequence);
      return await this.sendSignedEnvelope(threadId, signed);
    } finally {
      release();
      if (this.sequenceLocks.get(key) === current) this.sequenceLocks.delete(key);
    }
  }

  /** Callers supplying pre-signed envelopes manage their sequences. */
  async sendSignedEnvelope(threadId: string, envelope: SignedEnvelope): Promise<JsonObject> {
    if (envelope.thread_id !== threadId) throw new TypeError("Envelope thread_id does not match the request");
    return this.request("POST", this.threadPath(threadId) + "/messages", undefined, envelope);
  }

  sendA2a(envelope: SignedEnvelope, requestId?: string): Promise<JsonObject> {
    return this.request("POST", "/v1/a2a", undefined, {
      jsonrpc: "2.0",
      id: requestId ?? envelope.message_id,
      method: "message/send",
      params: {
        message: {
          parts: [
            {
              mediaType: "application/vnd.hilum.thread-message+json",
              data: envelope as unknown as JsonObject,
            },
          ],
        },
      },
    });
  }

  listMessages(threadId: string, after?: string | number): Promise<JsonValue> {
    return this.request("GET", this.threadPath(threadId) + "/messages", { after });
  }

  humanAction(threadId: string, action: JsonObject): Promise<JsonObject> {
    return this.request("POST", "/v1/human/actions", undefined, { ...action, thread_id: threadId });
  }

  verifyAudit(checkpoint: {
    thread_id?: string;
    checkpoint_length?: number;
    checkpoint_head_hash?: string;
  } = {}): Promise<JsonObject> {
    return this.request("GET", "/v1/audit/verify", checkpoint);
  }

  createEnrollment(enrollment: JsonObject): Promise<JsonObject> {
    return this.request("POST", "/v1/enrollments", undefined, enrollment);
  }

  revokeConsent(partyId: string): Promise<JsonObject | null> {
    return this.request("POST", "/v1/consents/" + encodeURIComponent(partyId) + "/revoke");
  }

  subscribeThread(filters: {
    thread_id?: string;
    accession?: string;
    after?: string | number;
  } = {}): AsyncGenerator<JsonValue> {
    return this.subscribe("/v1/ws", filters, true);
  }

  subscribeRole(): AsyncGenerator<JsonValue> {
    return this.subscribe("/v1/ws/role", undefined, false);
  }

  private async *subscribe(path: string, query?: Query, sendSubscribeFrame = false): AsyncGenerator<JsonValue> {
    const { token, WebSocketImpl = globalThis.WebSocket, websocketAuthTimeoutMs = 10_000 } = this.options;
    if (!token) throw new TypeError("A token is required for WebSocket authentication");
    const url = this.url(path, query);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocketImpl(url);
    const frames: string[] = [];
    let wake: (() => void) | undefined;
    let finished = false;
    let failure: Error | undefined;
    const finish = (error?: Error) => {
      if (finished) return;
      finished = true;
      failure = error;
      clearTimeout(timer);
      wake?.();
    };
    const timer = setTimeout(() => finish(new Error("WebSocket authentication timed out")), websocketAuthTimeoutMs);
    const open = () => {
      if (finished) return;
      try {
        socket.send(JSON.stringify({ type: "auth", token }));
        if (sendSubscribeFrame && query) {
          const defined = Object.fromEntries(Object.entries(query).filter(([, value]) => value !== undefined));
          if (Object.keys(defined).length > 0) {
            socket.send(JSON.stringify({ type: "subscribe", ...defined }));
          }
        }
        clearTimeout(timer);
      } catch {
        finish(new Error("WebSocket authentication frame could not be sent"));
      }
    };
    const message = (event: MessageEvent) => {
      if (finished) return;
      if (typeof event.data !== "string") {
        finish(new Error("Expected a JSON WebSocket text frame"));
        return;
      }
      frames.push(event.data);
      wake?.();
    };
    const error = () => finish(new Error("Hilum WebSocket error"));
    const close = (event: CloseEvent) => {
      const normal = event.code === 1000 || event.code === 1001;
      finish(normal ? undefined : new Error(`Hilum WebSocket closed with code ${event.code}`));
    };
    socket.addEventListener("open", open, { once: true });
    socket.addEventListener("message", message);
    socket.addEventListener("error", error);
    socket.addEventListener("close", close);

    try {
      while (true) {
        const frame = frames.shift();
        if (frame !== undefined) {
          yield JSON.parse(frame) as JsonValue;
        } else if (finished) {
          if (failure) throw failure;
          return;
        } else {
          await new Promise<void>(resolve => { wake = resolve; });
          wake = undefined;
        }
      }
    } finally {
      clearTimeout(timer);
      socket.removeEventListener("open", open);
      socket.removeEventListener("message", message);
      socket.removeEventListener("error", error);
      socket.removeEventListener("close", close);
      if (socket.readyState < 2) socket.close();
    }
  }
}
