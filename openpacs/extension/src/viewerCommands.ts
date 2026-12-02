import validate from 'openpacs:validate';
import {
  Imaging,
  CommandError,
  requireValue,
  field,
  instances,
  ctWindowBlocked,
  presets,
  type Pane,
  type Snapshot,
} from './imaging';
import { capture, comparison, compile, currentStudy } from './hanging';
import { isDicomUid } from './api';
import {
  COMMUNICATION_TIMELINE_TEMPLATE,
  communication,
  verifiedCommunicationTimeline,
} from './jcsVerify';

const TIMELINE_PREFIX = COMMUNICATION_TIMELINE_TEMPLATE.split('{')[0];
const isTimelineSummary = (line: string) =>
  TIMELINE_PREFIX.trim().length > 0 && line.startsWith(TIMELINE_PREFIX);

export const envelope = (command: string, params: object = {}) => ({
  contract_version: '1.1.0',
  protocol: 'openpacs.viewer/1',
  id: crypto.randomUUID(),
  command,
  params,
});
type Saved = { state: Snapshot; url: string; study: string | null; action: string };
type Result =
  | { ok: true; command: string; result: any; elapsed_ms: number }
  | { ok: false; command: string; error: { code: string; message: string; retryable: boolean } };
export type Receipt = { id: string; action: string };
export type ReportState = {
  findings: string;
  impression: string;
  /** Rendered communication section: verified receipt plus confirmed communication inserts. */
  communication: string;
  /** Human-confirmed verified communication inserts, preserved across receipt polls. */
  communicationEntries: string[];
  /** Human-confirmed text added after signing; the signed base text never changes. */
  addendum: string;
  signed: boolean;
  heldInDraft: boolean;
};
/**
 * Report state. The base fields stay enumerable so serialised and compared report payloads keep
 * their established shape; versioning metadata is non-enumerable but fully readable and writable.
 */
function reportState(): ReportState {
  const report = { findings: '', impression: '', communication: '', signed: false };
  for (const [key, value] of Object.entries({
    communicationEntries: [] as string[],
    addendum: '',
    heldInDraft: false,
  }))
    Object.defineProperty(report, key, { value, writable: true, configurable: true });
  return report as ReportState;
}
export type CineFrame = { sop_instance_uid: string; frame1: number };
export type CinePlan = {
  study_instance_uid?: string;
  series_instance_uid: string;
  frames?: CineFrame[];
  start_frame1?: number;
  end_frame1?: number;
  fps?: number;
  window_preset?: string;
  viewport_id?: string;
};
export type CineStatus = { playing: boolean; current: number; total: number };
const cineAction = 'Scrolled cine';
/** Commands that only read state and may run alongside cine playback. */
const readOnly = new Set(['getViewportState', 'getMeasurements']);
/**
 * Schedules one cine tick and returns its cancel function. A hidden frame pauses
 * requestAnimationFrame, so it falls back to a timer that keeps playback and Stop responsive.
 */
const nextFrame = (callback: () => void): (() => void) => {
  const hidden = typeof document !== 'undefined' && document.hidden === true;
  if (!hidden && typeof requestAnimationFrame === 'function') {
    const handle = requestAnimationFrame(() => callback());
    return () => {
      if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(handle);
    };
  }
  const handle = setTimeout(callback, 16);
  return () => clearTimeout(handle);
};
/** Bridge session ids accepted by viewer-bridge registration. */
const bridgeSessionId = /^[A-Za-z0-9._~-]{1,128}$/;
function cineRate(modality: string | null, ds: any) {
  if (modality === 'US') {
    const frameTime = Number(field(ds, 'FrameTime'));
    if (Number.isFinite(frameTime) && frameTime > 0) return 1000 / frameTime;
    for (const key of ['CineRate', 'RecommendedDisplayFrameRate']) {
      const rate = Number(field(ds, key));
      if (Number.isFinite(rate) && rate > 0) return rate;
    }
    return 19;
  }
  return 12;
}
export type Approval = { command: string; params: any; resolve: (allow: boolean) => void };
type MeasurementSource = {
  referenced_sop_instance_uid: string;
  referenced_sop_class_uid?: string;
  frame_number: number;
};
const handoffKey = 'openpacs.navigation.v1';
const actions = {
  setLayout: 'Changed layout',
  selectSeries: 'Selected series',
  jumpToSlice: 'Moved to slice',
  jumpToWorldPoint: 'Located point',
  openStudy: 'Opened study',
  'openpacs.loadComparison': 'Opened comparison',
};
export class Viewer extends EventTarget {
  readonly imaging: Imaging;
  readonly history = new Map<string, Saved>();
  private queue = Promise.resolve();
  private active = true;
  private pendingRestore?: Saved;
  private acceptedIds = new Set<string>();
  private drafts: { id: string; study: string | null; origin: string; [k: string]: any }[] = [];
  /** Verified source image of each single-image measurement, captured at creation. */
  private sources = new Map<string, MeasurementSource>();
  /** Open agent turn: every change it makes shares one Undo entry under this id. */
  private turn: string | null = null;
  report: ReportState = reportState();
  cineStatus: CineStatus | null = null;
  private cineGeneration = 0;
  private cine?: { generation: number; stop: (reason: string) => void };
  readonly dispatches = new Map<string, any>();
  threadId = '';
  restoreError = '';
  receipt: Receipt | null = null;
  approval: Approval | null = null;
  constructor(context: any) {
    super();
    this.imaging = new Imaging(context);
    const stored = sessionStorage.getItem(handoffKey);
    if (stored) {
      sessionStorage.removeItem(handoffKey);
      try {
        const data = JSON.parse(stored);
        if (data.to === location.pathname + location.search && Date.now() - data.at < 60000) {
          this.history = new Map(data.entries.slice(-20));
          this.pendingRestore = data.restore;
          this.receipt = data.receipt;
        }
      } catch {
        this.restoreError = 'Saved viewport history could not be read.';
      }
    }
  }
  getViewportState(params: { viewport_id?: string } = {}) {
    const s = this.imaging.snapshot();
    const panes = s.viewports.map((v) => ({
      ...v,
      viewport_id: v.viewportId,
      series_instance_uid: v.seriesInstanceUID,
      sop_instance_uid: v.sopInstanceUID,
      frame1: v.frame1,
      slice_count: v.displaySetInstanceUID ? this.imaging.resolveFrames(v.viewportId).length : 0,
      image: { study_instance_uid: v.studyInstanceUID },
      voi: v.voi && {
        ...v.voi,
        window_width: v.voi.windowWidth,
        window_center: v.voi.windowCenter,
      },
    }));
    if (!params.viewport_id) return { ...s, viewports: panes };
    const pane = panes.find((v) => v.viewport_id === params.viewport_id);
    requireValue(pane, 'UNKNOWN_VIEWPORT', 'Viewport is unavailable.');
    return pane;
  }
  getUndoStackDepth() {
    return this.history.size;
  }
  /**
   * Opens an agent turn. Until `endTurn`, every change keeps the view from before the turn as
   * one Undo entry under the returned id, so a single Undo reverts the whole turn.
   */
  beginTurn(): string {
    this.turn = crypto.randomUUID();
    return this.turn;
  }
  endTurn(id: string) {
    if (this.turn === id) this.turn = null;
  }
  notify() {
    this.dispatchEvent(new Event('change'));
  }
  destroy() {
    this.active = false;
    this.stopCine('closed');
    this.imaging.closed = true;
    this.approval?.resolve(false);
  }
  /**
   * Measurements on the current study. Each includes its verified source image when one was
   * captured at creation; `getMeasurements` keeps the original command shape.
   */
  measurements() {
    return this.drafted().map((d) => ({ ...d, ...this.sources.get(d.id) }));
  }
  private drafted() {
    return this.drafts
      .filter((d) => d.study === currentStudy(this.imaging))
      .map((d) => structuredClone(d));
  }
  acceptMeasurement(id: string) {
    const d = this.drafts.find((d) => d.id === id && d.study === currentStudy(this.imaging));
    requireValue(d, 'NOT_FOUND', 'Measurement unavailable.');
    d.origin = 'human_accepted';
    this.notify();
  }
  resume() {
    const ready = this.restoreNavigation();
    this.queue = ready.catch((e) => {
      this.restoreError = e.message;
      this.notify();
    });
    return this.queue;
  }
  private async restoreNavigation() {
    const saved = this.pendingRestore;
    if (!saved) return;
    const im = this.imaging;
    const end = performance.now() + 15000;
    while (
      this.active &&
      !im.displays.some((d) => field(d, 'StudyInstanceUID') === saved.study) &&
      performance.now() < end
    )
      await new Promise((r) => setTimeout(r, 60));
    if (!this.active) return;
    for (const v of saved.state.viewports) {
      if (!v.displaySetInstanceUID) continue;
      if (
        !im.displays.some((d) => field(d, 'SeriesInstanceUID') === v.seriesInstanceUID) &&
        v.studyInstanceUID !== saved.study
      )
        await comparison(im, {
          current_study_instance_uid: saved.study,
          prior_study_instance_uid: v.studyInstanceUID,
        });
      const ds = im.displays.find(
        (d) =>
          field(d, 'StudyInstanceUID') === v.studyInstanceUID &&
          field(d, 'SeriesInstanceUID') === v.seriesInstanceUID
      );
      requireValue(ds, 'NOT_FOUND', 'Original series unavailable.');
      v.displaySetInstanceUIDs = [ds.displaySetInstanceUID];
      v.displaySetInstanceUID = ds.displaySetInstanceUID;
    }
    im.snapshot();
    await im.restore(saved.state);
    this.pendingRestore = undefined;
    this.notify();
  }
  private navigate(to: string, restore?: Saved) {
    this.stopCine('navigated');
    const target = new URL(to, location.href);
    requireValue(
      target.origin === location.origin && ['/openpacs', '/viewer'].includes(target.pathname),
      'INVALID_PARAMS',
      'Invalid study destination.'
    );
    sessionStorage.setItem(
      handoffKey,
      JSON.stringify({
        to,
        at: Date.now(),
        entries: [...this.history],
        receipt: this.receipt,
        restore,
      })
    );
    location.assign(to);
  }
  private confirm(command: string, params: any) {
    return new Promise<boolean>((resolve) => {
      const complete = (value: boolean) => {
        clearTimeout(timer);
        this.approval = null;
        this.notify();
        resolve(value);
      };
      const timer = setTimeout(() => complete(false), 30000);
      this.approval = { command, params: structuredClone(params), resolve: complete };
      this.notify();
    });
  }
  execute(request: unknown): Promise<Result> {
    let input: any;
    try {
      input = structuredClone(request);
    } catch {
      return Promise.resolve({
        ok: false,
        command: 'unknown',
        error: {
          code: 'INVALID_PARAMS',
          message: 'Expected a data-only command.',
          retryable: false,
        },
      });
    }
    if (!readOnly.has(input?.command)) this.stopCine('command');
    return this.serial(() => this.dispatch(input));
  }
  /** Runs work after every queued command and cine seek, one at a time. */
  private serial<T>(work: () => Promise<T>): Promise<T> {
    const run = this.queue.then(work);
    this.queue = run.then(
      () => undefined,
      () => undefined
    );
    return run;
  }
  /**
   * Records an Undo entry and returns the id it is stored under. Inside a turn the first entry
   * is stored under the turn id and later changes only relabel it, so the pre-turn view wins.
   */
  private remember(id: string, saved: Saved, turn: string | null = this.turn): string {
    const anchor = turn ? this.history.get(turn) : undefined;
    id = turn ?? id;
    if (anchor) anchor.action = saved.action;
    else {
      this.history.set(id, saved);
      if (this.history.size > 20) this.history.delete(this.history.keys().next().value!);
    }
    this.receipt = { id, action: saved.action };
    return id;
  }
  /**
   * Returns insert text only when it exactly matches a statement rebuilt from signed thread
   * data: the Joint Commission acknowledgment receipt (`human_ack_ref`) or the verified
   * communication timeline / verbal consult summary.
   */
  private async verifiedCommunication(
    thread: string,
    p: { text: string; human_ack_ref?: string }
  ): Promise<string> {
    let failure: unknown;
    if (p.human_ack_ref) {
      try {
        const sentence = await communication(thread, p.human_ack_ref);
        if (sentence && sentence === p.text) return sentence;
      } catch (error) {
        failure = error;
      }
    }
    try {
      const timeline = await verifiedCommunicationTimeline(thread);
      const match = [timeline.text, timeline.timeline, timeline.verbalConsult].find(
        (candidate) => candidate && candidate === p.text
      );
      if (match) return match;
    } catch (error) {
      failure ??= error;
    }
    if (failure) throw failure;
    throw new CommandError(
      'UNVERIFIED',
      p.human_ack_ref
        ? 'Text differs from the verified acknowledgment.'
        : 'Text differs from the verified communication record.'
    );
  }
  /** Stops cine playback; the pre-cine view stays one Undo away. */
  stopCine(reason = 'stopped') {
    this.cine?.stop(reason);
  }
  /**
   * Plays a cine plan on one viewport. The view before playback (series, frame and window) is
   * captured first and committed as a single Undo entry when playback completes or stops.
   * With `turnId`, playback is the last step of that agent turn: its entry joins the turn's
   * entry and the turn closes when playback ends, before any interrupting command runs.
   */
  async executeAnimated(plan: CinePlan, turnId?: string): Promise<Result> {
    const command = 'executeAnimated';
    const started = performance.now();
    const fail = (error: unknown, restoreFailed = false): Result => ({
      ok: false,
      command,
      error: {
        code: error instanceof CommandError ? error.code : 'VIEWER_ERROR',
        message:
          (error instanceof Error ? error.message : 'Cine playback failed.') +
          (restoreFailed ? ' Previous layout could not be fully restored.' : ''),
        retryable: error instanceof CommandError && error.retryable,
      },
    });
    this.stopCine('replaced');
    const generation = ++this.cineGeneration;
    const im = this.imaging;
    const turn = turnId ?? this.turn;
    const closeTurn = () => {
      if (turnId) this.endTurn(turnId);
    };
    // Playback state. `stop` may fire at any time (Stop, Escape, wheel, a new command, a
    // series or study change, destroy) and commits the single Undo entry synchronously, so
    // the entry always lands before any command that interrupted playback.
    let stopReason = '';
    let ready = false;
    let finished = false;
    let changed = false;
    let seeking = false;
    let played = 0;
    let commandId: string | null = null;
    let before: Saved | undefined;
    // Resolves a pending frame wait at once, so Stop never waits for the next frame.
    let wake: (() => void) | undefined;
    const listeners = new AbortController();
    const finish = () => {
      if (finished) return;
      finished = true;
      listeners.abort();
      if (this.cine?.generation === generation) this.cine = undefined;
      if (this.cineGeneration === generation) this.cineStatus = null;
      if (!this.active) return;
      if (before && (changed || seeking || played > 0))
        commandId = this.remember(crypto.randomUUID(), before, turn);
      closeTurn();
      this.notify();
    };
    const stop = (reason: string) => {
      if (!stopReason) stopReason = reason;
      if (ready) finish();
      wake?.();
    };
    this.cine = { generation, stop };
    let input: CinePlan;
    try {
      input = structuredClone(plan);
      requireValue(
        input &&
          typeof input.series_instance_uid === 'string' &&
          input.series_instance_uid &&
          (input.frames == null ||
            (Array.isArray(input.frames) &&
              input.frames.every(
                (f) =>
                  typeof f?.sop_instance_uid === 'string' &&
                  f.sop_instance_uid &&
                  Number.isInteger(f.frame1) &&
                  f.frame1 >= 1
              ))) &&
          [input.start_frame1, input.end_frame1].every(
            (n) => n == null || (Number.isInteger(n) && n >= 1)
          ) &&
          (input.fps == null || (Number.isFinite(input.fps) && input.fps > 0)) &&
          (input.window_preset == null ||
            ['default', 'series_default'].includes(input.window_preset) ||
            Object.hasOwn(presets, input.window_preset)),
        'INVALID_PARAMS',
        'Invalid cine plan.'
      );
    } catch (error) {
      finished = true;
      if (this.cine?.generation === generation) this.cine = undefined;
      closeTurn();
      return fail(error);
    }
    type Setup = { pane: Pane; targets: number[]; fps: number };
    let setup: Setup;
    let restoreFailed = false;
    try {
      setup = await this.serial(async (): Promise<Setup> => {
        requireValue(this.active, 'VIEWER_CLOSED', 'Viewer closed.');
        requireValue(
          !stopReason && generation === this.cineGeneration,
          'CANCELLED',
          'Cine playback was stopped.'
        );
        // Everything Undo needs is captured before the series, window or frame changes.
        const preCineSnapshot = im.snapshot();
        const study = currentStudy(im);
        const url = location.pathname + location.search;
        before = { state: preCineSnapshot, url, study, action: cineAction };
        const pane = im.pane(input.viewport_id ?? undefined);
        try {
          const matches = im.displays.filter(
            (d) =>
              field(d, 'SeriesInstanceUID') === input.series_instance_uid &&
              (!input.study_instance_uid ||
                field(d, 'StudyInstanceUID') === input.study_instance_uid)
          );
          requireValue(
            matches.length === 1,
            'SERIES_UNAVAILABLE',
            'Series unavailable or ambiguous.'
          );
          const target = matches[0];
          if (pane.displaySetInstanceUID !== target.displaySetInstanceUID) {
            changed = true;
            await im.assign(pane, [target.displaySetInstanceUID]);
          }
          if (input.window_preset) {
            const blocked = ctWindowBlocked(pane.modality, { preset: input.window_preset });
            requireValue(!blocked, 'INVALID_PARAMS', blocked);
            changed = true;
            await im.preset(pane, { preset: input.window_preset });
          }
          const ds = im.dataset(pane.displaySetInstanceUID);
          const refs = im.frameMap(pane);
          let targets: number[];
          if (input.frames?.length) {
            targets = input.frames.map((f) =>
              im.resolveTargetIndex(
                pane,
                ds,
                { sop_instance_uid: f.sop_instance_uid, frame: f.frame1 },
                refs
              )
            );
            requireValue(
              targets.every((t) => t >= 0),
              'OUT_OF_RANGE',
              'A cine frame is outside this series.'
            );
          } else {
            // A single multi-frame clip uses its frame numbers; a stack uses 1-based positions.
            const sops = new Set(refs.map((r) => r.sopUID));
            const position = (frame1: number) =>
              sops.size === 1
                ? (refs.find((r) => r.frame1 === frame1)?.viewportIndex0 ?? -1)
                : frame1 <= refs.length
                  ? frame1 - 1
                  : -1;
            const first = position(input.start_frame1 ?? 1);
            const last = input.end_frame1 == null ? refs.length - 1 : position(input.end_frame1);
            requireValue(
              refs.length > 0 && first >= 0 && last >= 0,
              'OUT_OF_RANGE',
              'Cine range is outside this series.'
            );
            const step = last >= first ? 1 : -1;
            targets = Array.from(
              { length: Math.abs(last - first) + 1 },
              (_, i) => first + i * step
            );
          }
          const fps = Math.min(60, Math.max(1, input.fps ?? cineRate(pane.modality, ds)));
          return { pane, targets, fps };
        } catch (error) {
          if (changed && this.active) {
            try {
              await im.restore(preCineSnapshot);
            } catch {
              restoreFailed = true;
            }
          }
          changed = false;
          throw error;
        }
      });
    } catch (error) {
      finished = true;
      if (this.cine?.generation === generation) this.cine = undefined;
      // The view stayed partly changed, so the pre-cine view must remain one Undo away.
      if (restoreFailed && before && this.active) {
        commandId = this.remember(crypto.randomUUID(), before, turn);
        this.notify();
      }
      closeTurn();
      return fail(error, restoreFailed);
    }
    const { pane, targets, fps } = setup;
    const binding = {
      studyUID: pane.studyInstanceUID,
      seriesUID: pane.seriesInstanceUID,
      displaySetInstanceUID: pane.displaySetInstanceUID,
      viewportId: pane.viewportId,
      generation,
      study: before!.study,
    };
    let expected = im.currentIndex(pane);
    const startIndex = expected ?? pane.sliceIndex;
    // Playback stays bound to the study, series, viewport and generation it started on.
    const bound = () => {
      if (stopReason) return false;
      if (!this.active) return (stop('closed'), false);
      if (generation !== this.cineGeneration) return (stop('replaced'), false);
      try {
        if (currentStudy(im) !== binding.study) return (stop('study_changed'), false);
        const grid = im.grid?.getState?.()?.viewports;
        const item =
          grid instanceof Map ? grid.get(binding.viewportId) : grid?.[binding.viewportId];
        const shown = item ? (item.displaySetInstanceUIDs?.[0] ?? null) : pane.displaySetInstanceUID;
        if (
          shown !== binding.displaySetInstanceUID ||
          pane.seriesInstanceUID !== binding.seriesUID ||
          !im.state.viewports.includes(pane)
        )
          return (stop('series_changed'), false);
        const now = im.currentIndex(pane);
        if (expected !== undefined && now !== undefined && now !== expected)
          return (stop('user_scrolled'), false);
      } catch {
        return (stop('closed'), false);
      }
      return true;
    };
    ready = true;
    if (stopReason) finish();
    else {
      const onKey = (event: KeyboardEvent) => {
        if (event.key === 'Escape') stop('escape');
      };
      const page = typeof window !== 'undefined' ? window : undefined;
      // Wheel on the playing viewport stops playback; scrolling the cockpit does not.
      const element = im.live(pane.viewportId)?.element;
      const onViewport = typeof element?.addEventListener === 'function';
      const onWheel = (event: WheelEvent) => {
        // Ignore real trackpad sub-1px jitter (which Cornerstone also ignores) while still
        // accepting synthetic Event('wheel') where deltaY is undefined.
        if (typeof event?.deltaY === 'number' && Math.abs(event.deltaY) < 1) return;
        // Swallow the interrupting viewport wheel event so Cornerstone's debounced scroll
        // cannot race with an in-flight cine seek; listeners.abort() removes this hook immediately.
        if (onViewport) {
          event?.preventDefault?.();
          event?.stopImmediatePropagation?.();
        }
        stop('wheel');
      };
      const listen = (
        target: any,
        type: string,
        handler: (event: any) => void,
        passive = true
      ) => {
        if (typeof target?.addEventListener === 'function')
          target.addEventListener(type, handler, {
            capture: true,
            passive,
            signal: listeners.signal,
          });
      };
      listen(page, 'keydown', onKey, true);
      listen(onViewport ? element : page, 'wheel', onWheel, !onViewport);
      this.cineStatus = { playing: true, current: 0, total: targets.length };
      this.notify();
    }
    const until = (due: number) =>
      new Promise<void>((resolve) => {
        let cancel: (() => void) | undefined;
        const done = () => {
          cancel?.();
          cancel = wake = undefined;
          resolve();
        };
        const tick = () => {
          cancel = undefined;
          if (!bound() || performance.now() >= due) done();
          else cancel = nextFrame(tick);
        };
        wake = done;
        tick();
      });
    const interval = 1000 / fps;
    let due = performance.now();
    let failure: unknown;
    try {
      for (const [i, index] of targets.entries()) {
        await until(due);
        if (!bound()) break;
        // At most one seek in flight, serialised with viewer commands.
        await this.serial(async () => {
          if (!bound()) return;
          if ((im.currentIndex(pane) ?? pane.sliceIndex) !== index) {
            seeking = true;
            await im.slice(pane, index, undefined, () => Boolean(stopReason));
            changed = true;
          }
          seeking = false;
          if (!stopReason || (im.currentIndex(pane) ?? pane.sliceIndex) === index) {
            expected = index;
            played = i + 1;
          }
        });
        if (stopReason) break;
        this.cineStatus = { playing: true, current: i + 1, total: targets.length };
        this.notify();
        due = Math.max(due + interval, performance.now());
      }
    } catch (error) {
      failure = error;
      // A refused seek is not movement, but a partial move still needs its Undo entry.
      seeking = false;
      if ((im.currentIndex(pane) ?? pane.sliceIndex) !== startIndex) changed = true;
    }
    stop(failure ? 'failed' : 'completed');
    if (failure) return fail(failure);
    return {
      ok: true,
      command,
      result: {
        status: stopReason,
        frames_played: played,
        total: targets.length,
        fps: Math.round(fps * 100) / 100,
        viewport_id: binding.viewportId,
        series_instance_uid: binding.seriesUID,
        command_id: commandId,
      },
      elapsed_ms: performance.now() - started,
    };
  }
  /**
   * Source image of a measurement drawn on the displayed frame, read from the live frame map
   * when the measurement is created (not from the viewport at export time). Returns nothing
   * when the frame has no valid SOP Instance UID in the series metadata, or when image
   * geometry shows the points span more than the displayed image.
   */
  private measurementSource(v: Pane, ds: any, points: number[][]): MeasurementSource | undefined {
    const ref = this.imaging.frameMap(v)[v.sliceIndex];
    const sop = ref?.sopUID;
    if (
      !isDicomUid(sop) ||
      sop !== v.sopInstanceUID ||
      ref.seriesUID !== v.seriesInstanceUID ||
      !Number.isInteger(ref.frame1) ||
      ref.frame1 < 1
    )
      return undefined;
    const image = instances(ds).find((i: any) => i?.SOPInstanceUID === sop);
    if (!image) return undefined;
    const orient = image.ImageOrientationPatient?.map(Number);
    const pos = image.ImagePositionPatient?.map(Number);
    if (
      Number(image.NumberOfFrames ?? 1) <= 1 &&
      orient?.length === 6 &&
      pos?.length === 3 &&
      [...orient, ...pos].every(Number.isFinite)
    ) {
      const [a, b, c, d, e, f] = orient;
      const normal = [b * f - c * e, c * d - a * f, a * e - b * d];
      const length = Math.hypot(...normal);
      const tolerance = Math.max(0.5, (Number(image.SliceThickness) || 0) / 2);
      const offPlane = (point: number[]) =>
        Math.abs(normal.reduce((n, k, j) => n + k * (point[j] - pos[j]), 0)) / length > tolerance;
      if (!(length > 0) || points.some(offPlane)) return undefined;
    }
    const sopClass = image.SOPClassUID;
    return {
      referenced_sop_instance_uid: sop,
      ...(isDicomUid(sopClass) ? { referenced_sop_class_uid: sopClass } : {}),
      frame_number: ref.frame1,
    };
  }
  private async dispatch(req: any): Promise<Result> {
    const start = performance.now(),
      command = req?.command ?? 'unknown',
      im = this.imaging;
    let rollback: Snapshot | undefined;
    try {
      requireValue(this.active, 'VIEWER_CLOSED', 'Viewer closed.');
      if (
        command === 'jumpToSlice' &&
        Number.isInteger(req?.params?.slice_index) &&
        req.params.slice_index < 0
      )
        throw new CommandError('OUT_OF_RANGE', 'Slice outside this series.');
      requireValue(validate(req), 'INVALID_PARAMS', 'Invalid viewer command parameters.');
      const p = req.params,
        snapshot = im.snapshot(),
        study = currentStudy(im),
        url = location.pathname + location.search;
      const v = im.pane(p.viewport_id),
        ds = im.dataset(v.displaySetInstanceUID);
      let result: any = {},
        action = actions[command],
        navigateTo = '',
        restoreAfter: Saved | undefined;
      requireValue(
        !this.acceptedIds.has(req.id) && !this.history.has(req.id),
        'DUPLICATE_COMMAND',
        'Command already executed.'
      );
      switch (command) {
        case 'getViewportState':
          result = this.getViewportState(p);
          break;
        case 'setWindowPreset':
          if (!ctWindowBlocked(v.modality, p)) rollback = snapshot;
          await im.preset(v, p);
          action = p.preset
            ? 'Applied ' + p.preset.replaceAll('_', ' ') + ' window'
            : 'Adjusted window';
          break;
        case 'setLayout':
          rollback = snapshot;
          await im.layout(p.rows, p.columns);
          break;
        case 'selectSeries': {
          const matches = im.displays.filter(
            (d) => field(d, 'SeriesInstanceUID') === p.series_instance_uid
          );
          requireValue(
            matches.length === 1,
            'SERIES_UNAVAILABLE',
            'Series unavailable or ambiguous.'
          );
          rollback = snapshot;
          await im.assign(v, [matches[0].displaySetInstanceUID]);
          break;
        }
        case 'jumpToSlice': {
          const refs = im.frameMap(v);
          const index = im.resolveTargetIndex(v, ds, p, refs);
          requireValue(index >= 0, 'OUT_OF_RANGE', 'Slice outside this series.');
          rollback = snapshot;
          await im.slice(v, index, refs);
          result = { slice_index: index, sop_instance_uid: v.sopInstanceUID, frame1: v.frame1 };
          break;
        }
        case 'jumpToWorldPoint': {
          const vs = p.all_viewports ? im.state.viewports : [v];
          requireValue(
            vs.every((x) => x.frameOfReferenceUID === p.frame_of_reference_uid),
            'FRAME_OF_REFERENCE_MISMATCH',
            'Point belongs to another frame of reference.'
          );
          rollback = snapshot;
          for (const x of vs) {
            const vp = im.live(x.viewportId);
            if (vp?.jumpToWorld) await vp.jumpToWorld(p.world_point);
            else {
              const images = im.frames(x);
              const metadata = im.dataset(x.displaySetInstanceUID);
              const planes = (metadata?.instances ?? metadata?.images ?? [])
                .map((i) => {
                  const orient = i.ImageOrientationPatient,
                    pos = i.ImagePositionPatient;
                  if (!orient || !pos) return null;
                  const [a, b, c, d, e, f] = orient,
                    normal = [b * f - c * e, c * d - a * f, a * e - b * d];
                  return {
                    sop: i.SOPInstanceUID,
                    distance: Math.abs(
                      normal.reduce((n, k, j) => n + k * (p.world_point[j] - pos[j]), 0)
                    ),
                  };
                })
                .filter(Boolean)
                .sort((a, b) => a.distance - b.distance);
              const index = images.findIndex((i) => i.sop_instance_uid === planes[0]?.sop);
              requireValue(index >= 0, 'POSITION_UNAVAILABLE', 'Image location unavailable.');
              await im.slice(x, index);
            }
            vp?.render?.();
          }
          break;
        }
        case 'openStudy': {
          const search = new URLSearchParams({ StudyInstanceUIDs: p.study_instance_uid });
          if (p.hanging_protocol_id) search.set('hangingProtocolId', p.hanging_protocol_id);
          navigateTo = '/openpacs?' + search;
          break;
        }
        case 'previewHangingProtocol':
          result = { slots: await compile(im, p.protocol) };
          break;
        case 'openpacs.applyHangingProtocol':
        case 'openpacs.loadComparison': {
          const hp = p.protocol;
          const slots = hp ? await compile(im, hp) : await comparison(im, p);
          for (const slot of slots)
            requireValue(
              slot.displaySetInstanceUID,
              slot.quality === 'ambiguous' ? 'AMBIGUOUS' : 'MISSING_SERIES',
              'A protocol slot is ' + slot.quality + '.'
            );
          rollback = snapshot;
          im.state.viewports.forEach((x) => im.sync(x, []));
          await im.layout(hp?.layout.rows ?? 1, hp?.layout.columns ?? 2);
          const sync = hp?.sync ?? { scroll: false, voi: false };
          for (const [i, slot] of slots.entries()) {
            const pane = im.state.viewports[i];
            await im.assign(pane, [slot.displaySetInstanceUID]);
            await im.preset(pane, { preset: slot.voi });
          }
          const groups = ['imageslice', 'voi']
            .filter((type) => (type === 'voi' ? sync.voi : sync.scroll))
            .map((type) => ({ id: 'openpacs-' + type, type, source: true, target: true }));
          im.state.viewports.forEach((x) => im.sync(x, groups));
          im.state.sync = { ...sync };
          if (hp)
            action =
              {
                'cta-pe': 'Arranged CTA for PE review',
                'abdomen-ct-prior': 'Compared abdomen CT with prior',
                'liver-mri-multiphasic-prior': 'Compared liver MRI phases with prior',
              }[hp.name] ?? 'Applied ' + hp.name;
          result = { slots };
          break;
        }
        case 'openpacs.undo': {
          const saved = this.history.get(p.command_id);
          requireValue(saved, 'UNDO_UNAVAILABLE', 'This undo is no longer available.');
          if (saved.url !== url) {
            navigateTo = saved.url;
            restoreAfter = saved;
          } else {
            rollback = snapshot;
            await im.restore(saved.state);
          }
          // Restoring an earlier view also reverts every change recorded after it.
          let later = false;
          for (const key of [...this.history.keys()]) {
            if (later) this.history.delete(key);
            else later = key === p.command_id;
          }
          this.history.delete(p.command_id);
          this.receipt = null;
          this.notify();
          result = { restored: p.command_id };
          break;
        }
        case 'openpacs.captureKeyImage': {
          const ref = im.frameMap(v)[v.sliceIndex];
          requireValue(ref?.sopUID, 'MISSING_IMAGE', 'No image selected.');
          result = {
            key_image: {
              sop_instance_uid: ref.sopUID,
              frame: ref.frame1,
              series_instance_uid: v.seriesInstanceUID,
            },
            voi: v.voi,
            camera: v.camera,
          };
          break;
        }
        case 'openpacs.captureHangingProtocol': {
          const protocol = capture(im);
          result = { protocol, slots: await compile(im, protocol) };
          break;
        }
        case 'saveHangingProtocol': {
          const protocol = { ...capture(im), name: p.name };
          requireValue(
            (await this.confirm(command, p)) && currentStudy(im) === study,
            'HUMAN_REQUIRED',
            'Save requires radiologist approval.'
          );
          const key =
            'openpacs.protocol.' +
            (window.config?.openpacs?.participantId ?? 'demo-radiologist') +
            '.' +
            p.name;
          requireValue(
            !localStorage.getItem(key),
            'ALREADY_EXISTS',
            'A protocol already uses this name.'
          );
          localStorage.setItem(key, JSON.stringify(protocol));
          result = { protocol, scope: 'user' };
          break;
        }
        case 'createMeasurement':
          requireValue(
            v.frameOfReferenceUID === p.frame_of_reference_uid,
            'FRAME_OF_REFERENCE_MISMATCH',
            'Measurement frame differs.'
          );
          result = { ...p, id: req.id, study, origin: 'agent_proposed' };
          this.drafts.push(result);
          {
            const source = this.measurementSource(v, ds, p.world_points);
            if (source) this.sources.set(req.id, source);
          }
          this.notify();
          break;
        case 'getMeasurements':
          result = { measurements: this.drafted() };
          break;
        case 'openpacs.reportInsert': {
          const thread = this.threadId;
          requireValue(
            (await this.confirm(command, p)) &&
              currentStudy(im) === study &&
              thread === this.threadId,
            'HUMAN_REQUIRED',
            'Report insertion requires approval for this study.'
          );
          let text: string = p.text;
          if (p.section === 'communication') {
            requireValue(thread, 'UNVERIFIED', 'A verified acknowledgment is required.');
            text = await this.verifiedCommunication(thread, p);
            requireValue(
              currentStudy(im) === study && thread === this.threadId,
              'HUMAN_REQUIRED',
              'Report insertion requires approval for this study.'
            );
          }
          const report = this.report;
          const append = (base: string) =>
            base.split('\n').includes(text) ? base : [base, text].filter(Boolean).join('\n');
          if (report.signed) {
            // Signed base text is immutable; every confirmed insert becomes an addendum line.
            report.addendum = append(report.addendum);
            result = { status: 'amended', signed: true, section: 'addendum' };
          } else {
            if (p.section === 'communication') {
              if (isTimelineSummary(text)) {
                // A newer verified timeline supersedes earlier summaries, so no stale outcome stays.
                const stale = (line: string) => line !== text && isTimelineSummary(line);
                report.communicationEntries = report.communicationEntries.filter((l) => !stale(l));
                report.communication = String(report.communication ?? '')
                  .split('\n')
                  .filter((l) => !stale(l))
                  .join('\n');
              }
              if (!report.communicationEntries.includes(text))
                report.communicationEntries = [...report.communicationEntries, text];
              report.communication = append(report.communication);
            } else report[p.section] = [report[p.section], text].filter(Boolean).join('\n');
            result = { status: 'preliminary', signed: false };
          }
          this.notify();
          break;
        }
      }
      requireValue(this.active, 'VIEWER_CLOSED', 'Viewer closed.');
      if (action) {
        result.command_id = this.remember(req.id, { state: snapshot, url, study, action });
        this.notify();
      }
      if (
        action ||
        [
          'createMeasurement',
          'openpacs.reportInsert',
          'saveHangingProtocol',
          'openpacs.undo',
        ].includes(command)
      ) {
        this.acceptedIds.add(req.id);
        if (this.acceptedIds.size > 256)
          this.acceptedIds.delete(this.acceptedIds.values().next().value!);
      }
      if (navigateTo) this.navigate(navigateTo, restoreAfter);
      return {
        ok: true,
        command,
        result: structuredClone(result),
        elapsed_ms: performance.now() - start,
      };
    } catch (error) {
      let message = error instanceof Error ? error.message : 'Viewer command failed.';
      if (rollback && this.active) {
        try {
          await im.restore(rollback);
        } catch {
          message += ' Previous layout could not be fully restored.';
        }
      }
      return {
        ok: false,
        command,
        error: {
          code: error instanceof CommandError ? error.code : 'VIEWER_ERROR',
          message,
          retryable: error instanceof CommandError && error.retryable,
        },
      };
    }
  }
}
/**
 * Connects to viewer-bridge as the `viewer` peer of one session. Only opt-in viewers connect:
 * `?bridge_session=<id>` names the session, or `window.config.openpacs.bridgeEnabled === true`
 * joins the `default` session. Bridge responses and error frames are never run as commands.
 */
export function connectBridge(viewer: Viewer) {
  const requested = new URLSearchParams(location.search).get('bridge_session');
  const session =
    requested ?? (window.config?.openpacs?.bridgeEnabled === true ? 'default' : null);
  if (!session || !bridgeSessionId.test(session)) return () => undefined;
  let closed = false,
    delay = 2000,
    socket: WebSocket | undefined,
    timer: ReturnType<typeof setTimeout>;
  const connect = () => {
    if (closed) return;
    const url = new URL('/bridge', location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    url.search = new URLSearchParams({ role: 'viewer', session }).toString();
    socket = new WebSocket(url);
    const ws = socket;
    ws.onmessage = async ({ data }) => {
      try {
        const request = JSON.parse(data);
        // Response and failure frames from the bridge carry `ok`; only commands are executed.
        if (!request || typeof request !== 'object' || typeof request.ok === 'boolean') return;
        const reply = await viewer.execute(request);
        if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(reply));
        delay = 2000;
      } catch {
        ws.close(1003, 'Invalid viewer command');
      }
    };
    ws.onclose = () => {
      if (!closed) {
        timer = setTimeout(connect, delay);
        delay = Math.min(delay * 2, 60000);
      }
    };
  };
  timer = setTimeout(connect, 2000);
  return () => {
    closed = true;
    clearTimeout(timer);
    socket?.close();
  };
}
