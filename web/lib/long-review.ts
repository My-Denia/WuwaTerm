// Long-manuscript term review runtime (contracts/manuscript-v3/SPEC.md, limits of contracts/manuscript-v4/SPEC.md, review features
// and gap-tolerant records of contracts/manuscript-v5/SPEC.md): segment
// records, choices, choice history and progress; matching on import, re-check
// planning, realignment, edit reconciliation and the writer's v3/v4 parts. Also the
// per-term grouping of every segment's findings and the single-span edits the term
// view offers. Pure and browser-safe (no fetch, no React). Offsets are Unicode scalar
// indexes. The state is plain JSON data, so undo snapshots and structuredClone keep it.
import { documentOf, sameOwnershipForPairing } from './draft-ownership.ts';
import { offsets, scalarLength } from './editor-coords.ts';
import { MAX_SEGMENTS, REASON_AMBIGUOUS_MENTION, REASON_VALUES_V5, REVIEW_FEATURE_VALUES, mentionId } from './manuscript.js';
import { scalarToUtf16 } from './review-report.js';
import { reviewEdits, sliceEquals } from './semantic-run.js';
import { SEGMENT_LIMIT } from './segmentation.ts';
import { sha256Hex } from './sha256.js';
import {
  CAPABILITY_TARGETED_REPAIR,
  CAPABILITY_TARGETED_REVIEW,
  TARGETED_REPAIR_LIMITS,
  TARGETED_REPAIR_VERSION,
  targetedReviewBatches,
} from './targeted-review.js';
import type {
  Alignment, Basis, ChoiceKind, ChoiceView, Direction, Draft, DraftEditSplices, ManualReason, Pair,
  ReasonValue, RecordStatus, RecordView, Report, Resolution, ScalarOffset, SegmentIndex,
  SegmentInput, SegmentRange, SessionBasis, Span, Verdict,
} from './workbench-model.ts';
import { scalarOffset, segmentIndex } from './workbench-model.ts';
import { directionOf } from './direction.js';

export type { Basis, Direction, DraftEditSplices } from './workbench-model.ts';

export type Candidate = {
  candidate_id: string;
  zh: string;
  en: string;
  category: string;
};

export type CompactFinding = {
  verdict: Verdict;
  source: [ScalarOffset, ScalarOffset];
  target: [ScalarOffset, ScalarOffset] | null;
  candidates: Candidate[];
  candidates_truncated: boolean;
  /** `reason` (one of REASON_VALUES_V5) only on `not_evaluated`, and last: a v4 record, or a v5 one for `ambiguous_mention`. */
  reason?: ReasonValue;
};

export type CompactResult = {
  truncated: boolean;
  evaluated: number;
  not_evaluated: number;
  findings: CompactFinding[];
};

export type Choice = {
  source_span: Span;
  choice: ChoiceKind;
  candidate: Candidate | null;
  offered: string[];
  confirmed: boolean;
};

export type SegmentChoice = Choice;

export type HistoryEntry = {
  source_hash: string;
  source_span: Span;
  choice: ChoiceKind;
  candidate: Candidate | null;
  offered: string[];
};

export type Prior = {
  source_hash: string;
  direction: Direction;
  basis: Basis;
};

/**
 * The SPEC segment record plus:
 * - `report`, the full review-v2 response obtained in this session (null when restored);
 * - `sent`, the key of the resolutions sent with the request that produced `result` (null: unknown, so never current);
 * - `prior`, kept after an in-session target-only edit so the re-check is one request with resolutions;
 * - `features`, the review features (REVIEW_FEATURE_VALUES) the request that produced `result` asked for, sorted; a record read
 *   from a file has the file's `review_features`. A result is reused only under the same features (v5 SPEC "Review features").
 */
export type RuntimeRecord = {
  index: SegmentIndex;
  anchor?: string | null;
  source_hash: string;
  target_hash: string;
  status: RecordStatus;
  direction: Direction | null;
  alignment_input: string | null;
  basis: Basis | null;
  result: CompactResult | null;
  choices: Choice[];
  report: ExpandedReport | null;
  sent: string | null;
  prior: Prior | null;
  features: string[];
};

export type LongState = {
  records: RuntimeRecord[];
  history: HistoryEntry[];
  progress: { current: SegmentIndex | null; completed: SegmentIndex[] };
};

/**
 * `basis` is the session basis: null before the first live response, false when live responses carry no v3 basis. `features` is
 * the sorted review feature set (REVIEW_FEATURE_VALUES) the session asks for: null while the service capabilities are unknown, and
 * an absent value means none.
 */
export type Context = {
  draft: Draft;
  basis: SessionBasis;
  features?: readonly string[] | null;
};

export type SegmentRequest = {
  index: SegmentIndex;
  body: Record<string, unknown>;
  alignmentInput: string;
  sentKey: string;
  withResolutions?: boolean;
  /** The review features to ask for with this request; applyResult stores them with the result. */
  features?: string[];
};

export type ExpandedFinding = {
  id: string;
  verdict: Verdict;
  rule_id: string;
  source_span: Span;
  target_span: Span | null;
  candidates: (Candidate & { sources: unknown[] })[];
  candidates_truncated: boolean;
  reason?: ReasonValue;
};

export type ExpandedReport = {
  request_id: string | null;
  source_revision: string;
  target_revision: string;
  rule_version: string;
  matcher_revision?: string;
  dictionary: Basis['dictionary'];
  coverage: { evaluated: number; not_evaluated: number; rules: string[] };
  findings: ExpandedFinding[];
  truncated: boolean;
};

export type ExportFinding = {
  verdict: Verdict;
  source_span: Span;
  target_span: Span | null;
  candidates: { zh: string; en: string }[];
  candidates_truncated: boolean;
  reason?: ReasonValue;
};

export type ExportSegmentRow = {
  index: SegmentIndex;
  state: 'pending' | 'saved' | 'current' | 'stale';
  stale: boolean;
  truncated: boolean;
  source_start: ScalarOffset;
  source_end: ScalarOffset;
  target_start: ScalarOffset;
  target_end: ScalarOffset;
  report: ExpandedReport | Report;
  findings: ExportFinding[];
};

export const LONG_LIMIT = 2000;
// v4 raised both caps from 32 (manuscript v3) to 128; a result or a record over 32 is written as v4 (lib/manuscript.js writeWorkfile).
export const MAX_SEGMENT_CHOICES = 128;
export const MAX_SEGMENT_FINDINGS = 128;
const RULES = ['review.term_pair', 'review.sentence_meaning'];
const TERM_PAIR = 'review.term_pair';
const HEX = /^[a-f0-9]{64}$/u;
const EMPTY_KEY = '[]';

type TextIndex = ReturnType<typeof offsets>;
const slice = (at: TextIndex, a: number, b: number) => at.text.slice(at.unit(a), at.unit(b));
const hex = (x: unknown): x is string => typeof x === 'string' && HEX.test(x);
const replaceAt = <T>(list: readonly T[], i: number, value: T): T[] => list.map((x, j) => (j === i ? value : x));
const sameSpan = (a: { start: number; end: number }, b: { start: number; end: number }): boolean => a.start === b.start && a.end === b.end;

// ---- key order (SPEC "Segment record", "Segment choice history") ----

const orderSpan = (s: Span): Span => ({ start: s.start, end: s.end, text: s.text });
const orderCandidate = (c: Candidate | null): Candidate | null =>
  (c === null ? null : { candidate_id: c.candidate_id, zh: c.zh, en: c.en, category: c.category });
const orderCandidateStrict = (c: Candidate): Candidate => ({
  candidate_id: c.candidate_id,
  zh: c.zh,
  en: c.en,
  category: c.category,
});
const orderBasis = (b: Basis): Basis => ({
  rule_version: b.rule_version,
  dictionary: {
    schema_version: b.dictionary.schema_version,
    source_commit: b.dictionary.source_commit,
    term_count: b.dictionary.term_count,
    revision: b.dictionary.revision,
  },
  matcher_revision: b.matcher_revision,
});
const orderChoice = (c: Choice): Choice => ({
  source_span: orderSpan(c.source_span),
  choice: c.choice,
  candidate: orderCandidate(c.candidate),
  offered: [...c.offered],
  confirmed: c.confirmed,
});
const historyEntry = (c: Pick<Choice, 'source_span' | 'choice' | 'candidate' | 'offered'>, sourceHash: string): HistoryEntry => ({
  source_hash: sourceHash,
  source_span: orderSpan(c.source_span),
  choice: c.choice,
  candidate: orderCandidate(c.candidate),
  offered: [...c.offered],
});
const orderFinding = (f: CompactFinding): CompactFinding => ({
  verdict: f.verdict,
  source: [...f.source] as [ScalarOffset, ScalarOffset],
  target: f.target === null ? null : ([...f.target] as [ScalarOffset, ScalarOffset]),
  candidates: f.candidates.map(orderCandidateStrict),
  candidates_truncated: f.candidates_truncated,
  ...(Object.hasOwn(f, 'reason') && f.reason !== undefined ? { reason: f.reason } : {}),
});
// `reason` is valid only on not_evaluated and only with a known value (REASON_VALUES_V5); a finding without one has none.
const reasonHolds = (f: { verdict: string; reason?: unknown }): boolean =>
  !Object.hasOwn(f, 'reason') || (f.verdict === 'not_evaluated' && typeof f.reason === 'string' && (REASON_VALUES_V5 as readonly string[]).includes(f.reason));

// ---- review features ----

/** The sorted, known review features of a list (REVIEW_FEATURE_VALUES); anything else is dropped. */
export function reviewFeatureSet(list: readonly unknown[] | null | undefined): string[] {
  return [...new Set((list ?? []).filter((x): x is string => typeof x === 'string' && (REVIEW_FEATURE_VALUES as readonly string[]).includes(x)))].sort();
}
const sameFeatures = (a: readonly string[], b: readonly string[]): boolean => a.length === b.length && a.every((x, i) => x === b[i]);
/**
 * The review features a session asks Core for, from the service capabilities: `ambiguous-mention-v1` when it is listed; null while
 * the capabilities are unknown (v5 SPEC "Review features").
 */
export function sessionReviewFeatures(capabilities: readonly string[] | null | undefined): string[] | null {
  if (capabilities === null || capabilities === undefined) return null;
  return reviewFeatureSet(capabilities);
}
/** The session's features under `ctx`: null while unknown; an absent value is the empty set. */
const sessionFeatures = (ctx: Pick<Context, 'features'>): readonly string[] | null => (ctx.features === undefined ? [] : ctx.features);
/** A finding Core reported under ambiguous-mention-v1: an unsettled one-character name, judged only once the user resolves it. */
export const isAmbiguousMention = (f: { reason?: unknown } | null | undefined): boolean => f?.reason === REASON_AMBIGUOUS_MENTION;
const orderResult = (r: CompactResult): CompactResult => ({
  truncated: r.truncated,
  evaluated: r.evaluated,
  not_evaluated: r.not_evaluated,
  findings: r.findings.map(orderFinding),
});

// ---- pairing, hashes and request inputs ----

/** The native plan respects both the character and confirmed-row limits of a single check. */
export function isLong(draft: Pick<Draft, 'source' | 'target' | 'alignments'>): boolean {
  return (!!draft.source || !!draft.target) && documentOf(draft).info.segmented;
}

type Link = [ScalarOffset, ScalarOffset, ScalarOffset, ScalarOffset];

// Only request verification and the wire-format alignment digest need JS hashing.
export const contentHash = sha256Hex;

/** Only materialise text when a request or the file needs it. The document
 * supplies the applicable spans in local Unicode scalar offsets, already
 * clipped to both cores. Preserve field order for the v3 request digest. */
function requestAlignments(links: Link[] | null, source: string, target: string): Alignment[] | null {
  if (links === null) return null;
  if (!links.length) return [];
  const s = offsets(source);
  const t = offsets(target);
  return links.map(([a, b, x, y]) => ({
    source: { start: a, end: b, text: slice(s, a, b) },
    target: { start: x, end: y, text: slice(t, x, y) },
  }));
}

export function reviewAlignments(draft: Draft): Alignment[] | null {
  return isLong(draft) ? [] : segmentInputs(draft).whole;
}

type Origins = { keys: (string | null)[]; index: Map<string, number> };
type ReviewInputs = { whole: Alignment[] | null; long: boolean; items: SegmentInput[]; version: string };
const infoCache = new WeakMap<object, WeakRef<ReviewInputs>>();
const sentWindows = new WeakMap<object, Origins>();
// Keep just the old bases of user decisions. A lazy page loaded after the
// next edit describes different coordinates, even for a coalesced step.
// Editing can move or discard choices, but only a review action can add one.
const withoutChoices = new WeakSet<RuntimeRecord[]>();
const choiceBases = new WeakMap<object, Map<number, number>>();
export function captureChoiceBases(draft: Draft, long: LongState) {
  if (!long.records.length || withoutChoices.has(long.records)) return;
  const chosen = long.records.filter(r => r.choices.length);
  if (!chosen.length) {
    withoutChoices.add(long.records);
    return;
  }
  const { items } = segmentInputs(draft);
  choiceBases.set(documentOf(draft).revision, new Map(chosen.map(({ index }) => [index, items[index]!.range.source_start])));
}

// Capture the dispatch partition before the first await. Structure checks
// use a different partition of the same session.
export function reviewOrigins(draft: Draft): Origins {
  const doc = documentOf(draft);
  const cached = sentWindows.get(doc.revision);
  if (cached) return cached;
  const session = doc.session;
  session.reviewSlice(0, 0);
  const keys = session.reviewKeys();
  const index = new Map<string, number>();
  keys.forEach((key, i) => { if (key) index.set(key, i); });
  const result = { keys, index };
  sentWindows.set(doc.revision, result);
  return result;
}

/** Project only pages actually read by a check, a view or the writer. The
 * kernel owns partitioning, absolute scalar ranges and both core digests. */
export function segmentInputs(draft: Draft, limit = SEGMENT_LIMIT, merge = true): ReviewInputs {
  const doc = documentOf(draft);
  const cached = merge && infoCache.get(doc.revision)?.deref();
  if (cached) return cached;
  const { total, version } = doc.session.reviewSlice(0, 0, limit, merge);
  const pages: SegmentInput[] = new Array(total);
  const items = new Proxy(pages, {
    get(target, key, receiver) {
      const value = Reflect.get(target, key, receiver);
      if (value !== undefined || typeof key !== 'string') return value;
      const i = Number(key);
      return Number.isInteger(i) && i >= 0 && i < total ? load(i) : undefined;
    },
    has(target, key) {
      return Reflect.has(target, key) || (typeof key === 'string' && Number.isInteger(+key) && +key >= 0 && +key < total);
    },
  });
  const pageSize = 32;
  let sourceIndex: TextIndex | undefined, targetIndex: TextIndex | undefined;
  function load(index: number) {
    const start = index - index % pageSize;
    const session = doc.session;
    const page = session.reviewSlice(start, start + pageSize, limit, merge);
    const hashes = session.reviewHashes(start, page.to);
    let sourceKeys: (string | null)[] | undefined;
    page.pairs.forEach((raw, j) => {
      const pair = raw as Pair;
      const range = {
        source_start: pair.source.core_start, source_end: pair.source.core_end,
        target_start: pair.target.core_start, target_end: pair.target.core_end,
      };
      const [sourceHash, targetHash] = hashes[j]!;
      const within = page.windows?.[j] as Link[] | undefined;
      let source: string | undefined, target: string | undefined;
      let alignments: Alignment[] | null | undefined, input: string | undefined;
      const item: SegmentInput = {
        pair, range, sourceHash, targetHash,
        get sourceKey() {
          sourceKeys ??= doc.session.reviewKeysForRanges(page.pairs.map(({ source: s }) => [[s.core_start, s.core_end], [0, 0]]));
          return sourceKeys[j] ?? null;
        },
        get sourceCore() { return source ??= slice(sourceIndex ??= offsets(draft.source), range.source_start, range.source_end); },
        get targetCore() { return target ??= slice(targetIndex ??= offsets(draft.target), range.target_start, range.target_end); },
        get alignments() {
          return alignments === undefined ? alignments = within ? requestAlignments(within, this.sourceCore, this.targetCore) : null : alignments;
        },
        get alignmentInput() { return input ??= this.alignments === null ? 'automatic' : contentHash(JSON.stringify(this.alignments)); },
        ...(page.reasons[j] ? { manualReason: page.reasons[j] as ManualReason } : {}),
      };
      pages[start + j] = item;
    });
    return pages[index]!;
  }
  let whole: Alignment[] | null | undefined;
  const value = {
    get whole() {
      // Only a short document accepts a whole-text review request.
      if (whole === undefined) {
        const result = doc.query<{ whole: Link[] | null }>({ op: 'review', limit, merge });
        whole = requestAlignments(result.whole, draft.source, draft.target);
      }
      return whole;
    },
    long: doc.stats.segmented, items, version,
  };
  if (merge) infoCache.set(doc.revision, new WeakRef(value));
  return value;
}

// ---- basis and results ----

const boundedText = (x: unknown, max: number): x is string => typeof x === 'string' && x.length > 0 && scalarLength(x) <= max;
const isBasis = (b: unknown): b is Basis => {
  if (!b || typeof b !== 'object') return false;
  const candidate = b as Partial<Basis>;
  const d = candidate.dictionary;
  return candidate.rule_version === 'review-v2'
    && !!d
    && typeof d === 'object'
    && boundedText(d.schema_version, 4096)
    && boundedText(d.source_commit, 4096)
    && Number.isSafeInteger(d.term_count)
    && (d.term_count as number) >= 0
    && hex(d.revision)
    && hex(candidate.matcher_revision);
};

/** The v3 basis of a review-v2 response, or null when any of the six values is missing, null or invalid (fails closed). */
export function basisOfReport(report: unknown): Basis | null {
  if (!report || typeof report !== 'object') return null;
  const rep = report as Record<string, unknown>;
  if (!rep.dictionary || typeof rep.dictionary !== 'object') return null;
  const d = rep.dictionary as Record<string, unknown>;
  const basis = {
    rule_version: rep.rule_version,
    dictionary: { schema_version: d.schema_version, source_commit: d.source_commit, term_count: d.term_count, revision: d.revision },
    matcher_revision: rep.matcher_revision,
  };
  return isBasis(basis) ? basis : null;
}

/** Strict v3 basis equality: both valid and all six values equal (unlike lib/manuscript.js sameBasis). */
export function sameV3Basis(a: unknown, b: unknown): boolean {
  return isBasis(a) && isBasis(b) && a.rule_version === b.rule_version && a.matcher_revision === b.matcher_revision
    && a.dictionary.schema_version === b.dictionary.schema_version && a.dictionary.source_commit === b.dictionary.source_commit
    && a.dictionary.term_count === b.dictionary.term_count && a.dictionary.revision === b.dictionary.revision;
}

/** The two review-v2 coverage rules (SPEC "Compact term result"), compared value by value: a response check, not a serialization. */
const sameRules = (rules: unknown): boolean => Array.isArray(rules) && rules.length === RULES.length && rules.every((rule, i) => rule === RULES[i]);

/**
 * The compact term result of a validated review-v2 response (SPEC "Compact term result"), or null when it cannot be stored: a
 * finding whose rule_id is not review.term_pair, coverage rules other than the review-v2 constant, more than 128 findings or 8
 * candidates, repeated candidate ids, two findings with one source span, or a `reason` on a finding that is not not_evaluated or is
 * not one of REASON_VALUES. A `reason` is kept, last.
 */
export function compactResult(report: Report | null | undefined): CompactResult | null {
  const coverage = report?.coverage;
  if (!report || typeof report.truncated !== 'boolean' || !Array.isArray(report.findings) || report.findings.length > MAX_SEGMENT_FINDINGS || !coverage
    || !Number.isSafeInteger(coverage.evaluated) || coverage.evaluated < 0 || !Number.isSafeInteger(coverage.not_evaluated) || coverage.not_evaluated < 0
    || !sameRules(coverage.rules)) return null;
  const sources = new Set<string>();
  const findings: CompactFinding[] = [];
  for (const f of report.findings) {
    const key = `${f.source_span.start}:${f.source_span.end}`;
    if (f.rule_id !== TERM_PAIR || f.candidates.length > 8 || sources.has(key) || !f.candidates.every(c => hex(c.candidate_id))
      || new Set(f.candidates.map(c => c.candidate_id)).size !== f.candidates.length || !reasonHolds(f)) return null;
    sources.add(key);
    findings.push(orderFinding({
      verdict: f.verdict,
      source: [f.source_span.start, f.source_span.end],
      target: f.target_span ? [f.target_span.start, f.target_span.end] : null,
      candidates: f.candidates,
      candidates_truncated: f.candidates_truncated,
      ...(Object.hasOwn(f, 'reason') && f.reason !== undefined ? { reason: f.reason } : {}),
    }));
  }
  return { truncated: report.truncated, evaluated: coverage.evaluated, not_evaluated: coverage.not_evaluated, findings };
}

/**
 * The review-v2 report rebuilt from a record with a result (SPEC "Compact term result"): request_id null, candidates with
 * `sources: []`, revisions from the hashes, basis fields, the review-v2 coverage rules, finding ids, rule_id and span texts derived
 * from the cores. Key order as the Web BFF returns a live response.
 */
export function expandResult(record: RuntimeRecord, sourceCore: string, targetCore: string): ExpandedReport {
  const s = offsets(sourceCore);
  const t = offsets(targetCore);
  const span = (chars: TextIndex, pair: [ScalarOffset, ScalarOffset]): Span => ({
    start: pair[0],
    end: pair[1],
    text: slice(chars, pair[0], pair[1]),
  });
  const basis = record.basis as Basis;
  const result = record.result as CompactResult;
  return {
    request_id: null,
    source_revision: record.source_hash,
    target_revision: record.target_hash,
    rule_version: basis.rule_version,
    matcher_revision: basis.matcher_revision,
    dictionary: orderBasis(basis).dictionary,
    coverage: { evaluated: result.evaluated, not_evaluated: result.not_evaluated, rules: [...RULES] },
    findings: result.findings.map(f => {
      const sourceSpan = span(s, f.source);
      return {
        id: mentionId(sourceSpan),
        verdict: f.verdict,
        rule_id: TERM_PAIR,
        source_span: sourceSpan,
        target_span: f.target === null ? null : span(t, f.target),
        candidates: f.candidates.map(c => ({ zh: c.zh, en: c.en, category: c.category, candidate_id: c.candidate_id, sources: [] })),
        candidates_truncated: f.candidates_truncated,
        ...(Object.hasOwn(f, 'reason') && f.reason !== undefined ? { reason: f.reason } : {}),
      };
    }),
    truncated: result.truncated,
  };
}

// ---- choices ----

const sameCandidate = (a: Candidate | null | undefined, b: Candidate | null | undefined): boolean =>
  !!a && !!b && a.candidate_id === b.candidate_id && a.zh === b.zh && a.en === b.en && a.category === b.category;
const findingAt = (result: CompactResult | null, span: { start: number; end: number }): CompactFinding | null =>
  result?.findings.find(f => f.source[0] === span.start && f.source[1] === span.end) ?? null;
const offeredOf = (finding: CompactFinding): string[] => finding.candidates.map(c => c.candidate_id).sort();
const unconfirm = (c: Choice): Choice => ({ ...c, confirmed: false });

/** SPEC Runtime step 7: an official_pair needs the identical candidate at its span, a not_a_term the same candidate ids as a set. */
function holds(choice: Choice, result: CompactResult | null): boolean {
  const finding = findingAt(result, choice.source_span);
  if (!finding) return false;
  if (choice.choice === 'official_pair') return finding.candidates.some(c => sameCandidate(c, choice.candidate));
  const ids = offeredOf(finding);
  const offered = [...choice.offered].sort();
  return ids.length === offered.length && ids.every((id, i) => id === offered[i]);
}

const resolutionOf = (c: Choice): Resolution => (c.choice === 'official_pair' && c.candidate !== null
  ? { mention_id: mentionId(c.source_span), choice: c.choice, candidate_id: c.candidate.candidate_id }
  : { mention_id: mentionId(c.source_span), choice: c.choice });
const resolutionsOf = (choices: readonly Choice[]): Resolution[] => choices.filter(c => c.confirmed)
  .sort((a, b) => a.source_span.start - b.source_span.start || a.source_span.end - b.source_span.end).map(resolutionOf);
const choiceKeys = new WeakMap<readonly Choice[], string>();
/**
 * The key of the resolutions a choice list sends (SPEC step 6), memoized per choice list: a record replaces its `choices` array when
 * the choices change and keeps it otherwise (the state is immutable JSON data), while every derived view and the writer ask for this
 * key again, so the sort and the serialization happen once per change.
 */
const choiceKey = (choices: readonly Choice[]): string => {
  const cached = choiceKeys.get(choices);
  if (cached !== undefined) return cached;
  const key = choices.some(c => c.confirmed) ? JSON.stringify(resolutionsOf(choices)) : EMPTY_KEY;
  choiceKeys.set(choices, key);
  return key;
};

// ---- records ----

const BLANK = {
  status: 'pending' as const,
  direction: null,
  alignment_input: null,
  basis: null,
  result: null,
  report: null,
  sent: null,
  features: [] as string[],
};

function pendingRecord(index: number, item: SegmentInput, choices: Choice[] = []): RuntimeRecord {
  return {
    index: segmentIndex(index),
    anchor: item.sourceKey,
    source_hash: item.sourceHash,
    target_hash: item.targetHash,
    ...BLANK,
    choices,
    prior: null,
  };
}

/** Done, both hashes and the direction current, the alignment input current and the confirmed choices those that were sent (step 3). */
function reusable(record: RuntimeRecord, item: SegmentInput, draft: Draft): boolean {
  return record.status === 'done' && !!record.result && record.source_hash === item.sourceHash && record.target_hash === item.targetHash
    && record.direction === directionOf(draft) && record.alignment_input === item.alignmentInput && record.sent === choiceKey(record.choices);
}

// A reusable result is `saved` while the session basis or the session features are unknown, `current` when both match, else stale.
function stateOf(record: RuntimeRecord, item: SegmentInput, ctx: Context): 'pending' | 'saved' | 'current' | 'stale' {
  if (!record.result) return 'pending';
  const features = sessionFeatures(ctx);
  if (reusable(record, item, ctx.draft) && (features === null || sameFeatures(record.features ?? [], features))) {
    if (ctx.basis === null || features === null) return 'saved';
    if (sameV3Basis(record.basis, ctx.basis)) return 'current';
  }
  return 'stale';
}

const withRecord = (long: LongState, index: number, record: RuntimeRecord): LongState => ({
  ...long,
  records: replaceAt(long.records, index, record),
});

export function emptyLong(): LongState {
  return { records: [], history: [], progress: { current: null, completed: [] } };
}

/** An unchecked draft has no per-window state to move or save. Create
 * pending entries on the first check or explicit cursor change only. */
export function withReviewRecords(long: LongState, draft: Draft): LongState {
  if (long.records.length || !isLong(draft)) return long;
  return { ...long, records: segmentInputs(draft).items.map((item, i) => pendingRecord(i, item)) };
}

const fitsCores = (result: CompactResult | null, sourceLength: number, targetLength: number): boolean =>
  result !== null
  && sourceLength >= 1 && sourceLength <= LONG_LIMIT && targetLength >= 1 && targetLength <= LONG_LIMIT
  && result.findings.every(f => f.source[1] <= sourceLength && (f.target === null || f.target[1] <= targetLength));

/**
 * Reopen a manuscript without guessing which of several copies owns a saved decision. A record keeps its
 * result only when both hashes and the direction are current. Any other
 * matched record is pending with its choices unconfirmed. A choice that does not read the same in its new core, and the choices of
 * unused records, move to the end of the history with their record's stored source hash. Never sends anything (step 1).
 */
export function longFromWorkfile(parsed: {
  source: string;
  target: string;
  direction: Direction;
  alignments: Alignment[] | null;
  segments?: readonly (RuntimeRecord & SegmentRange)[];
  segment_choice_history?: readonly HistoryEntry[];
  progress?: { current: number | null; completed: number[] };
  review_features?: readonly string[];
}, givenDraft?: Draft): LongState {
  const fileFeatures = reviewFeatureSet(parsed.review_features);
  const draft: Draft = givenDraft ?? { source: parsed.source, target: parsed.target, direction: parsed.direction, alignments: parsed.alignments };
  const saved = parsed.segments ?? [];
  const history = (parsed.segment_choice_history ?? []).map(e => historyEntry(e, e.source_hash));
  if (!saved.length && !history.length) return emptyLong();
  if (!isLong(draft)) {
    for (const r of saved) for (const c of r.choices) history.push(historyEntry(c, r.source_hash));
    return { records: [], history, progress: { current: null, completed: [] } };
  }
  const { items } = segmentInputs(draft);
  // Historical records predate occurrence ids. Only opening a file may
  // recover them by unique content rather than an editor transaction.
  const { owner, current, completed } = documentOf(draft).query<LongState['progress'] & { owner: (number | null)[] }>({
    op: 'review_map', old: saved.map(r => [r.source_start, r.source_end]),
    new: items.map(({ range: r }) => [r.source_start, r.source_end]),
    ...(parsed.progress ?? { current: null, completed: [] }), edits: [],
    saved: [saved.map(r => r.source_hash), items.map(r => r.sourceHash)],
  });
  const records: RuntimeRecord[] = items.map((item, j) => {
    const k = owner[j];
    const old = k == null ? undefined : saved[k];
    if (!old) return pendingRecord(j, item);
    const choices: Choice[] = [];
    for (const c of old.choices) if (sliceEquals(item.sourceCore, c.source_span)) choices.push(orderChoice(c)); else history.push(historyEntry(c, old.source_hash));
    // A result on a pair that is not ready now is not kept: the record is pending (SPEC "Segment record").
    const keep = old.status !== 'pending' && item.pair.status === 'ready' && old.source_hash === item.sourceHash && old.target_hash === item.targetHash
      && old.direction === directionOf(draft) && old.basis !== null && old.result !== null && fitsCores(old.result, scalarLength(item.sourceCore), scalarLength(item.targetCore));
    if (!keep) return pendingRecord(j, item, choices.map(unconfirm));
    return {
      ...pendingRecord(j, item, choices),
      status: old.status,
      direction: old.direction,
      alignment_input: old.alignment_input,
      basis: orderBasis(old.basis as Basis),
      result: orderResult(old.result as CompactResult),
      sent: old.status === 'done' ? choiceKey(old.choices) : null,
      features: [...fileFeatures],
    };
  });
  const used = new Set(owner);
  saved.forEach((r, k) => { if (!used.has(k)) for (const c of r.choices) history.push(historyEntry(c, r.source_hash)); });
  return { records, history, progress: { current, completed: completed.filter(j => records[j].result) } };
}

const completedSets = new WeakMap<readonly SegmentIndex[], ReadonlySet<SegmentIndex>>();

/** The finished indexes as a set, memoized per completed array (progress arrays are replaced, never mutated). */
const completedSetOf = (completed: readonly SegmentIndex[]): ReadonlySet<SegmentIndex> => {
  let set = completedSets.get(completed);
  if (!set) {
    set = new Set(completed);
    completedSets.set(completed, set);
  }
  return set;
};

// Source cores are ordered and disjoint. Stop at the first possible end,
// including when the span straddles a gap or an empty source window.
function containingWindow(items: SegmentInput[], start: number, end: number) {
  let lo = 0, hi = items.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (items[mid]!.range.source_end < end) lo = mid + 1;
    else hi = mid;
  }
  return items[lo]?.range.source_start <= start ? lo : -1;
}

/** Preserve work on surviving occurrences. A source edit can relocate a
 * surviving choice as unconfirmed. A target edit keeps the prior check for
 * one recheck. Decisions that no longer fit are available in history. */
export function applyReviewEdit(
  long: LongState,
  before: Draft,
  after: Draft,
  splices?: DraftEditSplices,
): LongState {
  if (before === after || (before.source === after.source && before.target === after.target && directionOf(before) === directionOf(after)
    && sameOwnershipForPairing(before, after))) return long;
  const history = [...long.history];
  if (!isLong(after)) {
    if (long.records.length === 0 && long.progress.current === null && long.progress.completed.length === 0) {
      return long;
    }
    for (const r of long.records) for (const c of r.choices) history.push(historyEntry(c, r.source_hash));
    return { records: [], history, progress: { current: null, completed: [] } };
  }
  const doc = documentOf(after);
  const old = long.records;
  const sameDirection = directionOf(before) === directionOf(after);
  const { items } = segmentInputs(after);
  const edits = reviewEdits(before.source, after.source, splices?.source);
  const delta = doc.review;
  const local = delta && !delta.window_structural_change && delta.window_count === old.length
    && delta.window_count === items.length && sameDirection && doc.owner === documentOf(before).owner;
  const changed = local && delta ? delta.changed_windows : null;
  if (changed && !changed.length) return long;

  // A record has no document coordinates. Its source occurrence survives
  // target edits, even if a changed grouping moves it to a different index.
  const records: RuntimeRecord[] = changed ? old.slice() : new Array(items.length);
  const used = new Set<number>();
  const done = completedSetOf(long.progress.completed);
  let current = long.progress.current;
  let completed = long.progress.completed;
  const update = (j: number, k: number | null | undefined) => {
    const item = items[j]!;
    const r = k == null ? undefined : old[k];
    if (!r || r.source_hash !== item.sourceHash || used.has(r.index)) {
      records[j] = pendingRecord(j, item);
      return;
    }
    used.add(r.index);
    const moved = { ...r, index: segmentIndex(j), anchor: item.sourceKey };
    if (!sameDirection) records[j] = pendingRecord(j, item, r.choices.map(unconfirm));
    else if (item.pair.status !== 'ready') {
      records[j] = r.result && r.target_hash === item.targetHash
        ? { ...moved, status: 'stale', choices: r.choices.map(unconfirm) }
        : pendingRecord(j, item, r.choices.map(unconfirm));
    } else if (r.target_hash === item.targetHash) records[j] = moved;
    else {
      const prior = r.result ? { source_hash: r.source_hash, direction: r.direction as Direction, basis: r.basis as Basis } : r.prior;
      records[j] = { ...moved, ...BLANK, target_hash: item.targetHash, prior };
    }
  };
  if (changed) {
    for (const j of changed) update(j, j);
    const invalid = new Set(changed.filter(j => !records[j]!.result || items[j]!.pair.status !== 'ready'));
    if (invalid.size) completed = completed.filter(j => !invalid.has(j));
  } else {
    completed = [];
    const anchors = new Map<string, number>();
    for (const r of old) if (r.anchor) anchors.set(r.anchor, r.index);
    // Independent input drafts have no shared unit namespace. Resolve
    // their correspondence with the same kernel mapping as historical files.
    const independent = old.length && doc.owner !== documentOf(before).owner;
    const location = independent ? doc.query<{ owner: (number | null)[]; current: SegmentIndex | null }>({
      op: 'review_map', edits, ...long.progress,
      old: segmentInputs(before).items.map(({ range: r }) => [r.source_start, r.source_end]),
      new: items.map(({ range: r }) => [r.source_start, r.source_end]),
    }) : null;
    current = location ? location.current : current === null || !items.length ? null : segmentIndex(Math.min(current, items.length - 1));
    for (let j = 0; j < items.length; j++) {
      const item = items[j]!;
      const k = location ? location.owner[j] : (item.sourceKey ? anchors.get(item.sourceKey) : undefined)
        ?? (before.source === after.source && old.length === items.length ? j : null);
      update(j, k);
      if (k != null && sameDirection && used.has(k)) {
        if (k === long.progress.current) current = segmentIndex(j);
        if (done.has(segmentIndex(k)) && records[j]!.result && item.pair.status === 'ready') completed.push(segmentIndex(j));
      }
    }
  }

  // Only choices that lost their window need a scalar projection. Never
  // transport all the window ranges on each keystroke.
  if (withoutChoices.has(old)) withoutChoices.add(records);
  const loose = withoutChoices.has(records) ? [] : (changed ?? old.map(r => r.index)).flatMap(i => {
    const r = old[i]!;
    return used.has(i) ? [] : r.choices.map(choice => ({ r, choice }));
  });
  if (loose.length) {
    const previous = choiceBases.get(documentOf(before).revision);
    const moved = doc.query<[number, number, boolean][]>({
      op: 'review_positions', edits, ranges: loose.map(({ r, choice: { source_span: s } }) => {
        const base = previous?.get(r.index) ?? segmentInputs(before).items[r.index]!.range.source_start;
        return [base + s.start, base + s.end];
      }),
    });
    for (const [i, { r, choice }] of loose.entries()) {
      const [start, end, hit] = moved[i]!;
      const j = hit ? -1 : containingWindow(items, start, end);
      const into = records[j];
      const base = items[j]?.range.source_start;
      const relative = base === undefined ? null : { start: scalarOffset(start - base), end: scalarOffset(end - base), text: choice.source_span.text };
      if (!into || !relative || !sliceEquals(items[j]!.sourceCore, relative) || into.choices.length >= MAX_SEGMENT_CHOICES
        || into.choices.some(x => sameSpan(x.source_span, relative))) history.push(historyEntry(choice, r.source_hash));
      else records[j] = { ...into, choices: [...into.choices, { ...orderChoice(choice), source_span: relative, confirmed: false }] };
    }
  }
  return { records, history, progress: { current, completed } };
}

/** Only the same intact units and the same local request inputs can
 * receive a result. Text equality alone is not an occurrence. */
export function resolveReviewWindow(
  from: Draft, index: number, to: Draft, status: 'ready' | 'untranslated' = 'ready',
): SegmentIndex | null {
  if (directionOf(from) !== directionOf(to)) return null;
  let at: number | undefined = index;
  if (!sameOwnershipForPairing(from, to)) {
    const key = reviewOrigins(from).keys[index];
    at = key ? reviewOrigins(to).index.get(key) : undefined;
  }
  const pair = at === undefined ? null : segmentInputs(to).items[at]?.pair;
  return pair?.status === status ? pair.index : null;
}

/** A review may finish after the undo snapshot was taken. Keep only the
 * check for an intact occurrence, never the later user's decisions. */
export function restoreCheckedWindows(later: LongState, from: Draft, snapshot: LongState, to: Draft): LongState {
  if (later === snapshot || !later.records.some(r => r.status === 'done') || !isLong(to)) return snapshot;
  let records = snapshot.records;
  const sent = reviewOrigins(from);
  const restored = reviewOrigins(to);
  for (const old of later.records) {
    if (old.status !== 'done') continue;
    const key = sent.keys[old.index];
    const found = key && restored.index.get(key);
    const index = typeof found === 'number' ? segmentIndex(found) : null;
    if (index === null || (records.length && records[index]?.status !== 'pending')) continue;
    const choices = records[index]?.choices ?? [];
    const item = segmentInputs(to).items[index];
    if (item.pair.status !== 'ready' || !reusable(old, item, to) || JSON.stringify(choices) !== JSON.stringify(old.choices)) continue;
    if (records === snapshot.records) records = records.length ? [...records] : withReviewRecords(snapshot, to).records;
    records[index] = { ...old, anchor: item.sourceKey, index, choices };
  }
  return records === snapshot.records ? snapshot : { ...snapshot, records };
}

// ---- derived state ----

/**
 * The derived state of a record, which recordView builds its view on: the planners and the probe only need these three, so they do
 * not rebuild a choice view per record on a 500-segment pass.
 */
function recordState(long: LongState, index: number, ctx: Context): { state: 'pending' | 'saved' | 'current' | 'stale'; ready: boolean; needsCheck: boolean } | null {
  const record = long.records[index];
  const item = segmentInputs(ctx.draft).items[index];
  if (!item || (!record && !isLong(ctx.draft))) return null;
  const state = record ? stateOf(record, item, ctx) : 'pending';
  const ready = item.pair.status === 'ready';
  return { state, ready, needsCheck: ready && (state === 'pending' || state === 'stale') };
}

/**
 * Derived view of record `index` under `ctx`: `state` pending (no result), saved (a reuse candidate while the session basis is
 * unknown), current (a reuse candidate under the session basis) or stale (any other result); `ready` (the pair can be sent);
 * `needsCheck`; `finished`; and the choices with `view`: applies (confirmed, record current), needs_reconfirmation (unconfirmed in a
 * record with a result) or waiting (for the next check). null when there is no such record.
 */
export function recordView(long: LongState, index: number, ctx: Context): RecordView | null {
  const record = long.records[index];
  const derived = recordState(long, index, ctx);
  if (!derived) return null;
  const { state } = derived;
  const view = (c: Choice): ChoiceView => (state === 'pending' ? 'waiting' : !c.confirmed ? 'needs_reconfirmation' : state === 'current' ? 'applies' : 'waiting');
  return {
    state,
    ready: derived.ready,
    needsCheck: derived.needsCheck,
    finished: completedSetOf(long.progress.completed).has(segmentIndex(index)),
    choices: (record?.choices ?? []).map(c => ({ ...c, view: view(c) })),
  };
}

/**
 * Target of the live-basis probe (SPEC Runtime step 4): progress.current if it needs a check, else the first segment that does,
 * else progress.current or index 0. When that last pair is not ready, the first ready pair; null when no pair is ready.
 */
export function probeIndex(long: LongState, ctx: Context): SegmentIndex | null {
  const needs = (i: number): boolean => recordState(long, i, ctx)?.needsCheck === true;
  const { current } = long.progress;
  if (current !== null && needs(current)) return current;
  const { items } = segmentInputs(ctx.draft);
  const first = items.findIndex((_, i) => needs(i));
  if (first >= 0) return segmentIndex(first);
  const fallback = current ?? 0;
  if (items[fallback]?.pair.status === 'ready' && long.records[fallback]) return segmentIndex(fallback);
  const ready = items.findIndex((item, i) => item.pair.status === 'ready' && long.records[i]);
  return ready >= 0 ? segmentIndex(ready) : null;
}

/** Plan the pending checks, including the first live-basis probe after opening a file. */
export function termPlan(long: LongState, ctx: Context): {
  due: number;
  saved: number;
  probe: SegmentIndex | null;
  order: SegmentIndex[];
  cost: number;
} {
  const views = segmentInputs(ctx.draft).items.map((_, index) => recordState(long, index, ctx));
  const due: SegmentIndex[] = views.flatMap((view, index) => (view?.needsCheck ? [segmentIndex(index)] : []));
  const saved = views.filter(view => view?.state === 'saved' && view.ready).length;
  const probe = ctx.basis === null && (due.length > 0 || saved > 0) ? probeIndex(long, ctx) : null;
  const order = probe === null ? due : [probe, ...due.filter(index => index !== probe)];
  return { due: due.length, saved, probe, order, cost: order.length };
}

/**
 * SPEC Runtime step 6: one request with resolutions when the source hash, direction and basis of the record's result (or of its
 * `prior` after a target-only edit) equal the current ones under a known session basis; otherwise first a request without.
 */
export function recheckPlan(long: LongState, index: number, ctx: Context): 'with_resolutions' | 'without_resolutions' {
  const record = long.records[index];
  const item = segmentInputs(ctx.draft).items[index];
  const base = record?.result ? { source_hash: record.source_hash, direction: record.direction, basis: record.basis } : record?.prior;
  return base && item && base.source_hash === item.sourceHash && base.direction === directionOf(ctx.draft) && sameV3Basis(base.basis, ctx.basis)
    ? 'with_resolutions' : 'without_resolutions';
}

/**
 * The review-v2 term check for record `index` (SPEC "Segment request"), or null when its pair is not ready. `alignments` is omitted
 * for null manuscript alignments; `[]` is sent as `[]`. Only with `withResolutions` and a known session basis, the confirmed
 * choices go out as resolutions with the four-key resolution_context; with none, both keys are omitted. Pass the returned object
 * to applyResult with the response. The caller adds the `X-WuwaTerm-Matcher-Basis: 1` header.
 */
export function segmentRequest(
  long: LongState,
  index: number,
  ctx: Context,
  { withResolutions = false }: { withResolutions?: boolean } = {},
): SegmentRequest | null {
  const record = long.records[index];
  const item = segmentInputs(ctx.draft).items[index];
  if (!item || item.pair.status !== 'ready' || !isLong(ctx.draft)) return null;
  const body: Record<string, unknown> = { source: item.sourceCore, target: item.targetCore, direction: directionOf(ctx.draft), review_version: 'review-v2' };
  // A request body is the caller's to keep: hand out spans of its own, never the cached input's.
  if (item.alignments !== null) {
    body.alignments = item.alignments.map(entry => ({
      source: { start: entry.source.start, end: entry.source.end, text: entry.source.text },
      target: entry.target === null ? null : { start: entry.target.start, end: entry.target.end, text: entry.target.text },
    }));
  }
  const basis = ctx.basis;
  const resolutions = withResolutions && record && isBasis(basis) ? resolutionsOf(record.choices) : [];
  if (resolutions.length && basis) {
    body.resolutions = resolutions;
    body.resolution_context = {
      source_revision: item.sourceHash,
      rule_version: basis.rule_version,
      dictionary_revision: basis.dictionary.revision,
      matcher_revision: basis.matcher_revision,
    };
  }
  // `withResolutions` records the plan (step 6, first bullet), even when no choice is confirmed and nothing goes out.
  return {
    index: segmentIndex(index),
    body,
    alignmentInput: item.alignmentInput,
    sentKey: resolutions.length === 0 ? EMPTY_KEY : JSON.stringify(resolutions),
    withResolutions: withResolutions && isBasis(basis),
    features: [...(sessionFeatures(ctx) ?? [])],
  };
}

/**
 * Store a validated review-v2 response for `request` (from segmentRequest). Returns `{long, basis, secondRequest, error}`:
 * - `basis`: the new session basis (the response's v3 basis, or false when it has none; unchanged for response_invalid);
 * - `error`: response_invalid (its revisions are not the request's cores), segment_changed (the record, direction or cores moved
 *   on), no_basis or not_storable; with an error nothing is stored and the record keeps what it had, like a failed check;
 * - a record that is current under the response's basis stays as stored (the probe only supplied the basis, step 4);
 * - otherwise the compact result, basis, inputs, full report and `sent` are stored and `prior` cleared. Choices are realigned:
 *   without resolutions by step 7 (a kept choice becomes confirmed); with resolutions a confirmed choice stays confirmed only if
 *   it still holds and an unconfirmed one stays unconfirmed;
 * - `secondRequest`: the confirmed choices now differ from those sent, so one more request with resolutions is due (step 6).
 *   Build it with the returned basis (`{draft, basis: out.basis}`), not the context of the first request, and send at most one
 *   second request per run item.
 */
export function applyResult(
  long: LongState,
  ctx: Context,
  request: SegmentRequest,
  report: Report | Record<string, unknown> | null | undefined,
): {
  long: LongState;
  basis: SessionBasis;
  secondRequest: boolean;
  error: 'response_invalid' | 'segment_changed' | 'no_basis' | 'not_storable' | null;
} {
  const { index, body } = request;
  // Only reuse a native digest for exactly the text that was sent. A moved
  // window or a modified request still needs an independent response check.
  const item = segmentInputs(ctx.draft).items[index];
  const sourceHash = item && body.source === item.sourceCore ? item.sourceHash : contentHash(String(body.source));
  const targetHash = item && body.target === item.targetCore ? item.targetHash : contentHash(String(body.target));
  const repObj = report as Report | null | undefined;
  if (repObj?.source_revision !== sourceHash || repObj?.target_revision !== targetHash) {
    return { long, basis: ctx.basis, secondRequest: false, error: 'response_invalid' };
  }
  long = withReviewRecords(long, ctx.draft);
  const basis = basisOfReport(report);
  const nextBasis: SessionBasis = basis ?? false;
  const out = (
    error: 'segment_changed' | 'no_basis' | 'not_storable' | null,
    next: LongState = long,
    secondRequest = false,
  ) => ({ long: next, basis: nextBasis, secondRequest, error });
  const record = long.records[index];
  if (!record || !item || body.direction !== directionOf(ctx.draft) || item.sourceHash !== sourceHash || item.targetHash !== targetHash
    || record.source_hash !== sourceHash || record.target_hash !== targetHash) return out('segment_changed');
  if (!basis) return out('no_basis');
  const result = compactResult(repObj);
  if (!result) return out('not_storable');
  const features = reviewFeatureSet(request.features);
  if (stateOf(record, item, { draft: ctx.draft, basis, features }) === 'current') return out(null);
  // Step 6, first bullet: a re-check planned with resolutions never confirms a choice that was not, even when none was confirmed.
  // Only the request without resolutions realigns by step 7.
  const withResolutions = request.withResolutions ?? request.sentKey !== EMPTY_KEY;
  const choices = record.choices.map(c => ({ ...c, confirmed: withResolutions ? c.confirmed && holds(c, result) : holds(c, result) }));
  const next: RuntimeRecord = {
    ...record,
    status: 'done',
    direction: directionOf(ctx.draft),
    alignment_input: request.alignmentInput,
    basis,
    result,
    choices,
    report: repObj as ExpandedReport,
    sent: request.sentKey,
    prior: null,
    features,
  };
  return out(null, withRecord(long, index, next), choiceKey(choices) !== request.sentKey);
}

// ---- user actions ----

/**
 * Adopt `candidate` for a finding of record `index`, or mark it not a term (`candidate` null): adds or replaces the choice at the
 * finding's span, confirmed, with `offered` the finding's candidate ids for not_a_term. The record then derives stale until checked
 * again. Errors: finding_missing, candidate_missing, too_many_choices (128 per record).
 */
export function chooseTerm(
  long: LongState,
  { index, finding, candidate }: {
    index: number;
    finding: { source?: readonly ScalarOffset[]; source_span?: Span };
    candidate: Candidate | null;
  },
  ctx: Context,
): { long: LongState; error: 'finding_missing' | 'candidate_missing' | 'too_many_choices' | null } {
  const record = long.records[index];
  const item = segmentInputs(ctx.draft).items[index];
  const start = finding.source ? finding.source[0] : finding.source_span?.start;
  const end = finding.source ? finding.source[1] : finding.source_span?.end;
  if (start === undefined || end === undefined) return { long, error: 'finding_missing' };
  const span = { start: scalarOffset(start), end: scalarOffset(end) };
  const found = record && item ? findingAt(record.result, span) : null;
  if (!record || !item || !found) return { long, error: 'finding_missing' };
  const picked = candidate === null ? null : found.candidates.find(c => sameCandidate(c, candidate)) ?? null;
  if (candidate !== null && !picked) return { long, error: 'candidate_missing' };
  const choice: Choice = {
    source_span: { ...span, text: slice(offsets(item.sourceCore), span.start, span.end) },
    choice: picked ? 'official_pair' : 'not_a_term',
    candidate: orderCandidate(picked),
    offered: picked ? [] : offeredOf(found),
    confirmed: true,
  };
  const at = record.choices.findIndex(c => sameSpan(c.source_span, span));
  if (at < 0 && record.choices.length >= MAX_SEGMENT_CHOICES) return { long, error: 'too_many_choices' };
  const choices = at < 0 ? [...record.choices, choice] : replaceAt(record.choices, at, choice);
  return { long: withRecord(long, index, { ...record, choices }), error: null };
}

const choiceIndex = (record: RuntimeRecord | undefined, { start, end }: { start: number; end: number }): number =>
  record?.choices.findIndex(c => sameSpan(c.source_span, { start, end })) ?? -1;

/**
 * Confirm again a choice that needs reconfirmation (SPEC step 7): a not_a_term takes `offered` from the current finding; an
 * official_pair only while the finding still has its candidate. Errors: finding_missing, candidate_missing.
 */
export function reconfirmChoice(
  long: LongState,
  { index, start, end }: { index: number; start: number; end: number },
): { long: LongState; error: 'finding_missing' | 'candidate_missing' | null } {
  const record = long.records[index];
  const at = choiceIndex(record, { start, end });
  const found = record && at >= 0 ? findingAt(record.result, record.choices[at].source_span) : null;
  if (!record || !found) return { long, error: 'finding_missing' };
  const old = record.choices[at];
  if (old.choice === 'official_pair' && !found.candidates.some(c => sameCandidate(c, old.candidate))) return { long, error: 'candidate_missing' };
  const choice: Choice = { ...old, offered: old.choice === 'not_a_term' ? offeredOf(found) : [], confirmed: true };
  return { long: withRecord(long, index, { ...record, choices: replaceAt(record.choices, at, choice) }), error: null };
}

/** Remove the choice at that span of record `index`. */
export function removeChoice(long: LongState, { index, start, end }: { index: number; start: number; end: number }): LongState {
  const record = long.records[index];
  const at = choiceIndex(record, { start, end });
  return !record || at < 0 ? long : withRecord(long, index, { ...record, choices: record.choices.filter((_, i) => i !== at) });
}

/** Remove history entry `position` (the user frees room before a save). */
export function removeHistoryEntry(long: LongState, position: number): LongState {
  return { ...long, history: long.history.filter((_, i) => i !== position) };
}

/** Whether history entry `entry` could go back into this record: same source hash, the span reads the same, room and no choice there. */
const canTakeHistory = (record: RuntimeRecord, item: SegmentInput, entry: HistoryEntry): boolean =>
  record.source_hash === entry.source_hash && item.sourceHash === entry.source_hash
  && sliceEquals(item.sourceCore, entry.source_span) && record.choices.length < MAX_SEGMENT_CHOICES
  && choiceIndex(record, entry.source_span) < 0;

function restoreTargets(long: LongState, position: number, ctx: Context): SegmentIndex[] {
  const entry = long.history[position];
  if (!entry) return [];
  const { items } = segmentInputs(ctx.draft);
  return long.records.flatMap((r, i) => (items[i] && canTakeHistory(r, items[i], entry) ? [segmentIndex(i)] : []));
}

/**
 * For each history entry, the record index it can be restored into (SPEC step 8), or null. Records are bucketed by the source hash
 * they share with their pair, so one pass over the history does not rescan every record for every entry.
 */
export function restorableHistory(long: LongState, ctx: Context): (SegmentIndex | null)[] {
  const { items } = segmentInputs(ctx.draft);
  const byHash = new Map<string, number[]>();
  long.records.forEach((record, i) => {
    const item = items[i];
    if (!item || record.source_hash !== item.sourceHash) return;
    const bucket = byHash.get(record.source_hash);
    if (bucket) bucket.push(i);
    else byHash.set(record.source_hash, [i]);
  });
  return long.history.map(entry => {
    for (const i of byHash.get(entry.source_hash) ?? []) {
      if (canTakeHistory(long.records[i], items[i], entry)) return segmentIndex(i);
    }
    return null;
  });
}

/**
 * Restore history entry `position` into record `index` as an unconfirmed choice (SPEC step 8) and remove it from the history.
 * Error not_restorable when restorableHistory would not offer that record.
 */
export function restoreHistoryEntry(
  long: LongState,
  position: number,
  index: number,
  ctx: Context,
): { long: LongState; error: 'not_restorable' | null } {
  if (!restoreTargets(long, position, ctx).includes(segmentIndex(index))) return { long, error: 'not_restorable' };
  const entry = long.history[position];
  const record = long.records[index];
  const choice: Choice = {
    source_span: orderSpan(entry.source_span),
    choice: entry.choice,
    candidate: orderCandidate(entry.candidate),
    offered: [...entry.offered],
    confirmed: false,
  };
  const next = withRecord(long, index, { ...record, choices: [...record.choices, choice] });
  return { long: removeHistoryEntry(next, position), error: null };
}

/** The user's segment, or null. */
export function setCurrent(long: LongState, index: number | null): LongState {
  if (index !== null && !long.records[index]) return long;
  return { ...long, progress: { ...long.progress, current: index === null ? null : segmentIndex(index) } };
}

/** Mark or unmark record `index` finished; only a record with a result can be marked. */
export function setFinished(long: LongState, index: number, finished: boolean): LongState {
  const seg = segmentIndex(index);
  const rest = long.progress.completed.filter(i => i !== seg);
  if (finished && !long.records[index]?.result) return long;
  const completed = finished ? [...rest, seg].sort((a, b) => a - b) : rest;
  return { ...long, progress: { ...long.progress, completed } };
}

// ---- writing and export ----

function writeRecord(record: RuntimeRecord | null, item: SegmentInput, index: number, ctx: Context, version: string) {
  const head = {
    index: segmentIndex(index),
    segmentation_version: version,
    ...item.range,
    source_hash: item.sourceHash,
    target_hash: item.targetHash,
  };
  const choices = record?.choices ?? [];
  const live = record?.result && item.pair.status === 'ready' && record.source_hash === item.sourceHash && record.target_hash === item.targetHash
    && record.direction === directionOf(ctx.draft) && record.basis !== null;
  if (!live || !record || !record.result || !record.basis) {
    return { ...head, status: 'pending' as const, direction: null, alignment_input: null, basis: null, result: null, choices: choices.map(c => orderChoice(unconfirm(c))) };
  }
  // Basis null: no live response yet, the stored status stands. A live response without a v3 basis (false) fails closed: stale.
  // Features are not compared with the session's here: the record carries its own, the writer records them in review_features
  // (and writes stale a done record whose features differ from the file's), and a reader compares them with its own session.
  const done = record.status === 'done' && record.alignment_input === item.alignmentInput && record.sent === choiceKey(choices)
    && (ctx.basis === null || (isBasis(ctx.basis) && sameV3Basis(record.basis, ctx.basis)));
  const written = {
    ...head,
    status: (done ? 'done' : 'stale') as 'done' | 'stale',
    direction: record.direction,
    alignment_input: record.alignment_input,
    basis: orderBasis(record.basis),
    result: orderResult(record.result),
    choices: choices.map(orderChoice),
  };
  // Runtime only and not enumerable, so the record keeps the SPEC key set: the manuscript writer reads it to set the file's
  // review_features (lib/manuscript.js withFileFeatures).
  Object.defineProperty(written, 'features', { value: [...(record.features ?? [])], enumerable: false });
  return written;
}

/**
 * The v3 parts for the writer (SPEC "Writing"), keys in SPEC order. Document mode: no segments and progress `{null, []}`, so with
 * an empty history the file stays v1/v2. Long mode: one record per pair; a record without a current result is pending (hashes of
 * the current cores, choices unconfirmed); a done record is written stale when its alignment input, its sent resolutions or (with a
 * known session basis) its basis differ; completed keeps done and stale records only. A file holds 512 records: of more, only those
 * that say something are written, those a person had a hand in first, and the choices of the rest go to the history. Throws
 * long_state_out_of_sync when records holding choices do not line up with the pairs, rather than dropping them.
 */
export function workfileParts(long: LongState, draft: Draft, ctx: { basis: SessionBasis }) {
  const history = long.history.map(e => historyEntry(e, e.source_hash));
  if (!long.records.length || !isLong(draft)) return { segments: [], segment_choice_history: history, progress: { current: null, completed: [] } };
  const { items, version } = segmentInputs(draft);
  if (long.records.length !== items.length && long.records.length > 0) {
    throw Object.assign(new Error('long-mode records do not match the segments'), { code: 'long_state_out_of_sync' });
  }
  const { current } = long.progress;
  const finished = new Set<number>(long.progress.completed);
  const written = items.map((item, i) => writeRecord(long.records[i] ?? null, item, i, { ...ctx, draft }, version));
  let segments = written;
  // Not in the file: some results found no room in it.
  let left: { checks_left_out?: true } = {};
  if (written.length > MAX_SEGMENTS) {
    const worth = (r: typeof written[number]) => (r.index === current ? 4 : r.choices.length ? 3
      : r.status === 'pending' ? 0 : finished.has(r.index) ? 2 : 1);
    const said = written.filter(worth).sort((a, b) => worth(b) - worth(a));
    const kept = new Set(said.slice(0, MAX_SEGMENTS));
    if (said.length > MAX_SEGMENTS) left = { checks_left_out: true };
    segments = written.filter(r => kept.has(r));
    for (const r of written) if (!kept.has(r)) for (const c of r.choices) history.push(historyEntry(c, r.source_hash));
  }
  const at = segments.findIndex(r => r.index === current);
  const progress = {
    current: at < 0 ? null : at,
    completed: segments.flatMap((r, i) => (r.status !== 'pending' && finished.has(r.index) ? [i] : [])),
  };
  segments.forEach((r, i) => { r.index = segmentIndex(i); });
  return { segments, segment_choice_history: history, progress, ...left };
}

/**
 * Rows for the current-result JSON `segment_term_reports` and the Markdown export: every record with a result, in order, with its
 * derived `state`, `stale` (not current), core ranges, the report (the live one, else expandResult) and the findings in whole-text
 * positions.
 */
export function exportSegments(long: LongState, ctx: Context): ExportSegmentRow[] {
  const { items } = segmentInputs(ctx.draft);
  return long.records.flatMap((record, i): ExportSegmentRow[] => {
    const item = items[i];
    if (!record.result || !item) return [];
    const state = stateOf(record, item, ctx);
    const report = record.report ?? expandResult(record, item.sourceCore, item.targetCore);
    // `truncated` and each finding's `candidates_truncated` go with the rows, so an export never reads complete when findings or
    // candidates were left out.
    return [{
      index: segmentIndex(i),
      state,
      stale: state !== 'current',
      truncated: report.truncated === true,
      ...item.range,
      report,
      findings: report.findings.map(f => ({
        verdict: f.verdict,
        source_span: shift(f.source_span, item.range.source_start),
        target_span: f.target_span === null ? null : shift(f.target_span, item.range.target_start),
        candidates: f.candidates.map(c => ({ zh: c.zh, en: c.en })),
        candidates_truncated: f.candidates_truncated === true,
        ...(Object.hasOwn(f, 'reason') && f.reason !== undefined ? { reason: f.reason } : {}),
      })),
    }];
  });
}

// ---- the term view: every segment's findings grouped by term, one occurrence at a time ----

export type TermFindingItem = {
  id?: string;
  verdict: Verdict;
  source_span: Span;
  target_span: Span | null;
  candidates: Candidate[];
  candidates_truncated: boolean;
  reason?: ReasonValue;
};

/**
 * A segment with a result, as termSegments builds it; the finding spans are core-relative, the segment ranges are whole-text.
 */
export type TermSegment = {
  index: SegmentIndex;
  state: 'saved' | 'current' | 'stale';
  source_start: ScalarOffset;
  source_end: ScalarOffset;
  target_start: ScalarOffset;
  target_end: ScalarOffset;
  report: { findings: TermFindingItem[]; truncated: boolean };
  choices: Array<Choice & { view?: ChoiceView }>;
};

export type Snippet = {
  before: string;
  hit: string;
  after: string;
  clippedBefore: boolean;
  clippedAfter: boolean;
};

export type Excerpt = {
  text: string;
  clipped: boolean;
  pairedStart: ScalarOffset | null;
};

export type Rendering = {
  text: string | null;
  count: number;
  kind: 'hit' | 'none' | 'not_evaluated';
};

export type Occurrence = {
  key: string;
  segmentIndex: SegmentIndex;
  segmentNumber: number;
  finding: TermFindingItem;
  docSource: Span;
  docTarget: Span | null;
  coreSource: Span;
  coreTarget: Span | null;
  sourceContext: Snippet | null;
  targetContext: Snippet | null;
  targetExcerpt: Excerpt | null;
  translation: string | null;
  verdict: Verdict;
  reason: ReasonValue | null;
  candidates: Candidate[];
  freshness: 'saved' | 'current' | 'stale';
  choice: (Choice & { view?: ChoiceView }) | null;
  attention: 'settled' | 'conflict' | 'pending' | 'not_evaluated' | 'ok';
};

/**
 * `status` is the one most urgent trait; `inconsistent`, `pendingCount`, `notEvaluatedCount` and `confirmedCount` are all of them: every
 * place is in exactly one of the three counts (`attention` conflict/pending, not_evaluated, settled/ok). `savedCount` says how many of
 * its places come from a saved result that this session has not checked against the live basis yet: they are pending, never settled.
 */
export type TermGroup = {
  key: string;
  surface: string;
  surfaces: string[];
  candidates: Candidate[];
  occurrenceCount: number;
  segments: number[];
  renderings: Rendering[];
  status: 'inconsistent' | 'pending' | 'not_evaluated' | 'confirmed';
  inconsistent: boolean;
  pendingCount: number;
  notEvaluatedCount: number;
  confirmedCount: number;
  savedCount: number;
  unverifiedSegments: number[];
  notEvaluated: number;
  occurrences: Occurrence[];
};

/** A ready segment with no term result (never checked, or edited since), whose source core may hold a term of a group. */
export type UncheckedSegment = { index: SegmentIndex; source: [ScalarOffset, ScalarOffset] };

/** Scalars of context on each side of a hit in a group occurrence. */
export const GROUP_CONTEXT_RADIUS = 36;
const EXCERPT_SCALARS = 96;

/**
 * The segments that hold a term result, in the shape groupTermOccurrences takes: every record with a result (pending ones have none),
 * with its derived freshness (`saved` while the session basis is unknown, `current`, or `stale`), its core ranges, the report (the live
 * one, else the one rebuilt from the record) and its choices with their `view`.
 */
export function termSegments(long: LongState, ctx: Context, views?: readonly { record: RecordView | null }[]): TermSegment[] {
  const { items } = segmentInputs(ctx.draft);
  return long.records.flatMap((record, index): TermSegment[] => {
    const item = items[index];
    if (!record.result || !item) return [];
    const view = views?.[index]?.record ?? recordView(long, index, ctx);
    if (!view) return [];
    // A repeat in another part of the article is no evidence for this
    // occurrence, including when the API had to check a long unit in parts.
    const report = record.report ?? expandResult(record, item.sourceCore, item.targetCore);
    return [{
      index: segmentIndex(index),
      state: view.state === 'pending' ? 'stale' : view.state,
      ...item.range,
      report,
      choices: view.choices,
    }];
  });
}

/** The review badge counts individual unsettled findings. Grouping, spelling
 * variants, contexts and unchecked passages cannot change this count. */
export function openTermPlaces(segments: readonly TermSegment[]): number {
  let count = 0;
  for (const { report, choices, state } of segments) {
    for (const finding of report.findings) {
      if (isAmbiguousMention(finding)) continue;
      const choice = choices.find(c => sameSpan(c.source_span, finding.source_span));
      if (choice ? state !== 'current' || !choice.confirmed : finding.verdict !== 'verified_constraint') count++;
    }
  }
  return count;
}

/**
 * termSegments split for the term view: `judged` keeps every finding but the ambiguous one-character names (`ambiguous_mention`),
 * which go to `ambiguous` on their own. Those are not evaluated and not a problem until the user resolves them, so they stay out of
 * the term groups and their counts and are listed after them.
 */
export function splitAmbiguousSegments(segments: readonly TermSegment[]): { judged: TermSegment[]; ambiguous: TermSegment[] } {
  const judged: TermSegment[] = [];
  const ambiguous: TermSegment[] = [];
  for (const segment of segments) {
    const findings = segment.report.findings;
    const held = findings.filter(isAmbiguousMention);
    judged.push(held.length ? { ...segment, report: { ...segment.report, findings: findings.filter(f => !isAmbiguousMention(f)) } } : segment);
    if (held.length) ambiguous.push({ ...segment, report: { ...segment.report, findings: held } });
  }
  return { judged, ambiguous };
}

/**
 * The ready segments with no term result, in the shape groupTermOccurrences takes as `unchecked`: never checked, or edited since (an edit
 * drops the result), so none of their terms is in a group.
 */
export function uncheckedTermSegments(long: LongState, ctx: Context): UncheckedSegment[] {
  const { items } = segmentInputs(ctx.draft);
  return items.flatMap((item, index): UncheckedSegment[] => {
    return item.pair.status === 'ready' && !long.records[index]?.result ? [{ index: segmentIndex(index), source: [item.range.source_start, item.range.source_end] }] : [];
  });
}

/** One displayed row per spelling (also the Japanese and Korean one where a view shows them), at the place of its first,
 *  with that first row's other fields and every category represented. */
export function summarizeTermCandidates<T extends { zh: string; en: string; category: string; ja?: string | null; ko?: string | null }>(
  candidates: readonly T[],
): (T & { categories: string[] })[] {
  const pairs = new Map<string, T & { categories: string[] }>();
  for (const candidate of candidates) {
    const key = JSON.stringify([candidate.zh, candidate.en, candidate.ja, candidate.ko]);
    let pair = pairs.get(key);
    if (!pair) {
      pair = { ...candidate, categories: [] };
      pairs.set(key, pair);
    }
    if (!pair.categories.includes(candidate.category)) pair.categories.push(candidate.category);
  }
  return [...pairs.values()];
}

const needsAction = (o: Occurrence): boolean => o.attention === 'pending' || o.attention === 'conflict';

function contextOf(at: TextIndex, start: number, end: number, expected: string): Snippet | null {
  if (end > at.length || slice(at, start, end) !== expected) return null;
  const from = Math.max(0, start - GROUP_CONTEXT_RADIUS);
  const to = Math.min(at.length, end + GROUP_CONTEXT_RADIUS);
  return { before: slice(at, from, start), hit: expected, after: slice(at, end, to), clippedBefore: from > 0, clippedAfter: to < at.length };
}
type ReviewedGroup = {
  members: { index: number; key: string; attention: Occurrence['attention']; passage: [ScalarOffset, ScalarOffset] | null }[];
  status: TermGroup['status'];
  pending: number;
  unevaluated: number;
  saved: number;
  unchecked: number[];
};

const shift = (span: Span, by: number): Span => ({
  start: scalarOffset(span.start + by), end: scalarOffset(span.end + by), text: span.text,
});

/** The native document knows which occurrence owns each range. A paired passage
 * can help a reader look for a missing term but can never be a replacement span. */
export function groupTermOccurrences(
  segments: readonly TermSegment[], draft: Draft, unchecked: readonly UncheckedSegment[] = [],
): TermGroup[] {
  const positions = segments.flatMap(seg => seg.report.findings.map(finding => {
    const docSource = shift(finding.source_span, seg.source_start);
    const docTarget = finding.target_span && shift(finding.target_span, seg.target_start);
    const choice = seg.choices.find(c => sameSpan(c.source_span, finding.source_span)) ?? null;
    return { seg, finding, docSource, docTarget, choice };
  }));
  if (!positions.length) return [];
  const english = directionOf(draft) === 'zh';
  const groups = documentOf(draft).query<ReviewedGroup[]>({
    op: 'term_groups', english,
    unchecked: unchecked.map(u => [u.index, u.source]),
    places: positions.map(({ docSource, docTarget, finding, seg, choice }) => ({
      source: [docSource.start, docSource.end],
      target: docTarget && [docTarget.start, docTarget.end],
      verdict: finding.verdict, state: seg.state, confirmed: choice?.confirmed,
      candidates: english && !finding.candidates_truncated
        ? finding.candidates.map(c => [c.candidate_id, c.en]) : undefined,
    })),
  });
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  return groups.map(group => {
    const counts = new Map<string, number>();
    const hits = new Map<string | null, number>();
    const options = new Map<string, Candidate>();
    let notEvaluated = 0;
    const occurrences = group.members.map(({ index, key, attention, passage }): Occurrence => {
      const { seg, finding, docSource, docTarget, choice } = positions[index]!;
      counts.set(docSource.text, (counts.get(docSource.text) ?? 0) + 1);
      const translation = docTarget?.text ?? null;
      if (finding.verdict === 'not_evaluated') notEvaluated++;
      else hits.set(translation, (hits.get(translation) ?? 0) + 1);
      for (const c of finding.candidates) options.set(c.candidate_id, c);
      let targetExcerpt: Excerpt | null = null;
      if (!docTarget) {
        const [a, b] = passage ?? [seg.target_start, seg.target_end];
        const end = Math.min(b, a + EXCERPT_SCALARS);
        const text = slice(target, a, end).trim();
        if (text) targetExcerpt = { text, clipped: b > end, pairedStart: passage?.[0] ?? null };
      }
      return {
        key, attention, segmentIndex: seg.index, segmentNumber: seg.index + 1, finding, docSource, docTarget,
        coreSource: finding.source_span, coreTarget: finding.target_span,
        sourceContext: contextOf(source, docSource.start, docSource.end, docSource.text),
        targetContext: docTarget && contextOf(target, docTarget.start, docTarget.end, docTarget.text),
        targetExcerpt, translation, verdict: finding.verdict, reason: finding.reason ?? null,
        candidates: finding.candidates, freshness: seg.state, choice,
      };
    });
    const surfaces = [...counts.keys()].sort((a, b) => counts.get(b)! - counts.get(a)!);
    const renderings = [...hits].map(([text, count]): Rendering => ({
      text, count, kind: text === null ? 'none' : 'hit',
    })).sort((a, b) => b.count - a.count);
    if (notEvaluated) renderings.push({ text: null, count: notEvaluated, kind: 'not_evaluated' });
    return {
      key: surfaces[0]!, surface: surfaces[0]!, surfaces, candidates: [...options.values()],
      occurrenceCount: occurrences.length, segments: [...new Set(occurrences.map(o => o.segmentNumber))],
      renderings, status: group.status, inconsistent: group.status === 'inconsistent',
      pendingCount: group.pending, notEvaluatedCount: group.unevaluated,
      confirmedCount: occurrences.length - group.pending - group.unevaluated, savedCount: group.saved,
      unverifiedSegments: group.unchecked.map(i => i + 1), notEvaluated, occurrences,
    };
  });
}


export const TERM_GROUP_FILTERS = ['unresolved', 'all', 'inconsistent', 'pending', 'not_evaluated', 'confirmed'] as const;
export type TermGroupFilter = (typeof TERM_GROUP_FILTERS)[number];

// What a status filter shows of one group: `scoped` are its places in the selected segment (all of them without one) and `focus` the
// ones the filter is about; null when the group does not belong under that filter. One rule for the counts and for the list, so a
// count is what appears when it is clicked.
function groupMatch(group: TermGroup, filter: TermGroupFilter, segment: number | null): { scoped: Occurrence[]; focus: Occurrence[] } | null {
  const scoped = segment === null ? group.occurrences : group.occurrences.filter(o => o.segmentIndex === segment);
  if (scoped.length === 0) return null;
  const action = scoped.filter(needsAction);
  if (filter === 'all') return { scoped, focus: scoped };
  // Default actionable view: hide already-confirmed groups and collapse confirmed places inside mixed groups while keeping
  // inconsistent groups with conflicting verified renderings visible so translators can resolve them.
  if (filter === 'unresolved') {
    if (group.status === 'confirmed') return null;
    const unresolved = scoped.filter(o => o.attention !== 'ok' && o.attention !== 'settled');
    if (unresolved.length > 0) return { scoped, focus: unresolved };
    if (group.inconsistent) return { scoped, focus: scoped };
    if (group.unverifiedSegments.length > 0) return { scoped, focus: unresolved };
    return null;
  }
  // The places that make a group inconsistent are the ones that need a decision; when none does, nothing narrows.
  if (filter === 'inconsistent') return group.inconsistent ? { scoped, focus: action.length > 0 ? action : scoped } : null;
  // A group that waits for a check of a segment without a result is pending though none of its places is: its head says so.
  if (filter === 'pending') return action.length > 0 || group.unverifiedSegments.length > 0 ? { scoped, focus: action } : null;
  if (filter === 'not_evaluated') {
    const focus = scoped.filter(o => o.attention === 'not_evaluated');
    return focus.length > 0 ? { scoped, focus } : null;
  }
  return group.status === 'confirmed' ? { scoped, focus: scoped } : null;
}

/**
 * How many groups each status filter shows (the number on its button), for the selected segment (null: all). A group counts under every
 * filter it belongs to: a group with one place to check and four settled ones is under `pending` and under `inconsistent` alike.
 */
export function termGroupCounts(groups: readonly TermGroup[], segment: number | null = null): Record<TermGroupFilter, number> {
  return Object.fromEntries(TERM_GROUP_FILTERS.map(f => [f, groups.filter(g => groupMatch(g, f, segment)).length])) as Record<TermGroupFilter, number>;
}

/**
 * The groups under a status filter, in the groups' order, each with the places to show: the ones the filter is about, or all of its
 * places in the selected segment when the group's key is in `expanded`. `hidden` is how many of the group's places the filter leaves out
 * (the ones a person can open with "show the rest"); `focus` how many it is about.
 */
export function filterTermGroups(
  groups: readonly TermGroup[],
  filter: TermGroupFilter,
  { segment = null, expanded = new Set<string>() }: { segment?: number | null; expanded?: ReadonlySet<string> } = {},
): Array<TermGroup & { focus: number; hidden: number }> {
  return groups.flatMap(g => {
    const match = groupMatch(g, filter, segment);
    if (!match) return [];
    const open = expanded.has(g.key);
    return [{ ...g, occurrences: open ? match.scoped : match.focus, focus: match.focus.length, hidden: match.scoped.length - match.focus.length }];
  });
}

/**
 * Replace exactly one whole-text target span of `target` with `replacement`: the one occurrence the user picked, never every place the
 * same word stands. Returns the new target and the span the replacement now covers, or an error: `span_mismatch` (the target no longer
 * reads `span.text` there), `replacement_invalid` (blank, or not text) or `noop` (it already reads so). The long text has no length
 * cap here; the segment check limits what is sent.
 */
export function spliceTargetSpan(
  target: string,
  span: Span,
  replacement: string,
): { target: string; span: Span; error?: undefined } | { error: 'span_mismatch' | 'replacement_invalid' | 'noop'; target?: undefined; span?: undefined } {
  if (typeof replacement !== 'string' || !replacement.trim() || /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(replacement)) {
    return { error: 'replacement_invalid' };
  }
  const start = scalarToUtf16(target, span.start);
  const end = scalarToUtf16(target, span.end);
  if (start === null || end === null || start > end || target.slice(start, end) !== span.text) return { error: 'span_mismatch' };
  if (span.text === replacement) return { error: 'noop' };
  return {
    target: target.slice(0, start) + replacement + target.slice(end),
    span: { start: span.start, end: scalarOffset(span.start + offsets(replacement).length), text: replacement },
  };
}

/**
 * Revise one segment's translation: the target core `[start, end)` becomes `text`; the layout around it stays. Errors:
 * `core_mismatch` (the target no longer reads `expected` there), `text_blank`, `text_too_long` (more than 2,000 scalars, the size of a
 * checked core) or `noop`.
 */
export function reviseSegmentTarget(
  target: string,
  { start, end }: { start: number; end: number },
  expected: string,
  text: string,
): { target: string; error?: undefined } | { error: 'core_mismatch' | 'text_blank' | 'text_too_long' | 'noop'; target?: undefined } {
  if (typeof text !== 'string' || !text.trim()) return { error: 'text_blank' };
  if (/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u.test(text)) return { error: 'text_blank' };
  if (offsets(text).length > LONG_LIMIT) return { error: 'text_too_long' };
  const chars = offsets(target);
  if (start < 0 || start > end || end > chars.length || slice(chars, start, end) !== expected) return { error: 'core_mismatch' };
  if (text === expected) return { error: 'noop' };
  return { target: slice(chars, 0, start) + text + slice(chars, end, chars.length) };
}

// ---- targeted review (POST /v1/reviews/targets) & repair preview (POST /v1/reviews/repair-preview) ----

export type TargetedReviewReason =
  | 'structure'
  | 'numeric_attribution'
  | 'negation_polarity'
  | 'term_ambiguity'
  | 'extreme_length_ratio';

export type TargetedSegmentFlag = {
  index: SegmentIndex;
  priority: number;
  reasons: TargetedReviewReason[];
  source: Span;
};

/** The request IDs are local to the draft we scanned. Null means checked
 * without a flag. An absent ID has never been checked in this scan. */
export type TargetedReviewState = {
  phase: 'idle' | 'running' | 'done' | 'failed';
  draft: Draft | null;
  results: Record<string, Pick<TargetedSegmentFlag, 'priority' | 'reasons'> | null>;
  error: { reason: string; requestId?: string } | null;
};

export type RepairPreviewRequestBody = {
  repair_version: typeof TARGETED_REPAIR_VERSION;
  segment_id: string;
  source: string;
  target: string;
  direction: Direction;
  edit: {
    target_span: { start: number; end: number; text: string };
    replacement: string;
  };
};

export type RepairPreviewResult = {
  term_effect: string;
  structure_delta: { resolved_rules: string[]; introduced_rules: string[] };
  attribution_cleared: boolean;
  safe_to_apply: boolean;
};

const ISOLATED_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;

export function hasTargetedReviewCapability(capabilities: readonly string[] | null | undefined): boolean {
  return Boolean(capabilities?.includes(CAPABILITY_TARGETED_REVIEW));
}

export function hasTargetedRepairCapability(capabilities: readonly string[] | null | undefined): boolean {
  return Boolean(capabilities?.includes(CAPABILITY_TARGETED_REPAIR));
}

export function emptyTargetedReview(): TargetedReviewState {
  return { phase: 'idle', draft: null, results: {}, error: null };
}

function checkable(item: SegmentInput) {
  const status = item.pair.status;
  return (status === 'ready' || status === 'untranslated') && item.sourceCore.trim() ? status : null;
}

/** Resume a partial scan at the remaining occurrences. Only an explicit
 * recheck of an already complete scan sends checked segments again. */
export function targetedReviewPlan(draft: Draft, previous?: ReturnType<typeof prioritizeTargetedSegments>) {
  const retained = previous?.unchecked ? previous.results : {};
  const items = segmentInputs(draft).items.flatMap((item, index) => (
    retained[`s${index}`] === undefined && checkable(item)
      ? [{ id: `s${index}`, source: item.sourceCore, target: item.targetCore }]
      : []
  ));
  return { draft, retained, items, ...targetedReviewBatches(items, directionOf(draft)) };
}

/** Resolve request IDs through the same native occurrences as model and
 * term checks. Never inherit a result from an identical neighbour. */
export function prioritizeTargetedSegments(draft: Draft, state: TargetedReviewState) {
  const { items } = segmentInputs(draft);
  const flagged: TargetedSegmentFlag[] = [];
  const results: TargetedReviewState['results'] = {};
  // The previous partition is no longer readable after an edit. Resolve
  // its already dispatched keys against the current, checkable windows.
  const previous = state.draft && directionOf(state.draft) === directionOf(draft) ? state.draft : null;
  const same = previous && sameOwnershipForPairing(draft, previous);
  const prior = previous && !same ? reviewOrigins(previous).index : null;
  const keys = prior ? reviewOrigins(draft).keys : [];
  let checked = 0;
  let unchecked = 0;
  items.forEach((item, index) => {
    const status = checkable(item);
    if (!status) return;
    const key = keys[index];
    const sent = same ? index : key ? prior?.get(key) : undefined;
    const hit = sent === undefined ? undefined : state.results[`s${sent}`];
    if (hit === undefined) { unchecked += 1; return; }
    results[`s${index}`] = hit;
    checked += 1;
    if (hit) flagged.push({
      index: item.pair.index,
      ...hit,
      source: { start: item.range.source_start, end: item.range.source_end, text: item.sourceCore },
    });
  });
  flagged.sort((a, b) => a.priority - b.priority || a.index - b.index);
  return { flagged, checked, unchecked, results };
}

/** Narrow a planned segment index list to only the flagged segments, ordered by `(priority, index)`. */
export function focusedTermOrder(
  order: readonly SegmentIndex[],
  flagged: readonly Pick<TargetedSegmentFlag, 'index' | 'priority'>[],
): SegmentIndex[] {
  if (!flagged.length || !order.length) return [];
  const allowed = new Set<number>(order);
  return flagged.filter(item => allowed.has(item.index)).map(item => item.index);
}

/**
 * Build a bounded `POST /v1/reviews/repair-preview` request from a whole-document target span and candidate
 * replacement inside `segmentIdx`. Fails closed before network when the span is stale or exceeds Core limits.
 */
export function buildRepairPreviewRequest(
  draft: Draft,
  segmentIdx: number,
  wholeTargetSpan: Span,
  replacement: string,
): {
  ok: true;
  request: RepairPreviewRequestBody;
} | {
  ok: false;
  error: 'segment_missing' | 'span_outside_segment' | 'span_mismatch' | 'input_too_long' | 'invalid_replacement';
} {
  if (typeof replacement !== 'string' || ISOLATED_SURROGATE.test(replacement)) {
    return { ok: false, error: 'invalid_replacement' };
  }
  const item = segmentInputs(draft).items[segmentIdx];
  if (item?.pair.status !== 'ready') return { ok: false, error: 'segment_missing' };
  const sourceLen = offsets(item.sourceCore).length;
  const targetChars = offsets(item.targetCore);
  if (sourceLen > TARGETED_REPAIR_LIMITS.side || targetChars.length > TARGETED_REPAIR_LIMITS.side) {
    return { ok: false, error: 'input_too_long' };
  }
  const coreStart = wholeTargetSpan.start - item.range.target_start;
  const coreEnd = wholeTargetSpan.end - item.range.target_start;
  if (!Number.isSafeInteger(coreStart) || !Number.isSafeInteger(coreEnd)
    || coreStart < 0 || coreEnd < coreStart || coreEnd > targetChars.length) {
    return { ok: false, error: 'span_outside_segment' };
  }
  if (slice(targetChars, coreStart, coreEnd) !== wholeTargetSpan.text) {
    return { ok: false, error: 'span_mismatch' };
  }
  const replacementLen = offsets(replacement).length;
  if (coreEnd - coreStart > TARGETED_REPAIR_LIMITS.span
    || replacementLen > TARGETED_REPAIR_LIMITS.replacement
    || targetChars.length - (coreEnd - coreStart) + replacementLen > TARGETED_REPAIR_LIMITS.side) {
    return { ok: false, error: 'input_too_long' };
  }
  return {
    ok: true,
    request: {
      repair_version: TARGETED_REPAIR_VERSION,
      segment_id: `s${segmentIdx}`,
      source: item.sourceCore,
      target: item.targetCore,
      direction: directionOf(draft),
      edit: {
        target_span: { start: coreStart, end: coreEnd, text: wholeTargetSpan.text },
        replacement,
      },
    },
  };
}
