import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import type { ReadingSessions } from './readingSessions';
import { RADIOLOGIST_AGENT_DISPLAY_NAME } from './displayLabels';

const sidebar = '[data-testid="openpacs-sidebar"]';
const header = '[data-cy="side-panel-header-right"]';
const cockpitTab = '[data-cy="cockpit-btn"]';
const assistantTab = 'cockpit-tab-0';

export function dockOpen() {
  const panel = document.getElementById('viewerLayoutResizableRightPanel');
  return (
    (!panel || panel.getBoundingClientRect().width > 40) &&
    (document.querySelector(sidebar)?.getBoundingClientRect().width ?? 0) > 40
  );
}

export function collapseDock() {
  const toggle = document.querySelector<HTMLElement>(header);
  if (!toggle) return false;
  toggle.click();
  return true;
}

// OHIF mounts the tab and React island asynchronously after expanding the dock.
export function revealDock(onFocus?: () => void) {
  let expanded = false,
    selected = false,
    frame = 0;
  const deadline = performance.now() + 4000;
  const reveal = () => {
    if (dockOpen()) {
      if (!onFocus) return;
      const event = new CustomEvent('openpacs:focus-partner', { cancelable: true });
      if (!window.dispatchEvent(event)) {
        onFocus();
        return;
      }
    } else {
      const width =
        document.getElementById('viewerLayoutResizableRightPanel')?.getBoundingClientRect().width ??
        0;
      if (width <= 40 && !expanded) {
        const toggle = document.querySelector<HTMLElement>(header);
        if (toggle) {
          expanded = true;
          toggle.click();
        }
      } else if (width > 40 && !selected) {
        const tab = document.querySelector<HTMLElement>(cockpitTab);
        if (tab) {
          selected = true;
          tab.click();
        }
      }
    }
    if (performance.now() < deadline) frame = requestAnimationFrame(reveal);
  };
  reveal();
  return () => cancelAnimationFrame(frame);
}

export function PartnerLauncher({ sessions }: { sessions: ReadingSessions }) {
  const index = useSyncExternalStore(sessions.subscribe, sessions.snapshot);
  const [open, setOpen] = useState(dockOpen);
  const pending = useRef<() => void>();
  const unread = index.reduce((count, item) => count + item.unread, 0);
  const urgent = index.some((item) => item.urgentUnread);

  useEffect(() => {
    let frame = 0;
    const sync = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => setOpen(dockOpen()));
    };
    window.addEventListener('openpacs:dock-change', sync);
    sync();
    const stop = sessions.poll(() => {
      if (!dockOpen()) {
        pending.current?.();
        pending.current = revealDock();
      }
    });
    return () => {
      stop();
      pending.current?.();
      cancelAnimationFrame(frame);
      window.removeEventListener('openpacs:dock-change', sync);
    };
  }, [sessions]);

  /**
   * Standalone and inside /stage alike: opens this viewer's dock on Assistant when closed,
   * switches back to Assistant when another tab is active, and collapses the dock when Assistant
   * is already open so the viewport returns to full width.
   */
  function togglePartner() {
    pending.current?.();
    const assistantSelected =
      document.getElementById(assistantTab)?.getAttribute('aria-selected') !== 'false';
    if (dockOpen() && assistantSelected) {
      if (collapseDock()) setOpen(false);
      return;
    }
    sessions.clearUnread();
    pending.current = revealDock(() => sessions.clearUnread());
  }
  return (
    <button
      type="button"
      data-testid="openpacs-partner-launcher"
      aria-label={RADIOLOGIST_AGENT_DISPLAY_NAME}
      aria-description={
        unread ? (urgent ? 'Urgent activity, ' : '') + unread + ' unread' : undefined
      }
      aria-expanded={open}
      className={
        'partner-launcher' +
        (open ? ' is-open' : '') +
        (unread ? ' has-unread' : '') +
        (urgent ? ' is-urgent' : '')
      }
      onMouseDown={(event) => {
        if (document.activeElement?.id === 'openpacs-input') event.preventDefault();
      }}
      onClick={togglePartner}
    >
      <svg width="20" height="20" viewBox="0 0 96 96" aria-hidden="true">
        <path
          fill="currentColor"
          d="M14.4,43.6 C14.1,40.8 14,38.0 14,35 C14,22 24,12 41,12 C67,12 84,27 84,48 C84,69 67,84 41,84 C24,84 14,74 14,61 C14,58.0 14.1,55.2 14.4,52.4 L32,51.6 C41.5,51.3 48.2,57.6 55.8,68.2 C57.5,70.6 60.8,70.5 62.1,68.0 C63.0,66.3 62.6,64.2 61.2,62.6 C56.2,56.9 52.8,53.7 50.6,52.2 C49.0,51.1 49.4,50.7 51.4,50.7 L65.8,50.7 C68.1,50.7 69.6,49.5 69.6,48.0 C69.6,46.5 68.1,45.3 65.8,45.3 L51.4,45.3 C49.4,45.3 49.0,44.9 50.6,43.8 C52.8,42.3 56.2,39.1 61.2,33.4 C62.6,31.8 63.0,29.7 62.1,28.0 C60.8,25.5 57.5,25.4 55.8,27.8 C48.2,38.4 41.5,44.7 32,44.4 Z"
        />
      </svg>
      {unread > 0 && (
        <span className="launcher-badge" aria-hidden="true">
          {unread > 99 ? '99+' : unread}
        </span>
      )}
    </button>
  );
}
