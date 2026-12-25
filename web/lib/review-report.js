// @ts-check
/**
 * @typedef {import('./workbench-model.ts').Report} Report
 * @typedef {import('./workbench-model.ts').ScalarOffset} ScalarOffset
 * @typedef {import('./workbench-model.ts').Span} Span
 * @typedef {import('./workbench-model.ts').Utf16Offset} Utf16Offset
 */

import { isBmpText } from './editor-coords.ts';

const ALL_PASSED = '全部通过';

/** @param {ArrayBuffer} bytes */
function hexSha256(bytes) {
  return [...new Uint8Array(bytes)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

/** @param {string} text @returns {Promise<string>} */
export async function revisionOf(text) {
  const digest = await globalThis.crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return hexSha256(digest);
}

/**
 * @param {Report | null | undefined} report
 * @param {string} sourceRevision
 * @param {string} targetRevision
 * @returns {boolean}
 */
export function revisionsMatch(report, sourceRevision, targetRevision) {
  return Boolean(
    report
    && report.source_revision === sourceRevision
    && report.target_revision === targetRevision,
  );
}

/** @param {{ truncated?: boolean, findings?: readonly { candidates_truncated?: boolean }[] } | null | undefined} report @returns {boolean} */
export function isTruncated(report) {
  if (!report) return false;
  if (report.truncated === true) return true;
  return Array.isArray(report.findings)
    && report.findings.some((finding) => finding.candidates_truncated === true);
}

// Structured summary for localized rendering (see lib/messages.ts); the zh
// strings below remain the canonical data form used by exports.
/**
 * @param {{ truncated?: boolean, findings?: readonly { verdict: string, candidates_truncated?: boolean }[], coverage?: { evaluated: number, not_evaluated: number } } | null | undefined} report
 * @returns {{ verified: number, conflicts: number, needs: number, notEvaluated: number, truncated: boolean, zeroCoverage: boolean, headline: 'fail' | 'needs_check' | 'partial_verified' } | null}
 */
export function summarizeReviewParts(report) {
  if (!report || !Array.isArray(report.findings) || !report.coverage) return null;
  const truncated = isTruncated(report);
  const notEvaluated = Number(report.coverage.not_evaluated) || 0;
  const verified = report.findings.filter((item) => item.verdict === 'verified_constraint').length;
  const conflicts = report.findings.filter((item) => item.verdict === 'confirmed_conflict').length;
  const needs = report.findings.filter((item) => item.verdict === 'needs_review').length;
  return {
    verified,
    conflicts,
    needs,
    notEvaluated,
    truncated,
    zeroCoverage: report.findings.length === 0 || report.coverage.evaluated === 0,
    headline: conflicts > 0 ? 'fail' : (needs > 0 || notEvaluated > 0 || truncated || report.findings.length === 0 ? 'needs_check' : 'partial_verified'),
  };
}

/** @param {Report | null | undefined} report @returns {{ headline: string, detail: string, allPassed: boolean }} */
export function summarizeReview(report) {
  const parts = summarizeReviewParts(report);
  if (!parts) {
    return {
      headline: '未通过',
      detail: '还没有检查结果。',
      allPassed: false,
    };
  }
  const segments = [`术语通过 ${parts.verified}`, `冲突 ${parts.conflicts}`, `待确认 ${parts.needs}`];
  if (parts.notEvaluated > 0) segments.push(`未评估 ${parts.notEvaluated}`);
  if (parts.truncated) segments.push('结果已截断');
  if (parts.zeroCoverage) segments.push('没检查到内容');
  const headline = parts.headline === 'fail' ? '未通过' : parts.headline === 'needs_check' ? '待确认' : '部分通过';
  return {
    headline,
    detail: `本次检查：${segments.join('；')}。`,
    allPassed: false,
  };
}

/**
 * @param {{
 *   report: Report | null | undefined,
 *   sourceRevision: string,
 *   targetRevision: string,
 *   reportGeneration: number,
 *   currentGeneration: number,
 * }} options
 * @returns {boolean}
 */
export function isCurrentVerified({
  report,
  sourceRevision,
  targetRevision,
  reportGeneration,
  currentGeneration,
}) {
  if (reportGeneration !== currentGeneration) return false;
  if (!revisionsMatch(report, sourceRevision, targetRevision)) return false;
  if (isTruncated(report)) return false;
  return true;
}

/**
 * @param {{
 *   report: Report | null | undefined,
 *   source: string,
 *   target: string,
 *   sourceRevision: string,
 *   targetRevision: string,
 *   reportGeneration: number,
 *   currentGeneration: number,
 * }} options
 */
export function exportReview({
  report,
  source,
  target,
  sourceRevision,
  targetRevision,
  reportGeneration,
  currentGeneration,
}) {
  const summary = summarizeReview(report);
  const current = isCurrentVerified({
    report,
    sourceRevision,
    targetRevision,
    reportGeneration,
    currentGeneration,
  });
  const stampValid = current
    && !!report
    && report.coverage.not_evaluated === 0
    && !isTruncated(report)
    && Array.isArray(report.findings)
    && report.findings.length > 0
    && report.findings.every((item) => item.verdict === 'verified_constraint');
  return {
    format: 'wuwaterm-review-v1',
    source,
    target,
    summary: summary.detail,
    headline: summary.headline,
    report,
    verified_stamp: stampValid ? { valid: true } : { valid: false },
  };
}

/**
 * UTF-16 offset of a scalar offset, counting code points without materializing the whole text as an array:
 * the review panel asks this for every rendered finding on every keystroke, where a whole-document array is
 * the difference between a frame and a stall on a long manuscript.
 * @param {unknown} text @param {ScalarOffset} scalarOffset @returns {Utf16Offset | null}
 */
export function scalarToUtf16(text, scalarOffset) {
  if (typeof text !== 'string' || !Number.isInteger(scalarOffset) || scalarOffset < 0) return null;
  // Without surrogate pairs the two counts agree; every hand-aligned row asks this on every keystroke.
  if (isBmpText(text)) return scalarOffset <= text.length ? /** @type {Utf16Offset} */ (/** @type {number} */ (scalarOffset)) : null;
  let offset = 0;
  let seen = 0;
  while (offset < text.length) {
    if (seen === scalarOffset) return /** @type {Utf16Offset} */ (offset);
    const code = text.charCodeAt(offset);
    const paired = code >= 0xd800 && code <= 0xdbff && offset + 1 < text.length
      && text.charCodeAt(offset + 1) >= 0xdc00 && text.charCodeAt(offset + 1) <= 0xdfff;
    offset += paired ? 2 : 1;
    seen += 1;
  }
  return seen === scalarOffset ? /** @type {Utf16Offset} */ (offset) : null;
}

/**
 * @param {unknown} text
 * @param {Span | null | undefined} span
 * @returns {{ before: string, hit: string, after: string } | null}
 */
export function highlightSegments(text, span) {
  if (!span || typeof text !== 'string') return null;
  const start = scalarToUtf16(text, span.start);
  const end = scalarToUtf16(text, span.end);
  if (start === null || end === null || start > end) return null;
  const slice = text.slice(start, end);
  if (slice !== span.text) return null;
  return { before: text.slice(0, start), hit: slice, after: text.slice(end) };
}

/** @param {unknown} text @returns {boolean} */
export function containsForbiddenPassPhrase(text) {
  return typeof text === 'string' && text.includes(ALL_PASSED);
}
