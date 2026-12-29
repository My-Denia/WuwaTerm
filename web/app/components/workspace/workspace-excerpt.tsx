'use client';

import { msg } from '../../../lib/messages';
import { compactScalarContext } from '../../../lib/review-navigation.js';
import { highlightSegments } from '../../../lib/review-report.js';
import type { Span } from '../../../lib/workbench-model';
import { useUiLanguage } from '../ui-language-context';

export function Excerpt({ text, span, missing }: { text: string; span: Span | null; missing: string }) {
  const { lang } = useUiLanguage();
  const located = span ? highlightSegments(text, span) : null;
  const compact = located && span ? compactScalarContext(text, span) : null;
  if (!located || !compact) return <p className="review-excerpt">{missing}</p>;
  return <>
    <p className="review-excerpt">{compact.clippedBefore ? '…' : null}{compact.before}<mark>{compact.hit}</mark>{compact.after}{compact.clippedAfter ? '…' : null}</p>
    {(compact.clippedBefore || compact.clippedAfter) && <details className="review-context"><summary>{msg(lang).review.viewFullContext}</summary>
      <p className="review-excerpt">{located.before}<mark>{located.hit}</mark>{located.after}</p>
    </details>}
  </>;
}

export function CorrectionRow({ text, hit, label, checked, replacement, onChange }: {
  text: string; hit: Span; label: number | string;
  checked: boolean; replacement: string; onChange: (checked: boolean) => void;
}) {
  const snippet = compactScalarContext(text, hit, 24);
  if (!snippet) return null;
  const changed = hit.text !== replacement;
  const before = snippet.before.slice(snippet.before.lastIndexOf('\n') + 1);
  const after = snippet.after.split('\n', 1)[0];
  return <label className="inline-check context-apply-row">
    <input type="checkbox" checked={changed && checked} disabled={!changed}
      onChange={event => onChange(event.target.checked)} />
    <small>{label}</small>
    <span>{snippet.clippedBefore && before === snippet.before && '…'}{before}
      {checked && replacement && changed ? <><del>{hit.text}</del> <ins>{replacement}</ins></> : <mark>{hit.text}</mark>}
      {after}{snippet.clippedAfter && after === snippet.after && '…'}</span>
  </label>;
}
