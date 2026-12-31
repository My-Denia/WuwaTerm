// Personal translation memory (ADR 0023). Only the adapters own the clock,
// storage and UI diagnostics. The verified editor module owns portable rules.
import { editorKernel } from './structure-worker-client.ts';

export const TM_FORMAT = 'wuwaterm-tm-v1';
export const TM_SCHEMA_VERSION = 1;
export const TM_ORIGIN_HUMAN = 'human_confirmed';
export const TM_ORIGIN_IMPORTED = 'imported_confirmed';
export type TmDirection = 'en' | 'zh';
export type TmOrigin = typeof TM_ORIGIN_HUMAN | typeof TM_ORIGIN_IMPORTED;

export const MAX_TM_ENTRIES = 10_000;
export const MAX_TM_BYTES = 8 * 1_048_576;
export const TM_LIMITS = Object.freeze({
  source: Object.freeze({ min: 1, max: 2_000 }),
  target: Object.freeze({ min: 1, max: 2_000 }),
  note: Object.freeze({ min: 0, max: 160 }),
  revision: Object.freeze({ min: 1, max: 128 }),
});

export const TM_MATCH_CONTEXT_EXACT = 'context_exact' as const;
export const TM_MATCH_EXACT = 'exact' as const;
export const TM_MATCH_NUMERIC_VARIANT = 'numeric_variant' as const;
export const TM_MATCH_NORMALIZED_EXACT = 'normalized_exact' as const;
export const TM_MATCH_KINDS = [
  TM_MATCH_CONTEXT_EXACT,
  TM_MATCH_EXACT,
  TM_MATCH_NUMERIC_VARIANT,
  TM_MATCH_NORMALIZED_EXACT,
] as const;

export const TM_FRESHNESS_VERIFIED = 'verified_fresh' as const;
export const TM_FRESHNESS_STALE = 'known_stale' as const;
export const TM_FRESHNESS_UNKNOWN = 'provenance_unknown' as const;
export const TM_FRESHNESS_VALUES = [
  TM_FRESHNESS_VERIFIED,
  TM_FRESHNESS_STALE,
  TM_FRESHNESS_UNKNOWN,
] as const;

export const TM_STALE_TERMS_REVISION = 'terms_revision_changed' as const;
export const TM_STALE_GAME_VERSION = 'game_version_changed' as const;
export const TM_STALE_NUMERIC = 'numeric_changed' as const;
export const TM_STALE_PROVENANCE_UNKNOWN = 'provenance_unknown' as const;
export const TM_STALE_REASONS = [
  TM_STALE_TERMS_REVISION,
  TM_STALE_GAME_VERSION,
  TM_STALE_NUMERIC,
  TM_STALE_PROVENANCE_UNKNOWN,
] as const;

export const MAX_LOOKUP_LIMIT = 50;
export const MAX_TM_FEW_SHOT_REFERENCES = 3;
export const MAX_TM_FEW_SHOT_SIDE_SCALARS = 400;

export const MEMORY_REFERENCE_MATCH_KINDS = ['similar', 'normalized', 'masked'] as const;
export type MemoryReferenceMatchKind = (typeof MEMORY_REFERENCE_MATCH_KINDS)[number];

export type TmFewShotReference = {
  source: string;
  target: string;
  match_kind: MemoryReferenceMatchKind;
};

export type TmFewShotOptions = {
  currentTermsDbRevision?: string | null;
  currentGameVersion?: string | null;
  limit?: number;
  minScore?: number;
};

export const TM_ERROR_CODES = [
  'tm_not_json',
  'tm_too_large',
  'tm_too_many_entries',
  'tm_duplicate_key',
  'tm_forbidden_key',
  'tm_nul',
  'tm_surrogate',
  'tm_non_finite',
  'tm_invalid_content',
  'tm_unconfirmed_origin',
  'tm_duplicate_entry',
] as const;

export type TmErrorCode = (typeof TM_ERROR_CODES)[number];
export type TmMatchKind = (typeof TM_MATCH_KINDS)[number];
export type TmFreshness = (typeof TM_FRESHNESS_VALUES)[number];
export type TmStaleReason = (typeof TM_STALE_REASONS)[number];

export type TmEntry = {
  direction: TmDirection;
  source_text: string;
  target_text: string;
  prev_source_hash: string | null;
  next_source_hash: string | null;
  origin: TmOrigin;
  terms_db_revision: string | null;
  game_version: string | null;
  note: string;
  use_count: number;
  created_at: string;
  updated_at: string;
};

export type TmFile = {
  format: typeof TM_FORMAT;
  schema_version: typeof TM_SCHEMA_VERSION;
  exported_at: string;
  entries: TmEntry[];
};

export type TmMatch = {
  entry: TmEntry;
  matchKind: TmMatchKind;
  freshness: TmFreshness;
  staleReasons: TmStaleReason[];
  numericChanged: boolean;
  needsRecheck: boolean;
};

export type TmMatchOptions = {
  prevSource?: string | null;
  nextSource?: string | null;
  currentTermsDbRevision?: string | null;
  currentGameVersion?: string | null;
  limit?: number;
};

/** A refused file or entry. `detail` names the offending location; it never carries file content. */
export class TranslationMemoryError extends Error {
  code: TmErrorCode;
  detail: string;
  constructor(code: TmErrorCode, detail = '') {
    super(detail ? `${code}: ${detail}` : code);
    this.name = 'TranslationMemoryError';
    this.code = code;
    this.detail = detail;
  }
}

export type TmConfirmCandidate = {
  sourceText: string;
  targetText: string;
  direction: TmDirection;
  prevSource?: string | null;
  nextSource?: string | null;
  origin?: TmOrigin | string;
  termsDbRevision?: string | null;
  gameVersion?: string | null;
  note?: string;
};

export type TmConfirmResult =
  | { status: 'added' | 'updated'; entry: TmEntry; entries: TmEntry[] }
  | { status: 'invalid'; error: 'field_required' | 'field_too_long' | 'field_invalid' | 'unconfirmed_origin' | 'list_full' | 'list_too_large'; field?: 'source' | 'target' | 'note'; max?: number };

export const tmNow = (now = new Date()) => now.toISOString().replace(/\.\d{3}Z$/, 'Z');

function tm<T>(request: { op: string; [key: string]: unknown }): T {
  const result = editorKernel().tmDispatch(request);
  if (!result.ok) throw new TranslationMemoryError(result.error.code as TmErrorCode);
  return result.data as T;
}

export function tmKeys(source: string) {
  return tm<{ source_hash: string; context_hash: string | null; source_norm: string; source_masked: string }>({
    op: 'keys', source,
  });
}

export function tmEntryIdentity(entry: TmEntry) {
  return tm<string>({ op: 'identity', entry });
}

export function tmFile<T extends readonly TmEntry[]>(entries: T, exported_at = tmNow()) {
  return { format: TM_FORMAT, schema_version: TM_SCHEMA_VERSION, exported_at, entries } as const;
}

export function parseTranslationMemoryBytes(bytes: Uint8Array): TmFile {
  if (bytes.byteLength > MAX_TM_BYTES) throw new TranslationMemoryError('tm_too_large');
  let text: string;
  try {
    // Preserve the BOM so the strict reader can reject it.
    text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
  } catch {
    throw new TranslationMemoryError('tm_not_json');
  }
  return parseTranslationMemoryText(text);
}

export function parseTranslationMemoryText(raw: string): TmFile {
  return tm({ op: 'parse', raw });
}

export function serializeTranslationMemory(file: ReturnType<typeof tmFile>): string {
  return tm({ op: 'format', file });
}

export function mergeTranslationMemoryEntries(existing: readonly TmEntry[], incoming: readonly TmEntry[]): TmEntry[] {
  return tm<TmFile>({ op: 'merge', file: tmFile(existing), incoming }).entries;
}

export function mergeTmEntryPair(existing: TmEntry, incoming: TmEntry): TmEntry {
  return tm({ op: 'merge_pair', existing, incoming });
}

type Refusal = Extract<TmConfirmResult, { status: 'invalid' }>;

// Rust returns a stable refusal code without user text. Supply field hints
// only after rejection so the UI can focus and explain the offending input.
function confirmationError(error: unknown, c: TmConfirmCandidate): Refusal {
  if (!(error instanceof TranslationMemoryError)) throw error;
  switch (error.code) {
    case 'tm_unconfirmed_origin': return { status: 'invalid', error: 'unconfirmed_origin' };
    case 'tm_too_large': return { status: 'invalid', error: 'list_too_large' };
    case 'tm_too_many_entries': return { status: 'invalid', error: 'list_full' };
  }
  for (const [field, value] of [['source', c.sourceText], ['target', c.targetText], ['note', c.note ?? '']] as const) {
    if (typeof value !== 'string' || invalidText.test(value)) return { status: 'invalid', error: 'field_invalid', field };
    if (field !== 'note' && !value.trim()) return { status: 'invalid', error: 'field_required', field };
    const max = TM_LIMITS[field].max;
    if (Array.from(field === 'note' ? value.trim() : value).length > max) {
      return { status: 'invalid', error: 'field_too_long', field, max };
    }
  }
  return { status: 'invalid', error: 'field_invalid', field: 'source' };
}

function candidateFields(c: TmConfirmCandidate) {
  return {
    direction: c.direction, source_text: c.sourceText, target_text: c.targetText,
    prev_source: c.prevSource, next_source: c.nextSource, origin: c.origin,
    terms_db_revision: c.termsDbRevision, game_version: c.gameVersion, note: c.note,
  };
}

export function confirmTmRow(c: TmConfirmCandidate, stamp: string, existing?: TmEntry):
  { status: 'added' | 'updated'; entry: TmEntry } | Refusal {
  try {
    const entry = tm<TmEntry>({ op: 'confirm_entry', candidate: candidateFields(c), stamp, existing });
    return { status: existing ? 'updated' : 'added', entry };
  } catch (error) {
    return confirmationError(error, c);
  }
}

export function confirmTranslationMemoryEntry(
  entries: readonly TmEntry[], candidate: TmConfirmCandidate, now = new Date(),
): TmConfirmResult {
  const stamp = tmNow(now);
  try {
    const file = tm<TmFile>({ op: 'confirm', candidate: candidateFields(candidate), stamp, file: tmFile(entries, stamp) });
    if (file.entries.length > entries.length) {
      return { status: 'added', entry: file.entries.at(-1)!, entries: file.entries };
    }
    // An already saturated counter may remain unchanged even on re-confirmation.
    const probe = confirmTmRow(candidate, stamp);
    if (probe.status === 'invalid') return probe;
    const entry = file.entries.find(e => e.direction === probe.entry.direction && e.source_text === probe.entry.source_text
      && e.target_text === probe.entry.target_text && e.prev_source_hash === probe.entry.prev_source_hash
      && e.next_source_hash === probe.entry.next_source_hash)!;
    return { status: 'updated', entry, entries: file.entries };
  } catch (error) {
    return confirmationError(error, candidate);
  }
}

// One malformed paragraph must not invalidate the other queries in a batch.
// Lone UTF-16 surrogates cannot cross the JSON boundary, even as context.
const invalidText = /(?![\t\r\n])[\p{Cs}\p{Cc}]/u;
function usable(text: string) {
  return text.length <= TM_LIMITS.source.max * 2 && !invalidText.test(text) && Array.from(text).length <= TM_LIMITS.source.max;
}

type Query = { sourceText: string; prevSource?: string | null; nextSource?: string | null };
type Hit = {
  entry_index: number; match_kind: TmMatchKind; freshness: TmFreshness;
  stale_reasons: TmStaleReason[]; numeric_changed: boolean; needs_recheck: boolean;
};

function queryRows<T>(
  op: 'lookup' | 'few_shot', entries: readonly TmEntry[], inputs: readonly Query[],
  direction: TmDirection, options: TmFewShotOptions,
): T[][] {
  const rows: T[][] = inputs.map(() => []);
  if (!entries.length) return rows;
  const positions: number[] = [];
  const queries = [];
  for (const [i, { sourceText: source, prevSource, nextSource }] of inputs.entries()) {
    if (!source.trim() || !usable(source)) continue;
    const prev = !!prevSource && !usable(prevSource);
    const next = !!nextSource && !usable(nextSource);
    positions.push(i);
    queries.push({
      source, direction,
      prev_source: prev ? undefined : prevSource, next_source: next ? undefined : nextSource,
      prev_unhashable: prev, next_unhashable: next,
      current_terms_db_revision: options.currentTermsDbRevision, current_game_version: options.currentGameVersion,
      limit: options.limit === undefined ? undefined : Math.max(1, Math.min(MAX_LOOKUP_LIMIT, Math.trunc(options.limit))),
    });
  }
  const config = op === 'few_shot' && Number.isFinite(options.minScore)
    ? { min_score: Math.max(0, Math.min(1, options.minScore!)) } : undefined;
  // The wire format bounds every list, including queries, to 10,000 records.
  for (let start = 0; start < queries.length; start += MAX_TM_ENTRIES) {
    const batch = queries.slice(start, start + MAX_TM_ENTRIES);
    const results = tm<T[][]>({ op, entries, queries: batch, config });
    results.forEach((row, i) => { rows[positions[start + i]!] = row; });
  }
  return rows;
}

export function matchTmBatch(
  entries: readonly TmEntry[], queries: readonly Query[], direction: TmDirection, options: TmMatchOptions,
): TmMatch[][] {
  return queryRows<Hit>('lookup', entries, queries, direction, options).map(hits => hits.map(hit => ({
    entry: entries[hit.entry_index]!, matchKind: hit.match_kind, freshness: hit.freshness,
    staleReasons: hit.stale_reasons, numericChanged: hit.numeric_changed, needsRecheck: hit.needs_recheck,
  })));
}

// The live panel asks once per edit. Send only a coarse bucket to WASM:
// masking the normalized source includes all four tiers, in original order.
// Rust still checks the raw text and neighbours and ranks the actual hits.
function panelKey(source: string) {
  const keys = tmKeys(source);
  return keys.source_norm === source ? keys.source_masked : tmKeys(keys.source_norm).source_masked;
}

export function buildTmLookupIndex(entries: readonly TmEntry[]) {
  const buckets = new Map<string, TmEntry[]>();
  for (const entry of entries) {
    const key = panelKey(entry.source_text);
    const bucket = buckets.get(key);
    if (bucket) bucket.push(entry);
    else buckets.set(key, [entry]);
  }
  return buckets;
}

export function matchTmLookupIndex(
  index: ReturnType<typeof buildTmLookupIndex>, source: string, direction: TmDirection, options: TmMatchOptions = {},
): TmMatch[] {
  if (!index.size || !source || !usable(source)) return [];
  const entries = index.get(panelKey(source));
  return entries ? matchTmBatch(entries, [{ sourceText: source, ...options }], direction, options)[0]! : [];
}

export function selectTmFewShotBatch(
  entries: readonly TmEntry[], sources: readonly string[], direction: TmDirection, options: TmFewShotOptions = {},
): TmFewShotReference[][] {
  return queryRows('few_shot', entries, sources.map(sourceText => ({ sourceText })), direction, options);
}

export function selectTmFewShotReferences(
  entries: readonly TmEntry[], source: string, direction: TmDirection, options: TmFewShotOptions = {},
): TmFewShotReference[] {
  return selectTmFewShotBatch(entries, [source], direction, options)[0]!;
}
