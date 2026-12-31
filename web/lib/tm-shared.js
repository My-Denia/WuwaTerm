// @ts-check
// Shared pure rules for portable Translation Memory (`wuwaterm-tm-v1`): constants,
// RFC 3339 instant comparison, canonical field order, candidate identity, single-witness
// provenance merging, and confirmation validation/updates. Browser- and Node-safe.
import { sha256Hex } from './sha256.js';

export const TM_FORMAT = 'wuwaterm-tm-v1';
export const TM_SCHEMA_VERSION = 1;
export const TM_DIRECTION_VALUES = /** @type {readonly ['en', 'zh']} */ (Object.freeze(['en', 'zh']));
export const TM_ORIGIN_HUMAN = 'human_confirmed';
export const TM_ORIGIN_IMPORTED = 'imported_confirmed';
export const TM_ORIGIN_VALUES = /** @type {readonly ['human_confirmed', 'imported_confirmed']} */ (
  Object.freeze([TM_ORIGIN_HUMAN, TM_ORIGIN_IMPORTED])
);

export const MAX_TM_ENTRIES = 10_000;
export const MAX_TM_BYTES = 8 * 1_048_576;
export const MAX_USE_COUNT = 2_147_483_647;

export const TM_LIMITS = Object.freeze({
  source: Object.freeze({ min: 1, max: 2_000 }),
  target: Object.freeze({ min: 1, max: 2_000 }),
  note: Object.freeze({ min: 0, max: 160 }),
  revision: Object.freeze({ min: 1, max: 128 }),
});

export const HASH_HEX = /^[0-9a-f]{64}$/u;
export const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

const TIMESTAMP = /^(\d{4})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])T([01]\d|2[0-3]):([0-5]\d):([0-5]\d)(?:\.(\d{1,9}))?Z$/;
const UTF8_ENCODER = new TextEncoder();

/**
 * @typedef {{
 *   direction: 'en' | 'zh', source_text: string, target_text: string,
 *   prev_source_hash: string | null, next_source_hash: string | null,
 *   origin: 'human_confirmed' | 'imported_confirmed',
 *   terms_db_revision: string | null, game_version: string | null,
 *   note: string, use_count: number, created_at: string, updated_at: string,
 * }} CanonicalTmEntry
 * @typedef {{
 *   direction: 'en' | 'zh', sourceText: string, targetText: string,
 *   prevHash: string | null, nextHash: string | null,
 *   origin: 'human_confirmed' | 'imported_confirmed',
 *   termsDbRevision: string | null | undefined, gameVersion: string | null | undefined, note: string,
 * }} ValidatedTmConfirmCandidate
 * @typedef {{
 *   status: 'invalid',
 *   error: 'field_required' | 'field_too_long' | 'field_invalid' | 'unconfirmed_origin',
 *   field?: 'source' | 'target' | 'note', max?: number,
 * }} TmConfirmInvalid
 */

/** @param {string} text @returns {number} */
export const scalarLength = text => Array.from(text).length;

/** @param {number} year @param {number} month @returns {number} */
const daysIn = (year, month) => (
  month === 2 ? (year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28)
    : ([4, 6, 9, 11].includes(month) ? 30 : 31)
);

/** @param {unknown} value @returns {value is string} */
export function isTmTimestamp(value) {
  if (typeof value !== 'string') return false;
  const m = TIMESTAMP.exec(value);
  return !!m && Number(m[3]) <= daysIn(Number(m[1]), Number(m[2]));
}

/** @param {Date} [now] @returns {string} */
export const tmNow = (now = new Date()) => now.toISOString().replace(/\.\d{3}Z$/, 'Z');

/** @param {string} a @param {string} b @returns {number} */
export function compareInstants(a, b) {
  const ma = TIMESTAMP.exec(a);
  const mb = TIMESTAMP.exec(b);
  if (!ma || !mb) return 0;
  const msA = Date.UTC(Number(ma[1]), Number(ma[2]) - 1, Number(ma[3]), Number(ma[4]), Number(ma[5]), Number(ma[6]));
  const msB = Date.UTC(Number(mb[1]), Number(mb[2]) - 1, Number(mb[3]), Number(mb[4]), Number(mb[5]), Number(mb[6]));
  if (msA !== msB) return msA < msB ? -1 : 1;
  const fracA = Number((ma[7] ?? '').padEnd(9, '0'));
  const fracB = Number((mb[7] ?? '').padEnd(9, '0'));
  return fracA === fracB ? 0 : fracA < fracB ? -1 : 1;
}

/** @param {string} text @returns {string} */
export const sourceHash = text => sha256Hex(text);

/** @param {string} text @returns {string} */
export const normalizeSource = text => text.trim().replace(/\s+/gu, ' ');

/** @param {string | null | undefined} text @returns {string | null} */
export const contextHash = text => (typeof text === 'string' && text.trim() ? sourceHash(text) : null);

/** @param {CanonicalTmEntry} entry @returns {CanonicalTmEntry} */
export function canonicalTmEntry(entry) {
  return {
    direction: entry.direction,
    source_text: entry.source_text,
    target_text: entry.target_text,
    prev_source_hash: entry.prev_source_hash ?? null,
    next_source_hash: entry.next_source_hash ?? null,
    origin: entry.origin,
    terms_db_revision: entry.terms_db_revision ?? null,
    game_version: entry.game_version ?? null,
    note: entry.note ?? '',
    use_count: entry.use_count,
    created_at: entry.created_at,
    updated_at: entry.updated_at,
  };
}

/** @param {Pick<CanonicalTmEntry, 'direction' | 'source_text' | 'prev_source_hash' | 'next_source_hash' | 'target_text'>} entry @returns {string} */
export function tmEntryIdentity(entry) {
  return `${entry.direction}\u0000${sourceHash(entry.source_text)}\u0000${entry.prev_source_hash ?? ''}\u0000${entry.next_source_hash ?? ''}\u0000${entry.target_text}`;
}

/** Exact UTF-8 byte length of one entry inside a canonical `wuwaterm-tm-v1` JSON document (excluding `,\n`). @param {CanonicalTmEntry} entry @returns {number} */
export function formattedTmEntryByteLength(entry) {
  const json = JSON.stringify(canonicalTmEntry(entry), null, 2);
  return UTF8_ENCODER.encode(json).byteLength + json.split('\n').length * 4;
}

/**
 * Merges an incoming entry into an existing entry with the same candidate identity.
 * Keeps a single provenance witness (aligned with Windows `translation_memory.py`):
 * prefers local revision, filling a missing game version only within that same revision,
 * or adopts the incoming pair as a whole when local has no revision and incoming does.
 * @param {CanonicalTmEntry} existing
 * @param {CanonicalTmEntry} incoming
 * @returns {CanonicalTmEntry}
 */
export function mergeTmEntryPair(existing, incoming) {
  const existingRev = existing.terms_db_revision ?? null;
  const incomingRev = incoming.terms_db_revision ?? null;
  const existingGame = existing.game_version ?? null;
  const incomingGame = incoming.game_version ?? null;
  const useImport = (existingRev === null && incomingRev !== null)
    || (existingRev === incomingRev && existingGame === null);
  return canonicalTmEntry({
    direction: existing.direction,
    source_text: existing.source_text,
    target_text: existing.target_text,
    prev_source_hash: existing.prev_source_hash ?? null,
    next_source_hash: existing.next_source_hash ?? null,
    origin: existing.origin === TM_ORIGIN_HUMAN || incoming.origin === TM_ORIGIN_HUMAN ? TM_ORIGIN_HUMAN : TM_ORIGIN_IMPORTED,
    terms_db_revision: useImport ? incomingRev : existingRev,
    game_version: useImport ? incomingGame : existingGame,
    note: existing.note || (incoming.note ?? ''),
    use_count: Math.max(existing.use_count, incoming.use_count),
    created_at: compareInstants(existing.created_at, incoming.created_at) <= 0 ? existing.created_at : incoming.created_at,
    updated_at: compareInstants(existing.updated_at, incoming.updated_at) >= 0 ? existing.updated_at : incoming.updated_at,
  });
}

/**
 * Validates one confirmation candidate across page memory, batch confirm, and SQLite.
 * @param {unknown} candidate
 * @returns {{ ok: true, value: ValidatedTmConfirmCandidate } | { ok: false, invalid: TmConfirmInvalid }}
 */
export function validateTmConfirmCandidate(candidate) {
  if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) {
    return { ok: false, invalid: { status: 'invalid', error: 'field_invalid', field: 'source' } };
  }
  const c = /** @type {Record<string, unknown>} */ (candidate);
  const originRaw = c.origin ?? TM_ORIGIN_HUMAN;
  if (typeof originRaw !== 'string' || !/** @type {readonly string[]} */ (TM_ORIGIN_VALUES).includes(originRaw)) {
    return { ok: false, invalid: { status: 'invalid', error: 'unconfirmed_origin' } };
  }
  if (typeof c.direction !== 'string' || !/** @type {readonly string[]} */ (TM_DIRECTION_VALUES).includes(c.direction)) {
    return { ok: false, invalid: { status: 'invalid', error: 'field_invalid', field: 'source' } };
  }
  /** @param {'source' | 'target' | 'note'} field @param {unknown} value @param {number} min @param {number} max @returns {TmConfirmInvalid | null} */
  const checkText = (field, value, min, max) => {
    if (typeof value !== 'string' || value.includes('\u0000') || LONE_SURROGATE.test(value)) {
      return { status: 'invalid', error: 'field_invalid', field };
    }
    if (field !== 'note' && !normalizeSource(value)) return { status: 'invalid', error: 'field_required', field };
    const len = scalarLength(value);
    if (len < min) return { status: 'invalid', error: 'field_required', field };
    if (len > max) return { status: 'invalid', error: 'field_too_long', field, max };
    return null;
  };
  if (c.note !== undefined && typeof c.note !== 'string') {
    return { ok: false, invalid: { status: 'invalid', error: 'field_invalid', field: 'note' } };
  }
  const note = (c.note ?? '').trim();
  const problem = checkText('source', c.sourceText, TM_LIMITS.source.min, TM_LIMITS.source.max)
    ?? checkText('target', c.targetText, TM_LIMITS.target.min, TM_LIMITS.target.max)
    ?? checkText('note', note, TM_LIMITS.note.min, TM_LIMITS.note.max);
  if (problem) return { ok: false, invalid: problem };

  /** @param {unknown} value */
  const validRevision = value => (
    value === undefined || value === null
    || (typeof value === 'string' && !value.includes('\u0000') && !LONE_SURROGATE.test(value)
      && scalarLength(value) >= TM_LIMITS.revision.min && scalarLength(value) <= TM_LIMITS.revision.max)
  );
  if (!validRevision(c.termsDbRevision) || !validRevision(c.gameVersion)) {
    return { ok: false, invalid: { status: 'invalid', error: 'field_invalid', field: 'source' } };
  }

  return {
    ok: true,
    value: {
      direction: /** @type {'en' | 'zh'} */ (c.direction),
      sourceText: /** @type {string} */ (c.sourceText),
      targetText: /** @type {string} */ (c.targetText),
      prevHash: contextHash(/** @type {string | null | undefined} */ (c.prevSource)),
      nextHash: contextHash(/** @type {string | null | undefined} */ (c.nextSource)),
      origin: /** @type {'human_confirmed' | 'imported_confirmed'} */ (originRaw),
      termsDbRevision: /** @type {string | null | undefined} */ (c.termsDbRevision),
      gameVersion: /** @type {string | null | undefined} */ (c.gameVersion),
      note,
    },
  };
}

/** @param {ValidatedTmConfirmCandidate} value @param {string} stamp @returns {CanonicalTmEntry} */
export function createConfirmedTmEntry(value, stamp) {
  return canonicalTmEntry({
    direction: value.direction,
    source_text: value.sourceText,
    target_text: value.targetText,
    prev_source_hash: value.prevHash,
    next_source_hash: value.nextHash,
    origin: value.origin,
    terms_db_revision: value.termsDbRevision ?? null,
    game_version: value.gameVersion ?? null,
    note: value.note,
    use_count: 1,
    created_at: stamp,
    updated_at: stamp,
  });
}

/** @param {CanonicalTmEntry} existing @param {Pick<ValidatedTmConfirmCandidate, 'origin' | 'termsDbRevision' | 'gameVersion' | 'note'>} value @param {string} stamp @returns {CanonicalTmEntry} */
export function applyTmConfirmationUpdate(existing, value, stamp) {
  const existingRev = existing.terms_db_revision ?? null;
  const nextRevision = value.termsDbRevision !== undefined ? (value.termsDbRevision ?? null) : existingRev;
  const nextGameVersion = value.gameVersion !== undefined
    ? (value.gameVersion ?? null)
    : (nextRevision !== existingRev ? null : (existing.game_version ?? null));
  return canonicalTmEntry({
    direction: existing.direction,
    source_text: existing.source_text,
    target_text: existing.target_text,
    prev_source_hash: existing.prev_source_hash ?? null,
    next_source_hash: existing.next_source_hash ?? null,
    origin: existing.origin === TM_ORIGIN_HUMAN || value.origin === TM_ORIGIN_HUMAN ? TM_ORIGIN_HUMAN : TM_ORIGIN_IMPORTED,
    terms_db_revision: nextRevision,
    game_version: nextGameVersion,
    note: value.note || (existing.note ?? ''),
    use_count: Math.min(MAX_USE_COUNT, existing.use_count + 1),
    created_at: existing.created_at,
    updated_at: stamp,
  });
}
