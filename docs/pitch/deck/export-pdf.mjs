// SPDX-License-Identifier: Apache-2.0
// Export the 5-slide Theater 1 deck to a 16in x 9in PDF and audit every slide
// for overflow at 1600 x 900.
//
//   node docs/pitch/deck/export-pdf.mjs                 # PDF + overflow audit
//   node docs/pitch/deck/export-pdf.mjs --screenshots   # also /tmp/hilum-deck-shots/slide-N.png @2x
//
// Exit code is non-zero if the PDF does not have exactly 5 pages or any slide
// element overflows its slide or its container.

import { chromium } from "playwright";
import { readFile, mkdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const DECK_URL = pathToFileURL(path.join(HERE, "index.html")).href;
const PDF_PATH = path.join(HERE, "hilum-rsna-2026-5slide.pdf");
const SHOTS_DIR = "/tmp/hilum-deck-shots";
const EXPECTED_SLIDES = 5;
const WANT_SHOTS = process.argv.includes("--screenshots");

// Runs in the page. Returns every element that escapes the active slide, its
// nearest card-like container, or its own box (scroll overflow = clipped or spilled text).
function auditActiveSlide() {
  const TOL = 0.75;
  const canvas = document.querySelector(".slide.is-active .canvas");
  if (!canvas) return { error: "no active slide" };
  const bounds = canvas.getBoundingClientRect();
  const CONTAINERS = ".card, .pane, .spine, .proof, .ribbon, .status-strip, .reg-chip, .fp, .layers, .footer, .topbar";
  const issues = [];

  const describe = (el) => {
    let s = el.tagName.toLowerCase();
    if (el.id) s += `#${el.id}`;
    const cls = typeof el.className === "string" ? el.className.trim() : el.getAttribute("class");
    if (cls) s += "." + cls.trim().split(/\s+/).join(".");
    const text = (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 60);
    return text ? `${s} "${text}"` : s;
  };
  const box = (r) => ({ x: Math.round(r.left - bounds.left), y: Math.round(r.top - bounds.top), w: Math.round(r.width), h: Math.round(r.height) });
  const outside = (r, b) => r.left < b.left - TOL || r.top < b.top - TOL || r.right > b.right + TOL || r.bottom > b.bottom + TOL;

  for (const el of canvas.querySelectorAll("*")) {
    if (el.closest("defs, symbol, marker, pattern, [data-allow-overflow]")) continue;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") continue;

    if (outside(r, bounds)) {
      issues.push({ kind: "outside-slide", el: describe(el), box: box(r) });
      continue;
    }
    const container = el.parentElement?.closest(CONTAINERS);
    if (container && canvas.contains(container)) {
      const c = container.getBoundingClientRect();
      if (outside(r, c)) issues.push({ kind: "outside-container", el: describe(el), container: describe(container).split(" ")[0], box: box(r), bounds: box(c) });
    }
    if (el instanceof HTMLElement && cs.display !== "inline" && el.clientWidth > 0) {
      const dx = el.scrollWidth - el.clientWidth;
      const dy = el.scrollHeight - el.clientHeight;
      if (dx > 1 || dy > 1) issues.push({ kind: cs.overflow === "visible" ? "spill" : "clipped", el: describe(el), overflow: { x: dx, y: dy } });
    }
    if (el instanceof SVGTextElement) {
      const owner = el.ownerSVGElement;
      if (owner && !owner.closest("[data-allow-overflow]") && outside(r, owner.getBoundingClientRect())) {
        issues.push({ kind: "svg-text-outside-svg", el: describe(el), box: box(r) });
      }
    }
  }
  return { width: Math.round(bounds.width), height: Math.round(bounds.height), issues };
}

async function main() {
  const browser = await chromium.launch();
  let failed = false;
  try {
    // 1. Overflow audit (and optional @2x screenshots), one navigation per slide.
    const context = await browser.newContext({ viewport: { width: 1600, height: 900 }, deviceScaleFactor: WANT_SHOTS ? 2 : 1 });
    const page = await context.newPage();
    if (WANT_SHOTS) await mkdir(SHOTS_DIR, { recursive: true });
    const audit = [];
    for (let n = 1; n <= EXPECTED_SLIDES; n++) {
      await page.goto(`${DECK_URL}?slide=${n}&capture=1`, { waitUntil: "load" });
      await page.evaluate(() => document.fonts.ready);
      const active = await page.$eval(".slide.is-active", (s) => Number(s.dataset.slide));
      const result = await page.evaluate(auditActiveSlide);
      const entry = { slide: n, active, ...result, ok: active === n && !result.error && result.issues.length === 0 && result.width === 1600 && result.height === 900 };
      if (WANT_SHOTS) {
        entry.screenshot = path.join(SHOTS_DIR, `slide-${n}.png`);
        await page.screenshot({ path: entry.screenshot, clip: { x: 0, y: 0, width: 1600, height: 900 } });
      }
      if (!entry.ok) failed = true;
      audit.push(entry);
    }
    await context.close();

    // 2. PDF: one 16in x 9in page per slide, print stylesheet.
    const pdfContext = await browser.newContext({ viewport: { width: 1600, height: 900 } });
    const pdfPage = await pdfContext.newPage();
    await pdfPage.goto(DECK_URL, { waitUntil: "load" });
    await pdfPage.evaluate(() => document.fonts.ready);
    await pdfPage.pdf({
      path: PDF_PATH,
      width: "16in",
      height: "9in",
      printBackground: true,
      preferCSSPageSize: true,
      margin: { top: 0, right: 0, bottom: 0, left: 0 },
    });
    await pdfContext.close();

    const pdf = (await readFile(PDF_PATH)).toString("latin1");
    const pages = (pdf.match(/\/Type\s*\/Page\b/g) || []).length;
    if (pages !== EXPECTED_SLIDES) failed = true;

    console.log(JSON.stringify({
      pdf: { path: PDF_PATH, pages, expected: EXPECTED_SLIDES, ok: pages === EXPECTED_SLIDES },
      overflow_audit: audit,
      ok: !failed,
    }, null, 2));
  } finally {
    await browser.close();
  }
  process.exitCode = failed ? 1 : 0;
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
