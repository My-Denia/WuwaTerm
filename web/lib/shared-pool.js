import { revisionOf } from './review-report.js';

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

const COUNTERS = ['second_key', 'minute_key', 'day_key', 'upstream_used', 'translation_minute_used', 'terms_used', 'translation_used', 'character_used', 'meta_used', 'review_used', 'resends_used'];
// Something under the key `run` (a translation's, or one unit's) was charged for today, has a free send left, and is not among the
// unit keys in `received`.
const OWED = (run, received) => `CASE WHEN ${run} IS NULL THEN 0 ELSE
  EXISTS (SELECT 1 FROM json_each(shared_pool.receipts) WHERE value > 0 AND instr(key, ${run}) = 1 AND instr(${received}, key) = 0) END`;

// A single SQLite statement owns all checks and increments. No read-before-write
// or multi-counter partial admission. unixepoch is evaluated by the database.
// Characters (?3) are only checked here: they are charged with the result (CHARGE_SQL).
// Decide which budget pays before incrementing it. The receipt of a known
// unit or a fully paid set of units (?15) identifies a resend even before
// the daily limit. A partial match never unlocks the whole stream.
const SQL = `WITH admission AS MATERIALIZED (
    SELECT ?1 AND day_key=unixepoch()/86400 AND
      (translation_used>=?8 OR (?15 IS NOT NULL AND json_type(receipts, '$."' || ?15 || '"') IS NOT NULL)) AS resend
    FROM shared_pool WHERE id=1
  )
  INSERT INTO shared_pool
  (id, second_key, minute_key, day_key, upstream_used, translation_minute_used, terms_used, translation_used, character_used, meta_used, review_used)
  SELECT 1, unixepoch(), unixepoch()/60, unixepoch()/86400, 1, ?1, ?2, ?1, 0, ?4, ?11
  FROM (SELECT 1) LEFT JOIN admission ON true WHERE ?1=0 OR ?3<=?9
  ON CONFLICT(id) DO UPDATE SET
    second_key=excluded.second_key, minute_key=excluded.minute_key, day_key=excluded.day_key,
    upstream_used=(CASE WHEN minute_key=excluded.minute_key THEN upstream_used ELSE 0 END)+1,
    translation_minute_used=(CASE WHEN minute_key=excluded.minute_key THEN translation_minute_used ELSE 0 END)+?1,
    terms_used=(CASE WHEN day_key=excluded.day_key THEN terms_used ELSE 0 END)+?2,
    translation_used=(CASE WHEN day_key=excluded.day_key THEN translation_used+(?1 AND NOT (SELECT resend FROM admission)) ELSE ?1 END),
    resends_used=(CASE WHEN day_key=excluded.day_key THEN resends_used+(SELECT resend FROM admission) ELSE 0 END),
    receipts=(CASE WHEN day_key=excluded.day_key THEN receipts ELSE '{}' END),
    character_used=(CASE WHEN day_key=excluded.day_key THEN character_used ELSE 0 END),
    meta_used=(CASE WHEN day_key=excluded.day_key THEN meta_used ELSE 0 END)+?4,
    review_used=(CASE WHEN day_key=excluded.day_key THEN review_used ELSE 0 END)+?11
  WHERE second_key < excluded.second_key
    AND minute_key <= excluded.minute_key AND day_key <= excluded.day_key
    AND (CASE WHEN minute_key=excluded.minute_key THEN upstream_used ELSE 0 END) < ?5
    AND (?1=0 OR (CASE WHEN minute_key=excluded.minute_key THEN translation_minute_used ELSE 0 END) < ?6)
    AND (?2=0 OR (CASE WHEN day_key=excluded.day_key THEN terms_used ELSE 0 END) < ?7)
    AND (?1=0 OR CASE
      WHEN (SELECT resend FROM admission) THEN resends_used < ?8 AND
        COALESCE(json_extract(receipts, '$."' || ?15 || '"') > 0, ${OWED('?13', '?14')})
      ELSE (CASE WHEN day_key=excluded.day_key THEN character_used ELSE 0 END)+?3<=?9
        OR (day_key=excluded.day_key AND ${OWED('?13', '?14')}) END)
    AND (?4=0 OR (CASE WHEN day_key=excluded.day_key THEN meta_used ELSE 0 END) < ?10)
    AND (?11=0 OR (CASE WHEN day_key=excluded.day_key THEN review_used ELSE 0 END) < ?12)
  RETURNING ${COUNTERS.join(', ')}, unixepoch() AS clock, COALESCE((SELECT resend FROM admission), 0) AS paid_only,
    CASE WHEN ?15 IS NOT NULL THEN json_type(receipts, '$."' || ?15 || '"') = 'null' END AS batch_paid`;

const SNAPSHOT_SQL = `SELECT unixepoch() AS clock, ${COUNTERS.map(name => `COALESCE(${name},0) AS ${name}`).join(', ')},
  COALESCE(day_key=unixepoch()/86400 AND ${OWED('?1', '?2')}, 0) AS owed,
  CASE WHEN day_key=unixepoch()/86400 AND ?3 IS NOT NULL THEN json_type(receipts, '$."' || ?3 || '"') = 'null' END AS batch_paid,
  CASE WHEN day_key=unixepoch()/86400 THEN json_extract(receipts, '$."' || ?3 || '"') END AS sends
  FROM (SELECT 1) LEFT JOIN shared_pool ON id=1`;
const readPool = (environment, key = null, received = '', exact = null) =>
  bounded(() => environment.DB.prepare(SNAPSHOT_SQL).bind(key, received, exact).first());

function validRow(row, environment) {
  if (!row || typeof row !== 'object') return false;
  return ['clock', ...COUNTERS].every(key => Number.isSafeInteger(row[key]) && row[key] >= 0)
    && row.clock > 0
    && (environment.WUWATERM_RUNTIME_MODE === 'selfhost' || (
    row.upstream_used <= POOL_LIMITS.upstreamPerMinute
    && row.translation_minute_used <= POOL_LIMITS.translationsPerMinute
    && row.terms_used <= POOL_LIMITS.termsPerDay
    && row.translation_used <= POOL_LIMITS.translationsPerDay
    && row.character_used <= POOL_LIMITS.charactersPerDay
    && row.meta_used <= POOL_LIMITS.metaPerDay
    && row.review_used <= POOL_LIMITS.reviewsPerDay
    && row.resends_used <= POOL_LIMITS.translationsPerDay));
}

// Adds the characters (?1) of one finished translation, or nothing when they do not fit under ?2. Rolls over UTC midnight by
// itself, because a long stream can outlive the day it was admitted on. With a key (?3) the same statement leaves a receipt in
// `receipts`, a JSON object of key to free sends: a result already charged for today takes one of those instead. Keep zero as a
// spent marker until UTC rollover. Never evict evidence of a charge to make room for another.
const RESENDS_PER_CHARGE = 3;
// 53 ASCII bytes per entry. A full public day of one-scalar units plus
// one short summary per admitted document fits in the same row.
const MAX_RECEIPTS_LENGTH = 700_000;
const today = column => `(CASE WHEN day_key = unixepoch()/86400 THEN ${column} ELSE 0 END)`;
const RECEIPTS = `(CASE WHEN day_key = unixepoch()/86400 THEN receipts ELSE '{}' END)`;
const RECEIPT = `'$."' || ?3 || '"'`;
const SENDS_LEFT = `COALESCE(json_extract(${RECEIPTS}, ${RECEIPT}), 0)`;
const BALANCE = `(CASE WHEN ${SENDS_LEFT} > 0 THEN ${SENDS_LEFT} - 1 ELSE ${RESENDS_PER_CHARGE} END)`;
// A resumed range or a concurrent request can lack a batch receipt. Its normal
// request slot moves to the resend budget only on the last settlement, if
// every preceding unit was paid too. Never carry a reservation across days.
const TRANSFER = `(CASE WHEN ?6 > resends_used AND translation_used > 0 AND day_key = ?5 AND ?5 = unixepoch()/86400
  THEN ${SENDS_LEFT} > 0 ELSE 0 END)`;
// On the last unit, record the exact scope in this same settlement. The
// JSON null signals only that the set was paid. It carries no sends, so
// admission still requires an owed unit and settlement checks every one.
// A request crossing UTC midnight cannot certify the new day's receipts.
const CHARGE_SQL = `UPDATE shared_pool SET
  day_key = unixepoch()/86400,
  translation_used = ${today('translation_used')} - ${TRANSFER},
  resends_used = ${today('resends_used')} + ${TRANSFER},
  ${['terms_used', 'meta_used', 'review_used'].map(name => `${name} = ${today(name)}`).join(', ')},
  character_used = ${today('character_used')} + CASE WHEN ${SENDS_LEFT} > 0 THEN 0 ELSE ?1 END,
  receipts = CASE
    WHEN ?3 IS NULL THEN ${RECEIPTS}
    WHEN ?4 IS NOT NULL AND ?5 = unixepoch()/86400 AND length(${RECEIPTS}) < ${MAX_RECEIPTS_LENGTH}
      THEN json_set(${RECEIPTS}, ${RECEIPT}, ${BALANCE}, '$."' || ?4 || '"', NULL)
    ELSE json_set(${RECEIPTS}, ${RECEIPT}, ${BALANCE}) END
  WHERE id = 1 AND day_key <= unixepoch()/86400 AND (
    ${SENDS_LEFT} > 0 OR (
      ${today('character_used')} + ?1 <= ?2 AND
      (?3 IS NULL OR (json_type(${RECEIPTS}, ${RECEIPT}) IS NULL AND length(${RECEIPTS}) < ${MAX_RECEIPTS_LENGTH}))
    ))
  RETURNING character_used, CASE WHEN ?7 THEN json_extract(receipts, ${RECEIPT}) < ${RESENDS_PER_CHARGE} END AS resent`;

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

/**
 * Counts one request against the pool. `characters` is what the day must still have room for, not a charge; `left` is that room.
 * `run` is the number the page gave the translation, `received` the text of each unit it has already. With `paidOnly`, only units
 * charged for today may be sent.
 */
export async function admitRequest(environment, kind, characters = 0, { run = null, direction, received = [], single = null, batch = null } = {}) {
  if (!configured(environment)) return deny('shared_pool_unavailable');
  if (!['terms', 'translations', 'meta', 'review'].includes(kind) || !Number.isSafeInteger(characters) || characters < 0 || characters > 2000 || (kind === 'translations' && characters === 0) || (kind === 'review' && characters !== 0)) return deny('shared_pool_unavailable');
  if (kind === 'translations' && environment.WUWATERM_TRANSLATION_ENABLED !== 'true') return deny('translation_disabled');
  const limits = environment.WUWATERM_RUNTIME_MODE === 'selfhost' ? environment.WUWATERM_LOCAL_LIMITS : POOL_LIMITS;
  const key = await runKey(run);
  const exact = single ? await unitKey(run, single.direction, single.text, single.index, key) : batch;
  const receivedKeys = direction ? (await Promise.all(received.map(({ text, index }) => unitKey(run, direction, text, index, key)))).join(' ') : '';
  let row;
  try {
    row = await bounded(() => environment.DB.prepare(SQL).bind(
      Number(kind === 'translations'), Number(kind === 'terms'), kind === 'translations' ? characters : 0, Number(kind === 'meta'),
      limits.upstreamPerMinute, limits.translationsPerMinute, limits.termsPerDay,
      limits.translationsPerDay, limits.charactersPerDay, limits.metaPerDay,
      Number(kind === 'review'), limits.reviewsPerDay, key, receivedKeys, exact,
    ).first());
  } catch {
    // The admission itself never answered, so nothing is known about the pool:
    // fail closed before any upstream call. An admission that commits late stays
    // counted, and the caller is told only that the pool is unavailable.
    return deny('shared_pool_unavailable');
  }
  if (row !== null) {
    if (!validRow(row, environment) || (kind === 'translations' && ![0, 1].includes(row.paid_only)) || row.second_key !== row.clock || row.minute_key !== Math.floor(row.clock / 60) || row.day_key !== Math.floor(row.clock / 86400)) return deny('shared_pool_unavailable');
    return { ok: true, left: limits.charactersPerDay - row.character_used, paidOnly: row.paid_only === 1,
      batchPaid: !!batch && row.batch_paid === 1, day: row.day_key };
  }
  // The admission answered and declined, so the database is demonstrably live;
  // this read only names the refusal and can never grant admission. Its own
  // failure is therefore not an outage: under contention the classification read
  // is the statement most likely to pass the 1s deadline, and answering 503 there
  // claimed unavailability the database had just disproved. Busy with the
  // shortest retry tells the truth and keeps the refusal class stable.
  try {
    const current = await readPool(environment, key, receivedKeys, exact);
    if (!validRow(current, environment)) return deny('shared_pool_unavailable');
    const s = snapshot(current, environment); const untilDay = 86400 - current.clock % 86400;
    const available = current.batch_paid ? current.owed : current.sends;
    if (exact && available != null && (!available || current.resends_used >= limits.translationsPerDay)) {
      return deny('translation_pool_exhausted', untilDay);
    }
    if (kind === 'translations' && !(current.owed && current.resends_used < limits.translationsPerDay)
      && (!s.translations.remaining || s.characters.remaining < characters)) return deny('translation_pool_exhausted', untilDay);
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

/**
 * Charges the characters of a result that is ready to be sent, or takes a free send of the one charged for before under `key`.
 * Not `ok` means it must not be sent; `response` says why. A write whose answer is lost may have landed: then the next try finds
 * its receipt, and otherwise it is charged, so either way once.
 */
export async function chargeCharacters(environment, characters, {
  key = null, paidOnly = false, batch = null, day = null, allPaid = false, last = false,
} = {}) {
  const { charactersPerDay, translationsPerDay } = environment.WUWATERM_RUNTIME_MODE === 'selfhost' ? environment.WUWATERM_LOCAL_LIMITS : POOL_LIMITS;
  try {
    // A new receipt starts full. Only a consumed resend has a smaller balance.
    const row = await bounded(() => environment.DB.prepare(CHARGE_SQL).bind(
      characters, paidOnly ? -1 : charactersPerDay, key, last ? batch : null, day,
      allPaid && last ? translationsPerDay : 0, Number(allPaid && !last),
    ).first());
    if (row === null) return { ...deny('translation_pool_exhausted', 86400 - Math.floor(Date.now() / 1000) % 86400), exhausted: true };
    return { ok: true, left: charactersPerDay - row.character_used, resent: row.resent === 1 };
  } catch { return { ...deny('shared_pool_unavailable'), exhausted: false }; }
}

// The page's number is hashed into every key and never stored, so a key cannot be matched against a guessed text. The text is in
// the key because the number alone would let one charge pay for other text.
const runKey = async run => (run ? (await revisionOf(run)).slice(0, 16) : null);
// Keep the original key for the first occurrence, including in-flight retries.
const unitKey = async (run, direction, text, index, key) => {
  const prefix = key === undefined ? await runKey(run) : key;
  return prefix && prefix + (await revisionOf(`${run}\n${index ? `${direction}:${index}` : direction}\n${text}`)).slice(0, 32);
};

/** Whether a unit Core has only announced can be sent once it is finished. Writes nothing; `chargeUnit` decides, so no answer is a yes. */
export async function unitFits(environment, { run, direction, text, index, paidOnly }) {
  try {
    const row = await readPool(environment, await unitKey(run, direction, text, index));
    return Boolean(row.owed) || (!paidOnly && snapshot(row, environment).characters.remaining >= Array.from(text).length);
  } catch { return true; }
}

/** Charges one document unit that is ready to be sent, unless the same translation was charged for it today and has a free send left. */
export async function chargeUnit(environment, { run, direction, text, index, paidOnly }, delivery) {
  return chargeCharacters(environment, Array.from(text).length, { ...delivery, key: await unitKey(run, direction, text, index), paidOnly });
}

export async function poolStatus(environment) {
  if (!configured(environment)) return deny('shared_pool_unavailable').response;
  try {
    const row = await readPool(environment);
    if (!validRow(row, environment)) return deny('shared_pool_unavailable').response;
    return response(200, snapshot(row, environment));
  } catch { return deny('shared_pool_unavailable').response; }
}
