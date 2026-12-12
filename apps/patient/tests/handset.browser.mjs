// Run with the Playwright Chromium binary installed. All requests are fulfilled in-process.
import assert from "node:assert/strict";
import test from "node:test";
import { chromium } from "playwright-core";
import { EMS_SUMMARY_CARD, PE_SYMPTOM_CHECK, SN_EMERGENCY_NOW } from "../../shared/clinical-strings.ts";
import { CASE_A_FACTS } from "../src/emsCard.ts";

const accepted = () => ({ status: 202, json: { ok: true, receipts: [{ message_id: crypto.randomUUID() }] } });
const origin = "https://patient.example";
function serveShell(route, url) {
  if (url.pathname === "/app-env.js") return route.fulfill({ contentType: "text/javascript",
    body: 'window.__OPENPACS_PATIENT_CONFIG__ = {APP_PROFILE:"demo", DEMO_SAFE_DIAL:"1"};' });
  const file = url.pathname.startsWith("/l/") || url.pathname === "/" ? "index.html" : url.pathname.slice(1);
  return route.fulfill({ path: "dist/" + file });
}

test("390x844 dark OS, emergency latency and two independent in-flight answers", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 }, colorScheme: "dark", hasTouch: true });
  let verified = false;
  const submissions = [];
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    assert.equal(url.origin, origin);
    if (url.pathname.startsWith("/p/v1/link/")) {
      if (url.pathname.endsWith("/answer")) { submissions.push(route); return; }
      if (url.pathname.endsWith("/verify-dob")) verified = route.request().postDataJSON().dob === "1958-03-14";
      return route.fulfill({ json: { verified, ems_facts: CASE_A_FACTS, chaos_offline: true } });
    }
    return serveShell(route, url);
  });

  await page.goto(origin + "/l/synthetic");
  await page.getByLabel("Date of birth", { exact: true }).fill("1958-03-14");
  await page.getByRole("button", { name: "Continue" }).click();
  const first = page.getByRole("checkbox", { name: PE_SYMPTOM_CHECK.options[0].label, exact: true });
  await first.waitFor();
  assert.equal(await page.locator(".emergency").count(), 0);
  const shell = await page.evaluate(() => ({
    colors: [document.documentElement, document.body].map(el => getComputedStyle(el).backgroundColor),
    fits: document.documentElement.scrollWidth <= innerWidth
  }));
  assert.ok(shell.fits);
  for (const rgb of shell.colors) assert.ok(rgb.match(/\d+/g).slice(0, 3).every(channel => Number(channel) >= 230));
  await page.evaluate(() => {
    window.insertion = new Promise(resolve => document.addEventListener("click", () => {
      const tapAt = performance.now();
      const observer = new MutationObserver(() => {
        if (document.querySelector(".emergency")) {
          const elapsed = performance.now() - tapAt;
          observer.disconnect();
          resolve(elapsed);
        }
      });
      observer.observe(document.body, { childList: true, subtree: true });
    }, { once: true, capture: true }));
  });
  await first.tap();
  const elapsed = await page.evaluate(() => window.insertion);
  t.diagnostic("Tap to emergency MutationObserver: " + elapsed.toFixed(2) + " ms");
  assert.ok(elapsed >= 0 && elapsed < 2, "Card insertion took " + elapsed + " ms");
  await page.getByRole("checkbox", { name: PE_SYMPTOM_CHECK.options[1].label, exact: true }).tap();
  await page.getByText(SN_EMERGENCY_NOW.status_sending, { exact: true }).waitFor();
  await page.getByRole("button", { name: EMS_SUMMARY_CARD.button_label }).tap();
  assert.match(await page.getByTestId("ems-summary-card").innerText(), /chest pain, difficulty breathing/i);
  assert.equal(submissions.length, 2);
  for (const route of submissions) await route.fulfill(accepted());
  await page.getByText(SN_EMERGENCY_NOW.status_confirmed, { exact: true }).waitFor();

  const send = page.getByRole("button", { name: "Send response", exact: true });
  const update = page.getByRole("button", { name: "Update", exact: true });
  await send.tap();
  await update.tap();
  assert.equal(await page.getByRole("checkbox", { checked: true }).count(), 0);
  await first.tap();
  await page.getByText(SN_EMERGENCY_NOW.status_sending, { exact: true }).waitFor();
  assert.equal(submissions.length, 3);
  const original = submissions[0].request().postDataJSON();
  const renewed = submissions[2].request().postDataJSON();
  assert.match(renewed.idempotency_key, new RegExp(`^${original.idempotency_key}:occ:[0-9a-f]{16}$`));
  assert.deepEqual(renewed, { ...original, idempotency_key: renewed.idempotency_key });
  await submissions[2].fulfill(accepted());
  await page.getByText(SN_EMERGENCY_NOW.status_confirmed, { exact: true }).waitFor();
  await page.reload();
  await first.waitFor();
  assert.ok(await first.isChecked());
  assert.equal(await page.getByRole("checkbox", { checked: true }).count(), 1);
  await send.tap();
  await update.waitFor();
  assert.equal(submissions.length, 3);
});

test("delivered ER address stays in the first screen on check-in and verified portal home", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const post = { type: "patient_instruction", visibility: { scope: "all_participants" },
    sender: { actor_type: "human", role: "ordering_provider" }, body: {
      item_id: "instr.go_to_ed_now", discloses_result: false, slots: {
        nearest_er_name: "Lakeside Memorial Emergency Department", nearest_er_address: "100 Synthetic Medical Plaza, Chicago, IL 60699",
      },
    } };
  for (const [width, height, route] of [[390, 844, "/"], [270, 770, "/?embed=1"]]) {
    const page = await browser.newPage({ viewport: { width, height } });
    await page.route("**/*", req => {
      const url = new URL(req.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.startsWith("/p/v1/")) return req.fulfill({ json: { token: "checkin", verified: true, messages: [post] } });
      return serveShell(req, url);
    });
    const card = page.getByTestId("care-team-instruction-card");
    async function assertVisibleAddress() {
      await card.waitFor();
      assert.ok((await card.innerText()).includes(post.body.slots.nearest_er_address));
      const rect = await card.boundingBox();
      const header = await page.locator(".app-bar").boundingBox();
      assert.ok(rect.y >= header.y + header.height && rect.y + rect.height <= height,
        `Instruction card outside ${width}x${height} viewport: ${JSON.stringify(rect)}`);
    }
    await page.goto(origin + route);
    await page.getByRole("button", { name: "Start Urgent Symptom Check" }).click();
    await assertVisibleAddress();
    await page.getByTestId("symptom-checklist-summary").waitFor();
    assert.equal(await page.getByRole("checkbox").count(), 0);
    await page.getByRole("button", { name: "Show checklist", exact: true }).click();
    await page.getByRole("checkbox").first().click();
    await page.locator(".emergency").getByText(SN_EMERGENCY_NOW.title, { exact: true }).waitFor();
    await assertVisibleAddress();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await assertVisibleAddress();
    await page.reload();
    await assertVisibleAddress();
    await page.close();
  }
});

test("keyboard submission brings the urgent prompt and emergency heading below the sticky bar", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const [selector, route] of [["#report", "/?embed=1"], ["#question", "/"]]) {
    const page = await browser.newPage({ viewport: { width: 390, height: 640 } });
    const companionCalls = [];
    await page.route("**/*", request => {
      const url = new URL(request.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.endsWith("/companion")) companionCalls.push(url.pathname);
      if (url.pathname.startsWith("/p/v1/")) return request.fulfill({ json: { token: "checkin", verified: true } });
      return serveShell(request, url);
    });
    await page.goto(origin + route);
    await page.getByRole("button", { name: "Care Companion", exact: true }).click();
    await page.locator("#question:focus").waitFor();
    if (selector === "#report") await page.getByRole("link", { name: PE_SYMPTOM_CHECK.free_text_link.label }).click();
    const input = page.locator(selector);
    await input.fill("I have");
    await input.press("Shift+Enter");
    assert.equal(await input.inputValue(), "I have\n");
    await input.pressSequentially("chest pain");
    await input.press("Enter");
    const visibleBelowHeader = selector => page.waitForFunction(selector => {
      const rect = document.querySelector(selector)?.getBoundingClientRect();
      return rect && rect.top >= document.querySelector(".app-bar").getBoundingClientRect().bottom && rect.bottom <= innerHeight;
    }, selector, { timeout: 2000 });
    await visibleBelowHeader("#confirm-prompt");
    await page.locator("#confirm-prompt:focus").waitFor({ timeout: 2000 });
    await page.getByRole("button", { name: "Yes, get emergency help" }).click();
    await visibleBelowHeader("#urgent-title");
    await page.locator("#urgent-title:focus").waitFor({ timeout: 2000 });
    assert.equal(await page.getByTestId("safe-dial-notice").count(), 0);
    assert.deepEqual(companionCalls, []);
    await page.close();
  }

  // Real Chromium regression: Back from DOB + Enter red-flag during in-flight parking lookup preserve the red flag.
  {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    let verified = false;
    const companionCalls = [];
    const reports = [];
    await page.route("**/*", req => {
      const url = new URL(req.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.startsWith("/p/v1/demo/active-checkin")) return req.fulfill({ status: 404, json: { error: "not_found" } });
      if (url.pathname.endsWith("/verify-dob")) {
        verified = req.request().postDataJSON().dob === "1958-03-14";
        return req.fulfill({ json: { verified, messages: [] } });
      }
      if (url.pathname.endsWith("/answer")) {
        const body = req.request().postDataJSON();
        if (body?.type === "symptom_report") reports.push(body.text);
        return req.fulfill(accepted());
      }
      if (url.pathname.endsWith("/companion")) {
        companionCalls.push(req.request().postDataJSON().text);
        return req.fulfill({ json: { answer: "Park in Garage B.", discloses_result: false } });
      }
      if (url.pathname.startsWith("/p/v1/link/")) return req.fulfill({ json: { verified, messages: [] } });
      return serveShell(req, url);
    });
    await page.goto(origin + "/");
    await page.locator("#home-companion-question").fill("I have chest pain");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#check-code").fill("browser-rf");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.goBack();
    await page.getByTestId("home-urgent-alert").waitFor();
    await page.locator("#home-companion-question").fill("Where do I park?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByTestId("home-urgent-alert").waitFor();
    await page.locator("#home-companion-question").fill("Where do I park?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#dob-input").fill("1958-03-14");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#confirm-prompt").waitFor();
    assert.deepEqual(companionCalls, []);
    assert.deepEqual(reports, ["I have chest pain"]);
    await page.close();
  }

  {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    let verified = false;
    let releaseLookup;
    const lookupReady = new Promise(resolve => { releaseLookup = resolve; });
    const companionCalls = [];
    const reports = [];
    await page.route("**/*", async req => {
      const url = new URL(req.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.startsWith("/p/v1/demo/active-checkin")) {
        await lookupReady;
        return req.fulfill({ json: { ok: true, token: "browser-race", verified: false, messages: [] } });
      }
      if (url.pathname.endsWith("/verify-dob")) {
        verified = req.request().postDataJSON().dob === "1958-03-14";
        return req.fulfill({ json: { verified, messages: [] } });
      }
      if (url.pathname.endsWith("/answer")) {
        const body = req.request().postDataJSON();
        if (body?.type === "symptom_report") reports.push(body.text);
        return req.fulfill(accepted());
      }
      if (url.pathname.endsWith("/companion")) {
        companionCalls.push(req.request().postDataJSON().text);
        return req.fulfill({ json: { answer: "Park in Garage B.", discloses_result: false } });
      }
      if (url.pathname.startsWith("/p/v1/link/")) return req.fulfill({ json: { verified, messages: [] } });
      return serveShell(req, url);
    });
    await page.goto(origin + "/");
    const field = page.locator("#home-companion-question");
    await field.fill("Where do I park?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await field.fill("I have chest pain");
    await field.press("Enter");
    await page.getByTestId("home-urgent-alert").waitFor();
    releaseLookup();
    await page.locator("#dob-input").fill("1958-03-14");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#confirm-prompt").waitFor();
    assert.deepEqual(companionCalls, []);
    assert.deepEqual(reports, ["I have chest pain"]);
    await page.close();
  }

  // Real Chromium R2.1 regressions: (i) Back -> browser Forward on same token preserves red flag;
  // (ii) token-A Back -> "I feel faint" (401) -> manual token-B sends 0 reports to token-B;
  // (iii) token-B home red flag (401) -> history back to /l/token-A sends 0 reports to token-A;
  // (iv) token-A red flag -> Back -> "Where do I park?" (401) -> manual token-B sends parking to token-B & 0 reports.
  {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    let verified = false;
    const companionCalls = [];
    const reports = [];
    await page.route("**/*", req => {
      const url = new URL(req.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.startsWith("/p/v1/demo/active-checkin")) return req.fulfill({ status: 404, json: { error: "not_found" } });
      if (url.pathname.endsWith("/verify-dob")) {
        verified = req.request().postDataJSON().dob === "1958-03-14";
        return req.fulfill({ json: { verified, messages: [] } });
      }
      if (url.pathname.endsWith("/answer")) {
        const body = req.request().postDataJSON();
        if (body?.type === "symptom_report") reports.push(body.text);
        return req.fulfill(accepted());
      }
      if (url.pathname.endsWith("/companion")) {
        companionCalls.push(req.request().postDataJSON().text);
        return req.fulfill({ json: { answer: "Park in Garage B.", discloses_result: false } });
      }
      if (url.pathname.startsWith("/p/v1/link/")) return req.fulfill({ json: { verified, messages: [] } });
      return serveShell(req, url);
    });
    await page.goto(origin + "/");
    await page.locator("#home-companion-question").fill("I have chest pain");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#check-code").fill("browser-fwd");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.goBack();
    await page.getByTestId("home-urgent-alert").waitFor();
    await page.goForward();
    await page.locator("#dob-input").fill("1958-03-14");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#confirm-prompt").waitFor();
    assert.deepEqual(companionCalls, []);
    assert.deepEqual(reports, ["I have chest pain"]);
    await page.close();
  }

  {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const verified = new Set();
    const companionByToken = [];
    const reportsByToken = [];
    await page.route("**/*", req => {
      const url = new URL(req.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.startsWith("/p/v1/demo/active-checkin")) return req.fulfill({ status: 404, json: { error: "not_found" } });
      const match = url.pathname.match(/^\/p\/v1\/link\/([^/]+)/);
      const tok = match?.[1] ?? "";
      if (url.pathname === `/p/v1/link/${tok}` && !verified.has(tok)) {
        return req.fulfill({ status: 401, json: { verified: false } });
      }
      if (url.pathname.endsWith("/verify-dob")) {
        if (req.request().postDataJSON().dob === "1958-03-14") verified.add(tok);
        return req.fulfill({ json: { verified: verified.has(tok), messages: [] } });
      }
      if (url.pathname.endsWith("/answer")) {
        const body = req.request().postDataJSON();
        if (body?.type === "symptom_report") reportsByToken.push([tok, body.text]);
        return req.fulfill(accepted());
      }
      if (url.pathname.endsWith("/companion")) {
        companionByToken.push([tok, req.request().postDataJSON().text]);
        return req.fulfill({ json: { answer: `Garage info for ${tok}`, discloses_result: false } });
      }
      if (url.pathname.startsWith("/p/v1/link/")) return req.fulfill({ json: { verified: verified.has(tok), messages: [] } });
      return serveShell(req, url);
    });

    // (ii) tok-a DOB -> Back -> "I feel faint" (401) -> manual tok-b sends 0 reports to tok-b.
    await page.goto(origin + "/");
    await page.getByRole("button", { name: "Have a code?", exact: true }).click();
    await page.locator("#check-code").fill("tok-a");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.locator("#home-companion-question").fill("I feel faint");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.getByTestId("home-urgent-alert").waitFor();
    await page.locator("#check-code").fill("tok-b");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").fill("1958-03-14");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#question").waitFor();
    assert.deepEqual(reportsByToken.filter(([t]) => t === "tok-b"), []);

    // (iii) tok-c home red flag (401) -> history back to /l/tok-a (still unverified) sends 0 reports to tok-a.
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByRole("button", { name: "Have a code?", exact: true }).click();
    await page.locator("#check-code").fill("tok-d");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByRole("button", { name: "Have a code?", exact: true }).click();
    await page.locator("#check-code").fill("tok-c");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.locator("#home-companion-question").fill("I have chest pain");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.getByTestId("home-urgent-alert").waitFor();
    await page.goBack();
    await page.goBack();
    await page.goBack();
    await page.locator("#dob-input").fill("1958-03-14");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#question").waitFor();
    assert.deepEqual(reportsByToken.filter(([t]) => t === "tok-d"), []);

    // (iv) tok-e red flag -> Back -> "Where do I park?" (401) -> manual tok-f sends parking to tok-f & 0 reports to tok-f.
    await page.goto(origin + "/");
    await page.locator("#home-companion-question").fill("I have chest pain");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#check-code").fill("tok-e");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").waitFor();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByTestId("home-urgent-alert").waitFor();
    await page.locator("#home-companion-question").fill("Where do I park?");
    await page.getByRole("button", { name: "Send", exact: true }).click();
    await page.locator("#check-code").fill("tok-f");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.locator("#dob-input").fill("1958-03-14");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByText("Garage info for tok-f").waitFor();
    assert.deepEqual(reportsByToken.filter(([t]) => t === "tok-f"), []);
    assert.deepEqual(companionByToken.filter(([t]) => t === "tok-f"), [["tok-f", "Where do I park?"]]);
    await page.close();
  }
});

test("PortalHome and embedded CheckIn keep Care Companion inputs above the fold at scrollTop=0", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const [label, viewport, route] of [
    ["stage-1440x900", { width: 260, height: 710 }, "/?embed=1"],
    ["stage-1600x960", { width: 270, height: 770 }, "/?embed=1"],
    ["mobile-390x844", { width: 390, height: 844 }, "/"],
  ]) {
    const page = await browser.newPage({ viewport });
    await page.route("**/*", routeReq => {
      const url = new URL(routeReq.request().url());
      assert.equal(url.origin, origin);
      if (url.pathname.startsWith("/p/v1/")) return routeReq.fulfill({ json: { token: "checkin", verified: true, messages: [] } });
      return serveShell(routeReq, url);
    });
    await page.goto(origin + route);
    await page.locator("#home-companion-question").waitFor();
    const homeMetrics = await page.evaluate(() => {
      const scroll = document.querySelector(".phone-scroll");
      const box = sel => {
        const r = document.querySelector(sel)?.getBoundingClientRect();
        return r ? { top: Math.round(r.top), bottom: Math.round(r.bottom) } : null;
      };
      return {
        scrollTop: scroll?.scrollTop ?? window.scrollY,
        overflowX: document.documentElement.scrollWidth > window.innerWidth,
        innerHeight: window.innerHeight,
        barHeight: Math.round(document.querySelector(".app-bar")?.getBoundingClientRect().height ?? 0),
        markRect: (() => {
          const r = document.querySelector(".bar-lead .brand-mark")?.getBoundingClientRect();
          return r ? { width: Math.round(r.width), height: Math.round(r.height) } : null;
        })(),
        titleMetrics: (() => {
          const el = document.querySelector(".bar-title");
          if (!el) return null;
          const cs = getComputedStyle(el);
          return {
            fontSize: cs.fontSize,
            fontWeight: cs.fontWeight,
            truncated: el.scrollWidth > el.clientWidth,
          };
        })(),
        urgentCta: box(".urgent-cta"),
        homeInput: box("#home-companion-question"),
        homeSend: box(".companion-home-send"),
        firstTile: box(".portal-tile"),
      };
    });
    assert.equal(homeMetrics.scrollTop, 0, `${label} PortalHome scrollTop`);
    assert.equal(homeMetrics.overflowX, false, `${label} PortalHome horizontal overflow`);
    assert.equal(homeMetrics.barHeight, 52, `${label} header height`);
    assert.deepEqual(homeMetrics.markRect, { width: 24, height: 24 }, `${label} Hilum mark 24x24`);
    assert.equal(homeMetrics.titleMetrics?.fontSize, viewport.width <= 320 ? "13.5px" : "16px", `${label} title font-size`);
    assert.equal(homeMetrics.titleMetrics?.fontWeight, "700", `${label} title font-weight`);
    assert.equal(homeMetrics.titleMetrics?.truncated, false, `${label} title must not truncate`);
    assert.ok(homeMetrics.urgentCta && homeMetrics.urgentCta.bottom <= homeMetrics.innerHeight, `${label} urgent CTA above fold`);
    assert.ok(homeMetrics.homeInput && homeMetrics.homeInput.bottom <= homeMetrics.innerHeight, `${label} Care Companion input above fold`);
    assert.ok(homeMetrics.homeSend && homeMetrics.homeSend.bottom <= homeMetrics.innerHeight, `${label} Care Companion Send above fold`);
    assert.ok(homeMetrics.firstTile && homeMetrics.firstTile.bottom <= homeMetrics.innerHeight, `${label} top tiles above fold`);

    if (route.includes("embed=1")) {
      await page.getByRole("button", { name: "Start Urgent Symptom Check", exact: true }).click();
      await page.locator("#question").waitFor();
      const checkInMetrics = await page.evaluate(() => {
        const scroll = document.querySelector(".phone-scroll");
        const box = sel => {
          const r = document.querySelector(sel)?.getBoundingClientRect();
          return r ? { top: Math.round(r.top), bottom: Math.round(r.bottom) } : null;
        };
        return {
          scrollTop: scroll?.scrollTop ?? window.scrollY,
          overflowX: document.documentElement.scrollWidth > window.innerWidth,
          innerHeight: window.innerHeight,
          question: box("#question"),
          askBtn: box('[data-testid="companion-drawer"] button'),
        };
      });
      assert.equal(checkInMetrics.scrollTop, 0, `${label} CheckIn scrollTop`);
      assert.equal(checkInMetrics.overflowX, false, `${label} CheckIn horizontal overflow`);
      assert.ok(checkInMetrics.question && checkInMetrics.question.bottom <= checkInMetrics.innerHeight,
        `${label} CheckIn #question above fold (${JSON.stringify(checkInMetrics)})`);
      assert.ok(checkInMetrics.askBtn && checkInMetrics.askBtn.bottom <= checkInMetrics.innerHeight,
        `${label} CheckIn Ask button above fold (${JSON.stringify(checkInMetrics)})`);
    }
    await page.close();
  }
});

test("Care Companion stays inside the phone and returns focus after a real scroll", async t => {
  const browser = await chromium.launch();
  t.after(() => browser.close());
  for (const [width, height, route] of [[270, 380, "/?embed=1"], [390, 480, "/"], [900, 560, "/"]]) {
    const page = await browser.newPage({ viewport: { width, height } });
    await page.route("**/*", req => serveShell(req, new URL(req.request().url())));
    await page.goto(origin + route);
    const field = page.locator("#home-companion-question");
    const launcher = page.getByTestId("patient-companion-launcher");
    await field.waitFor();
    assert.equal(await launcher.count(), 0);
    await page.locator(".phone-scroll").evaluate(el => {
      el.scrollTop = el.scrollHeight;
      window.scrollTo(0, document.body.scrollHeight);
    });
    await launcher.waitFor();
    const box = await launcher.boundingBox();
    const shell = await page.locator("main").boundingBox();
    assert.equal(box.height, 34);
    assert.ok(box.x + box.width <= shell.x + shell.width - 14);
    assert.ok(box.y + box.height <= height - 14);
    assert.equal(await launcher.evaluate(el => getComputedStyle(el).opacity), "0.55");
    await launcher.click();
    await page.waitForFunction(() => {
      const rect = document.activeElement.getBoundingClientRect();
      return document.activeElement.id === "home-companion-question" && rect.top >= 0 && rect.bottom <= innerHeight;
    });
    await page.close();
  }
});
