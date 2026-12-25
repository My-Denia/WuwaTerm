// Thin async WASM adapter for zero-LLM cross-segment consistency LQA scanning
// and safe deterministic previewed propagation backed by the shared Core Rust
// text kernel (`consistency-lqa-v1`, 0.3.0), plus synchronous session
// official-term collision helpers shared by MyTerms UI and termbase CSV import.
// Zero third-party libraries, zero React imports.
import { segmentInputs, spliceTargetSpan, type RuntimeRecord } from './long-review.ts';
import { remapForSplice, validAlignments } from './manuscript.js';
import { alignmentsLeaveGaps } from './segmentation.ts';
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
import { segmentParagraphs } from './tm-segment.ts';
import type {
  AnchorHarvest,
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
  documentPromptReference?: Pick<PromptReferenceRecord, 'references'> | null;
  segmentPromptReferences?: Readonly<Record<number, Pick<PromptReferenceRecord, 'references'>>> | null;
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

// Mirrors the `consistency-lqa-v1` kernel's word-character class (normalize.rs): ASCII
// alphanumerics plus `-`, `'`, `’`, `_` and the Latin ranges, so an ASCII source term like
// `cat` never matches inside `category` while CJK terms stay plain substrings.
function isKernelWordCode(code: number): boolean {
  return (code >= 0x30 && code <= 0x39)
    || (code >= 0x41 && code <= 0x5a)
    || (code >= 0x61 && code <= 0x7a)
    || code === 0x27 || code === 0x2d || code === 0x5f || code === 0x2019
    || (code >= 0xc0 && code <= 0xd6)
    || (code >= 0xd8 && code <= 0xf6)
    || (code >= 0xf8 && code <= 0x24f)
    || (code >= 0x1e00 && code <= 0x1eff);
}

/** ASCII-only case folding, exactly the kernel's `ascii_case_insensitive` automaton. */
function asciiFold(text: string): string {
  return text.replace(/[A-Z]/gu, c => c.toLowerCase());
}

/**
 * Whether `termSource` actually occurs in `segmentSource`, matching the kernel's
 * `consistency-lqa-v1` source hit rule (scan.rs): the trimmed term matched literally against
 * the raw text, ASCII case-insensitively only (so `CAFÉ` misses `café`, `New  York` misses
 * `New York` and `ｃａｔ` misses `cat`), with word boundaries around word characters (so
 * `cat` misses `category` but matches `cat①`). Collision keys keep their own NFKC rule.
 */
export function sourceTermOccursIn(segmentSource: string, termSource: string): boolean {
  const needle = termSource.trim();
  if (!needle) return false;
  const folded = asciiFold(needle);
  const haystack = asciiFold(segmentSource);
  const startsWord = isKernelWordCode(needle.charCodeAt(0));
  const endsWord = isKernelWordCode(needle.charCodeAt(needle.length - 1));
  for (let from = 0; from + needle.length <= haystack.length; from += 1) {
    const start = haystack.indexOf(folded, from);
    if (start < 0) return false;
    const end = start + needle.length;
    const before = start > 0 ? segmentSource.charCodeAt(start - 1) : -1;
    const after = end < segmentSource.length ? segmentSource.charCodeAt(end) : -1;
    if (!((startsWord && isKernelWordCode(before)) || (endsWord && isKernelWordCode(after)))) return true;
    from = start;
  }
  return false;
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

  const pushPromptRefRecord = (record: Pick<PromptReferenceRecord, 'references'> | null | undefined) => {
    const items = record?.references?.items;
    if (!Array.isArray(items)) return;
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
  };

  pushPromptRefRecord(sources.documentPromptReference);
  if (sources.segmentPromptReferences) {
    for (const key of Object.keys(sources.segmentPromptReferences)) {
      pushPromptRefRecord(sources.segmentPromptReferences[Number(key)]);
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
  source: string;
  target: string;
  sourceStart: ScalarOffset;
  sourceEnd: ScalarOffset;
  targetStart: ScalarOffset;
  targetEnd: ScalarOffset;
};

export type RenderingVariantOccurrence = {
  segmentIndex: number;
  /** Distinct raw rendering surfaces observed in this segment for this variant. */
  surfaces: string[];
  count: number;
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

export type TermbaseDriftSegment = {
  segmentIndex: number;
  sourceSpan: Span | null;
  targetSpan: Span | null;
  observedRenderings: string[];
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
  segments: TermbaseDriftSegment[];
};

export type ConsistencyIssue = SourceInconsistencyIssue | TermbaseDriftIssue;

export type ConsistencyScanOptions = {
  termbaseEntries?: readonly TermbaseEntry[];
  officialTerms?: OfficialTermIndex | readonly KnownOfficialTerm[] | null;
  protectedSegments?: ReadonlySet<number> | null;
  signal?: AbortSignal;
};

export type ConsistencyScanResult = {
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
  oldSurface: string;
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

/**
 * Extracts translated `(source, target)` segments with exact document-level Unicode scalar spans.
 * Preserves 1-to-1 paragraph granularity when paragraphs align (even under the 2,000-char API
 * chunk ceiling) and honors explicit alignments when present.
 */
export function extractConsistencySegments(draft: Draft): ConsistencySegment[] {
  if (!draft.source.trim() || !draft.target.trim()) return [];

  if (!draft.alignments || draft.alignments.length === 0) {
    const sParas = segmentParagraphs(draft.source);
    const tParas = segmentParagraphs(draft.target);
    if (sParas.length > 0 && sParas.length === tParas.length) {
      const out: ConsistencySegment[] = [];
      for (let i = 0; i < sParas.length; i += 1) {
        const sp = sParas[i]!;
        const tp = tParas[i]!;
        if (!sp.text.trim() || !tp.text.trim()) continue;
        out.push({
          index: i,
          source: sp.text,
          target: tp.text,
          sourceStart: sp.coreStart,
          sourceEnd: sp.coreEnd,
          targetStart: tp.coreStart,
          targetEnd: tp.coreEnd,
        });
      }
      return out;
    }
  } else if (
    validAlignments(draft.alignments, draft.source, draft.target)
    && !alignmentsLeaveGaps(draft.source, draft.target, draft.alignments)
  ) {
    const out: ConsistencySegment[] = [];
    for (let i = 0; i < draft.alignments.length; i += 1) {
      const align = draft.alignments[i]!;
      if (!align.target) continue;
      if (!align.source.text.trim() || !align.target.text.trim()) continue;
      out.push({
        index: i,
        source: align.source.text,
        target: align.target.text,
        sourceStart: align.source.start,
        sourceEnd: align.source.end,
        targetStart: align.target.start,
        targetEnd: align.target.end,
      });
    }
    return out;
  }

  const { items } = segmentInputs(draft);
  const out: ConsistencySegment[] = [];
  for (const item of items) {
    if (item.pair.status !== 'ready') continue;
    if (!item.sourceCore.trim() || !item.targetCore.trim()) continue;
    out.push({
      index: item.pair.index,
      source: item.sourceCore,
      target: item.targetCore,
      sourceStart: item.range.source_start,
      sourceEnd: item.range.source_end,
      targetStart: item.range.target_start,
      targetEnd: item.range.target_end,
    });
  }
  return out;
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
  snapshot: LqaSnapshot;
  sentEntries: Array<{
    entry: TermbaseEntry;
    source: string;
    rawTarget: string;
    expectedTarget: string;
  }>;
};

function buildLqaSnapshot(
  segments: readonly ConsistencySegment[],
  direction: TermbaseDirection,
  options: ConsistencyScanOptions,
): PreparedSnapshot {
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
    snapshot: {
      direction,
      segments: segments.map(seg => ({
        source: seg.source,
        target: seg.target,
        ...(options.protectedSegments?.has(seg.index) ? { protected: true } : {}),
      })),
      ...(terms.length > 0 ? { terms } : {}),
      ...(officialPairs.length > 0 ? { official_pairs: officialPairs } : {}),
      ...(snapshotTruncated ? { truncated: true } : {}),
    },
    sentEntries,
  };
}

/** Matches an anchor rendering surface back to the kernel's `variants[sourceKey]` bucket key. */
function matchVariantKey(
  rawTarget: string,
  variantEntries: readonly [string, { target: string; count: number; first_segment: number }][],
): string | null {
  for (const [key, item] of variantEntries) {
    if (item.target === rawTarget) return key;
  }
  const lower = normalizeSourceKey(rawTarget);
  for (const [key, item] of variantEntries) {
    if (normalizeSourceKey(item.target) === lower || key === lower) return key;
  }
  const stripped = lower.replace(/[^\w\u4e00-\u9fff\u2150-\u218f\u2460-\u24ff\u2776-\u2793]+/gu, ' ').replace(WHITESPACE_RUN_RE, ' ').trim();
  if (stripped) {
    for (const [key] of variantEntries) {
      if (key === stripped) return key;
    }
  }
  return null;
}

// ---- Core 0-LLM WASM Consistency Scanner ----

/**
 * Pure 0-LLM scan over already-extracted translated segments, delegated to the
 * shared Core Rust WASM kernel (`consistency-lqa-v1`).
 */
export async function scanConsistencySegments(
  segments: readonly ConsistencySegment[],
  direction: TermbaseDirection,
  options: ConsistencyScanOptions = {},
): Promise<ConsistencyScanResult> {
  if (segments.length === 0) {
    return { issues: [], inconsistencies: [], termbaseDrifts: [], scannedSegments: 0, truncated: false };
  }

  const { snapshot, sentEntries } = buildLqaSnapshot(segments, direction, options);
  const { scan, anchors } = await wasmLqaScan(snapshot, {
    includeAnchorsOnConflict: true,
    signal: options.signal,
  });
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
  const anchorsIncomplete = anchors !== null && (!anchors.ok || anchors.data.length !== segments.length);
  const anchorList: AnchorHarvest[] | null = anchors && anchors.ok && !anchorsIncomplete ? anchors.data : null;

  // (a) Same-source rendering inconsistencies (>= 2 substantively distinct variants).
  const conflictingEntries = Object.entries(report.variants)
    .map(([sourceKey, variantMap]) => [sourceKey, Object.entries(variantMap)] as const)
    .filter(([, variantEntries]) => variantEntries.length >= 2);

  // Index anchor renderings in a single O(N) pass across segments instead of rescanning all segments per conflict.
  const anchorsBySourceKey = new Map<string, Array<{ snapIdx: number; rawSrc: string; rawTgt: string }>>();
  if (anchorList && conflictingEntries.length > 0) {
    const conflictingKeys = new Set(conflictingEntries.map(([sourceKey]) => sourceKey));
    for (let snapIdx = 0; snapIdx < anchorList.length; snapIdx += 1) {
      if (!segments[snapIdx]) continue;
      for (const [rawSrc, rawTgt] of anchorList[snapIdx]!.renderings) {
        const key = normalizeSourceKey(rawSrc);
        if (!conflictingKeys.has(key)) continue;
        let bucket = anchorsBySourceKey.get(key);
        if (!bucket) {
          bucket = [];
          anchorsBySourceKey.set(key, bucket);
        }
        bucket.push({ snapIdx, rawSrc, rawTgt });
      }
    }
  }

  const inconsistencies: SourceInconsistencyIssue[] = [];
  for (const [sourceKey, variantEntries] of conflictingEntries) {
    let sourceDisplay: string | null = null;
    const perVariantSegs = new Map<string, Map<number, { surfaces: string[]; count: number }>>();
    for (const [vKey] of variantEntries) perVariantSegs.set(vKey, new Map());

    const matchedAnchors = anchorsBySourceKey.get(sourceKey);
    if (matchedAnchors) {
      for (const { snapIdx, rawSrc, rawTgt } of matchedAnchors) {
        if (!sourceDisplay) sourceDisplay = rawSrc;
        const vKey = matchVariantKey(rawTgt, variantEntries);
        if (!vKey) continue;
        const segMap = perVariantSegs.get(vKey)!;
        const prev = segMap.get(snapIdx);
        if (prev) {
          prev.count += 1;
          if (!prev.surfaces.includes(rawTgt)) prev.surfaces.push(rawTgt);
        } else {
          segMap.set(snapIdx, { surfaces: [rawTgt], count: 1 });
        }
      }
    }

    const displaySource = sourceDisplay ?? sourceKey;
    const allSegs = new Set<number>();
    const variants: RenderingVariant[] = [];

    for (const [vKey, meta] of variantEntries) {
      const segMap = perVariantSegs.get(vKey)!;
      if (segMap.size === 0 && segments[meta.first_segment]) {
        segMap.set(meta.first_segment, { surfaces: [meta.target], count: meta.count });
      }
      const sorted = [...segMap.entries()].sort((a, b) => a[0] - b[0]);
      const segmentIndices: number[] = [];
      const occurrences: RenderingVariantOccurrence[] = [];
      for (const [snapIdx, rec] of sorted) {
        const seg = segments[snapIdx]!;
        segmentIndices.push(seg.index);
        allSegs.add(seg.index);
        occurrences.push({
          segmentIndex: seg.index,
          surfaces: rec.surfaces,
          count: rec.count,
          sourceSpan: locateJumpSpan(seg.sourceStart, seg.source, displaySource),
          targetSpan: locateJumpSpan(seg.targetStart, seg.target, rec.surfaces[0] ?? meta.target),
        });
      }
      variants.push({
        key: vKey,
        display: meta.target,
        count: meta.count,
        segmentIndices,
        occurrences,
      });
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
    const drifted: TermbaseDriftSegment[] = [];
    const segmentIndices: number[] = [];
    for (const snapIdx of snapIndices) {
      const seg = segments[snapIdx];
      if (!seg) continue;
      drifted.push({
        segmentIndex: seg.index,
        sourceSpan: locateJumpSpan(seg.sourceStart, seg.source, sent.source),
        targetSpan: segmentSpan(seg.targetStart, seg.target),
        observedRenderings: [],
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
    issues: [...inconsistencies, ...termbaseDrifts],
    inconsistencies,
    termbaseDrifts,
    scannedSegments: segments.length,
    truncated: report.truncated || anchorsIncomplete,
  };
}

/**
 * Skip list shown when a personal term collides with an official one: only segments whose
 * source really contains the term, keeping the kernel's reason order (protected before
 * official_collision). Unrelated segments never appear.
 */
export function officialCollisionSkips(
  segments: readonly ConsistencySegment[],
  termSource: string,
  protectedSegments: ReadonlySet<number>,
): ConsistencySkippedSegment[] {
  return segments
    .filter(seg => sourceTermOccursIn(seg.source, termSource))
    .map(seg => ({
      segmentIndex: seg.index,
      reason: protectedSegments.has(seg.index) ? 'protected' as const : 'official_collision' as const,
    }));
}

/** Runs the full 0-LLM cross-segment consistency LQA scan directly on a workbench `Draft`. */
export function scanConsistencyLqa(
  draft: Draft,
  options: ConsistencyScanOptions = {},
): Promise<ConsistencyScanResult> {
  return scanConsistencySegments(extractConsistencySegments(draft), directionOf(draft), options);
}

// ---- Safe Deterministic Propagation ----

/**
 * Computes an exact, deterministic propagation plan on the LIVE draft via the
 * shared Core Rust WASM kernel (`lqa_plan_v1`). Every segment whose old
 * rendering cannot be uniquely and safely located is skipped explicitly.
 */
export async function planConsistencyPropagation(
  draft: Draft,
  request: ConsistencyPropagationRequest,
  options: ConsistencyScanOptions = {},
): Promise<ConsistencyPropagationPlan> {
  return planConsistencyPropagationFromExtraction(draft, extractConsistencySegments(draft), request, options);
}

/** `planConsistencyPropagation` over an extraction already computed for the same immutable draft. */
export async function planConsistencyPropagationFromExtraction(
  draft: Draft,
  segments: readonly ConsistencySegment[],
  request: ConsistencyPropagationRequest,
  options: ConsistencyScanOptions = {},
): Promise<ConsistencyPropagationPlan> {
  if (segments.length === 0) {
    return { patches: [], appliedSegments: [], skippedSegments: [] };
  }

  const { snapshot, sentEntries } = buildLqaSnapshot(segments, directionOf(draft), options);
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

  const snapIdxBySegIndex = new Map<number, number>(segments.map((seg, idx) => [seg.index, idx]));
  const missingSkipped: ConsistencySkippedSegment[] = [];
  const selectedSnapIndices: number[] = [];
  const explicitSelection = Array.isArray(request.segmentIndices);

  if (explicitSelection) {
    for (const segIdx of request.segmentIndices!) {
      const snapIdx = snapIdxBySegIndex.get(segIdx);
      if (snapIdx === undefined) {
        missingSkipped.push({ segmentIndex: segIdx, reason: 'missing_segment' });
      } else {
        selectedSnapIndices.push(snapIdx);
      }
    }
  } else {
    // No explicit selection: only segments whose source really contains the term may reach
    // the kernel. The kernel classifies every submitted segment (official collision before
    // source matching), so unrelated segments would otherwise be reported as collisions.
    for (let i = 0; i < segments.length; i += 1) {
      if (sourceTermOccursIn(segments[i]!.source, source)) selectedSnapIndices.push(i);
    }
  }

  if (selectedSnapIndices.length === 0) {
    return { patches: [], appliedSegments: [], skippedSegments: missingSkipped };
  }

  const res = await wasmLqaPlan(
    {
      snapshot,
      source,
      replacement,
      segment_indices: selectedSnapIndices,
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
      oldSurface: patch.expected_slice,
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
const ANY_SURROGATE_RE = /[\uD800-\uDFFF]/;

/**
 * Applies a set of non-overlapping document-level target patches so earlier
 * offsets remain exact, remapping any explicit alignments along the way.
 * When no explicit alignments are present, resolves scalar offsets and splices
 * the target in a single linear pass instead of copying the full string per patch.
 */
export function applyConsistencyPatchesToDraft(
  draft: Draft,
  patches: readonly ConsistencySegmentPatch[],
): {
  draft: Draft;
  singleSplice: Splice | null;
  appliedCount: number;
  appliedSegments: number[];
} {
  if (patches.length === 0) {
    return { draft, singleSplice: null, appliedCount: 0, appliedSegments: [] };
  }

  if (!draft.alignments?.length) {
    const target = draft.target;
    const bmpOnly = !ANY_SURROGATE_RE.test(target);
    // Reversed first: of two that start together the one given first still wins below.
    const byStartAsc = [...patches].reverse().sort((a, b) => a.docSpan.start - b.docSpan.start);

    type LocatedPatch = {
      patch: ConsistencySegmentPatch;
      startUtf16: number;
      endUtf16: number;
    };
    const valid: LocatedPatch[] = [];
    let cursorUtf16 = 0;
    let cursorScalar = 0;

    const advanceToScalar = (wanted: number): number | null => {
      if (!Number.isSafeInteger(wanted) || wanted < 0) return null;
      if (bmpOnly) return wanted <= target.length ? wanted : null;
      if (wanted < cursorScalar) {
        cursorUtf16 = 0;
        cursorScalar = 0;
      }
      while (cursorScalar < wanted && cursorUtf16 < target.length) {
        const code = target.charCodeAt(cursorUtf16);
        cursorUtf16 += (code >= 0xd800 && code <= 0xdbff && cursorUtf16 + 1 < target.length
          && target.charCodeAt(cursorUtf16 + 1) >= 0xdc00 && target.charCodeAt(cursorUtf16 + 1) <= 0xdfff) ? 2 : 1;
        cursorScalar += 1;
      }
      return cursorScalar === wanted ? cursorUtf16 : null;
    };

    for (const patch of byStartAsc) {
      if (
        typeof patch.replacement !== 'string'
        || !patch.replacement.trim()
        || ISOLATED_SURROGATE_RE.test(patch.replacement)
        || patch.docSpan.text === patch.replacement
      ) {
        continue;
      }
      const startUtf16 = advanceToScalar(patch.docSpan.start);
      const endUtf16 = startUtf16 === null ? null : advanceToScalar(patch.docSpan.end);
      if (
        startUtf16 === null
        || endUtf16 === null
        || startUtf16 > endUtf16
        || target.slice(startUtf16, endUtf16) !== patch.docSpan.text
      ) {
        continue;
      }
      valid.push({ patch, startUtf16, endUtf16 });
    }

    // Preserve right-to-left overlap precedence: the rightmost valid patch wins.
    const acceptedReversed: LocatedPatch[] = [];
    let prevStart = Number.MAX_SAFE_INTEGER;
    for (let i = valid.length - 1; i >= 0; i -= 1) {
      const item = valid[i]!;
      if (item.patch.docSpan.end > prevStart) continue;
      prevStart = item.patch.docSpan.start;
      acceptedReversed.push(item);
    }
    if (acceptedReversed.length === 0) {
      return { draft, singleSplice: null, appliedCount: 0, appliedSegments: [] };
    }

    acceptedReversed.reverse();
    const parts: string[] = [];
    const appliedSegments: number[] = [];
    let lastUtf16 = 0;
    for (const { patch, startUtf16, endUtf16 } of acceptedReversed) {
      parts.push(target.slice(lastUtf16, startUtf16), patch.replacement);
      lastUtf16 = endUtf16;
      appliedSegments.push(patch.segmentIndex);
    }
    parts.push(target.slice(lastUtf16));
    const nextTarget = parts.join('');
    appliedSegments.sort((a, b) => a - b);
    const singleSplice: Splice | null = acceptedReversed.length === 1
      ? {
          start: acceptedReversed[0]!.patch.docSpan.start,
          oldEnd: acceptedReversed[0]!.patch.docSpan.end,
          newEnd: scalarOffset(acceptedReversed[0]!.patch.docSpan.start + scalarCount(acceptedReversed[0]!.patch.replacement)),
        }
      : null;
    return {
      draft: { ...draft, target: nextTarget, alignments: draft.alignments },
      singleSplice,
      appliedCount: appliedSegments.length,
      appliedSegments,
    };
  }

  const ordered = [...patches].sort((a, b) => b.docSpan.start - a.docSpan.start);
  let currentTarget = draft.target;
  let currentAlignments: Draft['alignments'] = draft.alignments;
  const appliedSegments: number[] = [];
  let singleSplice: Splice | null = null;
  let prevStart = Number.MAX_SAFE_INTEGER;

  for (const patch of ordered) {
    if (patch.docSpan.end > prevStart) continue;
    const out = spliceTargetSpan(currentTarget, patch.docSpan, patch.replacement);
    if (out.target === undefined) continue;
    prevStart = patch.docSpan.start;
    currentAlignments = remapForSplice(
      currentAlignments,
      'target',
      draft.source,
      out.target,
      patch.docSpan.start,
      patch.docSpan.end,
      scalarCount(patch.replacement),
    );
    currentTarget = out.target;
    appliedSegments.push(patch.segmentIndex);
    if (appliedSegments.length === 1) {
      singleSplice = {
        start: patch.docSpan.start,
        oldEnd: patch.docSpan.end,
        newEnd: out.span.end,
      };
    } else {
      singleSplice = null;
    }
  }

  if (appliedSegments.length === 0) {
    return { draft, singleSplice: null, appliedCount: 0, appliedSegments: [] };
  }

  appliedSegments.sort((a, b) => a - b);
  return {
    draft: { ...draft, target: currentTarget, alignments: currentAlignments },
    singleSplice,
    appliedCount: appliedSegments.length,
    appliedSegments,
  };
}
