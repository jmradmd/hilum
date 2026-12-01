import { createElement, type ReactNode } from 'react';

/** A leading machine code such as `NO_VERIFIED_ACTION · `, kept in errors for branching logic. */
const CODE_PREFIX = /^[A-Z][A-Z0-9_]*\s*·\s*/;
const BOLD = /(\*\*[^*\n]+\*\*)/g;

/** User-visible text with any leading machine error code removed. Never use it for branching. */
export function displayText(value: string | undefined | null): string {
  return String(value ?? '').replace(CODE_PREFIX, '');
}

/**
 * Clinical text as React children: `**bold**` spans become `<strong>` and stray markers are
 * dropped. Text without bold stays one plain string child.
 */
export function clinicalText(value: string | undefined | null): ReactNode {
  const text = displayText(value);
  // split() with one capture group puts each bold span at an odd index.
  const parts = text.split(BOLD);
  if (parts.length === 1) return text.replaceAll('**', '');
  return parts.map((part, i) =>
    i % 2 === 1 ? createElement('strong', { key: i }, part.slice(2, -2)) : part.replaceAll('**', '')
  );
}
