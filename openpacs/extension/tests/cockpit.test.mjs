import assert from 'node:assert/strict';
import { generateKeyPairSync, randomUUID, sign } from 'node:crypto';
import { getEventListeners } from 'node:events';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import ts from 'typescript';
import { mountReport } from './report-host.mjs';

const src = new URL('../src/', import.meta.url);
const clinicalStrings = new URL('../../../apps/shared/clinical-strings.ts', import.meta.url);
const bundleUrls = new Set(
  ['../../viewer/dist/extension.js', '../../viewer/dist/mode.js'].map(
    (path) => new URL(path, import.meta.url).href,
  ),
);
// The browser bundles use ESM even when the parent package defaults to CommonJS.
const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(src.href)) {
      if (specifier === '../../apps/shared/clinical-strings') {
        return nextResolve(clinicalStrings.href, context);
      }
      if (specifier === 'openpacs:validate')
        return nextResolve(new URL('./validate.mjs', import.meta.url).href, context);
      if (/^\.\/\w+$/.test(specifier)) return nextResolve(new URL(specifier + '.ts', src).href, context);
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (bundleUrls.has(url)) {
      return { format: 'module', source: readFileSync(new URL(url), 'utf8'), shortCircuit: true };
    }
    if (url === clinicalStrings.href || (url.startsWith(src.href) && /\.tsx?$/.test(url))) {
      const { outputText } = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
        compilerOptions: {
          module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
        },
      });
      return { format: 'module', source: outputText, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});
const { default: extension } = await import('../../viewer/dist/extension.js');
const { default: openpacsMode } = await import('../../viewer/dist/mode.js');
const { communicationDetail, verifiedCommunicationTimeline, verifyDetached } = await import('../src/jcsVerify.ts');
const { Viewer } = await import('../src/viewerCommands.ts');
const { Report, insertIntoReport } = await import('../src/Report.tsx');
const { resolvePatientBaseUrl, serializeMeasurements } = await import('../src/api.ts');
const { ReadingSessions, episodeRetryKey, selectReadingSession } = await import('../src/readingSessions.ts');
const { collapseDock, revealDock } = await import('../src/PartnerLauncher.tsx');
const { formatCommunicationReceipt } = await import(clinicalStrings.href);
hooks.deregister();

const studyUid = '2.25.100';
const priorUid = '2.25.90';
const frameUid = '2.25.200';
const viewportId = 'viewport-0';
const readyAttribute = 'data-openpacs-study-ready';
const camera = { focalPoint: [1, 2, 3], parallelScale: 160 };
const initialRange = { lower: 0, upper: 200 };

function displaySet(number, options = {}) {
  const seriesUid = '2.25.300.' + number;
  return {
    displaySetInstanceUID: 'display-' + number,
    StudyInstanceUID: studyUid,
    SeriesInstanceUID: seriesUid,
    FrameOfReferenceUID: frameUid,
    PatientID: 'synthetic-1',
    StudyDate: '20260420',
    StudyTime: '120000',
    Modality: 'CT',
    SeriesDescription: 'Portal',
    ImageOrientationPatient: [1, 0, 0, 0, 1, 0],
    instances: [1, 2, 3].map((index) => ({
      SOPInstanceUID: seriesUid + '.' + index,
      WindowWidth: 200,
      WindowCenter: 100,
    })),
    ...options,
  };
}

function setTestGlobal(t, key, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, key, previous);
    else delete globalThis[key];
  });
}

function viewerContext(t, displays = [displaySet(1)], requestedUid = studyUid) {
  const location = new URL('https://viewer.example/openpacs?StudyInstanceUIDs=' + requestedUid);
  const attributes = new Map();
  const document = {
    documentElement: {
      getAttribute: (key) => attributes.get(key) ?? null,
      setAttribute: (key, value) => attributes.set(key, value),
      removeAttribute: (key) => attributes.delete(key),
    },
    getElementById: (id) => (id === 'openpacs-sidebar-style' ? { id } : null),
  };
  const localStorage = { setItem: t.mock.fn(), getItem: () => null };
  const window = Object.assign(new EventTarget(), { location });
  setTestGlobal(t, 'location', location);
  setTestGlobal(t, 'document', document);
  setTestGlobal(t, 'window', window);
  setTestGlobal(t, 'sessionStorage', { getItem: () => null });
  setTestGlobal(t, 'localStorage', localStorage);
  setTestGlobal(t, 'WebSocket', undefined);
  setTestGlobal(t, 'fetch', (url) => assert.fail('Unexpected request: ' + url));

  const grid = {
    layout: { numRows: 1, numCols: 1 },
    activeViewportId: viewportId,
    viewports: new Map([
      [viewportId, { viewportId, displaySetInstanceUIDs: displays[0] ? [displays[0].displaySetInstanceUID] : [] }],
    ]),
  };
  const live = new Map();
  const viewport = (id) => {
    if (!live.has(id)) {
      let slice = 0;
      let voiRange = initialRange;
      live.set(id, {
        element: new EventTarget(),
        getCamera: () => camera,
        getCurrentImageIdIndex: () => slice,
        getProperties: () => ({ voiRange }),
        async setImageIdIndex(index) {
          slice = index;
        },
        setProperties(properties) {
          voiRange = properties.voiRange;
        },
      });
    }
    return live.get(id);
  };
  const context = {
    commandsManager: { runCommand: (name) => assert.fail('Unexpected OHIF command: ' + name) },
    servicesManager: {
      services: {
        viewportGridService: {
          getState: () => grid,
          async setLayout({ numRows, numCols, findOrCreateViewport }) {
            const panes = Array.from({ length: numRows * numCols }, (_, i) =>
              findOrCreateViewport(i)
            );
            grid.viewports = new Map(panes.map((pane) => [pane.viewportId, pane]));
            grid.layout = { numRows, numCols };
          },
          async setDisplaySetsForViewports(panes) {
            for (const pane of panes) {
              const current = grid.viewports.get(pane.viewportId);
              current.displaySetInstanceUIDs = pane.displaySetInstanceUIDs;
              live.delete(pane.viewportId);
            }
          },
        },
        displaySetService: {
          getActiveDisplaySets: () => displays,
          getDisplaySetByUID(uid) {
            if (!uid || typeof uid !== 'string') {
              throw new Error('displaySetInstanceUid must be a string, received ' + String(uid));
            }
            return displays.find((d) => d.displaySetInstanceUID === uid);
          },
        },
        cornerstoneViewportService: {
          getCornerstoneViewport(id) {
            if (!id || typeof id !== 'string') {
              throw new Error('viewportId must be a string, received ' + String(id));
            }
            return viewport(id);
          },
        },
      },
    },
  };
  return { context, document, localStorage, location, viewport };
}

function viewerFixture(t, displays, requestedUid) {
  t.after(() => extension.onModeExit());
  const fixture = viewerContext(t, displays, requestedUid);
  const { context } = fixture;
  const commands = extension.getCommandsModule(context);
  extension.onModeEnter(context);
  return {
    commands,
    ...fixture,
    state: () => commands.definitions.getViewportState.commandFn(),
    execute: (request) => commands.definitions.execute.commandFn(request),
    undoDepth: () => window.openpacsViewer.getUndoStackDepth(),
  };
}

function sourceViewer(t, displays) {
  const { context } = viewerContext(t, displays);
  const viewer = new Viewer(context);
  viewer.imaging.snapshot();
  t.after(() => viewer.destroy());
  return viewer;
}

function request(command, params = {}) {
  return { contract_version: '1.1.0', protocol: 'openpacs.viewer/1', id: randomUUID(), command, params };
}

async function succeeds(viewer, command) {
  const reply = await viewer.execute(command);
  assert.equal(reply.ok, true, JSON.stringify(reply));
  assert.equal(reply.command, command.command);
  assert.ok(Number.isFinite(reply.elapsed_ms) && reply.elapsed_ms >= 0);
  return reply.result;
}

async function rejectsCommand(viewer, command, code) {
  const reply = await viewer.execute(command);
  assert.partialDeepStrictEqual(reply, {
    ok: false,
    command: command.command,
    error: { code, retryable: false },
  });
}

test('reading sessions merge matching threads, rank by urgency/recency, and scope unread strictly to active episode', () => {
  const sessions = new ReadingSessions();
  const ids = () => sessions.snapshot().map((row) => row.caseId);
  const session = (id) => sessions.snapshot().find((row) => row.caseId === id);
  const thread = (id, time, state, category) => ({
    accession: session(id).accession, patient_ref: 'Patient/syn-patient-case' + id,
    thread_id: id + time, updated_at: '2026-12-01T' + time + ':00Z', state, category, open_gates: [],
  });
  const closed = thread('a', '11:00', 'CLOSED', 2);
  const open = thread('a', '09:00', 'DELIVERED', 2);
  const urgent = thread('b', '08:00', 'DELIVERED', 1);
  const recent = thread('c', '10:00', 'OPENED', 3);
  const wrongPatient = { ...urgent, accession: closed.accession, thread_id: 'wrong' };
  const historical = Array.from({ length: 14 }, (_, i) => ({
    accession: session('a').accession,
    patient_ref: 'Patient/syn-patient-casea',
    thread_id: 'hist-' + i,
    updated_at: `2026-11-01T00:${String(i).padStart(2, '0')}:00Z`,
    state: 'DELIVERED',
    category: 2,
    open_gates: [],
  }));
  const data = [closed, open, urgent, recent, wrongPatient, ...historical];
  assert.deepEqual(ids(), ['b', 'a', 'c', 'd']);
  assert.ok(sessions.snapshot().every((row) => row.unread === 0));

  // Unstarted study (no active episode thread): historical backlog never produces phantom unread counts or alerts.
  assert.equal(sessions.update(data), false);
  assert.deepEqual(ids(), ['b', 'c', 'a', 'd']);
  assert.equal(session('a').threadId, open.thread_id);
  assert.equal(sessions.snapshot().reduce((n, row) => n + row.unread, 0), 0);
  assert.equal(session('b').urgentUnread, false);

  // Bind active episode to Case A open thread; only unseen changes on that active thread increment unread.
  sessions.setActiveThread(open.thread_id);
  assert.equal(sessions.update(data), false);
  assert.equal(session('a').unread, 0);
  const answered = { ...open, updated_at: '2026-12-01T12:00:00Z' };
  const otherChanged = { ...urgent, updated_at: '2026-12-01T12:00:30Z' };
  assert.equal(sessions.update([otherChanged, recent, answered, ...historical]), false);
  assert.deepEqual(ids(), ['b', 'a', 'c', 'd']);
  assert.equal(session('a').unread, 1);
  assert.equal(session('b').unread, 0);

  // Switch active episode to Case C: stale unread from Case A clears; escalation on Case C alerts immediately.
  sessions.setActiveThread(recent.thread_id);
  assert.equal(session('a').unread, 0);
  const escalated = { ...recent, category: 1, state: 'ESCALATED', updated_at: '2026-12-01T12:01:00Z' };
  assert.equal(sessions.update([otherChanged, answered, escalated]), true);
  assert.equal(session('c').unread, 1);
  assert.equal(session('c').urgentUnread, true);
  assert.deepEqual(ids(), ['c', 'b', 'a', 'd']);
  sessions.clearUnread(session('c').accession);
  assert.equal(sessions.update([otherChanged, answered, escalated]), false);
  assert.equal(session('c').urgentUnread, false);
  assert.equal(session('c').unread, 0);

  // Reset / unstarted study clears active unread cleanly.
  const reEscalated = { ...escalated, updated_at: '2026-12-01T12:02:00Z' };
  assert.equal(sessions.update([otherChanged, answered, reEscalated]), true);
  assert.equal(session('c').unread, 1);
  sessions.setActiveThread('');
  assert.equal(session('c').unread, 0);
});

test('expired Cat 1 reminders stay urgent without displacing a current episode', () => {
  const sessions = new ReadingSessions();
  const session = () => sessions.snapshot().find((row) => row.caseId === 'a');
  const expired = {
    accession: session().accession, patient_ref: 'Patient/syn-patient-casea',
    thread_id: 'expired', updated_at: '2026-12-01T12:00:00Z', state: 'EXPIRED', category: 1, open_gates: [],
  };
  sessions.setActiveThread(expired.thread_id);
  assert.equal(sessions.update([expired]), false);
  assert.equal(session().open, true);
  const reminder = { ...expired, updated_at: '2026-12-01T12:05:00Z' };
  assert.equal(sessions.update([reminder]), true);
  assert.equal(session().urgentUnread, true);
  sessions.clearUnread();
  const current = { ...expired, thread_id: 'current', state: 'OPENED', category: 2 };
  for (const gate of [{ gate_type: 'safety_net_ack' }, { gate_type: 'finding_ack', category: 1 }]) {
    const gated = { ...reminder, category: 2, open_gates: [{ ...gate, target_id: 'urgent' }] };
    assert.equal(sessions.update([gated, current]), true);
    assert.equal(session().threadId, current.thread_id);
    assert.equal(session().urgentUnread, true);
    sessions.clearUnread();
  }
  for (const inactive of [{ ...expired, category: 2 }, { ...expired, state: 'CLOSED' }]) {
    assert.equal(sessions.update([inactive]), false);
    assert.equal(session().open, false);
    assert.equal(session().urgentUnread, false);
  }
});

test('Phase-5 episodeRetryKey binds dispatch retries to study, accession, episode, audience, and finding', async () => {
  const base = {
    study_uid: studyUid,
    accession: 'SYN-ACC-A001',
    episode_id: 'ep-1',
    audience: 'provider',
    finding: 'Acute right popliteal vein DVT',
  };
  const k1 = await episodeRetryKey(base);
  const k2 = await episodeRetryKey({ ...base });
  const kAudience = await episodeRetryKey({ ...base, audience: 'provider+patient' });
  const kEpisode = await episodeRetryKey({ ...base, episode_id: 'ep-2' });
  const kFinding = await episodeRetryKey({ ...base, finding: 'Acute right popliteal DVT' });
  assert.match(k1, /^pacs-finding:[0-9a-f]{64}$/);
  assert.equal(k1, k2);
  assert.notEqual(k1, kAudience);
  assert.notEqual(k1, kEpisode);
  assert.notEqual(k1, kFinding);
});

test('Phase-5 viewer polish: white-backed circular F1 favicon, trackpad scrollbar jitter guard, and 5s nginx resolver', () => {
  const appConfig = readFileSync(new URL('../../viewer/app-config.js', import.meta.url), 'utf8');
  const extSrc = readFileSync(new URL('../src/extension.tsx', import.meta.url), 'utf8');
  const nginxConf = readFileSync(new URL('../../viewer/nginx.conf', import.meta.url), 'utf8');
  assert.match(appConfig, /<circle cx="48" cy="48" r="46" fill="#FFFFFF"\/>/);
  assert.match(appConfig, /<path fill="#0F172A"/);
  assert.match(appConfig, /overscroll-behavior:\s*none/);
  assert.match(appConfig, /scrollbar-gutter:\s*stable/);
  assert.match(appConfig, /STAGE_RESIZE_MIN_DELTA\s*=\s*2/);
  assert.match(extSrc, /STAGE_RESIZE_MIN_DELTA\s*=\s*2/);
  assert.match(nginxConf, /resolver\s+127\.0\.0\.11\s+valid=5s\s+ipv6=off;/);
});

test('launcher expands the OHIF dock, selects the cockpit and focuses only after the sidebar mounts', (t) => {
  const events = [];
  let width = 32, mounted = false, nextFrame;
  setTestGlobal(t, 'window', new EventTarget());
  window.addEventListener('openpacs:focus-partner', (event) => {
    events.push('focus');
    event.preventDefault();
  });
  setTestGlobal(t, 'document', {
    getElementById: () => ({ getBoundingClientRect: () => ({ width }) }),
    querySelector(selector) {
      if (selector === '[data-cy="side-panel-header-right"]') {
        return {
          click() {
            if (width <= 40) { events.push('expand'); width = 420; }
            else { events.push('collapse'); width = 32; mounted = false; }
          },
        };
      }
      if (selector === '[data-cy="cockpit-btn"]') {
        return { click() { events.push('select'); mounted = true; } };
      }
      assert.equal(selector, '[data-testid="openpacs-sidebar"]');
      return mounted ? { getBoundingClientRect: () => ({ width }) } : null;
    },
  });
  setTestGlobal(t, 'requestAnimationFrame', (fn) => { nextFrame = fn; return 1; });
  revealDock(() => events.push('clear'));
  assert.deepEqual(events, ['expand']);
  nextFrame();
  assert.deepEqual(events, ['expand', 'select']);
  nextFrame();
  assert.deepEqual(events, ['expand', 'select', 'focus', 'clear']);
  revealDock(); // Another urgent poll leaves the open dock and keyboard focus alone.
  assert.deepEqual(events, ['expand', 'select', 'focus', 'clear']);
  assert.equal(collapseDock(), true);
  assert.equal(width, 32);
  assert.deepEqual(events, ['expand', 'select', 'focus', 'clear', 'collapse']);
});

test('session selection sends the stage case ID or navigates with the selected study and thread', (t) => {
  const page = { parent: { postMessage: t.mock.fn() } };
  const address = { href: 'http://localhost:3000/openpacs?embed=1&thread_id=old&variant=3A', assign: t.mock.fn() };
  setTestGlobal(t, 'window', page);
  setTestGlobal(t, 'location', address);
  const session = new ReadingSessions().snapshot()[0];
  const origin = () => 'http://localhost:3100';
  selectReadingSession(session, origin);
  assert.deepEqual(page.parent.postMessage.mock.calls[0].arguments, [
    { type: 'hilum:select-case', caseId: 'b' }, origin(),
  ]);
  assert.equal(address.assign.mock.callCount(), 0);
  page.parent = page;
  for (const threadId of ['new-thread', '']) {
    selectReadingSession({ ...session, threadId }, origin);
    const url = new URL(address.assign.mock.calls.at(-1).arguments[0]);
    assert.equal(url.searchParams.get('StudyInstanceUIDs'), session.uid);
    assert.equal(url.searchParams.get('thread_id'), threadId || null);
    assert.equal(url.searchParams.has('variant'), false);
  }
});

test('mode brings the cockpit panel forward and preserves the OHIF extension registry', async () => {
  const cockpit = 'openpacs-cockpit.panelModule.cockpit';
  const otherPanel = 'ohif.panelModule.other';
  const configuration = { custom: true };
  const base = {
    extensions: { '@ohif/extension-default': '3.11.0' },
    routes: [
      { path: 'viewer', layoutInstance: { props: { rightPanels: [otherPanel, cockpit] } } },
    ],
  };
  const mode = await openpacsMode.modeFactory({
    modeConfiguration: configuration,
    async loadModules(ids) {
      assert.deepEqual(ids, ['@ohif/mode-longitudinal']);
      return [{
        modeFactory({ modeConfiguration }) {
          assert.equal(modeConfiguration, configuration);
          return base;
        },
      }];
    },
  });
  assert.equal(mode.routeName, 'openpacs');
  assert.equal(mode.routes[0].path, 'viewer');
  assert.partialDeepStrictEqual(mode.routes[0].layoutInstance.props, {
    rightPanels: [cockpit, otherPanel],
    rightPanelClosed: true,
    rightPanelInitialExpandedWidth: 420,
    rightPanelMinimumExpandedWidth: 380,
  });
  assert.equal(Object.hasOwn(mode.extensions, 'openpacs-cockpit'), false);
  assert.deepEqual(mode.extensions, { '@ohif/extension-default': '3.11.0' });
  assert.deepEqual(base.routes[0].layoutInstance.props.rightPanels, [otherPanel, cockpit]);
});

test('command state identifies the displayed study and manages the readiness attribute', (t) => {
  const series = displaySet(1);
  const viewer = viewerFixture(t, [series], priorUid);
  const html = viewer.document.documentElement;
  assert.equal(viewer.commands.defaultContext, 'OPENPACS');
  assert.equal(html.getAttribute(readyAttribute), null);
  viewer.location.searchParams.set('StudyInstanceUIDs', studyUid + ',' + priorUid);
  const state = viewer.state();
  assert.equal(state.viewports.length, 1);
  assert.partialDeepStrictEqual(state, {
    layout: { rows: 1, columns: 1 },
    viewports: [{
      viewport_id: viewportId,
      series_instance_uid: series.SeriesInstanceUID,
      image: { study_instance_uid: studyUid },
      voi: { window_width: 200, window_center: 100 },
    }],
  });
  assert.equal(html.getAttribute(readyAttribute), studyUid);
  extension.onModeExit();
  assert.equal(html.getAttribute(readyAttribute), null);
});

test('unhydrated viewport with empty displaySetInstanceUIDs never passes undefined to OHIF services', (t) => {
  const viewer = viewerFixture(t, []);
  const state = viewer.state();
  assert.equal(state.viewports[0].series_instance_uid, null);
  assert.equal(state.viewports[0].image.study_instance_uid, null);
  assert.equal(viewer.document.documentElement.getAttribute(readyAttribute), null);
});

test('liver window applies the CT range and records undo', async (t) => {
  const viewer = viewerFixture(t);
  const command = request('setWindowPreset', { preset: 'liver' });
  assert.equal((await succeeds(viewer, command)).command_id, command.id);
  assert.deepEqual(viewer.viewport(viewportId).getProperties().voiRange, { lower: -15, upper: 135 });
  assert.partialDeepStrictEqual(viewer.state().viewports[0].voi, {
    window_width: 150,
    window_center: 60,
  });
  assert.equal(viewer.undoDepth(), 1);
});

test('US rejects the liver window without changing state or recording undo', async (t) => {
  const viewer = viewerFixture(t, [displaySet(1, { Modality: 'US' })]);
  const original = viewer.state();
  await rejectsCommand(viewer, request('setWindowPreset', { preset: 'liver' }), 'INVALID_PARAMS');
  assert.deepEqual(viewer.state(), original);
  assert.equal(viewer.undoDepth(), 0);
});

test('layout, series selection and slice navigation update the targeted viewport', async (t) => {
  const first = displaySet(1);
  const second = displaySet(2);
  const viewer = viewerFixture(t, [first, second]);
  await succeeds(viewer, request('setLayout', { rows: 1, columns: 2 }));
  const state = viewer.state();
  assert.deepEqual(state.layout, { rows: 1, columns: 2 });
  assert.equal(state.viewports.length, 2);
  assert.equal(state.viewports[1].series_instance_uid, null);
  const target = state.viewports[1].viewport_id;
  await succeeds(viewer, request('selectSeries', {
    viewport_id: target,
    series_instance_uid: second.SeriesInstanceUID,
  }));
  await succeeds(viewer, request('jumpToSlice', {
    viewport_id: target,
    sop_instance_uid: second.instances[2].SOPInstanceUID,
    frame: 1,
  }));
  assert.equal(viewer.viewport(target).getCurrentImageIdIndex(), 2);
  const before = viewer.state();
  assert.deepEqual(before.viewports.map((pane) => [pane.series_instance_uid, pane.sliceIndex]), [
    [first.SeriesInstanceUID, 0],
    [second.SeriesInstanceUID, 2],
  ]);
  const key = await succeeds(viewer, request('openpacs.captureKeyImage', { viewport_id: target }));
  assert.deepEqual(key, {
    key_image: {
      series_instance_uid: second.SeriesInstanceUID,
      sop_instance_uid: second.instances[2].SOPInstanceUID,
      frame: 1,
    },
    voi: { windowWidth: 200, windowCenter: 100 },
    camera,
  });
  for (const slice_index of [-1, second.instances.length]) {
    await rejectsCommand(viewer, request('jumpToSlice', { viewport_id: target, slice_index }), 'OUT_OF_RANGE');
  }
  assert.deepEqual(viewer.state(), before);
  assert.equal(viewer.undoDepth(), 3);
});

test('live CT frame references and SOP jumps follow reversed display order, not metadata order', async (t) => {
  const series = displaySet(1);
  const viewer = sourceViewer(t, [series]);
  const im = viewer.imaging;
  const reversed = series.instances.map((i) => i.SOPInstanceUID).reverse();
  im.live(viewportId).getImageIds = () => reversed.map((sop) => `wadors:/instances/${sop}/frames/1`);
  assert.deepEqual(im.resolveFrames(viewportId), reversed.map((sopUID, viewportIndex0) => ({
    studyUID: studyUid, seriesUID: series.SeriesInstanceUID, sopUID, frame1: 1, viewportIndex0,
  })));
  const resolve = (params) => im.resolveTargetIndex(im.pane(), series, params);
  assert.equal(resolve({ sop_instance_uid: reversed[0] }), 0);
  assert.equal(resolve({ sop_instance_uid: reversed[2], frame: 1 }), 2);
  assert.equal(resolve({ frame: 1 }), -1);
  assert.equal(resolve({ sop_instance_uid: reversed[0], frame: 2 }), -1);
  assert.equal(resolve({ sop_instance_uid: '2.25.999' }), -1);
  const result = await succeeds(viewer, request('jumpToSlice', { sop_instance_uid: reversed[2] }));
  assert.partialDeepStrictEqual(result, { slice_index: 2, sop_instance_uid: reversed[2], frame1: 1 });
  assert.equal(im.live(viewportId).getCurrentImageIdIndex(), 2);
});

test('US clip expands one SOP into 100 addressable frames without live image IDs', async (t) => {
  const sop = '2.25.401';
  const series = displaySet(2, { Modality: 'US', instances: [{ SOPInstanceUID: sop, NumberOfFrames: '100' }] });
  const viewer = sourceViewer(t, [series]);
  const im = viewer.imaging;
  const expected = Array.from({ length: 100 }, (_, i) => ({
    studyUID: studyUid, seriesUID: series.SeriesInstanceUID, sopUID: sop, frame1: i + 1, viewportIndex0: i,
  }));
  assert.deepEqual(im.resolveFrames(), expected);
  const resolve = (params) => im.resolveTargetIndex(im.pane(), series, params);
  for (const frame of [1, 53, 100]) {
    assert.equal(resolve({ frame }), frame - 1);
    assert.equal(resolve({ sop_instance_uid: sop, frame }), frame - 1);
  }
  for (const target of [{ frame: 0 }, { frame: 101 }, { frame: 1.5 }, { slice_index: 100 }])
    assert.equal(resolve(target), -1);
  await succeeds(viewer, request('jumpToSlice', { sop_instance_uid: sop, frame: 100 }));
  const key = await succeeds(viewer, request('openpacs.captureKeyImage'));
  assert.deepEqual(key.key_image, { sop_instance_uid: sop, series_instance_uid: series.SeriesInstanceUID, frame: 100 });
});

test('a live viewport that accepts the seek but does not move returns SEEK_FAILED and no Undo', async (t) => {
  const viewer = sourceViewer(t);
  const before = viewer.getViewportState();
  const live = viewer.imaging.live(viewportId);
  const seek = t.mock.method(live, 'setImageIdIndex', async () => {});
  let now = 0;
  t.mock.method(performance, 'now', () => (now += 4001));
  const reply = await viewer.execute(request('jumpToSlice', { slice_index: 2 }));
  assert.partialDeepStrictEqual(reply, { ok: false, error: { code: 'SEEK_FAILED', retryable: true } });
  assert.deepEqual(seek.mock.calls.map((c) => c.arguments), [[2]]);
  assert.deepEqual(viewer.getViewportState(), before);
  assert.equal(viewer.getUndoStackDepth(), 0);
});

for (const reason of ['completed', 'stopped', 'escape', 'wheel']) {
  test(`cine ${reason}: visits the planned frames and one Undo restores the whole prior view`, async (t) => {
    const original = displaySet(1), series = displaySet(2);
    const viewer = sourceViewer(t, [original, series]);
    const page = window;
    let element;
    await succeeds(viewer, request('jumpToSlice', { slice_index: 2 }));
    const before = viewer.getViewportState();
    const previousDepth = viewer.getUndoStackDepth();
    const frames = [2, 0, 1].map((i) => ({ sop_instance_uid: series.instances[i].SOPInstanceUID, frame1: 1 }));
    const steps = [];
    viewer.addEventListener('change', () => {
      const current = viewer.cineStatus?.current;
      if (!current) return;
      element = viewer.imaging.live(viewportId).element;
      const pane = viewer.getViewportState().viewports[0];
      steps.push([current, pane.sliceIndex, pane.sopInstanceUID, pane.voi.window_width, viewer.getUndoStackDepth()]);
      if (current === 1) {
        page.dispatchEvent(new Event('wheel'));
        page.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Enter' }));
      }
      if (current !== 2) return;
      if (reason === 'stopped') viewer.stopCine();
      if (reason === 'escape') page.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Escape' }));
      if (reason === 'wheel') {
        const wheel = new Event('wheel', { cancelable: true });
        let stoppedImmediate = false;
        const origStop = wheel.stopImmediatePropagation.bind(wheel);
        wheel.stopImmediatePropagation = () => {
          stoppedImmediate = true;
          origStop();
        };
        element.dispatchEvent(wheel);
        assert.equal(wheel.defaultPrevented, true, 'Mid-cine wheel interrupt must preventDefault');
        assert.equal(stoppedImmediate, true, 'Mid-cine wheel interrupt must stopImmediatePropagation');
      }
    });
    const reply = await viewer.executeAnimated({
      series_instance_uid: series.SeriesInstanceUID, frames, window_preset: 'lung', fps: 60,
    });
    const count = reason === 'completed' ? 3 : 2;
    assert.partialDeepStrictEqual(reply, { ok: true, result: { status: reason, total: 3, frames_played: count } });
    assert.deepEqual(steps, [2, 0, 1].slice(0, count).map((index, i) =>
      [i + 1, index, frames[i].sop_instance_uid, 1500, previousDepth]));
    assert.equal(viewer.cineStatus, null);
    assert.equal(getEventListeners(element, 'wheel').length, 0);
    assert.equal(getEventListeners(page, 'keydown').length, 0);
    viewer.stopCine();
    assert.equal(viewer.getUndoStackDepth(), previousDepth + 1);
    const undo = { command_id: reply.result.command_id };
    assert.deepEqual(await succeeds(viewer, request('openpacs.undo', undo)), { restored: undo.command_id });
    assert.deepEqual(viewer.getViewportState(), before);
    assert.equal(viewer.getUndoStackDepth(), previousDepth);
    await rejectsCommand(viewer, request('openpacs.undo', undo), 'UNDO_UNAVAILABLE');
  });
}

test('US cine seeks the requested range in live clip order at the acquisition frame rate', async (t) => {
  const sop = '2.25.411';
  const series = displaySet(3, { Modality: 'US', instances: [{ SOPInstanceUID: sop, NumberOfFrames: 5, FrameTime: 20 }] });
  const viewer = sourceViewer(t, [series]);
  const live = viewer.imaging.live(viewportId);
  live.getImageIds = () => [5, 4, 3, 2, 1].map((n) => `wadors:/instances/${sop}/frames/${n}`);
  const seek = t.mock.method(live, 'setImageIdIndex');
  const before = viewer.getViewportState();
  const reply = await viewer.executeAnimated({
    series_instance_uid: series.SeriesInstanceUID, start_frame1: 2, end_frame1: 4,
  });
  assert.partialDeepStrictEqual(reply, { ok: true, result: { status: 'completed', frames_played: 3, fps: 50 } });
  assert.deepEqual(seek.mock.calls.map((c) => c.arguments[0]), [3, 2, 1]);
  assert.equal(viewer.getViewportState().viewports[0].frame1, 4);
  assert.equal(viewer.getUndoStackDepth(), 1);
  await succeeds(viewer, request('openpacs.undo', { command_id: reply.result.command_id }));
  assert.deepEqual(viewer.getViewportState(), before);
  assert.equal(viewer.getUndoStackDepth(), 0);
});

test('Undo requested while the stopped cine seek is in flight restores after that seek', async (t) => {
  const series = displaySet(1);
  const viewer = sourceViewer(t, [series]);
  const before = viewer.getViewportState();
  const live = viewer.imaging.live(viewportId);
  const move = live.setImageIdIndex.bind(live);
  const started = Promise.withResolvers(), release = Promise.withResolvers();
  const seek = t.mock.method(live, 'setImageIdIndex', async (index) => {
    started.resolve();
    await release.promise;
    await move(index);
  });
  const playback = viewer.executeAnimated({ series_instance_uid: series.SeriesInstanceUID, start_frame1: 2 });
  await started.promise;
  viewer.stopCine();
  const id = viewer.receipt?.id, depthAtStop = viewer.getUndoStackDepth();
  const undo = succeeds(viewer, request('openpacs.undo', { command_id: id }));
  release.resolve();
  const [reply, restored] = await Promise.all([playback, undo]);
  assert.equal(depthAtStop, 1);
  assert.partialDeepStrictEqual(reply, { ok: true, result: { status: 'stopped', command_id: id } });
  assert.deepEqual(restored, { restored: id });
  assert.deepEqual(seek.mock.calls.map((c) => c.arguments[0]), [1, 0]);
  assert.deepEqual(viewer.getViewportState(), before);
  assert.equal(viewer.getUndoStackDepth(), 0);

  // If a cine seek is aborted before the viewport reaches the target index, im.slice exits immediately
  // without waiting 4s or throwing SEEK_FAILED.
  const stalled = Promise.withResolvers();
  const stalledSeek = t.mock.method(live, 'setImageIdIndex', async () => {
    stalled.resolve();
    // Simulate a viewport that stayed on index 0 (e.g. uncached frame interrupted by wheel).
  });
  const t0 = performance.now();
  const interrupted = viewer.executeAnimated({ series_instance_uid: series.SeriesInstanceUID, start_frame1: 2 });
  await stalled.promise;
  viewer.stopCine('wheel');
  const interruptedReply = await interrupted;
  stalledSeek.mock.restore();
  assert.equal(interruptedReply.ok, true);
  assert.equal(interruptedReply.result.status, 'wheel');
  assert.ok(performance.now() - t0 < 1000, 'Aborted cine seek must exit immediately without 4s timeout');
});

function caseD() {
  const mr = (number, phase, options = {}) => displaySet(number, {
    Modality: 'MR',
    SeriesDescription: phase,
    ...options,
  });
  const prior = { StudyInstanceUID: priorUid, StudyDate: '20260320' };
  const currentArterial = mr(1, 'arterial');
  const currentPortal = mr(2, 'portal');
  const priorArterial = mr(3, 'arterial', prior);
  const priorPortal = mr(4, 'portal', prior);
  const recentIncomplete = mr(5, 'arterial', { StudyInstanceUID: '2.25.95', StudyDate: '20260401' });
  return {
    priorPortal,
    displays: [currentPortal, priorPortal, recentIncomplete, priorArterial, currentArterial],
    expected: [currentArterial, currentPortal, priorArterial, priorPortal],
    protocol: {
      version: 2,
      name: 'liver-mri-multiphasic-prior',
      study_match: { modality: 'MR' },
      prior: { selector: 'most_recent_matching' },
      sync: { scroll: true, voi: false },
      layout: { rows: 2, columns: 2 },
      viewports: ['current', 'prior'].flatMap((study) =>
        [['arterial'], ['portal', 'venous']].map((tokens) => ({
          study,
          match: { modality: 'MR', plane: 'axial', description_tokens: tokens },
          voi: 'series_default',
        })),
      ),
    },
  };
}

test('Case D hangs and captures current and prior arterial and portal series', async (t) => {
  const { displays, expected, protocol } = caseD();
  const viewer = viewerFixture(t, displays);
  const command = request('openpacs.applyHangingProtocol', { protocol });
  const slots = expected.map((series) => ({
    quality: 'matched',
    displaySetInstanceUID: series.displaySetInstanceUID,
    voi: 'series_default',
  }));
  assert.deepEqual(await succeeds(viewer, command), { slots, command_id: command.id });
  const state = viewer.state();
  assert.deepEqual(state.layout, { rows: 2, columns: 2 });
  assert.deepEqual(state.sync, { scroll: true, voi: false });
  assert.deepEqual(state.viewports.map((pane) => [pane.image.study_instance_uid, pane.series_instance_uid]),
    expected.map((series) => [series.StudyInstanceUID, series.SeriesInstanceUID]));
  const captured = await succeeds(viewer, request('openpacs.captureHangingProtocol'));
  assert.deepEqual(captured, {
    protocol: {
      ...protocol,
      name: 'Current layout',
      viewports: ['current', 'prior'].flatMap((study) =>
        ['arterial', 'portal'].map((phase) => ({
          study,
          match: { modality: 'MR', plane: 'axial', description_tokens: [phase] },
          voi: 'series_default',
        })),
      ),
    },
    slots,
  });
  assert.equal(viewer.undoDepth(), 1);
});

test('Case D remote QIDO lookup requests 00081030,00080060 includefield for Orthanc compatibility', async (t) => {
  const { expected, protocol } = caseD();
  const currentOnly = [expected[0], expected[1]].map((s) => ({ ...s, StudyDescription: 'MRI liver' }));
  const priorSets = [expected[2], expected[3]].map((s) => ({ ...s, StudyDescription: 'MRI liver (prior)' }));
  const activeDisplays = [...currentOnly];
  const seenUrls = [];
  const viewer = viewerFixture(t, activeDisplays);
  setTestGlobal(t, 'fetch', async (url) => {
    seenUrls.push(String(url));
    assert.ok(String(url).includes('includefield=00081030%2C00080060'), String(url));
    return Response.json([
      {
        '0020000D': { Value: [priorUid] },
        '00100020': { Value: ['synthetic-1'] },
        '00080020': { Value: ['20260320'] },
        '00080030': { Value: ['120000'] },
        '00081030': { Value: ['MRI liver without and with contrast (prior)'] },
        '00080060': { Value: ['MR'] },
      },
    ]);
  });
  extension.onModeEnter({
    extensionManager: {
      getActiveDataSource: () => [{
        retrieve: {
          series: {
            async metadata({ StudyInstanceUID }) {
              if (StudyInstanceUID === priorUid) activeDisplays.push(...priorSets);
            },
          },
        },
      }],
    },
  });
  const reply = await viewer.execute(
    request('openpacs.applyHangingProtocol', {
      protocol: { ...protocol, study_match: { modality: 'MR', description_any_of: ['liver', 'mri'] } },
    }),
  );
  assert.equal(reply.ok, true, JSON.stringify(reply));
  assert.equal(seenUrls.length >= 1, true);
});

test('Case D rejects mixed patient data and embedded UIDs before changing the layout', async (t) => {
  const { displays, priorPortal, protocol } = caseD();
  priorPortal.PatientID = 'synthetic-2';
  const viewer = viewerFixture(t, displays);
  const initial = viewer.state();
  await rejectsCommand(viewer, request('openpacs.applyHangingProtocol', { protocol }), 'PATIENT_MISMATCH');
  priorPortal.PatientID = 'synthetic-1';
  protocol.viewports[0].match.description_tokens.push(studyUid);
  await rejectsCommand(viewer, request('openpacs.applyHangingProtocol', { protocol }), 'INVALID_PARAMS');
  assert.deepEqual(viewer.state(), initial);
  assert.equal(viewer.undoDepth(), 0);
});

test('undo keeps the latest 20 changes, restores once and rejects command replays', async (t) => {
  const viewer = viewerFixture(t);
  const changes = Array.from({ length: 21 }, (_, index) =>
    request('setWindowPreset', { window_width: 150 + index, window_center: 60 }),
  );
  for (const change of changes) {
    assert.equal((await succeeds(viewer, change)).command_id, change.id);
  }
  assert.equal(viewer.undoDepth(), 20);
  assert.equal(viewer.state().viewports[0].voi.window_width, 170);
  await rejectsCommand(viewer, request('openpacs.undo', { command_id: changes[0].id }), 'UNDO_UNAVAILABLE');
  await rejectsCommand(viewer, changes[0], 'DUPLICATE_COMMAND');
  assert.equal(viewer.undoDepth(), 20);
  const lastId = changes.at(-1).id;
  const undo = request('openpacs.undo', { command_id: lastId });
  assert.deepEqual(await succeeds(viewer, undo), { restored: lastId });
  assert.equal(viewer.state().viewports[0].voi.window_width, 169);
  await rejectsCommand(viewer, request(undo.command, undo.params), 'UNDO_UNAVAILABLE');
  await rejectsCommand(viewer, undo, 'DUPLICATE_COMMAND');
  assert.equal(viewer.undoDepth(), 19);
  assert.equal(viewer.state().viewports[0].voi.window_width, 169);
});

test('measurement is proposed only for the displayed frame of reference', async (t) => {
  const viewer = viewerFixture(t);
  const params = { tool: 'Length', world_points: [[1, 2, 3], [4, 5, 6]], frame_of_reference_uid: frameUid };
  const command = request('createMeasurement', params);
  const measurement = { ...params, id: command.id, study: studyUid, origin: 'agent_proposed' };
  assert.deepEqual(await succeeds(viewer, command), measurement);
  await rejectsCommand(viewer, request(command.command, { ...params, frame_of_reference_uid: '2.25.201' }),
    'FRAME_OF_REFERENCE_MISMATCH');
  assert.deepEqual(await succeeds(viewer, request('getMeasurements')), { measurements: [measurement] });
  assert.equal(viewer.undoDepth(), 0);
});

test('declining either confirmation prevents saving or inserting text', { timeout: 2000 }, async (t) => {
  const viewer = viewerFixture(t);
  const prompts = [];
  let report;
  const dispatch = EventTarget.prototype.dispatchEvent;
  // The sidebar receives this change event and resolves the approval through the same callback.
  t.mock.method(EventTarget.prototype, 'dispatchEvent', function (event) {
    const result = dispatch.call(this, event);
    if (event.type === 'change' && this.approval) {
      const { command, params, resolve } = this.approval;
      prompts.push({ command, params });
      report = this.report;
      resolve(false);
    }
    return result;
  });
  const save = request('saveHangingProtocol', { name: 'My layout', scope: 'user', overwrite: false });
  const insert = request('openpacs.reportInsert', {
    section: 'findings',
    text: 'Synthetic test finding.',
    source_refs: ['test-reference'],
  });
  for (const command of [save, insert]) {
    await rejectsCommand(viewer, command, 'HUMAN_REQUIRED');
  }
  assert.deepEqual(prompts, [save, insert].map(({ command, params }) => ({ command, params })));
  assert.equal(viewer.localStorage.setItem.mock.callCount(), 0);
  assert.deepEqual(report, { findings: '', impression: '', communication: '', signed: false });
  assert.equal(viewer.undoDepth(), 0);
});

const { vectors } = JSON.parse(readFileSync(
  new URL('../../../hilum/protocol/v1/test-vectors.json', import.meta.url), 'utf8',
));
test('detached verification matches all six golden vectors and detects payload changes', async (t) => {
  assert.equal(vectors.length, 6);
  for (const { id, signed_envelope, public_jwk, valid } of vectors) {
    await t.test(id, async () => {
      assert.equal(await verifyDetached(signed_envelope, public_jwk), valid);
    });
  }
  const { signed_envelope, public_jwk } = vectors[0];
  const tampered = { ...signed_envelope, sequence: signed_envelope.sequence + 1 };
  assert.equal(await verifyDetached(tampered, public_jwk), false);
});

function signer(kid) {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const jwk = { ...publicKey.export({ format: 'jwk' }), kid };
  const encode = (value) => Buffer.from(JSON.stringify(value, (_, item) => {
    if (!item || item.constructor !== Object) return item;
    return Object.fromEntries(Object.keys(item).sort().map((key) => [key, item[key]]));
  })).toString('base64url');
  const header = encode({ alg: 'EdDSA', kid });
  const signed = (value) => ({
    ...value,
    signature: {
      alg: 'EdDSA',
      kid,
      jws: header + '..' + sign(null, Buffer.from(header + '.' + encode(value)), privateKey).toString('base64url'),
    },
  });
  return { jwk, signed };
}

function receiptFixture(t, page) {
  const { jwk, signed } = signer('test-identity');
  const threadId = 'test-thread';
  const ackId = 'test-ack';
  const noteId = 'test-note';
  const actor = { actor_display: 'Dr. Rivera', actor_credential: 'DO' };
  const ack = {
    thread_id: threadId, message_id: ackId, type: 'status',
    sender: { actor_type: 'human', role: 'covering_provider' },
    authn: { method: 'test-authentication' },
    body: { code: 'acknowledged', ...actor },
  };
  const proof = {
    thread_id: threadId, ack_id: ackId, message_id: ackId, category: 1,
    actor_role: 'covering_provider', ...actor,
    acknowledged_at: '2026-04-20T08:15:30-05:00',
    report_statement: formatCommunicationReceipt({
      cat: 1, name: 'Dr. Rivera', credential: 'DO', role: 'covering_provider',
      time: '13:15:30 UTC', date: '2026-04-20', ack_id: ackId,
    }),
  };
  const path = '/v1/threads/' + threadId;
  const messagesPath = path + '/messages';
  const proofPath = '/ext/openpacs' + path + '/acknowledgment-identity/' + ackId;
  const note = signed({
    ...ack, message_id: noteId, body: { ...ack.body, note: 'rad_noted: reviewed' },
  });
  const responses = new Map([
    [path, { thread_id: threadId, category: 1 }],
    [messagesPath, { messages: [{ envelope: signed(ack) }, { envelope: note }] }],
    [proofPath, signed(proof)],
    ['/v1/jwks', { keys: [jwk] }],
  ]);
  const fetch = t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.method, url === '/v1/human/actions' ? 'POST' : 'GET');
    assert.equal(options.headers.Authorization, 'Bearer synthetic-access');
    assert.ok(responses.has(url), 'Unexpected request: ' + url);
    return Response.json(responses.get(url));
  });
  const config = { openpacs: { identityKeyId: jwk.kid, getAccessToken: async () => 'synthetic-access' } };
  if (page) page.config = config;
  else setTestGlobal(t, 'window', { config });
  return { ack, ackId, fetch, messagesPath, noteId, proof, proofPath, responses, signed, threadId };
}

function timelineFixture(t, page) {
  const fixture = receiptFixture(t, page);
  const { ack, responses, messagesPath, signed, threadId } = fixture;
  const agent = signer('test-agent');
  responses.get('/v1/jwks').keys.unshift(agent.jwk);
  const sender = { actor_type: 'agent', role: 'radiologist' };
  const event = (id, sequence, time, type, body) => ({
    thread_id: threadId, message_id: id, sequence, created_at: `2026-04-20T13:${time}Z`, type, body, sender,
  });
  const messages = [
    agent.signed(event('outreach', 1, '00:00', 'finding', { category: 2 })),
    agent.signed(event('reminder', 2, '05:00', 'status', { code: 'reminder' })),
    agent.signed(event('escalation', 3, '08:00', 'status', { code: 'escalated' })),
    agent.signed(event('safety-net', 4, '10:00', 'safety_net', { category: 1 })),
    signed({ ...ack, sequence: 5, created_at: '2026-04-20T13:15:30Z' }),
    signed({
      ...event('consult', 6, '17:00', 'status', { code: 'result_communicated' }),
      sender: { actor_type: 'human', role: 'radiologist' }, authn: ack.authn,
    }),
  ];
  responses.set(messagesPath, { messages: messages.map((envelope) => ({ envelope })) });
  return { ...fixture, messages, agent };
}

test('timeline uses ordered, signed outreach and contact events, not chat or another thread', async (t) => {
  const { threadId, ackId, messages, responses, messagesPath } = timelineFixture(t);
  responses.set(messagesPath, [
    { ...messages[0], thread_id: 'other-thread' },
    { thread_id: threadId, type: 'question', body: { text: 'Not evidence of contact.' } },
    ...messages.toReversed().map((envelope) => ({ envelope })),
  ]);
  const summary = await verifiedCommunicationTimeline(threadId);
  assert.deepEqual(summary.refs, ['outreach', 'reminder', 'escalation', 'safety-net', ackId, 'consult']);
  assert.deepEqual(summary.events.map((e) => [e.kind, e.minutes_after_outreach]), [
    ['outreach', 0], ['reminder', 5], ['escalated', 8], ['safety_net', 10],
    ['acknowledged', 16], ['result_communicated', 17],
  ]);
  assert.match(summary.timeline, /acknowledged by Dr\. Rivera, DO \(covering provider\) at 13:15 UTC/);
  assert.match(summary.verbalConsult, /Dr\. Rivera, DO \(covering provider\).*13:17 UTC.*verification consult/);
  assert.equal(summary.text, summary.timeline + ' ' + summary.verbalConsult);
});

test('one altered envelope of any contributing kind invalidates the entire timeline', async (t) => {
  const { threadId, messages, responses, messagesPath } = timelineFixture(t);
  for (const [i, message] of messages.entries()) {
    responses.set(messagesPath, messages.with(i, { ...message, created_at: '2026-04-20T16:00:00Z' }));
    await assert.rejects(verifiedCommunicationTimeline(threadId), /Communication record could not be verified/, message.message_id);
  }
});

test('timeline requires the pinned identity signer for humans and a current registry key for agents', async (t) => {
  const { threadId, messages, responses, messagesPath, agent } = timelineFixture(t);
  const { signature, ...ack } = messages[4];
  for (const replacement of [
    ack,
    agent.signed(ack),
    { ...ack, signature: { ...signature, jws: messages[5].signature.jws } },
  ]) {
    responses.set(messagesPath, messages.with(4, replacement));
    await assert.rejects(verifiedCommunicationTimeline(threadId), /Communication record could not be verified/);
  }
  responses.set(messagesPath, messages);
  agent.jwk.revoked_at = '2026-04-19T13:00:00Z';
  await assert.rejects(verifiedCommunicationTimeline(threadId), /Communication record could not be verified/);
});

test('Zoop, draft hold, signed base and addendum survive report updates and receipt polls', async (t) => {
  const viewer = sourceViewer(t);
  const { threadId, messages, messagesPath, responses, proof, proofPath, signed, fetch } = timelineFixture(t, window);
  viewer.threadId = threadId;
  Object.assign(viewer.report, { findings: 'Synthetic finding.', impression: 'Synthetic impression.' });
  const approvals = [];
  viewer.addEventListener('change', () => {
    if (viewer.approval) {
      approvals.push(viewer.approval.params.text);
      viewer.approval.resolve(true);
    }
  });
  responses.set(messagesPath, [messages[0]]);
  const initial = (await verifiedCommunicationTimeline(threadId)).text;
  const realTimeout = globalThis.setTimeout;
  let poll;
  // Drive the real receipt-poll callback without a 2.5s wall-clock wait.
  t.mock.method(globalThis, 'setTimeout', (callback, ms, ...args) => {
    if (ms !== 2500) return realTimeout(callback, ms, ...args);
    poll = callback;
  });
  const ui = mountReport(Report, { viewer, thread: threadId, study: studyUid, visible: true, busy: false });
  try {
    await t.waitFor(() => { assert.ok(poll); ui.button('Document in Report'); });
    ui.click('Hold in draft');
    ui.render();
    assert.equal(ui.button('Sign report').attributes.has('disabled'), true);
    await ui.click('Document in Report');
    assert.deepEqual(approvals, [initial]);
    ui.render();
    assert.equal(ui.button('In report').attributes.has('disabled'), true);
    assert.deepEqual(viewer.report.communicationEntries, [initial]);
    assert.equal(viewer.report.communication, initial);

    responses.set(messagesPath, messages);
    await poll();
    await poll();
    ui.render({ visible: false });
    assert.deepEqual(viewer.report.communicationEntries, [initial]);
    const communication = initial + '\n' + proof.report_statement;
    assert.equal(viewer.report.communication, communication);
    assert.equal(viewer.report.heldInDraft, true);
    assert.equal(viewer.report.signed, false);

    poll = undefined;
    ui.render({ visible: true });
    await t.waitFor(() => { assert.ok(poll); ui.button('Document in Report'); });
    assert.equal(ui.button('Sign report').attributes.has('disabled'), true);
    ui.click('Hold in draft');
    ui.render();
    responses.set('/v1/human/actions', { thread_id: threadId, message_id: randomUUID() });
    await ui.click('Sign report');
    ui.render();
    const actions = fetch.mock.calls.filter(({ arguments: [url] }) => url === '/v1/human/actions');
    assert.equal(actions.length, 1);
    assert.partialDeepStrictEqual(JSON.parse(actions[0].arguments[1].body), { thread_id: threadId, body: { code: 'report_signed' } });
    assert.equal(ui.button('Sign report').attributes.has('disabled'), true);

    const updated = (await verifiedCommunicationTimeline(threadId)).text;
    assert.notEqual(updated, initial);
    responses.set(messagesPath, messages.with(0, { ...messages[0], sequence: 999 }));
    await assert.rejects(ui.click('Document in Report'), /Communication record could not be verified/);
    assert.equal(viewer.report.addendum, '');
    responses.set(messagesPath, messages);
    await ui.click('Document in Report');
    const extra = { section: 'findings', text: 'Synthetic clarification.', source_refs: ['test-reference'] };
    await insertIntoReport(viewer, extra);
    assert.deepEqual(approvals, [initial, updated, updated, extra.text]);
    const { report_statement, ...nextProof } = proof;
    responses.set(proofPath, signed({ ...nextProof, acknowledged_at: '2026-04-20T13:45:00Z' }));
    assert.notEqual((await communicationDetail(threadId)).sentence, report_statement);
    await poll();
    ui.render({ visible: false });
    assert.deepEqual(viewer.report.communicationEntries, [initial]);
    assert.equal(viewer.report.addendum, updated + '\n' + extra.text);
    assert.equal(viewer.report.signed, true);
    assert.equal(viewer.report.heldInDraft, false);
    assert.equal(viewer.report.communication, communication);
    assert.equal(viewer.report.findings, 'Synthetic finding.');
    assert.equal(viewer.report.impression, 'Synthetic impression.');
    assert.ok(ui.paragraphs().includes(initial));
    assert.ok(ui.paragraphs().includes(viewer.report.addendum));
  } finally {
    ui.unmount();
  }
});

test('Joint Commission receipt uses the verified clinician and skips a newer review note', async (t) => {
  const { ackId, fetch, messagesPath, noteId, proof, threadId } = receiptFixture(t);
  assert.deepEqual(await communicationDetail(threadId), { sentence: proof.report_statement, ackId });
  fetch.mock.resetCalls();
  assert.deepEqual(await communicationDetail(threadId, noteId), { sentence: '', ackId: '' });
  assert.deepEqual(fetch.mock.calls.map(({ arguments: [url] }) => url).sort(),
    [messagesPath, '/v1/threads/' + threadId].sort());
});

test('Joint Commission receipt requires both valid signatures and matching receipt identity', async (t) => {
  const { ack, ackId, messagesPath, proof, proofPath, responses, signed, threadId } = receiptFixture(t);
  responses.set(proofPath, { ...signed(proof), actor_credential: 'MD' });
  await assert.rejects(communicationDetail(threadId, ackId), /Acknowledgment could not be verified/);
  responses.set(proofPath, signed({ ...proof, message_id: 'another-ack' }));
  await assert.rejects(communicationDetail(threadId, ackId), /Acknowledgment could not be verified/);
  responses.set(proofPath, signed(proof));
  responses.set(messagesPath, [{ ...signed(ack), body: { ...ack.body, actor_display: 'Dr. Reed' } }]);
  await assert.rejects(communicationDetail(threadId, ackId), /Acknowledgment could not be verified/);
});

test('Joint Commission receipt ignores pre-escalation acknowledgments after a new Category 1 safety_net', async (t) => {
  const { ack, ackId, messagesPath, proof, proofPath, responses, signed, threadId } = receiptFixture(t);
  const safetyNet = signed({
    thread_id: threadId,
    message_id: 'cat1-safety-net',
    type: 'safety_net',
    sender: { actor_type: 'human', role: 'patient' },
    body: { category: 1 },
  });
  responses.set(messagesPath, { messages: [{ envelope: signed(ack) }, { envelope: safetyNet }] });
  assert.deepEqual(await communicationDetail(threadId), { sentence: '', ackId: '' });

  const postSafetyAckId = 'cat1-ack-after-safety-net';
  const postSafetyAck = signed({
    ...ack,
    message_id: postSafetyAckId,
    body: { ...ack.body, target_message_id: 'cat1-safety-net' },
  });
  const postSafetyProof = signed({
    ...proof,
    ack_id: postSafetyAckId,
    message_id: postSafetyAckId,
    target_message_id: 'cat1-safety-net',
    report_statement: proof.report_statement.replace(ackId, postSafetyAckId),
  });
  responses.set('/ext/openpacs/v1/threads/' + threadId + '/acknowledgment-identity/' + postSafetyAckId, postSafetyProof);
  responses.set(messagesPath, { messages: [{ envelope: signed(ack) }, { envelope: safetyNet }, { envelope: postSafetyAck }] });
  assert.deepEqual(await communicationDetail(threadId), {
    sentence: postSafetyProof.report_statement,
    ackId: postSafetyAckId,
  });
});

test('resolvePatientBaseUrl prefers /openpacs-env.json PUBLIC_PATIENT_BASE_URL over localhost:3200', async (t) => {
  setTestGlobal(t, 'window', { config: { openpacs: { identityKeyId: 'hilum-relay', publicPatientBaseUrl: '' } } });
  setTestGlobal(t, 'fetch', async (url) => {
    assert.equal(url, '/openpacs-env.json');
    return Response.json({ publicPatientBaseUrl: 'https://demo-phone.example.org' });
  });
  assert.equal(await resolvePatientBaseUrl('http://localhost:3000'), 'https://demo-phone.example.org');
  assert.equal(globalThis.window.config.openpacs.publicPatientBaseUrl, 'https://demo-phone.example.org');
});

test('serializeMeasurements preserves agent_proposed fail-closed flag and omits non-numeric accepted annotations', () => {
  const raw = [
    {
      id: 'm-1',
      study: '2.25.100',
      tool: 'Length',
      label: 'Right adrenal short axis',
      world_points: [[0, 0, 0], [12, 16, 0]],
      frame_of_reference_uid: '2.25.200',
      origin: 'agent_proposed',
    },
    {
      id: 'm-2',
      study: '2.25.100',
      tool: 'Length',
      label: 'Accepted lesion',
      world_points: [[0, 0, 0], [3, 4, 12]],
      origin: 'human_accepted',
    },
    {
      id: 'm-3',
      study: '2.25.100',
      tool: 'Probe',
      label: '1-point marker',
      world_points: [[1, 2, 3]],
      origin: 'human_accepted',
    },
    {
      id: 'm-4',
      study: '2.25.100',
      tool: 'ArrowAnnotate',
      label: '2-point arrow',
      world_points: [[0, 0, 0], [10, 0, 0]],
      origin: 'human_accepted',
    },
    {
      id: 'm-5',
      study: '2.25.100',
      tool: 'ArrowAnnotate',
      label: 'Unaccepted arrow',
      world_points: [[0, 0, 0], [10, 0, 0]],
      origin: 'agent_proposed',
    },
  ];
  assert.deepEqual(serializeMeasurements(raw), [
    {
      id: 'm-1',
      label: 'Right adrenal short axis',
      value: 20,
      unit: 'mm',
      origin: 'agent_proposed',
      accepted: false,
    },
    {
      id: 'm-2',
      label: 'Accepted lesion',
      value: 13,
      unit: 'mm',
      origin: 'human_accepted',
      accepted: true,
    },
    {
      id: 'm-5',
      label: 'Unaccepted arrow',
      value: 0,
      unit: 'mm',
      origin: 'agent_proposed',
      accepted: false,
    },
  ]);
});

test('Phase-7 (2B): openpacs-island uses flex remaining-height layout and closes idle OHIF cine without stopping active playback', (t) => {
  t.after(() => extension.onModeExit());
  const { context } = viewerContext(t);
  let cineEnabled = true;
  let cinePlaying = false;
  let cineChangedCb = null;
  const setCalls = [];
  context.servicesManager.services.cineService = {
    EVENTS: { CINE_STATE_CHANGED: 'cine_changed' },
    getState: () => ({ isCineEnabled: cineEnabled, cines: { 'vp-0': { isPlaying: cinePlaying } } }),
    setIsCineEnabled: (v) => {
      cineEnabled = v;
      setCalls.push(v);
    },
    subscribe: (_ev, cb) => {
      cineChangedCb = cb;
      return { unsubscribe: () => {} };
    },
  };

  const panel = extension.getPanelModule(context)[0];
  const islandEl = panel.component();
  assert.equal(islandEl.props.className, 'openpacs-island');
  assert.equal(islandEl.props.style.flex, '1 1 0%');
  assert.equal(islandEl.props.style.minHeight, 0);
  assert.equal(islandEl.props.style.overflow, 'hidden');
  assert.equal(islandEl.props.style.height, undefined);

  const stackScrollCfg = { invert: true, loop: true, debounceIfNotLoaded: true };
  let appliedStackScrollCfg = null;
  context.servicesManager.services.toolGroupService = {
    EVENTS: { TOOLGROUP_CREATED: 'tg_created' },
    getToolGroupIds: () => ['default'],
    getToolGroup: () => ({
      getToolConfiguration: (name) => (name === 'StackScroll' ? stackScrollCfg : undefined),
      setToolConfiguration: (name, cfg) => {
        if (name === 'StackScroll') appliedStackScrollCfg = cfg;
      },
    }),
    subscribe: () => ({ unsubscribe: () => {} }),
  };

  extension.onModeEnter(context);
  assert.equal(cineEnabled, false, 'Idle OHIF cine bar must close on load');
  assert.deepEqual(setCalls, [false]);
  assert.deepEqual(appliedStackScrollCfg, {
    invert: false,
    loop: false,
    debounceIfNotLoaded: true,
  });

  cineEnabled = true;
  cinePlaying = true;
  cineChangedCb?.();
  assert.equal(cineEnabled, true, 'Actively playing cine must not be closed');

  // installStageSync caches trusted hilum:scenario-variant before CockpitSidebar mounts and clears on exit.
  const variantEvent = Object.assign(new Event('message'), {
    origin: 'http://localhost:3100',
    source: window,
    data: { type: 'hilum:scenario-variant', variant: '3A', threadId: '', resetEpisode: true },
  });
  window.dispatchEvent(variantEvent);
  assert.deepEqual(window.__OPENPACS_STAGE_VARIANT__, {
    variant: '3A',
    threadId: '',
    resetEpisode: true,
  });
  extension.onModeExit();
  assert.equal(window.__OPENPACS_STAGE_VARIANT__, undefined);
});
