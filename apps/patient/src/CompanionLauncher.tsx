import { useEffect, useState, type RefObject } from "react";
import { HilumMark } from "./HilumMark";

export function CompanionLauncher({ input, home = false, collapsed = false, onExpand, onOpenNotice, replies = 0 }: {
  input: RefObject<HTMLTextAreaElement>;
  home?: boolean;
  collapsed?: boolean;
  onExpand?: () => void;
  onOpenNotice?: () => void;
  replies?: number;
}) {
  const [away, setAway] = useState(false);
  const [seenReplies, setSeenReplies] = useState(0);

  useEffect(() => {
    if (collapsed) {
      setAway(true);
      return;
    }
    const field = input.current;
    const pane = field?.closest(".phone-scroll");
    if (!field || !pane) return;
    const sync = () => {
      const offset = Math.max(pane.scrollTop, window.scrollY);
      const rect = field.getBoundingClientRect();
      const paneBounds = pane.getBoundingClientRect();
      const top = Math.max(0, paneBounds.top);
      const bottom = Math.min(window.innerHeight, paneBounds.bottom);
      const outside = rect.height > 0 && (rect.bottom <= top || rect.top >= bottom);
      setAway((!home || offset > 0) && (offset > 140 || outside));
    };
    sync();
    pane.addEventListener("scroll", sync, { passive: true });
    window.addEventListener("scroll", sync, { passive: true });
    window.addEventListener("resize", sync);
    const observer = new IntersectionObserver(sync);
    observer.observe(field);
    return () => {
      pane.removeEventListener("scroll", sync);
      window.removeEventListener("scroll", sync);
      window.removeEventListener("resize", sync);
      observer.disconnect();
    };
  }, [input, home, collapsed]);

  useEffect(() => {
    if (!away && !collapsed) setSeenReplies(replies);
  }, [away, collapsed, replies]);

  if (!collapsed && !away && !onOpenNotice) return null;
  const unread = replies - seenReplies;
  function open() {
    if (collapsed && onExpand) {
      onExpand();
      setSeenReplies(replies);
      return;
    }
    if (onOpenNotice) return onOpenNotice();
    input.current?.focus({ preventScroll: true });
    input.current?.scrollIntoView({ block: "center", behavior: "smooth" });
    setSeenReplies(replies);
  }
  return <button type="button" aria-label="Care Companion" data-testid="patient-companion-launcher"
    className={"companion-launcher" + (unread > 0 ? " has-unread" : "")} onClick={open}>
    <HilumMark size={14} />Care Companion
    {unread > 0 && <span className="companion-launcher-badge">{unread}</span>}
  </button>;
}
