// Shared pure helpers for manuscript contract tests against the frozen v2-v8 JSON fixtures.
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';

const sha = value => createHash('sha256').update(value, 'utf8').digest('hex');
const asScalars = x => (typeof x === 'string' ? Array.from(x) : x);
const clip = (span, from, to) => {
  const start = Math.max(span.start, from);
  const end = Math.min(span.end, to);
  return start < end ? { start, end } : null;
};

/** Pad a JSON fixture string with trailing spaces to an exact UTF-8 byte length. */
export function padContent(content, bytes) {
  const missing = bytes - Buffer.byteLength(content, 'utf8');
  assert.ok(missing >= 0, `file is already over ${bytes} bytes`);
  return content + ' '.repeat(missing);
}

/** Clip and rebase a manuscript's alignments list to one segment record's cores (SPEC "Segment request"). */
export function alignmentList(alignments, source, target, record) {
  if (alignments === null) return null;
  const s = asScalars(source);
  const t = asScalars(target);
  const list = [];
  for (const item of alignments) {
    const sourceRange = clip(item.source, record.source_start, record.source_end);
    if (sourceRange === null) continue;
    let targetSide = null;
    if (item.target !== null) {
      const targetRange = clip(item.target, record.target_start, record.target_end);
      if (targetRange === null) continue;
      targetSide = { start: targetRange.start - record.target_start, end: targetRange.end - record.target_start, text: t.slice(targetRange.start, targetRange.end).join('') };
    }
    list.push({
      source: { start: sourceRange.start - record.source_start, end: sourceRange.end - record.source_start, text: s.slice(sourceRange.start, sourceRange.end).join('') },
      target: targetSide,
    });
  }
  return list;
}

/** `"automatic"` for null alignments; otherwise the SHA-256 (lowercase hex) of the minified JSON of `alignmentList`. */
export function alignmentInput(alignments, source, target, record) {
  const list = alignmentList(alignments, source, target, record);
  return list === null ? 'automatic' : sha(JSON.stringify(list));
}
