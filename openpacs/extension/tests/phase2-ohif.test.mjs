import assert from 'node:assert/strict';
import { generateKeyPairSync, randomUUID, sign } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import test from 'node:test';
import { createElement } from 'react';
import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import { Simulate } from 'react-dom/test-utils';
import ts from 'typescript';

const src = new URL('../src/', import.meta.url);
const shared = new URL('../../../apps/shared/', import.meta.url);
const clinicalStrings = new URL('clinical-strings.ts', shared);
const sharedJcs = new URL('jcs.ts', shared);

const hooks = registerHooks({
  resolve(specifier, context, nextResolve) {
    if (context.parentURL?.startsWith(src.href)) {
      if (specifier === '../../apps/shared/clinical-strings') {
        return nextResolve(clinicalStrings.href, context);
      }
      if (specifier === '../../../apps/shared/jcs') {
        return nextResolve(sharedJcs.href, context);
      }
      if (specifier === 'openpacs:validate') {
        return nextResolve(new URL('./validate.mjs', import.meta.url).href, context);
      }
      if (/^\.\/\w+$/.test(specifier)) {
        const tsUrl = new URL(specifier + '.ts', src);
        const tsxUrl = new URL(specifier + '.tsx', src);
        return nextResolve((existsSync(tsUrl) ? tsUrl : tsxUrl).href, context);
      }
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url.startsWith(src.href) && /\.(wav|css)$/.test(url)) {
      return { format: 'module', source: 'export default "";', shortCircuit: true };
    }
    if (
      url === clinicalStrings.href ||
      url === sharedJcs.href ||
      (url.startsWith(src.href) && /\.tsx?$/.test(url))
    ) {
      const { outputText } = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
        compilerOptions: {
          module: ts.ModuleKind.ESNext,
          target: ts.ScriptTarget.ES2022,
          jsx: ts.JsxEmit.ReactJSX,
        },
      });
      return { format: 'module', source: outputText, shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const { CockpitSidebar } = await import('../src/CockpitSidebar.tsx');
const { Report, bindReport, reportState } = await import('../src/Report.tsx');
const { cases } = await import('../src/Finding.tsx');
const { Viewer, envelope } = await import('../src/viewerCommands.ts');
const { serializeMeasurements } = await import('../src/api.ts');
const { computeSubjectHash } = await import(sharedJcs.href);
const { formatCommunicationReceipt } = await import(clinicalStrings.href);
hooks.deregister();

const STUDY_A = '2.25.100';
const STUDY_B = '2.25.200';
const FRAME_UID = '2.25.300';
const VIEWPORT_ID = 'viewport-0';
const CAMERA = { focalPoint: [1, 2, 3], parallelScale: 160 };
const INITIAL_VOI = { lower: 0, upper: 200 };

class SyntheticElement extends EventTarget {
  nodeType = 1;
  children = [];
  attributes = new Map();
  textContent = '';
  value = '';
  href = '';
  download = '';
  style = {};
  parentNode = null;

  constructor(document, tag, onClick) {
    super();
    this.ownerDocument = document;
    this.nodeName = this.tagName = tag.toUpperCase();
    this._onClick = onClick;
  }
  appendChild(child) {
    this.insertBefore(child, null);
    return child;
  }
  insertBefore(child, sibling) {
    child.parentNode?.removeChild(child);
    const index = sibling === null ? this.children.length : this.children.indexOf(sibling);
    assert.notEqual(index, -1);
    this.children.splice(index, 0, child);
    child.parentNode = this;
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    assert.notEqual(index, -1);
    this.children.splice(index, 1);
    child.parentNode = null;
    return child;
  }
  remove() {
    this.parentNode?.removeChild(this);
  }
  click() {
    this._onClick?.(this);
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }
  removeAttribute(name) {
    this.attributes.delete(name);
  }
  get options() {
    return this.children.filter((c) => c.tagName === 'OPTION');
  }
  *descendants() {
    for (const child of this.children) {
      yield child;
      if (child instanceof SyntheticElement) yield* child.descendants();
    }
  }
}

function setTestGlobal(t, key, value) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, { value, configurable: true, writable: true });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, key, previous);
    else delete globalThis[key];
  });
}

function makeDom(t, href = 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A) {
  const downloads = [];
  const doc = Object.assign(new EventTarget(), {
    referrer: '',
    hidden: false,
    documentElement: {
      attrs: new Map(),
      getAttribute(k) { return this.attrs.get(k) ?? null; },
      setAttribute(k, v) { this.attrs.set(k, String(v)); },
      removeAttribute(k) { this.attrs.delete(k); },
    },
    getElementById: () => null,
    querySelector: () => null,
  });
  doc.body = new SyntheticElement(doc, 'body');
  doc.createElement = (tag) =>
    new SyntheticElement(doc, tag, (el) => {
      if (el.tagName === 'A') downloads.push({ href: el.href, download: el.download });
    });
  doc.createTextNode = (nodeValue) => ({ nodeType: 3, nodeValue });
  const location = new URL(href);
  const parentWin = {};
  const win = Object.assign(new EventTarget(), {
    location,
    parent: parentWin,
    top: parentWin,
    HTMLIFrameElement: class {},
    config: { openpacs: { identityKeyId: 'hilum-relay', demoRadiologist: 'demo-radiologist' } },
  });
  setTestGlobal(t, 'document', doc);
  setTestGlobal(t, 'location', location);
  setTestGlobal(t, 'window', win);
  setTestGlobal(t, 'sessionStorage', { getItem: () => null, setItem: () => undefined });
  setTestGlobal(t, 'localStorage', { getItem: () => null, setItem: () => undefined });
  setTestGlobal(t, 'WebSocket', undefined);
  return { doc, win, location, parentWin, downloads };
}

function mount(Component, props, doc) {
  const container = doc.createElement('div');
  const root = createRoot(container);
  let lastAction;
  const run = (work) => (lastAction = work());
  const render = (updates = {}) => {
    Object.assign(props, updates);
    flushSync(() => root.render(createElement(Component, { run, ...props })));
  };
  render();
  const findButtons = () => [...container.descendants()].filter((n) => n.tagName === 'BUTTON');
  const button = (label) => {
    const node = findButtons().find((n) => n.textContent === label);
    assert.ok(node, 'Expected button: ' + label + ' in [' + findButtons().map((b) => b.textContent).join(', ') + ']');
    return node;
  };
  const findButton = (label) => findButtons().find((n) => n.textContent === label);
  return {
    container,
    render,
    button,
    findButton,
    paragraphs: () => [...container.descendants()].filter((n) => n.tagName === 'P').map((n) => n.textContent),
    alerts: () =>
      [...container.descendants()]
        .filter((n) => n instanceof SyntheticElement && n.getAttribute('role') === 'alert')
        .map((n) => n.textContent),
    click(label) {
      const node = button(label);
      assert.equal(node.attributes.has('disabled'), false, 'Disabled button: ' + label);
      lastAction = undefined;
      flushSync(() => Simulate.click(node));
      return lastAction;
    },
    unmount: () => root.unmount(),
  };
}

function displaySet(number, options = {}) {
  const seriesUid = '2.25.400.' + number;
  const study = options.StudyInstanceUID ?? STUDY_A;
  return {
    displaySetInstanceUID: 'display-' + number,
    StudyInstanceUID: study,
    SeriesInstanceUID: seriesUid,
    FrameOfReferenceUID: FRAME_UID,
    PatientID: 'SYN-MRN-000004',
    AccessionNumber: 'SYN-ACC-D002',
    StudyDate: '20260420',
    StudyTime: '120000',
    Modality: 'CT',
    SeriesDescription: 'Series ' + number,
    ImageOrientationPatient: [1, 0, 0, 0, 1, 0],
    instances: [1, 2, 3].map((index) => ({
      SOPInstanceUID: seriesUid + '.' + index,
      SOPClassUID: '1.2.840.10008.5.1.4.1.1.2',
      WindowWidth: 200,
      WindowCenter: 100,
    })),
    ...options,
  };
}

function makeViewer(displays = [displaySet(1)], options = {}) {
  const grid = {
    layout: { numRows: 1, numCols: 1 },
    activeViewportId: VIEWPORT_ID,
    viewports: new Map([
      [VIEWPORT_ID, { viewportId: VIEWPORT_ID, displaySetInstanceUIDs: [displays[0].displaySetInstanceUID] }],
    ]),
  };
  const live = new Map();
  const getLive = (id) => {
    if (!live.has(id)) {
      let slice = 0;
      let voiRange = { ...INITIAL_VOI };
      live.set(id, {
        element: new EventTarget(),
        getCamera: () => CAMERA,
        getCurrentImageIdIndex: () => slice,
        getProperties: () => ({ voiRange }),
        async setImageIdIndex(index) {
          if (options.failSeek && index === options.failSeek) throw new Error('Simulated seek failure');
          slice = index;
        },
        setProperties(properties) {
          if (options.failSetProperties) throw new Error('Simulated VOI failure');
          voiRange = properties.voiRange;
        },
      });
    }
    return live.get(id);
  };
  const servicesManager = {
    services: {
      viewportGridService: {
        getState: () => grid,
        async setLayout({ numRows, numCols, findOrCreateViewport }) {
          const panes = Array.from({ length: numRows * numCols }, (_, i) => findOrCreateViewport(i));
          grid.viewports = new Map(panes.map((p) => [p.viewportId, p]));
          grid.layout = { numRows, numCols };
        },
        async setDisplaySetsForViewports(panes) {
          if (options.failRestoreDisplaySet && options.failRestoreDisplaySet(panes)) {
            throw new Error('Simulated restore failure');
          }
          for (const pane of panes) {
            grid.viewports.get(pane.viewportId).displaySetInstanceUIDs = pane.displaySetInstanceUIDs;
            live.delete(pane.viewportId);
          }
        },
      },
      displaySetService: {
        getActiveDisplaySets: () => displays,
        getDisplaySetByUID: (uid) => displays.find((d) => d.displaySetInstanceUID === uid),
      },
      cornerstoneViewportService: {
        getCornerstoneViewport: (id) => getLive(id),
      },
    },
  };
  const viewer = new Viewer({ servicesManager });
  return { viewer, grid, getLive };
}

function makeKeypair(kid = 'hilum-relay') {
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const jwk = { ...publicKey.export({ format: 'jwk' }), kid };
  const canonical = (value) => {
    if (value === null || typeof value !== 'object') return JSON.stringify(value);
    if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
    return (
      '{' +
      Object.keys(value)
        .sort()
        .map((k) => JSON.stringify(k) + ':' + canonical(value[k]))
        .join(',') +
      '}'
    );
  };
  const signed = (payload) => {
    const header = Buffer.from(canonical({ alg: 'EdDSA', kid })).toString('base64url');
    const body = Buffer.from(canonical(payload)).toString('base64url');
    const sig = sign(null, Buffer.from(header + '.' + body), privateKey).toString('base64url');
    return { ...payload, signature: { alg: 'EdDSA', kid, jws: `${header}..${sig}` } };
  };
  return { jwk, signed };
}

function makePart10DicomB64() {
  const bytes = new Uint8Array(140);
  bytes[128] = 0x44; // D
  bytes[129] = 0x49; // I
  bytes[130] = 0x43; // C
  bytes[131] = 0x4d; // M
  bytes[132] = 0x02;
  bytes[133] = 0x00;
  return Buffer.from(bytes).toString('base64');
}

test('Seed #1 request_disclosure: tampered subject fails closed; valid request posts exact 4-key approval_request + fhir_refs question', async (t) => {
  const { doc } = makeDom(t, 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A);
  const { viewer } = makeViewer([displaySet(1)]);
  const threadId = randomUUID();
  const sourceRefs = ['DiagnosticReport/syn-dr-d-outside', 'ImagingStudy/syn-img-d002'];
  const validSubject = {
    version: 1,
    study_instance_uid: STUDY_A,
    text: 'Preliminary note for referring physician approval.',
    source_refs: sourceRefs,
  };
  const validHash = await computeSubjectHash(validSubject);
  const actionsPosted = [];
  let turnIndex = 0;

  setTestGlobal(t, 'fetch', async (url, init = {}) => {
    const path = String(url);
    const method = (init.method ?? 'GET').toUpperCase();
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.startsWith('/v1/threads?accession=')) {
      return Response.json({
        threads: [
          {
            thread_id: threadId,
            accession: 'SYN-ACC-D002',
            patient_ref: 'Patient/syn-patient-cased',
            updated_at: '2026-12-01T01:00:00Z',
          },
        ],
      });
    }
    if (path.endsWith('/traces?stream=1') || path.includes('/messages') || path.includes('/jwks')) {
      return Response.json({ messages: [], keys: [] });
    }
    if (path.startsWith('/r/v1/pacs-agent/turn')) {
      turnIndex += 1;
      const action =
        turnIndex === 1
          ? {
              id: 'disc-tampered',
              kind: 'request_disclosure',
              label: 'Request patient summary approval',
              text: 'TAMPERED summary text that does not match hash.',
              source_refs: sourceRefs,
              gate_type: 'disclosure',
              target_id: 'disclosure:' + STUDY_A,
              subject: { ...validSubject, text: 'TAMPERED summary text that does not match hash.' },
              subject_hash: validHash,
            }
          : {
              id: 'disc-valid',
              kind: 'request_disclosure',
              label: 'Request patient summary approval',
              text: validSubject.text,
              source_refs: sourceRefs,
              gate_type: 'disclosure',
              target_id: 'disclosure:' + STUDY_A,
              subject: validSubject,
              subject_hash: validHash,
            };
      return Response.json({
        reply_text: 'Known outside report reviewed.',
        cited_refs: sourceRefs,
        commands: [],
        proposed_actions: [action],
      });
    }
    if (path === '/v1/human/actions') {
      actionsPosted.push({ method, body: JSON.parse(init.body) });
      return Response.json({ message_id: randomUUID() }, { status: 202 });
    }
    return Response.json({}, { status: 404 });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    await t.waitFor(() => {
      assert.equal(viewer.threadId, threadId);
    });

    const input = [...ui.container.descendants()].find((n) => n.tagName === 'TEXTAREA' && n.getAttribute('id') === 'openpacs-input');
    assert.ok(input, 'Expected composer textarea');

    // Turn 1: tampered subject_hash MUST fail closed with 0 /v1/human/actions posts
    flushSync(() => Simulate.change(input, { target: { value: 'Draft disclosure note' } }));
    ui.click('Send');
    await t.waitFor(() => ui.button('Request patient summary approval'));
    ui.click('Request patient summary approval');
    await t.waitFor(() => {
      assert.ok(ui.alerts().some((msg) => msg.includes('Patient summary could not be verified')));
    });
    assert.equal(actionsPosted.length, 0);

    // Turn 2: valid subject_hash posts exact 4-key approval_request + companion question with fhir_refs
    flushSync(() => Simulate.change(input, { target: { value: 'Draft verified disclosure note' } }));
    ui.click('Send');
    await t.waitFor(() => {
      const btn = ui.button('Request patient summary approval');
      assert.equal(btn.attributes.has('disabled'), false);
    });
    ui.click('Request patient summary approval');
    await t.waitFor(() => assert.equal(actionsPosted.length, 2));

    const [approvalReq, companionQuestion] = actionsPosted;
    assert.equal(approvalReq.body.action, 'post');
    assert.equal(approvalReq.body.type, 'approval_request');
    assert.deepEqual(Object.keys(approvalReq.body.body).sort(), [
      'gate_type',
      'subject_hash',
      'summary',
      'target_id',
    ]);
    assert.deepEqual(approvalReq.body.body, {
      gate_type: 'disclosure',
      target_id: 'disclosure:' + STUDY_A,
      subject_hash: validHash,
      summary: validSubject.text,
    });

    assert.equal(companionQuestion.body.action, 'post');
    assert.equal(companionQuestion.body.type, 'question');
    assert.equal(companionQuestion.body.body.text, validSubject.text);
    assert.deepEqual(companionQuestion.body.body.context_items, [
      { label: 'to:ordering_provider', fhir_refs: sourceRefs },
    ]);
  } finally {
    ui.unmount();
  }
});

test('Report.tsx: POST /communication-summary fallback (F10-2) sends POST {} on verified empty history and mounts Zoop', async (t) => {
  const { doc } = makeDom(t);
  const { viewer } = makeViewer([displaySet(1)]);
  const threadId = randomUUID();
  const { jwk } = makeKeypair();
  const summaryCalls = [];

  const realTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (cb, ms, ...args) => {
    if (ms === 2500 || ms === 10000) return 0;
    return realTimeout(cb, ms, ...args);
  });

  setTestGlobal(t, 'fetch', async (url, init = {}) => {
    const path = String(url);
    const method = (init.method ?? 'GET').toUpperCase();
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/v1/jwks') return Response.json({ keys: [jwk] });
    if (path === `/v1/threads/${threadId}`) {
      return Response.json({ thread_id: threadId, category: 2, accession: 'SYN-ACC-D002', participants: [] });
    }
    if (path === `/v1/threads/${threadId}/messages`) {
      return Response.json({ messages: [] });
    }
    if (path === `/r/v1/threads/${threadId}/communication-summary`) {
      summaryCalls.push({ method, body: init.body ? JSON.parse(init.body) : undefined });
      return Response.json({
        communication_statement: 'Verified communication summary from service.',
        verification_refs: ['ack-ref-1'],
        verification_ref: 'ack-ref-1',
        command: {
          command: 'openpacs.reportInsert',
          params: {
            section: 'communication',
            text: 'Verified communication summary from service.',
            source_refs: ['ack-ref-1'],
            human_ack_ref: 'ack-ref-1',
          },
        },
      });
    }
    return Response.json({}, { status: 404 });
  });

  const ui = mount(Report, { viewer, thread: threadId, study: STUDY_A, accession: 'SYN-ACC-D002', visible: true, busy: false }, doc);
  try {
    await t.waitFor(() => assert.equal(summaryCalls.length, 1));
    assert.equal(summaryCalls[0].method, 'POST');
    assert.deepEqual(summaryCalls[0].body, {});
    await t.waitFor(() => ui.button('Zoop into Report'));
  } finally {
    ui.unmount();
  }
});

test('Report.tsx: study-scoped draft isolation A -> B -> A preserves prose and state per study', (t) => {
  const { doc } = makeDom(t);
  const { viewer } = makeViewer([displaySet(1, { StudyInstanceUID: STUDY_A }), displaySet(2, { StudyInstanceUID: STUDY_B })]);

  const draftA = bindReport(viewer, STUDY_A);
  draftA.findings = 'Study A focal hepatic lesion.';
  draftA.impression = 'Study A impression.';
  draftA.exportStatus = 'Exported · study-a.dcm';

  const draftB = bindReport(viewer, STUDY_B);
  assert.equal(draftB.findings, '');
  assert.equal(draftB.impression, '');
  assert.equal(draftB.exportStatus, '');
  draftB.findings = 'Study B adrenal nodule.';

  const restoredA = bindReport(viewer, STUDY_A);
  assert.equal(restoredA.findings, 'Study A focal hepatic lesion.');
  assert.equal(restoredA.impression, 'Study A impression.');
  assert.equal(restoredA.exportStatus, 'Exported · study-a.dcm');

  const restoredB = bindReport(viewer, STUDY_B);
  assert.equal(restoredB.findings, 'Study B adrenal nodule.');
  assert.ok(doc);
});

test('Report.tsx: missing thread disables Sign report, and Hold in draft blocks Sign anyway', async (t) => {
  const { doc } = makeDom(t);
  const { viewer } = makeViewer([displaySet(1)]);
  const threadId = randomUUID();
  const { jwk } = makeKeypair();

  const realTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (cb, ms, ...args) => {
    if (ms === 2500 || ms === 10000) return 0;
    return realTimeout(cb, ms, ...args);
  });

  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/v1/jwks') return Response.json({ keys: [jwk] });
    if (path === `/v1/threads/${threadId}`) return Response.json({ thread_id: threadId, category: 2, participants: [] });
    if (path === `/v1/threads/${threadId}/messages`) return Response.json({ messages: [] });
    if (path === `/r/v1/threads/${threadId}/communication-summary`) return Response.json({}, { status: 404 });
    if (path === `/r/v1/threads/${threadId}/forgotten-doc-check`) {
      return Response.json({ ok: true, needed: true, reply_text: 'Confirm communication before signing.' });
    }
    return Response.json({}, { status: 404 });
  });

  // Without a thread, Sign report MUST be disabled even in standalone mode (not only embed=1)
  const uiNoThread = mount(Report, { viewer, thread: '', study: STUDY_A, accession: 'SYN-ACC-D002', visible: true, busy: false }, doc);
  try {
    assert.equal(uiNoThread.button('Sign report').attributes.has('disabled'), true);
  } finally {
    uiNoThread.unmount();
  }

  // With a thread: trigger forgotten-doc prompt -> Hold in draft withdraws/blocks Sign anyway
  const ui = mount(Report, { viewer, thread: threadId, study: STUDY_A, accession: 'SYN-ACC-D002', visible: true, busy: false }, doc);
  try {
    await ui.click('Sign report');
    await t.waitFor(() => ui.button('Sign anyway'));
    ui.click('Hold in draft');
    assert.equal(reportState(viewer).heldInDraft, true);
    assert.equal(ui.findButton('Sign anyway'), undefined);
    assert.equal(ui.button('Sign report').attributes.has('disabled'), true);
  } finally {
    ui.unmount();
  }
});

test('Report.tsx (F18): post-sign receipt stays out of signed Communication and appears as Addendum Zoop candidate', async (t) => {
  const { doc } = makeDom(t);
  const { viewer } = makeViewer([displaySet(1)]);
  const threadId = randomUUID();
  const ackId = randomUUID();
  const { jwk, signed } = makeKeypair();
  const lateStatement = formatCommunicationReceipt({
    cat: 2,
    name: 'Dr. Rostova',
    credential: 'MD',
    role: 'ordering_provider',
    time: '01:45:00 UTC',
    date: '2026-12-01',
    ack_id: ackId,
  });

  const ackEnvelope = signed({
    thread_id: threadId,
    message_id: ackId,
    type: 'status',
    sender: { role: 'ordering_provider', actor_type: 'human', participant_id: 'demo-provider' },
    authn: { method: 'test-authentication' },
    body: {
      code: 'acknowledged',
      actor_display: 'Dr. Rostova',
      actor_credential: 'MD',
      actor_role: 'ordering_provider',
    },
  });
  const proofPayload = signed({
    thread_id: threadId,
    ack_id: ackId,
    message_id: ackId,
    category: 2,
    actor_display: 'Dr. Rostova',
    actor_credential: 'MD',
    actor_role: 'ordering_provider',
    acknowledged_at: '2026-12-01T01:45:00Z',
    report_statement: lateStatement,
  });

  const realTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (cb, ms, ...args) => {
    if (ms === 2500 || ms === 10000) return 0;
    return realTimeout(cb, ms, ...args);
  });

  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/v1/jwks') return Response.json({ keys: [jwk] });
    if (path === `/v1/threads/${threadId}`) {
      return Response.json({ thread_id: threadId, category: 2, accession: 'SYN-ACC-D002', participants: [] });
    }
    if (path === `/v1/threads/${threadId}/messages`) {
      return Response.json({ messages: [{ envelope: ackEnvelope }] });
    }
    if (path === `/ext/openpacs/v1/threads/${threadId}/acknowledgment-identity/${ackId}`) {
      return Response.json(proofPayload);
    }
    return Response.json({}, { status: 404 });
  });

  const report = bindReport(viewer, STUDY_A);
  report.threadId = threadId;
  report.communication = 'Initial frozen communication line.';
  report.communicationEntries = ['Initial frozen communication line.'];
  report.signed = true;

  const ui = mount(Report, { viewer, thread: threadId, study: STUDY_A, accession: 'SYN-ACC-D002', visible: true, busy: false }, doc);
  try {
    await t.waitFor(() => {
      assert.ok(ui.paragraphs().includes(lateStatement));
    });
    // Frozen communication string must NOT absorb the post-sign receipt
    assert.equal(viewer.report.communication, 'Initial frozen communication line.');
    // The Communication section paragraphs list must NOT contain the late receipt; it lives only in the late-receipt Addendum candidate card with Zoop
    const commDiv = [...ui.container.descendants()].find((n) => n.tagName === 'DIV' && n.getAttribute('class') === 'communication-summary');
    assert.ok(commDiv, 'Expected late-receipt Addendum candidate block');
    assert.ok([...commDiv.descendants()].some((n) => n.tagName === 'BUTTON' && n.textContent === 'Zoop into Report'));
    const outsideCandidate = ui.paragraphs().filter((p) => p === lateStatement);
    assert.equal(outsideCandidate.length, 1);
  } finally {
    ui.unmount();
  }
});

test('Report.tsx: Export DICOM SR validates DICM bytes and delivers 1 .dcm Blob download; 0 downloads on bad responses', async (t) => {
  const { doc, downloads } = makeDom(t);
  const { viewer } = makeViewer([displaySet(1)]);
  const createdBlobs = [];
  const revokedUrls = [];
  const origCreate = URL.createObjectURL;
  const origRevoke = URL.revokeObjectURL;
  URL.createObjectURL = (blob) => {
    const id = 'blob:test-' + createdBlobs.length;
    createdBlobs.push({ id, blob });
    return id;
  };
  URL.revokeObjectURL = (url) => revokedUrls.push(url);
  t.after(() => {
    URL.createObjectURL = origCreate;
    URL.revokeObjectURL = origRevoke;
  });

  const realTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (cb, ms, ...args) => {
    if (ms === 2500 || ms === 10000) return 0;
    return realTimeout(cb, ms, ...args);
  });

  let exportPayload = {};
  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.endsWith('/export')) return Response.json(exportPayload);
    return Response.json({}, { status: 404 });
  });

  const ui = mount(Report, { viewer, thread: '', study: STUDY_A, accession: 'SYN-ACC-D002', visible: true, busy: false }, doc);
  try {
    const badPayloads = [
      {},
      { study_instance_uid: STUDY_A, accession: 'SYN-ACC-D002', preliminary: true, signed: false, dicom_sr: { media_type: 'application/dicom', base64: 'not-valid-base64!' } },
      { study_instance_uid: STUDY_A, accession: 'SYN-ACC-D002', preliminary: true, signed: false, dicom_sr: { media_type: 'application/dicom', base64: Buffer.alloc(140).toString('base64') } },
      { study_instance_uid: STUDY_A, accession: 'SYN-ACC-D002', preliminary: true, signed: true, dicom_sr: { media_type: 'application/dicom', base64: makePart10DicomB64() } },
      { study_instance_uid: STUDY_B, accession: 'SYN-ACC-D002', preliminary: true, signed: false, dicom_sr: { media_type: 'application/dicom', base64: makePart10DicomB64() } },
    ];
    for (const bad of badPayloads) {
      exportPayload = bad;
      await assert.rejects(() => ui.click('Export DICOM SR'), /DICOM SR export unavailable/);
    }
    assert.equal(downloads.length, 0);
    assert.equal(createdBlobs.length, 0);

    exportPayload = {
      study_instance_uid: STUDY_A,
      accession: 'SYN-ACC-D002',
      preliminary: true,
      signed: false,
      dicom_sr: { media_type: 'application/dicom', base64: makePart10DicomB64() },
    };
    await ui.click('Export DICOM SR');
    assert.equal(downloads.length, 1);
    assert.equal(downloads[0].download, 'preliminary-sr-SYN-ACC-D002.dcm');
    assert.equal(createdBlobs.length, 1);
    assert.equal(createdBlobs[0].blob.type, 'application/dicom');
    const bytes = new Uint8Array(await createdBlobs[0].blob.arrayBuffer());
    assert.equal(String.fromCharCode(...bytes.subarray(128, 132)), 'DICM');
    assert.deepEqual(revokedUrls, [createdBlobs[0].id]);
    assert.equal(reportState(viewer).exportStatus, 'Exported · preliminary-sr-SYN-ACC-D002.dcm');
  } finally {
    ui.unmount();
  }
});

test('viewerCommands.ts (H2-1/F21): 2-command + cine agent turn groups into 1 Undo restoring pre-turn view', async (t) => {
  makeDom(t);
  const ds1 = displaySet(1);
  const ds2 = displaySet(2);
  const { viewer, grid, getLive } = makeViewer([ds1, ds2]);

  const turnId = viewer.beginTurn();
  const r1 = await viewer.execute(envelope('selectSeries', { series_instance_uid: ds2.SeriesInstanceUID }));
  assert.equal(r1.ok, true);
  const r2 = await viewer.execute(envelope('setWindowPreset', { preset: 'lung' }));
  assert.equal(r2.ok, true);
  const r3 = await viewer.executeAnimated(
    {
      series_instance_uid: ds2.SeriesInstanceUID,
      frames: [
        { sop_instance_uid: ds2.instances[0].SOPInstanceUID, frame1: 1 },
        { sop_instance_uid: ds2.instances[2].SOPInstanceUID, frame1: 1 },
      ],
      fps: 60,
    },
    turnId,
  );
  assert.equal(r3.ok, true);
  assert.equal(viewer.getUndoStackDepth(), 1);
  assert.equal(grid.viewports.get(VIEWPORT_ID).displaySetInstanceUIDs[0], ds2.displaySetInstanceUID);

  const undo = await viewer.execute(envelope('openpacs.undo', { command_id: viewer.receipt.id }));
  assert.equal(undo.ok, true);
  assert.equal(viewer.getUndoStackDepth(), 0);
  assert.equal(grid.viewports.get(VIEWPORT_ID).displaySetInstanceUIDs[0], ds1.displaySetInstanceUID);
  assert.equal(getLive(VIEWPORT_ID).getCurrentImageIdIndex(), 0);
  assert.deepEqual(getLive(VIEWPORT_ID).getProperties().voiRange, INITIAL_VOI);
});

test('viewerCommands.ts (H2-3): cine setup failure with failing im.restore reports warning and preserves 1 Undo entry', async (t) => {
  makeDom(t);
  const ds1 = displaySet(1);
  const ds2 = displaySet(2);
  let switchCount = 0;
  const { viewer } = makeViewer([ds1, ds2], {
    failSetProperties: true,
    failRestoreDisplaySet: (panes) => {
      switchCount += 1;
      // Let the initial switch to ds2 succeed, then fail rollback to ds1
      return switchCount > 1 && panes[0]?.displaySetInstanceUIDs?.[0] === ds1.displaySetInstanceUID;
    },
  });

  const res = await viewer.executeAnimated({
    series_instance_uid: ds2.SeriesInstanceUID,
    frames: [{ sop_instance_uid: ds2.instances[2].SOPInstanceUID, frame1: 1 }],
    window_preset: 'lung',
    fps: 60,
  });
  assert.equal(res.ok, false);
  assert.match(res.error.message, /Previous layout could not be fully restored\./);
  assert.equal(viewer.getUndoStackDepth(), 1);
});

test('CockpitSidebar.tsx (F6): ?thread_id deep link validates against server and fails closed on mismatch', async (t) => {
  const { doc } = makeDom(t, 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&thread_id=foreign-thread-999');
  const { viewer } = makeViewer([displaySet(1)]);

  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.startsWith('/v1/threads?accession=')) {
      return Response.json({
        threads: [
          {
            thread_id: 'legit-thread-1',
            accession: 'SYN-ACC-D002',
            patient_ref: 'Patient/syn-patient-cased',
            updated_at: '2026-12-01T01:00:00Z',
          },
        ],
      });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    await t.waitFor(() => {
      assert.equal(viewer.threadId, '');
      assert.ok(ui.alerts().some((msg) => msg.includes('This case link does not match the open study')));
    });
  } finally {
    ui.unmount();
  }
});

test('CockpitSidebar.tsx (F3): trustedParents drops untrusted postMessage origin and accepts loopback stage origin', async (t) => {
  const { doc, win, parentWin } = makeDom(t, 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A);
  const { viewer } = makeViewer([displaySet(1)]);
  const turnPayloads = [];

  setTestGlobal(t, 'fetch', async (url, init = {}) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.startsWith('/v1/threads?accession=')) return Response.json({ threads: [] });
    if (path.startsWith('/r/v1/pacs-agent/turn')) {
      turnPayloads.push(JSON.parse(init.body));
      return Response.json({ reply_text: 'Ok.', cited_refs: [], commands: [], proposed_actions: [] });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    const input = [...ui.container.descendants()].find((n) => n.tagName === 'TEXTAREA' && n.getAttribute('id') === 'openpacs-input');
    assert.ok(input);

    // Untrusted origin MUST be ignored
    const evilEvent = Object.assign(new Event('message'), {
      origin: 'https://evil.example',
      source: parentWin,
      data: { type: 'hilum:scenario-variant', variant: '3A' },
    });
    flushSync(() => win.dispatchEvent(evilEvent));
    flushSync(() => Simulate.change(input, { target: { value: 'Check liver' } }));
    ui.click('Send');
    await t.waitFor(() => assert.equal(turnPayloads.length, 1));
    assert.equal(turnPayloads[0].scenario_variant, null);

    // Trusted loopback /stage origin MUST be accepted
    const trustedEvent = Object.assign(new Event('message'), {
      origin: 'http://localhost:3100',
      source: parentWin,
      data: { type: 'hilum:scenario-variant', variant: '3A' },
    });
    flushSync(() => win.dispatchEvent(trustedEvent));
    flushSync(() => Simulate.change(input, { target: { value: 'Check liver again' } }));
    ui.click('Send');
    await t.waitFor(() => assert.equal(turnPayloads.length, 2));
    assert.equal(turnPayloads[1].scenario_variant, '3A');
  } finally {
    ui.unmount();
  }
});

test('Finding.tsx + api.ts: Case D uses category 2, clinical-only B/C/D omit dob, and serializeMeasurements drops non-OID UIDs', () => {
  assert.equal(cases['SYN-ACC-D002'].category, 2);
  assert.equal(cases['SYN-ACC-B001'].dob, undefined);
  assert.equal(cases['SYN-ACC-C001'].dob, undefined);
  assert.equal(cases['SYN-ACC-D002'].dob, undefined);
  assert.equal(typeof cases['SYN-ACC-A001'].dob, 'string');

  const out = serializeMeasurements([
    {
      id: 'm-valid',
      label: 'Nodule',
      value: 14.2,
      unit: 'mm',
      origin: 'human',
      tracking_uid: '2.25.12345',
      referenced_sop_instance_uid: '1.2.840.10008.1',
      referenced_sop_class_uid: '1.2.840.10008.5.1.4.1.1.2',
      frame_number: 2,
    },
    {
      id: 'm-bad-uid',
      label: 'Bad UIDs',
      value: 8.5,
      unit: 'mm',
      origin: 'human',
      tracking_uid: 'not-a-uid',
      referenced_sop_instance_uid: '1.2.840.01',
      referenced_sop_class_uid: '1.2.840.10008.5.1.4.1.1.2',
      frame_number: 3,
    },
  ]);
  assert.equal(out.length, 2);
  assert.equal(out[0].tracking_uid, '2.25.12345');
  assert.equal(out[0].referenced_sop_instance_uid, '1.2.840.10008.1');
  assert.equal(out[0].frame_number, 2);
  assert.equal('tracking_uid' in out[1], false);
  assert.equal('referenced_sop_instance_uid' in out[1], false);
  assert.equal('referenced_sop_class_uid' in out[1], false);
  assert.equal('frame_number' in out[1], false);
});
