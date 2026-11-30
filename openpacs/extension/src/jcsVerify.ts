import {
  JOINT_COMMISSION_REPORT_TEMPLATE,
  formatCommunicationReceipt,
} from '../../apps/shared/clinical-strings';
import { api } from './api';

function canonical(value: any): string {
  if (typeof value === 'string' && /[\uD800-\uDFFF]/u.test(value))
    throw Error('Invalid Unicode in proof.');
  if (value === null || ['string', 'boolean'].includes(typeof value) || Number.isFinite(value))
    return JSON.stringify(value);
  if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
  if (value && Object.getPrototypeOf(value) === Object.prototype)
    return (
      '{' +
      Object.keys(value)
        .sort()
        .map((k) => canonical(k) + ':' + canonical(value[k]))
        .join(',') +
      '}'
    );
  throw Error('Unsupported proof value.');
}
const enc = new TextEncoder();
function base64url(bytes: Uint8Array) {
  let raw = '';
  for (const byte of bytes) raw += String.fromCharCode(byte);
  return btoa(raw).replace(/=/g, '').replace(/\+/g, '-').replace(/\//g, '_');
}
export async function verifyDetached(obj: any, jwk: any) {
  const { signature, ...unsigned } = obj;
  if (
    signature?.alg !== 'EdDSA' ||
    signature.kid !== jwk?.kid ||
    jwk.kty !== 'OKP' ||
    jwk.crv !== 'Ed25519' ||
    jwk.d ||
    (jwk.alg && jwk.alg !== 'EdDSA')
  )
    return false;
  const parts = String(signature.jws).split('.');
  const header = base64url(enc.encode(canonical({ alg: 'EdDSA', kid: jwk.kid })));
  if (parts.length !== 3 || parts[0] !== header || parts[1] !== '' || !/^[\w-]{86}$/.test(parts[2]))
    return false;
  const bytes = Uint8Array.from(atob(parts[2].replace(/-/g, '+').replace(/_/g, '/')), (ch) =>
    ch.charCodeAt(0)
  );
  if (base64url(bytes) !== parts[2]) return false;
  const key = await crypto.subtle.importKey('jwk', jwk, { name: 'Ed25519' }, false, ['verify']);
  return crypto.subtle.verify(
    { name: 'Ed25519' },
    key,
    bytes,
    enc.encode(header + '.' + base64url(enc.encode(canonical(unsigned))))
  );
}
export async function communicationDetail(
  threadId: string,
  requiredId?: string,
  signal?: AbortSignal
): Promise<{ sentence: string; ackId: string }> {
  const path = '/v1/threads/' + encodeURIComponent(threadId);
  const [backlog, thread] = await Promise.all([
    api(path + '/messages', undefined, signal),
    api(path, undefined, signal),
  ]);
  if (thread.thread_id !== threadId) throw Error('Active finding changed.');
  const rows = Array.isArray(backlog) ? backlog : (backlog.messages ?? []);
  const messages = rows.map((row) => row.envelope ?? row);
  const latestSafetyNetIndex = messages.map((m) => m.type === 'safety_net').lastIndexOf(true);
  const latestSafetyNet = latestSafetyNetIndex >= 0 ? messages[latestSafetyNetIndex] : undefined;
  const openCat1Gate = Array.isArray(thread.open_gates)
    ? thread.open_gates.find(
        (g) =>
          g?.gate_type === 'safety_net_ack' ||
          (g?.category === 1 && /ack/.test(String(g?.gate_type ?? '')))
      )
    : undefined;
  const expectedCat1AckId =
    typeof thread.cat1_ack_id === 'string' && thread.cat1_ack_id ? thread.cat1_ack_id : undefined;
  if (openCat1Gate && !requiredId && !expectedCat1AckId) return { sentence: '', ackId: '' };
  const candidateSlice =
    latestSafetyNetIndex >= 0 ? messages.slice(latestSafetyNetIndex + 1) : messages;
  const ack = [...candidateSlice]
    .reverse()
    .find(
      (m) =>
        m.thread_id === threadId &&
        m.type === 'status' &&
        m.body?.code === 'acknowledged' &&
        !/^rad_noted:/i.test(m.body.note ?? '') &&
        m.sender?.actor_type === 'human' &&
        m.authn &&
        ['ordering_provider', 'covering_provider'].includes(m.sender.role) &&
        (!requiredId || m.message_id === requiredId) &&
        (!expectedCat1AckId || m.message_id === expectedCat1AckId) &&
        (!latestSafetyNet ||
          !m.body?.target_message_id ||
          m.body.target_message_id === latestSafetyNet.message_id)
    );
  if (!ack) return { sentence: '', ackId: '' };
  const id = ack.message_id;
  const [proof, keys] = await Promise.all([
    api(
      '/ext/openpacs' + path + '/acknowledgment-identity/' + encodeURIComponent(id),
      undefined,
      signal
    ),
    api('/v1/jwks', undefined, signal),
  ]);
  const identityKeyId = window.config?.openpacs?.identityKeyId ?? keys.keys?.[0]?.kid;
  const eligible = keys.keys.filter((k) => k.kid === identityKeyId && !k.revoked_at);
  if (
    eligible.length !== 1 ||
    !(await verifyDetached(proof, eligible[0])) ||
    !(await verifyDetached(ack, eligible[0])) ||
    proof.thread_id !== threadId ||
    proof.ack_id !== id ||
    proof.message_id !== id ||
    proof.category !== thread.category ||
    ![1, 2, 3].includes(proof.category) ||
    !['MD', 'DO', 'PA', 'NP'].includes(proof.actor_credential) ||
    proof.actor_role !== ack.sender.role ||
    !proof.actor_display?.trim() ||
    proof.actor_display !== ack.body.actor_display ||
    proof.actor_credential !== ack.body.actor_credential ||
    (latestSafetyNet &&
      proof.target_message_id &&
      proof.target_message_id !== latestSafetyNet.message_id)
  )
    throw Error('Acknowledgment could not be verified.');
  const stamp = new Date(proof.acknowledged_at).toISOString();
  const slots = {
    cat: proof.category,
    name: proof.actor_display,
    credential: proof.actor_credential,
    role: proof.actor_role,
    time: stamp.slice(11, 19) + ' UTC',
    date: stamp.slice(0, 10),
    ack_id: id,
  };
  const sentence = formatCommunicationReceipt(slots);
  if (
    !JOINT_COMMISSION_REPORT_TEMPLATE.includes('{ack_id}') ||
    (proof.report_statement && sentence !== proof.report_statement)
  )
    throw Error('Communication statement differs from the signed acknowledgment.');
  return { sentence, ackId: id };
}
export async function communication(threadId: string, requiredId?: string, signal?: AbortSignal) {
  return (await communicationDetail(threadId, requiredId, signal)).sentence;
}
