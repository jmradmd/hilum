// SPDX-License-Identifier: Apache-2.0
// Keep OHIF's bundled ONNX Emscripten loader anchored to this same-origin root on reload.
window.__filename = new URL('app-config.js', document.baseURI).href;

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
              rightPanelClosed: {
                $set: typeof window !== 'undefined' ? window.innerWidth < 860 : false,
              },
              rightPanelResizable: { $set: true },
              rightPanelInitialExpandedWidth: { $set: 420 },
              rightPanelMinimumExpandedWidth: { $set: 380 },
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

function OpenPACSHeader({ React }) {
  const [status, setStatus] = React.useState({});
  React.useEffect(() => {
    let mounted = true;
    let unsubscribe;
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
    };
  }, []);
  const el = React.createElement;
  const pill = { border: '1px solid #64748B', borderRadius: 4, padding: '1px 5px', fontSize: 11 };
  const sidebarMounted =
    typeof document !== 'undefined' && Boolean(document.querySelector('[data-testid="openpacs-sidebar"]'));
  return el(
    'span',
    {
      'data-openpacs-header-notices': '1',
      style: {
        display: 'inline-flex',
        alignItems: 'center',
        flexWrap: 'wrap',
        gap: 6,
        color: '#E5E7EB',
        lineHeight: 1.25,
      },
    },
    el('strong', null, 'OpenPACS'),
    el('span', { className: 'badge synthetic', style: pill }, 'SYNTHETIC DATA'),
    el('small', null, 'Not FDA-cleared — research and evaluation use.'),
    status.replay && el('span', { className: 'badge replay', style: pill }, 'REPLAY'),
    status.offline && !sidebarMounted && el('span', { style: pill }, 'AI offline — deterministic'),
    status.unavailable && el('small', null, 'Viewer status unavailable')
  );
}
