const id = '@openpacs/mode-openpacs';
const cockpit = 'openpacs-cockpit.panelModule.cockpit';

/** True inside the /stage iframe or when the host asks for the compact layout with ?embed=1. */
function isEmbedded() {
  if (typeof window === 'undefined') return false;
  if (new URLSearchParams(window.location?.search ?? '').get('embed') === '1') return true;
  try {
    return window.self !== window.top;
  } catch {
    return true; // A cross-origin parent blocks the comparison.
  }
}

export default {
  id,
  async modeFactory({ modeConfiguration, loadModules }) {
    const [longitudinal] = await loadModules(['@ohif/mode-longitudinal']);
    const base = longitudinal.modeFactory({ modeConfiguration });
    const embedded = isEmbedded();
    const width = typeof window !== 'undefined' ? window.innerWidth : Infinity;
    if (embedded && typeof document !== 'undefined')
      document.documentElement?.setAttribute?.('data-openpacs-embedded', '1');
    return {
      ...base,
      id,
      routeName: 'openpacs',
      displayName: 'OpenPACS',
      hide: false,
      extensions: { ...base.extensions },
      routes: base.routes.map((route) => ({
        ...route,
        layoutInstance: {
          ...route.layoutInstance,
          props: {
            ...route.layoutInstance.props,
            // Collapsed Studies drawer keeps OHIF's one-click expand chevron.
            leftPanelClosed: embedded || width < 1100,
            leftPanelResizable: true,
            rightPanels: [
              cockpit,
              ...route.layoutInstance.props.rightPanels.filter((id) => id !== cockpit),
            ],
            rightPanelClosed: embedded ? width < 660 : width < 860,
            rightPanelResizable: true,
            rightPanelInitialExpandedWidth: embedded ? 290 : width < 860 ? 300 : 420,
            rightPanelMinimumExpandedWidth: embedded ? 250 : width < 860 ? 280 : 380,
          },
        },
      })),
    };
  },
};
