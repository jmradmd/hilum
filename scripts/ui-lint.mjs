// SPDX-License-Identifier: Apache-2.0
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const SCAN_ROOTS = ['apps', 'openpacs/extension/src'];
const EM_DASH_PATHS = ['apps', 'openpacs/extension', 'openpacs/viewer/app-config.js', 'hilum/agents', 'config', 'docs/regulatory'];
const TECHNICAL_ALLOWLIST = ['AgentActivity.tsx', 'AgentTraceDrawer.tsx'];
const ignored = new Set(['node_modules', 'dist', '__pycache__', '.git', '.next', 'coverage']);
let violations = 0;

function* files(relative) {
  const absolute = path.join(ROOT, relative);
  if (!fs.existsSync(absolute)) return;
  const stat = fs.lstatSync(absolute);
  if (stat.isFile()) yield relative;
  if (!stat.isDirectory()) return;
  for (const entry of fs.readdirSync(absolute).sort()) {
    if (!ignored.has(entry)) yield* files(path.join(relative, entry));
  }
}

function report(file, source, offset, rule) {
  const line = source.slice(0, offset).split('\n').length;
  console.error(`${file}:${line}:${rule}`);
  violations++;
}

function lintEmDash(file, source) {
  if (file.split('/').includes('tests')) return;
  const masked = source.replaceAll('Not FDA-cleared — research and evaluation use.', s => ' '.repeat(s.length))
    .replaceAll('AI offline — deterministic', s => ' '.repeat(s.length));
  for (const match of masked.matchAll(/—/gu)) report(file, source, match.index, 'em-dash');
}

const cssRules = [
  ['dark-scheme', /prefers-color-scheme\s*:\s*dark\b/gi],
  ['gradient', /\b(?:linear|radial)-gradient\s*\(/gi],
  ['accent-rail', /\bborder-?(?:left|top)\s*['"]?\s*:\s*['"]?\s*[3-9]px\b/gi],
  ['deprecated-teal', /#(?:5eead4|0d9488|14b8a6|2dd4bf|0f766e|00645e)\b/gi],
];

function lintCss(file, source) {
  const css = source.replace(/\/\*[\s\S]*?\*\//g, s => s.replace(/[^\n]/g, ' '));
  for (const [rule, pattern] of cssRules) {
    for (const m of css.matchAll(pattern)) report(file, source, m.index, rule);
  }
  for (const m of css.matchAll(/\btext-?transform['"]?\s*:\s*['"]?uppercase\b/gi)) {
    const opening = css.lastIndexOf('{', m.index);
    const before = css.slice(0, opening);
    const selector = before.slice(Math.max(before.lastIndexOf('}'), before.lastIndexOf('{'),
      before.lastIndexOf(';'), before.lastIndexOf('`')) + 1);
    if (opening < 0 || !selector.split(',').every(s => /^\.badge\.(?:synthetic|replay)$/.test(s.trim()))) {
      report(file, source, m.index, 'uppercase');
    }
  }
}

const copyRules = [
  ['sparkle', /✦/gu],
  ['clinical-jargon', /\b(?:Copilot|Imaging\s+communication|open\s+review\s+gates)\b|\bBridge:/gi],
];
const technical = /\b(?:ServiceRequest|MedicationRequest|PractitionerRole|packet|staged|grounded|relay)\b/gi;
const patient = /\b(?:Grade\s+6|Flesch|reading\s+level|OFFLINE-SAFE|ZERO\s+LLM|queued)\b|(?:<|&lt;)\s*10\s*ms\b/gi;

function lintCopy(file, source) {
  if (file === 'apps/shared/clinical-strings.ts') return;
  const rules = [...copyRules];
  if (!TECHNICAL_ALLOWLIST.includes(path.basename(file))) rules.push(['technical-copy', technical]);
  if (file.startsWith('apps/patient/')) rules.push(['patient-copy', patient]);
  function inspect(value, offset) {
    for (const [rule, regex] of rules) {
      for (const m of value.matchAll(regex)) report(file, source, offset + m.index, rule);
    }
  }
  // Switch between code, tag attributes and rendered children. This keeps an
  // apostrophe in JSX prose or a closing tag from hiding the next JS literal.
  const tags = /<(\/?)([A-Za-z][\w.:-]*|(?=>))/y;
  const voidTags = new Set(['area', 'base', 'br', 'hr', 'img', 'input', 'link', 'meta', 'source']);
  function quoted(i, visible) {
    const quote = source[i++];
    let start = i;
    while (i < source.length) {
      if (source[i] === '\\') { i += 2; continue; }
      if (source[i] === quote) break;
      if (quote === '`' && source.startsWith('${', i)) {
        if (visible) inspect(source.slice(start, i), start);
        i = code(i + 2, true);
        start = i;
      } else {
        i++;
      }
    }
    const value = source.slice(start, i);
    const pathLiteral = /^(?:\.?\.?\/|https?:\/\/|wss?:\/\/|@|[\w.-]+\/)[^\s]*$/.test(value);
    if (visible && !pathLiteral) inspect(value, start);
    return i + 1;
  }

  function markup(i) {
    tags.lastIndex = i;
    const tag = tags.exec(source);
    if (!tag || tag[1]) return i;
    let j = tags.lastIndex;
    const html = file.endsWith('.html');
    // A TypeScript type argument can look like an opening element.
    if (!html && !source.includes('</' + tag[2] + '>', j) &&
        !/^([^<>{}]|\{[^{}]*\})*?\/>/.test(source.slice(j))) return i;
    while (j < source.length && source[j] !== '>') {
      if (source.startsWith('/>', j)) return j + 2;
      if (source[j] === '"' || source[j] === "'") {
        const visible = !/\b(?:className|class|id|key|href|src|data-testid)\s*=\s*$/.test(source.slice(i, j));
        j = quoted(j, visible);
      } else if (source[j] === '{') {
        j = code(j + 1, true);
      } else {
        j++;
      }
    }
    j++;
    if (html && voidTags.has(tag[2])) return j;
    let start = j;
    while (j < source.length) {
      if (source[j] !== '<' && source[j] !== '{') { j++; continue; }
      inspect(source.slice(start, j), start);
      if (source.startsWith('</', j)) {
        const end = source.indexOf('>', j + 2);
        return end < 0 ? source.length : end + 1;
      }
      if (source.startsWith('<!--', j)) {
        const end = source.indexOf('-->', j + 4);
        j = end < 0 ? source.length : end + 3;
      } else if (source[j] === '{') {
        j = code(j + 1, true);
      } else {
        const next = markup(j);
        if (next === j) { start = j++; continue; }
        j = next;
      }
      start = j;
    }
    inspect(source.slice(start), start);
    return j;
  }

  function code(i, expression = false) {
    let depth = 0;
    while (i < source.length) {
      const c = source[i];
      if (source.startsWith('//', i) || source.startsWith('/*', i)) {
        const block = source[i + 1] === '*';
        const end = source.indexOf(block ? '*/' : '\n', i + 2);
        i = end < 0 ? source.length : end + (block ? 2 : 1);
      } else if (c === '"' || c === "'" || c === '`') {
        const before = source.slice(0, i);
        const internal = /(?:\b(?:import|from)|\b(?:import|require)\s*\()\s*$/.test(before)
          || /\b(?:className|class|id|key|href|src|data-testid)\s*=\s*\{\s*$/.test(before);
        i = quoted(i, !internal);
      } else if (c === '<') {
        const next = markup(i);
        i = next > i ? next : i + 1;
      } else {
        if (c === '{') depth++;
        if (c === '}' && expression && depth-- === 0) return i + 1;
        i++;
      }
    }
    return i;
  }
  code(0);
}

for (const root of SCAN_ROOTS) {
  for (const file of files(root)) {
    if (!/\.(?:css|scss|[jt]sx?|mjs|html)$/.test(file)) continue;
    const source = fs.readFileSync(path.join(ROOT, file), 'utf8');
    if (!file.endsWith('.html')) lintCss(file, source);
    if (!/\.s?css$/.test(file)) lintCopy(file, source);
  }
}
for (const root of EM_DASH_PATHS) {
  for (const file of files(root)) {
    if (!/\.(?:[jt]sx?|mjs|css|scss|html|mdx?|txt|py|ya?ml|json|toml)$/.test(file)) continue;
    lintEmDash(file, fs.readFileSync(path.join(ROOT, file), 'utf8'));
  }
}
console.log(`UI lint: ${violations} violations`);
process.exitCode = violations ? 1 : 0;
