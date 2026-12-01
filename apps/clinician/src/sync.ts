import { useCallback, useEffect, useRef, useState } from "react";
import { RequestFailure, reason } from "./api";

// Coalesce concurrent refreshes and discard every result from a retired session. The next poll is
// armed only after a load settles, so a socket-driven refresh also pushes the next poll back.
export function useFeed<T>(load: (signal: AbortSignal) => Promise<T>, interval = 3500) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const trigger = useRef<() => void>();
  const refresh = useCallback(() => trigger.current?.(), []);
  useEffect(() => {
    const controller = new AbortController();
    let active = false,
      again = false,
      timer = 0;
    async function update() {
      if (active) {
        again = true;
        return;
      }
      active = true;
      clearTimeout(timer);
      try {
        const result = await load(controller.signal);
        if (!controller.signal.aborted) {
          setData(result);
          setError("");
        }
      } catch (e) {
        if (!controller.signal.aborted) {
          setError(reason(e));
          if (e instanceof RequestFailure && [401, 403, 404].includes(e.status)) setData(undefined);
        }
      } finally {
        active = false;
        if (!controller.signal.aborted) {
          if (again) {
            again = false;
            void update();
          } else timer = window.setTimeout(update, interval);
        }
      }
    }
    trigger.current = update;
    void update();
    return () => {
      controller.abort();
      clearTimeout(timer);
      trigger.current = undefined;
    };
  }, [load, interval]);
  return { data, error, refresh };
}

const RECONNECT_BASE_MS = 2500;
const RECONNECT_MAX_MS = 30000;

// Reconnects back off exponentially (capped) and reset once the socket authenticates. A reconnect
// refreshes the feed, so events sent while the socket was down are not missed.
export function useThreadSocket(token: string, id: string, refresh: () => void) {
  useEffect(() => {
    let closed = false,
      timer = 0,
      attempts = 0,
      connectedBefore = false,
      ws: WebSocket;
    function connect() {
      const url = new URL("/v1/ws", location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(url);
      ws.onopen = () => {
        ws.send(JSON.stringify({ type: "auth", token }));
        ws.send(JSON.stringify({ type: "subscribe", thread_id: id }));
      };
      ws.onmessage = (event) => {
        let type: unknown;
        try {
          type = JSON.parse(event.data).type;
        } catch {
          ws.close(1002, "Invalid event");
          return;
        }
        if (type !== "authenticated") return refresh();
        attempts = 0;
        if (connectedBefore) refresh();
        connectedBefore = true;
      };
      ws.onclose = () => {
        if (closed) return;
        const delay = Math.min(RECONNECT_BASE_MS * 2 ** attempts, RECONNECT_MAX_MS);
        attempts++;
        timer = window.setTimeout(connect, delay);
      };
    }
    connect();
    return () => {
      closed = true;
      clearTimeout(timer);
      ws.onclose = null;
      ws.onopen = null;
      ws.onmessage = null;
      ws.close();
    };
  }, [id, token, refresh]);
}
