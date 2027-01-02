// Thin async WASM adapter for zero-LLM cross-segment consistency LQA scanning
// and safe deterministic previewed propagation backed by the shared Core Rust
// text kernel (`consistency-lqa-v1`), plus synchronous session
// official-term collision helpers shared by MyTerms UI and termbase CSV import.
// Zero third-party libraries, zero React imports.
import type { RuntimeRecord } from './long-review.ts';
import { projection, project } from './draft-ownership.ts';
import { groupWrites, offsets, replayText } from './ownership.ts';
import {
  wasmLqaPlan,
  wasmLqaScan,
} from './structure-worker-client.ts';
import type { TermbaseDirection, TermbaseEntry } from './termbase.ts';
import {
  HAS_HAN_RE,
  cleanControlText,
  scalarCount,
} from './text-surface-helpers.ts';
import { reviewPairs } from './tm-segment.ts';
import type {
  LqaSkipReason,
  LqaSnapshot,
  RenderingPair,
} from './wasm/index.mjs';
import {
  scalarOffset,
  type Draft,
  type PromptReferenceRecord,
  type ScalarOffset,
  type Snapshot,
  type Span,
  type Splice,
} from './workbench-model.ts';
import { directionOf } from './direction.js';

// ---- Official-term session collision helpers (shared by Consistency LQA & MyTerms UI) ----

export type KnownOfficialTerm = {
  zh: string;
  en: string;
  /** Optional matched surface in a specific direction when distinct from `zh`/`en`. */
  source?: string;
  direction?: TermbaseDirection;
};

export type OfficialTermIndex = {
  byDirection: {
    en: Map<string, KnownOfficialTerm>;
    zh: Map<string, KnownOfficialTerm>;
  };
  terms: readonly KnownOfficialTerm[];
};

export type SessionOfficialTermSources = {
  reports?: readonly Pick<Snapshot, 'direction' | 'report'>[] | null;
  longRecords?: readonly Pick<RuntimeRecord, 'direction' | 'result' | 'report'>[] | null;
  promptReferences?: Iterable<Pick<PromptReferenceRecord, 'references'>>;
  lookupMatches?: readonly { zh: string; en: string }[] | null;
};

const EMPTY_OFFICIAL_INDEX: OfficialTermIndex = {
  byDirection: { en: new Map(), zh: new Map() },
  terms: [],
};

const WHITESPACE_RUN_RE = /\s+/gu;
const MAX_LQA_OFFICIAL_PAIRS = 2000;
const MAX_LQA_TERMS = 2000;

/** Normalizes a source surface for cross-segment grouping (trimmed, collapsed spaces, casefolded). */
export function normalizeSourceKey(text: string): string {
  return cleanControlText(text).trim().replace(WHITESPACE_RUN_RE, ' ').toLowerCase();
}

/** NFKC-normalized lookup key matching Core's `consistency-lqa-v1` official collision gate. */
function collisionKey(surface: string): string {
  return normalizeSourceKey(surface.normalize('NFKC'));
}

function isOfficialTermIndex(value: OfficialTermIndex | readonly KnownOfficialTerm[]): value is OfficialTermIndex {
  return !Array.isArray(value) && typeof value === 'object' && value !== null && 'byDirection' in value;
}

/** Builds a fast O(1) lookup index of known official terms keyed by direction and NFKC casefolded surface. */
export function buildOfficialTermIndex(terms: readonly KnownOfficialTerm[] | null | undefined): OfficialTermIndex {
  if (!terms || terms.length === 0) return EMPTY_OFFICIAL_INDEX;
  const enMap = new Map<string, KnownOfficialTerm>();
  const zhMap = new Map<string, KnownOfficialTerm>();
  const deduped: KnownOfficialTerm[] = [];
  const seenPairs = new Set<string>();

  for (const raw of terms) {
    const zh = cleanControlText(raw.zh ?? '').trim();
    const en = cleanControlText(raw.en ?? '').trim();
    const source = raw.source ? cleanControlText(raw.source).trim() : '';
    if (!zh && !en && !source) continue;
    const term: KnownOfficialTerm = {
      zh,
      en,
      ...(source ? { source } : {}),
      ...(raw.direction ? { direction: raw.direction } : {}),
    };
    const pairKey = `${zh.toLowerCase()}\u0000${en.toLowerCase()}\u0000${source.toLowerCase()}`;
    if (!seenPairs.has(pairKey)) {
      seenPairs.add(pairKey);
      deduped.push(term);
    }
    if (zh) {
      const k = collisionKey(zh);
      const prev = enMap.get(k);
      if (!prev || (!prev.en && en)) enMap.set(k, term);
    }
    if (en) {
      const k = collisionKey(en);
      const prev = zhMap.get(k);
      if (!prev || (!prev.zh && zh)) zhMap.set(k, term);
    }
    if (source && raw.direction) {
      const targetMap = raw.direction === 'en' ? enMap : zhMap;
      const k = collisionKey(source);
      if (!targetMap.has(k)) targetMap.set(k, term);
    }
  }

  return {
    byDirection: { en: enMap, zh: zhMap },
    terms: deduped,
  };
}

/**
 * Extracts known official dictionary terms already present in the current workbench session
 * (term review reports, long-manuscript records, translation `prompt_references` of official kinds,
 * and quick official term lookup results). Sends zero network requests and touches no Core API.
 */
export function collectSessionOfficialTerms(sources: SessionOfficialTermSources): OfficialTermIndex {
  const collected: KnownOfficialTerm[] = [];

  if (sources.reports && sources.reports.length > 0) {
    for (let i = sources.reports.length - 1; i >= 0; i -= 1) {
      const snap = sources.reports[i];
      if (!snap?.report?.findings) continue;
      for (const finding of snap.report.findings) {
        if (!Array.isArray(finding.candidates) || finding.candidates.length === 0) continue;
        for (const cand of finding.candidates) {
          collected.push({ zh: cand.zh, en: cand.en });
        }
        const spanText = finding.source_span?.text?.trim();
        if (spanText) {
          const first = finding.candidates[0]!;
          collected.push({ zh: first.zh, en: first.en, source: spanText, direction: snap.direction });
        }
      }
    }
  }

  if (sources.longRecords && sources.longRecords.length > 0) {
    for (const rec of sources.longRecords) {
      const compactFindings = rec?.result?.findings;
      if (Array.isArray(compactFindings)) {
        for (const finding of compactFindings) {
          if (!Array.isArray(finding.candidates)) continue;
          for (const cand of finding.candidates) {
            collected.push({ zh: cand.zh, en: cand.en });
          }
        }
      }
      const fullFindings = rec?.report?.findings;
      if (Array.isArray(fullFindings)) {
        for (const finding of fullFindings) {
          if (!Array.isArray(finding.candidates) || finding.candidates.length === 0) continue;
          for (const cand of finding.candidates) {
            collected.push({ zh: cand.zh, en: cand.en });
          }
          const spanText = finding.source_span?.text?.trim();
          if (spanText && rec.direction) {
            const first = finding.candidates[0]!;
            collected.push({ zh: first.zh, en: first.en, source: spanText, direction: rec.direction });
          }
        }
      }
    }
  }

  for (const record of sources.promptReferences ?? []) {
    const items = record.references?.items;
    if (!Array.isArray(items)) continue;
    for (const item of items) {
      if (item.kind !== 'locked_term' && item.kind !== 'dictionary_reference') continue;
      const src = item.source?.trim() ?? '';
      let direction: TermbaseDirection | undefined;
      if (src) {
        const lower = src.toLowerCase();
        if (item.zh && lower === item.zh.trim().toLowerCase()) direction = 'en';
        else if (item.en && lower === item.en.trim().toLowerCase()) direction = 'zh';
        else direction = HAS_HAN_RE.test(src) ? 'en' : 'zh';
      }
      collected.push({
        zh: item.zh ?? '',
        en: item.en ?? '',
        ...(src ? { source: src, direction } : {}),
      });
    }
  }

  if (sources.lookupMatches && sources.lookupMatches.length > 0) {
    for (const match of sources.lookupMatches) {
      collected.push({ zh: match.zh, en: match.en });
    }
  }

  return buildOfficialTermIndex(collected);
}

/**
 * Checks whether a personal termbase entry collides with a known official dictionary term
 * for the same direction (NFKC + case-insensitive, matching Core's `consistency-lqa-v1` gate).
 */
export function findOfficialTermCollision(
  entry: Pick<TermbaseEntry, 'source' | 'direction'>,
  officialTerms: OfficialTermIndex | readonly KnownOfficialTerm[] | null | undefined,
): KnownOfficialTerm | null {
  if (!officialTerms) return null;
  const key = collisionKey(entry.source);
  if (!key) return null;
  const index = isOfficialTermIndex(officialTerms) ? officialTerms : buildOfficialTermIndex(officialTerms);
  return index.byDirection[entry.direction].get(key) ?? null;
}

/** Returns the official target rendering for `direction` (`en` -> English, `zh` -> Chinese). */
export function officialTargetForDirection(term: KnownOfficialTerm, direction: TermbaseDirection): string {
  return (direction === 'en' ? term.en : term.zh).trim();
}

// ---- Consistency LQA types ----

export type ConsistencySegment = {
  index: number;
  protected?: boolean;
  source: string;
  target: string;
  sourceStart: ScalarOffset;
  sourceEnd: ScalarOffset;
  targetStart: ScalarOffset;
  targetEnd: ScalarOffset;
};

export type RenderingVariantOccurrence = {
  segmentIndex: number;
  sourceSpan: Span | null;
  targetSpan: Span | null;
};

export type RenderingVariant = {
  key: string;
  display: string;
  count: number;
  segmentIndices: number[];
  occurrences: RenderingVariantOccurrence[];
};

export type SourceInconsistencyIssue = {
  kind: 'source_rendering_inconsistency';
  id: string;
  source: string;
  sourceKey: string;
  variants: RenderingVariant[];
  segmentIndices: number[];
};

export type TermbaseDriftIssue = {
  kind: 'termbase_drift';
  id: string;
  entryId: string;
  source: string;
  rawTarget: string;
  expectedTarget: string;
  entryKind: TermbaseEntry['kind'];
  segmentIndices: number[];
  segments: RenderingVariantOccurrence[];
};

export type ConsistencyIssue = SourceInconsistencyIssue | TermbaseDriftIssue;

export type ConsistencyScanOptions = {
  termbaseEntries?: readonly TermbaseEntry[];
  officialTerms?: OfficialTermIndex | readonly KnownOfficialTerm[] | null;
  signal?: AbortSignal;
};

export type ConsistencyScanResult = {
  readonly reviewed?: PreparedSnapshot;
  issues: ConsistencyIssue[];
  inconsistencies: SourceInconsistencyIssue[];
  termbaseDrifts: TermbaseDriftIssue[];
  scannedSegments: number;
  truncated?: boolean;
};

export type ConsistencyPropagationRequest =
  | {
      kind: 'source_rendering_inconsistency';
      source: string;
      chosenTarget: string;
      segmentIndices?: readonly number[];
    }
  | {
      kind: 'termbase_drift';
      entryId: string;
      source: string;
      rawTarget: string;
      expectedTarget: string;
      entryKind: TermbaseEntry['kind'];
      segmentIndices?: readonly number[];
    };

export type ConsistencySkippedReason =
  | 'missing_segment'
  | LqaSkipReason;

export type ConsistencySkippedSegment = {
  segmentIndex: number;
  reason: ConsistencySkippedReason;
};

export type ConsistencySegmentPatch = {
  segmentIndex: number;
  docSpan: Span;
  replacement: string;
  segment: ConsistencySegment;
};

export type ConsistencyPropagationPlan = {
  patches: ConsistencySegmentPatch[];
  appliedSegments: number[];
  skippedSegments: ConsistencySkippedSegment[];
  truncated?: boolean;
};

export type ConsistencyPropagationResult = {
  reviewIndices: number[];
  applied: number;
  skipped: number;
  appliedSegments: number[];
  skippedSegments: ConsistencySkippedSegment[];
};

// ---- Segment extraction ----

/** A consistency correction may change text. Never compare by paragraph
 * number or apply one occurrence's evidence to an unconfirmed neighbour. */
export function extractConsistencySegments(draft: Draft): ConsistencySegment[] {
  return reviewPairs(draft).flatMap(({ index, sourceSpan: s, targetSpan: t, protected: locked }) => t ? [{
    protected: locked,
    index, source: s.text, target: t.text,
    sourceStart: s.start, sourceEnd: s.end, targetStart: t.start, targetEnd: t.end,
  }] : []);
}

// ---- Snapshot adapter & jump span helpers ----

function segmentSpan(segStart: ScalarOffset, localText: string): Span | null {
  const len = scalarCount(localText);
  if (len <= 0) return null;
  return { start: segStart, end: scalarOffset(segStart + len), text: localText };
}

/** Lightweight editor-jump locator (for highlighting when clicking a segment button). */
function locateJumpSpan(segStart: ScalarOffset, localText: string, needle: string): Span | null {
  const trimmed = needle.trim();
  if (trimmed) {
    const idx = localText.toLowerCase().indexOf(trimmed.toLowerCase());
    if (idx >= 0) {
      const prefixScalars = scalarCount(localText.slice(0, idx));
      const matched = localText.slice(idx, idx + trimmed.length);
      const matchScalars = scalarCount(matched);
      if (matchScalars > 0) {
        return {
          start: scalarOffset(segStart + prefixScalars),
          end: scalarOffset(segStart + prefixScalars + matchScalars),
          text: matched,
        };
      }
    }
  }
  return segmentSpan(segStart, localText);
}

type PreparedSnapshot = {
  revision: object;
  draft: Draft;
  termbaseEntries: ConsistencyScanOptions['termbaseEntries'];
  officialTerms: ConsistencyScanOptions['officialTerms'];
  segments: readonly ConsistencySegment[];
  snapshot: LqaSnapshot;
  sentEntries: Array<{
    entry: TermbaseEntry;
    source: string;
    rawTarget: string;
    expectedTarget: string;
  }>;
};

function prepareReview(
  draft: Draft, options: ConsistencyScanOptions, scan?: ConsistencyScanResult | null,
): PreparedSnapshot {
  const revision = projection(draft).info;
  const prior = scan?.reviewed;
  const { termbaseEntries, officialTerms } = options;
  if (prior && prior.revision === revision && prior.draft === draft
    && prior.termbaseEntries === termbaseEntries && prior.officialTerms === officialTerms) return prior;

  const segments = extractConsistencySegments(draft);
  const direction = directionOf(draft);
  const officialIndex = options.officialTerms
    ? (isOfficialTermIndex(options.officialTerms) ? options.officialTerms : buildOfficialTermIndex(options.officialTerms))
    : EMPTY_OFFICIAL_INDEX;

  const officialPairs: RenderingPair[] = [];
  const seenOfficial = new Set<string>();
  let snapshotTruncated = false;
  const pushOfficial = (src: string, tgt: string) => {
    const s = src.trim();
    const t = tgt.trim();
    if (!s || !t) return;
    const key = `${s.toLowerCase()}\u0000${t.toLowerCase()}`;
    if (seenOfficial.has(key)) return;
    seenOfficial.add(key);
    if (officialPairs.length >= MAX_LQA_OFFICIAL_PAIRS) {
      snapshotTruncated = true;
      return;
    }
    officialPairs.push([s, t]);
  };
  for (const term of officialIndex.terms) {
    const src = direction === 'en' ? term.zh : term.en;
    const tgt = direction === 'en' ? term.en : term.zh;
    if (src && tgt) pushOfficial(src, tgt);
    if (term.source && term.direction === direction) {
      pushOfficial(term.source, tgt || term.source);
    }
  }

  // Deduplicate active personal termbase rules for `direction` (first-entry-wins,
  // matching `lib/termbase-csv.ts`) so the kernel never errors with `duplicate_term`
  // or `invalid_term`; official collision filtering is performed authoritatively by
  // the kernel's NFKC collision gate. Never silently drop entries past the kernel
  // cap: mark `snapshot.truncated = true` so inspection stays explicit and patches
  // fail closed.
  const terms: NonNullable<LqaSnapshot['terms']> = [];
  const sentEntries: PreparedSnapshot['sentEntries'] = [];
  const seenSources = new Set<string>();
  for (const entry of options.termbaseEntries ?? []) {
    if (entry.direction !== direction) continue;
    const source = cleanControlText(entry.source).trim();
    const rawTarget = cleanControlText(entry.target).trim();
    const expectedTarget = entry.kind === 'do_not_translate' ? source : rawTarget;
    if (!source || !expectedTarget) continue;
    const sourceKey = normalizeSourceKey(source);
    if (!sourceKey || seenSources.has(sourceKey)) continue;
    seenSources.add(sourceKey);
    if (terms.length >= MAX_LQA_TERMS) {
      snapshotTruncated = true;
      continue;
    }
    terms.push({
      direction,
      source,
      target: rawTarget || source,
      kind: entry.kind === 'do_not_translate' ? 'do_not_translate' : 'prefer',
    });
    sentEntries.push({ entry, source, rawTarget, expectedTarget });
  }

  return {
    revision, draft, segments, termbaseEntries, officialTerms,
    snapshot: {
      direction,
      segments: segments.map(seg => ({
        source: seg.source,
        target: seg.target,
        ...(seg.protected ? { protected: true } : {}),
      })),
      ...(terms.length > 0 ? { terms } : {}),
      ...(officialPairs.length > 0 ? { official_pairs: officialPairs } : {}),
      ...(snapshotTruncated ? { truncated: true } : {}),
    },
    sentEntries,
  };
}

/** The scan locates the actual speaker or title, even after an
 * unrelated mention of the same word in this translation unit. */
function observedSpan(base: ScalarOffset, text: string, start: number, end: number): Span {
  const at = offsets(text);
  return {
    start: scalarOffset(base + start), end: scalarOffset(base + end),
    text: text.slice(at.unit(start), at.unit(end)),
  };
}

/** Keep exactly the prepared inputs from the scan the user is inspecting. */
export async function scanConsistencyLqa(
  draft: Draft,
  options: ConsistencyScanOptions = {},
): Promise<ConsistencyScanResult> {
  const reviewed = prepareReview(draft, options);
  const { segments, snapshot, sentEntries } = reviewed;
  if (segments.length === 0) {
    return { issues: [], inconsistencies: [], termbaseDrifts: [], scannedSegments: 0, truncated: false };
  }

  const scan = await wasmLqaScan(snapshot, options.signal);
  if (!scan.ok) {
    if (scan.error.code === 'request_limit') {
      return {
        issues: [],
        inconsistencies: [],
        termbaseDrifts: [],
        scannedSegments: segments.length,
        truncated: true,
      };
    }
    throw new Error(`consistency_lqa_scan_failed:${scan.error.code}`);
  }
  const report = scan.data;
  const inconsistencies: SourceInconsistencyIssue[] = [];
  for (const [sourceKey, variantMap] of Object.entries(report.variants)) {
    const entries = Object.entries(variantMap);
    if (entries.length < 2) continue;
    const allSegs = new Set<number>();
    let displaySource = sourceKey;
    let first = Infinity;
    const variants: RenderingVariant[] = [];
    for (const [key, meta] of entries) {
      const seen = new Set<number>();
      const occurrences: RenderingVariantOccurrence[] = [];
      for (const [pos, a, b, x, y] of meta.positions!) {
        const seg = segments[pos]!;
        const sourceSpan = observedSpan(seg.sourceStart, seg.source, a, b);
        if (sourceSpan.start < first) {
          displaySource = sourceSpan.text;
          first = sourceSpan.start;
        }
        seen.add(seg.index);
        allSegs.add(seg.index);
        occurrences.push({
          segmentIndex: seg.index, sourceSpan,
          targetSpan: observedSpan(seg.targetStart, seg.target, x, y),
        });
      }
      variants.push({ key, display: meta.target, count: meta.count, segmentIndices: [...seen], occurrences });
    }

    variants.sort((a, b) => (b.count - a.count) || ((a.segmentIndices[0] ?? 0) - (b.segmentIndices[0] ?? 0)));
    inconsistencies.push({
      kind: 'source_rendering_inconsistency',
      id: `inconsistency:${sourceKey}`,
      source: displaySource,
      sourceKey,
      variants,
      segmentIndices: [...allSegs].sort((a, b) => a - b),
    });
  }
  inconsistencies.sort((a, b) => ((a.segmentIndices[0] ?? 0) - (b.segmentIndices[0] ?? 0)) || a.sourceKey.localeCompare(b.sourceKey));

  // (b) Personal termbase drift on active, non-colliding entries (strict DNT rule from kernel 0.3.0).
  const termbaseDrifts: TermbaseDriftIssue[] = [];
  for (const [idxStr, snapIndices] of Object.entries(report.drifts)) {
    const sent = sentEntries[Number(idxStr)];
    if (!sent || snapIndices.length === 0) continue;
    const drifted: RenderingVariantOccurrence[] = [];
    const segmentIndices: number[] = [];
    for (const snapIdx of snapIndices) {
      const seg = segments[snapIdx];
      if (!seg) continue;
      drifted.push({
        segmentIndex: seg.index,
        sourceSpan: locateJumpSpan(seg.sourceStart, seg.source, sent.source),
        targetSpan: segmentSpan(seg.targetStart, seg.target),
      });
      segmentIndices.push(seg.index);
    }
    if (drifted.length > 0) {
      termbaseDrifts.push({
        kind: 'termbase_drift',
        id: `termbase:${sent.entry.id}`,
        entryId: sent.entry.id,
        source: sent.source,
        rawTarget: sent.rawTarget,
        expectedTarget: sent.expectedTarget,
        entryKind: sent.entry.kind,
        segmentIndices,
        segments: drifted,
      });
    }
  }

  return {
    reviewed,
    issues: [...inconsistencies, ...termbaseDrifts],
    inconsistencies,
    termbaseDrifts,
    scannedSegments: segments.length,
    truncated: report.truncated,
  };
}

/** A stale or absent scan never authorizes reuse of a different manuscript. */
export async function planConsistencyPropagation(
  draft: Draft,
  request: ConsistencyPropagationRequest,
  options: ConsistencyScanOptions = {},
  scan?: ConsistencyScanResult | null,
): Promise<ConsistencyPropagationPlan> {
  const { segments, snapshot, sentEntries } = prepareReview(draft, options, scan);
  if (segments.length === 0) {
    return { patches: [], appliedSegments: [], skippedSegments: [] };
  }

  let source = '';
  let replacement = '';

  if (request.kind === 'source_rendering_inconsistency') {
    source = cleanControlText(request.source).trim();
    replacement = cleanControlText(request.chosenTarget).trim();
    if (!source || !replacement) {
      return { patches: [], appliedSegments: [], skippedSegments: [] };
    }
  } else {
    const live = sentEntries.find(item => item.entry.id === request.entryId);
    if (!live) {
      return { patches: [], appliedSegments: [], skippedSegments: [] };
    }
    const requestedSource = cleanControlText(request.source).trim();
    const requestedRawTarget = cleanControlText(request.rawTarget).trim();
    const requestedExpected = cleanControlText(request.expectedTarget).trim();
    if (
      live.source !== requestedSource
      || live.rawTarget !== requestedRawTarget
      || live.expectedTarget !== requestedExpected
      || live.entry.kind !== request.entryKind
    ) {
      return { patches: [], appliedSegments: [], skippedSegments: [] };
    }
    source = live.source;
    replacement = live.expectedTarget;
  }

  const missingSkipped: ConsistencySkippedSegment[] = [];
  const selectedSnapIndices: number[] = [];
  const explicitSelection = Array.isArray(request.segmentIndices);
  if (explicitSelection) {
    const snapIdxBySegIndex = new Map(segments.map((seg, idx) => [seg.index, idx]));
    for (const segIdx of request.segmentIndices!) {
      const snapIdx = snapIdxBySegIndex.get(segIdx);
      if (snapIdx === undefined) {
        missingSkipped.push({ segmentIndex: segIdx, reason: 'missing_segment' });
      } else {
        selectedSnapIndices.push(snapIdx);
      }
    }
    if (!selectedSnapIndices.length) return { patches: [], appliedSegments: [], skippedSegments: missingSkipped };
  }

  const res = await wasmLqaPlan(
    {
      snapshot,
      source,
      replacement,
      segment_indices: explicitSelection ? selectedSnapIndices : 'matching',
    },
    options.signal,
  );
  if (!res.ok) {
    if (res.error.code === 'request_limit') {
      const skippedSegments: ConsistencySkippedSegment[] = [
        ...missingSkipped,
        ...selectedSnapIndices.map(i => ({ segmentIndex: segments[i]!.index, reason: 'truncated' as const })),
      ].sort((a, b) => a.segmentIndex - b.segmentIndex);
      return { patches: [], appliedSegments: [], skippedSegments, truncated: true };
    }
    throw new Error(`consistency_lqa_plan_failed:${res.error.code}`);
  }
  const data = res.data;
  const patches: ConsistencySegmentPatch[] = [];
  const appliedSegments: number[] = [];
  for (const patch of data.patches) {
    const seg = segments[patch.segment_index];
    if (!seg) continue;
    patches.push({
      segmentIndex: seg.index,
      docSpan: {
        start: scalarOffset(seg.targetStart + patch.start),
        end: scalarOffset(seg.targetStart + patch.end),
        text: patch.expected_slice,
      },
      replacement: patch.replacement,
      segment: seg,
    });
    appliedSegments.push(seg.index);
  }

  const skippedSegments: ConsistencySkippedSegment[] = [...missingSkipped];
  for (const item of data.skipped) {
    if (!explicitSelection && (item.reason === 'already_matches' || item.reason === 'not_applicable')) {
      continue;
    }
    const seg = segments[item.segment_index];
    if (!seg) continue;
    skippedSegments.push({ segmentIndex: seg.index, reason: item.reason });
  }
  skippedSegments.sort((a, b) => a.segmentIndex - b.segmentIndex);

  return { patches, appliedSegments, skippedSegments, truncated: data.truncated };
}

const ISOLATED_SURROGATE_RE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;

/** Apply only the exact set that was previewed, as one undo step. */
export function applyConsistencyPatchesToDraft(
  draft: Draft,
  patches: readonly ConsistencySegmentPatch[],
): { draft: Draft; splices: Splice[]; appliedCount: number; appliedSegments: number[] } {
  const unchanged = { draft, splices: [], appliedCount: 0, appliedSegments: [] };
  if (!patches.length) return unchanged;
  const current = projection(draft);
  const edits = [];
  let previous = current.stats.target_chars;
  for (const { docSpan: { start, end, text }, replacement } of [...patches].sort((a, b) => b.docSpan.start - a.docSpan.start)) {
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || start >= end || end > previous
      || typeof replacement !== 'string' || !replacement.trim() || ISOLATED_SURROGATE_RE.test(replacement)
      || text === replacement || current.session.readSlice('target', start, end) !== text) return unchanged;
    edits.push({ side: 'target' as const, start, end, text: replacement });
    previous = start;
  }
  // Ordinary batch edits consume the caller's ranges without echoing them.
  const ranges = edits.map(({ side, start, end, text }) => ({ side, text,
    from_u16: current.session.scalarToUtf16(side, start), to_u16: current.session.scalarToUtf16(side, end) }));
  groupWrites(current.session);
  const step = current.session.editBatch(edits);
  if (!step.utf16_splices?.length) step.utf16_splices = ranges;
  const next = { ...draft, target: replayText(draft.target, 'target', step), alignments: null };
  project(next, current.session, step, current.restoredProtection);
  return {
    draft: next,
    splices: edits.reverse().map(({ start, end, text }) => ({
      start, oldEnd: end, newEnd: scalarOffset(start + scalarCount(text)),
    })),
    appliedCount: edits.length,
    appliedSegments: patches.map(p => p.segmentIndex).sort((a,b) => a-b),
  };
}
