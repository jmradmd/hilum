export interface Answer {
  item_id: string;
  selected_option_id?: string;
  red_flag?: boolean;
  type?: "symptom_report";
  text?: string;
  possible_red_flag?: boolean;
  matched_terms?: string[];
}

interface Entry {
  key: string;
  item: string;
  option?: string;
  occurrence?: string;
  urgent: boolean;
  possible: boolean;
  after?: string;
  body?: Answer;
  rejected?: boolean;
}

const K = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

function rotr(value: number, bits: number) {
  return (value >>> bits) | (value << (32 - bits));
}

function sha256Hex(value: string): string {
  const bytes = new TextEncoder().encode(value);
  const length = bytes.length;
  const padded = new Uint8Array(((length + 9 + 63) >>> 6) << 6);
  padded.set(bytes);
  padded[length] = 0x80;
  const view = new DataView(padded.buffer);
  const bitLen = length * 8;
  view.setUint32(padded.length - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(padded.length - 4, bitLen >>> 0, false);
  let [h0, h1, h2, h3, h4, h5, h6, h7] = [
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ];
  const w = new Uint32Array(64);
  for (let offset = 0; offset < padded.length; offset += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(offset + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, h] = [h0, h1, h2, h3, h4, h5, h6, h7];
    for (let i = 0; i < 64; i++) {
      const s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + s1 + ch + K[i] + w[i]) >>> 0;
      const s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (s0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + temp1) >>> 0;
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
    }
    h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
  }
  return [h0, h1, h2, h3, h4, h5, h6, h7].map(part => part.toString(16).padStart(8, "0")).join("");
}

export function tokenFingerprint(token: string) {
  return sha256Hex(token).slice(0, 16);
}

function randomOccurrence(): string {
  const bytes = new Uint8Array(8);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
}

function normalizeOccurrence(value: unknown): string | undefined {
  if (typeof value === "string") {
    if (value === "") return "";
    return /^[0-9a-zA-Z_-]{1,32}$/.test(value) ? value : undefined;
  }
  if (Number.isSafeInteger(value) && (value as number) >= 0) {
    return value === 0 ? "" : String(value);
  }
  return undefined;
}

export function optionKey(token: string, itemId: string, optionId: string, occurrence: string | number = "") {
  const occ = normalizeOccurrence(occurrence) ?? "";
  const suffix = occ ? `:occ:${occ}` : "";
  return `pat:${tokenFingerprint(token)}:${itemId}:${optionId}${suffix}`;
}

export function linkPath(token: string) {
  return "/p/v1/link/" + encodeURIComponent(token);
}

function hasReceipts(data: unknown): boolean {
  if (!data || typeof data !== "object" || Array.isArray(data)
    || !("ok" in data) || data.ok !== true || !("receipts" in data)) return false;
  const receipts = data.receipts;
  return Array.isArray(receipts) && receipts.length > 0 && receipts.every(receipt =>
    receipt && typeof receipt === "object" && !Array.isArray(receipt)
    && typeof receipt.message_id === "string" && receipt.message_id.trim().length > 0);
}

export class OutboxQueue {
  private entries = new Map<string, Entry>();
  private flights = new Map<string, AbortController>();
  private timers = new Map<string, ReturnType<typeof setTimeout>>();
  private listeners = new Set<() => void>();
  private running = false;
  private attempts = new Map<string, number>();
  private storageKey: string;
  private storage?: Storage;
  private occurrence = "";
  private submitted = false;
  storageIssue = false;
  deliveryDelayed = false;
  historyUnknown = false;
  accessStatus = 0;

  constructor(
    private token: string,
    private send: typeof fetch = (input, init) => globalThis.fetch(input, init),
  ) {
    const fingerprint = tokenFingerprint(token);
    this.storageKey = "patient-answers:v1:" + fingerprint;
    try {
      this.storage = window.sessionStorage;
      const saved = JSON.parse(this.storage.getItem(this.storageKey) ?? "[]");
      // Legacy sessions stored just the entries for the initial checklist.
      const entries = Array.isArray(saved) ? saved : saved?.entries;
      if (!Array.isArray(entries)) throw new Error("Invalid check-in history");
      if (!Array.isArray(saved)) {
        const occ = normalizeOccurrence(saved.occurrence);
        if (occ === undefined || typeof saved.submitted !== "boolean")
          throw new Error("Invalid checklist occurrence");
        this.occurrence = occ;
        this.submitted = saved.submitted;
      }
      for (const entry of entries) {
        if (!entry || typeof entry.key !== "string" || !entry.key.startsWith("pat:" + fingerprint + ":")
          || typeof entry.item !== "string" || typeof entry.urgent !== "boolean"
          || typeof entry.possible !== "boolean" || (entry.body && entry.body.item_id !== entry.item)) {
          throw new Error("Invalid check-in answer");
        }
        const entryOcc = entry.occurrence === undefined ? "" : normalizeOccurrence(entry.occurrence);
        if (entryOcc === undefined) throw new Error("Invalid check-in answer");
        this.entries.set(entry.key, { ...entry, occurrence: entryOcc });
      }
    } catch {
      this.storageIssue = true;
      this.historyUnknown = true;
    }
  }

  subscribe(listener: () => void) {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }

  private notify() { for (const listener of this.listeners) listener(); }

  private save() {
    try {
      this.storage?.setItem(this.storageKey, JSON.stringify({
        occurrence: this.occurrence, submitted: this.submitted, entries: [...this.entries.values()],
      }));
    } catch { this.storageIssue = true; }
    this.notify();
  }

  get history(): readonly Readonly<Entry>[] { return [...this.entries.values()]; }
  get checklistOccurrence() { return this.occurrence; }
  get checklistSubmitted() { return this.submitted; }

  beginChecklistUpdate() {
    let next = randomOccurrence();
    while (next === this.occurrence) next = randomOccurrence();
    this.occurrence = next;
    this.submitted = false;
    this.save();
  }

  submitChecklist() {
    this.submitted = true;
    this.save();
  }

  get allConfirmed() { return this.entries.size > 0 && this.history.every(e => !e.body); }
  get rejected() { return this.history.some(e => e.rejected); }

  start() {
    this.running = true;
    this.accessStatus = 0;
    window.addEventListener("online", this.retry);
    this.retry();
  }

  stop() {
    this.running = false;
    window.removeEventListener("online", this.retry);
    for (const timer of this.timers.values()) clearTimeout(timer);
    this.timers.clear();
    for (const controller of this.flights.values()) controller.abort();
  }

  enqueue(answer: Answer, id: string, after?: string) {
    const occurrence = answer.item_id === "pe.symptom_check" && answer.selected_option_id ? this.occurrence : "";
    const key = optionKey(this.token, answer.item_id, id, occurrence);
    if (!this.entries.has(key)) {
      this.entries.set(key, { key, body: answer, item: answer.item_id, option: answer.selected_option_id, occurrence,
        urgent: answer.red_flag === true, possible: answer.possible_red_flag === true, after });
      this.save();
    }
    this.dispatch(key);
    return key;
  }

  retry = () => {
    for (const key of this.entries.keys()) {
      clearTimeout(this.timers.get(key));
      this.timers.delete(key);
      this.dispatch(key);
    }
  };

  private dispatch(key: string) {
    const entry = this.entries.get(key);
    if (!this.running || this.accessStatus || !entry?.body || entry.rejected || this.flights.has(key)
      || this.timers.has(key) || (!entry.urgent && entry.after && this.entries.get(entry.after)?.body)) return;
    const controller = new AbortController();
    this.flights.set(key, controller);
    void this.deliver(entry, controller);
  }

  private async deliver(entry: Entry, controller: AbortController) {
    const timeout = setTimeout(() => controller.abort(), 15000);
    const key = entry.key;
    try {
      const response = await this.send(linkPath(this.token) + "/answer", {
        method: "POST", credentials: "include", redirect: "error", signal: controller.signal,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...entry.body, idempotency_key: key })
      });
      if (!this.running || controller.signal.aborted) return;
      if (response.ok) {
        const data: unknown = await response.json();
        if (!this.running || controller.signal.aborted) return;
        if (!hasReceipts(data)) {
          this.deliveryDelayed = true;
          this.notify();
          return;
        }
        delete entry.body;
        this.attempts.delete(key);
        this.deliveryDelayed = false;
        this.save();
      } else if ([401, 403, 423].includes(response.status)) {
        this.accessStatus = response.status;
        this.notify();
      } else if (response.status >= 400 && response.status < 500 && ![408, 425, 429].includes(response.status)) {
        entry.rejected = true;
        this.save();
      }
    } catch {
      // The pending body and its original key survive invalid JSON, transport errors and timeouts.
      if (this.running) { this.deliveryDelayed = true; this.notify(); }
    } finally {
      clearTimeout(timeout);
      this.flights.delete(key);
      if (this.running && !this.accessStatus && entry.body && !entry.rejected) {
        const count = this.attempts.get(key) ?? 0;
        this.attempts.set(key, count + 1);
        this.timers.set(key, setTimeout(() => {
          this.timers.delete(key);
          this.dispatch(key);
        }, Math.min(1000 * 2 ** count, 30000)));
      } else if (!entry.body) {
        for (const other of this.entries.values()) if (other.after === key) this.dispatch(other.key);
      }
    }
  }
}
