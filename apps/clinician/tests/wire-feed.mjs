import { createContext, useContext } from "react";

export { useThreadSocket } from "../src/sync.ts";

// Server rendering does not poll. Supply the snapshot at the feed boundary.
export const Snapshot = createContext(undefined);
export function useFeed() {
  return { data: useContext(Snapshot), refresh() {} };
}
