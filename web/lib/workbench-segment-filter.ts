// Pure client-side CAT segment status classification, filtering, clean-segment batch TM
// confirmation, and safe auto-propagation for identical segments.
// Zero React imports, zero third-party packages, ES2017 safe.
import type { ConsistencyScanResult } from './consistency-lqa.ts';
import { scalarLength } from './editor-coords.ts';
import { isAmbiguousMention, sameAlignments, segmentInputs } from './long-review.ts';
import { validAlignments, type InvalidatedAlignment } from './manuscript.js';
import { addParagraphProtection, protectedParagraphIndices, remapParagraphProtection } from './workbench-protection.ts';
import { core } from './segmentation.ts';
import { diffSplice } from './semantic-run.js';
import { judgedReport, type StructureView } from './structure-layer.ts';
import { applySegmentSuggestionResult, segmentParagraphs, type TmSegment } from './tm-segment.ts';
import {
  MAX_TM_BYTES,
  MAX_TM_ENTRIES,
  MAX_USE_COUNT,
  TM_FORMAT,
  TM_LIMITS,
  TM_ORIGIN_HUMAN,
  TM_SCHEMA_VERSION,
  TranslationMemoryError,
  confirmTranslationMemoryEntry,
  serializeTranslationMemory,
  sourceHash,
  tmNow,
  validateTranslationMemory,
  type TmConfirmCandidate,
  type TmDirection,
  type TmEntry,
} from './translation-memory.ts';
import {
  scalarOffset,
  type Alignment,
  type Direction,
  type Draft,
  type PairView,
  type ParagraphProtectionEntry,
  type ScalarOffset,
  type SemanticState,
  type Snapshot,
  type Span,
  type Splice,
} from './workbench-model.ts';
import { directionOf } from './direction.js';
import { changeOf, followDraft, type TextChange } from './draft-ownership.ts';

export const SEGMENT_FILTER_KINDS = ['all', 'untranslated', 'issues', 'dirty', 'confirmed'] as const;
export type SegmentFilterKind = (typeof SEGMENT_FILTER_KINDS)[number];

export type SegmentFilterCounts = Record<SegmentFilterKind, number>;

export type SegmentRowSnapshotStamp = {
  documentEpoch: number;
  sourceRevision: number;
  targetRevision: number;
  direction: Direction;
  alignments: Alignment[] | null;
};

export type SegmentStatusRow = {
  index: number;
  sourceText: string;
  targetText: string;
  prevSource: string | null;
  nextSource: string | null;
  sourceSpan: Span;
  targetSpan: Span | null;
  aligned: boolean;
  untranslated: boolean;
  hasL1Issue: boolean;
  hasTermIssue: boolean;
  hasConsistencyIssue: boolean;
  hasIssue: boolean;
  l1Count: number;
  termCount: number;
  consistencyCount: number;
  dirty: boolean;
  tmConfirmed: boolean;
  finished: boolean;
  eligibleForBatchConfirm: boolean;
};

export type SegmentFilterBuildInput = {
  draft: Draft;
  layer1?: readonly StructureView[] | null;
  consistencyScan?: ConsistencyScanResult | null;
  latestReport?: Snapshot | null;
  semantic?: Pick<SemanticState, 'results' | 'placed' | 'decisions' | 'long'> | null;
  pairViews?: readonly PairView[] | null;
  tmEntries?: readonly TmEntry[] | null;
  /** Source ranges an unfinished translation run has not translated yet. */
  pendingSource?: readonly { start: number; end: number }[];
};

export type AutoPropagateSkipReason =
  | 'origin'
  | 'source_mismatch'
  | 'already_matches'
  | 'different_context'
  | 'protected_target'
  | 'already_confirmed'
  | 'locked_finished'
  | 'semantic_decided'
  | 'unaligned'
  | 'multi_paragraph_target'
  | 'gap_occupied'
  | 'whitespace_alignment';

export type AutoPropagateSkippedSegment = {
  segmentIndex: number;
  reason: AutoPropagateSkipReason;
};

export type AutoPropagateDraftResult = {
  draft: Draft;
  invalidated: InvalidatedAlignment[];
  singleSplice: Splice | null;
  applied: number;
  appliedSegments: number[];
  skippedProtected: number;
  skippedConfirmed: number;
  skippedDifferentContext: number;
  skippedUnaligned: number;
  skippedSegments: AutoPropagateSkippedSegment[];
  nextUntouchedMachineTargetSegments: number[];
  /** Protection after the propagation: every written paragraph is now protected. */
  paragraphProtection: ParagraphProtectionEntry[];
};

export type BatchConfirmTmResult = {
  entries: TmEntry[];
  batchEntries: TmEntry[];
  added: number;
  updated: number;
  confirmedIndices: number[];
  skippedInvalid: { index: number; error: string }[];
  stoppedError: 'list_full' | 'list_too_large' | null;
};

type AlignedParagraphSlot = {
  index: number;
  source: TmSegment;
  sourceText: string;
  targetText: string;
  sourceSpan: Span;
  targetSpan: Span | null;
  aligned: boolean;
  targetCoreStart: ScalarOffset | null;
  targetCoreEnd: ScalarOffset | null;
};

const UTF8_ENCODER = new TextEncoder();
const TM_ENTRIES_SUFFIX_BYTES = UTF8_ENCODER.encode('\n  ]\n}\n').byteLength;

function tmExactKey(direction: TmDirection, sourceText: string, targetText: string): string {
  return `${direction}\u0000${sourceText.trim()}\u0000${targetText.trim()}`;
}

function tmEntryIdentityKey(
  entry: Pick<TmEntry, 'direction' | 'source_text' | 'prev_source_hash' | 'next_source_hash' | 'target_text'>,
): string {
  return `${entry.direction}\u0000${sourceHash(entry.source_text)}\u0000${entry.prev_source_hash ?? ''}\u0000${entry.next_source_hash ?? ''}\u0000${entry.target_text}`;
}

function buildTmConfirmedSet(entries: readonly TmEntry[] | null | undefined): Set<string> {
  const set = new Set<string>();
  if (!entries || entries.length === 0) return set;
  for (const entry of entries) {
    set.add(tmExactKey(entry.direction, entry.source_text, entry.target_text));
  }
  return set;
}

function toIndexSet(input: readonly number[] | ReadonlySet<number> | null | undefined): ReadonlySet<number> {
  if (!input) return new Set<number>();
  if (input instanceof Set) return input;
  return new Set<number>(input);
}

/**
 * Captures the complete live snapshot stamp checked before and after async segment confirmations.
 */
export function captureSegmentRowSnapshotStamp(
  live: { documentEpoch: number; sourceRevision: number; targetRevision: number; draft: Pick<Draft, 'source' | 'direction' | 'alignments'> },
): SegmentRowSnapshotStamp {
  return {
    documentEpoch: live.documentEpoch,
    sourceRevision: live.sourceRevision,
    targetRevision: live.targetRevision,
    direction: directionOf(live.draft),
    alignments: live.draft.alignments,
  };
}

/** Verifies whether a deferred segment filter snapshot still matches the live controller state. */
export function isSegmentRowSnapshotCurrent(
  live: { documentEpoch: number; sourceRevision: number; targetRevision: number; draft: Pick<Draft, 'source' | 'direction' | 'alignments'> },
  stamp: SegmentRowSnapshotStamp,
): boolean {
  return (
    live.documentEpoch === stamp.documentEpoch
    && live.sourceRevision === stamp.sourceRevision
    && live.targetRevision === stamp.targetRevision
    && directionOf(live.draft) === stamp.direction
    && (live.draft.alignments === stamp.alignments || sameAlignments(live.draft.alignments, stamp.alignments))
  );
}

function locateExactAlignment(
  sourceChars: readonly string[],
  seg: TmSegment,
  alignments: readonly Alignment[],
): Alignment | null {
  let matched: Alignment | null = null;
  for (let i = 0; i < alignments.length; i += 1) {
    const entry = alignments[i]!;
    const [eCoreStart, eCoreEnd] = core(sourceChars, entry.source.start, entry.source.end);
    if (eCoreStart < seg.coreEnd && eCoreEnd > seg.coreStart) {
      if (matched !== null) return null;
      if (eCoreStart !== seg.coreStart || eCoreEnd !== seg.coreEnd) return null;
      matched = entry;
    }
  }
  return matched;
}

/**
 * Extracts deterministic paragraph-level segment slots with verified target alignment.
 * Mirrors `tm-segment.ts` alignment safety: refuses positional guessing when multi-paragraph
 * target count disagrees with source without explicit alignments.
 */
function extractAlignedParagraphSlots(draft: Draft): AlignedParagraphSlot[] {
  const sourceSegments = segmentParagraphs(draft.source);
  const total = sourceSegments.length;
  if (total === 0) return [];

  const targetSegments = segmentParagraphs(draft.target);
  const effectiveAlignments =
    draft.alignments && draft.alignments.length > 0 && validAlignments(draft.alignments, draft.source, draft.target)
      ? draft.alignments
      : null;

  if (effectiveAlignments !== null) {
    const sourceChars = Array.from(draft.source);
    const targetChars = Array.from(draft.target);
    return sourceSegments.map((seg, index): AlignedParagraphSlot => {
      const sourceSpan: Span = { start: seg.coreStart, end: seg.coreEnd, text: seg.text };
      const align = locateExactAlignment(sourceChars, seg, effectiveAlignments);
      if (!align) {
        return {
          index,
          source: seg,
          sourceText: seg.text,
          targetText: '',
          sourceSpan,
          targetSpan: null,
          aligned: false,
          targetCoreStart: null,
          targetCoreEnd: null,
        };
      }
      if (align.target === null) {
        return {
          index,
          source: seg,
          sourceText: seg.text,
          targetText: '',
          sourceSpan,
          targetSpan: null,
          aligned: true,
          targetCoreStart: null,
          targetCoreEnd: null,
        };
      }
      const [tCoreStart, tCoreEnd] = core(targetChars, align.target.start, align.target.end);
      if (tCoreStart >= tCoreEnd) {
        return {
          index,
          source: seg,
          sourceText: seg.text,
          targetText: '',
          sourceSpan,
          targetSpan: null,
          aligned: false,
          targetCoreStart: null,
          targetCoreEnd: null,
        };
      }
      const targetText = targetChars.slice(tCoreStart, tCoreEnd).join('');
      return {
        index,
        source: seg,
        sourceText: seg.text,
        targetText,
        sourceSpan,
        targetSpan: { start: scalarOffset(tCoreStart), end: scalarOffset(tCoreEnd), text: targetText },
        aligned: true,
        targetCoreStart: scalarOffset(tCoreStart),
        targetCoreEnd: scalarOffset(tCoreEnd),
      };
    });
  }

  if (total === 1) {
    const seg = sourceSegments[0]!;
    const sourceSpan: Span = { start: seg.coreStart, end: seg.coreEnd, text: seg.text };
    const tChars = Array.from(draft.target);
    if (!draft.target.trim()) {
      return [{
        index: 0,
        source: seg,
        sourceText: seg.text,
        targetText: '',
        sourceSpan,
        targetSpan: null,
        aligned: true,
        targetCoreStart: null,
        targetCoreEnd: null,
      }];
    }
    const [tCoreStart, tCoreEnd] = core(tChars, 0, tChars.length);
    const targetText = tChars.slice(tCoreStart, tCoreEnd).join('');
    return [{
      index: 0,
      source: seg,
      sourceText: seg.text,
      targetText,
      sourceSpan,
      targetSpan: { start: scalarOffset(tCoreStart), end: scalarOffset(tCoreEnd), text: targetText },
      aligned: true,
      targetCoreStart: scalarOffset(tCoreStart),
      targetCoreEnd: scalarOffset(tCoreEnd),
    }];
  }

  // Multi-paragraph without explicit alignments.
  const exactPositional = targetSegments.length === total;
  const allBlankTarget = targetSegments.length === 0;
  return sourceSegments.map((seg, index): AlignedParagraphSlot => {
    const sourceSpan: Span = { start: seg.coreStart, end: seg.coreEnd, text: seg.text };
    if (exactPositional) {
      const tSeg = targetSegments[index]!;
      return {
        index,
        source: seg,
        sourceText: seg.text,
        targetText: tSeg.text,
        sourceSpan,
        targetSpan: { start: tSeg.coreStart, end: tSeg.coreEnd, text: tSeg.text },
        aligned: true,
        targetCoreStart: tSeg.coreStart,
        targetCoreEnd: tSeg.coreEnd,
      };
    }
    return {
      index,
      source: seg,
      sourceText: seg.text,
      targetText: '',
      sourceSpan,
      targetSpan: null,
      aligned: allBlankTarget,
      targetCoreStart: null,
      targetCoreEnd: null,
    };
  });
}

function overlappingParagraphIndices(paragraphs: readonly TmSegment[], start: number, end: number): number[] {
  const n = paragraphs.length;
  if (n === 0 || end <= start) return [];
  let lo = 0;
  let hi = n - 1;
  let first = n;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (paragraphs[mid]!.coreEnd > start) {
      first = mid;
      hi = mid - 1;
    } else {
      lo = mid + 1;
    }
  }
  const matched: number[] = [];
  for (let i = first; i < n; i += 1) {
    const para = paragraphs[i]!;
    if (para.coreStart >= end) break;
    if (para.coreEnd > start) matched.push(i);
  }
  return matched;
}

/**
 * Finds all slot indices whose `[sourceSpan.start, sourceSpan.end)` overlaps `[start, end)` via binary search.
 * Slots are strictly ordered by non-overlapping `sourceSpan.start`.
 */
function overlappingSourceSlots(slots: readonly AlignedParagraphSlot[], start: number, end: number): number[] {
  const n = slots.length;
  if (n === 0 || end <= start) return [];
  let lo = 0;
  let hi = n - 1;
  let first = n;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (slots[mid]!.sourceSpan.end > start) {
      first = mid;
      hi = mid - 1;
    } else {
      lo = mid + 1;
    }
  }
  const matched: number[] = [];
  for (let i = first; i < n; i += 1) {
    const slot = slots[i]!;
    if (slot.sourceSpan.start >= end) break;
    if (slot.sourceSpan.end > start) matched.push(i);
  }
  return matched;
}

/** Finds all aligned slot indices whose target span overlaps `[start, end)`. */
function overlappingTargetSlots(
  alignedTargetSlots: readonly { index: number; start: number; end: number }[],
  start: number,
  end: number,
): number[] {
  const n = alignedTargetSlots.length;
  if (n === 0 || end <= start) return [];
  let lo = 0;
  let hi = n - 1;
  let first = n;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (alignedTargetSlots[mid]!.end > start) {
      first = mid;
      hi = mid - 1;
    } else {
      lo = mid + 1;
    }
  }
  const matched: number[] = [];
  for (let i = first; i < n; i += 1) {
    const entry = alignedTargetSlots[i]!;
    if (entry.start >= end) break;
    if (entry.end > start) matched.push(entry.index);
  }
  return matched;
}

function buildSortedTargetSlotIndex(slots: readonly AlignedParagraphSlot[]): { index: number; start: number; end: number }[] {
  const list: { index: number; start: number; end: number }[] = [];
  for (const slot of slots) {
    if (slot.targetSpan) {
      list.push({ index: slot.index, start: slot.targetSpan.start, end: slot.targetSpan.end });
    }
  }
  list.sort((a, b) => a.start - b.start || a.end - b.end);
  return list;
}

/**
 * Whitelist check: returns true ONLY when a non-empty slot's target span maps cleanly to one or
 * more target paragraphs that ALL belong to `untouchedMachineSet` (produced by machine translation
 * in the current session and never touched by a user or non-machine operation).
 * Fail-closed: any unmappable, reopened, imported, or human-edited target returns false (protected).
 */
function isSlotUntouchedMachine(
  slot: AlignedParagraphSlot,
  targetParagraphs: readonly TmSegment[],
  untouchedMachineSet: ReadonlySet<number>,
): boolean {
  if (!slot.targetSpan || untouchedMachineSet.size === 0) return false;
  const hitTargetParas = overlappingParagraphIndices(targetParagraphs, slot.targetSpan.start, slot.targetSpan.end);
  if (hitTargetParas.length === 0) return false;
  for (const tpIdx of hitTargetParas) {
    if (!untouchedMachineSet.has(tpIdx)) return false;
  }
  return true;
}

/**
 * Classifies every paragraph segment in `draft` across all CAT statuses in O(N + M + F):
 * untranslated, Layer 1 / Term / Consistency LQA alerts, dirty/stale review state,
 * TM confirmation status, and batch-confirm eligibility.
 */
export function buildSegmentStatusRows(input: SegmentFilterBuildInput): SegmentStatusRow[] {
  const { draft } = input;
  const slots = extractAlignedParagraphSlots(draft);
  const count = slots.length;
  if (count === 0) return [];

  const targetIndex = buildSortedTargetSlotIndex(slots);
  const tmConfirmedSet = buildTmConfirmedSet(input.tmEntries);

  const l1Counts = new Array<number>(count).fill(0);
  const termCounts = new Array<number>(count).fill(0);
  const consistencyCounts = new Array<number>(count).fill(0);
  const dirtyFlags = new Array<boolean>(count).fill(false);
  const finishedFlags = new Array<boolean>(count).fill(false);
  const untranslatedFlags = new Array<boolean>(count).fill(false);
  // Paragraphs an unfinished translation run still owes.
  for (const range of input.pendingSource ?? []) {
    for (const idx of overlappingSourceSlots(slots, range.start, range.end)) untranslatedFlags[idx] = true;
  }

  // 1. Layer 1 structure findings.
  if (input.layer1 && input.layer1.length > 0) {
    for (const view of input.layer1) {
      const res = view.result;
      if (!res || (res.findings.length === 0 && res.omitted === 0)) continue;
      if (res.omitted > 0) {
        for (const idx of overlappingSourceSlots(slots, view.sourceStart, view.sourceEnd)) {
          l1Counts[idx] += res.omitted;
        }
      }
      for (const finding of res.findings) {
        let hits: number[] = [];
        if (finding.source_span) {
          hits = overlappingSourceSlots(slots, finding.source_span.start, finding.source_span.end);
        }
        if (hits.length === 0 && finding.target_span) {
          hits = overlappingTargetSlots(targetIndex, finding.target_span.start, finding.target_span.end);
        }
        if (hits.length === 0) {
          hits = overlappingSourceSlots(slots, view.sourceStart, view.sourceEnd);
        }
        for (const idx of hits) l1Counts[idx] += 1;
      }
    }
  }

  // 2. Term review findings (short mode `latestReport` + long mode `semantic.long.records`).
  const latest = input.latestReport;
  if (latest?.trusted && latest.direction === directionOf(draft)) {
    const exactMatch = latest.source === draft.source && latest.target === draft.target;
    const clean = judgedReport(latest.report);
    if (exactMatch) {
      for (const finding of clean.report.findings) {
        if (finding.verdict === 'verified_constraint') continue;
        const hits = overlappingSourceSlots(slots, finding.source_span.start, finding.source_span.end);
        for (const idx of hits) termCounts[idx] += 1;
      }
    } else {
      // Short-mode report drifted after edits:
      // - When paragraph counts match, preserve actionable term alerts on unchanged paragraphs
      //   and mark modified paragraphs as dirty.
      // - When paragraph structure drifted so findings cannot be reliably mapped, mark every
      //   segment dirty (excluding them from batch confirm until re-checked).
      const prevSourceParas = segmentParagraphs(latest.source);
      const prevTargetParas = segmentParagraphs(latest.target);
      const canMapByParagraph = prevSourceParas.length === count && prevTargetParas.length === count;
      if (!canMapByParagraph) {
        for (let i = 0; i < count; i += 1) dirtyFlags[i] = true;
      } else {
        const unchanged = new Array<boolean>(count).fill(false);
        for (let i = 0; i < count; i += 1) {
          const slot = slots[i]!;
          const sameSegment =
            prevSourceParas[i]!.text === slot.sourceText
            && slot.aligned
            && prevTargetParas[i]!.text === slot.targetText;
          unchanged[i] = sameSegment;
          if (!sameSegment) {
            dirtyFlags[i] = true;
          }
        }
        for (const finding of clean.report.findings) {
          if (finding.verdict === 'verified_constraint') continue;
          const prevHits = overlappingParagraphIndices(
            prevSourceParas,
            finding.source_span.start,
            finding.source_span.end,
          );
          for (const idx of prevHits) {
            if (unchanged[idx]) {
              termCounts[idx] += 1;
            } else if (idx >= 0 && idx < count) {
              dirtyFlags[idx] = true;
            }
          }
        }
      }
    }
  }

  const longState = input.semantic?.long;
  if (longState && longState.records.length > 0) {
    const inputs = segmentInputs(draft).items;
    const completedSet = new Set<number>(longState.progress.completed);
    for (let rIdx = 0; rIdx < longState.records.length; rIdx += 1) {
      const rec = longState.records[rIdx];
      const segItem = inputs[rIdx];
      if (!rec || !segItem) continue;
      const pairStart = segItem.pair.source.core_start;
      const pairEnd = segItem.pair.source.core_end;
      const coveredSlots = overlappingSourceSlots(slots, pairStart, pairEnd);
      if (completedSet.has(rIdx)) {
        for (const idx of coveredSlots) finishedFlags[idx] = true;
      }
      if (rec.result && rec.result.findings.length > 0) {
        for (const finding of rec.result.findings) {
          if (isAmbiguousMention(finding) || finding.verdict === 'verified_constraint') continue;
          const docStart = pairStart + finding.source[0];
          const docEnd = pairStart + finding.source[1];
          const hits = overlappingSourceSlots(slots, docStart, docEnd);
          const targets = hits.length > 0 ? hits : coveredSlots;
          for (const idx of targets) termCounts[idx] += 1;
        }
      }
    }
  }

  // 3. Cross-segment consistency LQA findings.
  if (input.consistencyScan && input.consistencyScan.issues.length > 0) {
    for (const issue of input.consistencyScan.issues) {
      const hitSet = new Set<number>();
      if (issue.kind === 'source_rendering_inconsistency') {
        for (const variant of issue.variants) {
          for (const occ of variant.occurrences) {
            if (occ.sourceSpan) {
              for (const idx of overlappingSourceSlots(slots, occ.sourceSpan.start, occ.sourceSpan.end)) {
                hitSet.add(idx);
              }
            } else if (occ.segmentIndex >= 0 && occ.segmentIndex < count) {
              hitSet.add(occ.segmentIndex);
            }
          }
        }
      } else {
        for (const seg of issue.segments) {
          if (seg.sourceSpan) {
            for (const idx of overlappingSourceSlots(slots, seg.sourceSpan.start, seg.sourceSpan.end)) {
              hitSet.add(idx);
            }
          } else if (seg.segmentIndex >= 0 && seg.segmentIndex < count) {
            hitSet.add(seg.segmentIndex);
          }
        }
      }
      for (const idx of hitSet) consistencyCounts[idx] += 1;
    }
  }

  // 4. Semantic dirty / stale / PairView status signals.
  if (input.pairViews && input.pairViews.length > 0) {
    for (const view of input.pairViews) {
      const covered = overlappingSourceSlots(slots, view.pair.source.core_start, view.pair.source.core_end);
      if (view.pair.status === 'untranslated') {
        for (const idx of covered) untranslatedFlags[idx] = true;
      }
      const isDirtyView = view.edited || view.record?.state === 'stale';
      if (isDirtyView) {
        for (const idx of covered) dirtyFlags[idx] = true;
      }
      if (view.record?.finished) {
        for (const idx of covered) finishedFlags[idx] = true;
      }
    }
  }

  if (input.semantic?.placed && input.semantic.placed.length > 0) {
    const resultsById = new Map(input.semantic.results.map(r => [r.id, r]));
    for (const placed of input.semantic.placed) {
      if (!placed.stale) continue;
      let hits: number[] = [];
      if (placed.live.source_span) {
        hits = overlappingSourceSlots(slots, placed.live.source_span.start, placed.live.source_span.end);
      } else if (placed.live.target_span) {
        hits = overlappingTargetSlots(targetIndex, placed.live.target_span.start, placed.live.target_span.end);
      } else {
        const res = resultsById.get(placed.resultId);
        if (res) {
          hits = overlappingSourceSlots(slots, res.region.source.start, res.region.source.end);
        }
      }
      for (const idx of hits) dirtyFlags[idx] = true;
    }
  }

  return slots.map((slot, i): SegmentStatusRow => {
    const prevSource = i > 0 ? slots[i - 1]!.sourceText : null;
    const nextSource = i + 1 < count ? slots[i + 1]!.sourceText : null;
    const hasTargetText = slot.targetText.trim().length > 0;
    const untranslated = (slot.aligned && !hasTargetText) || untranslatedFlags[i]!;
    const l1Count = l1Counts[i]!;
    const termCount = termCounts[i]!;
    const consistencyCount = consistencyCounts[i]!;
    const hasL1Issue = l1Count > 0;
    const hasTermIssue = termCount > 0;
    const hasConsistencyIssue = consistencyCount > 0;
    const hasIssue = hasL1Issue || hasTermIssue || hasConsistencyIssue;
    const dirty = dirtyFlags[i]!;
    const tmConfirmed =
      slot.aligned
      && hasTargetText
      && tmConfirmedSet.has(tmExactKey(directionOf(draft), slot.sourceText, slot.targetText));
    const withinTmLimits =
      scalarLength(slot.sourceText) <= TM_LIMITS.source.max
      && scalarLength(slot.targetText) <= TM_LIMITS.target.max;
    const eligibleForBatchConfirm =
      slot.aligned
      && hasTargetText
      && !untranslated
      && !hasIssue
      && !dirty
      && !tmConfirmed
      && withinTmLimits;

    return {
      index: slot.index,
      sourceText: slot.sourceText,
      targetText: slot.targetText,
      prevSource,
      nextSource,
      sourceSpan: slot.sourceSpan,
      targetSpan: slot.targetSpan,
      aligned: slot.aligned,
      untranslated,
      hasL1Issue,
      hasTermIssue,
      hasConsistencyIssue,
      hasIssue,
      l1Count,
      termCount,
      consistencyCount,
      dirty,
      tmConfirmed,
      finished: finishedFlags[i]!,
      eligibleForBatchConfirm,
    };
  });
}

/** O(N) count summary across all 5 CAT filter chips. */
export function countSegmentStatuses(rows: readonly SegmentStatusRow[]): SegmentFilterCounts {
  const counts: SegmentFilterCounts = {
    all: rows.length,
    untranslated: 0,
    issues: 0,
    dirty: 0,
    confirmed: 0,
  };
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i]!;
    if (row.untranslated) counts.untranslated += 1;
    if (row.hasIssue) counts.issues += 1;
    if (row.dirty) counts.dirty += 1;
    if (row.tmConfirmed) counts.confirmed += 1;
  }
  return counts;
}

/** Filters segment rows by status chip plus optional case-insensitive substring query on source or target. */
export function filterSegmentRows(
  rows: readonly SegmentStatusRow[],
  filter: SegmentFilterKind,
  query = '',
): SegmentStatusRow[] {
  const needle = query.trim().toLowerCase();
  const out: SegmentStatusRow[] = [];
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i]!;
    if (filter === 'untranslated' && !row.untranslated) continue;
    if (filter === 'issues' && !row.hasIssue) continue;
    if (filter === 'dirty' && !row.dirty) continue;
    if (filter === 'confirmed' && !row.tmConfirmed) continue;
    if (needle) {
      const hitSource = row.sourceText.toLowerCase().includes(needle);
      const hitTarget = row.targetText.length > 0 && row.targetText.toLowerCase().includes(needle);
      if (!hitSource && !hitTarget) continue;
    }
    out.push(row);
  }
  return out;
}

/** Picks segments from the visible list that are translated, aligned, alert-free, non-dirty, and not yet confirmed in TM. */
export function selectBatchConfirmEligible(visibleRows: readonly SegmentStatusRow[]): SegmentStatusRow[] {
  return visibleRows.filter(row => row.eligibleForBatchConfirm);
}

/** Exact UTF-8 byte length of one entry inside a canonical `wuwaterm-tm-v1` JSON document (excluding `,\n` separator). */
function formattedEntryByteLength(entry: TmEntry): number {
  const json = JSON.stringify({
    direction: entry.direction,
    source_text: entry.source_text,
    target_text: entry.target_text,
    prev_source_hash: entry.prev_source_hash,
    next_source_hash: entry.next_source_hash,
    origin: entry.origin,
    terms_db_revision: entry.terms_db_revision,
    game_version: entry.game_version,
    note: entry.note,
    use_count: entry.use_count,
    created_at: entry.created_at,
    updated_at: entry.updated_at,
  }, null, 2);
  // Each line inside `"entries": [...]` gets 4 spaces of indentation.
  const lineCount = json.split('\n').length;
  return UTF8_ENCODER.encode(json).byteLength + lineCount * 4;
}

function tmEnvelopeByteLength(stamp: string): number {
  const prefix = `{\n  "format": "${TM_FORMAT}",\n  "schema_version": ${TM_SCHEMA_VERSION},\n  "exported_at": "${stamp}",\n  "entries": [\n`;
  return UTF8_ENCODER.encode(prefix).byteLength + TM_ENTRIES_SUFFIX_BYTES;
}

/**
 * Batch-confirms eligible segments into the TM library in O(N + M):
 * - Validates every candidate through `confirmTranslationMemoryEntry([], candidate, now)` (O(1) per item).
 * - Deduplicates identical TM identity keys in place (never emits duplicate candidates for `/api/tm`).
 * - Enforces `MAX_TM_ENTRIES` (10,000) and `MAX_TM_BYTES` (8 MiB) incrementally, then validates the final
 *   merged list and deduplicated `batchEntries` once through `validateTranslationMemory` + `serializeTranslationMemory`.
 */
export function batchConfirmSegmentsToTm(
  existingEntries: readonly TmEntry[],
  segments: readonly SegmentStatusRow[],
  options: {
    direction: TmDirection;
    termsDbRevision?: string | null;
    gameVersion?: string | null;
    now?: Date;
  },
): BatchConfirmTmResult {
  const now = options.now ?? new Date();
  const stamp = tmNow(now);
  const eligible = selectBatchConfirmEligible(segments);
  if (eligible.length === 0) {
    return {
      entries: [...existingEntries],
      batchEntries: [],
      added: 0,
      updated: 0,
      confirmedIndices: [],
      skippedInvalid: [],
      stoppedError: null,
    };
  }

  const mergedByKey = new Map<string, { entry: TmEntry; bytes: number }>();
  const envelopeBytes = tmEnvelopeByteLength(stamp);
  let entriesByteSum = 0;

  for (const item of existingEntries) {
    const id = tmEntryIdentityKey(item);
    const bytes = formattedEntryByteLength(item);
    mergedByKey.set(id, { entry: item, bytes });
    entriesByteSum += bytes;
  }

  const serializedBytes = (byteSum: number, entryCount: number): number =>
    (entryCount === 0 ? 0 : envelopeBytes + byteSum + 2 * (entryCount - 1));

  type BatchCommitStep = {
    segIndex: number;
    key: string;
    wasAdd: boolean;
    prevMerged: { entry: TmEntry; bytes: number } | undefined;
    prevBatch: TmEntry | undefined;
  };

  const batchByKey = new Map<string, TmEntry>();
  const steps: BatchCommitStep[] = [];
  const skippedInvalid: { index: number; error: string }[] = [];
  let added = 0;
  let updated = 0;
  let stoppedError: 'list_full' | 'list_too_large' | null = null;

  for (const seg of eligible) {
    const candidate: TmConfirmCandidate = {
      sourceText: seg.sourceText,
      targetText: seg.targetText,
      direction: options.direction,
      prevSource: seg.prevSource,
      nextSource: seg.nextSource,
      origin: TM_ORIGIN_HUMAN,
      termsDbRevision: options.termsDbRevision ?? null,
      gameVersion: options.gameVersion ?? null,
    };

    // Single-entry authoritative validation (O(1)).
    const single = confirmTranslationMemoryEntry([], candidate, now);
    if (single.status === 'invalid') {
      if (single.error === 'list_full' || single.error === 'list_too_large') {
        stoppedError = single.error;
        break;
      }
      skippedInvalid.push({ index: seg.index, error: single.error });
      continue;
    }

    const validated = single.entry;
    const key = tmEntryIdentityKey(validated);
    const existingRecord = mergedByKey.get(key);

    if (existingRecord) {
      const cur = existingRecord.entry;
      const nextRevision = candidate.termsDbRevision !== undefined
        ? (candidate.termsDbRevision ?? null)
        : cur.terms_db_revision;
      const revisionChanged = nextRevision !== cur.terms_db_revision;
      const nextGameVersion = candidate.gameVersion !== undefined
        ? (candidate.gameVersion ?? null)
        : (revisionChanged ? null : cur.game_version);
      const nextEntry: TmEntry = {
        ...cur,
        origin: TM_ORIGIN_HUMAN,
        terms_db_revision: nextRevision,
        game_version: nextGameVersion,
        use_count: Math.min(MAX_USE_COUNT, cur.use_count + 1),
        updated_at: stamp,
      };
      const nextBytes = formattedEntryByteLength(nextEntry);
      const nextEntriesByteSum = entriesByteSum - existingRecord.bytes + nextBytes;
      if (serializedBytes(nextEntriesByteSum, mergedByKey.size) > MAX_TM_BYTES) {
        stoppedError = 'list_too_large';
        break;
      }
      steps.push({
        segIndex: seg.index,
        key,
        wasAdd: false,
        prevMerged: existingRecord,
        prevBatch: batchByKey.get(key),
      });
      mergedByKey.set(key, { entry: nextEntry, bytes: nextBytes });
      batchByKey.set(key, nextEntry);
      entriesByteSum = nextEntriesByteSum;
      updated += 1;
    } else {
      if (mergedByKey.size >= MAX_TM_ENTRIES) {
        stoppedError = 'list_full';
        break;
      }
      const nextBytes = formattedEntryByteLength(validated);
      const nextEntriesByteSum = entriesByteSum + nextBytes;
      if (serializedBytes(nextEntriesByteSum, mergedByKey.size + 1) > MAX_TM_BYTES) {
        stoppedError = 'list_too_large';
        break;
      }
      steps.push({
        segIndex: seg.index,
        key,
        wasAdd: true,
        prevMerged: undefined,
        prevBatch: undefined,
      });
      mergedByKey.set(key, { entry: validated, bytes: nextBytes });
      batchByKey.set(key, validated);
      entriesByteSum = nextEntriesByteSum;
      added += 1;
    }
  }

  // Authoritative final validation + serialization check (O(N + M), once).
  // If exact formatting exceeds MAX_TM_BYTES by a few bytes at the boundary, roll back tail steps cleanly.
  while (steps.length > 0) {
    const mergedEntries = Array.from(mergedByKey.values(), v => v.entry);
    const batchEntries = Array.from(batchByKey.values());
    try {
      const validatedMerged = validateTranslationMemory({
        format: TM_FORMAT,
        schema_version: TM_SCHEMA_VERSION,
        exported_at: stamp,
        entries: mergedEntries,
      });
      serializeTranslationMemory(validatedMerged);
      const validatedBatch = validateTranslationMemory({
        format: TM_FORMAT,
        schema_version: TM_SCHEMA_VERSION,
        exported_at: stamp,
        entries: batchEntries,
      });
      serializeTranslationMemory(validatedBatch);
      return {
        entries: validatedMerged.entries,
        batchEntries: validatedBatch.entries,
        added,
        updated,
        confirmedIndices: steps.map(s => s.segIndex),
        skippedInvalid,
        stoppedError,
      };
    } catch (cause) {
      if (cause instanceof TranslationMemoryError && cause.code === 'tm_too_large') {
        const last = steps.pop()!;
        if (last.prevMerged) mergedByKey.set(last.key, last.prevMerged);
        else mergedByKey.delete(last.key);
        if (last.prevBatch) batchByKey.set(last.key, last.prevBatch);
        else batchByKey.delete(last.key);
        if (last.wasAdd) added -= 1;
        else updated -= 1;
        stoppedError = 'list_too_large';
        continue;
      }
      throw cause;
    }
  }

  return {
    entries: [...existingEntries],
    batchEntries: [],
    added: 0,
    updated: 0,
    confirmedIndices: [],
    skippedInvalid,
    stoppedError,
  };
}

// ---- Session Machine-Output Whitelist Provenance ----

/**
 * Remaps the session whitelist of untouched machine-translated target paragraphs across a target
 * edit. Fail-closed by construction:
 * - Paragraphs strictly before/after the splice keep their whitelist membership ONLY when their
 *   mapped core coordinates and text match a whitelisted paragraph in `beforeTarget` 1-to-1.
 * - Paragraphs touched by any edit are dropped from the whitelist unless `markTouchedAsMachine`
 *   is explicitly true (set ONLY by machine translation commits).
 */
export function remapUntouchedMachineTargetParagraphs(
  beforeTarget: string,
  afterTarget: string,
  priorUntouchedMachineIndices: readonly number[],
  options: {
    splice?: Splice | null;
    markTouchedAsMachine?: boolean;
  } = {},
): number[] {
  const markTouchedAsMachine = options.markTouchedAsMachine === true;
  if (priorUntouchedMachineIndices.length === 0 && !markTouchedAsMachine) {
    return [];
  }
  const afterParas = segmentParagraphs(afterTarget);
  if (afterParas.length === 0) return [];

  if (beforeTarget === afterTarget && !markTouchedAsMachine) {
    const kept: number[] = [];
    const seen = new Set<number>();
    for (const idx of priorUntouchedMachineIndices) {
      if (Number.isInteger(idx) && idx >= 0 && idx < afterParas.length && !seen.has(idx)) {
        seen.add(idx);
        kept.push(idx);
      }
    }
    return kept.sort((a, b) => a - b);
  }

  const priorSet = new Set<number>(priorUntouchedMachineIndices);
  const beforeParas = segmentParagraphs(beforeTarget);
  const splice = options.splice !== undefined && options.splice !== null
    ? options.splice
    : diffSplice(beforeTarget, afterTarget);

  if (!splice) {
    const next: number[] = [];
    for (let i = 0; i < afterParas.length; i += 1) {
      const bp = beforeParas[i];
      if (bp && bp.text === afterParas[i]!.text) {
        if (priorSet.has(i)) next.push(i);
      } else if (markTouchedAsMachine) {
        next.push(i);
      }
    }
    return next;
  }

  const beforeByCore = new Map<string, { index: number; text: string }>();
  for (let i = 0; i < beforeParas.length; i += 1) {
    const bp = beforeParas[i]!;
    beforeByCore.set(`${bp.coreStart}:${bp.coreEnd}`, { index: i, text: bp.text });
  }

  const delta = splice.newEnd - splice.oldEnd;
  const pureInsert = splice.oldEnd === splice.start;
  const nextUntouched: number[] = [];

  for (let i = 0; i < afterParas.length; i += 1) {
    const ap = afterParas[i]!;
    const strictlyBefore = pureInsert
      ? ap.coreEnd <= splice.start && ap.coreStart < splice.start
      : ap.coreEnd < splice.start;
    const strictlyAfter = pureInsert
      ? ap.coreStart >= splice.newEnd && ap.coreEnd > splice.newEnd
      : ap.coreStart > splice.newEnd;

    if (strictlyBefore || strictlyAfter) {
      const shift = strictlyBefore ? 0 : delta;
      const matched = beforeByCore.get(`${ap.coreStart - shift}:${ap.coreEnd - shift}`);
      if (matched && matched.text === ap.text && priorSet.has(matched.index)) {
        nextUntouched.push(i);
      }
    } else if (markTouchedAsMachine && splice.start <= ap.coreStart && splice.newEnd >= ap.coreEnd) {
      // Only whitelist a target paragraph when the machine write completely covers its core;
      // partial sub-span overwrites inside a shared target paragraph stay conservatively protected.
      nextUntouched.push(i);
    }
  }

  return nextUntouched;
}

// ---- Safe Auto-Propagate ----

function collectLockedSemanticSegments(
  draft: Draft,
  slots: readonly AlignedParagraphSlot[],
  semantic: Pick<SemanticState, 'decisions' | 'long'> | null | undefined,
): { finished: Set<number>; semanticDecided: Set<number> } {
  const finished = new Set<number>();
  const semanticDecided = new Set<number>();
  if (!semantic) return { finished, semanticDecided };

  if (semantic.long && semantic.long.progress.completed.length > 0) {
    const items = segmentInputs(draft).items;
    for (const completedIdx of semantic.long.progress.completed) {
      const item = items[completedIdx];
      if (!item) continue;
      for (const slotIdx of overlappingSourceSlots(slots, item.pair.source.core_start, item.pair.source.core_end)) {
        finished.add(slotIdx);
      }
    }
  }

  if (semantic.decisions && semantic.decisions.length > 0) {
    const items = segmentInputs(draft).items;
    for (const decision of semantic.decisions) {
      if (decision.decision !== 'accepted' && decision.decision !== 'adjusted') continue;
      const item = items[decision.segment_index];
      if (item) {
        for (const slotIdx of overlappingSourceSlots(slots, item.pair.source.core_start, item.pair.source.core_end)) {
          semanticDecided.add(slotIdx);
        }
      } else if (decision.segment_index >= 0 && decision.segment_index < slots.length) {
        semanticDecided.add(decision.segment_index);
      }
    }
  }

  return { finished, semanticDecided };
}

/**
 * Remaps `priorUntouchedMachineSet` across an auto-propagation update: untouched machine slots not
 * written by this propagation keep their shifted target-paragraph indices, while newly propagated
 * slots leave the machine whitelist (they now hold a human-confirmed translation).
 */
function remapUntouchedMachineAcrossAutoPropagate(
  beforeSlots: readonly AlignedParagraphSlot[],
  beforeTargetParagraphs: readonly TmSegment[],
  afterDraft: Draft,
  appliedSegmentSet: ReadonlySet<number>,
  priorUntouchedMachineSet: ReadonlySet<number>,
): number[] {
  if (priorUntouchedMachineSet.size === 0) return [];
  const afterSlots = extractAlignedParagraphSlots(afterDraft);
  const afterTargetParagraphs = segmentParagraphs(afterDraft.target);
  if (afterTargetParagraphs.length === 0) return [];

  const nextUntouched = new Set<number>();
  for (let sIdx = 0; sIdx < afterSlots.length; sIdx += 1) {
    if (appliedSegmentSet.has(sIdx)) continue;
    const afterSlot = afterSlots[sIdx]!;
    const beforeSlot = beforeSlots[sIdx];
    if (!afterSlot.targetSpan || !beforeSlot) continue;
    if (!isSlotUntouchedMachine(beforeSlot, beforeTargetParagraphs, priorUntouchedMachineSet)) continue;
    for (const tpIdx of overlappingParagraphIndices(
      afterTargetParagraphs,
      afterSlot.targetSpan.start,
      afterSlot.targetSpan.end,
    )) {
      nextUntouched.add(tpIdx);
    }
  }

  return [...nextUntouched].sort((a, b) => a - b);
}

/**
 * Safely propagates a confirmed segment translation to other identical-source segments in `draft`
 * ONLY when:
 * 1. Both adjacent source contexts (`prevSource` and `nextSource`, empty string at document
 *    boundaries) match the confirmed segment (`context_exact` semantics), AND
 * 2. The candidate's target is either completely empty OR in the current session's untouched
 *    machine-translation whitelist (never confirmed, finished, semantic-decided, human-edited,
 *    or loaded from a previous session/file).
 */
export function applyAutoPropagateToDraft(options: {
  draft: Draft;
  sourceSegmentIndex: number;
  sourceText: string;
  targetText: string;
  tmEntries?: readonly TmEntry[] | null;
  untouchedMachineTargetSegments?: readonly number[] | ReadonlySet<number> | null;
  paragraphProtection?: readonly ParagraphProtectionEntry[] | null;
  semantic?: Pick<SemanticState, 'decisions' | 'long'> | null;
}): AutoPropagateDraftResult {
  const { draft, sourceSegmentIndex, sourceText, targetText } = options;
  const untouchedMachineSet = toIndexSet(options.untouchedMachineTargetSegments);
  const preservedUntouched = [...untouchedMachineSet].sort((a, b) => a - b);
  const protectedSet = protectedParagraphIndices(options.paragraphProtection, draft.target);
  const targetParagraphsBefore = segmentParagraphs(draft.target);
  /** Whether a slot's target paragraph is one a person edited or confirmed. */
  const slotIsProtected = (slot: AlignedParagraphSlot): boolean => slot.targetSpan !== null
    && overlappingParagraphIndices(targetParagraphsBefore, slot.targetSpan.start, slot.targetSpan.end).some(i => protectedSet.has(i));
  const emptyResult: AutoPropagateDraftResult = {
    draft,
    invalidated: [],
    singleSplice: null,
    applied: 0,
    appliedSegments: [],
    skippedProtected: 0,
    skippedConfirmed: 0,
    skippedDifferentContext: 0,
    skippedUnaligned: 0,
    skippedSegments: [],
    nextUntouchedMachineTargetSegments: preservedUntouched,
    paragraphProtection: [...(options.paragraphProtection ?? [])],
  };

  if (!sourceText.trim() || !targetText.trim()) return emptyResult;
  const slots = extractAlignedParagraphSlots(draft);
  if (slots.length <= 1) return emptyResult;

  // Fail closed if the origin segment no longer matches the confirmed source text.
  const origin = slots[sourceSegmentIndex];
  if (!origin || origin.sourceText !== sourceText) return emptyResult;

  // Multi-paragraph replacements would break paragraph count and structured format slots (SRT/CSV/JSON).
  if (segmentParagraphs(targetText).length > 1) {
    const skippedSegments: AutoPropagateSkippedSegment[] = [];
    for (const slot of slots) {
      if (slot.index !== sourceSegmentIndex && slot.sourceText === sourceText) {
        skippedSegments.push({ segmentIndex: slot.index, reason: 'multi_paragraph_target' });
      }
    }
    return { ...emptyResult, skippedUnaligned: skippedSegments.length, skippedSegments };
  }

  const originPrev = sourceSegmentIndex > 0 ? slots[sourceSegmentIndex - 1]!.sourceText : '';
  const originNext = sourceSegmentIndex + 1 < slots.length ? slots[sourceSegmentIndex + 1]!.sourceText : '';
  const beforeTargetParagraphs = segmentParagraphs(draft.target);
  const tmConfirmedSet = buildTmConfirmedSet(options.tmEntries);
  const { finished: finishedSet, semanticDecided: semanticDecidedSet } = collectLockedSemanticSegments(
    draft,
    slots,
    options.semantic,
  );

  const eligibleSlots: AlignedParagraphSlot[] = [];
  const skippedSegments: AutoPropagateSkippedSegment[] = [];
  let skippedProtected = 0;
  let skippedConfirmed = 0;
  let skippedDifferentContext = 0;
  let skippedUnaligned = 0;

  for (const slot of slots) {
    if (slot.index === sourceSegmentIndex) continue;
    if (slot.sourceText !== sourceText) continue;

    if (slot.aligned && slot.targetText === targetText) {
      skippedSegments.push({ segmentIndex: slot.index, reason: 'already_matches' });
      continue;
    }

    const slotPrev = slot.index > 0 ? slots[slot.index - 1]!.sourceText : '';
    const slotNext = slot.index + 1 < slots.length ? slots[slot.index + 1]!.sourceText : '';
    if (slotPrev !== originPrev || slotNext !== originNext) {
      skippedDifferentContext += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'different_context' });
      continue;
    }

    if (!slot.aligned) {
      skippedUnaligned += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'unaligned' });
      continue;
    }

    const hasExistingTarget = slot.targetText.trim().length > 0;
    if (hasExistingTarget && slotIsProtected(slot)) {
      skippedProtected += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'protected_target' });
      continue;
    }
    if (hasExistingTarget && tmConfirmedSet.has(tmExactKey(directionOf(draft), slot.sourceText, slot.targetText))) {
      skippedConfirmed += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'already_confirmed' });
      continue;
    }
    if (finishedSet.has(slot.index)) {
      skippedConfirmed += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'locked_finished' });
      continue;
    }
    if (semanticDecidedSet.has(slot.index)) {
      skippedProtected += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'semantic_decided' });
      continue;
    }
    if (hasExistingTarget && !isSlotUntouchedMachine(slot, beforeTargetParagraphs, untouchedMachineSet)) {
      skippedProtected += 1;
      skippedSegments.push({ segmentIndex: slot.index, reason: 'protected_target' });
      continue;
    }

    eligibleSlots.push(slot);
  }

  const noopResult = (extraUnaligned = 0): AutoPropagateDraftResult => ({
    ...emptyResult,
    skippedProtected,
    skippedConfirmed,
    skippedDifferentContext,
    skippedUnaligned: skippedUnaligned + extraUnaligned,
    skippedSegments,
  });

  if (eligibleSlots.length === 0) return noopResult();

  // Where each copy was written, in the target as it was.
  const changes: TextChange[] = [];
  const finishApplied = (
    nextDraft: Draft,
    appliedSegments: number[],
    invalidated: InvalidatedAlignment[],
    singleSplice: Splice | null,
  ): AutoPropagateDraftResult => {
    followDraft(draft, nextDraft, () => ({ target: changes }));
    const afterSlots = extractAlignedParagraphSlots(nextDraft);
    const afterTargetParagraphs = segmentParagraphs(nextDraft.target);
    const appliedTargetIndices = new Set<number>();
    for (const index of appliedSegments) {
      const span = afterSlots[index]?.targetSpan;
      if (span) for (const paragraph of overlappingParagraphIndices(afterTargetParagraphs, span.start, span.end)) appliedTargetIndices.add(paragraph);
    }
    return {
      draft: nextDraft,
      invalidated,
      singleSplice,
      applied: appliedSegments.length,
      appliedSegments,
      skippedProtected,
      skippedConfirmed,
      skippedDifferentContext,
      skippedUnaligned,
      skippedSegments,
      nextUntouchedMachineTargetSegments: remapUntouchedMachineAcrossAutoPropagate(
        slots,
        beforeTargetParagraphs,
        nextDraft,
        new Set(appliedSegments),
        untouchedMachineSet,
      ),
      paragraphProtection: addParagraphProtection(
        remapParagraphProtection(draft.target, nextDraft.target, options.paragraphProtection ?? [], { protectTouched: false }),
        nextDraft.target,
        [...appliedTargetIndices],
        'manual',
      ),
    };
  };

  const hasExplicitAlignments = draft.alignments !== null && draft.alignments.length > 0;

  // Fast O(N + L) path for plain multi-paragraph drafts (and cleared-alignment drafts with exact paragraph parity):
  // replaces all eligible target paragraph cores in a single forward pass preserving all separators and slot count.
  if (!hasExplicitAlignments) {
    if (beforeTargetParagraphs.length !== slots.length) {
      for (const slot of eligibleSlots) {
        skippedUnaligned += 1;
        skippedSegments.push({ segmentIndex: slot.index, reason: 'unaligned' });
      }
      return noopResult();
    }

    const tChars = Array.from(draft.target);
    const parts: string[] = [];
    const appliedSegments: number[] = [];
    let cursor = 0;
    let singleSplice: Splice | null = null;
    const repLen = scalarLength(targetText);

    for (const slot of eligibleSlots) {
      const tSeg = beforeTargetParagraphs[slot.index]!;
      if (tSeg.coreStart < cursor) continue;
      parts.push(tChars.slice(cursor, tSeg.coreStart).join(''), targetText);
      cursor = tSeg.coreEnd;
      appliedSegments.push(slot.index);
      changes.push({ start: tSeg.coreStart, oldEnd: tSeg.coreEnd, inserted: targetText });
      singleSplice = appliedSegments.length === 1
        ? { start: tSeg.coreStart, oldEnd: tSeg.coreEnd, newEnd: scalarOffset(tSeg.coreStart + repLen) }
        : null;
    }
    parts.push(tChars.slice(cursor).join(''));
    if (appliedSegments.length === 0) return noopResult();

    return finishApplied({ ...draft, target: parts.join('') }, appliedSegments, [], singleSplice);
  }

  // Explicit-alignments path (including structured SRT/CSV/JSON with partial or empty target slots):
  // apply right-to-left via `applySegmentSuggestionResult` so earlier offsets remain exact and gaps fill safely.
  const sourceSegments = segmentParagraphs(draft.source);
  let currentTarget = draft.target;
  let currentAlignments: Alignment[] | null = draft.alignments;
  const allInvalidated: InvalidatedAlignment[] = [];
  const appliedSegments: number[] = [];
  let singleSplice: Splice | null = null;

  for (let i = eligibleSlots.length - 1; i >= 0; i -= 1) {
    const slot = eligibleSlots[i]!;
    const outcome = applySegmentSuggestionResult(currentTarget, sourceSegments, slot.index, targetText, {
      source: draft.source,
      alignments: currentAlignments,
    });
    if (!outcome.applied) {
      skippedUnaligned += 1;
      const reason: AutoPropagateSkipReason =
        outcome.reason === 'target_gap_occupied'
          ? 'gap_occupied'
          : outcome.reason === 'whitespace_target_alignment'
            ? 'whitespace_alignment'
            : 'unaligned';
      skippedSegments.push({ segmentIndex: slot.index, reason });
      continue;
    }
    // Right to left, so these positions still hold for the target as it was.
    if (outcome.splice) changes.push(changeOf(outcome.splice, outcome.target));
    currentTarget = outcome.target;
    currentAlignments = outcome.alignments;
    if (outcome.invalidated.length > 0) allInvalidated.push(...outcome.invalidated);
    appliedSegments.push(slot.index);
    singleSplice = appliedSegments.length === 1 ? outcome.splice : null;
  }

  if (appliedSegments.length === 0) return noopResult();

  // Fail closed if explicit alignments ever became invalid.
  if (currentAlignments !== null && currentAlignments.length > 0 && !validAlignments(currentAlignments, draft.source, currentTarget)) {
    return noopResult(appliedSegments.length);
  }

  appliedSegments.sort((a, b) => a - b);
  return finishApplied(
    { ...draft, target: currentTarget, alignments: currentAlignments },
    appliedSegments,
    allInvalidated,
    singleSplice,
  );
}
