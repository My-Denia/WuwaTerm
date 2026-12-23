import { highlightSegments } from './review-report.js';

export const FILTERS = [
  { id: 'actionable', label: '待处理' },
  { id: 'all', label: '全部' },
  { id: 'confirmed_conflict', label: '冲突' },
  { id: 'needs_review', label: '待确认' },
  { id: 'not_evaluated', label: '未评估' },
  { id: 'verified_constraint', label: '已通过' },
];

const VERDICTS = ['confirmed_conflict', 'needs_review', 'not_evaluated', 'verified_constraint'];
export const CONTEXT_RADIUS = 48;

export function findingVerdictCounts(findings) {
  const counts = {
    actionable: 0,
    all: 0,
    confirmed_conflict: 0,
    needs_review: 0,
    not_evaluated: 0,
    verified_constraint: 0,
  };
  if (!Array.isArray(findings)) return counts;
  counts.all = findings.length;
  for (const finding of findings) {
    if (VERDICTS.includes(finding?.verdict)) {
      counts[finding.verdict] += 1;
      if (finding.verdict !== 'verified_constraint') counts.actionable += 1;
    }
  }
  return counts;
}

export function filterFindings(findings, filter) {
  if (!Array.isArray(findings)) return [];
  if (filter === 'all') return findings.slice();
  if (filter === 'actionable') return findings.filter((finding) => finding?.verdict !== 'verified_constraint');
  return findings.filter((finding) => finding.verdict === filter);
}

export function reconcileActiveId(requestedId, visibleFindings) {
  if (!Array.isArray(visibleFindings) || visibleFindings.length === 0) return null;
  if (typeof requestedId === 'string' && visibleFindings.some((finding) => finding.id === requestedId)) {
    return requestedId;
  }
  return visibleFindings[0].id;
}

/** The last `count` scalars of `text`, never splitting a surrogate pair. */
function tailScalars(text, count) {
  let index = text.length;
  let seen = 0;
  while (index > 0 && seen < count) {
    index -= 1;
    const code = text.charCodeAt(index);
    if (code >= 0xdc00 && code <= 0xdfff && index > 0) {
      const previous = text.charCodeAt(index - 1);
      if (previous >= 0xd800 && previous <= 0xdbff) index -= 1;
    }
    seen += 1;
  }
  return { text: text.slice(index), clipped: index > 0 };
}

/** The first `count` scalars of `text`, never splitting a surrogate pair. */
function headScalars(text, count) {
  let index = 0;
  let seen = 0;
  while (index < text.length && seen < count) {
    index += text.codePointAt(index) > 0xffff ? 2 : 1;
    seen += 1;
  }
  return { text: text.slice(0, index), clipped: index < text.length };
}

// Windowed by scalars on both sides of the located hit. Only the window is converted, so a long manuscript's review
// rows do not copy the whole text once per finding on every render.
export function compactScalarContext(text, span, radius = CONTEXT_RADIUS) {
  const located = highlightSegments(text, span);
  if (!located || !Number.isInteger(radius) || radius < 0) return null;
  const before = tailScalars(located.before, radius);
  const after = headScalars(located.after, radius);
  return {
    before: before.text,
    hit: located.hit,
    after: after.text,
    clippedBefore: before.clipped,
    clippedAfter: after.clipped,
  };
}
