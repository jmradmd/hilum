// SPDX-License-Identifier: Apache-2.0
// Export the V3 5-slide RSNA keynote opener to a 16in x 9in PDF, audit every
// slide at both 1600x900 and 1920x1080, and render all 10 PNG screenshots.
//
//   NODE_PATH=.../tests/e2e/node_modules node docs/pitch/deck/v3/export-v3-pdf.mjs

import { createRequire } from "node:module";
import { readFile, mkdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "../../../..");
const HTML_PATH = path.join(HERE, "index.html");
const CSS_PATH = path.join(HERE, "v3.css");
const DECK_URL = pathToFileURL(HTML_PATH).href;
const PDF_PATH = path.resolve(HERE, "../hilum-rsna-2026-v3-5slide.pdf");
const DEFAULT_SHOTS_DIR = path.join(ROOT, ".orchestration/phase3/slides");
const SHOTS_DIR = process.env.V3_SLIDES_DIR || DEFAULT_SHOTS_DIR;
const EXPECTED_SLIDES = 5;
const MAX_WORDS = 15;
const VIEWPORTS = [
  { width: 1600, height: 900, label: "1600x900" },
  { width: 1920, height: 1080, label: "1920x1080" },
];

async function loadChromium() {
  try {
    const pw = await import("playwright");
    return pw.chromium;
  } catch {
    const req = createRequire(path.join(ROOT, "tests/e2e/package.json"));
    return req("@playwright/test").chromium;
  }
}

// The finalized F1 Master mark: one path, no mask, no IDs.
const MARK_VIEWBOX = "0 0 96 96";
const MARK_PATH = "M14.4,43.6 C14.1,40.8 14,38.0 14,35 C14,22 24,12 41,12 C67,12 84,27 84,48 C84,69 67,84 41,84 C24,84 14,74 14,61 C14,58.0 14.1,55.2 14.4,52.4 L32,51.6 C41.5,51.3 48.2,57.6 55.8,68.2 C57.5,70.6 60.8,70.5 62.1,68.0 C63.0,66.3 62.6,64.2 61.2,62.6 C56.2,56.9 52.8,53.7 50.6,52.2 C49.0,51.1 49.4,50.7 51.4,50.7 L65.8,50.7 C68.1,50.7 69.6,49.5 69.6,48.0 C69.6,46.5 68.1,45.3 65.8,45.3 L51.4,45.3 C49.4,45.3 49.0,44.9 50.6,43.8 C52.8,42.3 56.2,39.1 61.2,33.4 C62.6,31.8 63.0,29.7 62.1,28.0 C60.8,25.5 57.5,25.4 55.8,27.8 C48.2,38.4 41.5,44.7 32,44.4 Z";

// Engineering jargon and code strings that must never reach a slide.
const BANNED = [
  ["Ruling #17", /\bRuling\s*#?\s*\d+/i],
  ["UnsignedTurnDraft", /UnsignedTurnDraft/i],
  ["ClinicalGroundingGate", /ClinicalGroundingGate/i],
  ["tr: binding", /\btr:/i],
  ["sha256", /\bsha-?256\b/i],
  ["JCS", /\bJCS\b/],
  ["LOC", /\bLOC\b/],
  ["DEMO_SAFE_DIAL", /DEMO_SAFE_DIAL/i],
  ["discloses_result", /discloses_result/i],
  ["suppress_negation", /suppress_negation/i],
  ["LLM_CHAOS_OFFLINE", /LLM_CHAOS_OFFLINE/i],
  ["may_acknowledge", /may_acknowledge/i],
  ["ServiceRequest", /ServiceRequest/i],
  ["MedicationRequest", /MedicationRequest/i],
  ["PractitionerRole", /PractitionerRole/i],
  ["roles.json", /roles\.json/i],
  ["AgentRuntime", /AgentRuntime/i],
  ["Copilot", /\bCopilot\b/i],
  ["relay", /\brelay\b/i],
  ["packet", /\bpacket\b/i],
  ["staged", /\bstaged\b/i],
  ["grounded", /\bgrounded\b/i],
  ["Bridge:", /\bBridge:/i],
  ["port number", /(?:^|[^\w]):\d{2,5}\b/],
  ["localhost", /localhost|127\.0\.0\.1/i],
  ["snake_case identifier", /\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b/],
];

// Source-level rules for both deck files.
const SOURCE_RULES = [
  ["CSS gradient", /(?:repeating-)?(?:linear|radial|conic)-gradient\s*\(/i],
  ["dark color scheme", /prefers-color-scheme\s*:\s*dark/i],
  ["sparkles", /sparkle|\u2728|\u{1F31F}|\u2747|\u2726|\u2727/iu],
  ["mask element", /<mask\b|mask\s*=|mask-image\s*:/i],
  ["table", /<table\b/i],
  ["code block", /<pre\b|<code\b/i],
];

const EXEMPT_EM_DASH = "Not FDA-cleared \u2014 research and evaluation use.";

function auditActiveSlide(cfg) {
  const TOL = 0.75;
  const slide = document.querySelector(".slide.is-active");
  const canvas = slide?.querySelector(".canvas");
  if (!canvas) return { error: "no active slide" };
  const bounds = canvas.getBoundingClientRect();
  const CONTAINERS = ".card, .tile, .stage-frame, .footer, .s4-band-cell";
  const issues = [];

  const describe = (el) => {
    let s = el.tagName.toLowerCase();
    const cls = typeof el.className === "string" ? el.className : el.getAttribute("class");
    if (cls) s += "." + cls.trim().split(/\s+/).join(".");
    const text = (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 60);
    return text ? `${s} "${text}"` : s;
  };
  const box = (r) => ({ x: Math.round(r.left - bounds.left), y: Math.round(r.top - bounds.top), w: Math.round(r.width), h: Math.round(r.height) });
  const outside = (r, b) => r.left < b.left - TOL || r.top < b.top - TOL || r.right > b.right + TOL || r.bottom > b.bottom + TOL;
  const rendered = (el) => {
    for (let n = el; n && n !== canvas.parentElement; n = n.parentElement) {
      const cs = getComputedStyle(n);
      if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") return false;
    }
    return true;
  };

  // 1. Geometry: overflow, clipping, escaped SVG text, computed gradients.
  for (const el of canvas.querySelectorAll("*")) {
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) continue;
    const cs = getComputedStyle(el);
    if (cs.display === "none" || cs.visibility === "hidden") continue;
    for (const prop of ["backgroundImage", "borderImageSource", "maskImage"]) {
      if (/gradient/i.test(cs[prop] || "")) issues.push({ kind: "gradient", el: describe(el), prop });
    }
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
      if (owner && outside(r, owner.getBoundingClientRect())) issues.push({ kind: "svg-text-outside-svg", el: describe(el), box: box(r) });
    }
  }

  // 2. Copy: visible text, word budget (chrome excluded), banned tokens.
  const allText = [];
  const contentText = [];
  const walker = document.createTreeWalker(canvas, NodeFilter.SHOW_TEXT);
  for (let t = walker.nextNode(); t; t = walker.nextNode()) {
    const parent = t.parentElement;
    if (!parent || parent.closest("title, desc, style, script") || !rendered(parent)) continue;
    const s = t.nodeValue.replace(/\s+/g, " ").trim();
    if (!s) continue;
    allText.push(s);
    if (!parent.closest("[data-chrome]")) contentText.push(s);
  }
  for (const el of canvas.querySelectorAll("[alt], [aria-label], [title]")) {
    for (const a of ["alt", "aria-label", "title"]) if (el.hasAttribute(a)) allText.push(el.getAttribute(a));
  }
  const content = contentText.join(" ");
  const words = content.split(/\s+/).filter((w) => /[\p{L}\p{N}]/u.test(w));
  if (words.length > cfg.maxWords) issues.push({ kind: "word-count", words: words.length, max: cfg.maxWords });
  const corpus = allText.join(" \n ");
  for (const [name, src, flags] of cfg.banned) {
    const m = corpus.match(new RegExp(src, flags));
    if (m) issues.push({ kind: "banned-token", token: name, match: m[0] });
  }

  // 3. Headline: exactly 1 h1, 48-56px, -0.03em tracking.
  const h1s = canvas.querySelectorAll("h1");
  if (h1s.length !== 1) issues.push({ kind: "headline-count", count: h1s.length });
  for (const h of h1s) {
    const cs = getComputedStyle(h);
    const size = parseFloat(cs.fontSize);
    const track = parseFloat(cs.letterSpacing) / size;
    if (size < 48 || size > 56) issues.push({ kind: "headline-size", px: size });
    if (!Number.isFinite(track) || Math.abs(track + 0.03) > 0.002) {
      issues.push({ kind: "headline-tracking", em: Number.isFinite(track) ? +track.toFixed(4) : cs.letterSpacing });
    }
  }

  // 4. Logo: canonical single path, correct fill for daylight surface, no IDs or masks.
  const lum = (rgb) => {
    const [r, g, b] = (rgb.match(/[\d.]+/g) || []).map(Number);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const dark = lum(getComputedStyle(canvas).backgroundColor) < 128;
  const marks = canvas.querySelectorAll("svg.mark");
  for (const m of marks) {
    const paths = m.querySelectorAll("*");
    const p = m.querySelector("path");
    const fill = (p?.getAttribute("fill") || "").toUpperCase();
    const want = dark ? "#F8FAFC" : "#0F172A";
    if (m.getAttribute("viewBox") !== cfg.markViewBox) issues.push({ kind: "logo-viewbox", got: m.getAttribute("viewBox") });
    if (paths.length !== 1 || !p) issues.push({ kind: "logo-not-single-path", children: paths.length });
    if (p && p.getAttribute("d") !== cfg.markPath) issues.push({ kind: "logo-path-mismatch" });
    if (fill !== want) issues.push({ kind: "logo-fill", got: fill, want });
    if (m.id || m.querySelector("[id], mask, use")) issues.push({ kind: "logo-ids-or-mask" });
  }

  // 5. Live screenshot: loaded, uncropped, inside its frame.
  const imgs = Array.from(canvas.querySelectorAll("img"));
  for (const img of imgs) {
    const cs = getComputedStyle(img);
    const r = img.getBoundingClientRect();
    if (!img.complete || img.naturalWidth === 0) { issues.push({ kind: "image-missing", src: img.getAttribute("src") }); continue; }
    const natural = img.naturalWidth / img.naturalHeight;
    const shown = r.width / r.height;
    if (cs.objectFit !== "contain" && Math.abs(natural - shown) > 0.01) {
      issues.push({ kind: "image-cropped-or-stretched", objectFit: cs.objectFit });
    }
  }

  return {
    width: Math.round(bounds.width),
    height: Math.round(bounds.height),
    words: words.length,
    marks: marks.length,
    images: imgs.map((i) => ({ src: i.getAttribute("src"), w: Math.round(i.getBoundingClientRect().width), h: Math.round(i.getBoundingClientRect().height) })),
    issues,
  };
}

async function sourceAudit() {
  const issues = [];
  for (const file of [HTML_PATH, CSS_PATH]) {
    const text = await readFile(file, "utf8");
    for (const [name, re] of SOURCE_RULES) {
      const m = text.match(re);
      if (m) issues.push({ file: path.basename(file), rule: name, match: m[0] });
    }
    const masked = text.replaceAll(EXEMPT_EM_DASH, " ".repeat(EXEMPT_EM_DASH.length));
    if (masked.includes("\u2014")) {
      issues.push({ file: path.basename(file), rule: "non-exempt-em-dash" });
    }
  }
  return issues;
}

async function main() {
  const chromium = await loadChromium();
  const browser = await chromium.launch();
  let failed = false;
  try {
    const source = await sourceAudit();
    if (source.length) failed = true;

    const cfg = {
      maxWords: MAX_WORDS,
      banned: BANNED.map(([n, re]) => [n, re.source, re.flags]),
      markViewBox: MARK_VIEWBOX,
      markPath: MARK_PATH,
    };

    await mkdir(SHOTS_DIR, { recursive: true });
    let slideCount = 0;
    const viewportAudits = {};

    for (const vp of VIEWPORTS) {
      const context = await browser.newContext({ viewport: { width: vp.width, height: vp.height }, deviceScaleFactor: 1 });
      const page = await context.newPage();
      await page.goto(DECK_URL, { waitUntil: "load" });
      slideCount = await page.$$eval(".slide", (s) => s.length);
      if (slideCount !== EXPECTED_SLIDES) failed = true;
      const audit = [];
      for (let n = 1; n <= EXPECTED_SLIDES; n++) {
        await page.goto(`${DECK_URL}?slide=${n}&capture=1`, { waitUntil: "load" });
        await page.evaluate(() => document.fonts.ready);
        const active = await page.$eval(".slide.is-active", (s) => Number(s.dataset.slide));
        const result = await page.evaluate(auditActiveSlide, cfg);
        const shotPath = path.join(SHOTS_DIR, `slide-${n}-${vp.label}.png`);
        await page.screenshot({ path: shotPath, clip: { x: 0, y: 0, width: vp.width, height: vp.height } });
        const entry = {
          slide: n,
          active,
          ...result,
          screenshot: shotPath,
          ok: active === n && !result.error && result.issues.length === 0 && result.width === vp.width && result.height === vp.height,
        };
        if (!entry.ok) failed = true;
        audit.push(entry);
      }
      await context.close();
      viewportAudits[vp.label] = audit;
    }

    // Export 5-page 16in x 9in PDF.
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
    const boxes = [...pdf.matchAll(/\/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]/g)].map((m) => [Number(m[1]), Number(m[2])]);
    const sizeOk = boxes.length > 0 && boxes.every(([w, h]) => Math.abs(w - 1152) < 1 && Math.abs(h - 648) < 1);
    if (pages !== EXPECTED_SLIDES || !sizeOk) failed = true;

    const issuesTotal =
      source.length +
      Object.values(viewportAudits).flat().reduce((acc, s) => acc + (s.issues?.length || 0), 0);

    console.log(JSON.stringify({
      pdf: { path: PDF_PATH, pages, expected: EXPECTED_SLIDES, page_size_16x9in: sizeOk, ok: pages === EXPECTED_SLIDES && sizeOk },
      slides_in_html: slideCount,
      source_audit: source,
      viewports: viewportAudits,
      issues_total: issuesTotal,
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
