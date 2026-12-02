import {
  CLINICAL_STRINGS,
  JOINT_COMMISSION_REPORT_TEMPLATE,
  formatClinicalString,
  formatCommunicationReceipt,
} from '../../apps/shared/clinical-strings';
import { api, HttpError } from './api';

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
const accountableCredentials = ['MD', 'DO', 'PA', 'NP'];

async function directoryAgents(signal?: AbortSignal): Promise<any[]> {
  const directory = await api('/v1/directory/agents', undefined, signal);
  return Array.isArray(directory?.agents) ? directory.agents : [];
}

/**
 * Selects the identity signing key id from the active JWKS registry.
 * Uses the configured `identityKeyId` when pinned; otherwise excludes registered agent kids
 * from `/v1/directory/agents` so an agent key can never spoof the identity key while
 * ephemeral JWKS keys at index 0 continue to verify cleanly.
 */
async function resolveIdentityKeyId(
  registry: any[],
  signal?: AbortSignal,
  agents?: any[]
): Promise<string | undefined> {
  const pinned = window.config?.openpacs?.identityKeyId;
  if (pinned) return pinned;
  if (!agents) {
    try {
      agents = await directoryAgents(signal);
    } catch (err) {
      if (!(err instanceof HttpError && [404, 405].includes(err.status))) throw err;
      agents = [];
    }
  }
  const agentKids = new Set(agents.map((a) => a?.kid));
  return registry.find((k) => !agentKids.has(k.kid))?.kid;
}

export type VerifiedAcknowledgment = {
  sentence: string;
  ackId: string;
  actorDisplay: string;
  actorCredential: string;
  actorRole: string;
  acknowledgedAt: string;
};
const EMPTY_ACKNOWLEDGMENT: VerifiedAcknowledgment = {
  sentence: '',
  ackId: '',
  actorDisplay: '',
  actorCredential: '',
  actorRole: '',
  acknowledgedAt: '',
};

export async function communicationReceiptDetail(
  threadId: string,
  requiredId?: string,
  signal?: AbortSignal
): Promise<VerifiedAcknowledgment> {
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
  if (openCat1Gate && !requiredId && !expectedCat1AckId) return { ...EMPTY_ACKNOWLEDGMENT };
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
  if (!ack) return { ...EMPTY_ACKNOWLEDGMENT };
  const id = ack.message_id;
  const [proof, keys] = await Promise.all([
    api(
      '/ext/openpacs' + path + '/acknowledgment-identity/' + encodeURIComponent(id),
      undefined,
      signal
    ),
    api('/v1/jwks', undefined, signal),
  ]);
  const registry = (Array.isArray(keys?.keys) ? keys.keys : []).filter(
    (k) => k && !k.revoked_at && !k.d
  );
  const identityKeyId = await resolveIdentityKeyId(registry, signal);
  const eligible = registry.filter((k) => k.kid === identityKeyId);
  if (
    eligible.length !== 1 ||
    !(await verifyDetached(proof, eligible[0])) ||
    !(await verifyDetached(ack, eligible[0])) ||
    proof.thread_id !== threadId ||
    proof.ack_id !== id ||
    proof.message_id !== id ||
    proof.category !== thread.category ||
    ![1, 2, 3].includes(proof.category) ||
    !accountableCredentials.includes(proof.actor_credential) ||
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
  return {
    sentence,
    ackId: id,
    actorDisplay: proof.actor_display.trim(),
    actorCredential: proof.actor_credential,
    actorRole: proof.actor_role,
    acknowledgedAt: stamp,
  };
}

export async function communicationDetail(
  threadId: string,
  requiredId?: string,
  signal?: AbortSignal
): Promise<{ sentence: string; ackId: string }> {
  const { sentence, ackId } = await communicationReceiptDetail(threadId, requiredId, signal);
  return { sentence, ackId };
}
export async function communication(threadId: string, requiredId?: string, signal?: AbortSignal) {
  return (await communicationDetail(threadId, requiredId, signal)).sentence;
}

export const COMMUNICATION_TIMELINE_TEMPLATE = CLINICAL_STRINGS.communication_timeline_template;
export const VERBAL_CONSULT_REPORT_TEMPLATE = CLINICAL_STRINGS.verbal_consult_report_template;
export type CommunicationEvent = {
  kind: 'outreach' | 'reminder' | 'escalated' | 'safety_net' | 'acknowledged' | 'result_communicated';
  message_id: string;
  at: string;
  minutes_after_outreach: number | null;
  role: string;
  actor: string;
};
export type CommunicationTimeline = {
  /** Preferred report text: the timeline summary, the verbal consult line, or both. */
  text: string;
  timeline: string;
  verbalConsult: string;
  /** Message IDs of every signed envelope the summary was built from. */
  refs: string[];
  events: CommunicationEvent[];
};
const clinicianRoles = ['ordering_provider', 'covering_provider'];
const timelineStatus = ['acknowledged', 'result_communicated', 'reminder', 'escalated'];
const roleText = (role: string) => String(role || 'clinician').replaceAll('_', ' ');
function stamp(value: unknown) {
  const at = new Date(String(value ?? ''));
  if (Number.isNaN(at.getTime())) throw Error('Communication record has an invalid timestamp.');
  const iso = at.toISOString();
  return { ms: at.getTime(), iso, time: iso.slice(11, 16) + ' UTC', date: iso.slice(0, 10) };
}
function delay(minutes: number) {
  if (minutes < 120) return '+' + minutes + ' min';
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return '+' + hours + ' h ' + (minutes % 60) + ' min';
  return '+' + Math.floor(hours / 24) + ' d ' + (hours % 24) + ' h';
}
/**
 * Builds the report communication summary from signed thread envelopes only (never from chat
 * text). Every finding, acknowledgment, read-back, reminder, escalation and safety-net envelope
 * must carry a valid detached Ed25519 signature from a current registry key, and human
 * envelopes must be signed by the identity key, or the whole summary is refused.
 */
export async function verifiedCommunicationTimeline(
  threadId: string,
  signal?: AbortSignal
): Promise<CommunicationTimeline> {
  if (!threadId) throw Error('No active finding.');
  const path = '/v1/threads/' + encodeURIComponent(threadId);
  const [backlog, thread, keys] = await Promise.all([
    api(path + '/messages', undefined, signal),
    api(path, undefined, signal),
    api('/v1/jwks', undefined, signal),
  ]);
  if (thread?.thread_id !== threadId) throw Error('Active finding changed.');
  const rows = Array.isArray(backlog) ? backlog : (backlog?.messages ?? []);
  const relevant = rows
    .map((row) => row?.envelope ?? row)
    .filter(
      (m) =>
        m?.thread_id === threadId &&
        (m.type === 'finding' ||
          m.type === 'safety_net' ||
          (m.type === 'status' && timelineStatus.includes(m.body?.code)))
    );
  const registry = (Array.isArray(keys?.keys) ? keys.keys : []).filter(
    (k) => k && !k.revoked_at && !k.d
  );
  const identityKeyId = await resolveIdentityKeyId(registry, signal);
  for (const m of relevant) {
    const kid = m.signature?.kid;
    const eligible = registry.filter(
      (k) => k.kid === kid && (m.sender?.actor_type !== 'human' || k.kid === identityKeyId)
    );
    if (
      typeof m.message_id !== 'string' ||
      !m.message_id ||
      eligible.length !== 1 ||
      !(await verifyDetached(m, eligible[0]))
    )
      throw Error('Communication record could not be verified.');
  }
  const ordered = relevant
    .map((m) => ({ m, at: stamp(m.created_at) }))
    .sort(
      (a, b) =>
        (Number.isInteger(a.m.sequence) && Number.isInteger(b.m.sequence)
          ? a.m.sequence - b.m.sequence
          : 0) || a.at.ms - b.at.ms
    );
  const outreach = ordered.find(({ m }) => m.type === 'finding');
  const minutes = (ms: number) =>
    outreach ? Math.max(0, Math.round((ms - outreach.at.ms) / 60000)) : null;
  const events: CommunicationEvent[] = [];
  const ackTargets = new Map<string, string>();
  for (const { m, at } of ordered) {
    const code = m.type === 'status' ? m.body.code : m.type;
    const human = m.sender?.actor_type === 'human' && !!m.authn;
    let kind: CommunicationEvent['kind'] | undefined;
    let actor = '';
    if (m === outreach?.m) kind = 'outreach';
    else if (code === 'acknowledged') {
      // Only accountable LIP clinician acknowledgments count; radiologist review notes are not contact.
      if (
        human &&
        clinicianRoles.includes(m.sender.role) &&
        accountableCredentials.includes(m.body?.actor_credential) &&
        !/^rad_noted:/i.test(m.body?.note ?? '') &&
        String(m.body?.actor_display ?? '').trim()
      ) {
        kind = 'acknowledged';
        actor = [String(m.body.actor_display).trim(), m.body.actor_credential]
          .filter(Boolean)
          .join(', ');
        if (typeof m.body?.target_message_id === 'string' && m.body.target_message_id)
          ackTargets.set(m.message_id, m.body.target_message_id);
      }
    } else if (code === 'result_communicated') {
      if (human) kind = 'result_communicated';
    } else if (code === 'reminder' || code === 'escalated' || code === 'safety_net') {
      kind = code;
    }
    if (!kind) continue;
    events.push({
      kind,
      message_id: m.message_id,
      at: at.iso,
      minutes_after_outreach: minutes(at.ms),
      role: String(m.sender?.role ?? ''),
      actor,
    });
  }
  const when = (e: CommunicationEvent) =>
    stamp(e.at).time +
    (e.minutes_after_outreach !== null ? ' (' + delay(e.minutes_after_outreach) + ')' : '');
  const latestSafetyNetIndex = events.map((e) => e.kind === 'safety_net').lastIndexOf(true);
  const latestSafetyNet = latestSafetyNetIndex >= 0 ? events[latestSafetyNetIndex] : undefined;
  const openCat1Gate = Array.isArray(thread?.open_gates)
    ? thread.open_gates.find(
        (g: any) =>
          g?.gate_type === 'safety_net_ack' ||
          (g?.category === 1 && /ack/.test(String(g?.gate_type ?? '')))
      )
    : undefined;
  const ackCandidates =
    latestSafetyNetIndex >= 0 ? events.slice(latestSafetyNetIndex + 1) : events;
  const acks = openCat1Gate
    ? []
    : ackCandidates.filter(
        (e) =>
          e.kind === 'acknowledged' &&
          (!latestSafetyNet ||
            !ackTargets.has(e.message_id) ||
            ackTargets.get(e.message_id) === latestSafetyNet.message_id)
      );
  const latestAck = acks.at(-1);
  let timeline = '';
  if (outreach) {
    const after = events.filter((e) => e.kind !== 'outreach');
    const reminders = after.filter((e) => e.kind === 'reminder');
    const parts: string[] = [];
    if (reminders.length === 1) parts.push('reminder sent at ' + when(reminders[0]));
    else if (reminders.length > 1)
      parts.push(reminders.length + ' reminders sent, last at ' + when(reminders.at(-1)!));
    // Chronological; reminders are summarised above and only the latest acknowledgment counts.
    for (const e of after) {
      if (e.kind === 'escalated') parts.push('escalated at ' + when(e));
      else if (e.kind === 'safety_net')
        parts.push('emergency safety instruction issued at ' + when(e));
      else if (e.kind === 'result_communicated')
        parts.push('direct discussion documented by the radiologist at ' + when(e));
      else if (e === latestAck)
        parts.push('acknowledged by ' + e.actor + ' (' + roleText(e.role) + ') at ' + when(e));
    }
    if (!latestAck && !after.some((e) => e.kind === 'result_communicated'))
      parts.push('acknowledgment pending');
    const first = events[0];
    timeline = formatClinicalString(COMMUNICATION_TIMELINE_TEMPLATE, {
      date: stamp(first.at).date,
      recipient: 'the ordering clinician',
      initial_time: stamp(first.at).time,
      outcome_summary: parts.join('; '),
      verification_ref: 'thread ' + threadId + ', message ' + (events.at(-1)?.message_id ?? first.message_id),
    });
  }
  const consult = events.filter((e) => e.kind === 'result_communicated').at(-1);
  let verbalConsult = '';
  if (consult) {
    const at = stamp(consult.at);
    // Name the clinician only when a verified acknowledgment identifies them.
    verbalConsult = formatClinicalString(VERBAL_CONSULT_REPORT_TEMPLATE, {
      recipient: latestAck ? latestAck.actor : 'the clinician named in the radiologist read-back',
      role: latestAck ? roleText(latestAck.role) : 'radiologist attested',
      time: at.time,
      date: at.date,
      verification_ref: consult.message_id,
    });
  }
  const text = [timeline, verbalConsult].filter(Boolean).join(' ');
  if (!text) throw Error('No verified communication to document.');
  return { text, timeline, verbalConsult, refs: events.map((e) => e.message_id), events };
}

/**
 * True when the thread carries a human `report_signed` status envelope whose detached Ed25519
 * signature verifies against the identity key. Anything unverifiable reads as unsigned.
 */
export async function verifiedReportSigned(threadId: string, signal?: AbortSignal) {
  if (!threadId) return false;
  const path = '/v1/threads/' + encodeURIComponent(threadId);
  const [backlog, keys] = await Promise.all([
    api(path + '/messages', undefined, signal),
    api('/v1/jwks', undefined, signal),
  ]);
  const rows = Array.isArray(backlog) ? backlog : (backlog?.messages ?? []);
  const registry = (Array.isArray(keys?.keys) ? keys.keys : []).filter(
    (k) => k && !k.revoked_at && !k.d
  );
  const identityKeyId = await resolveIdentityKeyId(registry, signal);
  const identity = registry.filter((k) => k.kid === identityKeyId);
  if (identity.length !== 1) return false;
  for (const m of rows.map((row) => row?.envelope ?? row))
    if (
      m?.thread_id === threadId &&
      m.type === 'status' &&
      m.body?.code === 'report_signed' &&
      m.sender?.actor_type === 'human' &&
      m.authn &&
      m.signature?.kid === identityKeyId &&
      (await verifyDetached(m, identity[0]))
    )
      return true;
  return false;
}

export type SignedOrder = { orderKey: string; display: string; approvalId: string };
const SUBJECT_HASH = /^[0-9a-f]{64}$/;
/**
 * Orders signed on the thread, read only from verified signed envelopes. An order counts as
 * signed iff an identity-key-signed human clinician `approval` (`order_draft`, `approved`)
 * names an `order_draft` signed by its provider's registered directory key, and both the
 * `order_key` and SHA-256 of the JCS draft body match the approval. Any envelope that does not verify is ignored.
 */
export async function verifiedSignedOrders(
  threadId: string,
  signal?: AbortSignal
): Promise<SignedOrder[]> {
  if (!threadId) return [];
  const path = '/v1/threads/' + encodeURIComponent(threadId);
  const [backlog, keys] = await Promise.all([
    api(path + '/messages', undefined, signal),
    api('/v1/jwks', undefined, signal),
  ]);
  const rows = Array.isArray(backlog) ? backlog : (backlog?.messages ?? []);
  const messages = rows.map((row) => row?.envelope ?? row).filter((m) => m?.thread_id === threadId);
  const approvals = messages.filter(
    (m) =>
      m.type === 'approval' &&
      m.body?.gate_type === 'order_draft' &&
      m.body.decision === 'approved' &&
      typeof m.body.target_id === 'string' &&
      SUBJECT_HASH.test(String(m.body.subject_hash ?? '')) &&
      m.sender?.actor_type === 'human' &&
      m.authn &&
      clinicianRoles.includes(m.sender.role)
  );
  if (!approvals.length) return [];
  const registry = (Array.isArray(keys?.keys) ? keys.keys : []).filter(
    (k) => k && !k.revoked_at && !k.d
  );
  const agents = await directoryAgents(signal);
  const identityKeyId = await resolveIdentityKeyId(registry, signal, agents);
  const identity = registry.filter((k) => k.kid === identityKeyId);
  const providerKeys = (draft: any) => {
    const sender = draft.sender;
    const kid = draft.signature?.kid;
    if (!kid || kid === identityKeyId || sender?.actor_type !== 'agent' ||
        !clinicianRoles.includes(sender.role) || !sender.participant_id)
      return [];
    return agents
      .filter((a) =>
        a?.actor_type === 'agent' &&
        a.role === sender.role &&
        a.participant_id === sender.participant_id &&
        a.kid === kid &&
        a.public_jwk?.kid === kid &&
        !a.revoked_at &&
        !a.public_jwk.revoked_at
      )
      .map((a) => a.public_jwk);
  };
  const verified = async (m: any, eligible: any[]) => {
    if (typeof m.message_id !== 'string' || !m.message_id || eligible.length !== 1) return false;
    try {
      return await verifyDetached(m, eligible[0]);
    } catch {
      // DETERMINISTIC_FALLBACK: an envelope that cannot be canonicalized or verified is unsigned.
      return false;
    }
  };
  const hashOf = async (body: unknown) => {
    try {
      // subject_hash = hex SHA-256 over the JCS form of the draft body.
      const digest = await crypto.subtle.digest('SHA-256', enc.encode(canonical(body)));
      return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, '0')).join('');
    } catch {
      // DETERMINISTIC_FALLBACK: a draft body outside JCS never matches an approval hash.
      return '';
    }
  };
  const signed = new Map<string, SignedOrder>();
  for (const approval of approvals) {
    const orderKey: string = approval.body.target_id;
    if (signed.has(orderKey) || !(await verified(approval, identity))) continue;
    for (const draft of messages) {
      if (
        draft.type !== 'order_draft' ||
        draft.body?.order_key !== orderKey ||
        typeof draft.body.display !== 'string' ||
        !draft.body.display.trim() ||
        (await hashOf(draft.body)) !== approval.body.subject_hash ||
        !(await verified(draft, providerKeys(draft)))
      )
        continue;
      signed.set(orderKey, {
        orderKey,
        display: draft.body.display.trim(),
        approvalId: approval.message_id,
      });
      break;
    }
  }
  return [...signed.values()];
}
