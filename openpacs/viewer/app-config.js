// SPDX-License-Identifier: Apache-2.0
// Keep OHIF's bundled ONNX Emscripten loader anchored to this same-origin root on reload.
window.__filename = new URL('app-config.js', document.baseURI).href;

var isNarrowViewport = typeof window !== 'undefined' && window.innerWidth < 860;

window.config = {
  openpacs: { identityKeyId: 'hilum-relay', publicPatientBaseUrl: '' },
  routerBasename: '/',
  showStudyList: true,
  investigationalUseDialog: { option: 'never' },
  whiteLabeling: {
    createLogoComponentFn: function (React) {
      window.__OHIF_REACT__ = React;
      return React.createElement(OpenPACSHeader, { React });
    },
  },
  extensions: ['/openpacs-ext/extension.js'],
  modes: ['/openpacs-ext/mode.js'],
  modesConfiguration: {
    '@ohif/mode-longitudinal': {
      routes: {
        0: {
          layoutInstance: {
            props: {
              rightPanels: { $unshift: ['openpacs-cockpit.panelModule.cockpit'] },
              rightPanelClosed: { $set: isNarrowViewport },
              rightPanelResizable: { $set: true },
              rightPanelInitialExpandedWidth: { $set: isNarrowViewport ? 320 : 420 },
              rightPanelMinimumExpandedWidth: { $set: isNarrowViewport ? 280 : 380 },
            },
          },
        },
      },
    },
  },
  defaultDataSourceName: 'orthanc',
  dataSources: [
    {
      namespace: '@ohif/extension-default.dataSourcesModule.dicomweb',
      sourceName: 'orthanc',
      configuration: {
        friendlyName: 'OpenPACS Orthanc',
        name: 'orthanc',
        qidoRoot: '/dicom-web',
        wadoRoot: '/dicom-web',
        wadoUriRoot: '/wado',
        qidoSupportsIncludeField: true,
        imageRendering: 'wadors',
        thumbnailRendering: 'wadors',
        enableStudyLazyLoad: true,
        supportsFuzzyMatching: false,
        supportsWildcard: false,
      },
    },
  ],
};

if (typeof fetch === 'function') {
  fetch('/openpacs-env.json', { cache: 'no-store' })
    .then(function (r) {
      return r.ok ? r.json() : null;
    })
    .then(function (env) {
      var configured = env && (env.publicPatientBaseUrl || env.PUBLIC_PATIENT_BASE_URL);
      if (typeof configured === 'string' && configured.trim()) {
        window.config.openpacs.publicPatientBaseUrl = configured.trim();
        window.config.openpacs.PUBLIC_PATIENT_BASE_URL = configured.trim();
      }
    })
    .catch(function () {
      // DETERMINISTIC_FALLBACK: viewer operates locally when /openpacs-env.json is absent.
    });
}

var OPENPACS_GLOBAL_UX_CSS = [
  ':root { --openpacs-strip-h: 18px; }',
  'html, body { height: 100%; margin: 0; padding: 0; overflow: hidden; background: #000000; }',
  'body { display: flex; flex-direction: column; }',
  '/* Regulatory notice docked as a quiet 18px footer below #root */',
  '#openpacs-regulatory-strip {',
  '  order: 10;',
  '  flex: 0 0 18px;',
  '  height: 18px;',
  '  min-height: 18px;',
  '  width: 100%;',
  '  box-sizing: border-box;',
  '  display: flex;',
  '  align-items: center;',
  '  justify-content: safe center;',
  '  gap: 6px;',
  '  padding: 0 10px;',
  '  background: #0b1220;',
  '  color: #94a3b8;',
  '  border-top: 1px solid #1e293b;',
  '  z-index: 40;',
  '  font-family: Inter, system-ui, -apple-system, sans-serif;',
  '  font-size: 10px;',
  '  line-height: 1.2;',
  '  white-space: nowrap;',
  '  overflow-x: auto;',
  '  overflow-y: hidden;',
  '  scrollbar-width: none;',
  '}',
  '#openpacs-regulatory-strip::-webkit-scrollbar { display: none; }',
  '#openpacs-regulatory-strip .openpacs-reg-pill {',
  '  display: inline-flex;',
  '  align-items: center;',
  '  padding: 0 4px;',
  '  border: 1px solid #334155;',
  '  border-radius: 3px;',
  '  font-size: 9px;',
  '  font-weight: 600;',
  '  line-height: 12px;',
  '  letter-spacing: 0.04em;',
  '  color: #94a3b8;',
  '  background: transparent;',
  '  flex-shrink: 0;',
  '}',
  '#openpacs-regulatory-strip .openpacs-reg-pill.replay { color: #fcd34d; border-color: #78350f; }',
  '#openpacs-regulatory-strip .openpacs-reg-pill.offline { color: #fca5a5; border-color: #7f1d1d; }',
  '#openpacs-regulatory-strip .openpacs-reg-sep { color: #475569; flex-shrink: 0; }',
  '#openpacs-regulatory-strip .openpacs-reg-notice { color: #94a3b8; flex-shrink: 0; }',
  '#openpacs-regulatory-strip .openpacs-reg-status { color: #64748b; flex-shrink: 0; }',
  '#root {',
  '  order: 0;',
  '  flex: 1 1 auto;',
  '  min-height: 0;',
  '  width: 100%;',
  '  height: calc(100vh - var(--openpacs-strip-h)) !important;',
  '  overflow: hidden;',
  '}',
  '#root .h-screen { height: 100% !important; max-height: 100% !important; }',
  '#root [style*="100vh"] { height: calc(100vh - 52px - var(--openpacs-strip-h)) !important; }',
  '',
  '/* Collision-proof 3-region flex OHIF header bar across Study List and Viewer */',
  '#root div:has(> div > [data-cy="return-to-work-list"]) {',
  '  display: flex !important;',
  '  align-items: center !important;',
  '  justify-content: space-between !important;',
  '  gap: 8px !important;',
  '  padding-left: 4px !important;',
  '  padding-right: 4px !important;',
  '  min-width: 0 !important;',
  '}',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div {',
  '  position: static !important;',
  '  top: auto !important;',
  '  left: auto !important;',
  '  right: auto !important;',
  '  transform: none !important;',
  '  min-width: 0;',
  '}',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div:empty { display: none !important; }',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div:has([data-cy="return-to-work-list"]) {',
  '  flex: 0 0 auto !important;',
  '  white-space: nowrap !important;',
  '}',
  '#root [data-cy="return-to-work-list"] { margin-right: 4px !important; white-space: nowrap !important; }',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div.left-1\\/2 {',
  '  flex: 1 1 auto !important;',
  '  min-width: 0 !important;',
  '  display: flex !important;',
  '  align-items: center !important;',
  '  justify-content: safe center !important;',
  '  overflow-x: auto !important;',
  '  overflow-y: hidden !important;',
  '  scrollbar-width: none;',
  '}',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div.left-1\\/2::-webkit-scrollbar { display: none; }',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div.left-1\\/2 > div { flex-shrink: 0; }',
  '#root div:has(> div > [data-cy="return-to-work-list"]) > div.right-0 {',
  '  flex: 0 0 auto !important;',
  '  white-space: nowrap !important;',
  '}',
  '@media (max-width: 900px) {',
  '  #root div:has(> div > [data-cy="return-to-work-list"]) { gap: 4px !important; }',
  '  #root [data-cy="return-to-work-list"] { margin-right: 2px !important; }',
  '  #root div:has(> div > [data-cy="return-to-work-list"]) > div.left-1\\/2 > div { gap: 2px; }',
  '}',
  '@media (max-width: 820px) {',
  '  #root div:has(> div > [data-cy="return-to-work-list"]) > div.left-1\\/2 button {',
  '    padding-left: 4px !important;',
  '    padding-right: 4px !important;',
  '  }',
  '  #root div:has(> div > [data-cy="return-to-work-list"]) > div.left-1\\/2 .gap-\\[4px\\] { gap: 1px !important; }',
  '  #root div:has(> div > [data-cy="return-to-work-list"]) > div.right-0 .mx-1\\.5 {',
  '    margin-left: 3px !important;',
  '    margin-right: 3px !important;',
  '  }',
  '}',
  '',
  '/* Study List date inputs: prevent text/placeholder collision with calendar icon */',
  '#studyDate-start, #studyDate-end {',
  '  padding-left: 7px !important;',
  '  padding-right: 26px !important;',
  '  min-width: 98px !important;',
  '  font-size: 12.5px !important;',
  '  text-overflow: ellipsis;',
  '  box-sizing: border-box !important;',
  '}',
  '#root div:has(> div > #studyDate-start) { gap: 4px !important; }',
  '#root div:has(> #studyDate-start), #root div:has(> #studyDate-end) {',
  '  min-width: 98px;',
  '  flex: 1 1 98px;',
  '}',
  '#root div:has(> #studyDate-start) > svg.lucide-calendar,',
  '#root div:has(> #studyDate-end) > svg.lucide-calendar {',
  '  right: 6px !important;',
  '  width: 14px !important;',
  '  height: 14px !important;',
  '  pointer-events: none;',
  '  opacity: 0.85;',
  '}',
  '',
  '/* Study List responsive table, filter alignment, and expanded mode button wrap */',
  '#root .h-screen div.h-full.w-full:has(table) { overflow-x: auto !important; }',
  '#root .h-screen .container.relative.m-auto {',
  '  max-width: min(1400px, 100%) !important;',
  '  width: 100% !important;',
  '  padding-left: 14px;',
  '  padding-right: 14px;',
  '  box-sizing: border-box;',
  '}',
  '#root .h-screen table { min-width: 0; }',
  '#root .h-screen table td.px-4 { padding-left: 10px !important; padding-right: 10px !important; min-width: 0; }',
  '#root .h-screen .bg-primary-dark .flex.w-full.flex-row > div {',
  '  min-width: 0;',
  '  padding-left: 10px !important;',
  '  padding-right: 4px;',
  '  box-sizing: border-box;',
  '}',
  '#root .h-screen .bg-primary-dark .flex.w-full.flex-row > div:first-child { padding-left: 36px !important; }',
  '#root table td[colspan] .flex.flex-row.gap-2 {',
  '  flex-wrap: wrap !important;',
  '  row-gap: 8px !important;',
  '}',
  '@media (max-width: 1180px) {',
  '  #root .h-screen div.h-full.w-full:has(table) > div {',
  '    min-width: 1140px !important;',
  '    width: max(100%, 1140px) !important;',
  '  }',
  '  #root .h-screen div.h-full.w-full:has(table) > div > div:first-child > div:first-child,',
  '  #root .h-screen div.h-full.w-full:has(table) > div > div:last-child > div.grow {',
  '    position: sticky;',
  '    left: 0;',
  '    width: 100vw;',
  '    max-width: 100%;',
  '    box-sizing: border-box;',
  '  }',
  '  #root .h-screen .container.relative.m-auto { max-width: none !important; padding-left: 10px; padding-right: 10px; }',
  '  #root table td[colspan] > div.pl-12 { padding-left: 16px !important; padding-right: 12px !important; }',
  '  #root table td[colspan] .flex.flex-row.gap-2 {',
  '    position: sticky;',
  '    left: 16px;',
  '    max-width: calc(100vw - 36px);',
  '  }',
  '}',
].join('\n');

function ensureOpenPACSGlobalStyles() {
  if (typeof document === 'undefined') return;
  var head = document.head || document.documentElement;
  if (!head || document.getElementById('openpacs-global-ux-style')) return;
  var style = document.createElement('style');
  style.id = 'openpacs-global-ux-style';
  style.textContent = OPENPACS_GLOBAL_UX_CSS;
  head.appendChild(style);
}

var currentStripStatus = {};

function renderRegulatoryStrip(status) {
  if (typeof document === 'undefined' || !document.body) return;
  if (status) currentStripStatus = status;
  var strip = document.getElementById('openpacs-regulatory-strip');
  if (!strip) {
    strip = document.createElement('div');
    strip.id = 'openpacs-regulatory-strip';
    strip.setAttribute('data-openpacs-header-notices', '1');
    strip.setAttribute('role', 'region');
    strip.setAttribute('aria-label', 'Regulatory notice');
  }
  // Dock at the very bottom of the viewport, after #root (CSS order: 10 keeps it there).
  if (strip.parentNode !== document.body || strip.nextSibling) {
    document.body.appendChild(strip);
  }
  var sidebarMounted = Boolean(document.querySelector('[data-testid="openpacs-sidebar"]'));
  var s = currentStripStatus || {};
  strip.textContent = '';

  var synthetic = document.createElement('span');
  synthetic.className = 'badge synthetic openpacs-reg-pill';
  synthetic.textContent = 'SYNTHETIC DATA';
  strip.appendChild(synthetic);

  var sep = document.createElement('span');
  sep.className = 'openpacs-reg-sep';
  sep.setAttribute('aria-hidden', 'true');
  sep.textContent = '\u00b7';
  strip.appendChild(sep);

  var notice = document.createElement('span');
  notice.className = 'openpacs-reg-notice';
  notice.textContent = 'Not FDA-cleared — research and evaluation use.';
  strip.appendChild(notice);

  if (s.replay) {
    var replay = document.createElement('span');
    replay.className = 'badge replay openpacs-reg-pill replay';
    replay.textContent = 'REPLAY';
    strip.appendChild(replay);
  }

  if (s.offline && !sidebarMounted) {
    var offline = document.createElement('span');
    offline.className = 'openpacs-reg-pill offline';
    offline.textContent = 'AI offline — deterministic';
    strip.appendChild(offline);
  }

  if (s.unavailable) {
    var unavailable = document.createElement('span');
    unavailable.className = 'openpacs-reg-status';
    unavailable.textContent = 'Viewer status unavailable';
    strip.appendChild(unavailable);
  }
}

// Hilum Option 1A mark: outer stroke path and inner accent path (64x64 viewBox).
var HILUM_MARK_OUTER_PATH =
  'M37 32C37 31.52 37.22 31.07 37.6 30.78C41.26 27.92 43.8 24.11 45.3 19.73C46.45 16.39 44.68 12.75 41.33 11.6C37.99 10.45 34.35 12.22 33.2 15.57C31.21 21.35 28.39 25.5 21.8 25.5C21.08 25.5 20.89 25.17 20.65 24.6C19.59 22.01 19 19.4 19 16.4C19 9 24.4 4 32 4C47.2 4 57.3 16.6 57.3 32C57.3 47.4 47.2 60 32 60C24.4 60 19 55 19 47.6C19 44.6 19.59 41.99 20.65 39.4C20.89 38.83 21.08 38.5 21.8 38.5C28.39 38.5 31.21 42.65 33.2 48.43C34.35 51.78 37.99 53.55 41.33 52.4C44.68 51.25 46.45 47.61 45.3 44.27C43.8 39.89 41.26 36.08 37.6 33.22C37.22 32.93 37 32.48 37 32Z';
var HILUM_MARK_INNER_PATH =
  'M6.7 32C6.7 30.09 8.24 28.55 10.15 28.55H21.8C30.4 28.55 33.54 23.93 36.08 16.56C36.68 14.81 38.59 13.88 40.34 14.48C42.09 15.08 43.02 16.99 42.42 18.74C41.04 22.74 39.05 25.77 35.72 28.38C34.6 29.25 33.95 30.58 33.95 32C33.95 33.42 34.6 34.75 35.72 35.62C39.05 38.23 41.04 41.26 42.42 45.26C43.02 47.01 42.09 48.92 40.34 49.52C38.59 50.12 36.68 49.19 36.08 47.44C33.54 40.07 30.4 35.45 21.8 35.45H10.15C8.24 35.45 6.7 33.91 6.7 32Z';
var HILUM_LIGHT_MARK_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">' +
  '<path fill="#0F172A" d="' + HILUM_MARK_OUTER_PATH + '"/>' +
  '<path fill="#2563EB" d="' + HILUM_MARK_INNER_PATH + '"/>' +
  '</svg>';
var HILUM_FAVICON_HREF = 'data:image/svg+xml,' + encodeURIComponent(HILUM_LIGHT_MARK_SVG);

function ensureHilumFavicon() {
  if (typeof document === 'undefined' || typeof document.querySelectorAll !== 'function') return;
  var head = document.head || document.documentElement;
  if (!head) return;
  var existing = document.querySelectorAll('link[rel~="icon"]');
  var link = null;
  for (var i = 0; i < existing.length; i++) {
    if (!link && existing[i].getAttribute('data-hilum-favicon') === '1') link = existing[i];
  }
  for (var j = 0; j < existing.length; j++) {
    if (existing[j] !== link && existing[j].parentNode) existing[j].parentNode.removeChild(existing[j]);
  }
  if (!link) {
    link = document.createElement('link');
    link.setAttribute('data-hilum-favicon', '1');
    head.appendChild(link);
  }
  if (link.getAttribute('rel') !== 'icon') link.setAttribute('rel', 'icon');
  if (link.getAttribute('type') !== 'image/svg+xml') link.setAttribute('type', 'image/svg+xml');
  if (link.getAttribute('href') !== HILUM_FAVICON_HREF) link.setAttribute('href', HILUM_FAVICON_HREF);
}

// /stage integration: coalesced viewport resize plus pane focus and Alt+digit forwarding.
var STAGE_RESIZE_DELAYS = [80, 220];
var stageResizeFrame = null;
var stageResizeTimers = [];

function runStageResizeTick() {
  if (typeof window === 'undefined') return;
  try {
    if (typeof window.dispatchEvent === 'function' && typeof Event === 'function') {
      window.dispatchEvent(new Event('resize'));
    }
  } catch (err) {
    if (typeof console !== 'undefined' && console.debug) {
      console.debug('OpenPACS resize event deferred:', err);
    }
  }
  try {
    if (typeof window.__OPENPACS_TRIGGER_RESIZE__ === 'function') window.__OPENPACS_TRIGGER_RESIZE__();
  } catch (err) {
    if (typeof console !== 'undefined' && console.debug) {
      console.debug('OpenPACS viewport resize deferred:', err);
    }
  }
}

function scheduleStageResize() {
  if (typeof window === 'undefined') return;
  if (typeof window.__OPENPACS_STAGE_SCHEDULE__ === 'function') {
    window.__OPENPACS_STAGE_SCHEDULE__();
    return;
  }
  if (stageResizeFrame !== null && typeof cancelAnimationFrame === 'function') {
    cancelAnimationFrame(stageResizeFrame);
  }
  stageResizeFrame = null;
  for (var i = 0; i < stageResizeTimers.length; i++) clearTimeout(stageResizeTimers[i]);
  stageResizeTimers = [];
  if (typeof requestAnimationFrame === 'function') {
    stageResizeFrame = requestAnimationFrame(function () {
      stageResizeFrame = null;
      runStageResizeTick();
    });
  } else {
    stageResizeTimers.push(setTimeout(runStageResizeTick, 0));
  }
  for (var j = 0; j < STAGE_RESIZE_DELAYS.length; j++) {
    stageResizeTimers.push(setTimeout(runStageResizeTick, STAGE_RESIZE_DELAYS[j]));
  }
}

var stageResizeObserver = null;
var stageObservedRoot = null;
var stageObservedSizes = typeof WeakMap === 'function' ? new WeakMap() : null;

function observeStageResize() {
  if (typeof ResizeObserver !== 'function' || typeof document === 'undefined') return;
  if (!stageResizeObserver) {
    stageResizeObserver = new ResizeObserver(function (entries) {
      var changed = false;
      for (var i = 0; i < entries.length; i++) {
        var rect = entries[i].contentRect || {};
        var w = Math.round(rect.width || 0);
        var h = Math.round(rect.height || 0);
        if (w <= 0 || h <= 0) {
          if (stageObservedSizes) stageObservedSizes.set(entries[i].target, { w: 0, h: 0 });
          continue;
        }
        var prev = stageObservedSizes && stageObservedSizes.get(entries[i].target);
        if (prev && prev.w === w && prev.h === h) continue;
        if (stageObservedSizes) stageObservedSizes.set(entries[i].target, { w: w, h: h });
        if (prev) changed = true;
      }
      if (changed) scheduleStageResize();
    });
    if (document.documentElement) stageResizeObserver.observe(document.documentElement);
  }
  var root = typeof document.getElementById === 'function' ? document.getElementById('root') : null;
  if (root && root !== stageObservedRoot) {
    if (stageObservedRoot) stageResizeObserver.unobserve(stageObservedRoot);
    stageObservedRoot = root;
    stageResizeObserver.observe(root);
  }
}

function stageDigitKey(e) {
  if (!e || !e.altKey || e.ctrlKey || e.metaKey) return null;
  if (['1', '2', '3', '0'].indexOf(e.key) >= 0) return e.key;
  if (['Digit1', 'Digit2', 'Digit3', 'Digit0'].indexOf(e.code) >= 0) return e.code.slice(5);
  return null;
}

function installOpenPACSStageSync() {
  if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') return;
  if (!window.__OPENPACS_STAGE_RESIZE_CONFIG__) {
    window.__OPENPACS_STAGE_RESIZE_CONFIG__ = true;
    window.addEventListener('message', function (event) {
      if (event && event.data && event.data.type === 'hilum:stage-resize') scheduleStageResize();
    });
  }
  observeStageResize();
  if (window.__OPENPACS_STAGE_INPUT__) return;
  window.__OPENPACS_STAGE_INPUT__ = 'app-config';
  window.addEventListener(
    'pointerdown',
    function () {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({ type: 'hilum:pane-focus', pane: 'pacs' }, '*');
      }
    },
    true
  );
  window.addEventListener('keydown', function (e) {
    if (!(window.parent && window.parent !== window)) return;
    var key = stageDigitKey(e);
    if (!key) return;
    e.preventDefault();
    window.parent.postMessage({ type: 'hilum:stage-key', key: key }, '*');
  });
}

ensureOpenPACSGlobalStyles();
ensureHilumFavicon();
installOpenPACSStageSync();
if (typeof document !== 'undefined') {
  if (document.body) {
    renderRegulatoryStrip(currentStripStatus);
  } else if (typeof document.addEventListener === 'function') {
    document.addEventListener(
      'DOMContentLoaded',
      function () {
        renderRegulatoryStrip(currentStripStatus);
        ensureHilumFavicon();
        observeStageResize();
      },
      { once: true }
    );
  }
}

function OpenPACSHeader({ React }) {
  const [status, setStatus] = React.useState({});
  React.useEffect(() => {
    ensureOpenPACSGlobalStyles();
    renderRegulatoryStrip(status);
  }, [status]);
  React.useEffect(() => {
    ensureHilumFavicon();
    installOpenPACSStageSync();
    let mounted = true;
    let unsubscribe;
    let observer;
    if (typeof MutationObserver !== 'undefined' && typeof document !== 'undefined' && document.body) {
      let lastMounted = Boolean(document.querySelector('[data-testid="openpacs-sidebar"]'));
      observer = new MutationObserver(() => {
        const nowMounted = Boolean(document.querySelector('[data-testid="openpacs-sidebar"]'));
        if (nowMounted !== lastMounted) {
          lastMounted = nowMounted;
          renderRegulatoryStrip();
        }
      });
      observer.observe(document.body, { childList: true, subtree: true });
    }
    import('/openpacs-ext/extension.js')
      .then((module) => {
        if (mounted) unsubscribe = module.subscribeStatus(setStatus);
      })
      .catch(() => {
        if (mounted) setStatus({ unavailable: true });
      });
    return () => {
      mounted = false;
      unsubscribe?.();
      observer?.disconnect();
    };
  }, []);
  return React.createElement(
    'span',
    {
      'data-openpacs-logo': '1',
      style: {
        display: 'inline-flex',
        alignItems: 'center',
        gap: 6,
        color: '#F1F5F9',
        fontSize: 15,
        fontWeight: 700,
        letterSpacing: '-0.01em',
        lineHeight: 1.2,
        whiteSpace: 'nowrap',
      },
    },
    React.createElement(
      'svg',
      {
        xmlns: 'http://www.w3.org/2000/svg',
        viewBox: '0 0 64 64',
        width: 18,
        height: 18,
        fill: 'none',
        'aria-hidden': 'true',
        focusable: 'false',
        style: { flexShrink: 0, display: 'block' },
      },
      React.createElement('path', { fill: '#F8FAFC', d: HILUM_MARK_OUTER_PATH }),
      React.createElement('path', { fill: '#38BDF8', d: HILUM_MARK_INNER_PATH })
    ),
    'OpenPACS'
  );
}
