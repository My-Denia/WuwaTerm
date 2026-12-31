// Only editor-local coordinate operations remain here. The same verified
// WASM module serves both the wire contract and live document review.
import type { Alignment, Pair, PairRegion, PairStatus, ScalarOffset } from './workbench-model.ts';
import { scalarOffset } from './workbench-model.ts';
import { editorKernel } from './structure-worker-client.ts';
import { SEGMENT_LIMIT } from './wire-text.js';

export type Segment = {
  start: ScalarOffset;
  end: ScalarOffset;
  core_start: ScalarOffset;
  core_end: ScalarOffset;
  hard_cut: boolean;
};

export const SEGMENTATION_VERSION = 'segmentation-v1';
/**
 * Pairing label of a draft whose explicit alignments leave text outside every span (contracts/manuscript-v5/SPEC.md "Gap-tolerant
 * segment records"). segmentation-v1 makes such a draft one needs_manual_split pair; pairSegmentsWithGaps keeps every alignment
 * region and turns only the uncovered text into gap regions.
 */
export const GAP_SEGMENTATION_VERSION = 'segmentation-v1-gaps';
export { SEGMENT_LIMIT };
export const HARD_CUT_WINDOW = 200;
export const BOUNDARY_PUNCTUATION = '，、；：,;:';

// Exactly the scalars of the spec; not JS \s and not Python isspace().
const WS_CODES: number[] = [0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x20, 0xa0, 0x1680];
for (let c = 0x2000; c <= 0x200a; c++) WS_CODES.push(c);
WS_CODES.push(0x2028, 0x2029, 0x202f, 0x205f, 0x3000);
export const WHITESPACE: readonly number[] = Object.freeze(WS_CODES);

const WS = new Set(WS_CODES.map(c => String.fromCodePoint(c)));
// Every paragraph whitespace code point is at most U+3000, so a byte table answers
// the UTF-16 string scanner without allocating a scalar array or hashing strings.
const WS_TABLE = new Uint8Array(0x3001);
for (const code of WS_CODES) WS_TABLE[code] = 1;
const isParagraphWs = (code: number): boolean => code <= 0x3000 && WS_TABLE[code] === 1;
const STATUS_READY: PairStatus = 'ready';
const STATUS_MANUAL: PairStatus = 'needs_manual_split';

export function textSpans(text: string) {
  // An unpaired surrogate during editing occupies one position but cannot
  // cross the JSON boundary. Use the replacement only for locating ranges.
  return editorKernel().textSpans(text.toWellFormed());
}

export function core(t: readonly string[], start: number, end: number): [ScalarOffset, ScalarOffset] {
  let a = start;
  while (a < end && WS.has(t[a])) a++;
  if (a === end) return [scalarOffset(start), scalarOffset(start)];
  let b = end;
  while (WS.has(t[b - 1])) b--;
  return [scalarOffset(a), scalarOffset(b)];
}

export type TextParagraph = {
  start: ScalarOffset;
  end: ScalarOffset;
  coreStart: ScalarOffset;
  coreEnd: ScalarOffset;
  text: string;
};

/**
 * Read paragraph and core bounds for the active TM segment by stepping
 * Unicode scalars over the UTF-16 string instead of materializing `Array.from`.
 * Every whitespace code point is BMP, so whitespace runs advance one code unit and
 * one scalar at a time; surrogate pairs advance one scalar over two code units.
 */
export function textParagraphs(text: string): TextParagraph[] {
  const length = text.length;
  if (length === 0) return [];
  type Bound = { scalar: number; utf16: number };
  const cuts: Bound[] = [];
  let scalar = 0;
  let i = 0;
  let hasNonWs = false;
  while (i < length) {
    const code = text.charCodeAt(i);
    if (!isParagraphWs(code)) {
      hasNonWs = true;
      if (code >= 0xd800 && code <= 0xdbff && i + 1 < length) {
        const low = text.charCodeAt(i + 1);
        if (low >= 0xdc00 && low <= 0xdfff) {
          i += 2;
          scalar += 1;
          continue;
        }
      }
      i += 1;
      scalar += 1;
      continue;
    }
    // Whitespace run: every WS code is BMP and not a surrogate, so one code unit is one scalar.
    const runStart = scalar;
    let newlines = 0;
    let j = i;
    let jScalar = scalar;
    while (j < length) {
      const current = text.charCodeAt(j);
      if (!isParagraphWs(current)) break;
      if (current === 0x0a) newlines += 1;
      j += 1;
      jScalar += 1;
    }
    if (newlines >= 2 && runStart > 0 && j < length) cuts.push({ scalar: jScalar, utf16: j });
    i = j;
    scalar = jScalar;
  }
  if (!hasNonWs) return [];
  const bounds: Bound[] = [{ scalar: 0, utf16: 0 }, ...cuts, { scalar, utf16: length }];
  const paragraphs: TextParagraph[] = [];
  for (let k = 0; k + 1 < bounds.length; k += 1) {
    const from = bounds[k]!;
    const to = bounds[k + 1]!;
    let coreUtf16Start = from.utf16;
    let coreScalarStart = from.scalar;
    while (coreUtf16Start < to.utf16) {
      const code = text.charCodeAt(coreUtf16Start);
      if (!isParagraphWs(code)) break;
      coreUtf16Start += 1;
      coreScalarStart += 1;
    }
    if (coreUtf16Start === to.utf16) {
      paragraphs.push({
        start: scalarOffset(from.scalar),
        end: scalarOffset(to.scalar),
        coreStart: scalarOffset(from.scalar),
        coreEnd: scalarOffset(from.scalar),
        text: '',
      });
      continue;
    }
    let coreUtf16End = to.utf16;
    let coreScalarEnd = to.scalar;
    while (coreUtf16End > coreUtf16Start) {
      const code = text.charCodeAt(coreUtf16End - 1);
      if (!isParagraphWs(code)) break;
      coreUtf16End -= 1;
      coreScalarEnd -= 1;
    }
    paragraphs.push({
      start: scalarOffset(from.scalar),
      end: scalarOffset(to.scalar),
      coreStart: scalarOffset(coreScalarStart),
      coreEnd: scalarOffset(coreScalarEnd),
      text: text.slice(coreUtf16Start, coreUtf16End),
    });
  }
  return paragraphs;
}

export function segmentText(text: string, limit: number = SEGMENT_LIMIT): Segment[] {
  return editorKernel().segmentText(text, limit) as Segment[];
}

export function pairSegments(source: string, target: string, limit = SEGMENT_LIMIT, alignments: Alignment[] | null = null): Pair[] {
  return editorKernel().pairSegments(source, target, limit, alignments) as Pair[];
}

export function pairSegmentsWithGaps(source: string, target: string, limit = SEGMENT_LIMIT, alignments: Alignment[] | null = null) {
  return editorKernel().pairSegmentsWithGaps(source, target, limit, alignments) as {
    pairs: Pair[]; version: typeof SEGMENTATION_VERSION | typeof GAP_SEGMENTATION_VERSION;
  };
}

// Never let an oversized or empty-core request go out: a ready pair that
// violates the limit is downgraded to needs_manual_split.
export function guardPairForRequest(pair: Pair, limit: number = SEGMENT_LIMIT): Pair {
  if (pair.status !== STATUS_READY) return pair;
  const ok = (side: PairRegion): boolean => {
    const len = side.core_end - side.core_start;
    return len > 0 && len <= limit;
  };
  return ok(pair.source) && ok(pair.target) ? pair : { ...pair, status: STATUS_MANUAL };
}
