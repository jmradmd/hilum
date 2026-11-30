import { canonicalize, canonicalizeBytes } from "./jcs.ts";
import type { SignedEnvelope, UnsignedEnvelope } from "./types.ts";

export interface HilumJwk extends JsonWebKey {
  kid?: string;
}

export interface Ed25519PublicJwk extends HilumJwk {
  kty: "OKP";
  crv: "Ed25519";
  x: string;
}

export interface Ed25519PrivateJwk extends Ed25519PublicJwk {
  kid: string;
  d: string;
}

export function base64UrlEncode(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

export function base64UrlDecode(value: string): Uint8Array {
  if (typeof value !== "string" || /[^A-Za-z0-9_-]/.test(value) || value.length % 4 === 1) {
    throw new TypeError("Invalid unpadded base64url");
  }
  const binary = atob(value.replaceAll("-", "+").replaceAll("_", "/"));
  const bytes = Uint8Array.from(binary, char => char.charCodeAt(0));
  if (base64UrlEncode(bytes) !== value) throw new TypeError("Noncanonical base64url");
  return bytes;
}

function checkPublicJwk(jwk: JsonWebKey): asserts jwk is Ed25519PublicJwk {
  if (jwk.kty !== "OKP" || jwk.crv !== "Ed25519" || typeof jwk.x !== "string"
    || base64UrlDecode(jwk.x).length !== 32) {
    throw new TypeError("Expected an Ed25519 OKP JWK");
  }
}

export async function importEd25519PublicJwk(jwk: JsonWebKey): Promise<CryptoKey> {
  checkPublicJwk(jwk);
  if (Object.hasOwn(jwk, "d")) throw new TypeError("Expected a public JWK");
  return globalThis.crypto.subtle.importKey("jwk", jwk, "Ed25519", false, ["verify"]);
}

export async function importEd25519PrivateJwk(jwk: JsonWebKey): Promise<CryptoKey> {
  checkPublicJwk(jwk);
  if (typeof jwk.d !== "string" || base64UrlDecode(jwk.d).length !== 32) {
    throw new TypeError("Expected an Ed25519 private seed");
  }
  return globalThis.crypto.subtle.importKey("jwk", jwk, "Ed25519", false, ["sign"]);
}

export async function generateEd25519KeyPair(kid: string): Promise<{
  publicJwk: Ed25519PublicJwk;
  privateJwk: Ed25519PrivateJwk;
}> {
  if (typeof kid !== "string" || !kid) throw new TypeError("A nonempty kid is required");
  const subtle = globalThis.crypto.subtle;
  const keypair = await subtle.generateKey("Ed25519", true, ["sign", "verify"]) as CryptoKeyPair;
  const [publicJwk, privateJwk] = await Promise.all([
    subtle.exportKey("jwk", keypair.publicKey),
    subtle.exportKey("jwk", keypair.privateKey),
  ]);
  checkPublicJwk(publicJwk);
  if (typeof privateJwk.d !== "string") throw new TypeError("Missing Ed25519 private seed");
  const publicFields: Ed25519PublicJwk = { kty: "OKP", crv: "Ed25519", kid, x: publicJwk.x };
  return {
    publicJwk: publicFields,
    privateJwk: { ...publicFields, kid, d: privateJwk.d },
  };
}

function checkProvenance(envelope: UnsignedEnvelope): void {
  if (envelope.sender.actor_type !== "human"
    && (Object.hasOwn(envelope, "provenance") || Object.hasOwn(envelope, "draft_provenance"))) {
    throw new TypeError("Non-human envelopes must omit provenance and draft_provenance");
  }
}

export async function signEnvelope(
  unsignedEnvelope: UnsignedEnvelope, privateJwk: HilumJwk,
): Promise<SignedEnvelope> {
  if (Object.hasOwn(unsignedEnvelope, "signature")) throw new TypeError("Expected an unsigned envelope");
  checkProvenance(unsignedEnvelope);
  const kid = privateJwk.kid;
  if (typeof kid !== "string" || !kid) throw new TypeError("A nonempty kid is required");
  const header = { alg: "EdDSA", kid } as const;
  const header64 = base64UrlEncode(canonicalizeBytes(header));
  const payload = canonicalize(unsignedEnvelope);
  const encoder = new TextEncoder();
  const payload64 = base64UrlEncode(encoder.encode(payload));
  const key = await importEd25519PrivateJwk(privateJwk);
  const input = encoder.encode(header64 + "." + payload64);
  const signature = await globalThis.crypto.subtle.sign("Ed25519", key, input);
  const sig64 = base64UrlEncode(new Uint8Array(signature));
  // Snapshot the payload before WebCrypto yields so the returned object matches the signature.
  return { ...JSON.parse(payload) as UnsignedEnvelope, signature: { ...header, jws: header64 + ".." + sig64 } };
}

export async function verifyEnvelope(signedEnvelope: SignedEnvelope, publicJwk: HilumJwk): Promise<boolean> {
  try {
    const { signature, ...payload } = signedEnvelope;
    checkProvenance(payload);
    const { alg, kid, jws } = signature;
    if (Object.keys(signature).length !== 3 || !Object.hasOwn(signature, "alg")
      || !Object.hasOwn(signature, "kid") || !Object.hasOwn(signature, "jws")
      || alg !== "EdDSA" || typeof kid !== "string" || !kid
      || (publicJwk.kid !== undefined && publicJwk.kid !== kid)) return false;

    const parts = jws.split(".");
    if (parts.length !== 3 || parts[1] !== "") return false;
    const [header64, , sig64] = parts;
    if (header64 !== base64UrlEncode(canonicalizeBytes({ alg, kid }))) return false;
    const signatureBytes = new Uint8Array(base64UrlDecode(sig64));
    const payload64 = base64UrlEncode(canonicalizeBytes(payload));
    const input = new TextEncoder().encode(header64 + "." + payload64);
    const key = await importEd25519PublicJwk(publicJwk);
    return await globalThis.crypto.subtle.verify("Ed25519", key, signatureBytes, input);
  } catch {
    return false;
  }
}

export async function subjectHash(obj: unknown): Promise<string> {
  const digest = await globalThis.crypto.subtle.digest("SHA-256", new Uint8Array(canonicalizeBytes(obj)));
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
}

export async function traceIdempotencyKey(traceHashes: string[], triggerId: string): Promise<string> {
  return "tr:" + (await subjectHash(traceHashes)).slice(0, 32) + ":" + triggerId.slice(0, 16);
}

export function generateNonce(): string {
  return base64UrlEncode(globalThis.crypto.getRandomValues(new Uint8Array(16)));
}
