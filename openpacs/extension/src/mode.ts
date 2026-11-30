const id = '@openpacs/mode-openpacs';
const cockpit = 'openpacs-cockpit.panelModule.cockpit';

export default {
  id,
  async modeFactory({ modeConfiguration, loadModules }) {
    const [longitudinal] = await loadModules(['@ohif/mode-longitudinal']);
    const base = longitudinal.modeFactory({ modeConfiguration });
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
            rightPanels: [
              cockpit,
              ...route.layoutInstance.props.rightPanels.filter((id) => id !== cockpit),
            ],
            rightPanelClosed: typeof window !== 'undefined' ? window.innerWidth < 860 : false,
            rightPanelResizable: true,
            rightPanelInitialExpandedWidth:
              typeof window !== 'undefined' && window.innerWidth < 860 ? 320 : 420,
            rightPanelMinimumExpandedWidth:
              typeof window !== 'undefined' && window.innerWidth < 860 ? 280 : 380,
          },
        },
      })),
    };
  },
};
