import { createRoot } from 'react-dom/client';
import { CockpitSidebar } from './CockpitSidebar';
import { Viewer, connectBridge } from './viewerCommands';
import css from './sidebar.css';
export { subscribeStatus } from './api';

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
  readyTimer = setInterval(() => syncStudyReadyAttribute(active), 100);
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
    activate(context);
  },
  onModeExit() {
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
        style: { height: '100%', width: '100%', minWidth: 0 },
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
        iconName: 'tab-clinical-trial',
        label: 'OpenPACS',
        iconLabel: 'OpenPACS',
        component,
      },
    ];
  },
};
