import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import {
  HilumClient, HilumHttpError, base64UrlDecode, base64UrlEncode, canonicalize,
  canonicalizeBytes, generateEd25519KeyPair, generateNonce, signEnvelope,
  subjectHash, traceIdempotencyKey, verifyEnvelope,
} from "../src/index.ts";
import type {
  Ed25519PrivateJwk, Ed25519PublicJwk, SignedEnvelope, UnsignedEnvelope,
} from "../src/index.ts";

interface Vector {
  id: string;
  valid: boolean;
  public_jwk: Ed25519PublicJwk;
  private_jwk: Ed25519PrivateJwk;
  unsigned_envelope: UnsignedEnvelope;
  signed_envelope: SignedEnvelope;
  protected_header: Pick<SignedEnvelope["signature"], "alg" | "kid">;
  canonical_jcs_utf8: string;
  canonical_jcs_sha256: string;
  signing_input_ascii: string;
  subject_object?: unknown;
  expected_subject_hash?: string;
  trace_hashes?: string[];
  trigger_id?: string;
}

const { vectors } = JSON.parse(readFileSync(
  new URL("../../../protocol/v1/test-vectors.json", import.meta.url), "utf8",
)) as { vectors: Vector[] };
const syntheticToken = "synthetic";

for (const vector of vectors.slice(0, 5)) {
  test(vector.id, async () => {
    assert.equal(vector.valid, true);
    const payload = vector.unsigned_envelope;
    assert.deepEqual(canonicalizeBytes(payload), new TextEncoder().encode(vector.canonical_jcs_utf8));
    assert.equal(await subjectHash(payload), vector.canonical_jcs_sha256);
    const header64 = base64UrlEncode(canonicalizeBytes(vector.protected_header));
    const payload64 = base64UrlEncode(canonicalizeBytes(payload));
    assert.equal(header64 + "." + payload64, vector.signing_input_ascii);
    const signed = await signEnvelope(payload, vector.private_jwk);
    assert.deepEqual(signed, vector.signed_envelope);
    assert.equal(Object.hasOwn(payload, "signature"), false);
    assert.equal(await verifyEnvelope(vector.signed_envelope, vector.public_jwk), true);

    if ("subject_object" in vector) {
      assert.equal(await subjectHash(vector.subject_object), vector.expected_subject_hash);
    }
    if (vector.trace_hashes && vector.trigger_id) {
      assert.equal(await traceIdempotencyKey(vector.trace_hashes, vector.trigger_id), payload.idempotency_key);
    }
  });
}

test("vector-6 rejects a changed category", async () => {
  assert.deepEqual(vectors.map(vector => vector.id), [1, 2, 3, 4, 5, 6].map(n => "vector-" + n));
  const original = vectors[0].signed_envelope;
  const tampered = vectors[5];
  assert.equal(tampered.valid, false);
  assert.equal(original.body.category, 2);
  assert.equal(tampered.signed_envelope.body.category, 3);
  assert.deepEqual(tampered.signed_envelope.signature, original.signature);
  assert.equal(await verifyEnvelope(tampered.signed_envelope, tampered.public_jwk), false);
});

test("non-human provenance is rejected", async () => {
  const vector = vectors[1];
  for (const field of ["provenance", "draft_provenance"]) {
    await assert.rejects(signEnvelope({
      ...vector.unsigned_envelope, [field]: { kind: "agent_draft" },
    }, vector.private_jwk), /must omit provenance/);
  }
});

test("JCS rejects invalid JSON and preserves string bytes", () => {
  assert.equal(canonicalize({ "\uE000": "\u0001", "😀": 'é\b\t\n\f\r"\\' }),
    '{"😀":"é\\b\\t\\n\\f\\r\\"\\\\","\uE000":"\\u0001"}');
  for (const value of [NaN, Infinity, -Infinity, "\ud800", undefined, [, 1]]) {
    assert.throws(() => canonicalize(value), TypeError);
  }
});

test("base64url helpers, fresh keys, and nonce", async () => {
  const bytes = Uint8Array.from({ length: 256 }, (_, i) => i);
  assert.deepEqual(base64UrlDecode(base64UrlEncode(bytes)), bytes);
  assert.equal(base64UrlDecode(generateNonce()).length, 16);
  for (const value of ["AA=", "A", "AB", "\n", "++", "//"]) {
    assert.throws(() => base64UrlDecode(value));
  }
  const { privateJwk, publicJwk } = await generateEd25519KeyPair("synthetic");
  const signed = await signEnvelope(vectors[0].unsigned_envelope, privateJwk);
  assert.equal(await verifyEnvelope(signed, publicJwk), true);
  const [header64, , sig64] = signed.signature.jws.split(".");
  for (const jws of [
    header64 + "=.." + sig64,
    header64 + ".AA." + sig64,
    base64UrlEncode(canonicalizeBytes({ alg: "EdDSA", kid: "synthetic", extra: true })) + ".." + sig64,
  ]) {
    assert.equal(await verifyEnvelope({ ...signed, signature: { ...signed.signature, jws } }, publicJwk), false);
  }
  assert.equal(await verifyEnvelope(signed, { ...publicJwk, kid: "other" }), false);
  assert.equal(await verifyEnvelope(signed, { ...publicJwk, crv: "X25519" }), false);
  assert.equal(await verifyEnvelope(signed, { ...publicJwk, alg: "RS256" }), false);
  assert.equal(await verifyEnvelope(signed, { ...publicJwk, use: "enc" }), false);
  assert.equal(await verifyEnvelope(signed, { ...publicJwk, kid: null as unknown as string }), false);
  assert.equal(await verifyEnvelope(signed, privateJwk), false);
  assert.equal(await verifyEnvelope(signed, { ...publicJwk, alg: "EdDSA", use: "sig" }), true);
  const other = await generateEd25519KeyPair("other");
  await assert.rejects(signEnvelope(vectors[0].unsigned_envelope, { ...privateJwk, x: other.publicJwk.x }));
});

function signal(): { promise: Promise<void>; done: () => void } {
  let done!: () => void;
  const promise = new Promise<void>(resolve => { done = resolve; });
  return { promise, done };
}

test("HTTP sends serialize sequences only within each thread and audience", { timeout: 5_000 }, async () => {
  const { privateJwk, publicJwk } = await generateEd25519KeyPair("synthetic");
  const { sender, authn } = vectors[0].unsigned_envelope;
  const clinicalStarted = signal();
  const otherFinished = signal();
  const received = new Map<string, number[]>();
  const fetchImpl: typeof fetch = async (input, init) => {
    const signed = JSON.parse(String(init?.body)) as SignedEnvelope;
    assert.equal(new URL(String(input)).pathname, "/v1/threads/" + signed.thread_id + "/messages");
    assert.equal(init?.method, "POST");
    assert.equal(await verifyEnvelope(signed, publicJwk), true);
    const { thread_id, visibility, sequence } = signed;
    const key = [thread_id, visibility.scope, [...visibility.roles ?? []].sort().join(",")].join(":");
    const sequences = received.get(key) ?? [];
    received.set(key, sequences);
    if (key === "thread:clinical_only:" && sequence === 1) {
      clinicalStarted.done();
      await otherFinished.promise;
    }
    if (sequence !== sequences.length + 1) return Response.json({ code: "REPLAY" }, { status: 409 });
    sequences.push(sequence);
    return Response.json({ sequence }, { status: 201 });
  };
  const client = new HilumClient("https://relay.example", { privateJwk, sender, authn, fetchImpl });
  const first = client.sendMessage("thread", "status", {});
  await clinicalStarted.promise;
  const peers = Promise.all(Array.from({ length: 7 }, () => client.sendMessage("thread", "status", {})));
  try {
    await Promise.all([
      ...Array.from({ length: 4 }, () => client.sendMessage("thread", "status", {}, {
        visibility: { scope: "all_participants" },
      })),
      client.sendMessage("other-thread", "status", {}),
    ]);
  } finally {
    otherFinished.done();
  }
  await Promise.all([first, peers]);
  await Promise.all([
    client.sendMessage("thread", "status", {}, { visibility: {
      scope: "clinical_only", roles: ["radiologist", "ordering_provider"],
    } }),
    client.sendMessage("thread", "status", {}, { visibility: {
      scope: "clinical_only", roles: ["ordering_provider", "radiologist"],
    } }),
  ]);
  assert.deepEqual(received, new Map([
    ["thread:clinical_only:", [1, 2, 3, 4, 5, 6, 7, 8]],
    ["thread:all_participants:", [1, 2, 3, 4]],
    ["other-thread:clinical_only:", [1]],
    ["thread:clinical_only:ordering_provider,radiologist", [1, 2]],
  ]));
});

test("HTTP helpers use expected paths, JSON, and bearer auth", async () => {
  const requests: unknown[] = [];
  const fetchImpl: typeof fetch = async (input, init) => {
    const url = new URL(String(input));
    assert.equal(new Headers(init?.headers).get("Authorization"), "Bearer " + syntheticToken);
    requests.push([init?.method, url.pathname + url.search, init?.body ? JSON.parse(String(init.body)) : null]);
    if (url.pathname.endsWith("/revoke")) return new Response(null, { status: 204 });
    if (url.pathname.endsWith("/missing")) return Response.json({ code: "NOT_FOUND" }, { status: 404 });
    return Response.json({ ok: true });
  };
  const client = new HilumClient("https://relay.example/", { token: syntheticToken, fetchImpl });
  const envelope = vectors[0].signed_envelope;
  const thread = envelope.thread_id;
  assert.deepEqual(await client.healthz(), { ok: true });
  await client.readyz();
  await client.getAgentCard();
  await client.getJwks();
  await client.listAgents();
  await client.registerAgent({ name: "synthetic" });
  await client.createThread({ accession: "SYN & 1" });
  await client.listThreads({ accession: "SYN & 1" });
  await client.getThread(thread);
  await client.sendSignedEnvelope(thread, envelope);
  await client.sendA2a(envelope);
  await client.listMessages(thread, 0);
  await client.humanAction(thread, { action: "acknowledge" });
  await client.verifyAudit({ thread_id: thread, checkpoint_length: 0, checkpoint_head_hash: "abc" });
  await client.createEnrollment({ party_id: "party" });
  assert.equal(await client.revokeConsent("party/a"), null);
  await assert.rejects(client.sendSignedEnvelope("other", envelope), /thread_id/);
  await assert.rejects(client.getThread("missing"), error => error instanceof HilumHttpError && error.status === 404);
  assert.deepEqual(requests, [
    ["GET", "/healthz", null],
    ["GET", "/readyz", null],
    ["GET", "/.well-known/agent-card.json", null],
    ["GET", "/v1/jwks", null],
    ["GET", "/v1/directory/agents", null],
    ["POST", "/v1/directory/agents", { name: "synthetic" }],
    ["POST", "/v1/threads", { accession: "SYN & 1" }],
    ["GET", "/v1/threads?accession=SYN+%26+1", null],
    ["GET", "/v1/threads/" + thread, null],
    ["POST", "/v1/threads/" + thread + "/messages", envelope],
    ["POST", "/v1/a2a", {
      jsonrpc: "2.0",
      id: envelope.message_id,
      method: "message/send",
      params: {
        message: {
          parts: [
            {
              mediaType: "application/vnd.hilum.thread-message+json",
              data: envelope,
            },
          ],
        },
      },
    }],
    ["GET", "/v1/threads/" + thread + "/messages?after=0", null],
    ["POST", "/v1/human/actions", { action: "acknowledge", thread_id: thread }],
    ["GET", "/v1/audit/verify?thread_id=" + thread + "&checkpoint_length=0&checkpoint_head_hash=abc", null],
    ["POST", "/v1/enrollments", { party_id: "party" }],
    ["POST", "/v1/consents/party%2Fa/revoke", null],
    ["GET", "/v1/threads/missing", null],
  ]);
});

test("failed POST releases its sequence lock", async () => {
  const vector = vectors[0];
  const { sender, authn } = vector.unsigned_envelope;
  const sequences: number[] = [];
  const fetchImpl: typeof fetch = async (_input, init) => {
    sequences.push(JSON.parse(String(init?.body)).sequence);
    if (sequences.length === 1) throw new Error("synthetic timeout");
    return Response.json({ ok: true });
  };
  const client = new HilumClient("https://relay.example", { sender, authn, privateJwk: vector.private_jwk, fetchImpl });
  await assert.rejects(client.sendMessage("thread", "status", {}), /synthetic timeout/);
  assert.deepEqual(await client.sendMessage("thread", "status", {}), { ok: true });
  assert.deepEqual(sequences, [1, 2]);
});

test("WebSocket subscriptions authenticate in the first frame", async () => {
  const urls: string[] = [];
  class MockWebSocket extends EventTarget {
    readyState = 0;

    constructor(url: URL) {
      super();
      urls.push(String(url));
      queueMicrotask(() => {
        this.readyState = 1;
        this.dispatchEvent(new Event("open"));
      });
    }

    sentCount = 0;

    send(frame: string) {
      const parsed = JSON.parse(frame);
      if (this.sentCount === 0) {
        assert.deepEqual(parsed, { type: "auth", token: syntheticToken });
      } else {
        assert.equal(parsed.type, "subscribe");
      }
      this.sentCount += 1;
      if (this.sentCount === 1) {
        this.dispatchEvent(new MessageEvent("message", { data: '{"type":"event"}' }));
      }
      queueMicrotask(() => this.close());
    }

    close() {
      this.readyState = 3;
      this.dispatchEvent(new CloseEvent("close", { code: 1000 }));
    }
  }
  const client = new HilumClient("https://relay.example/base/", {
    token: syntheticToken, WebSocketImpl: MockWebSocket as unknown as typeof WebSocket,
  });
  assert.deepEqual(await Array.fromAsync(client.subscribeThread({ accession: "SYN 1", after: 0 })), [
    { type: "event" },
  ]);
  assert.deepEqual(await Array.fromAsync(client.subscribeRole()), [{ type: "event" }]);
  assert.deepEqual(urls, [
    "wss://relay.example/base/v1/ws?accession=SYN+1&after=0",
    "wss://relay.example/base/v1/ws/role",
  ]);
});
