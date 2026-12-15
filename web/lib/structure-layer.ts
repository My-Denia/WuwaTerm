// Layer 1 of the layered review: deterministic structure checks (Core ADR 0022) as session state of the workbench. Pure and
// browser-safe. A result is kept per segment by the content hashes of its two cores, so it describes exactly the texts it was
// made for and disappears from view when either changes. Nothing here is written to a manuscript, to undo history or to browser
// storage: the state lives in the controller snapshot only.
import { contentHash, segmentInputs, isAmbiguousMention } from './long-review.ts';
import { isHandled, issueStatus } from './semantic-state.js';
import { SEGMENT_LIMIT, alignmentsLeaveGaps, core, guardPairForRequest, pairSegments } from './segmentation.ts';
import { STRUCTURE_LIMITS, structureCheckBatches, structureFindingCovers } from './structure-check.js';
import type { Alignment, Decision, Draft, PairStatus, PairView, Placed, Region, Report, ScalarOffset, SegmentInput, SemanticState, Span } from './workbench-model.ts';
import { scalarOffset } from './workbench-model.ts';

export type StructureRule =
  | 'empty_target' | 'paragraph_count_mismatch' | 'line_count_mismatch' | 'placeholder_missing' | 'placeholder_unexpected'
  | 'tag_unbalanced' | 'number_missing' | 'number_unexpected';
export type StructureSpan = { start: number; end: number; text: string };
export type StructureFinding = { rule_id: StructureRule; source_span: StructureSpan | null; target_span: StructureSpan | null };
export type StructureLayout = { source_paragraphs: number; target_paragraphs: number; source_lines: number; target_lines: number };
/** One segment's answer: findings with core-relative spans, the count Core left out, and the layout counts. */
export type StructureResult = { findings: StructureFinding[]; omitted: number; layout: StructureLayout };
export type StructureState = {
  phase: 'idle' | 'running' | 'done' | 'failed';
  /** Results by `sourceHash:targetHash` of the two cores sent. */
  results: Record<string, StructureResult>;
  /** Segments of the last run that could not be sent (a side over 2,000 scalars or a request over the byte cap). */
  skipped: number;
  checks: string[];
  error: { reason: string; requestId?: string } | null;
};

export const emptyStructure = (): StructureState => ({ phase: 'idle', results: {}, skipped: 0, checks: [], error: null });

/** The pair statuses Layer 1 checks: a ready pair, and an untranslated one (its empty target is the finding). */
const CHECKED: readonly PairStatus[] = ['ready', 'untranslated'];
const keyOf = (sourceHash: string, targetHash: string) => `${sourceHash}:${targetHash}`;

type StructureUnit = {
  index: number;
  key: string;
  source: string;
  target: string;
  sourceStart: ScalarOffset;
  sourceEnd: ScalarOffset;
  targetStart: ScalarOffset;
  targetEnd: ScalarOffset;
  checkable: boolean;
};

function splitOversizedAlignmentUnit(
  unit: Omit<StructureUnit, 'index'>,
  sc: readonly string[],
  tc: readonly string[],
): Omit<StructureUnit, 'index'>[] {
  const sLen = unit.sourceEnd - unit.sourceStart;
  const tLen = unit.targetEnd - unit.targetStart;
  if (sLen <= STRUCTURE_LIMITS.side && tLen <= STRUCTURE_LIMITS.side) return [unit];
  if (sLen === 0 || tLen === 0) return [unit];
  try {
    const unitAlignment: Alignment = {
      source: { start: scalarOffset(0), end: scalarOffset(sLen), text: unit.source },
      target: { start: scalarOffset(0), end: scalarOffset(tLen), text: unit.target },
    };
    const subPairs = pairSegments(unit.source, unit.target, SEGMENT_LIMIT, [unitAlignment]).map(p => guardPairForRequest(p));
    if (!subPairs.length) return [unit];
    return subPairs.map(pair => {
      const sourceStart = scalarOffset(unit.sourceStart + pair.source.core_start);
      const sourceEnd = scalarOffset(unit.sourceStart + pair.source.core_end);
      const targetStart = scalarOffset(unit.targetStart + pair.target.core_start);
      const targetEnd = scalarOffset(unit.targetStart + pair.target.core_end);
      const source = sc.slice(sourceStart, sourceEnd).join('');
      const target = tc.slice(targetStart, targetEnd).join('');
      return {
        key: keyOf(contentHash(source), contentHash(target)),
        source,
        target,
        sourceStart,
        sourceEnd,
        targetStart,
        targetEnd,
        checkable: CHECKED.includes(pair.status) && !!source.trim(),
      };
    });
  } catch {
    return [unit];
  }
}

const unitCache = new WeakMap<Draft, readonly StructureUnit[]>();
const unitBaseCache = new WeakMap<SegmentInput, Omit<StructureUnit, 'index'>>();

/**
 * Layer 1 units of a draft. When complete explicit alignments exist (> 1 entry, no uncovered gaps), each alignment is
 * projected independently: alignments within Core's per-side limit stay separate (so short TM-reused segments are never
 * merged and keep per-segment keys/findings), while any alignment exceeding STRUCTURE_LIMITS.side is split in isolation
 * via pairSegments so oversized paragraphs keep bounded checkable sub-units without swallowing neighboring alignments.
 */
function computeStructureUnits(draft: Draft): StructureUnit[] {
  const alignments = draft.alignments;
  if (alignments && alignments.length > 1) {
    let hasGaps = true;
    try {
      hasGaps = alignmentsLeaveGaps(draft.source, draft.target, alignments);
    } catch {
      hasGaps = true;
    }
    if (!hasGaps) {
      const sc = Array.from(draft.source);
      const tc = Array.from(draft.target);
      const units: Omit<StructureUnit, 'index'>[] = [];
      for (const entry of alignments) {
        const [sCs, sCe] = core(sc, entry.source.start, entry.source.end);
        const sourceText = sc.slice(sCs, sCe).join('');
        let tCs = 0;
        let tCe = 0;
        let targetText = '';
        if (entry.target !== null) {
          const [cs, ce] = core(tc, entry.target.start, entry.target.end);
          tCs = cs;
          tCe = ce;
          targetText = tc.slice(cs, ce).join('');
        }
        const unit: Omit<StructureUnit, 'index'> = {
          key: keyOf(contentHash(sourceText), contentHash(targetText)),
          source: sourceText,
          target: targetText,
          sourceStart: scalarOffset(sCs),
          sourceEnd: scalarOffset(sCe),
          targetStart: scalarOffset(tCs),
          targetEnd: scalarOffset(tCe),
          checkable: !!sourceText.trim(),
        };
        units.push(...splitOversizedAlignmentUnit(unit, sc, tc));
      }
      return units.map((unit, index) => ({ ...unit, index }));
    }
  }
  return segmentInputs(draft).items.map((item, index) => {
    // The unit fields are the item's own; caching them per item object lets an incremental pairing reuse the untouched segments'
    // units instead of rebuilding (and re-trimming) them on every keystroke.
    let base = unitBaseCache.get(item);
    if (!base) {
      base = {
        key: keyOf(item.sourceHash, item.targetHash),
        source: item.sourceCore,
        target: item.targetCore,
        sourceStart: item.range.source_start,
        sourceEnd: item.range.source_end,
        targetStart: item.range.target_start,
        targetEnd: item.range.target_end,
        checkable: CHECKED.includes(item.pair.status) && !!item.sourceCore.trim(),
      };
      unitBaseCache.set(item, base);
    }
    return { ...base, index };
  });
}

function structureUnits(draft: Draft): readonly StructureUnit[] {
  const cached = unitCache.get(draft);
  if (cached) return cached;
  const units = computeStructureUnits(draft);
  unitCache.set(draft, units);
  return units;
}

/**
 * The segments of a draft a structure check sends, with the key its result is stored under. `id` is the request `segment_id`.
 * Projected per alignment via structureUnits so short reused alignments are never merged and oversized alignments keep bounded splits.
 */
export function structureItems(draft: Draft): { id: string; index: number; key: string; source: string; target: string }[] {
  return structureUnits(draft).flatMap(unit => (unit.checkable
    ? [{ id: `s${unit.index}`, index: unit.index, key: unit.key, source: unit.source, target: unit.target }]
    : []));
}

/** The request batches of a draft (structureCheckBatches) and the items behind them. */
export function structurePlan(draft: Draft) {
  const items = structureItems(draft);
  const { batches, skipped } = structureCheckBatches(items.map(({ id, source, target }) => ({ id, source, target })), STRUCTURE_LIMITS.batchBytes);
  return { items, batches, skipped };
}

/** A segment's place in the whole text and its Layer 1 result there (whole-text spans), or `result: null` when it has none. */
export type StructureView = {
  index: number;
  checkable: boolean;
  sourceStart: ScalarOffset;
  sourceEnd: ScalarOffset;
  targetStart: ScalarOffset;
  targetEnd: ScalarOffset;
  result: (Omit<StructureResult, 'findings'> & { findings: (StructureFinding & { source_span: Span | null; target_span: Span | null })[] }) | null;
};

const shift = (span: StructureSpan | null, by: number): Span | null =>
  (span === null ? null : { start: scalarOffset(span.start + by), end: scalarOffset(span.end + by), text: span.text });

/** The Layer 1 view of every segment of the draft under `structure`, in segment order. */
export function structureViews(draft: Draft, structure: StructureState): StructureView[] {
  return structureUnits(draft).map(unit => {
    const stored = structure.results[unit.key];
    return {
      index: unit.index,
      checkable: unit.checkable,
      sourceStart: unit.sourceStart,
      sourceEnd: unit.sourceEnd,
      targetStart: unit.targetStart,
      targetEnd: unit.targetEnd,
      result: stored && unit.checkable ? {
        ...stored,
        findings: stored.findings.map(f => ({
          ...f,
          source_span: shift(f.source_span, unit.sourceStart),
          target_span: shift(f.target_span, unit.targetStart),
        })),
      } : null,
    };
  });
}

/** Counts for the Layer 1 summary: checked segments, segments with a finding, findings shown, findings Core left out, and unchecked ones. */
export function structureSummary(views: readonly StructureView[]) {
  const checked = views.filter(v => v.result !== null);
  return {
    checked: checked.length,
    withFindings: checked.filter(v => v.result!.findings.length > 0 || v.result!.omitted > 0).length,
    findings: checked.reduce((n, v) => n + v.result!.findings.length, 0),
    omitted: checked.reduce((n, v) => n + v.result!.omitted, 0),
    unchecked: views.filter(v => v.checkable && v.result === null).length,
  };
}

/**
 * Whether a Layer 1 finding of the issue's segment already describes it (structureFindingCovers), so the Layer 2 list does not
 * raise the same break twice. Only results for the current cores count, since a view holds no other.
 */
export function coveredByStructure(
  issue: { category: string; source_span: Span | null; target_span: Span | null },
  view: StructureView | null | undefined,
): boolean {
  return !!view?.result && view.result.findings.some(finding => structureFindingCovers(issue, finding));
}

/**
 * A review report without its ambiguous one-character names: the judged findings, and `not_evaluated` coverage lowered by their
 * count, so a summary never counts an unresolved name as a problem (manuscript-v5 SPEC "Reason `ambiguous_mention`").
 */
export function judgedReport(report: Report): { report: Report; ambiguous: Report['findings'] } {
  const ambiguous = report.findings.filter(isAmbiguousMention);
  if (!ambiguous.length) return { report, ambiguous };
  return {
    report: {
      ...report,
      findings: report.findings.filter(f => !isAmbiguousMention(f)),
      coverage: { ...report.coverage, not_evaluated: Math.max(0, report.coverage.not_evaluated - ambiguous.length) },
    },
    ambiguous,
  };
}

/**
 * One semantic issue (layer 2) as the review lists it: its handling status, its segment and position, and `covered` when it is
 * unhandled and a layer 1 finding of its segment already describes it (coveredByStructure), so the list leaves it out and says so.
 */
export type LayerTwoRow = {
  placed: Placed;
  status: string;
  decision: Decision | null;
  reference: Decision | null;
  segment: number | null;
  position: number;
  imported: boolean;
  covered: boolean;
};

/** The layer 2 rows of a session, in text order; the one list the semantic track and the review overview both read. */
export function layerTwoRows(semantic: SemanticState, views: readonly PairView[], layer1: readonly StructureView[]): LayerTwoRow[] {
  const overlaps = (a: Region, b: Region) => a.start < b.end && b.start < a.end;
  const resultById = new Map<string, SemanticState['results'][number]>();
  for (const r of semantic.results) if (!resultById.has(r.id)) resultById.set(r.id, r);
  const resultOf = (p: Placed) => resultById.get(p.resultId);
  // Pair cores and layer 1 ranges partition their texts in order, so the first containing/overlapping view is a binary-search
  // lower bound instead of a scan per placed issue. A caller whose ranges are not monotone falls back to the linear scans, which
  // is exactly the old behaviour then.
  const monotonePairs = (starts: readonly number[], ends: readonly number[]): boolean =>
    starts.every((s, i) => i === 0 || (s >= starts[i - 1] && ends[i] >= ends[i - 1]));
  const lowerBound = (values: readonly number[], target: number, strict: boolean): number => {
    let lo = 0;
    let hi = values.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (strict ? values[mid] <= target : values[mid] < target) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };
  const coreIndexOf = (get: (v: PairView) => Region) => {
    const starts: number[] = [];
    const ends: number[] = [];
    for (const v of views) {
      const c = get(v);
      starts.push(c.start);
      ends.push(c.end);
    }
    return { starts, ends, monotone: monotonePairs(starts, ends) };
  };
  const sourceCoreIndex = coreIndexOf(v => ({ start: v.pair.source.core_start, end: v.pair.source.core_end }));
  const targetCoreIndex = coreIndexOf(v => ({ start: v.pair.target.core_start, end: v.pair.target.core_end }));
  const containedIn = (side: 'source' | 'target', span: Region): PairView | null => {
    const idx = side === 'source' ? sourceCoreIndex : targetCoreIndex;
    if (!idx.monotone) {
      return views.find(v => {
        const c = side === 'source' ? v.pair.source : v.pair.target;
        return c.core_start <= span.start && span.end <= c.core_end;
      }) ?? null;
    }
    const first = lowerBound(idx.ends, span.end, false);
    const last = lowerBound(idx.starts, span.start, true) - 1;
    if (first > last || first >= views.length) return null;
    const v = views[first]!;
    const c = side === 'source' ? v.pair.source : v.pair.target;
    return c.core_start <= span.start && span.end <= c.core_end ? v : null;
  };
  const firstOverlappingSource = (region: Region): PairView | null => {
    if (!sourceCoreIndex.monotone) {
      return views.find(v => overlaps(region, { start: v.pair.source.core_start, end: v.pair.source.core_end })) ?? null;
    }
    const at = lowerBound(sourceCoreIndex.ends, region.start, true);
    if (at >= views.length) return null;
    return sourceCoreIndex.starts[at] < region.end ? views[at]! : null;
  };
  const segmentOf = (p: Placed): PairView | null => {
    const span = p.live.source_span ?? p.live.target_span;
    const found = span ? containedIn(p.live.source_span ? 'source' : 'target', span) : null;
    if (found) return found;
    const result = resultOf(p);
    return result ? firstOverlappingSource(result.region.source) : null;
  };
  const boundariesAligned = layer1.length === views.length
    && layer1.every((l1, i) => {
      const pair = views[i]!.pair;
      return l1.sourceStart === pair.source.core_start
        && l1.sourceEnd === pair.source.core_end
        && l1.targetStart === pair.target.core_start
        && l1.targetEnd === pair.target.core_end;
    });
  const l1SourceStarts = layer1.map(v => v.sourceStart);
  const l1SourceEnds = layer1.map(v => v.sourceEnd);
  const l1TargetStarts = layer1.map(v => v.targetStart);
  const l1TargetEnds = layer1.map(v => v.targetEnd);
  const l1Monotone = monotonePairs(l1SourceStarts, l1SourceEnds) && monotonePairs(l1TargetStarts, l1TargetEnds);
  return semantic.placed.map(p => {
    const info = issueStatus(semantic, p) as { status: string; decision: Decision | null; reference: Decision | null };
    const view = segmentOf(p);
    const segment = view ? view.pair.index : null;
    const position = p.live.source_span?.start ?? p.live.target_span?.start ?? resultOf(p)?.region.source.start ?? 0;
    const issueCheck = { category: p.issue.category, source_span: p.live.source_span, target_span: p.live.target_span };
    let covered = false;
    if (!isHandled(info.status) && segment !== null) {
      if (boundariesAligned) {
        const v = layer1[segment];
        covered = !!v && coveredByStructure(issueCheck, v);
      } else if (l1Monotone) {
        // The overlapping layer 1 units on a side form one contiguous run; only that run can cover the issue.
        const runCovered = (starts: readonly number[], ends: readonly number[], span: Region, extra: (v: StructureView) => boolean): boolean => {
          const lo = lowerBound(ends, span.start, true);
          const hi = lowerBound(starts, span.end, false) - 1;
          for (let i = lo; i <= hi && i < layer1.length; i++) {
            const v = layer1[i]!;
            if (extra(v) && coveredByStructure(issueCheck, v)) return true;
          }
          return false;
        };
        if (p.live.source_span) covered = runCovered(l1SourceStarts, l1SourceEnds, p.live.source_span, () => true);
        else if (p.live.target_span) covered = runCovered(l1TargetStarts, l1TargetEnds, p.live.target_span, v => v.targetEnd > v.targetStart);
        else if (view) covered = runCovered(l1SourceStarts, l1SourceEnds, { start: view.pair.source.core_start, end: view.pair.source.core_end }, () => true);
      } else {
        const matchingLayer1 = layer1.filter(v => {
          if (p.live.source_span) {
            return overlaps(p.live.source_span, { start: v.sourceStart, end: v.sourceEnd });
          }
          if (p.live.target_span) {
            return v.targetEnd > v.targetStart && overlaps(p.live.target_span, { start: v.targetStart, end: v.targetEnd });
          }
          return view !== null && overlaps(
            { start: view.pair.source.core_start, end: view.pair.source.core_end },
            { start: v.sourceStart, end: v.sourceEnd },
          );
        });
        covered = matchingLayer1.some(v => coveredByStructure(issueCheck, v));
      }
    }
    return { placed: p, ...info, segment, position, imported: !!resultOf(p)?.imported, covered };
  }).sort((a, b) => a.position - b.position || a.placed.id.localeCompare(b.placed.id));
}

/** Overview counts of layer 2: listed issues, those still to handle and how many of them are high, medium and low confidence (folded), and covered ones. */
export function layerTwoCounts(rows: readonly LayerTwoRow[]) {
  const listed = rows.filter(r => !r.covered);
  const open = listed.filter(r => !isHandled(r.status) && r.status !== 'stale');
  const by = (confidence: string) => open.filter(r => r.placed.issue.confidence === confidence).length;
  return { listed: listed.length, pending: open.length, high: by('high'), medium: by('medium'), low: by('low'), covered: rows.length - listed.length };
}
