declare module 'openpacs:validate' {
  export default function validate(request: unknown): boolean;
}
declare module '*.css' {
  const css: string;
  export default css;
}
declare module '*.wav' {
  const url: string;
  export default url;
}
interface Window {
  __OHIF_REACT__?: typeof import('react');
  openpacsViewer?: Pick<
    import('./viewerCommands').Viewer,
    'execute' | 'getViewportState' | 'getUndoStackDepth'
  >;
  commandsManager?: any;
  config: any;
}
