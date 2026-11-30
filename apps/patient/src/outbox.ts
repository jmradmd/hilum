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
  urgent: boolean;
  possible: boolean;
  after?: string;
  body?: Answer;
  rejected?: boolean;
}

export function optionKey(token: string, itemId: string, optionId: string) {
  return `pat:${token}:${itemId}:${optionId}`;
}

export function linkPath(token: string) {
  return "/p/v1/link/" + encodeURIComponent(token);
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
  storageIssue = false;
  deliveryDelayed = false;
  historyUnknown = false;
  accessStatus = 0;

  constructor(
    private token: string,
    private send: typeof fetch = (input, init) => globalThis.fetch(input, init),
  ) {
    this.storageKey = "patient-answers:v1:" + token;
    try {
      this.storage = window.sessionStorage;
      const saved = JSON.parse(this.storage.getItem(this.storageKey) ?? "[]");
      if (!Array.isArray(saved)) throw new Error("Invalid check-in history");
      for (const entry of saved) {
        if (!entry || typeof entry.key !== "string" || !entry.key.startsWith("pat:" + token + ":")
          || typeof entry.item !== "string" || typeof entry.urgent !== "boolean"
          || typeof entry.possible !== "boolean" || (entry.body && entry.body.item_id !== entry.item)) {
          throw new Error("Invalid check-in answer");
        }
        this.entries.set(entry.key, entry);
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
      this.storage?.setItem(this.storageKey, JSON.stringify([...this.entries.values()]));
    } catch { this.storageIssue = true; }
    this.notify();
  }

  get history(): readonly Readonly<Entry>[] { return [...this.entries.values()]; }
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
    const key = optionKey(this.token, answer.item_id, id);
    if (!this.entries.has(key)) {
      this.entries.set(key, { key, body: answer, item: answer.item_id, option: answer.selected_option_id,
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
      // The pending body and its original key survive transport errors and timeouts.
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
