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
const { Composer, stripWakeWord } = await import('../src/Composer.tsx');
const { PartnerLauncher } = await import('../src/PartnerLauncher.tsx');
const { ReadingSessions } = await import('../src/readingSessions.ts');
const { Report, bindReport, reportState } = await import('../src/Report.tsx');
const { Finding, cases } = await import('../src/Finding.tsx');
const { Viewer, envelope } = await import('../src/viewerCommands.ts');
const { serializeMeasurements } = await import('../src/api.ts');
const { communicationDetail, verifiedCommunicationTimeline, verifiedReportSigned } = await import('../src/jcsVerify.ts');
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
  doc.createElementNS = (_ns, tag) => doc.createElement(tag);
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
    if (ms === 2500 || ms === 3000 || ms === 10000) return 0;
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
    if (ms === 2500 || ms === 3000 || ms === 10000) return 0;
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
    if (ms === 2500 || ms === 3000 || ms === 10000) return 0;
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
    if (ms === 2500 || ms === 3000 || ms === 10000) return 0;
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

test('B4-08b CockpitSidebar: chartQa forwards scenario_variant and guards late responses on variant change', async (t) => {
  const { doc, win, parentWin } = makeDom(t, 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&variant=3A');
  const { viewer } = makeViewer([displaySet(1, { Modality: 'US' })]);
  const qaPayloads = [];
  let resolveQa;
  let resolveTurn;

  setTestGlobal(t, 'fetch', async (url, init = {}) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.startsWith('/v1/threads?accession=')) return Response.json({ threads: [] });
    if (path === '/r/v1/chart-qa') {
      qaPayloads.push(JSON.parse(init.body));
      return new Promise((r) => { resolveQa = r; });
    }
    if (path.startsWith('/r/v1/pacs-agent/turn')) {
      return new Promise((r) => { resolveTurn = r; });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    // Question shortcut chip triggers chartQa and must include scenario_variant: '3A'.
    let chip;
    await t.waitFor(() => {
      chip = [...ui.container.descendants()].find((n) => n.tagName === 'BUTTON' && /\?\s*$/.test(n.textContent));
      assert.ok(chip, 'Expected at least one question shortcut chip');
    });
    flushSync(() => Simulate.click(chip));
    await t.waitFor(() => assert.equal(qaPayloads.length, 1));
    assert.equal(qaPayloads[0].scenario_variant, '3A');

    // Switch variant to 3B while chartQa is still in flight; late 3A response must NOT render.
    const switchTo3B = Object.assign(new Event('message'), {
      origin: 'http://localhost:3100',
      source: parentWin,
      data: { type: 'hilum:scenario-variant', variant: '3B' },
    });
    flushSync(() => win.dispatchEvent(switchTo3B));
    resolveQa(Response.json({ answer: 'STALE_3A_CHART_QA', cited_refs: [] }));
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(ui.paragraphs().some((p) => p.includes('STALE_3A_CHART_QA')), false);

    // Trigger agentTurn under 3B, switch back to 3A while in flight; late 3B reply must NOT render.
    const input = [...ui.container.descendants()].find((n) => n.tagName === 'TEXTAREA' && n.getAttribute('id') === 'openpacs-input');
    flushSync(() => Simulate.change(input, { target: { value: 'Check liver mass' } }));
    ui.click('Send');
    await t.waitFor(() => assert.ok(resolveTurn));
    const switchTo3A = Object.assign(new Event('message'), {
      origin: 'http://localhost:3100',
      source: parentWin,
      data: { type: 'hilum:scenario-variant', variant: '3A' },
    });
    flushSync(() => win.dispatchEvent(switchTo3A));
    resolveTurn(Response.json({ reply_text: 'STALE_3B_TURN', cited_refs: [], commands: [], proposed_actions: [] }));
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(ui.paragraphs().some((p) => p.includes('STALE_3B_TURN')), false);
  } finally {
    ui.unmount();
  }
});

test('B4-08b CockpitSidebar: ?thread_id waits for verified match before bindThread', async (t) => {
  const { doc } = makeDom(t, 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&thread_id=verified-tid-1');
  const { viewer } = makeViewer([displaySet(1)]);
  let resolveThreads;

  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.startsWith('/v1/threads?accession=')) {
      return new Promise((r) => { resolveThreads = r; });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    await t.waitFor(() => assert.ok(resolveThreads));
    // Must NOT optimistically bind requested thread_id before server verification finishes.
    assert.equal(viewer.threadId, '');
    resolveThreads(
      Response.json({
        threads: [
          {
            thread_id: 'verified-tid-1',
            accession: 'SYN-ACC-D002',
            patient_ref: 'Patient/syn-patient-cased',
            updated_at: '2026-12-01T01:00:00Z',
          },
        ],
      })
    );
    await t.waitFor(() => assert.equal(viewer.threadId, 'verified-tid-1'));
  } finally {
    ui.unmount();
  }
});

test('B4-08b Finding.tsx (F-01): late send() completion does not call onThread after study switch', async (t) => {
  const { doc, win } = makeDom(t);
  const dsA = displaySet(1, { StudyInstanceUID: STUDY_A, AccessionNumber: 'SYN-ACC-D002', PatientID: 'SYN-MRN-000004' });
  const dsB = displaySet(2, { StudyInstanceUID: STUDY_B, AccessionNumber: 'SYN-ACC-C001', PatientID: 'SYN-MRN-000003' });
  const { viewer, grid } = makeViewer([dsA, dsB]);
  let resolveAction;
  const boundThreads = [];

  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/v1/threads') return Response.json({ thread_id: 'tid-study-a' });
    if (path === '/v1/human/actions') return new Promise((r) => { resolveAction = r; });
    return Response.json({});
  });

  const ui = mount(
    Finding,
    {
      viewer,
      accession: 'SYN-ACC-D002',
      study: STUDY_A,
      patient: 'SYN-MRN-000004',
      busy: false,
      thread: '',
      onThread: (id) => boundThreads.push(id),
    },
    doc
  );
  try {
    const sendPromise = ui.click('Send');
    await t.waitFor(() => assert.ok(resolveAction));
    // Switch the active study in OHIF while POST /v1/human/actions is still in flight.
    win.location.search = '?StudyInstanceUIDs=' + STUDY_B;
    grid.viewports.get(VIEWPORT_ID).displaySetInstanceUIDs = [dsB.displaySetInstanceUID];
    ui.render({ study: STUDY_B, accession: 'SYN-ACC-C001', patient: 'SYN-MRN-000003' });
    resolveAction(Response.json({ message_id: 'msg-finding-a' }));
    await sendPromise;
    assert.deepEqual(boundThreads, []);
  } finally {
    ui.unmount();
  }
});

test('B4-08b jcsVerify.ts: requires LIP credential, post-safety_net ack ordering, and excludes agent kids from relay key selection', async (t) => {
  const { doc, win } = makeDom(t);
  void doc;
  // Unset static identityKeyId to exercise dynamic relay key selection from /v1/jwks + /v1/directory/agents.
  win.config = { openpacs: { demoRadiologist: 'demo-radiologist' } };

  const makeSigner = (kid) => {
    const { privateKey, publicKey } = generateKeyPairSync('ed25519');
    const jwk = { ...publicKey.export({ format: 'jwk' }), alg: 'EdDSA', kid };
    const canon = (v) =>
      v === null || typeof v !== 'object'
        ? JSON.stringify(v)
        : Array.isArray(v)
          ? '[' + v.map(canon).join(',') + ']'
          : '{' + Object.keys(v).sort().map((k) => JSON.stringify(k) + ':' + canon(v[k])).join(',') + '}';
    const b64u = (buf) => Buffer.from(buf).toString('base64url');
    const signObj = (obj) => {
      const hdr = b64u(canon({ alg: 'EdDSA', kid }));
      const payload = b64u(canon(obj));
      const sig = sign(null, Buffer.from(hdr + '.' + payload), privateKey).toString('base64url');
      return { ...obj, signature: { alg: 'EdDSA', kid, jws: hdr + '..' + sig } };
    };
    return { jwk, signObj };
  };

  const relay = makeSigner('ephemeral-relay-001');
  const agent = makeSigner('agent-kid-999');
  const threadId = randomUUID();
  const ackId = randomUUID();
  const safetyNetId = randomUUID();
  const authn = { issuer: 'hilum-relay', method: 'dev_jwt', auth_time: '2026-12-01T00:00:00Z', subject_sha256: 'a'.repeat(64) };

  const findingEnv = relay.signObj({
    thread_id: threadId, message_id: randomUUID(), sequence: 1, created_at: '2026-12-01T01:00:00Z',
    type: 'finding', sender: { actor_type: 'human', role: 'radiologist', participant_id: 'rad-1' }, authn,
    body: { category: 2, summary: 'Finding' },
  });
  // Pre-safety_net ack with valid MD credential, followed by safety_net, with NO post-safety_net ack.
  const preAckEnv = relay.signObj({
    thread_id: threadId, message_id: ackId, sequence: 2, created_at: '2026-12-01T01:02:00Z',
    type: 'status', sender: { actor_type: 'human', role: 'ordering_provider', participant_id: 'prov-1' }, authn,
    body: { code: 'acknowledged', actor_display: 'Dr. Rostova', actor_credential: 'MD' },
  });
  const safetyEnv = relay.signObj({
    thread_id: threadId, message_id: safetyNetId, sequence: 3, created_at: '2026-12-01T01:05:00Z',
    type: 'safety_net', sender: { actor_type: 'system', role: 'relay', participant_id: 'hilum-relay' }, authn,
    body: { escalated_to_category: 1 },
  });
  // Post-safety_net ack with NON-LIP credential ('RN') -- must NOT count as accountable acknowledgment.
  const rnAckEnv = relay.signObj({
    thread_id: threadId, message_id: randomUUID(), sequence: 4, created_at: '2026-12-01T01:06:00Z',
    type: 'status', sender: { actor_type: 'human', role: 'ordering_provider', participant_id: 'prov-1' }, authn,
    body: { code: 'acknowledged', actor_display: 'Nurse Example', actor_credential: 'RN' },
  });
  const reportSignedEnv = relay.signObj({
    thread_id: threadId, message_id: randomUUID(), sequence: 5, created_at: '2026-12-01T01:07:00Z',
    type: 'status', sender: { actor_type: 'human', role: 'radiologist', participant_id: 'rad-1' }, authn,
    body: { code: 'report_signed', note: 'Signed' },
  });

  // Deliberately put agent.jwk at index 0 of /v1/jwks so naive keys[0] would pick the agent key!
  let jwksKeys = [agent.jwk, relay.jwk];
  let messages = [findingEnv, preAckEnv, safetyEnv, rnAckEnv, reportSignedEnv];

  setTestGlobal(t, 'fetch', async (url) => {
    const path = String(url);
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/v1/jwks') return Response.json({ keys: jwksKeys });
    if (path === '/v1/directory/agents') return Response.json({ agents: [{ kid: agent.jwk.kid, role: 'radiologist' }] });
    if (path === `/v1/threads/${threadId}`) return Response.json({ thread_id: threadId, category: 1, open_gates: [] });
    if (path === `/v1/threads/${threadId}/messages`) {
      return Response.json({ messages: messages.map((envelope) => ({ envelope })) });
    }
    if (path.startsWith(`/ext/openpacs/v1/threads/${threadId}/acknowledgment-identity/`)) {
      const id = path.split('/').pop();
      const proof = relay.signObj({
        thread_id: threadId, ack_id: id, message_id: id, category: 1,
        actor_role: 'ordering_provider', actor_display: 'Dr. Rostova', actor_credential: 'MD',
        acknowledged_at: '2026-12-01T01:08:00Z',
      });
      return Response.json(proof);
    }
    return Response.json({});
  });

  // 1. Agent kid at JWKS[0] is excluded; ephemeral relay key verifies report_signed and timeline!
  assert.equal(await verifiedReportSigned(threadId), true);
  const tl = await verifiedCommunicationTimeline(threadId);
  // Pre-safety_net MD ack and post-safety_net RN ack must NOT satisfy acknowledgment!
  assert.match(tl.timeline, /acknowledgment pending/);
  assert.doesNotMatch(tl.timeline, /acknowledged by/);

  // 2. Valid post-safety_net MD ack DOES satisfy acknowledgment and verifies via ephemeral relay key.
  const validAckId = randomUUID();
  const validPostAck = relay.signObj({
    thread_id: threadId, message_id: validAckId, sequence: 6, created_at: '2026-12-01T01:08:00Z',
    type: 'status', sender: { actor_type: 'human', role: 'ordering_provider', participant_id: 'prov-1' }, authn,
    body: { code: 'acknowledged', actor_display: 'Dr. Rostova', actor_credential: 'MD', target_message_id: safetyNetId },
  });
  messages = [...messages, validPostAck];
  const tl2 = await verifiedCommunicationTimeline(threadId);
  assert.match(tl2.timeline, /acknowledged by Dr\. Rostova, MD \(ordering provider\)/);
  const detail = await communicationDetail(threadId);
  assert.equal(detail.ackId, validAckId);

  // 3. Ephemeral relay key at index 0 (no agent keys) still verifies cleanly.
  jwksKeys = [relay.jwk];
  assert.equal(await verifiedReportSigned(threadId), true);
});

test('B4-08b app-config.js: hilum:stage-resize verifies event.origin === hilumStageOrigin()', () => {
  const srcText = readFileSync(new URL('../../viewer/app-config.js', import.meta.url), 'utf8');
  assert.match(
    srcText,
    /event\.origin\s*===\s*hilumStageOrigin\(\)[\s\S]{0,120}hilum:stage-resize|hilum:stage-resize[\s\S]{0,120}event\.origin\s*===\s*hilumStageOrigin\(\)/
  );
});

test('Phase-4 A1 + 4.2 + 4.5 + 3A<->3B: Hilum Reading Partner, Composer at top of Assistant, Case B wording, and in-place threadId sync', async (t) => {
  assert.equal(
    cases['SYN-ACC-B001'].summary,
    'Acute bilateral central pulmonary embolism; RV risk stratification advised'
  );

  // Use ?embed=1&dev=1&thread_id=tid-3a-initial to verify deep-link binding, dev-mode shortcuts order, and 3A<->3B sync.
  const { doc, win } = makeDom(
    t,
    'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&embed=1&dev=1&thread_id=tid-3a-initial'
  );
  const parentWin = { postMessage() {} };
  Object.defineProperty(win, 'parent', { value: parentWin, configurable: true });
  Object.defineProperty(win, 'top', { value: parentWin, configurable: true });
  const { viewer } = makeViewer([displaySet(1)]);
  let turnCount = 0;

  setTestGlobal(t, 'fetch', async (url, opts) => {
    const path = String(url);
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path.startsWith('/v1/threads?accession=')) {
      return Response.json({
        threads: [
          {
            thread_id: 'tid-3a-initial',
            accession: 'SYN-ACC-D002',
            patient_ref: 'Patient/syn-patient-cased',
            updated_at: '2026-12-01T08:00:00Z',
          },
        ],
      });
    }
    if (path.startsWith('/r/v1/pacs-agent/turn') && opts?.method === 'POST') {
      turnCount += 1;
      const body =
        'event: result\ndata: ' +
        JSON.stringify({
          ok: true,
          reply_text: 'TURN_REPLY_' + turnCount,
          cited_refs: [],
          commands: [],
          proposed_actions: [],
          grounding_gate: 'UNLOCKED',
        }) +
        '\n\n';
      return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    await t.waitFor(() => assert.equal(viewer.threadId, 'tid-3a-initial'));

    // 1. Decision 4.5: Hilum Reading Partner in header pill (no legacy Powered by Hilum Protocol).
    const pill = [...ui.container.descendants()].find(
      (n) => n.getAttribute && n.getAttribute('class') === 'hilum-protocol-pill'
    );
    assert.ok(pill, 'Expected .hilum-protocol-pill');
    assert.equal(pill.textContent.trim(), 'Hilum Reading Partner');

    // 2. Part A1: Composer (#openpacs-input) precedes Viewer shortcuts (.chips) in #cockpit-page-0.
    const page0 = [...ui.container.descendants()].find(
      (n) => n.getAttribute && n.getAttribute('id') === 'cockpit-page-0'
    );
    assert.ok(page0, 'Expected #cockpit-page-0');
    const nodes = [...page0.descendants()];
    const composerIdx = nodes.findIndex((n) => n.getAttribute && n.getAttribute('id') === 'openpacs-input');
    const chipsIdx = nodes.findIndex((n) => n.getAttribute && n.getAttribute('class') === 'chips');
    assert.ok(composerIdx >= 0 && chipsIdx >= 0, 'Expected both #openpacs-input and .chips');
    assert.ok(composerIdx < chipsIdx, 'Composer must render above Viewer shortcuts (.chips)');

    // 3. Produce a turn under tid-3a-initial, then post hilum:scenario-variant with threadId tid-3b-clean.
    const input = nodes[composerIdx];
    flushSync(() => Simulate.change(input, { target: { value: 'Check liver observation' } }));
    ui.click('Send');
    await t.waitFor(() => assert.ok(ui.paragraphs().some((p) => p.includes('TURN_REPLY_1'))));

    const switchMsg = Object.assign(new Event('message'), {
      origin: 'http://localhost:3100',
      source: parentWin,
      data: { type: 'hilum:scenario-variant', variant: '3B', threadId: 'tid-3b-clean' },
    });
    flushSync(() => win.dispatchEvent(switchMsg));
    await t.waitFor(() => assert.equal(viewer.threadId, 'tid-3b-clean'));
    assert.equal(ui.paragraphs().some((p) => p.includes('TURN_REPLY_1')), false);

    // 4. Phase-5: unstarted 3A<->3B toggle (resetEpisode: true, threadId: '') clears threadId with zero writes.
    const resetMsg = Object.assign(new Event('message'), {
      origin: 'http://localhost:3100',
      source: parentWin,
      data: { type: 'hilum:scenario-variant', variant: '3A', threadId: '', resetEpisode: true },
    });
    flushSync(() => win.dispatchEvent(resetMsg));
    await t.waitFor(() => assert.equal(viewer.threadId, ''));
  } finally {
    ui.unmount();
  }
});

test('Phase-5 (1.1 + 1.6): embedded cockpit starts unbound with zero stale thread fetch and hides dev clutter unless ?dev=1', async (t) => {
  const { doc } = makeDom(t, 'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&embed=1&episode=ep-1');
  const { viewer } = makeViewer([displaySet(1)]);
  const threadCalls = [];

  setTestGlobal(t, 'fetch', async (url, opts = {}) => {
    const path = String(url);
    if (path.startsWith('/v1/threads') || path === '/v1/human/actions') {
      threadCalls.push({ method: opts.method ?? 'GET', path });
    }
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    await new Promise((r) => setTimeout(r, 30));
    assert.equal(viewer.threadId, '');
    assert.deepEqual(threadCalls, []);

    const descendants = [...ui.container.descendants()];
    assert.equal(
      descendants.find((n) => n.getAttribute?.('data-testid') === 'openpacs-session-switcher'),
      undefined,
      'Duplicate patient session switcher must be hidden when embedded'
    );
    assert.equal(
      descendants.find((n) => n.getAttribute?.('class') === 'chips'),
      undefined,
      'Viewer shortcuts (.chips) must be hidden when embedded'
    );
    assert.equal(ui.findButton('Play WAV command'), undefined);
    assert.equal(ui.findButton('Upload WAV'), undefined);
    assert.equal(ui.findButton('Chaos off'), undefined);
    const sendTab = descendants.find((n) => n.tagName === 'BUTTON' && n.textContent === 'Send finding');
    assert.ok(sendTab && sendTab.attributes.has('hidden'), 'Send finding tab must be hidden when embedded');
    const pill = descendants.find((n) => n.getAttribute?.('class') === 'hilum-protocol-pill');
    assert.equal(pill?.textContent.trim(), 'Hilum Reading Partner');
    assert.ok(descendants.find((n) => n.getAttribute?.('data-testid') === 'openpacs-more-menu'));
  } finally {
    ui.unmount();
  }
});

test('Phase-5 (1.3): propose_finding_dispatch opens single episode-bound confirmation popup, respects strict notify_patient, and supports overflow fallback', async (t) => {
  const { doc, win } = makeDom(
    t,
    'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&embed=1&stage_origin=http%3A%2F%2Flocalhost%3A3100'
  );
  const postedToParent = [];
  const parentWin = { postMessage: (msg, target) => postedToParent.push({ msg, target }) };
  Object.defineProperty(win, 'parent', { value: parentWin, configurable: true });
  Object.defineProperty(win, 'top', { value: parentWin, configurable: true });
  const { viewer } = makeViewer([
    displaySet(1, {
      StudyInstanceUID: STUDY_A,
      AccessionNumber: 'SYN-ACC-A001',
      PatientID: 'SYN-MRN-000001',
      Modality: 'US',
    }),
  ]);

  const createdThreads = [];
  const postedActions = [];
  const enrollments = [];
  let turnSeq = 0;

  setTestGlobal(t, 'fetch', async (url, opts = {}) => {
    const path = String(url);
    const method = (opts.method ?? 'GET').toUpperCase();
    if (path === '/v1/demo/mode') return Response.json({ mode: 'live' });
    if (path === '/v1/demo/chaos') return Response.json({ llm_chaos_offline: false });
    if (path === '/r/v1/models') return Response.json({ models: [] });
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/openpacs-env.json') return Response.json({ publicPatientBaseUrl: 'http://localhost:3200' });
    if (path === '/v1/threads' && method === 'POST') {
      const body = JSON.parse(opts.body);
      createdThreads.push(body);
      return Response.json({ thread_id: body.thread_id }, { status: 201 });
    }
    if (path === '/v1/human/actions' && method === 'POST') {
      const body = JSON.parse(opts.body);
      postedActions.push(body);
      return Response.json({ message_id: randomUUID() }, { status: 202 });
    }
    if (path === '/v1/enrollments' && method === 'POST') {
      const body = JSON.parse(opts.body);
      enrollments.push(body);
      return Response.json({ token: 'tok-' + enrollments.length, url: '/l/tok-' + enrollments.length });
    }
    if (path.startsWith('/r/v1/pacs-agent/turn') && method === 'POST') {
      turnSeq += 1;
      const body =
        'event: result\ndata: ' +
        JSON.stringify({
          ok: true,
          reply_text: 'Prepared finding notification for your confirmation.',
          cited_refs: ['ImagingStudy/syn-img-a001'],
          commands: [],
          proposed_actions: [
            {
              id: 'disp-' + turnSeq,
              kind: 'dispatch_finding',
              label: 'Review & notify',
              text: 'Acute right popliteal vein DVT',
              category: 2,
              notify_provider: true,
              notify_patient: false,
              study_instance_uid: STUDY_A,
              accession: 'SYN-ACC-A001',
              source_refs: ['ImagingStudy/syn-img-a001'],
              human_confirmation_required: true,
            },
          ],
          grounding_gate: 'UNLOCKED',
        }) +
        '\n\n';
      return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(CockpitSidebar, { viewer }, doc);
  try {
    const input = [...ui.container.descendants()].find((n) => n.getAttribute?.('id') === 'openpacs-input');
    const findTestId = (id) => [...ui.container.descendants()].find((n) => n.getAttribute?.('data-testid') === id);
    // Allow initial mount useEffect to hydrate study/accession identity from viewer displaySets.
    await new Promise((r) => setTimeout(r, 15));

    // 1. Agent proposes provider-only dispatch -> Cancel closes card with zero writes.
    flushSync(() => Simulate.change(input, { target: { value: 'patient has a DVT, notify the provider' } }));
    ui.click('Send');
    await t.waitFor(() => assert.ok(findTestId('finding-dispatch-confirm')));
    const card1 = findTestId('finding-dispatch-confirm');
    const ddText1 = [...card1.descendants()].filter((n) => n.tagName === 'DD').map((n) => n.textContent);
    assert.ok(ddText1.some((text) => text.includes('Maribel Reyes · SYN-ACC-A001')));
    assert.ok(ddText1.includes('Ordering Provider'));
    assert.equal(ddText1.includes('Ordering Provider + Patient Check-In'), false);
    flushSync(() => Simulate.click(findTestId('cancel-finding-dispatch')));
    assert.equal(findTestId('finding-dispatch-confirm'), undefined);
    assert.equal(createdThreads.length, 0);
    assert.equal(postedActions.length, 0);

    // 2. Propose again and Confirm & Notify -> clinical-only thread (NO patient enrollment!) + hilum:episode-started.
    flushSync(() => Simulate.change(input, { target: { value: 'patient has a DVT, notify the provider' } }));
    ui.click('Send');
    await t.waitFor(() => assert.ok(findTestId('finding-dispatch-confirm')));
    flushSync(() => Simulate.click(findTestId('confirm-finding-dispatch')));
    await t.waitFor(() => assert.equal(postedActions.length, 1));
    assert.equal(createdThreads.length, 1);
    assert.equal(
      createdThreads[0].participants.some((p) => p.role === 'patient'),
      false,
      'notify_patient=false must never silently enroll a patient'
    );
    assert.equal(enrollments.length, 0);
    assert.match(postedActions[0].idempotency_key, /^pacs-finding:[0-9a-f]{64}$/);
    assert.equal(viewer.threadId, createdThreads[0].thread_id);
    assert.deepEqual(postedToParent.at(-1), {
      msg: {
        type: 'hilum:episode-started',
        caseId: 'a',
        threadId: createdThreads[0].thread_id,
        studyUid: STUDY_A,
        accession: 'SYN-ACC-A001',
        patientEnrolled: false,
      },
      target: 'http://localhost:3100',
    });

    // 3. Reset episode -> discreet overflow menu (...) -> Send finding defaults Case A to provider + patient check-in.
    flushSync(() =>
      win.dispatchEvent(
        Object.assign(new Event('message'), {
          origin: 'http://localhost:3100',
          source: parentWin,
          data: { type: 'hilum:scenario-variant', variant: null, threadId: '', resetEpisode: true },
        })
      )
    );
    await t.waitFor(() => assert.equal(viewer.threadId, ''));
    flushSync(() => Simulate.click(findTestId('openpacs-more-menu')));
    flushSync(() => Simulate.click(findTestId('openpacs-send-finding-fallback')));
    await t.waitFor(() => assert.ok(findTestId('finding-dispatch-confirm')));
    const card2 = findTestId('finding-dispatch-confirm');
    const ddText2 = [...card2.descendants()].filter((n) => n.tagName === 'DD').map((n) => n.textContent);
    assert.ok(ddText2.includes('Ordering Provider + Patient Check-In'));
    flushSync(() => Simulate.click(findTestId('confirm-finding-dispatch')));
    await t.waitFor(() => assert.equal(enrollments.length, 1));
    assert.equal(createdThreads.length, 2);
    assert.equal(postedActions.length, 2);
    assert.notEqual(
      postedActions[1].idempotency_key,
      postedActions[0].idempotency_key,
      'New episode + audience must derive a distinct idempotency key'
    );
    assert.ok(
      createdThreads[1].participants.some((p) => p.role === 'patient' && p.participant_id.startsWith('patient-maribel-'))
    );
    assert.equal(enrollments[0].dob, '1958-03-14');
    assert.equal(postedToParent.at(-1).msg.patientEnrolled, true);
  } finally {
    ui.unmount();
  }
});

test('Phase-5 (1.1): Case C unstarted Sign report atomically opens Cat 3 thread, preserves signKey across retry, and emits hilum:episode-started', async (t) => {
  const { doc, win } = makeDom(
    t,
    'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&embed=1&stage_origin=http%3A%2F%2Flocalhost%3A3100'
  );
  const postedToParent = [];
  const parentWin = { postMessage: (msg, target) => postedToParent.push({ msg, target }) };
  Object.defineProperty(win, 'parent', { value: parentWin, configurable: true });
  Object.defineProperty(win, 'top', { value: parentWin, configurable: true });
  const { viewer } = makeViewer([
    displaySet(1, {
      StudyInstanceUID: STUDY_A,
      AccessionNumber: 'SYN-ACC-C001',
      PatientID: 'SYN-MRN-000003',
      Modality: 'CT',
    }),
  ]);
  const realTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (cb, ms, ...args) => {
    if (ms === 2500 || ms === 3000 || ms === 10000) return 0;
    return realTimeout(cb, ms, ...args);
  });

  const threadsCreated = [];
  const findingPosts = [];
  const signPosts = [];
  const boundThreads = [];
  let failFirstSign = true;

  setTestGlobal(t, 'fetch', async (url, opts = {}) => {
    const path = String(url);
    const method = (opts.method ?? 'GET').toUpperCase();
    if (path === '/v1/dev/login') return Response.json({ token: 'demo-rad-token' });
    if (path === '/v1/threads' && method === 'POST') {
      const body = JSON.parse(opts.body);
      threadsCreated.push(body);
      return Response.json({ thread_id: body.thread_id }, { status: 201 });
    }
    if (path === '/v1/human/actions' && method === 'POST') {
      const body = JSON.parse(opts.body);
      if (body.type === 'finding') {
        findingPosts.push(body);
        return Response.json({ message_id: randomUUID() }, { status: 202 });
      }
      if (body.type === 'status' && body.body?.code === 'report_signed') {
        signPosts.push(body);
        if (failFirstSign) {
          failFirstSign = false;
          return Response.json({ detail: 'Transient upstream error' }, { status: 503 });
        }
        return Response.json({ message_id: randomUUID() }, { status: 202 });
      }
    }
    if (path.endsWith('/forgotten-doc-check')) {
      return Response.json({ ok: true, needed: false });
    }
    return Response.json({ messages: [], keys: [] });
  });

  const ui = mount(
    Report,
    {
      viewer,
      thread: '',
      study: STUDY_A,
      accession: 'SYN-ACC-C001',
      patient: 'SYN-MRN-000003',
      visible: true,
      busy: false,
      onThread: (id) => {
        boundThreads.push(id);
        ui.render({ thread: id });
      },
    },
    doc
  );
  try {
    // Sign report is enabled on unstarted Case C, and Hold in draft still blocks it.
    assert.equal(ui.button('Sign report').attributes.has('disabled'), false);
    ui.click('Hold in draft');
    assert.equal(ui.button('Sign report').attributes.has('disabled'), true);
    ui.click('Hold in draft');
    assert.equal(ui.button('Sign report').attributes.has('disabled'), false);

    // First click opens Cat 3 clinical-only thread + finding, then fails on transient 503 report_signed.
    await assert.rejects(() => ui.click('Sign report'));
    assert.equal(threadsCreated.length, 1);
    assert.equal(threadsCreated[0].category, 3);
    assert.equal(threadsCreated[0].participants.some((p) => p.role === 'patient'), false);
    assert.equal(findingPosts.length, 1);
    assert.equal(signPosts.length, 1);
    assert.equal(reportState(viewer).signed, false);
    assert.equal(boundThreads.length, 1);

    // Retry reuses the exact same thread and exact same signKey idempotency key without recreating thread/finding.
    await ui.click('Sign report');
    assert.equal(threadsCreated.length, 1);
    assert.equal(findingPosts.length, 1);
    assert.equal(signPosts.length, 2);
    assert.equal(signPosts[1].idempotency_key, signPosts[0].idempotency_key);
    assert.equal(reportState(viewer).signed, true);
    assert.deepEqual(postedToParent, [
      {
        msg: {
          type: 'hilum:episode-started',
          caseId: 'c',
          threadId: threadsCreated[0].thread_id,
          studyUid: STUDY_A,
          accession: 'SYN-ACC-C001',
          patientEnrolled: false,
        },
        target: 'http://localhost:3100',
      },
    ]);
  } finally {
    ui.unmount();
  }
});

test('Phase-5 (1.3): Composer click-to-toggle mic cancels cleanly, sends on second click, and strips optional Agent wake word', async (t) => {
  assert.equal(stripWakeWord('Agent, acute right popliteal DVT'), 'acute right popliteal DVT');
  assert.equal(stripWakeWord('agent: lung window'), 'lung window');
  assert.equal(stripWakeWord('show liver window'), 'show liver window');

  const { doc } = makeDom(t);
  const stoppedTracks = [];
  let recorderInstance;
  class FakeMediaRecorder {
    static isTypeSupported = (m) => m === 'audio/webm;codecs=opus';
    state = 'inactive';
    constructor() {
      recorderInstance = this;
    }
    start() {
      this.state = 'recording';
    }
    stop() {
      this.state = 'inactive';
      this.ondataavailable?.({ data: new Blob(['abc'], { type: 'audio/webm;codecs=opus' }) });
      this.onstop?.();
    }
  }
  setTestGlobal(t, 'MediaRecorder', FakeMediaRecorder);
  setTestGlobal(t, 'navigator', {
    mediaDevices: {
      getUserMedia: async () => ({
        getTracks: () => [{ stop: () => stoppedTracks.push(true) }],
      }),
    },
  });

  const asrCalls = [];
  setTestGlobal(t, 'fetch', async (url) => {
    asrCalls.push(String(url));
    return Response.json({ text: 'Agent, acute right popliteal DVT, notify the provider' });
  });

  const submitted = [];
  const ui = mount(
    Composer,
    {
      submit: async (text, origin) => {
        submitted.push({ text, origin });
        return true;
      },
      busy: false,
      onError: (e) => assert.fail('Unexpected voice error: ' + String(e)),
      onHint: () => {},
      modality: 'US',
      visible: true,
      devTools: false,
    },
    doc
  );
  try {
    assert.equal(ui.findButton('Play WAV command'), undefined);
    assert.equal(ui.findButton('Upload WAV'), undefined);

    // 1. Click Talk -> Stop via Cancel discards without ASR or submit.
    ui.click('Talk');
    await t.waitFor(() => ui.button('Stop & send'));
    assert.equal(ui.button('Stop & send').getAttribute('aria-pressed'), 'true');
    assert.ok(recorderInstance && recorderInstance.state === 'recording');
    ui.click('Cancel');
    await t.waitFor(() => ui.button('Talk'));
    assert.equal(asrCalls.length, 0);
    assert.equal(submitted.length, 0);

    // 2. Click Talk -> Click Stop & send transcribes, strips "Agent,", and submits with origin 'asr'.
    ui.click('Talk');
    await t.waitFor(() => ui.button('Stop & send'));
    ui.click('Stop & send');
    await t.waitFor(() => assert.equal(submitted.length, 1));
    assert.equal(asrCalls.length, 1);
    assert.deepEqual(submitted[0], {
      text: 'acute right popliteal DVT, notify the provider',
      origin: 'asr',
    });
    assert.ok(stoppedTracks.length >= 2);
  } finally {
    ui.unmount();
  }
});

test('Phase-5 (2.1): PartnerLauncher renders compact Hilum SVG icon + numeric badge and posts hilum:toggle-wire when embedded', async (t) => {
  const { doc, win } = makeDom(
    t,
    'http://localhost:3000/openpacs?StudyInstanceUIDs=' + STUDY_A + '&embed=1&stage_origin=http%3A%2F%2Flocalhost%3A3100'
  );
  const sent = [];
  const parentWin = { postMessage: (msg, target) => sent.push({ msg, target }) };
  Object.defineProperty(win, 'parent', { value: parentWin, configurable: true });
  Object.defineProperty(win, 'top', { value: parentWin, configurable: true });
  setTestGlobal(t, 'requestAnimationFrame', () => 1);
  setTestGlobal(t, 'cancelAnimationFrame', () => {});
  setTestGlobal(t, 'fetch', async () => Response.json({ threads: [] }));

  const sessions = new ReadingSessions();
  const thread = {
    accession: 'SYN-ACC-A001',
    patient_ref: 'Patient/syn-patient-casea',
    thread_id: 'tid-active-1',
    updated_at: '2026-12-01T10:00:00Z',
    state: 'DELIVERED',
    category: 2,
    open_gates: [],
  };
  sessions.setActiveThread('tid-active-1');
  sessions.update([thread]);
  sessions.update([{ ...thread, updated_at: '2026-12-01T10:01:00Z' }]);

  const ui = mount(PartnerLauncher, { sessions }, doc);
  try {
    const launcher = [...ui.container.descendants()].find(
      (n) => n.getAttribute?.('data-testid') === 'openpacs-partner-launcher'
    );
    assert.ok(launcher);
    assert.equal(launcher.getAttribute('aria-label'), 'Hilum Reading Partner');
    assert.equal(launcher.textContent.includes('Reading Partner'), false, 'Compact icon must omit visible text');
    assert.match(launcher.getAttribute('class') ?? '', /\bhas-unread\b/);
    const badge = [...launcher.descendants()].find((n) => n.getAttribute?.('class') === 'launcher-badge');
    assert.equal(badge?.textContent, '1');

    flushSync(() => Simulate.click(launcher));
    assert.deepEqual(sent, [{ msg: { type: 'hilum:toggle-wire' }, target: 'http://localhost:3100' }]);
    assert.equal(sessions.snapshot().reduce((n, s) => n + s.unread, 0), 0);
  } finally {
    ui.unmount();
  }
});

test('Phase-5 (2.2): Report.tsx Full Report inline sheet renders literal uppercase sections + highlighted COMMUNICATION/ADDENDUM without blocking Zoop', async (t) => {
  const { doc } = makeDom(t);
  const { viewer } = makeViewer([
    displaySet(1, {
      StudyInstanceUID: STUDY_A,
      StudyDescription: 'CT Abdomen Pelvis',
      SeriesDescription: 'Axial Portal Venous',
      AccessionNumber: 'SYN-ACC-C001',
      PatientID: 'SYN-MRN-000003',
      Modality: 'CT',
    }),
  ]);
  const realTimeout = globalThis.setTimeout;
  t.mock.method(globalThis, 'setTimeout', (cb, ms, ...args) => {
    if (ms === 2500 || ms === 3000 || ms === 10000) return 0;
    return realTimeout(cb, ms, ...args);
  });
  setTestGlobal(t, 'fetch', async () => Response.json({ messages: [], keys: [] }));

  const report = bindReport(viewer, STUDY_A);
  report.findings = '2.4 cm indeterminate right adrenal nodule.';
  report.impression = 'Indeterminate right adrenal nodule; follow-up recommended.';
  report.communicationEntries = ['Category 3 finding communicated to Dr. Elena Rostova, MD.'];
  report.communication = report.communicationEntries[0];

  const ui = mount(
    Report,
    { viewer, thread: '', study: STUDY_A, accession: 'SYN-ACC-C001', patient: 'SYN-MRN-000003', visible: true, busy: false },
    doc
  );
  try {
    const toggle = [...ui.container.descendants()].find(
      (n) => n.getAttribute?.('data-testid') === 'openpacs-full-report-btn'
    );
    assert.ok(toggle);
    assert.equal(toggle.textContent, 'Full Report');
    flushSync(() => Simulate.click(toggle));

    const sheet = [...ui.container.descendants()].find((n) => n.getAttribute?.('id') === 'openpacs-full-report');
    assert.ok(sheet, 'Expected inline #openpacs-full-report sheet');
    const headings = [...sheet.descendants()].filter((n) => n.tagName === 'H4').map((n) => n.textContent);
    assert.deepEqual(headings, ['EXAM', 'INDICATION', 'TECHNIQUE', 'COMPARISON', 'FINDINGS', 'IMPRESSION', 'COMMUNICATION']);
    const commBlock = [...sheet.descendants()].find((n) =>
      (n.getAttribute?.('class') ?? '').includes('report-sheet-communication')
    );
    assert.ok(commBlock && commBlock.getAttribute('class').includes('is-documented'));
    assert.ok(ui.button('Sign report'), 'Report tab controls remain unobstructed alongside inline Full Report sheet');
  } finally {
    ui.unmount();
  }
});
