const assert = require('node:assert/strict');
const { studies } = require('../../data/seed/manifest.json');

const PACS = 'iframe[title="OpenPACS Viewer"]';
const CLINICIAN = 'iframe[title="Clinician Mobile EHR"]';
const PATIENT = 'iframe[title="Patient Care Portal"]';
const accessions = { a: 'SYN-ACC-A001', b: 'SYN-ACC-B001', c: 'SYN-ACC-C001', d: 'SYN-ACC-D002' };
const watched = new WeakMap();

function writePath(request) {
  const path = new URL(request.url()).pathname;
  return request.method() === 'POST' && ['/v1/threads', '/v1/human/actions'].includes(path) ? path : null;
}

async function unstartedFrame(page, selector, value) {
  const element = page.locator(selector + '[src*="unstarted=' + value + '"]');
  await element.waitFor();
  const handle = await element.elementHandle();
  if (!handle) throw new Error('Missing iframe for ' + selector);
  try {
    const deadline = Date.now() + 20_000;
    let frame = null;
    while (Date.now() < deadline) {
      const src = await element.getAttribute('src');
      const expected = src ? new URL(src, page.url()) : null;
      const content = await handle.contentFrame();
      const current = content?.url() ?? '';
      if (
        expected &&
        expected.searchParams.get('unstarted') === value &&
        !expected.searchParams.has('thread_id') &&
        current === expected.href
      ) {
        frame = content;
        break;
      }
      await page.waitForTimeout(50);
    }
    if (!frame) {
      const src = await element.getAttribute('src');
      throw new Error(`Iframe ${selector} did not navigate to unstarted=${value} (src=${src})`);
    }
    const href = new URL(frame.url());
    assert.equal(href.searchParams.get('unstarted'), value);
    assert.equal(href.searchParams.has('thread_id'), false);
    return element.contentFrame();
  } finally {
    await handle.dispose();
  }
}

// Start listening before navigation. Keep observing across iframe hydration, case changes,
// and the confirmation popup until the operator actually starts the episode.
async function unstarted(page, id, transition, status = `Case ${id.toUpperCase()} ready`, expectClosed = true) {
  if (!watched.has(page)) {
    const writes = [];
    const listen = request => { if (writePath(request)) writes.push(request); };
    page.on('request', listen);
    watched.set(page, { writes, listen });
  }
  await transition();
  if (status) await page.locator('.stage-status').filter({ hasText: status }).waitFor({ state: 'attached' });
  const study = studies.find(s => s.accession_number === accessions[id]).study_instance_uid;
  const frame = page.frameLocator(PACS);
  await frame.locator('html[data-openpacs-study-ready="' + study + '"]').waitFor({ state: 'attached' });
  const launcher = frame.getByTestId('openpacs-partner-launcher');
  await launcher.waitFor({ state: 'visible' });
  const sidebar = frame.getByTestId('openpacs-sidebar');
  if (expectClosed) {
    assert.equal(await launcher.getAttribute('aria-expanded'), 'false');
    assert.equal(await sidebar.isVisible(), false);
  }
  assert.equal(new URL(await page.locator(PACS).getAttribute('src'), page.url()).searchParams.has('thread_id'), false);
  const phone = await unstartedFrame(page, CLINICIAN, id);
  await phone.locator('main').waitFor();
  assert.equal(await phone.getByRole('button', { name: 'Acknowledge Receipt' }).isVisible(), false);
  if (id === 'a') {
    const patient = await unstartedFrame(page, PATIENT, '1');
    await patient.getByRole('heading', { name: /Hi, Maribel/ }).waitFor();
    assert.equal(await patient.getByRole('button', { name: 'Start Urgent Symptom Check' }).isVisible(), false);
  } else {
    await page.getByTestId('stage-patient-idle').waitFor();
    assert.equal(await page.locator(PATIENT).count(), 0);
  }
  const wire = page.locator('section.stage-wire');
  assert.equal(await wire.locator('[data-lane], .wire-breakthrough').count(), 0);
  assert.deepEqual(watched.get(page).writes.map(writePath), [], 'Unstarted Case ' + id + ' wrote to the relay');
  return { study, frame, sidebar, wire };
}

async function openStage(page, url) {
  const id = new URL(url).searchParams.get('case') || 'a';
  return unstarted(page, id, () => page.goto(url));
}

function reloadCase(page, id) {
  return unstarted(page, id, () => page.reload({ waitUntil: 'domcontentloaded' }));
}

async function resetCase(page, id) {
  const clinician = page.locator(CLINICIAN);
  const previous = await clinician.getAttribute('src');
  return unstarted(page, id, async () => {
    await page.getByRole('button', { name: 'Reset', exact: true }).click();
    await page.waitForFunction(([selector, before]) => {
      const src = document.querySelector(selector)?.getAttribute('src');
      return src && src !== before;
    }, [CLINICIAN, previous]);
  });
}

async function chooseCase(page, id, click = target => target.click()) {
  const name = new RegExp('^Case ' + id.toUpperCase() + '\\b');
  return unstarted(page, id, () => click(page.getByRole('button', { name })));
}

async function chooseVariant(page, variant) {
  const name = variant === '3A' ? '3A: Known Outside Cancer' : '3B: First-Time Cancer';
  const view = await unstarted(page, 'd', async () => {
    const [response] = await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === '/r/v1/demo/scenario-variant' && r.request().method() === 'POST'),
      page.getByRole('button', { name, exact: true }).click(),
    ]);
    assert.equal(response.status(), 200);
    const body = response.request().postDataJSON();
    assert.equal(body.thread_id == null, true);
    assert.equal(body.scenario_variant ?? body.variant, variant);
    assert.equal(body.accession, accessions.d);
    await page.getByRole('button', { name, exact: true, pressed: true }).waitFor();
  }, null, false);
  return { ...view, variant };
}

function assertNoEpisodeWrites(page) {
  assert.deepEqual(watched.get(page).writes.map(writePath), [], 'Episode wrote before human confirmation');
}

async function openPartnerSidebar(frame, id) {
  const launcher = frame.getByTestId('openpacs-partner-launcher');
  const sidebar = frame.getByTestId('openpacs-sidebar');
  await launcher.waitFor({ state: 'visible' });
  if (!(await sidebar.isVisible())) {
    assert.equal(await launcher.getAttribute('aria-expanded'), 'false');
    await launcher.click();
  }
  await sidebar.waitFor({ state: 'visible' });
  await frame.locator('[data-testid="openpacs-sidebar"][data-accession="' + accessions[id] + '"]').waitFor();
  return sidebar;
}

async function startEpisode(page, id, view, click = target => target.click()) {
  const { sidebar, wire } = view;
  await openPartnerSidebar(view.frame, id);
  let trigger;
  if (id === 'c') {
    await sidebar.getByRole('tab', { name: 'Report', exact: true }).click();
    trigger = sidebar.getByRole('button', { name: 'Sign report', exact: true });
  } else {
    await view.frame.getByTestId('openpacs-more-menu').click();
    await view.frame.getByTestId('openpacs-send-finding-fallback').click();
    const confirm = view.frame.getByTestId('finding-dispatch-confirm');
    await confirm.waitFor();
    await confirm.getByRole('heading', { name: 'Confirm Finding Notification', exact: true }).waitFor();
    assert.doesNotMatch(await confirm.innerText(), /SYN-ACC-|Include Patient Check-In/i);
    assert.equal(await confirm.getByRole('checkbox').count(), 0);
    assert.equal(await confirm.getByText('Patient Check-In: Included automatically', { exact: true }).count(), 0);
    trigger = confirm.getByTestId('confirm-finding-dispatch');
  }
  await trigger.waitFor();
  const { writes, listen } = watched.get(page);
  assertNoEpisodeWrites(page);
  const threadResponse = r => writePath(r.request()) === '/v1/threads';
  const action = (r, type, code) => writePath(r.request()) === '/v1/human/actions' &&
    r.request().postDataJSON().type === type && (!code || r.request().postDataJSON().body.code === code);
  const docChecks = [];
  const feeds = new Set();
  const variants = new Map();
  const observe = response => {
    const path = new URL(response.url()).pathname;
    if (id === 'c' && path.endsWith('/forgotten-doc-check')) docChecks.push(response);
    if (response.frame() !== page.mainFrame() || response.status() !== 200) return;
    if (response.request().method() === 'GET') feeds.add(path);
    else if (path.endsWith('/demo/scenario-variant')) variants.set(path, response.request().postDataJSON());
  };
  page.on('response', observe);
  try {
    const [thread, finding, signed] = await Promise.all([
      page.waitForResponse(threadResponse),
      page.waitForResponse(r => action(r, 'finding')),
      id === 'c' ? page.waitForResponse(r => action(r, 'status', 'report_signed')) : null,
      (async () => {
        await click(trigger);
        if (id !== 'c') return;
        const anyway = sidebar.getByRole('button', { name: 'Sign anyway', exact: true });
        const heading = sidebar.getByRole('heading', { name: 'Signed report' });
        await anyway.or(heading).first().waitFor();
        if (await anyway.isVisible()) await anyway.click();
        await heading.waitFor();
      })(),
    ]);
    assert.equal(thread.status(), 201);
    assert.equal(thread.request().postDataJSON().accession, accessions[id]);
    const { thread_id: tid } = await thread.json();
    assert.ok(tid);
    for (const res of signed ? [finding, signed] : [finding]) {
      assert.equal(res.status(), 202);
      assert.equal(res.request().postDataJSON().thread_id, tid);
    }
    if (signed) {
      assert.equal(thread.request().postDataJSON().category, 3);
      for (const check of docChecks) {
        assert.equal(new URL(check.url()).pathname, '/r/v1/threads/' + tid + '/forgotten-doc-check');
        assert.equal(check.status(), 200);
        assert.deepEqual(check.request().postDataJSON(), { communication_documented: false });
      }
    }
    if (id === 'b') assert.match(finding.request().postDataJSON().body.summary, /Acute bilateral central pulmonary embolism/i);
    await page.locator(CLINICIAN + '[src*="thread_id=' + tid + '"]').waitFor();
    if (id === 'a') await page.locator(PATIENT + '[src*="thread_id=' + tid + '"]').waitFor();
    else await page.getByTestId('stage-patient-idle').waitFor();
    await wire.locator('.wire-interject').waitFor({ state: 'attached' });
    // The main Stage frame fetches this exact feed. The clinician iframe also polls it.
    const path = '/v1/threads/' + tid + '/messages';
    if (!feeds.has(path)) await page.waitForResponse(r => r.frame() === page.mainFrame() &&
      r.request().method() === 'GET' && new URL(r.url()).pathname === path && r.status() === 200);
    if (view.variant) {
      for (const prefix of ['r', 'pr']) {
        const endpoint = '/' + prefix + '/v1/demo/scenario-variant';
        let body = variants.get(endpoint);
        if (!body) {
          const res = await page.waitForResponse(r => r.frame() === page.mainFrame() &&
            new URL(r.url()).pathname === endpoint && r.status() === 200);
          body = variants.get(endpoint) ?? res.request().postDataJSON();
        }
        assert.equal(body.thread_id, tid);
        assert.equal(body.scenario_variant ?? body.variant, view.variant);
      }
    }
    assert.deepEqual(writes.map(writePath), ['/v1/threads', '/v1/human/actions', ...(signed ? ['/v1/human/actions'] : [])]);
    return { ...view, tid };
  } finally {
    page.off('response', observe);
    page.off('request', listen);
    watched.delete(page);
  }
}

module.exports = { openStage, reloadCase, resetCase, chooseCase, chooseVariant, openPartnerSidebar, startEpisode, assertNoEpisodeWrites };
