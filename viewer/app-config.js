// SPDX-License-Identifier: Apache-2.0
// Keep OHIF's bundled ONNX Emscripten loader anchored to this same-origin root on reload.
window.__filename = new URL('app-config.js', document.baseURI).href;

window.config = {
  routerBasename: '/',
  showStudyList: true,
  investigationalUseDialog: { option: 'never' },
  whiteLabeling: {
    createLogoComponentFn: function (React) {
      return React.createElement(
        'span',
        {
          style: {
            color: '#E5E7EB',
            fontWeight: 600,
            fontSize: '15px',
            letterSpacing: '-0.01em',
            paddingLeft: '4px',
          },
        },
        'OpenPACS',
      );
    },
  },
  extensions: [],
  modes: [],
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
