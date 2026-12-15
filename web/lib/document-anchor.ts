// Bounded read-only document anchor extraction for `user-memory-context-v1` (Core ADR 0021)
// and `long-doc-ledger-v1` (Core ADR 0026).
// Per-segment rendering extraction delegates to the shared Core Rust WASM kernel
// (`document-anchor-extract-v1` via `wasmAnchorExtract`); this module owns Web-side
// `SectionPathTracker`, pair-level authority attribution, bounded pool accumulation,
// relevance/budget projection, and session `entity_profiles`.
import {
  DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS,
  DOCUMENT_ANCHOR_RENDERING_AUTHORITIES,
  LONG_DOC_LEDGER_LIMITS,
  USER_MEMORY_CONTEXT_LIMITS,
} from './knowledge-query.js';
import { entityProfileNameKey } from './manuscript.js';
import { wasmAnchorExtract } from './structure-worker-client.ts';
import {
  ENGLISH_FUNCTION_WORDS,
  HEADING_RE,
  LIST_MARKER_RE,
  LONE_SURROGATE,
  buildSurfaceRegExp,
  cleanControlText,
  clipScalars,
  scalarCount,
  surfaceMatchInText,
} from './text-surface-helpers.ts';
import type { AnchorSegment, RenderingPair } from './wasm/index.mjs';

export type DocumentAnchorRenderingAuthority = 'human' | 'auto';

export type DocumentAnchorRenderingPayload = {
  source: string;
  target: string;
  authority?: DocumentAnchorRenderingAuthority;
};

export type EntityProfilePronoun = '' | 'he' | 'she' | 'it' | 'they';

export type EntityProfile = {
  name: string;
  rendering: string;
  pronoun: EntityProfilePronoun;
  address: string;
};

export type DocumentAnchorEntityProfilePayload = {
  name: string;
  rendering?: string;
  pronoun?: EntityProfilePronoun;
  address?: string;
};

export type EntityProfileValidationErrorCode =
  | 'name_required'
  | 'name_too_long'
  | 'rendering_too_long'
  | 'address_too_long'
  | 'invalid_pronoun'
  | 'invalid_chars'
  | 'duplicate_name'
  | 'limit_reached'
  | 'budget_exceeded';

export type EntityProfileValidationResult =
  | { ok: true; profile: EntityProfile; totalScalars: number }
  | { ok: false; code: EntityProfileValidationErrorCode; max?: number };

export type DocumentAnchorPayload = {
  topic: string;
  section_heading?: string;
  section_path?: string[];
  active_entities: string[];
  established_renderings?: DocumentAnchorRenderingPayload[];
  entity_profiles?: DocumentAnchorEntityProfilePayload[];
};

export type ExtractDocumentAnchorOptions = {
  /** Enable `long-doc-ledger-v1` (Core ADR 0026) bounds and fields (12 pairs / 720 scalars / section_path / authority / entity_profiles). */
  longDocLedger?: boolean;
  /** Caller-maintained Markdown heading breadcrumb (e.g. from `SectionPathTracker`). */
  sectionPath?: readonly string[];
  /** Session character profiles (only emitted when `longDocLedger` is true). */
  entityProfiles?: readonly DocumentAnchorEntityProfilePayload[];
};

export type EstablishedRenderingPromptRef = {
  kind: string;
  source: string;
  zh: string;
  en: string;
};

export type EstablishedRenderingSegment = {
  source: string;
  target: string;
  promptReferences?: readonly EstablishedRenderingPromptRef[] | null;
  /**
   * Source authority of this segment's translation:
   * - `'human'` for explicitly confirmed segments or human-edited segments; when `baselineTarget`
   *   is also provided, only candidates whose target changed from the baseline extraction are
   *   marked `'human'`, while unchanged candidates remain `'auto'`.
   * - `'auto'` (default) for untouched model output or unconfirmed text.
   */
  authority?: DocumentAnchorRenderingAuthority;
  /** Optional pre-edit machine baseline target used for pair-level edit attribution. */
  baselineTarget?: string | null;
};

export const ESTABLISHED_RENDERINGS_POOL_LIMIT = 256;

export type ExtractEstablishedRenderingsOptions = {
  direction: 'en' | 'zh';
  /** Explicit human-confirmed renderings that take priority (first-wins). */
  explicit?: readonly DocumentAnchorRenderingPayload[];
  /** Optional current segment source text used to keep relevant renderings within the pair cap. */
  currentSource?: string;
  /** Enable `long-doc-ledger-v1` (12 pairs / 720 scalars / authority / recurrence ranking). Defaults to false (pre-ledger 6 pairs / 420 scalars). */
  longDocLedger?: boolean;
  /** Optional cap override, clamped to 12 when `longDocLedger` is true or 6 otherwise. */
  maxPairs?: number;
  /** Optional total scalar budget, clamped to 720 when `longDocLedger` is true or 420 otherwise. */
  maxTotalScalars?: number;
  /** Optional document-level pool cap (defaults to `ESTABLISHED_RENDERINGS_POOL_LIMIT`, 256). */
  poolLimit?: number;
  /** Optional AbortSignal forwarded to the shared WASM text kernel. */
  signal?: AbortSignal;
};

export type EstablishedRenderingAccumulatorOptions = {
  direction: 'en' | 'zh';
  explicit?: readonly DocumentAnchorRenderingPayload[];
  poolLimit?: number;
};

export type EstablishedRenderingProjectionOptions = {
  currentSource?: string;
  /** Enable `long-doc-ledger-v1` (12 pairs / 720 scalars / authority / recurrence ranking). Defaults to false (pre-ledger 6 pairs / 420 scalars). */
  longDocLedger?: boolean;
  maxPairs?: number;
  maxTotalScalars?: number;
};

export type EstablishedRenderingAccumulator = {
  addSegment(segment: EstablishedRenderingSegment, signal?: AbortSignal): Promise<void>;
  addSegments(segments: readonly EstablishedRenderingSegment[], signal?: AbortSignal): Promise<void>;
  project(options?: EstablishedRenderingProjectionOptions): DocumentAnchorRenderingPayload[];
  poolSize(): number;
};

const ANCHOR_SEGMENT_WINDOW = 8;
// The Python `str.splitlines()` boundary set, so every anchor scan here
// reads the same lines Core reads. `/\r?\n/` alone misses a lone `\r`,
// U+2028/U+2029 and the other separators Core splits on, which glued a
// narrative head and the line after it into one candidate. The shared
// `splitNonEmptyLines` span helper splits only on `/\r?\n/`, so the anchor
// scans split locally.
const ANCHOR_LINE_RE = /\r\n|[\n\r\v\f\u001c-\u001e\u0085\u2028\u2029]/u;

function splitAnchorLines(segment: string): string[] {
  return segment.split(ANCHOR_LINE_RE);
}

const QUOTED_SPAN_RE = /[《「『“]([^《》「」『』“”\n]{1,40})[》」』”]/gu;
const LATIN_NAME_RE = /[A-Z][A-Za-z0-9'’-]{1,}/gu;

// Shared Rust WASM `document-anchor-extract-v1` limits (Core `anchor.rs`).
const WASM_ANCHOR_MAX_SEGMENTS = 512;
const WASM_ANCHOR_MAX_OFFICIAL_PAIRS = 2000;
const WASM_ANCHOR_MAX_SEGMENT_BYTES = 65_536;
const WASM_ANCHOR_MAX_BATCH_BYTES = 4 * 1024 * 1024;
const UTF8_ENCODER = new TextEncoder();

const PROMPT_REF_PRIORITY: Readonly<Record<string, number>> = {
  locked_term: 0,
  user_glossary: 1,
  dictionary_reference: 2,
  domain_knowledge: 3,
};

// Matches Python `str.strip()` edge whitespace (JS `\s` plus U+001C..U+001F and U+0085 NEL)
// so trimmed fields always satisfy Core and BFF `UNICODE_EDGE_BLANK` checks.
const UNICODE_EDGE_TRIM_RE = /^[\s\u001c-\u001f\u0085]+|[\s\u001c-\u001f\u0085]+$/gu;

function trimUnicode(text: string): string {
  return text.replace(UNICODE_EDGE_TRIM_RE, '');
}

function isRenderingAuthority(value: unknown): value is DocumentAnchorRenderingAuthority {
  return typeof value === 'string' && (DOCUMENT_ANCHOR_RENDERING_AUTHORITIES as readonly string[]).includes(value);
}

function isEntityProfilePronoun(value: unknown): value is EntityProfilePronoun {
  return typeof value === 'string' && (DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS as readonly string[]).includes(value);
}

/**
 * Clamp a Markdown heading breadcrumb to at most 3 levels and 120 scalars total,
 * dropping outermost levels first (mirrors Core `_bounded_path`).
 */
export function boundedSectionPath(rawPath: readonly string[] | null | undefined): string[] {
  if (!Array.isArray(rawPath) || rawPath.length === 0) return [];
  const levels: string[] = [];
  for (const item of rawPath) {
    if (levels.length >= LONG_DOC_LEDGER_LIMITS.documentAnchorPathLevels) break;
    if (typeof item !== 'string') break;
    const level = trimUnicode(clipScalars(cleanControlText(item), USER_MEMORY_CONTEXT_LIMITS.documentAnchorHeading));
    if (!level) break;
    levels.push(level);
  }
  const totalScalars = () => levels.reduce((sum, level) => sum + scalarCount(level), 0);
  while (levels.length > 1 && totalScalars() > LONG_DOC_LEDGER_LIMITS.documentAnchorPath) {
    levels.shift();
  }
  if (levels.length === 1) {
    const clipped = trimUnicode(clipScalars(levels[0]!, LONG_DOC_LEDGER_LIMITS.documentAnchorPath));
    return clipped ? [clipped] : [];
  }
  return levels;
}

/**
 * Incremental Markdown heading depth stack (mirrors Core `SectionPathTracker`).
 * Keeps each heading's true Markdown `#` depth, pops all stack entries at `>= depth`
 * before pushing, and slices the displayed breadcrumb to the deepest 3 levels / <= 120 scalars.
 */
export class SectionPathTracker {
  private readonly levels: Array<{ depth: number; title: string }> = [];

  feed(segment: string): string[] {
    if (typeof segment !== 'string' || !segment) return this.path;
    for (const line of splitAnchorLines(segment)) {
      const match = HEADING_RE.exec(line);
      if (!match) continue;
      const title = trimUnicode(cleanControlText(match[2]!));
      if (!title) continue;
      const depth = match[1]!.length;
      while (this.levels.length > 0 && this.levels[this.levels.length - 1]!.depth >= depth) {
        this.levels.pop();
      }
      this.levels.push({ depth, title });
    }
    return this.path;
  }

  get path(): string[] {
    if (this.levels.length === 0) return [];
    const tail = this.levels.slice(-LONG_DOC_LEDGER_LIMITS.documentAnchorPathLevels).map(item => item.title);
    return boundedSectionPath(tail);
  }
}

/** Computes the active heading breadcrumb before `currentIndex` across all preceding segments. */
export function extractSectionPath(segments: readonly string[], currentIndex: number): string[] {
  if (!Number.isInteger(currentIndex) || currentIndex <= 0) return [];
  const limit = Math.min(currentIndex, segments.length);
  const tracker = new SectionPathTracker();
  for (let i = 0; i < limit; i += 1) {
    tracker.feed(segments[i] ?? '');
  }
  return tracker.path;
}

export function entityProfileScalarCount(
  profile: Pick<DocumentAnchorEntityProfilePayload, 'name' | 'rendering' | 'pronoun' | 'address'>,
): number {
  return scalarCount(profile.name)
    + scalarCount(profile.rendering ?? '')
    + scalarCount(profile.pronoun ?? '')
    + scalarCount(profile.address ?? '');
}

export function totalEntityProfileScalars(profiles: readonly EntityProfile[]): number {
  let total = 0;
  for (const profile of profiles) {
    total += entityProfileScalarCount(profile);
  }
  return total;
}

export type EntityProfileEditTarget = {
  /** Frozen SPEC name key (`entityProfileNameKey(profile.name)`) of the card when editing began. */
  nameKey: string;
  /** Exact snapshot of the card when editing began; prevents overwriting a card altered by undo/redo. */
  snapshot: EntityProfile;
};

export function sameEntityProfile(a: EntityProfile, b: EntityProfile): boolean {
  return a.name === b.name
    && a.rendering === b.rendering
    && a.pronoun === b.pronoun
    && a.address === b.address;
}

/**
 * Relocates an active edit target in `profiles` by its frozen SPEC name key and original snapshot.
 * Returns the live array index only when exactly one entry matches both identity and snapshot;
 * returns `null` if the card was deleted, altered underneath the form, or cannot be uniquely matched.
 */
export function resolveEntityProfileEditIndex(
  profiles: readonly EntityProfile[],
  target: EntityProfileEditTarget | null,
): number | null {
  if (!target) return null;
  let matchIndex: number | null = null;
  for (let i = 0; i < profiles.length; i += 1) {
    const entry = profiles[i]!;
    if (entityProfileNameKey(entry.name) !== target.nameKey) continue;
    if (!sameEntityProfile(entry, target.snapshot)) return null;
    if (matchIndex !== null) return null;
    matchIndex = i;
  }
  return matchIndex;
}

/**
 * Normalizes entity profiles for `.wuwaterm` v7 serialization: trims SPEC edge blanks on text
 * fields and rebuilds the exact four keys without dropping or deduplicating entries (so the
 * container validator still fails closed on invalid or colliding input).
 */
export function normalizeEntityProfilesForSave(profiles: readonly EntityProfile[]): EntityProfile[] {
  return profiles.map(profile => ({
    name: typeof profile.name === 'string' ? trimUnicode(profile.name) : profile.name,
    rendering: typeof profile.rendering === 'string' ? trimUnicode(profile.rendering) : profile.rendering,
    pronoun: profile.pronoun,
    address: typeof profile.address === 'string' ? trimUnicode(profile.address) : profile.address,
  }));
}

/**
 * Trims and validates one character profile draft against Core ADR 0026, BFF bounds,
 * and the frozen `.wuwaterm` v7 file identity key (`contracts/manuscript-v7/SPEC.md`).
 */
export function validateEntityProfileDraft(
  draft: { name: string; rendering?: string; pronoun?: string; address?: string },
  existing: readonly EntityProfile[],
  editingIndex: number | null = null,
): EntityProfileValidationResult {
  const rawName = draft.name ?? '';
  const rawRendering = draft.rendering ?? '';
  const rawPronoun = draft.pronoun ?? '';
  const rawAddress = draft.address ?? '';
  for (const raw of [rawName, rawRendering, rawAddress]) {
    if (raw.includes('\u0000') || LONE_SURROGATE.test(raw)) {
      return { ok: false, code: 'invalid_chars' };
    }
  }
  if (!isEntityProfilePronoun(rawPronoun)) {
    return { ok: false, code: 'invalid_pronoun' };
  }
  const name = trimUnicode(rawName);
  const rendering = trimUnicode(rawRendering);
  const address = trimUnicode(rawAddress);
  if (!name) {
    return { ok: false, code: 'name_required' };
  }
  if (scalarCount(name) > USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity) {
    return { ok: false, code: 'name_too_long', max: USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity };
  }
  if (scalarCount(rendering) > USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide) {
    return { ok: false, code: 'rendering_too_long', max: USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide };
  }
  if (scalarCount(address) > LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress) {
    return { ok: false, code: 'address_too_long', max: LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress };
  }
  const normalizedName = entityProfileNameKey(name);
  const isEditing = editingIndex !== null && Number.isInteger(editingIndex) && editingIndex >= 0 && editingIndex < existing.length;
  for (let i = 0; i < existing.length; i += 1) {
    if (isEditing && i === editingIndex) continue;
    if (entityProfileNameKey(existing[i]!.name) === normalizedName) {
      return { ok: false, code: 'duplicate_name' };
    }
  }
  if (!isEditing && existing.length >= LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles) {
    return { ok: false, code: 'limit_reached', max: LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles };
  }
  const profile: EntityProfile = { name, rendering, pronoun: rawPronoun, address };
  const nextList = isEditing
    ? existing.map((item, idx) => (idx === editingIndex ? profile : item))
    : [...existing, profile];
  const totalScalars = totalEntityProfileScalars(nextList);
  if (totalScalars > LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars) {
    return { ok: false, code: 'budget_exceeded', max: LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars };
  }
  return { ok: true, profile, totalScalars };
}

/**
 * Clamps and projects character profiles to the wire shape accepted by Core & BFF
 * (at most 6 entries, <= 180 profile scalars, and fitting within `remainingTotalBudget`).
 * Omits empty optional fields, matching Core `EntityProfile.as_prompt_dict()`.
 */
export function sanitizeEntityProfilesForAnchor(
  rawProfiles: readonly DocumentAnchorEntityProfilePayload[] | null | undefined,
  remainingTotalBudget: number = LONG_DOC_LEDGER_LIMITS.documentAnchorTotal,
): DocumentAnchorEntityProfilePayload[] {
  if (!Array.isArray(rawProfiles) || rawProfiles.length === 0 || remainingTotalBudget <= 0) return [];
  const out: DocumentAnchorEntityProfilePayload[] = [];
  const seen = new Set<string>();
  let profileScalars = 0;
  for (const item of rawProfiles) {
    if (out.length >= LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles) break;
    if (!item || typeof item.name !== 'string') continue;
    const name = trimUnicode(clipScalars(cleanControlText(item.name), USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity));
    if (!name) continue;
    const key = name.toLowerCase();
    if (seen.has(key)) continue;
    const rendering = typeof item.rendering === 'string'
      ? trimUnicode(clipScalars(cleanControlText(item.rendering), USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide))
      : '';
    const pronoun: EntityProfilePronoun = isEntityProfilePronoun(item.pronoun) ? item.pronoun : '';
    const address = typeof item.address === 'string'
      ? trimUnicode(clipScalars(cleanControlText(item.address), LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress))
      : '';
    const cost = scalarCount(name) + scalarCount(rendering) + scalarCount(pronoun) + scalarCount(address);
    if (profileScalars + cost > LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars) break;
    if (profileScalars + cost > remainingTotalBudget) break;
    seen.add(key);
    out.push({
      name,
      ...(rendering ? { rendering } : {}),
      ...(pronoun ? { pronoun } : {}),
      ...(address ? { address } : {}),
    });
    profileScalars += cost;
  }
  return out;
}

function headingOf(line: string): string | null {
  const match = HEADING_RE.exec(line);
  if (!match) return null;
  const text = match[2]!.trim();
  return text || null;
}

// A topic is background for every later segment, so a line that carries no
// word is not a title: a narrative paragraph that opens with a standalone
// ellipsis, a rule, a bare marker or a template field would otherwise become
// "the topic of the whole document" and stay there. The word test looks
// only outside placeholder spans in the original text because a template
// token or tag is format, not text;
// this is structural, never a word list. Mirrors Core
// `document_anchor._TOPIC_PLACEHOLDER_RE` / `_has_title_word`.
// Angle brackets are format only in clearly structured shapes: an explicit
// comment/declaration/PI marker, or a tag that is a bare name, a direct
// assignment (`<color=#FFD700>`) or spaced assignment attributes. A
// bracketed phrase whose following words carry no assignment --
// `<My Title>`, `<鸣潮攻略>` -- is a title's punctuation, so its words count.
const TOPIC_PLACEHOLDER_RE = /\{\{?[^{}\n]{0,64}\}?\}|<!--.{0,96}?-->|<[!?][^<>\n]{0,96}>|<\/?[A-Za-z][A-Za-z0-9_-]{0,31}(?:=[^<>\n]{0,96}|[ \t]+[A-Za-z_][A-Za-z0-9_:-]*[ \t]*=[^<>\n]{0,96})?[ \t]*\/?>|%(?:\p{Nd}+\$)?[-+#\p{Nd}.]*[diouxXeEfFgGcrs]/gu;

function hasTitleWord(text: string): boolean {
  // Check the original text outside the format spans instead of building
  // a copy with the spans deleted: the segments between matches are
  // exactly what the Core strip leaves behind, examined in place.
  let cursor = 0;
  for (const match of text.matchAll(TOPIC_PLACEHOLDER_RE)) {
    const start = match.index!;
    if (/[\p{L}\p{N}]/u.test(text.slice(cursor, start))) return true;
    cursor = start + match[0]!.length;
  }
  return /[\p{L}\p{N}]/u.test(text.slice(cursor));
}

function firstLineTitle(segment: string): string | null {
  for (const line of splitAnchorLines(segment)) {
    if (!trimUnicode(line)) continue;
    let candidate = trimUnicode(line).replace(LIST_MARKER_RE, '');
    const heading = headingOf(candidate);
    if (heading !== null) candidate = heading;
    candidate = candidate.trim();
    // Only the first non-blank line is a candidate. A narrative that opens
    // with an ellipsis has no title line, and the dialogue after it is not
    // one either, so a rejected head ends the search.
    return candidate && hasTitleWord(candidate) ? candidate : null;
  }
  return null;
}

function activeEntitiesOf(segments: readonly string[]): string[] {
  const counts = new Map<string, number>();
  const order = new Map<string, number>();
  let position = 0;
  for (const segment of segments) {
    for (const match of segment.matchAll(QUOTED_SPAN_RE)) {
      const span = match[1]!.trim();
      if (!span) continue;
      counts.set(span, (counts.get(span) ?? 0) + 1);
      if (!order.has(span)) order.set(span, position);
      position += 1;
    }
    for (const match of segment.matchAll(LATIN_NAME_RE)) {
      const token = match[0]!;
      if (ENGLISH_FUNCTION_WORDS.has(token.toLowerCase())) continue;
      counts.set(token, (counts.get(token) ?? 0) + 1);
      if (!order.has(token)) order.set(token, position);
      position += 1;
    }
  }
  return [...counts.entries()]
    .filter(([, count]) => count >= 2)
    .sort((a, b) => b[1] - a[1] || (order.get(b[0]) ?? 0) - (order.get(a[0]) ?? 0))
    .map(([name]) => name);
}

export type DocumentAnchorBase = {
  topic: string;
  sectionHeading: string;
  sectionPath: string[];
  useSectionPath: boolean;
  activeEntities: string[];
  entityProfiles: DocumentAnchorEntityProfilePayload[];
  baseUsedScalars: number;
  maxPairs: number;
  maxTotalScalars: number;
  remainingRenderingScalars: number;
};

/**
 * Computes the base document anchor fields (`topic`, `section_heading`/`section_path`,
 * `active_entities`, and `entity_profiles` in `longDocLedger` mode) plus the exact
 * remaining scalar budget available for `established_renderings`.
 */
export function extractDocumentAnchorBase(
  segments: readonly string[],
  currentIndex: number,
  options: ExtractDocumentAnchorOptions = {},
): DocumentAnchorBase | null {
  if (!Number.isInteger(currentIndex) || currentIndex < 0 || currentIndex >= segments.length) {
    return null;
  }
  const longDocLedger = options.longDocLedger === true;
  const windowStart = Math.max(0, currentIndex - ANCHOR_SEGMENT_WINDOW);
  const preceding = segments.slice(windowStart, currentIndex);
  const topicScan = segments.slice(0, Math.min(currentIndex, ANCHOR_SEGMENT_WINDOW));

  let rawTopic = '';
  for (const segment of topicScan) {
    for (const line of splitAnchorLines(segment)) {
      const match = HEADING_RE.exec(line);
      if (match && match[1] === '#') {
        const candidate = match[2]!.trim();
        if (!hasTitleWord(candidate)) continue;
        rawTopic = candidate;
        break;
      }
    }
    if (rawTopic) break;
  }
  if (!rawTopic && preceding.length > 0) {
    // The head's first real line decides. When it is not a title there is
    // none: a later line of a narrative is dialogue, not a document name.
    for (const segment of topicScan) {
      if (!trimUnicode(segment)) continue;
      rawTopic = firstLineTitle(segment) ?? '';
      break;
    }
  }

  const boundedPath = boundedSectionPath(options.sectionPath);
  let rawHeading = '';
  if (boundedPath.length > 0) {
    if (!longDocLedger) {
      rawHeading = boundedPath[boundedPath.length - 1]!;
    }
  } else {
    for (let i = preceding.length - 1; i >= 0; i -= 1) {
      const lines = splitAnchorLines(preceding[i]!);
      for (let j = lines.length - 1; j >= 0; j -= 1) {
        const candidate = headingOf(lines[j]!);
        if (candidate !== null) {
          rawHeading = candidate;
          break;
        }
      }
      if (rawHeading) break;
    }
  }

  const rawEntities = activeEntitiesOf(preceding);

  const topic = trimUnicode(clipScalars(cleanControlText(rawTopic), USER_MEMORY_CONTEXT_LIMITS.documentAnchorTopic));
  const useSectionPath = longDocLedger && boundedPath.length > 0;
  const sectionHeading = useSectionPath
    ? ''
    : trimUnicode(clipScalars(cleanControlText(rawHeading), USER_MEMORY_CONTEXT_LIMITS.documentAnchorHeading));
  const pathScalars = useSectionPath
    ? boundedPath.reduce((sum, level) => sum + scalarCount(level), 0)
    : 0;
  let used = scalarCount(topic) + (useSectionPath ? pathScalars : scalarCount(sectionHeading));

  const activeEntities: string[] = [];
  for (const item of rawEntities) {
    if (activeEntities.length >= USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntities) break;
    const entity = trimUnicode(clipScalars(cleanControlText(item), USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity));
    if (!entity || activeEntities.includes(entity)) continue;
    const len = scalarCount(entity);
    if (used + len > USER_MEMORY_CONTEXT_LIMITS.documentAnchorBase) break;
    activeEntities.push(entity);
    used += len;
  }

  const maxPairs = longDocLedger
    ? LONG_DOC_LEDGER_LIMITS.documentAnchorEstablishedRenderings
    : USER_MEMORY_CONTEXT_LIMITS.documentAnchorEstablishedRenderings;
  const maxTotalScalars = longDocLedger
    ? LONG_DOC_LEDGER_LIMITS.documentAnchorTotal
    : USER_MEMORY_CONTEXT_LIMITS.documentAnchorTotal;

  // Reserve explicit user-authored character profiles first in long-doc mode
  // (<= 180 scalars, and base <= 280 -> 460 <= 720) so auto-harvested renderings never crowd them out.
  const entityProfiles = longDocLedger
    ? sanitizeEntityProfilesForAnchor(options.entityProfiles, maxTotalScalars - used)
    : [];
  const profileScalars = entityProfiles.reduce((sum, p) => sum + entityProfileScalarCount(p), 0);
  used += profileScalars;

  return {
    topic,
    sectionHeading,
    sectionPath: boundedPath,
    useSectionPath,
    activeEntities,
    entityProfiles,
    baseUsedScalars: used,
    maxPairs,
    maxTotalScalars,
    remainingRenderingScalars: Math.max(0, maxTotalScalars - used),
  };
}

/**
 * Attaches bounded `established_renderings` to a precomputed `DocumentAnchorBase`.
 * In `longDocLedger` mode, if raw renderings still exceed `base.remainingRenderingScalars`
 * or `base.maxPairs`, selects current-segment hits first (then `human` before `auto` within
 * each tier) before emitting selected pairs in Core's authority order (`human` before `auto`).
 */
export function finalizeDocumentAnchor(
  base: DocumentAnchorBase,
  establishedRenderings: readonly DocumentAnchorRenderingPayload[] = [],
  options: { longDocLedger?: boolean; currentSource?: string } = {},
): DocumentAnchorPayload | null {
  const longDocLedger = options.longDocLedger === true;

  // Deduplicate established renderings by source (one rendering per source; `human` replaces `auto`).
  type MergedEntry = {
    key: string;
    source: string;
    target: string;
    authority: DocumentAnchorRenderingAuthority;
    pairLen: number;
    originalIndex: number;
  };
  const merged = new Map<string, MergedEntry>();
  const mergedOrder: string[] = [];
  for (const item of establishedRenderings) {
    const source = trimUnicode(clipScalars(cleanControlText(item.source), USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide));
    const target = trimUnicode(clipScalars(cleanControlText(item.target), USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide));
    if (!source || !target) continue;
    const authority: DocumentAnchorRenderingAuthority = isRenderingAuthority(item.authority) ? item.authority : 'auto';
    const key = source.toLowerCase();
    const pairLen = scalarCount(source) + scalarCount(target);
    const existing = merged.get(key);
    if (!existing) {
      merged.set(key, { key, source, target, authority, pairLen, originalIndex: mergedOrder.length });
      mergedOrder.push(key);
    } else if (authority === 'human' && existing.authority !== 'human') {
      merged.set(key, { key, source, target, authority, pairLen, originalIndex: existing.originalIndex });
    }
  }

  let renderings: DocumentAnchorRenderingPayload[];
  if (longDocLedger) {
    const entries = mergedOrder.map(key => merged.get(key)!);
    const totalScalars = entries.reduce((sum, entry) => sum + entry.pairLen, 0);
    const needsTrim = entries.length > base.maxPairs || totalScalars > base.remainingRenderingScalars;
    let selected: MergedEntry[];
    if (!needsTrim) {
      selected = entries;
    } else {
      const currentSource = options.currentSource ?? '';
      const ranked = entries.map(entry => ({
        entry,
        inCurrent: currentSource.length > 0 && surfaceMatchInText(currentSource, entry.source) !== null ? 0 : 1,
        authorityRank: entry.authority === 'human' ? 0 : 1,
      }));
      ranked.sort((a, b) => (
        (a.inCurrent - b.inCurrent)
        || (a.authorityRank - b.authorityRank)
        || (a.entry.originalIndex - b.entry.originalIndex)
      ));
      selected = [];
      let usedScalars = 0;
      for (const { entry } of ranked) {
        if (selected.length >= base.maxPairs) break;
        if (usedScalars + entry.pairLen > base.remainingRenderingScalars) continue;
        selected.push(entry);
        usedScalars += entry.pairLen;
      }
    }
    const orderedOut = [
      ...selected.filter(entry => entry.authority === 'human'),
      ...selected.filter(entry => entry.authority !== 'human'),
    ];
    renderings = orderedOut.map(entry => ({
      source: entry.source,
      target: entry.target,
      authority: entry.authority,
    }));
  } else {
    renderings = [];
    let usedScalars = 0;
    for (const key of mergedOrder) {
      if (renderings.length >= base.maxPairs) break;
      const entry = merged.get(key)!;
      if (usedScalars + entry.pairLen > base.remainingRenderingScalars) break;
      renderings.push({ source: entry.source, target: entry.target });
      usedScalars += entry.pairLen;
    }
  }

  if (
    !base.topic
    && !base.sectionHeading
    && !base.useSectionPath
    && base.activeEntities.length === 0
    && renderings.length === 0
    && base.entityProfiles.length === 0
  ) {
    return null;
  }

  return {
    topic: base.topic,
    ...(base.useSectionPath ? { section_path: base.sectionPath } : { section_heading: base.sectionHeading }),
    active_entities: base.activeEntities,
    ...(renderings.length > 0 ? { established_renderings: renderings } : {}),
    ...(base.entityProfiles.length > 0 ? { entity_profiles: base.entityProfiles } : {}),
  };
}

/**
 * Extracts a bounded, read-only `DocumentAnchorBody` for segment `currentIndex` of `segments`,
 * optionally carrying established `(source, target)` renderings, a Markdown `sectionPath`,
 * and session `entityProfiles`.
 *
 * When `options.longDocLedger` is true (`long-doc-ledger-v1`, Core ADR 0026):
 * - Emits `section_path` (omitting `section_heading`) when a non-empty breadcrumb is available;
 * - Clamps `established_renderings` to at most 12 pairs and the exact remaining scalar budget
 *   after base anchor and `entity_profiles` (total <= 720), selecting current-segment hits first
 *   and emitting selected pairs in Core's authority order (`human` before `auto`);
 * - Emits `entity_profiles` (at most 6 entries / 180 scalars).
 *
 * When `options.longDocLedger` is false/omitted (pre-ledger Core):
 * - Falls back the deepest level of `sectionPath` to `section_heading` and omits `section_path`;
 * - Clamps `established_renderings` to 6 pairs / 420 scalars without `authority`;
 * - Omits `entity_profiles`.
 *
 * Returns `null` when nothing is populated (e.g. first segment with no preceding context or profiles).
 */
export function extractDocumentAnchor(
  segments: readonly string[],
  currentIndex: number,
  establishedRenderings: readonly DocumentAnchorRenderingPayload[] = [],
  options: ExtractDocumentAnchorOptions = {},
): DocumentAnchorPayload | null {
  const base = extractDocumentAnchorBase(segments, currentIndex, options);
  if (base === null) return null;
  return finalizeDocumentAnchor(base, establishedRenderings, {
    longDocLedger: options.longDocLedger === true,
    currentSource: segments[currentIndex] ?? '',
  });
}

function utf8ByteLength(text: string): number {
  return UTF8_ENCODER.encode(text).length;
}

function hasExactSurfaceMatch(haystack: string | null, needle: string): boolean {
  if (!haystack || !needle) return false;
  for (const hit of haystack.matchAll(buildSurfaceRegExp(needle, true))) {
    if (hit[0] === needle) return true;
  }
  return false;
}

function buildOfficialPairs(
  refs: readonly EstablishedRenderingPromptRef[] | null | undefined,
  direction: 'en' | 'zh',
  maxSide: number,
  sourceText: string,
  targetText: string,
): RenderingPair[] {
  if (!Array.isArray(refs) || refs.length === 0) return [];
  const ranked = refs
    .map((ref, idx) => ({ ref, idx, prio: PROMPT_REF_PRIORITY[ref.kind] }))
    .filter((item): item is { ref: EstablishedRenderingPromptRef; idx: number; prio: number } => item.prio !== undefined)
    .sort((a, b) => a.prio - b.prio || a.idx - b.idx);
  const out: RenderingPair[] = [];
  const seen = new Set<string>();
  for (const { ref } of ranked) {
    if (out.length >= WASM_ANCHOR_MAX_OFFICIAL_PAIRS) break;
    const rawSrc = trimUnicode(cleanControlText(ref.source || (direction === 'en' ? ref.zh : ref.en)));
    const rawTgt = trimUnicode(cleanControlText(direction === 'en' ? ref.en : ref.zh));
    if (!rawSrc || !rawTgt) continue;
    if (scalarCount(rawSrc) > maxSide || scalarCount(rawTgt) > maxSide) continue;
    if (!hasExactSurfaceMatch(sourceText, rawSrc) || !hasExactSurfaceMatch(targetText, rawTgt)) continue;
    const key = `${rawSrc}\u0000${rawTgt}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push([rawSrc, rawTgt]);
  }
  return out;
}

async function extractWasmAnchorRenderingsBatch(
  requests: readonly AnchorSegment[],
  signal?: AbortSignal,
): Promise<RenderingPair[][]> {
  if (requests.length === 0) return [];
  const results: RenderingPair[][] = Array.from({ length: requests.length }, () => []);
  const pendingChunk: AnchorSegment[] = [];
  const pendingIndices: number[] = [];
  let pendingBytes = 0;

  const flushChunk = async () => {
    if (pendingChunk.length === 0) return;
    const chunk = pendingChunk.splice(0, pendingChunk.length);
    const indices = pendingIndices.splice(0, pendingIndices.length);
    pendingBytes = 0;
    const outcome = await wasmAnchorExtract({ segments: chunk }, signal);
    if (!outcome.ok) {
      throw new Error(`document_anchor_extract_failed:${outcome.error.code}`);
    }
    if (!Array.isArray(outcome.data) || outcome.data.length !== chunk.length) {
      throw new Error('document_anchor_extract_failed:length_mismatch');
    }
    for (let i = 0; i < indices.length; i += 1) {
      results[indices[i]!] = outcome.data[i]?.renderings ?? [];
    }
  };

  for (let i = 0; i < requests.length; i += 1) {
    const req = requests[i]!;
    const textBytes = utf8ByteLength(req.source_text) + utf8ByteLength(req.target_text);
    if (textBytes > WASM_ANCHOR_MAX_SEGMENT_BYTES) {
      // Skip segments exceeding the Rust kernel's 64 KiB per-segment limit so one
      // oversized segment never poisons the rest of the batch with `anchor_limit`.
      continue;
    }
    let pairsBytes = 0;
    if (req.official_pairs) {
      for (const [s, t] of req.official_pairs) {
        pairsBytes += utf8ByteLength(s) + utf8ByteLength(t) + 8;
      }
    }
    const entryBytes = textBytes + pairsBytes + 64;
    if (
      pendingChunk.length >= WASM_ANCHOR_MAX_SEGMENTS
      || (pendingChunk.length > 0 && pendingBytes + entryBytes > WASM_ANCHOR_MAX_BATCH_BYTES)
    ) {
      await flushChunk();
    }
    pendingChunk.push(req);
    pendingIndices.push(i);
    pendingBytes += entryBytes;
  }

  await flushChunk();
  return results;
}

type PoolEntry = {
  key: string;
  source: string;
  target: string;
  authority: DocumentAnchorRenderingAuthority;
  pairScalars: number;
  orderIndex: number;
  lastSeenSeq: number;
  supportCount: number;
  surfaceRe: RegExp | null;
};

/**
 * Stateful accumulator for `document_anchor.established_renderings`.
 *
 * Maintains a bounded document pool (up to `poolLimit`, default 256) with source-authority
 * tracking (`human` overrides `auto` for the same source), per-entry recency, and cross-segment
 * recurrence support counts.
 *
 * - In `longDocLedger` mode: projects up to 12 pairs / 720 scalars with `authority`, strictly
 *   ranking `human` ahead of `auto`, and within each tier preferring current-segment hits,
 *   just-finished segment terms, recurring (`supportCount >= 2`) renderings, then recency.
 * - In pre-ledger mode (default): projects up to 6 pairs / 420 scalars without `authority`,
 *   still keeping `human` ahead of `auto` and preserving pre-ledger hit + recency ordering.
 */
export function createEstablishedRenderingAccumulator(
  options: EstablishedRenderingAccumulatorOptions,
): EstablishedRenderingAccumulator {
  const maxSide = USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide;
  const poolLimit = Math.max(0, Math.trunc(options.poolLimit ?? ESTABLISHED_RENDERINGS_POOL_LIMIT));
  const entries: PoolEntry[] = [];
  const entriesByKey = new Map<string, PoolEntry>();
  let totalPoolScalars = 0;
  let seq = 0;
  let nextOrderIndex = 0;

  const evictLowestAuto = (): number => {
    let victimIdx = -1;
    let victim: PoolEntry | null = null;
    for (let i = 0; i < entries.length; i += 1) {
      const candidate = entries[i]!;
      if (candidate.authority === 'human') continue;
      if (
        victim === null
        || candidate.supportCount < victim.supportCount
        || (candidate.supportCount === victim.supportCount && candidate.lastSeenSeq < victim.lastSeenSeq)
        || (
          candidate.supportCount === victim.supportCount
          && candidate.lastSeenSeq === victim.lastSeenSeq
          && candidate.orderIndex < victim.orderIndex
        )
      ) {
        victim = candidate;
        victimIdx = i;
      }
    }
    if (victimIdx >= 0 && victim) {
      entriesByKey.delete(victim.key);
      totalPoolScalars -= victim.pairScalars;
      entries.splice(victimIdx, 1);
    }
    return victimIdx;
  };

  const pushPair = (
    rawSource: string,
    rawTarget: string,
    clipOversize: boolean,
    seenSeq: number,
    authority: DocumentAnchorRenderingAuthority,
    touchedInSegment?: Set<string>,
  ) => {
    const cleanedSource = trimUnicode(cleanControlText(rawSource));
    const cleanedTarget = trimUnicode(cleanControlText(rawTarget));
    if (!cleanedSource || !cleanedTarget) return;
    if (!clipOversize && (scalarCount(cleanedSource) > maxSide || scalarCount(cleanedTarget) > maxSide)) {
      return;
    }
    const source = trimUnicode(clipScalars(cleanedSource, maxSide));
    const target = trimUnicode(clipScalars(cleanedTarget, maxSide));
    if (!source || !target) return;
    const key = source.toLowerCase();
    const existing = entriesByKey.get(key);
    if (existing) {
      if (seenSeq > existing.lastSeenSeq) existing.lastSeenSeq = seenSeq;
      if (touchedInSegment && !touchedInSegment.has(key)) {
        existing.supportCount += 1;
        touchedInSegment.add(key);
      }
      // A human-confirmed rendering overrides an earlier auto harvest for the same source.
      if (authority === 'human' && existing.authority !== 'human') {
        const newScalars = scalarCount(source) + scalarCount(target);
        totalPoolScalars += newScalars - existing.pairScalars;
        existing.source = source;
        existing.target = target;
        existing.authority = 'human';
        existing.pairScalars = newScalars;
        existing.surfaceRe = null;
      }
      return;
    }
    if (poolLimit <= 0) return;
    if (entries.length >= poolLimit) {
      if (authority !== 'human' || evictLowestAuto() < 0) return;
    }
    const pairScalars = scalarCount(source) + scalarCount(target);
    const entry: PoolEntry = {
      key,
      source,
      target,
      authority,
      pairScalars,
      orderIndex: nextOrderIndex++,
      lastSeenSeq: seenSeq,
      supportCount: 1,
      surfaceRe: null,
    };
    if (touchedInSegment) touchedInSegment.add(key);
    entriesByKey.set(key, entry);
    entries.push(entry);
    totalPoolScalars += pairScalars;
  };

  if (options.explicit) {
    for (const item of options.explicit) {
      const authority: DocumentAnchorRenderingAuthority = isRenderingAuthority(item.authority)
        ? item.authority
        : 'human';
      pushPair(item.source, item.target, true, 0, authority);
    }
  }

  const addSegments = async (
    segments: readonly EstablishedRenderingSegment[],
    signal?: AbortSignal,
  ): Promise<void> => {
    if (segments.length === 0) return;
    type PreparedSegment = {
      sourceText: string;
      segmentAuthority: DocumentAnchorRenderingAuthority;
      baselineText: string | null;
      mainReqIdx: number;
      baselineReqIdx: number | null;
    };
    const prepared: PreparedSegment[] = [];
    const wasmRequests: AnchorSegment[] = [];

    for (const segment of segments) {
      const sourceText = cleanControlText(segment.source ?? '');
      const targetText = cleanControlText(segment.target ?? '');
      if (!sourceText.trim() || !targetText.trim()) continue;
      const segmentAuthority: DocumentAnchorRenderingAuthority = isRenderingAuthority(segment.authority)
        ? segment.authority
        : 'auto';
      const baselineText = typeof segment.baselineTarget === 'string' && segment.baselineTarget.trim()
        ? cleanControlText(segment.baselineTarget)
        : null;
      const mainOfficialPairs = buildOfficialPairs(
        segment.promptReferences,
        options.direction,
        maxSide,
        sourceText,
        targetText,
      );
      const mainReqIdx = wasmRequests.length;
      wasmRequests.push({
        source_text: sourceText,
        target_text: targetText,
        ...(mainOfficialPairs.length > 0 ? { official_pairs: mainOfficialPairs } : {}),
      });
      let baselineReqIdx: number | null = null;
      if (segmentAuthority === 'human' && baselineText !== null) {
        const baselineOfficialPairs = buildOfficialPairs(
          segment.promptReferences,
          options.direction,
          maxSide,
          sourceText,
          baselineText,
        );
        baselineReqIdx = wasmRequests.length;
        wasmRequests.push({
          source_text: sourceText,
          target_text: baselineText,
          ...(baselineOfficialPairs.length > 0 ? { official_pairs: baselineOfficialPairs } : {}),
        });
      }
      prepared.push({
        sourceText,
        segmentAuthority,
        baselineText,
        mainReqIdx,
        baselineReqIdx,
      });
    }

    if (prepared.length === 0) return;

    // Await all WASM extractions BEFORE mutating accumulator state so abort or
    // kernel failure leaves the pool completely untouched.
    const harvested = await extractWasmAnchorRenderingsBatch(wasmRequests, signal);

    for (const item of prepared) {
      seq += 1;
      const touchedInSegment = new Set<string>();
      for (const entry of entries) {
        entry.surfaceRe ??= buildSurfaceRegExp(entry.source, false);
        if (entry.surfaceRe.test(item.sourceText)) {
          entry.lastSeenSeq = seq;
          entry.supportCount += 1;
          touchedInSegment.add(entry.key);
        }
      }
      // When an edited machine-translated segment provides its pre-edit baseline target,
      // compare against baseline WASM extractions so ONLY pairs whose target actually changed
      // from the baseline are promoted to `'human'`, while untouched pairs remain `'auto'`.
      let baselineTargetsBySource: Map<string, Set<string>> | null = null;
      if (item.baselineReqIdx !== null) {
        baselineTargetsBySource = new Map<string, Set<string>>();
        for (const [rawSrc, rawTgt] of harvested[item.baselineReqIdx]!) {
          const baseKey = trimUnicode(cleanControlText(rawSrc)).toLowerCase();
          const baseTarget = trimUnicode(cleanControlText(rawTgt));
          if (!baseKey || !baseTarget) continue;
          let set = baselineTargetsBySource.get(baseKey);
          if (!set) {
            set = new Set<string>();
            baselineTargetsBySource.set(baseKey, set);
          }
          set.add(baseTarget);
        }
      }
      for (const [candSrc, candTgt] of harvested[item.mainReqIdx]!) {
        let itemAuthority: DocumentAnchorRenderingAuthority = item.segmentAuthority;
        if (baselineTargetsBySource !== null) {
          const itemKey = trimUnicode(cleanControlText(candSrc)).toLowerCase();
          const itemTarget = trimUnicode(cleanControlText(candTgt));
          const baselineTargets = baselineTargetsBySource.get(itemKey);
          if (baselineTargets !== undefined) {
            if (baselineTargets.has(itemTarget)) {
              itemAuthority = 'auto';
            }
          } else if (hasExactSurfaceMatch(item.baselineText, itemTarget)) {
            // Baseline could not pair this source (e.g. line-count mismatch before a newline-only fix),
            // and the candidate target already appeared verbatim in the baseline: keep it `auto`.
            itemAuthority = 'auto';
          }
        }
        pushPair(candSrc, candTgt, false, seq, itemAuthority, touchedInSegment);
      }
    }
  };

  return {
    addSegment(segment: EstablishedRenderingSegment, signal?: AbortSignal): Promise<void> {
      return addSegments([segment], signal);
    },

    addSegments,

    project(proj: EstablishedRenderingProjectionOptions = {}): DocumentAnchorRenderingPayload[] {
      const longDocLedger = proj.longDocLedger === true;
      const defaultMaxPairs = longDocLedger
        ? LONG_DOC_LEDGER_LIMITS.documentAnchorEstablishedRenderings
        : USER_MEMORY_CONTEXT_LIMITS.documentAnchorEstablishedRenderings;
      const defaultMaxTotal = longDocLedger
        ? LONG_DOC_LEDGER_LIMITS.documentAnchorTotal
        : USER_MEMORY_CONTEXT_LIMITS.documentAnchorTotal;
      const maxPairs = Math.max(
        0,
        Math.min(defaultMaxPairs, Math.trunc(proj.maxPairs ?? defaultMaxPairs)),
      );
      const maxTotal = Math.max(
        0,
        Math.min(defaultMaxTotal, Math.trunc(proj.maxTotalScalars ?? defaultMaxTotal)),
      );
      if (maxPairs === 0 || maxTotal === 0 || entries.length === 0) return [];

      const needsTrim = entries.length > maxPairs || totalPoolScalars > maxTotal;

      if (longDocLedger) {
        let selected: PoolEntry[];
        if (!needsTrim) {
          selected = [...entries];
        } else {
          // Select within exact remaining budget by relevance first (Tier 0: hits currentSource,
          // Tier 1: seen in just-finished segment, Tier 2: earlier segments), and strictly
          // `human` before `auto` inside each relevance tier (so unrelated historical `human`
          // pairs never starve a current-segment hit).
          const currentSource = proj.currentSource ?? '';
          const hasCurrent = currentSource.length > 0;
          const annotated = entries.map((entry) => {
            let tier: number;
            if (hasCurrent) {
              entry.surfaceRe ??= buildSurfaceRegExp(entry.source, false);
              if (entry.surfaceRe.test(currentSource)) tier = 0;
              else if (seq > 0 && entry.lastSeenSeq === seq) tier = 1;
              else tier = 2;
            } else {
              tier = 2;
            }
            return {
              entry,
              tier,
              authorityRank: entry.authority === 'human' ? 0 : 1,
              recurringRank: entry.supportCount >= 2 ? 0 : 1,
            };
          });
          annotated.sort((a, b) => {
            if (a.tier !== b.tier) return a.tier - b.tier;
            if (a.authorityRank !== b.authorityRank) return a.authorityRank - b.authorityRank;
            if (a.tier === 0) {
              return (b.entry.supportCount - a.entry.supportCount) || (a.entry.orderIndex - b.entry.orderIndex);
            }
            if (a.tier === 1) {
              return (b.entry.supportCount - a.entry.supportCount) || (b.entry.orderIndex - a.entry.orderIndex);
            }
            if (a.recurringRank !== b.recurringRank) return a.recurringRank - b.recurringRank;
            if (a.recurringRank === 0) {
              return (b.entry.supportCount - a.entry.supportCount)
                || (b.entry.lastSeenSeq - a.entry.lastSeenSeq)
                || (a.entry.orderIndex - b.entry.orderIndex);
            }
            return hasCurrent
              ? (b.entry.lastSeenSeq - a.entry.lastSeenSeq) || (b.entry.orderIndex - a.entry.orderIndex)
              : (a.entry.orderIndex - b.entry.orderIndex);
          });
          selected = [];
          let usedScalars = 0;
          for (const { entry } of annotated) {
            if (selected.length >= maxPairs) break;
            if (usedScalars + entry.pairScalars > maxTotal) continue;
            selected.push(entry);
            usedScalars += entry.pairScalars;
          }
        }
        // Emit selected entries in Core's authority order (`human` before `auto`), preserving
        // selection order inside each authority group.
        const orderedOut = [
          ...selected.filter(entry => entry.authority === 'human'),
          ...selected.filter(entry => entry.authority !== 'human'),
        ];
        return orderedOut.map(pair => ({
          source: pair.source,
          target: pair.target,
          authority: pair.authority,
        }));
      }

      // Pre-ledger mode (6 pairs / 420 scalars, no authority): preserve legacy hit + recency order.
      let ordered: readonly PoolEntry[] = entries;
      if (proj.currentSource && needsTrim) {
        const currentSource = proj.currentSource;
        const hits: PoolEntry[] = [];
        const misses: PoolEntry[] = [];
        for (const entry of entries) {
          entry.surfaceRe ??= buildSurfaceRegExp(entry.source, false);
          if (entry.surfaceRe.test(currentSource)) hits.push(entry);
          else misses.push(entry);
        }
        misses.sort((a, b) => (b.lastSeenSeq - a.lastSeenSeq) || (b.orderIndex - a.orderIndex));
        ordered = [...hits, ...misses];
      }

      const out: DocumentAnchorRenderingPayload[] = [];
      let usedScalars = 0;
      for (const pair of ordered) {
        if (out.length >= maxPairs) break;
        if (usedScalars + pair.pairScalars > maxTotal) continue;
        out.push({ source: pair.source, target: pair.target });
        usedScalars += pair.pairScalars;
      }
      return out;
    },

    poolSize(): number {
      return entries.length;
    },
  };
}

/**
 * Deterministic extraction of `document_anchor.established_renderings` from
 * earlier completed/confirmed segments (and optional explicit human choices),
 * delegating per-segment candidate harvesting to the shared Rust WASM kernel
 * (`document-anchor-extract-v1`).
 *
 * Enforces source-authority deduplication (`human` overrides `auto`) inside a bounded
 * document pool (default 256 pairs), and caps projected output to 12 pairs / 720 scalars
 * (with `authority`) in `longDocLedger` mode or 6 pairs / 420 scalars (without `authority`)
 * in pre-ledger mode.
 */
export async function extractEstablishedRenderings(
  segments: readonly EstablishedRenderingSegment[],
  options: ExtractEstablishedRenderingsOptions,
): Promise<DocumentAnchorRenderingPayload[]> {
  const acc = createEstablishedRenderingAccumulator({
    direction: options.direction,
    explicit: options.explicit,
    poolLimit: options.poolLimit,
  });
  await acc.addSegments(segments, options.signal);
  return acc.project({
    currentSource: options.currentSource,
    longDocLedger: options.longDocLedger,
    maxPairs: options.maxPairs,
    maxTotalScalars: options.maxTotalScalars,
  });
}
