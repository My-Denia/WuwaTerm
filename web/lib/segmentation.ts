// Only editor-local coordinate operations remain here. The same verified
// WASM module serves both the wire contract and live document review.
import type { Alignment, Pair, PairRegion, PairStatus, ScalarOffset } from './workbench-model.ts';
import { scalarOffset } from './workbench-model.ts';
import { editorKernel } from './structure-worker-client.ts';

export type Segment = {
  start: ScalarOffset;
  end: ScalarOffset;
  core_start: ScalarOffset;
  core_end: ScalarOffset;
  hard_cut: boolean;
};

type Chars = string | readonly string[];
export const SEGMENTATION_VERSION = 'segmentation-v1';
/**
 * Pairing label of a draft whose explicit alignments leave text outside every span (contracts/manuscript-v5/SPEC.md "Gap-tolerant
 * segment records"). segmentation-v1 makes such a draft one needs_manual_split pair; pairSegmentsWithGaps keeps every alignment
 * region and turns only the uncovered text into gap regions.
 */
export const GAP_SEGMENTATION_VERSION = 'segmentation-v1-gaps';
export const SEGMENT_LIMIT = 1800;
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
const PY_SPACE_EXTRA = new Set(['\x1c', '\x1d', '\x1e', '\x1f', '\x85']);
const SENTENCE_END = new Set(Array.from('。．.！？!?\n'));

// Code points where Python str.isdigit() is true (Unicode 15.0 as shipped in Python 3.12).
const DIGIT_RANGES: [number, number][] = (
  '30-39,b2-b3,b9,660-669,6f0-6f9,7c0-7c9,966-96f,9e6-9ef,a66-a6f,ae6-aef,b66-b6f,be6-bef,c66-c6f,ce6-cef,' +
  'd66-d6f,de6-def,e50-e59,ed0-ed9,f20-f29,1040-1049,1090-1099,1369-1371,17e0-17e9,1810-1819,1946-194f,' +
  '19d0-19da,1a80-1a89,1a90-1a99,1b50-1b59,1bb0-1bb9,1c40-1c49,1c50-1c59,2070,2074-2079,2080-2089,2460-2468,' +
  '2474-247c,2488-2490,24ea,24f5-24fd,24ff,2776-277e,2780-2788,278a-2792,a620-a629,a8d0-a8d9,a900-a909,' +
  'a9d0-a9d9,a9f0-a9f9,aa50-aa59,abf0-abf9,ff10-ff19,104a0-104a9,10a40-10a43,10d30-10d39,10e60-10e68,' +
  '11052-1105a,11066-1106f,110f0-110f9,11136-1113f,111d0-111d9,112f0-112f9,11450-11459,114d0-114d9,' +
  '11650-11659,116c0-116c9,11730-11739,118e0-118e9,11950-11959,11c50-11c59,11d50-11d59,11da0-11da9,' +
  '11f50-11f59,16a60-16a69,16ac0-16ac9,16b50-16b59,1d7ce-1d7ff,1e140-1e149,1e2f0-1e2f9,1e4f0-1e4f9,' +
  '1e950-1e959,1f100-1f10a,1fbf0-1fbf9'
)
  .split(',')
  .map(part => {
    const [a, b] = part.split('-');
    return [parseInt(a, 16), parseInt(b ?? a, 16)];
  });

const STATUS_READY: PairStatus = 'ready';
const STATUS_MANUAL: PairStatus = 'needs_manual_split';
const isDigit = (ch: string): boolean => {
  const c = ch.codePointAt(0);
  return c !== undefined && DIGIT_RANGES.some(([a, b]) => c >= a && c <= b);
};
const isPySpace = (ch: string): boolean => WS.has(ch) || PY_SPACE_EXTRA.has(ch);

// ---- review-v2 sentence ranges (text_spans.sentence_ranges_v2) ----

function isSentenceEndV2(t: Chars, i: number): boolean {
  const ch = t[i];
  if (!SENTENCE_END.has(ch)) return false;
  if ((ch === '.' || ch === '．') && i > 0 && i + 1 < t.length && isDigit(t[i - 1]) && isDigit(t[i + 1])) {
    return false;
  }
  return true;
}

function separatorOnly(t: Chars, start: number, end: number): boolean {
  if (!(start < end)) return false;
  for (let i = start; i < end; i++) {
    if (!SENTENCE_END.has(t[i]) && !isPySpace(t[i])) return false;
  }
  return true;
}

export function sentenceRangesV2(t: Chars): [ScalarOffset, ScalarOffset][] {
  const ranges: [ScalarOffset, ScalarOffset][] = [];
  const length = t.length;
  let start = 0;
  let index = 0;
  while (index < length) {
    if (isSentenceEndV2(t, index)) {
      let end = index + 1;
      while (end < length && isSentenceEndV2(t, end)) end++;
      if (start < end && !separatorOnly(t, start, end)) ranges.push([scalarOffset(start), scalarOffset(end)]);
      start = end;
      index = end;
      continue;
    }
    index++;
  }
  if (start < length && !separatorOnly(t, start, length)) ranges.push([scalarOffset(start), scalarOffset(length)]);
  if (!ranges.length && length && !separatorOnly(t, 0, length)) ranges.push([scalarOffset(0), scalarOffset(length)]);
  return ranges;
}

// ---- building blocks ----

export function core(t: Chars, start: number, end: number): [ScalarOffset, ScalarOffset] {
  if (typeof t === 'string') {
    let a = start;
    while (a < end && isParagraphWs(t.charCodeAt(a))) a++;
    if (a === end) return [scalarOffset(start), scalarOffset(start)];
    let b = end;
    while (isParagraphWs(t.charCodeAt(b - 1))) b--;
    return [scalarOffset(a), scalarOffset(b)];
  }
  let a = start;
  while (a < end && WS.has(t[a])) a++;
  if (a === end) return [scalarOffset(start), scalarOffset(start)];
  let b = end;
  while (WS.has(t[b - 1])) b--;
  return [scalarOffset(a), scalarOffset(b)];
}

function pairsOf(bounds: readonly number[]): [ScalarOffset, ScalarOffset][] {
  const out: [ScalarOffset, ScalarOffset][] = [];
  for (let i = 0; i + 1 < bounds.length; i++) out.push([scalarOffset(bounds[i]), scalarOffset(bounds[i + 1])]);
  return out;
}

export function paragraphRanges(t: Chars, from = 0, to: number = t.length): [ScalarOffset, ScalarOffset][] {
  const cuts: number[] = [];
  if (typeof t === 'string') {
    let i = from;
    while (i < to) {
      if (!isParagraphWs(t.charCodeAt(i))) { i++; continue; }
      let j = i;
      let newlines = 0;
      while (j < to) {
        const code = t.charCodeAt(j);
        if (!isParagraphWs(code)) break;
        if (code === 10) newlines++;
        j++;
      }
      if (newlines >= 2 && i > from && j < to) cuts.push(j);
      i = j;
    }
  } else {
    let i = from;
    while (i < to) {
      if (!WS.has(t[i])) {
        i++;
        continue;
      }
      let j = i;
      let newlines = 0;
      while (j < to && WS.has(t[j])) {
        if (t[j] === '\n') newlines++;
        j++;
      }
      if (newlines >= 2 && i > from && j < to) cuts.push(j);
      i = j;
    }
  }
  const [cs, ce] = core(t, from, to);
  if (cs === ce) return [];
  return pairsOf([from, ...cuts, to]);
}

export type TextParagraph = {
  start: ScalarOffset;
  end: ScalarOffset;
  coreStart: ScalarOffset;
  coreEnd: ScalarOffset;
  text: string;
};

/**
 * The exact `paragraphRanges` + `core` result for a text string, read by stepping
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

export type KnownRow = {
  source: [ScalarOffset, ScalarOffset];
  target: [ScalarOffset, ScalarOffset] | null;
  trusted?: boolean;
  crossed?: boolean;
};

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
