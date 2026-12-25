import { sha256Hex } from './sha256.js';

// Only aggregate admission windows belong here. No Request/headers/visitor keys.
export const POOL_LIMITS = Object.freeze({
  upstreamPerMinute: 6,
  translationsPerMinute: 1,
  termsPerDay: 240,
  translationsPerDay: 30,
  charactersPerDay: 12_000,
  metaPerDay: 60,
  reviewsPerDay: 60,
});
const ACQUIRE_TIMEOUT_MS = 1_000;
const HEADERS = { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store', 'x-robots-tag': 'noindex, nofollow, noarchive' };

function response(status, body, retry) {
  return new Response(JSON.stringify(body), { status, headers: { ...HEADERS, ...(retry ? { 'retry-after': String(retry) } : {}) } });
}
function deny(reason, retry = 0) {
  const status = reason.endsWith('_exhausted') || reason === 'shared_pool_busy' ? 429 : 503;
  return { ok: false, response: response(status, { status: 'unavailable', reason, ...(retry ? { retry_after_seconds: retry } : {}) }, retry) };
}
function configured(environment) {
  const mode = environment?.WUWATERM_RUNTIME_MODE;
  if (mode !== undefined && mode !== 'public' && mode !== 'selfhost') return false;
  const limits = mode === 'selfhost' ? environment?.WUWATERM_LOCAL_LIMITS : POOL_LIMITS;
  return (mode === 'selfhost' || environment?.WUWATERM_SHARED_POOL_ENABLED === 'true')
    && limits && Object.keys(POOL_LIMITS).every(key => Number.isSafeInteger(limits[key]) && limits[key] > 0)
    && ['true', 'false'].includes(environment?.WUWATERM_TRANSLATION_ENABLED)
    && typeof environment?.DB?.prepare === 'function';
}

// A single SQLite statement owns all checks and increments. No read-before-write
// or multi-counter partial admission. unixepoch is evaluated by the database.
// Characters (?3) are only checked here: they are charged with the result (CHARGE_SQL).
const SQL = `INSERT INTO shared_pool
  (id, second_key, minute_key, day_key, upstream_used, translation_minute_used, terms_used, translation_used, character_used, meta_used, review_used)
  SELECT 1, unixepoch(), unixepoch()/60, unixepoch()/86400, 1, ?1, ?2, ?1, 0, ?4, ?11
  WHERE ?1=0 OR ?3<=?9
  ON CONFLICT(id) DO UPDATE SET
    second_key=excluded.second_key, minute_key=excluded.minute_key, day_key=excluded.day_key,
    upstream_used=(CASE WHEN minute_key=excluded.minute_key THEN upstream_used ELSE 0 END)+1,
    translation_minute_used=(CASE WHEN minute_key=excluded.minute_key THEN translation_minute_used ELSE 0 END)+?1,
    terms_used=(CASE WHEN day_key=excluded.day_key THEN terms_used ELSE 0 END)+?2,
    translation_used=(CASE WHEN day_key=excluded.day_key THEN translation_used ELSE 0 END)+?1,
    character_used=(CASE WHEN day_key=excluded.day_key THEN character_used ELSE 0 END),
    meta_used=(CASE WHEN day_key=excluded.day_key THEN meta_used ELSE 0 END)+?4,
    review_used=(CASE WHEN day_key=excluded.day_key THEN review_used ELSE 0 END)+?11
  WHERE second_key < excluded.second_key
    AND minute_key <= excluded.minute_key AND day_key <= excluded.day_key
    AND (CASE WHEN minute_key=excluded.minute_key THEN upstream_used ELSE 0 END) < ?5
    AND (?1=0 OR (CASE WHEN minute_key=excluded.minute_key THEN translation_minute_used ELSE 0 END) < ?6)
    AND (?2=0 OR (CASE WHEN day_key=excluded.day_key THEN terms_used ELSE 0 END) < ?7)
    AND (?1=0 OR (CASE WHEN day_key=excluded.day_key THEN translation_used ELSE 0 END) < ?8)
    AND (?1=0 OR (CASE WHEN day_key=excluded.day_key THEN character_used ELSE 0 END)+?3 <= ?9)
    AND (?4=0 OR (CASE WHEN day_key=excluded.day_key THEN meta_used ELSE 0 END) < ?10)
    AND (?11=0 OR (CASE WHEN day_key=excluded.day_key THEN review_used ELSE 0 END) < ?12)
  RETURNING *, unixepoch() AS clock`;

const SNAPSHOT_SQL = `SELECT unixepoch() AS clock,
  COALESCE(second_key,0) AS second_key, COALESCE(minute_key,0) AS minute_key, COALESCE(day_key,0) AS day_key,
  COALESCE(upstream_used,0) AS upstream_used, COALESCE(translation_minute_used,0) AS translation_minute_used,
  COALESCE(terms_used,0) AS terms_used, COALESCE(translation_used,0) AS translation_used,
  COALESCE(character_used,0) AS character_used, COALESCE(meta_used,0) AS meta_used,
  COALESCE(review_used,0) AS review_used
  FROM (SELECT 1) LEFT JOIN shared_pool ON id=1`;

function validRow(row, environment) {
  if (!row || typeof row !== 'object') return false;
  return ['clock', 'second_key', 'minute_key', 'day_key', 'upstream_used', 'translation_minute_used', 'terms_used', 'translation_used', 'character_used', 'meta_used', 'review_used']
    .every(key => Number.isSafeInteger(row[key]) && row[key] >= 0)
    && row.clock > 0
    && (environment.WUWATERM_RUNTIME_MODE === 'selfhost' || (
    row.upstream_used <= POOL_LIMITS.upstreamPerMinute
    && row.translation_minute_used <= POOL_LIMITS.translationsPerMinute
    && row.terms_used <= POOL_LIMITS.termsPerDay
    && row.translation_used <= POOL_LIMITS.translationsPerDay
    && row.character_used <= POOL_LIMITS.charactersPerDay
    && row.meta_used <= POOL_LIMITS.metaPerDay
    && row.review_used <= POOL_LIMITS.reviewsPerDay));
}

// Adds the characters of one finished translation, or nothing when they do not fit. Rolls over UTC midnight by itself, because a
// long stream can outlive the day it was admitted on.
const CHARGE_SQL = `UPDATE shared_pool SET
  day_key = unixepoch()/86400,
  terms_used = CASE WHEN day_key = unixepoch()/86400 THEN terms_used ELSE 0 END,
  translation_used = CASE WHEN day_key = unixepoch()/86400 THEN translation_used ELSE 0 END,
  meta_used = CASE WHEN day_key = unixepoch()/86400 THEN meta_used ELSE 0 END,
  review_used = CASE WHEN day_key = unixepoch()/86400 THEN review_used ELSE 0 END,
  character_used = (CASE WHEN day_key = unixepoch()/86400 THEN character_used ELSE 0 END) + ?1
  WHERE id = 1 AND day_key <= unixepoch()/86400
    AND (CASE WHEN day_key = unixepoch()/86400 THEN character_used ELSE 0 END) + ?1 <= ?2
  RETURNING character_used`;

async function bounded(operation) {
  // This deadline bounds dispatch, not D1 cancellation. A late write may still
  // commit after rejection; it stays counted, with no retry.
  let timer;
  const started = performance.now();
  try {
    const result = await Promise.race([
      operation(),
      new Promise((_, reject) => { timer = setTimeout(() => reject(Error('quota_timeout')), ACQUIRE_TIMEOUT_MS); }),
    ]);
    if (performance.now() - started >= ACQUIRE_TIMEOUT_MS) throw Error('stale_quota');
    return result;
  } finally { clearTimeout(timer); }
}

function snapshot(row, environment) {
  const limits = environment.WUWATERM_RUNTIME_MODE === 'selfhost' ? environment.WUWATERM_LOCAL_LIMITS : POOL_LIMITS;
  const sameDay = row.day_key === Math.floor(row.clock / 86400);
  const sameMinute = row.minute_key === Math.floor(row.clock / 60);
  const daily = (field, limit) => ({ used: sameDay ? row[field] : 0, limit, remaining: Math.max(0, limit - (sameDay ? row[field] : 0)) });
  return {
    status: 'available', shared: environment.WUWATERM_RUNTIME_MODE !== 'selfhost', fairness_guaranteed: false,
    translation_enabled: environment.WUWATERM_TRANSLATION_ENABLED === 'true',
    terms: daily('terms_used', limits.termsPerDay),
    translations: daily('translation_used', limits.translationsPerDay),
    characters: daily('character_used', limits.charactersPerDay),
    reviews: daily('review_used', limits.reviewsPerDay),
    upstream: { used: sameMinute ? row.upstream_used : 0, limit: limits.upstreamPerMinute },
    reset_at: new Date((Math.floor(row.clock / 86400) + 1) * 86400_000).toISOString(),
    retry_after_seconds: 60 - row.clock % 60,
  };
}

/** Counts one request against the pool. `characters` is what the day must still have room for, not a charge; `left` is that room. */
export async function admitRequest(environment, kind, characters = 0) {
  if (!configured(environment)) return deny('shared_pool_unavailable');
  if (!['terms', 'translations', 'meta', 'review'].includes(kind) || !Number.isSafeInteger(characters) || characters < 0 || characters > 2000 || (kind === 'translations' && characters === 0) || (kind === 'review' && characters !== 0)) return deny('shared_pool_unavailable');
  if (kind === 'translations' && environment.WUWATERM_TRANSLATION_ENABLED !== 'true') return deny('translation_disabled');
  const limits = environment.WUWATERM_RUNTIME_MODE === 'selfhost' ? environment.WUWATERM_LOCAL_LIMITS : POOL_LIMITS;
  let row;
  try {
    row = await bounded(() => environment.DB.prepare(SQL).bind(
      Number(kind === 'translations'), Number(kind === 'terms'), kind === 'translations' ? characters : 0, Number(kind === 'meta'),
      limits.upstreamPerMinute, limits.translationsPerMinute, limits.termsPerDay,
      limits.translationsPerDay, limits.charactersPerDay, limits.metaPerDay,
      Number(kind === 'review'), limits.reviewsPerDay,
    ).first());
  } catch {
    // The admission itself never answered, so nothing is known about the pool:
    // fail closed before any upstream call. An admission that commits late stays
    // counted, and the caller is told only that the pool is unavailable.
    return deny('shared_pool_unavailable');
  }
  if (row !== null) {
    if (!validRow(row, environment) || row.second_key !== row.clock || row.minute_key !== Math.floor(row.clock / 60) || row.day_key !== Math.floor(row.clock / 86400)) return deny('shared_pool_unavailable');
    return { ok: true, left: limits.charactersPerDay - row.character_used };
  }
  // The admission answered and declined, so the database is demonstrably live;
  // this read only names the refusal and can never grant admission. Its own
  // failure is therefore not an outage: under contention the classification read
  // is the statement most likely to pass the 1s deadline, and answering 503 there
  // claimed unavailability the database had just disproved. Busy with the
  // shortest retry tells the truth and keeps the refusal class stable.
  try {
    const current = await bounded(() => environment.DB.prepare(SNAPSHOT_SQL).first());
    if (!validRow(current, environment)) return deny('shared_pool_unavailable');
    const s = snapshot(current, environment); const untilDay = 86400 - current.clock % 86400;
    if (kind === 'translations' && (!s.translations.remaining || s.characters.remaining < characters)) return deny('translation_pool_exhausted', untilDay);
    if (kind === 'terms' && !s.terms.remaining) return deny('terms_pool_exhausted', untilDay);
    const sameDay = current.day_key === Math.floor(current.clock / 86400);
    if (kind === 'meta' && sameDay && current.meta_used >= limits.metaPerDay) return deny('meta_pool_exhausted', untilDay);
    if (kind === 'review' && sameDay && current.review_used >= limits.reviewsPerDay) return deny('reviews_pool_exhausted', untilDay);
    const minuteFull = current.minute_key === Math.floor(current.clock / 60)
      && (current.upstream_used >= limits.upstreamPerMinute
        || (kind === 'translations' && current.translation_minute_used >= limits.translationsPerMinute));
    if (current.second_key > current.clock) return deny('shared_pool_unavailable');
    return deny('shared_pool_busy', minuteFull ? s.retry_after_seconds : 1);
  } catch { return deny('shared_pool_busy', 1); }
}

/** Charges the characters of a result that is ready to be sent. Not `ok` means it must not be sent; `response` says why. */
export async function chargeCharacters(environment, characters) {
  const { charactersPerDay } = environment.WUWATERM_RUNTIME_MODE === 'selfhost' ? environment.WUWATERM_LOCAL_LIMITS : POOL_LIMITS;
  try {
    const row = await bounded(() => environment.DB.prepare(CHARGE_SQL).bind(characters, charactersPerDay).first());
    if (row === null) return { ...deny('translation_pool_exhausted', 86400 - Math.floor(Date.now() / 1000) % 86400), exhausted: true };
    return { ok: true, left: charactersPerDay - row.character_used };
  } catch { return { ...deny('shared_pool_unavailable'), exhausted: false }; }
}

// The units charged for lately and how often each may go out again for that charge: a pause, a closed page, a lost connection or a
// second one asks for the same text again. Kept in memory like the proxy's other caches, as a digest and a count, never stored: when
// the process goes, a repeat is charged again. The count bounds what one charge can make Core translate.
const paidUnits = new WeakMap();
const PAID_UNITS_LIMIT = 512;
const RESENDS_PER_CHARGE = 3;
function paidUnit(environment, direction, text) {
  if (!paidUnits.has(environment)) paidUnits.set(environment, new Map());
  return { paid: paidUnits.get(environment), unit: sha256Hex(`${direction}\n${text}`) };
}

/** Whether a unit Core has only announced can be charged once it is finished. Writes nothing; `chargeUnit` decides, so no answer is a yes. */
export async function unitFits(environment, direction, text) {
  const { paid, unit } = paidUnit(environment, direction, text);
  if (paid.has(unit)) return true;
  try {
    const row = await bounded(() => environment.DB.prepare(SNAPSHOT_SQL).first());
    return snapshot(row, environment).characters.remaining >= Array.from(text).length;
  } catch { return true; }
}

/** Charges one document unit that is ready to be sent, unless the same text was charged for lately. */
export async function chargeUnit(environment, direction, text) {
  const { paid, unit } = paidUnit(environment, direction, text);
  // While a charge is being written its promise stands in for the count, and a second stream with the same unit waits for the answer.
  // There is none when the first caller left and the Worker ended that request: the write may have landed, so the unit counts as charged.
  const charging = paid.get(unit);
  if (charging instanceof Promise) await bounded(() => charging).catch(() => paid.set(unit, RESENDS_PER_CHARGE));
  const resends = paid.get(unit);
  if (resends > 0) {
    if (resends > 1) paid.set(unit, resends - 1); else paid.delete(unit);
    return { ok: true };
  }
  const charge = chargeCharacters(environment, Array.from(text).length);
  paid.set(unit, charge);
  const charged = await charge;
  if (charged.exhausted) paid.delete(unit); else paid.set(unit, RESENDS_PER_CHARGE);
  if (paid.size > PAID_UNITS_LIMIT) paid.delete(paid.keys().next().value);
  return charged;
}

export async function poolStatus(environment) {
  if (!configured(environment)) return deny('shared_pool_unavailable').response;
  try {
    const row = await bounded(() => environment.DB.prepare(SNAPSHOT_SQL).first());
    if (!validRow(row, environment)) return deny('shared_pool_unavailable').response;
    return response(200, snapshot(row, environment));
  } catch { return deny('shared_pool_unavailable').response; }
}
