import { useCallback } from "react";
import { formatCommunicationReceipt, verifyDetachedEd25519Jws } from "../../shared";
import { api, canReceive, humanize, keys, part, reason, type Receipt } from "./api";
import { useFeed } from "./sync";

// A receipt check is bound to the acknowledgment it verified, so a stale result never carries over.
export interface ReceiptCheck {
  ack: string;
  text?: string;
  error?: string;
}

// Fetch the relay's acknowledgment identity and verify its Ed25519 signature against the published keys.
export async function verifyReceipt(
  id: string,
  ack: string,
  token: string,
  category: 1 | 2 | 3,
  signal: AbortSignal,
) {
  const [r, jwks] = await Promise.all([
    api<Receipt>(
      "/ext/openpacs/v1/threads/" + part(id) + "/acknowledgment-identity/" + part(ack),
      token,
      undefined,
      signal,
    ),
    keys(token, signal),
  ]);
  const key = jwks.keys.find((k) => k.kid === r.signature?.kid);
  const actorName = r.actor_display ?? r.name ?? "";
  const actorRole = r.actor_role ?? r.role ?? "";
  const actorCredential = r.actor_credential ?? r.credential;
  const ackTimestamp = r.acknowledged_at ?? r.created_at ?? new Date().toISOString();
  if (
    !key ||
    r.thread_id !== id ||
    r.ack_id !== ack ||
    r.category !== category ||
    !canReceive({
      name: actorName,
      participant_id: "",
      role: actorRole,
      credential: actorCredential,
      may_acknowledge: true,
    }) ||
    !(await verifyDetachedEd25519Jws(r, key))
  )
    throw new Error("Receipt could not be verified.");
  const date = new Date(ackTimestamp).toISOString();
  return formatCommunicationReceipt({
    cat: r.category,
    name: actorName,
    credential: actorCredential!,
    role: humanize(actorRole),
    date: date.slice(0, 10),
    time: date.slice(11, 19) + " UTC",
    ack_id: ack,
  });
}

// Shared verified-receipt check used by both the case workspace and the coordination feed.
export function useVerifiedReceipt(threadId: string, ackId: string, token: string, category: 1 | 2 | 3) {
  const loadReceipt = useCallback(
    async (signal: AbortSignal): Promise<ReceiptCheck | undefined> => {
      if (!ackId || !threadId || !token) return undefined;
      try {
        return { ack: ackId, text: await verifyReceipt(threadId, ackId, token, category, signal) };
      } catch (e) {
        if (signal.aborted) throw e;
        return { ack: ackId, error: reason(e) };
      }
    },
    [threadId, ackId, token, category],
  );
  const receiptFeed = useFeed(loadReceipt, 30000);
  const receiptCheck = ackId && receiptFeed.data?.ack === ackId ? receiptFeed.data : undefined;
  const verified = receiptCheck?.text && !receiptCheck.error && !receiptFeed.error ? ackId : "";
  return { receiptCheck, verified, receiptFeed };
}
