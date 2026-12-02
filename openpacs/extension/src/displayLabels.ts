/**
 * Display-layer labels for the OpenPACS cockpit. These change only what is shown on screen;
 * study metadata, agent context and verified clinical text are never rewritten.
 */

/** Sidebar header and launcher label. */
export const RADIOLOGIST_AGENT_DISPLAY_NAME = 'Hilum Radiologist Agent';

/** Report action that inserts verified communication into the draft. */
export const DOCUMENT_IN_REPORT_LABEL = 'Document in Report';

const SERIES_DISPLAY_LABELS: [RegExp, string][] = [
  [/^R common femoral vein,\s*comp(?:ression)?$/i, 'RIGHT COMMON FEMORAL VEIN, COMPRESSION'],
  [/^R great saphenous junction,\s*comp(?:ression)?$/i, 'RIGHT GREAT SAPHENOUS JUNCTION, COMPRESSION'],
  [/^R femoral vein mid thigh,\s*comp(?:ression)?$/i, 'RIGHT FEMORAL VEIN MID THIGH, COMPRESSION'],
  [/^R popliteal vein,\s*comp(?:ression)?$/i, 'RIGHT POPLITEAL VEIN, COMPRESSION'],
];

/** Readable series description for display; unknown descriptions are returned unchanged. */
export function displaySeriesDescription<T extends string | null | undefined>(value: T): T | string {
  if (typeof value !== 'string') return value;
  const trimmed = value.trim();
  for (const [pattern, label] of SERIES_DISPLAY_LABELS) if (pattern.test(trimmed)) return label;
  return value;
}

const VERIFICATION_SUFFIX = '; verification ';

/**
 * Splits a verified communication line before its trailing `verification ...` reference.
 * Joining `main + ' ' + suffix` reproduces the input exactly.
 */
export function splitVerification(text: string): { main: string; suffix: string } | null {
  const at = text.lastIndexOf(VERIFICATION_SUFFIX);
  if (at < 0) return null;
  return { main: text.slice(0, at + 1), suffix: text.slice(at + 2) };
}
