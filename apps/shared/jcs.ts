// SPDX-License-Identifier: Apache-2.0
// RFC 8785 JSON Canonicalization Scheme (JCS), SHA-256 subject_hash, and Ed25519 detached JWS verification.

export type JsonValue =
  | null
  | boolean
  | number
  | string
  | JsonValue[]
  | { readonly [key: string]: JsonValue | undefined };

function compareUtf16CodeUnits(a: string, b: string): number {
  const len = Math.min(a.length, b.length);
  for (let i = 0; i < len; i += 1) {
    const diff = a.charCodeAt(i) - b.charCodeAt(i);
    if (diff !== 0) {
      return diff;
    }
  }
  return a.length - b.length;
}

export function canonicalizeJcs(value: unknown): string {
  if (value === null || typeof value === "boolean") {
    return JSON.stringify(value);
  }
  if (typeof value === "number") {
    if (!Number.isFinite(value)) {
      throw new TypeError("RFC 8785 JCS forbids NaN and Infinity");
    }
    if (Object.is(value, -0)) {
      return "0";
    }
    return JSON.stringify(value);
  }
  if (typeof value === "string") {
    if (/[\uD800-\uDFFF]/u.test(value)) throw new TypeError("JCS strings must contain valid Unicode");
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    const items = value.map((item) => canonicalizeJcs(item === undefined ? null : item));
    return `[${items.join(",")}]`;
  }
  if (typeof value === "object") {
    const record = value as Record<string, unknown>;
    const keys = Object.keys(record)
      .filter((k) => record[k] !== undefined)
      .sort(compareUtf16CodeUnits);
    const props = keys.map((k) => `${canonicalizeJcs(k)}:${canonicalizeJcs(record[k])}`);
    return `{${props.join(",")}}`;
  }
  throw new TypeError(`Unsupported JCS value type: ${typeof value}`);
}

export function utf8Bytes(text: string): Uint8Array {
  return new TextEncoder().encode(text);
}

export function bytesToHex(bytes: Uint8Array): string {
  let out = "";
  for (let i = 0; i < bytes.length; i += 1) {
    out += bytes[i].toString(16).padStart(2, "0");
  }
  return out;
}

export function base64UrlEncode(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  const b64 = btoa(binary);
  return b64.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
}

export function base64UrlDecode(input: string): Uint8Array {
  const normalized = input.replace(/-/g, "+").replace(/_/g, "/");
  const padLen = (4 - (normalized.length % 4)) % 4;
  const padded = normalized + "=".repeat(padLen);
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    out[i] = binary.charCodeAt(i);
  }
  return out;
}

export async function sha256Hex(input: string | Uint8Array): Promise<string> {
  const data = typeof input === "string" ? utf8Bytes(input) : input;
  const buf = new ArrayBuffer(data.byteLength);
  new Uint8Array(buf).set(data);
  const digest = await globalThis.crypto.subtle.digest("SHA-256", buf);
  return bytesToHex(new Uint8Array(digest));
}

export async function computeSubjectHash(subject: unknown): Promise<string> {
  return sha256Hex(canonicalizeJcs(subject));
}

export interface Ed25519PublicJwk {
  readonly kty: "OKP";
  readonly crv: "Ed25519";
  readonly kid: string;
  readonly x: string;
  readonly alg?: string;
  readonly use?: string;
}

export interface SignedEnvelopeLike {
  readonly sender?: { readonly actor_type?: string };
  readonly signature?: {
    readonly alg: string;
    readonly kid: string;
    readonly jws: string;
  };
  readonly [key: string]: unknown;
}

export async function verifyDetachedEd25519Jws(
  envelope: SignedEnvelopeLike,
  publicJwk: Ed25519PublicJwk,
): Promise<boolean> {
  try {
    const { signature: sig, ...unsigned } = envelope;
    if (!sig || sig.alg !== "EdDSA" || typeof sig.kid !== "string" || !sig.kid || sig.kid !== publicJwk.kid) {
      return false;
    }
    if (
      publicJwk.kty !== "OKP" || publicJwk.crv !== "Ed25519" || "d" in publicJwk ||
      (publicJwk.alg !== undefined && publicJwk.alg !== "EdDSA") ||
      (publicJwk.use !== undefined && publicJwk.use !== "sig")
    ) {
      return false;
    }
    if (unsigned.sender?.actor_type !== "human" &&
        (Object.hasOwn(unsigned, "provenance") || Object.hasOwn(unsigned, "draft_provenance"))) {
      return false;
    }
    const parts = sig.jws.split(".");
    if (parts.length !== 3 || parts[1] !== "") {
      return false;
    }
    const [headerB64, , sigB64] = parts;
    if (headerB64 !== base64UrlEncode(utf8Bytes(canonicalizeJcs({ alg: sig.alg, kid: sig.kid })))) {
      return false;
    }

    const canonicalUnsigned = canonicalizeJcs(unsigned);
    const payloadB64 = base64UrlEncode(utf8Bytes(canonicalUnsigned));
    const signingInput = utf8Bytes(`${headerB64}.${payloadB64}`);
    const sigBytes = base64UrlDecode(sigB64);
    if (sigBytes.byteLength !== 64 || base64UrlEncode(sigBytes) !== sigB64) {
      return false;
    }

    const key = await globalThis.crypto.subtle.importKey(
      "jwk",
      publicJwk,
      { name: "Ed25519" },
      false,
      ["verify"],
    );

    const sigBuf = new ArrayBuffer(sigBytes.byteLength);
    new Uint8Array(sigBuf).set(sigBytes);
    const msgBuf = new ArrayBuffer(signingInput.byteLength);
    new Uint8Array(msgBuf).set(signingInput);

    return await globalThis.crypto.subtle.verify({ name: "Ed25519" }, key, sigBuf, msgBuf);
  } catch {
    return false;
  }
}
