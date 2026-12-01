// Run with the Playwright Chromium binary installed. All requests are fulfilled in-process.
import assert from "node:assert/strict";
import test from "node:test";
import { chromium } from "playwright-core";
import { EMS_SUMMARY_CARD, PE_SYMPTOM_CHECK, SN_EMERGENCY_NOW } from "../../shared/clinical-strings.ts";
import { CASE_A_FACTS } from "../src/emsCard.ts";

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
  for (const route of submissions) await route.fulfill({ status: 202, json: {} });
  await page.getByText(SN_EMERGENCY_NOW.status_confirmed, { exact: true }).waitFor();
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
    await page.getByRole("button", { name: "Yes, get emergency help" }).click();
    await visibleBelowHeader("#urgent-title");
    assert.deepEqual(companionCalls, []);
    await page.close();
  }
});
