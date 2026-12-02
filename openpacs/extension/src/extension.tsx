import { createRoot } from 'react-dom/client';
import { CockpitSidebar, stageOrigin } from './CockpitSidebar';
import { Viewer, connectBridge } from './viewerCommands';
import { PartnerLauncher } from './PartnerLauncher';
import { clearStageVariant, recordStageVariantMessage, sessionsFor } from './readingSessions';
import css from './sidebar.css';
export { subscribeStatus } from './api';

let launcher: { host: HTMLElement; root: ReturnType<typeof createRoot> } | undefined;

let active: Viewer | undefined,
  disconnect: (() => void) | undefined,
  readyTimer: ReturnType<typeof setInterval> | undefined;

function syncStudyReadyAttribute(viewer: Viewer | undefined) {
  if (typeof document === 'undefined' || typeof location === 'undefined') return;
  const requestedUid = new URLSearchParams(location.search).get('StudyInstanceUIDs')?.split(',')[0] ?? '';
  if (!viewer || viewer.imaging.closed || !requestedUid || !window.commandsManager) {
    document.documentElement.removeAttribute('data-openpacs-study-ready');
    return;
  }
  const state = viewer.getViewportState();
  const first = 'viewports' in state ? state.viewports?.[0] : undefined;
  if (first?.image?.study_instance_uid === requestedUid && first?.series_instance_uid) {
    if (document.documentElement.getAttribute('data-openpacs-study-ready') !== requestedUid) {
      document.documentElement.setAttribute('data-openpacs-study-ready', requestedUid);
    }
    return;
  }
  document.documentElement.removeAttribute('data-openpacs-study-ready');
}

// /stage integration: coalesced WebGL viewport resize plus pane focus and Alt+digit forwarding.
type StageWindow = Window & {
  __OPENPACS_TRIGGER_RESIZE__?: () => void;
  __OPENPACS_STAGE_SCHEDULE__?: () => void;
  __OPENPACS_STAGE_INPUT__?: string;
};
const STAGE_RESIZE_DELAYS = [80, 220];
/** Observed size change (CSS px) at or below which the WebGL viewports are not resized. */
const STAGE_RESIZE_MIN_DELTA = 2;
const STAGE_KEYS = ['1', '2', '3', '0'];
const STAGE_CODES = ['Digit1', 'Digit2', 'Digit3', 'Digit0'];
let stageServices: any,
  stageFrame: number | undefined,
  stageTimers: ReturnType<typeof setTimeout>[] = [],
  stageObserver: ResizeObserver | undefined,
  stageCleanups: (() => void)[] = [];

function stageWindow(): StageWindow | undefined {
  return typeof window === 'undefined' ? undefined : (window as StageWindow);
}

function resizeCornerstoneViewports() {
  try {
    const services = stageServices ?? active?.imaging.ctx?.servicesManager?.services;
    services?.cornerstoneViewportService?.resize?.();
  } catch (err) {
    console.debug('OpenPACS viewport resize deferred:', err);
  }
}

function runStageResizeTick() {
  const w = stageWindow();
  try {
    if (typeof w?.dispatchEvent === 'function' && typeof Event === 'function')
      w.dispatchEvent(new Event('resize'));
  } catch (err) {
    console.debug('OpenPACS resize event deferred:', err);
  }
  resizeCornerstoneViewports();
}

function clearStageResizeTimers() {
  if (stageFrame !== undefined && typeof cancelAnimationFrame === 'function')
    cancelAnimationFrame(stageFrame);
  stageFrame = undefined;
  stageTimers.forEach((t) => clearTimeout(t));
  stageTimers = [];
}

function scheduleStageResize() {
  clearStageResizeTimers();
  if (typeof requestAnimationFrame === 'function') {
    stageFrame = requestAnimationFrame(() => {
      stageFrame = undefined;
      runStageResizeTick();
    });
  } else {
    stageTimers.push(setTimeout(runStageResizeTick, 0));
  }
  for (const delay of STAGE_RESIZE_DELAYS) stageTimers.push(setTimeout(runStageResizeTick, delay));
}

const EDITABLE = 'input,textarea,select,[contenteditable],[contenteditable="true"]';
function isEditable(target: EventTarget | null) {
  const el = target as Element | null;
  return Boolean(el && typeof el.closest === 'function' && el.closest(EDITABLE));
}

/** Key the /stage host handles: Alt+1/2/3/0 for panes, Escape to leave focus. Typing is never taken. */
function stageDigitKey(e: KeyboardEvent) {
  if (isEditable(e.target)) return null;
  if (e.key === 'Escape' && !e.altKey && !e.ctrlKey && !e.metaKey) return 'Escape';
  if (!e.altKey || e.ctrlKey || e.metaKey) return null;
  if (STAGE_KEYS.includes(e.key)) return e.key;
  if (STAGE_CODES.includes(e.code)) return e.code.slice(5);
  return null;
}

function installStageSync(context) {
  if (context?.servicesManager?.services) stageServices = context.servicesManager.services;
  const w = stageWindow();
  if (!w || stageCleanups.length || typeof w.addEventListener !== 'function') return;
  const listen = (type: string, handler: (e: any) => void, capture = false) => {
    w.addEventListener(type, handler, capture);
    stageCleanups.push(() => w.removeEventListener?.(type, handler, capture));
  };
  listen('message', (event: MessageEvent) => {
    if (event?.data?.type === 'hilum:stage-resize') scheduleStageResize();
    recordStageVariantMessage(event);
  });
  const trigger = resizeCornerstoneViewports;
  w.__OPENPACS_TRIGGER_RESIZE__ = trigger;
  w.__OPENPACS_STAGE_SCHEDULE__ = scheduleStageResize;
  stageCleanups.push(() => {
    if (w.__OPENPACS_TRIGGER_RESIZE__ === trigger) delete w.__OPENPACS_TRIGGER_RESIZE__;
    if (w.__OPENPACS_STAGE_SCHEDULE__ === scheduleStageResize) delete w.__OPENPACS_STAGE_SCHEDULE__;
  });
  if (typeof ResizeObserver === 'function' && typeof document !== 'undefined') {
    // Baseline is the last size that triggered a resize, so slow drift still adds up while
    // sub-pixel rounding flips and 1-2px scrollbar or layout wobble are ignored.
    const sizes = new WeakMap<Element, { w: number; h: number }>();
    stageObserver = new ResizeObserver((entries) => {
      let changed = false;
      for (const entry of entries) {
        const width = entry.contentRect?.width ?? 0;
        const height = entry.contentRect?.height ?? 0;
        if (width <= 0 || height <= 0) {
          sizes.set(entry.target, { w: 0, h: 0 });
          continue;
        }
        const prev = sizes.get(entry.target);
        if (
          prev &&
          Math.abs(prev.w - width) <= STAGE_RESIZE_MIN_DELTA &&
          Math.abs(prev.h - height) <= STAGE_RESIZE_MIN_DELTA
        )
          continue;
        sizes.set(entry.target, { w: width, h: height });
        if (prev) changed = true;
      }
      if (changed) scheduleStageResize();
    });
    if (document.documentElement) stageObserver.observe(document.documentElement);
    const root =
      typeof document.getElementById === 'function' ? document.getElementById('root') : null;
    if (root) stageObserver.observe(root);
  }
  if (!w.__OPENPACS_STAGE_INPUT__) {
    w.__OPENPACS_STAGE_INPUT__ = 'extension';
    const inFrame = () => Boolean(w.parent && w.parent !== w);
    listen(
      'pointerdown',
      () => {
        if (inFrame()) w.parent.postMessage({ type: 'hilum:pane-focus', pane: 'pacs' }, stageOrigin());
      },
      true
    );
    listen('keydown', (e: KeyboardEvent) => {
      if (!inFrame()) return;
      const key = stageDigitKey(e);
      if (!key) return;
      // Escape still closes OHIF menus and dialogs; it is only forwarded.
      if (key !== 'Escape') e.preventDefault();
      w.parent.postMessage({ type: 'hilum:stage-key', key }, stageOrigin());
    });
    stageCleanups.push(() => {
      if (w.__OPENPACS_STAGE_INPUT__ === 'extension') delete w.__OPENPACS_STAGE_INPUT__;
    });
  }
}

function teardownStageSync() {
  clearStageResizeTimers();
  clearStageVariant();
  stageObserver?.disconnect();
  stageObserver = undefined;
  stageCleanups.splice(0).forEach((cleanup) => cleanup());
  stageServices = undefined;
}

/*
 * OHIF enables its cine bar (paused, "FPS" controls) whenever a multi-frame display set loads,
 * and the bar covers the top of the ultrasound image. For a short window after each study or
 * display set load, an enabled but idle cine bar is closed. Any user pointer or key input ends
 * the window, so the Cine toolbar button and agent cine playback keep working when invoked.
 */
const CINE_AUTO_CLOSE_MS = 4000;
/** Input here never opens OHIF's cine bar, so it does not end the auto-close window. */
const CINE_PASSIVE_INPUT =
  '[data-testid="openpacs-sidebar"],#openpacs-reading-launcher-host,[data-cy="viewport-grid"]';
let cineArmedUntil = 0,
  cineUserOpened = false,
  cineCleanups: (() => void)[] = [];

function cineServices() {
  return stageServices ?? active?.imaging.ctx?.servicesManager?.services;
}

function closeIdleCine() {
  if (cineArmedUntil && Date.now() > cineArmedUntil) cineArmedUntil = 0;
  try {
    const cineService = cineServices()?.cineService;
    const state = cineService?.getState?.();
    if (!state?.isCineEnabled) {
      cineUserOpened = false;
      return;
    }
    // Enabled outside the window means the user (Cine button or shortcut) opened it: keep it.
    if (!cineArmedUntil) cineUserOpened = true;
    if (cineUserOpened || typeof cineService.setIsCineEnabled !== 'function') return;
    const playing = Object.values(state.cines ?? {}).some((c: any) => c?.isPlaying);
    // Viewer.executeAnimated seeks frames directly (never via OHIF's cineService), so keep
    // OHIF's idle "19 FPS" overlay closed even while agent cine playback switches series.
    if (playing) return;
    cineService.setIsCineEnabled(false);
  } catch (err) {
    console.debug('OpenPACS idle cine close deferred:', err);
  }
}

function enforceStackScrollConfig() {
  try {
    const toolGroupService = cineServices()?.toolGroupService;
    const ids = toolGroupService?.getToolGroupIds?.();
    if (!Array.isArray(ids)) return;
    for (const id of ids) {
      const tg = toolGroupService.getToolGroup?.(id);
      if (
        !tg ||
        typeof tg.getToolConfiguration !== 'function' ||
        typeof tg.setToolConfiguration !== 'function'
      )
        continue;
      for (const toolName of ['StackScroll', 'StackScrollMouseWheel']) {
        const cfg = tg.getToolConfiguration(toolName);
        if (cfg && (cfg.invert !== false || cfg.loop !== false)) {
          tg.setToolConfiguration(toolName, { ...cfg, invert: false, loop: false });
        }
      }
    }
  } catch (err) {
    console.debug('OpenPACS stack scroll config deferred:', err);
  }
}

function armIdleCineClose() {
  cineArmedUntil = Date.now() + CINE_AUTO_CLOSE_MS;
  closeIdleCine();
  enforceStackScrollConfig();
}

function installIdleCineClose(context) {
  const services = context?.servicesManager?.services ?? cineServices();
  if (cineCleanups.length || !services) {
    armIdleCineClose();
    return;
  }
  const subscribe = (service: any, event: string | undefined, handler: () => void) => {
    if (!event || typeof service?.subscribe !== 'function') return;
    const sub = service.subscribe(event, handler);
    cineCleanups.push(() => sub?.unsubscribe?.());
  };
  const {
    cineService,
    displaySetService,
    viewportGridService,
    cornerstoneViewportService,
    toolGroupService,
  } = services;
  subscribe(cineService, cineService?.EVENTS?.CINE_STATE_CHANGED, closeIdleCine);
  subscribe(displaySetService, displaySetService?.EVENTS?.DISPLAY_SETS_ADDED, armIdleCineClose);
  subscribe(displaySetService, displaySetService?.EVENTS?.DISPLAY_SETS_CHANGED, armIdleCineClose);
  subscribe(viewportGridService, viewportGridService?.EVENTS?.VIEWPORTS_READY, armIdleCineClose);
  subscribe(
    cornerstoneViewportService,
    cornerstoneViewportService?.EVENTS?.VIEWPORT_DATA_CHANGED,
    armIdleCineClose
  );
  subscribe(
    toolGroupService,
    toolGroupService?.EVENTS?.TOOLGROUP_CREATED,
    enforceStackScrollConfig
  );
  const w = stageWindow();
  if (w && typeof w.addEventListener === 'function') {
    // Only trusted input counts as the user taking over; synthetic events never disarm.
    const disarm = (e: Event) => {
      const target = e.target as Element | null;
      const closest = typeof target?.closest === 'function' ? target.closest.bind(target) : null;
      const passive =
        closest && closest(CINE_PASSIVE_INPUT) && !closest('[data-cy^="cine-player"]');
      if (e.isTrusted && !passive) cineArmedUntil = 0;
    };
    for (const type of ['pointerdown', 'keydown']) {
      w.addEventListener(type, disarm, true);
      cineCleanups.push(() => w.removeEventListener?.(type, disarm, true));
    }
  }
  armIdleCineClose();
}

function teardownIdleCineClose() {
  cineArmedUntil = 0;
  cineUserOpened = false;
  cineCleanups.splice(0).forEach((cleanup) => cleanup());
}

function activate(context) {
  if (context?.commandsManager) {
    window.commandsManager = context.commandsManager;
  }
  if (active) {
    Object.assign(active.imaging.ctx, context);
    syncStudyReadyAttribute(active);
    return active;
  }
  active = new Viewer({ ...context });
  window.openpacsViewer = {
    execute: active.execute.bind(active),
    getViewportState: active.getViewportState.bind(active),
    getUndoStackDepth: active.getUndoStackDepth.bind(active),
  };
  if (!document.getElementById('openpacs-sidebar-style')) {
    const style = document.createElement('style');
    style.id = 'openpacs-sidebar-style';
    style.textContent = css;
    document.head.append(style);
  }
  if (window.config?.openpacs?.bridgeEnabled !== false && typeof WebSocket !== 'undefined')
    disconnect = connectBridge(active);
  clearInterval(readyTimer);
  syncStudyReadyAttribute(active);
  readyTimer = setInterval(() => {
    syncStudyReadyAttribute(active);
    closeIdleCine();
  }, 100);
  void active.resume();
  return active;
}
export default {
  id: 'openpacs-cockpit',
  version: '1.0.0',
  preRegistration(context) {
    if (context?.commandsManager) {
      window.commandsManager = context.commandsManager;
    }
  },
  onModeEnter(context) {
    const viewer = activate(context);
    installStageSync(context);
    installIdleCineClose(context);
    if (!launcher && document.body) {
      const host = document.createElement('div');
      host.id = 'openpacs-reading-launcher-host';
      document.body.append(host);
      const root = createRoot(host);
      launcher = { host, root };
      root.render(<PartnerLauncher sessions={sessionsFor(viewer)} />);
    }
  },
  onModeExit() {
    launcher?.root.unmount();
    launcher?.host.remove();
    launcher = undefined;
    teardownStageSync();
    teardownIdleCineClose();
    clearInterval(readyTimer);
    readyTimer = undefined;
    if (typeof document !== 'undefined') {
      document.documentElement.removeAttribute('data-openpacs-study-ready');
    }
    disconnect?.();
    disconnect = undefined;
    active?.destroy();
    delete window.openpacsViewer;
    active = undefined;
  },
  getCommandsModule(context) {
    return {
      defaultContext: 'OPENPACS',
      definitions: {
        getViewportState: { commandFn: (params) => activate(context).getViewportState(params) },
        execute: { commandFn: (request) => activate(context).execute(request) },
      },
    };
  },
  getPanelModule({ commandsManager, extensionManager, servicesManager }) {
    const context = { commandsManager, extensionManager, servicesManager };
    let host: HTMLElement | null = null;
    const roots = new WeakMap<HTMLElement, ReturnType<typeof createRoot>>();
    const ref = (el: HTMLElement | null) => {
      if (el === host) return;
      const previous = host;
      host = el;
      if (previous)
        queueMicrotask(() => {
          if (host !== previous) {
            roots.get(previous)?.unmount();
            roots.delete(previous);
          }
        });
      if (el) {
        const root = roots.get(el) ?? createRoot(el);
        roots.set(el, root);
        root.render(<CockpitSidebar viewer={activate(context)} />);
      }
    };
    function component() {
      const props = {
        className: 'openpacs-island',
        style: { flex: '1 1 0%', minHeight: 0, width: '100%', minWidth: 0, overflow: 'hidden' },
      };
      return window.__OHIF_REACT__
        ? window.__OHIF_REACT__.createElement('div', { ...props, ref })
        : {
            $$typeof: Symbol.for('react.element'),
            type: 'div',
            key: null,
            ref,
            props,
            _owner: null,
          };
    }
    return [
      {
        name: 'cockpit',
        iconName: 'tab-patient-info',
        label: 'OpenPACS',
        iconLabel: 'OpenPACS',
        component,
      },
    ];
  },
};
