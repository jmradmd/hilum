// SPDX-License-Identifier: Apache-2.0
// Keep OHIF's bundled ONNX Emscripten loader anchored to this same-origin root on reload.
window.__filename = new URL('app-config.js', document.baseURI).href;

// Embedded in the /stage iframe (or ?embed=1): collapse the Studies drawer and keep the cockpit compact.
var isEmbeddedViewer =
  typeof window !== 'undefined' &&
  (new URLSearchParams(window.location.search).get('embed') === '1' ||
    (function () {
      try {
        return window.self !== window.top;
      } catch (err) {
        return true;
      }
    })());
var viewerWidth = typeof window !== 'undefined' ? window.innerWidth : 1600;
var isNarrowViewport = viewerWidth < 860;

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
              leftPanelClosed: { $set: isEmbeddedViewer || viewerWidth < 1100 },
              leftPanelResizable: { $set: true },
              rightPanels: { $unshift: ['openpacs-cockpit.panelModule.cockpit'] },
              rightPanelClosed: { $set: true },
              rightPanelResizable: { $set: true },
              rightPanelInitialExpandedWidth: {
                $set: isEmbeddedViewer ? 290 : isNarrowViewport ? 300 : 420,
              },
              rightPanelMinimumExpandedWidth: {
                $set: isEmbeddedViewer ? 250 : isNarrowViewport ? 280 : 380,
              },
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
  '/* Trackpad jitter: Cornerstone leaves |deltaY| < 1 wheel events unhandled, so a two-finger',
  '   gesture used to chain into the page (and the /stage host) and bounce or flash scrollbars. */',
  'html, body { overscroll-behavior: none; }',
  '.viewport-wrapper, .cornerstone-viewport-element {',
  '  overflow: hidden !important;',
  '  overscroll-behavior: none;',
  '}',
  '[data-cy="viewport-grid"], [data-cy="viewport-pane"] { overscroll-behavior: none; }',
  '/* Scrollable panes reserve their scrollbar lane so it never changes the panel width. */',
  '.ohif-scrollbar, [data-theme="pacs"] {',
  '  scrollbar-gutter: stable;',
  '  overscroll-behavior: contain;',
  '}',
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
  '/* Viewport corner overlays: each corner keeps to its half so W/L and instance text never collide */',
  '[data-cy="viewport-overlay-top-left"], [data-cy="viewport-overlay-bottom-left"] {',
  '  max-width: calc(50% - 12px) !important;',
  '  overflow: hidden !important;',
  '}',
  '/* An empty top-right corner leaves the full width to the series description. */',
  '[data-cy="viewport-overlay-top-left"]:has(+ [data-cy="viewport-overlay-top-right"]:empty),',
  '[data-cy="viewport-overlay-top-left"]:has(~ [data-cy="viewport-overlay-top-right"]:empty) {',
  '  max-width: calc(100% - 24px) !important;',
  '}',
  '[data-cy="viewport-overlay-top-right"], [data-cy="viewport-overlay-bottom-right"] {',
  '  max-width: calc(50% - 24px) !important;',
  '  overflow: hidden !important;',
  '  text-align: right;',
  '}',
  '[data-cy^="viewport-overlay-"] > *, [data-cy^="viewport-overlay-"] .overlay-item {',
  '  min-width: 0 !important;',
  '  max-width: 100%;',
  '  flex-wrap: wrap !important;',
  '  column-gap: 4px;',
  '}',
  '[data-cy="viewport-overlay-top-right"] > *, [data-cy="viewport-overlay-bottom-right"] > *,',
  '[data-cy="viewport-overlay-top-right"] .overlay-item, [data-cy="viewport-overlay-bottom-right"] .overlay-item {',
  '  justify-content: flex-end;',
  '}',
  '[data-cy^="viewport-overlay-"] span {',
  '  flex-shrink: 1 !important;',
  '  min-width: 0;',
  '  max-width: 100%;',
  '  overflow: hidden;',
  '  text-overflow: ellipsis;',
  '  white-space: nowrap;',
  '}',
  '@media (max-width: 1100px) {',
  '  [data-cy^="viewport-overlay-"], [data-cy^="viewport-overlay-"] * {',
  '    font-size: 12px !important;',
  '    line-height: 16px !important;',
  '  }',
  '}',
  '',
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

  // The /stage host already shows the regulatory notice, so the embedded strip keeps only
  // the compact SYNTHETIC DATA badge (and status pills) to avoid a duplicate notice.
  if (!isEmbeddedViewer) {
    var sep = document.createElement('span');
    sep.className = 'openpacs-reg-sep';
    sep.setAttribute('aria-hidden', 'true');
    sep.textContent = '\u00b7';
    strip.appendChild(sep);

    var notice = document.createElement('span');
    notice.className = 'openpacs-reg-notice';
    notice.textContent = 'Not FDA-cleared — research and evaluation use.';
    strip.appendChild(notice);
  }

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

// Display-layer series labels for OHIF overlays and the study browser. Only on-screen text
// changes; DICOM metadata, display sets and agent context keep the original description.
var OPENPACS_SERIES_LABELS = [
  [/^R common femoral vein,\s*comp(?:ression)?$/i, 'RIGHT COMMON FEMORAL VEIN, COMPRESSION'],
  [/^R great saphenous junction,\s*comp(?:ression)?$/i, 'RIGHT GREAT SAPHENOUS JUNCTION, COMPRESSION'],
  [/^R femoral vein mid thigh,\s*comp(?:ression)?$/i, 'RIGHT FEMORAL VEIN MID THIGH, COMPRESSION'],
  [/^R popliteal vein,\s*comp(?:ression)?$/i, 'RIGHT POPLITEAL VEIN, COMPRESSION'],
];
var openpacsSeriesObserver = null;

function openpacsSeriesLabel(text) {
  var trimmed = String(text || '').trim();
  if (!trimmed) return null;
  for (var i = 0; i < OPENPACS_SERIES_LABELS.length; i++) {
    if (OPENPACS_SERIES_LABELS[i][0].test(trimmed)) return OPENPACS_SERIES_LABELS[i][1];
  }
  return null;
}

function relabelSeriesTextNode(node) {
  var parent = node.parentElement;
  // The cockpit sidebar formats its own labels.
  if (!parent || (parent.closest && parent.closest('[data-theme="pacs"]'))) return;
  var label = openpacsSeriesLabel(node.nodeValue);
  if (label && node.nodeValue !== label) node.nodeValue = label;
}

function relabelSeriesText(root) {
  if (!root) return;
  if (root.nodeType === 3) {
    relabelSeriesTextNode(root);
    return;
  }
  if (root.nodeType !== 1 || typeof document.createTreeWalker !== 'function') return;
  var walker = document.createTreeWalker(root, 4);
  for (var node = walker.nextNode(); node; node = walker.nextNode()) relabelSeriesTextNode(node);
}

function installSeriesLabels() {
  if (openpacsSeriesObserver || typeof MutationObserver === 'undefined') return;
  if (typeof document === 'undefined' || !document.body) return;
  relabelSeriesText(document.body);
  openpacsSeriesObserver = new MutationObserver(function (records) {
    for (var i = 0; i < records.length; i++) {
      var record = records[i];
      if (record.type === 'characterData') relabelSeriesText(record.target);
      for (var j = 0; j < record.addedNodes.length; j++) relabelSeriesText(record.addedNodes[j]);
    }
  });
  openpacsSeriesObserver.observe(document.body, { childList: true, subtree: true, characterData: true });
}

// Hilum F1 Master mark: pure single-path SVG (96x96 viewBox). The favicon sets it on a
// white disc so the dark mark stays legible on dark browser tabs.
var HILUM_F1_PATH =
  'M14.4,43.6 C14.1,40.8 14,38.0 14,35 C14,22 24,12 41,12 C67,12 84,27 84,48 C84,69 67,84 41,84 C24,84 14,74 14,61 C14,58.0 14.1,55.2 14.4,52.4 L32,51.6 C41.5,51.3 48.2,57.6 55.8,68.2 C57.5,70.6 60.8,70.5 62.1,68.0 C63.0,66.3 62.6,64.2 61.2,62.6 C56.2,56.9 52.8,53.7 50.6,52.2 C49.0,51.1 49.4,50.7 51.4,50.7 L65.8,50.7 C68.1,50.7 69.6,49.5 69.6,48.0 C69.6,46.5 68.1,45.3 65.8,45.3 L51.4,45.3 C49.4,45.3 49.0,44.9 50.6,43.8 C52.8,42.3 56.2,39.1 61.2,33.4 C62.6,31.8 63.0,29.7 62.1,28.0 C60.8,25.5 57.5,25.4 55.8,27.8 C48.2,38.4 41.5,44.7 32,44.4 Z';
var HILUM_LIGHT_MARK_SVG =
  '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96" role="img" aria-label="Hilum">' +
  '<circle cx="48" cy="48" r="46" fill="#FFFFFF"/>' +
  '<path fill="#0F172A" d="' + HILUM_F1_PATH + '"/>' +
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
// Sub-pixel rounding flips and transient 1-2px scrollbar or layout wobble must not resize
// the WebGL canvases, which would reflow the layout and feed this observer again.
var STAGE_RESIZE_MIN_DELTA = 2;

function observeStageResize() {
  if (typeof ResizeObserver !== 'function' || typeof document === 'undefined') return;
  if (!stageResizeObserver) {
    stageResizeObserver = new ResizeObserver(function (entries) {
      var changed = false;
      for (var i = 0; i < entries.length; i++) {
        var rect = entries[i].contentRect || {};
        var w = rect.width || 0;
        var h = rect.height || 0;
        if (w <= 0 || h <= 0) {
          if (stageObservedSizes) stageObservedSizes.set(entries[i].target, { w: 0, h: 0 });
          continue;
        }
        var prev = stageObservedSizes && stageObservedSizes.get(entries[i].target);
        if (
          prev &&
          Math.abs(prev.w - w) <= STAGE_RESIZE_MIN_DELTA &&
          Math.abs(prev.h - h) <= STAGE_RESIZE_MIN_DELTA
        )
          continue;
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

// Key the /stage host handles: Alt+1/2/3/0 for panes, Escape to leave focus. Typing is never taken.
function stageDigitKey(e) {
  if (!e) return null;
  var target = e.target;
  if (target && typeof target.closest === 'function' &&
      target.closest('input,textarea,select,[contenteditable],[contenteditable="true"]')) {
    return null;
  }
  if (e.key === 'Escape' && !e.altKey && !e.ctrlKey && !e.metaKey) return 'Escape';
  if (!e.altKey || e.ctrlKey || e.metaKey) return null;
  if (['1', '2', '3', '0'].indexOf(e.key) >= 0) return e.key;
  if (['Digit1', 'Digit2', 'Digit3', 'Digit0'].indexOf(e.code) >= 0) return e.code.slice(5);
  return null;
}

var HILUM_LOOPBACK_ORIGIN = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$/;
var hilumStageOriginCache = null;

/** Serialized origin of a loopback URL, or null. A default port is dropped, as in MessageEvent.origin. */
function hilumLoopbackOrigin(value, exact) {
  if (typeof value !== 'string' || !value) return null;
  if (exact && !HILUM_LOOPBACK_ORIGIN.test(value)) return null;
  try {
    var origin = new URL(value).origin;
    return HILUM_LOOPBACK_ORIGIN.test(origin) ? origin : null;
  } catch (err) {
    return null;
  }
}

/**
 * The /stage host that embeds this viewer: a loopback ?stage_origin=, else a loopback
 * referrer, else port 3100 on this host. Resolved once, since OHIF routing may drop the query.
 */
function hilumStageOrigin() {
  if (hilumStageOriginCache) return hilumStageOriginCache;
  var loc = window.location;
  var param = null;
  try {
    param = new URLSearchParams(loc.search).get('stage_origin');
  } catch (err) {
    param = null;
  }
  var referrer = typeof document === 'undefined' ? null : document.referrer;
  hilumStageOriginCache =
    hilumLoopbackOrigin(param, true) ||
    hilumLoopbackOrigin(referrer, false) ||
    loc.protocol + '//' + loc.hostname + ':3100';
  return hilumStageOriginCache;
}

function installOpenPACSStageSync() {
  if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') return;
  if (!window.__OPENPACS_STAGE_RESIZE_CONFIG__) {
    window.__OPENPACS_STAGE_RESIZE_CONFIG__ = true;
    window.addEventListener('message', function (event) {
      if (!event || !event.data) return;
      if (event.origin === hilumStageOrigin() && event.data.type === 'hilum:stage-resize') {
        scheduleStageResize();
        return;
      }
      if (
        (event.source === window.parent || event.source === window.top || event.source === window) &&
        (event.origin === hilumStageOrigin() || event.source === window) &&
        event.data.type === 'hilum:scenario-variant'
      ) {
        var rawVariant =
          typeof event.data.variant === 'string' ? event.data.variant.trim().toUpperCase() : '';
        window.__OPENPACS_STAGE_VARIANT__ = {
          variant: rawVariant === '3A' || rawVariant === '3B' ? rawVariant : null,
          threadId: typeof event.data.threadId === 'string' ? event.data.threadId.trim() : '',
          resetEpisode: event.data.resetEpisode === true,
        };
      }
    });
  }
  observeStageResize();
  if (window.__OPENPACS_STAGE_INPUT__) return;
  window.__OPENPACS_STAGE_INPUT__ = 'app-config';
  window.addEventListener(
    'pointerdown',
    function () {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({ type: 'hilum:pane-focus', pane: 'pacs' }, hilumStageOrigin());
      }
    },
    true
  );
  window.addEventListener('keydown', function (e) {
    if (!(window.parent && window.parent !== window)) return;
    var key = stageDigitKey(e);
    if (!key) return;
    // Escape still closes OHIF menus and dialogs; it is only forwarded.
    if (key !== 'Escape') e.preventDefault();
    window.parent.postMessage({ type: 'hilum:stage-key', key: key }, hilumStageOrigin());
  });
}

ensureOpenPACSGlobalStyles();
ensureHilumFavicon();
installOpenPACSStageSync();
if (typeof document !== 'undefined') {
  if (document.body) {
    renderRegulatoryStrip(currentStripStatus);
    installSeriesLabels();
  } else if (typeof document.addEventListener === 'function') {
    document.addEventListener(
      'DOMContentLoaded',
      function () {
        renderRegulatoryStrip(currentStripStatus);
        installSeriesLabels();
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
    installSeriesLabels();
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
        viewBox: '0 0 96 96',
        width: 18,
        height: 18,
        'aria-hidden': 'true',
        focusable: 'false',
        style: { flexShrink: 0, display: 'block' },
      },
      React.createElement('path', { fill: '#F8FAFC', d: HILUM_F1_PATH })
    ),
    'OpenPACS'
  );
}
