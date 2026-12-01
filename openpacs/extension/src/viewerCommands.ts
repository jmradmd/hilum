import validate from 'openpacs:validate';
import { Imaging, CommandError, requireValue, field, ctWindowBlocked, type Snapshot } from './imaging';
import { capture, comparison, compile, currentStudy } from './hanging';
import { communication } from './jcsVerify';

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
export type Approval = { command: string; params: any; resolve: (allow: boolean) => void };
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
  report = { findings: '', impression: '', communication: '', signed: false as const };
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
  notify() {
    this.dispatchEvent(new Event('change'));
  }
  destroy() {
    this.active = false;
    this.imaging.closed = true;
    this.approval?.resolve(false);
  }
  measurements() {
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
    const run = this.queue.then(() => this.dispatch(input));
    this.queue = run.then(() => undefined);
    return run;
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
          const frames = im.frames(v);
          const index =
            p.slice_index ??
            frames.findIndex(
              (f) => f.sop_instance_uid === p.sop_instance_uid && f.frame === (p.frame ?? 1)
            );
          const count = frames.length || Number(ds?.numImageFrames) || 0;
          requireValue(index >= 0 && index < count, 'OUT_OF_RANGE', 'Slice outside this series.');
          rollback = snapshot;
          await im.slice(v, index);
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
          this.history.delete(p.command_id);
          this.receipt = null;
          this.notify();
          result = { restored: p.command_id };
          break;
        }
        case 'openpacs.captureKeyImage': {
          const ref = im.frames(v)[v.sliceIndex];
          requireValue(ref?.sop_instance_uid, 'MISSING_IMAGE', 'No image selected.');
          result = {
            key_image: { ...ref, series_instance_uid: v.seriesInstanceUID },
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
          this.notify();
          break;
        case 'getMeasurements':
          result = { measurements: this.measurements() };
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
          if (p.section === 'communication') {
            requireValue(
              thread && p.human_ack_ref,
              'UNVERIFIED',
              'A verified acknowledgment is required.'
            );
            const verified = await communication(thread, p.human_ack_ref);
            requireValue(
              verified && p.text === verified,
              'UNVERIFIED',
              'Text differs from the verified acknowledgment.'
            );
            this.report.communication = verified;
          } else
            this.report[p.section] = [this.report[p.section], p.text].filter(Boolean).join('\n');
          result = { status: 'preliminary', signed: false };
          this.notify();
          break;
        }
      }
      requireValue(this.active, 'VIEWER_CLOSED', 'Viewer closed.');
      if (action) {
        this.history.set(req.id, { state: snapshot, url, study, action });
        if (this.history.size > 20) this.history.delete(this.history.keys().next().value!);
        this.receipt = { id: req.id, action };
        result.command_id = req.id;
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
export function connectBridge(viewer: Viewer) {
  let closed = false,
    delay = 2000,
    socket: WebSocket | undefined,
    timer: ReturnType<typeof setTimeout>;
  const connect = () => {
    if (closed) return;
    const url = new URL('/bridge', location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    socket = new WebSocket(url);
    const ws = socket;
    ws.onmessage = async ({ data }) => {
      try {
        const request = JSON.parse(data),
          reply = await viewer.execute(request);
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
