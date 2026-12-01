export const presets = {
  liver: [150, 60],
  lung: [1500, -600],
  bone: [2000, 500],
  soft_tissue: [400, 40],
  pe: [700, 100],
  abdomen: [400, 50],
  mediastinum: [350, 50],
  angio: [700, 200],
  brain: [80, 40],
  stroke: [40, 40],
  subdural: [200, 80],
};
/** CT Hounsfield presets wash out ultrasound and MRI pixels, so both refuse them. */
export function ctWindowBlocked(modality: string | null, p: { preset?: string }) {
  if (['series_default', 'default'].includes(p.preset as string)) return '';
  if (modality === 'US') return 'CT windows are unavailable on ultrasound';
  if (modality === 'MR' && p.preset) return 'CT windows are unavailable on MRI';
  return '';
}
export class CommandError extends Error {
  constructor(
    public code: string,
    message: string,
    public retryable = false
  ) {
    super(message);
  }
}
export function requireValue(ok: unknown, code: string, message: string): asserts ok {
  if (!ok) throw new CommandError(code, message);
}
export function instances(ds) {
  return ds?.instances?.length ? ds.instances : (ds?.images ?? []);
}
export function field(ds, key) {
  return ds?.[key] ?? instances(ds)[0]?.[key] ?? ds?.instance?.[key];
}
export function plane(ds) {
  const orientation = field(ds, 'ImageOrientationPatient');
  if (orientation?.length === 6) {
    const [a, b, c, d, e, f] = orientation.map(Number);
    const normal = [Math.abs(b * f - c * e), Math.abs(c * d - a * f), Math.abs(a * e - b * d)];
    const largest = Math.max(...normal);
    return largest < 0.9 ? 'oblique' : ['sagittal', 'coronal', 'axial'][normal.indexOf(largest)];
  }
  return (
    ds?.plane ??
    /\b(axial|coronal|sagittal|oblique)\b/i
      .exec(field(ds, 'SeriesDescription') ?? '')?.[1]
      .toLowerCase()
  );
}
type VOI = { windowWidth: number; windowCenter: number };
export type Pane = {
  viewportId: string;
  displaySetInstanceUIDs: string[];
  displaySetInstanceUID: string | null;
  studyInstanceUID: string | null;
  seriesInstanceUID: string | null;
  modality: string | null;
  frameOfReferenceUID: string | null;
  sliceIndex: number;
  voi: VOI | null;
  camera: any;
  syncGroups: { id: string; type: string; source: boolean; target: boolean }[];
};
export type Snapshot = {
  layout: { rows: number; columns: number };
  activeViewportId: string;
  viewports: Pane[];
  sync: { scroll: boolean; voi: boolean };
};
function blank(viewportId: string): Pane {
  return {
    viewportId,
    displaySetInstanceUIDs: [],
    displaySetInstanceUID: null,
    studyInstanceUID: null,
    seriesInstanceUID: null,
    modality: null,
    frameOfReferenceUID: null,
    sliceIndex: 0,
    voi: null,
    camera: null,
    syncGroups: [],
  };
}
const wait = () => new Promise((resolve) => setTimeout(resolve, 25));
async function settle(read: () => boolean, message: string) {
  const end = performance.now() + 4000;
  while (!read()) {
    if (performance.now() >= end) throw new CommandError('VIEWPORT_NOT_READY', message, true);
    await wait();
  }
}
export class Imaging {
  state: Snapshot = {
    layout: { rows: 1, columns: 1 },
    activeViewportId: 'viewport-0',
    viewports: [blank('viewport-0')],
    sync: { scroll: false, voi: false },
  };
  constructor(readonly ctx: any) {}
  closed = false;
  get services() {
    requireValue(!this.closed, 'VIEWER_CLOSED', 'Viewer closed.');
    return this.ctx.servicesManager?.services ?? {};
  }
  get grid() {
    return this.services.viewportGridService;
  }
  get displays(): any[] {
    return (
      this.services.displaySetService?.getActiveDisplaySets?.() ??
      this.services.displaySetService?.activeDisplaySets ??
      []
    );
  }
  dataset(uid) {
    if (!uid || typeof uid !== 'string') return undefined;
    return (
      this.services.displaySetService?.getDisplaySetByUID?.(uid) ??
      this.displays.find((d) => d.displaySetInstanceUID === uid)
    );
  }
  live(id) {
    if (!id || typeof id !== 'string') return undefined;
    return this.services.cornerstoneViewportService?.getCornerstoneViewport?.(id);
  }
  pane(id?: string) {
    const v = this.state.viewports.find(
      (v) => v.viewportId === (id ?? this.state.activeViewportId)
    );
    requireValue(v, 'UNKNOWN_VIEWPORT', 'Viewport is unavailable.');
    return v;
  }
  label(v: Pane, ids: string[]) {
    const ds = this.dataset(ids[0]);
    Object.assign(v, {
      displaySetInstanceUIDs: [...ids],
      displaySetInstanceUID: ids[0] ?? null,
      seriesInstanceUID: field(ds, 'SeriesInstanceUID') ?? null,
      studyInstanceUID: field(ds, 'StudyInstanceUID') ?? null,
      modality: field(ds, 'Modality') ?? null,
      frameOfReferenceUID: field(ds, 'FrameOfReferenceUID') ?? null,
    });
  }
  snapshot(): Snapshot {
    const grid = this.grid?.getState?.();
    const raw = grid?.viewports;
    const entries: [string, any][] =
      raw instanceof Map ? [...raw.entries()] : Object.entries(raw ?? {});
    if (entries.length) {
      const panes = entries.map(([key, item]) => {
        const id = item.viewportId ?? item.viewportOptions?.viewportId ?? key;
        const ids = item.displaySetInstanceUIDs ?? [];
        let pane = this.state.viewports.find((v) => v.viewportId === id);
        if (!pane || pane.displaySetInstanceUID !== (ids[0] ?? null)) pane = blank(id);
        this.label(pane, ids);
        const vp = this.live(id);
        if (vp) {
          pane.camera = vp.getCamera?.() ?? null;
          pane.frameOfReferenceUID ??= vp.getFrameOfReferenceUID?.() ?? null;
          pane.sliceIndex =
            vp.getCurrentImageIdIndex?.() ?? vp.getSliceIndex?.() ?? pane.sliceIndex;
          const range = vp.getProperties?.()?.voiRange;
          if (range)
            pane.voi = {
              windowWidth: range.upper - range.lower,
              windowCenter: (range.upper + range.lower) / 2,
            };
          const sg = this.services.syncGroupService;
          const engineId = vp.renderingEngineId ?? vp.getRenderingEngine?.()?.id;
          if (sg?.getSynchronizersForViewport && typeof engineId === 'string' && engineId) {
            pane.syncGroups = (sg.getSynchronizersForViewport(id) ?? [])
              .map((s) => ({
                id: s.id,
                type: String(sg.getSynchronizerType?.(s) ?? ''),
                source: Boolean(s.hasSourceViewport?.(engineId, id)),
                target: Boolean(s.hasTargetViewport?.(engineId, id)),
              }))
              .filter((s) => ['imageslice', 'stackimage', 'voi'].includes(s.type.toLowerCase()));
          }
        }
        return pane;
      });
      this.state = {
        viewports: panes,
        activeViewportId: grid.activeViewportId ?? panes[0].viewportId,
        layout: {
          rows: grid.layout?.numRows ?? this.state.layout.rows,
          columns: grid.layout?.numCols ?? this.state.layout.columns,
        },
        sync: {
          scroll: panes.some((v) => v.syncGroups.some((g) => g.type !== 'voi')),
          voi: panes.some((v) => v.syncGroups.some((g) => g.type === 'voi')),
        },
      };
    }
    return structuredClone(this.state);
  }
  async layout(rows: number, columns: number, desired?: Pane[]) {
    const old = this.state.viewports;
    const used = new Set(old.map((v) => v.viewportId));
    const next = Array.from({ length: rows * columns }, (_, i) => {
      const existing = desired?.[i] ?? old[i];
      if (existing) return existing;
      let id = 'openpacs-viewport-' + i;
      while (used.has(id)) id += '-new';
      used.add(id);
      return blank(id);
    });
    const grid = this.grid;
    if (grid) {
      const oldGrid = grid.getState?.()?.viewports;
      await grid.setLayout({
        numRows: rows,
        numCols: columns,
        findOrCreateViewport: (index) => {
          const pane = next[index],
            base = oldGrid?.get?.(pane.viewportId);
          return {
            ...base,
            viewportId: pane.viewportId,
            displaySetInstanceUIDs: pane.displaySetInstanceUIDs,
            viewportOptions: { ...base?.viewportOptions, viewportId: pane.viewportId },
            displaySetOptions: base?.displaySetOptions ?? [{}],
          };
        },
      });
      if (oldGrid instanceof Map)
        await settle(() => {
          const now = grid.getState();
          return (
            now.viewports.size === next.length &&
            (now.layout?.numRows ?? rows) === rows &&
            (now.layout?.numCols ?? columns) === columns
          );
        }, 'Waiting for the new layout.');
    }
    this.state.layout = { rows, columns };
    this.state.viewports = structuredClone(next);
    if (!next.some((v) => v.viewportId === this.state.activeViewportId))
      this.state.activeViewportId = next[0].viewportId;
    this.snapshot();
  }
  async assign(v: Pane, ids: string[]) {
    if (this.grid?.setDisplaySetsForViewports) {
      await this.grid.setDisplaySetsForViewports([
        { viewportId: v.viewportId, displaySetInstanceUIDs: ids },
      ]);
    } else if (this.grid) {
      await this.grid.setDisplaySetsForViewport({
        viewportId: v.viewportId,
        displaySetInstanceUIDs: ids,
      });
    }
    this.label(v, ids);
    v.sliceIndex = 0;
    v.voi = null;
    if (ids.length && this.services.cornerstoneViewportService?.getViewportInfo) {
      await settle(() => {
        const info = this.services.cornerstoneViewportService.getViewportInfo(v.viewportId);
        const data = info?.getViewportData?.() ?? info?.viewportData;
        const displayed =
          data?.data?.[0]?.displaySetInstanceUID ?? data?.data?.displaySetInstanceUID;
        const vp = this.live(v.viewportId);
        if (displayed && displayed !== ids[0]) return false;
        const image = vp?.getCurrentImageId?.();
        const expected = instances(this.dataset(ids[0]));
        return (
          !!vp &&
          (image
            ? expected.some((i) => image.includes(i.SOPInstanceUID) || image === i.imageId)
            : displayed === ids[0])
        );
      }, 'The selected series has not finished loading.');
    }
  }
  async window(v: Pane, value: VOI | null) {
    const vp = this.live(v.viewportId);
    if (value && vp?.setProperties) {
      const half = value.windowWidth / 2;
      vp.setProperties({
        voiRange: { lower: value.windowCenter - half, upper: value.windowCenter + half },
      });
    } else if (!value && vp?.resetToDefaultProperties) {
      vp.resetToDefaultProperties();
    } else if (!value && vp?.resetProperties) {
      vp.resetProperties();
    } else if (this.ctx.commandsManager) {
      const name = value ? 'setWindowLevel' : 'resetViewport';
      await this.ctx.commandsManager.runCommand(name, { viewportId: v.viewportId, ...value });
    } else if (vp) throw new CommandError('UNSUPPORTED', 'Window adjustment unavailable.');
    vp?.render?.();
    v.voi = value;
  }
  async preset(v: Pane, p) {
    if (['series_default', 'default'].includes(p.preset)) {
      const ds = this.dataset(v.displaySetInstanceUID);
      const image = instances(ds)[v.sliceIndex] ?? instances(ds)[0];
      const first = (n) => Number(Array.isArray(n) ? n[0] : n);
      const width = first(image?.WindowWidth),
        center = first(image?.WindowCenter);
      if (Number.isFinite(width) && width > 0 && Number.isFinite(center)) {
        await this.window(v, { windowWidth: width, windowCenter: center });
        return;
      }
    }
    const blocked = ctWindowBlocked(v.modality, p);
    requireValue(!blocked, 'INVALID_PARAMS', blocked);
    const values = p.preset ? presets[p.preset] : [p.window_width, p.window_center];
    await this.window(v, values ? { windowWidth: values[0], windowCenter: values[1] } : null);
  }
  async slice(v: Pane, index: number) {
    const vp = this.live(v.viewportId);
    if (vp?.setImageIdIndex) await vp.setImageIdIndex(index);
    else if (vp?.scroll) vp.scroll(index - (vp.getSliceIndex?.() ?? v.sliceIndex));
    else if (this.ctx.commandsManager)
      await this.ctx.commandsManager.runCommand('jumpToImage', {
        viewportId: v.viewportId,
        imageIndex: index,
      });
    vp?.render?.();
    v.sliceIndex = index;
  }
  frames(v: Pane) {
    const images = instances(this.dataset(v.displaySetInstanceUID));
    const frames = images.flatMap((image) =>
      Array.from({ length: Number(image.NumberOfFrames) || 1 }, (_, i) => ({
        sop_instance_uid: image.SOPInstanceUID,
        frame: i + 1,
      }))
    );
    const ids = this.live(v.viewportId)?.getImageIds?.();
    if (!ids?.length) return frames;
    return ids.map((id) => {
      const sop =
        /\/instances\/([\d.]+)/.exec(id)?.[1] ??
        images.find((i) => i.imageId === id)?.SOPInstanceUID;
      return { sop_instance_uid: sop, frame: Number(/\/frames\/(\d+)/.exec(id)?.[1] ?? 1) };
    });
  }
  sync(v: Pane, groups: Pane['syncGroups']) {
    const sg = this.services.syncGroupService,
      vp = this.live(v.viewportId),
      engine = vp?.renderingEngineId ?? vp?.getRenderingEngine?.()?.id;
    if (sg && typeof engine === 'string' && engine && typeof v.viewportId === 'string' && v.viewportId) {
      for (const g of v.syncGroups) sg.removeViewportFromSyncGroup(v.viewportId, engine, g.id);
      if (groups.length) sg.addViewportToSyncGroup(v.viewportId, engine, groups);
    }
    v.syncGroups = structuredClone(groups);
  }
  async restore(s: Snapshot) {
    this.state.viewports.forEach((v) => this.sync(v, []));
    const relayout =
      this.state.layout.rows !== s.layout.rows ||
      this.state.layout.columns !== s.layout.columns ||
      this.state.viewports.some((v, i) => v.viewportId !== s.viewports[i]?.viewportId);
    if (relayout) await this.layout(s.layout.rows, s.layout.columns, s.viewports);
    for (const [i, saved] of s.viewports.entries()) {
      const v = this.state.viewports[i];
      if (
        relayout ||
        JSON.stringify(v.displaySetInstanceUIDs) !== JSON.stringify(saved.displaySetInstanceUIDs)
      )
        await this.assign(v, saved.displaySetInstanceUIDs);
      if (saved.displaySetInstanceUID || v.voi || saved.voi) {
        if (v.sliceIndex !== saved.sliceIndex) await this.slice(v, saved.sliceIndex);
        await this.window(v, saved.voi);
        if (saved.camera) {
          const vp = this.live(v.viewportId);
          vp?.setCamera?.(saved.camera);
          vp?.render?.();
        }
      }
    }
    s.viewports.forEach((v, i) => this.sync(this.state.viewports[i], v.syncGroups));
    this.state.sync = structuredClone(s.sync);
    const active =
      this.state.viewports[s.viewports.findIndex((v) => v.viewportId === s.activeViewportId)];
    if (active) {
      this.state.activeViewportId = active.viewportId;
      this.grid?.setActiveViewportId?.(active.viewportId);
    }
  }
}
