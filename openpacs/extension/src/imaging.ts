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
  /** SOP Instance UID displayed at `sliceIndex` (null when the pane is empty). */
  sopInstanceUID: string | null;
  /** 1-based frame number inside `sopInstanceUID` (null when the pane is empty). */
  frame1: number | null;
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
    sopInstanceUID: null,
    frame1: null,
    voi: null,
    camera: null,
    syncGroups: [],
  };
}
/** One displayed image position: the exact DICOM frame behind a viewport stack index. */
export type FrameRef = {
  studyUID: string | null;
  seriesUID: string | null;
  sopUID: string | null;
  frame1: number;
  viewportIndex0: number;
};
export type FrameTarget = { sop_instance_uid?: string; frame?: number; slice_index?: number };
const uidPattern = /^[0-9]+(?:\.[0-9]+)*$/;
/**
 * Reads SOP Instance UID and 1-based frame number from a Cornerstone image ID.
 * Handles WADO-RS (`.../instances/<sop>/frames/<n>`) and WADO-URI (`objectUID=<sop>`) forms.
 */
export function parseImageId(imageId: unknown): { sop: string | null; frame1: number | null } {
  const id = String(imageId ?? '');
  const sop =
    /\/instances\/([0-9.]+)(?:\/|$|\?)/.exec(id)?.[1] ??
    /[?&]objectUID=([0-9.]+)(?:&|$)/.exec(id)?.[1] ??
    null;
  const frame = /\/frames\/(\d+)(?:\/|$|\?)/.exec(id)?.[1];
  return {
    sop: sop && uidPattern.test(sop) ? sop : null,
    frame1: frame !== undefined && Number(frame) >= 1 ? Number(frame) : null,
  };
}
function frameCount(value: unknown) {
  const n = Number(value);
  return Number.isInteger(n) && n >= 1 ? n : 1;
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
        this.locate(pane);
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
    v.sopInstanceUID = null;
    v.frame1 = null;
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
    const live = this.currentIndex(v);
    if (live !== undefined) v.sliceIndex = live;
    this.locate(v);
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
  /** Live Cornerstone stack index, or undefined when no live viewport reports one. */
  currentIndex(v: Pane): number | undefined {
    const vp = this.live(v.viewportId);
    const index = vp?.getCurrentImageIdIndex?.() ?? vp?.getSliceIndex?.();
    return Number.isInteger(index) && index >= 0 ? index : undefined;
  }
  /**
   * Authoritative frame map for a pane: one entry per viewport stack position.
   * Live viewports are read from `getImageIds()` in display order, so reversed CT/MR stacks
   * and multi-frame clips map `sopUID` + `frame1` to the exact `viewportIndex0`. Without a live
   * stack (headless or still loading) the instance metadata is expanded frame by frame.
   */
  frameMap(v: Pane): FrameRef[] {
    const ds = this.dataset(v.displaySetInstanceUID);
    const images: any[] = instances(ds);
    const base = { studyUID: v.studyInstanceUID, seriesUID: v.seriesInstanceUID };
    const ids = this.live(v.viewportId)?.getImageIds?.();
    if (Array.isArray(ids) && ids.length) {
      const seen = new Map<string, number>();
      return ids.map((id, viewportIndex0) => {
        const parsed = parseImageId(id);
        const sopUID =
          parsed.sop ??
          images.find((i) => i.imageId === id || (i.imageId && String(id).startsWith(i.imageId)))
            ?.SOPInstanceUID ??
          null;
        // Without an explicit `/frames/<n>`, frames of one instance arrive in ascending order.
        const occurrence = (seen.get(sopUID ?? String(id)) ?? 0) + 1;
        seen.set(sopUID ?? String(id), occurrence);
        return { ...base, sopUID, frame1: parsed.frame1 ?? occurrence, viewportIndex0 };
      });
    }
    // `numImageFrames` counts every image in a stack, so it describes per-instance frames only
    // when the series holds a single (multi-frame) instance.
    const single = images.length === 1 ? ds?.numImageFrames : undefined;
    const refs: FrameRef[] = [];
    for (const image of images) {
      const count = frameCount(image?.NumberOfFrames ?? single ?? 1);
      for (let frame1 = 1; frame1 <= count; frame1++)
        refs.push({
          ...base,
          sopUID: image?.SOPInstanceUID ?? null,
          frame1,
          viewportIndex0: refs.length,
        });
    }
    if (!refs.length && Number(ds?.numImageFrames) > 0)
      for (let i = 0; i < frameCount(ds.numImageFrames); i++)
        refs.push({ ...base, sopUID: null, frame1: i + 1, viewportIndex0: i });
    return refs;
  }
  /** Frame map for a viewport (the active one by default). */
  resolveFrames(viewportId?: string): FrameRef[] {
    return this.frameMap(this.pane(viewportId));
  }
  /**
   * Resolves a jump target to a viewport stack index, or -1 when the series lacks it.
   * `slice_index` is a display position; `sop_instance_uid` + `frame` (1-based, default 1)
   * names an exact DICOM frame. A bare `frame` is accepted only for single-instance clips.
   */
  resolveTargetIndex(v: Pane, ds: any, params: FrameTarget, refs = this.frameMap(v)): number {
    const count = refs.length || Number(ds?.numImageFrames) || 0;
    if (params.slice_index !== undefined) {
      const index = params.slice_index;
      return Number.isInteger(index) && index >= 0 && index < count ? index : -1;
    }
    const frame1 = params.frame ?? 1;
    if (!Number.isInteger(frame1) || frame1 < 1) return -1;
    let sop = params.sop_instance_uid;
    if (!sop) {
      const sops = new Set(refs.map((r) => r.sopUID));
      if (sops.size !== 1 || params.frame === undefined) return -1;
      sop = [...sops][0] ?? undefined;
      if (!sop) return -1;
    }
    return refs.find((r) => r.sopUID === sop && r.frame1 === frame1)?.viewportIndex0 ?? -1;
  }
  /** Updates `sopInstanceUID` / `frame1` on a pane from its current `sliceIndex`. */
  locate(v: Pane, refs?: FrameRef[]) {
    if (!v.displaySetInstanceUID) {
      v.sopInstanceUID = null;
      v.frame1 = null;
      return;
    }
    const ref = (refs ?? this.frameMap(v))[v.sliceIndex];
    v.sopInstanceUID = ref?.sopUID ?? null;
    v.frame1 = ref ? ref.frame1 : null;
  }
  /**
   * Seeks a pane to a stack index with the live Cornerstone viewport and confirms the
   * displayed index actually moved. Pane state only changes after a confirmed seek, so a
   * refusing or failing viewport never reports movement that did not happen.
   */
  async slice(v: Pane, index: number, refs?: FrameRef[], aborted?: () => boolean) {
    const vp = this.live(v.viewportId);
    const read = () => {
      const now = vp?.getCurrentImageIdIndex?.();
      return Number.isInteger(now) ? (now as number) : undefined;
    };
    try {
      if (vp?.setImageIdIndex) await vp.setImageIdIndex(index);
      else if (vp?.scroll) {
        const from = read() ?? vp.getSliceIndex?.() ?? v.sliceIndex;
        if (index !== from) vp.scroll(index - from);
      } else if (this.ctx.commandsManager)
        await this.ctx.commandsManager.runCommand('jumpToImage', {
          viewportId: v.viewportId,
          imageIndex: index,
        });
      else if (vp) throw new CommandError('UNSUPPORTED', 'Image navigation unavailable.');
      vp?.render?.();
    } catch (error) {
      if (error instanceof CommandError) throw error;
      throw new CommandError('SEEK_FAILED', 'The viewport could not move to that image.', true);
    }
    if (vp && read() !== undefined) {
      const end = performance.now() + 4000;
      while (read() !== index) {
        if (this.closed) throw new CommandError('VIEWER_CLOSED', 'Viewer closed.');
        if (aborted?.()) {
          v.sliceIndex = read() ?? v.sliceIndex;
          this.locate(v, refs);
          return;
        }
        if (performance.now() >= end) {
          v.sliceIndex = read() ?? v.sliceIndex;
          this.locate(v, refs);
          throw new CommandError(
            'SEEK_FAILED',
            'The viewport did not move to the requested image.',
            true
          );
        }
        await wait();
      }
    }
    v.sliceIndex = index;
    this.locate(v, refs);
  }
  /** Compatibility view of the frame map used by world-point and key-image lookups. */
  frames(v: Pane) {
    return this.frameMap(v).map((r) => ({ sop_instance_uid: r.sopUID, frame: r.frame1 }));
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
        const refs = this.frameMap(v);
        let target = saved.sopInstanceUID
          ? this.resolveTargetIndex(v, null, { sop_instance_uid: saved.sopInstanceUID, frame: saved.frame1 ?? 1 }, refs)
          : -1;
        if (target < 0) target = saved.sliceIndex;
        const current = this.currentIndex(v) ?? v.sliceIndex;
        if (current !== target || v.sliceIndex !== target) await this.slice(v, target, refs);
        else this.locate(v, refs);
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
