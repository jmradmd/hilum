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
  ':root { --openpacs-strip-h: 24px; }',
  'html, body { height: 100%; margin: 0; padding: 0; overflow: hidden; background: #000000; }',
  'body { display: flex; flex-direction: column; }',
  '#openpacs-regulatory-strip {',
  '  flex: 0 0 var(--openpacs-strip-h);',
  '  height: var(--openpacs-strip-h);',
  '  min-height: var(--openpacs-strip-h);',
  '  width: 100%;',
  '  box-sizing: border-box;',
  '  display: flex;',
  '  align-items: center;',
  '  justify-content: safe center;',
  '  gap: 8px;',
  '  padding: 0 10px;',
  '  background: #0b1220;',
  '  color: #cbd5e1;',
  '  border-bottom: 1px solid #1e293b;',
  '  z-index: 40;',
  '  font: 11px/1.2 Inter, system-ui, -apple-system, sans-serif;',
  '  white-space: nowrap;',
  '  overflow-x: auto;',
  '  overflow-y: hidden;',
  '  scrollbar-width: none;',
  '}',
  '#openpacs-regulatory-strip::-webkit-scrollbar { display: none; }',
  '#openpacs-regulatory-strip .openpacs-reg-pill {',
  '  display: inline-flex;',
  '  align-items: center;',
  '  padding: 1px 6px;',
  '  border: 1px solid #475569;',
  '  border-radius: 3px;',
  '  font-size: 10px;',
  '  font-weight: 700;',
  '  letter-spacing: 0.04em;',
  '  color: #e2e8f0;',
  '  background: #111827;',
  '  flex-shrink: 0;',
  '}',
  '#openpacs-regulatory-strip .openpacs-reg-pill.replay {',
  '  color: #fde68a;',
  '  border-color: #b45309;',
  '}',
  '#openpacs-regulatory-strip .openpacs-reg-pill.offline {',
  '  color: #fecaca;',
  '  border-color: #b91c1c;',
  '}',
  '#openpacs-regulatory-strip .openpacs-reg-sep { color: #64748b; flex-shrink: 0; }',
  '#openpacs-regulatory-strip .openpacs-reg-notice { color: #cbd5e1; flex-shrink: 0; }',
  '#openpacs-regulatory-strip .openpacs-reg-status { color: #94a3b8; flex-shrink: 0; }',
  '#root {',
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
    document.body.insertBefore(strip, document.body.firstChild);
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

ensureOpenPACSGlobalStyles();
if (typeof document !== 'undefined') {
  if (document.body) {
    renderRegulatoryStrip(currentStripStatus);
  } else {
    document.addEventListener(
      'DOMContentLoaded',
      function () {
        renderRegulatoryStrip(currentStripStatus);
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
    'OpenPACS'
  );
}
