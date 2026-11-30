import { useCallback, useEffect, useRef, useState } from "react";
import { RequestFailure, reason } from "./api";

// Coalesce concurrent refreshes and discard every result from a retired session.
export function useFeed<T>(load: (signal: AbortSignal) => Promise<T>, interval = 3500) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const trigger = useRef<() => void>();
  const refresh = useCallback(() => trigger.current?.(), []);
  useEffect(() => {
    const controller = new AbortController();
    let active = false,
      again = false;
    async function update() {
      if (active) {
        again = true;
        return;
      }
      active = true;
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
        if (again && !controller.signal.aborted) {
          again = false;
          void update();
        }
      }
    }
    trigger.current = update;
    void update();
    const timer = window.setInterval(update, interval);
    return () => {
      controller.abort();
      clearInterval(timer);
      trigger.current = undefined;
    };
  }, [load, interval]);
  return { data, error, refresh };
}

export function useThreadSocket(token: string, id: string, refresh: () => void) {
  useEffect(() => {
    let closed = false,
      timer = 0,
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
        try {
          if (JSON.parse(event.data).type !== "authenticated") refresh();
        } catch {
          ws.close(1002, "Invalid event");
        }
      };
      ws.onclose = () => {
        if (!closed) timer = window.setTimeout(connect, 2500);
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
