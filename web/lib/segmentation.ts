// Only editor-local coordinate operations remain here. The same verified
// WASM module serves both the wire contract and live document review.
import type { Alignment, Pair, ScalarOffset } from './workbench-model.ts';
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

// Exactly the scalars of the spec; not JS \s and not Python isspace().
const WS_CODES: number[] = [0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x20, 0xa0, 0x1680];
for (let c = 0x2000; c <= 0x200a; c++) WS_CODES.push(c);
WS_CODES.push(0x2028, 0x2029, 0x202f, 0x205f, 0x3000);
export const WHITESPACE: readonly number[] = Object.freeze(WS_CODES);

const WS = new Set(WS_CODES.map(c => String.fromCodePoint(c)));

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
