// The TmLookupIndex must return exactly the hits a brute-force linear scan
// over every entry returns: same candidates, same classification priority
// (exact > normalized > numeric), same freshness, and the same
// rank / use_count / updated_at / list-order tie-breaking. The scan below
// is a test-only reference implementation; the production scanning entry
// point was retired once every production caller moved to the index.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createHash } from 'node:crypto';
import {
  MAX_LOOKUP_LIMIT,
  TM_LIMITS,
  TM_MATCH_CONTEXT_EXACT,
  TM_MATCH_EXACT,
  TM_MATCH_NORMALIZED_EXACT,
  TM_MATCH_NUMERIC_VARIANT,
  TM_ORIGIN_HUMAN,
  buildTmLookupIndex,
  matchTmLookupIndex,
  matchTmBatch,
} from '../lib/translation-memory.ts';

const sourceHash = source => createHash('sha256').update(source).digest('hex');
const contextHash = source => source?.trim() ? sourceHash(source) : null;
const normalizeSource = text => text.trim().replace(/\s+/gu, ' ');
const numericMask = text => text.replace(/[0-9]+/gu, '\u0000');
const STAMP = '2026-11-27T00:00:00Z';
const LATER = '2026-11-27T01:00:00Z';

const makeEntry = (over = {}) => ({
  direction: 'en',
  source_text: '攻击力提高 20%，持续 10 秒',
  target_text: 'ATK +20% for 10s',
  prev_source_hash: null,
  next_source_hash: null,
  origin: TM_ORIGIN_HUMAN,
  terms_db_revision: null,
  game_version: null,
  note: '',
  use_count: 1,
  created_at: STAMP,
  updated_at: STAMP,
  ...over,
});

const kindsAndTargets = hits => hits.map(m => [m.matchKind, m.entry.target_text]);

const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;
const MATCH_RANK = {
  [TM_MATCH_CONTEXT_EXACT]: 0,
  [TM_MATCH_EXACT]: 1,
  [TM_MATCH_NUMERIC_VARIANT]: 2,
  [TM_MATCH_NORMALIZED_EXACT]: 3,
};

const TM_INSTANT = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?Z$/;

// Compares RFC 3339 UTC instants by whole second, then by the fractional
// part right-padded to 9 digits. Date.parse would collapse valid
// sub-millisecond fractions (1-9 digits) into a millisecond tie.
function compareTmInstants(a, b) {
  const ma = TM_INSTANT.exec(a);
  const mb = TM_INSTANT.exec(b);
  if (!ma || !mb) return 0;
  if (ma[1] !== mb[1]) return ma[1] < mb[1] ? -1 : 1;
  const fracA = (ma[2] ?? '').padEnd(9, '0');
  const fracB = (mb[2] ?? '').padEnd(9, '0');
  return fracA === fracB ? 0 : fracA < fracB ? -1 : 1;
}

// Test-only linear reference: scans every entry instead of using index
// buckets, so a bucket/key omission in the index still fails these
// differential assertions. Only freshness comes from the kernel.
function scanTmLookup(entries, source, direction, options = {}) {
  if (!entries.length || !source) return [];
  const norm = normalizeSource(source);
  if (!norm || source.includes('\u0000') || LONE_SURROGATE.test(source) || [...source].length > TM_LIMITS.source.max) return [];
  const limit = Math.max(1, Math.min(MAX_LOOKUP_LIMIT, Math.trunc(options.limit ?? 5)));
  const neighbourTooLong = value =>
    typeof value === 'string' && value.trim().length > 0 && [...value].length > TM_LIMITS.source.max;
  const allowContextExact = !neighbourTooLong(options.prevSource) && !neighbourTooLong(options.nextSource);
  const prevHash = allowContextExact ? contextHash(options.prevSource) : null;
  const nextHash = allowContextExact ? contextHash(options.nextSource) : null;
  const masked = numericMask(source);
  const candidates = [];
  entries.forEach((entry, order) => {
    if (entry.direction !== direction) return;
    let matchKind = null;
    if (entry.source_text === source) {
      matchKind =
        allowContextExact &&
        (prevHash !== null || nextHash !== null) &&
        entry.prev_source_hash === prevHash &&
        entry.next_source_hash === nextHash
          ? TM_MATCH_CONTEXT_EXACT
          : TM_MATCH_EXACT;
    } else if (normalizeSource(entry.source_text) === norm) {
      matchKind = TM_MATCH_NORMALIZED_EXACT;
    } else if (numericMask(entry.source_text) === masked) {
      matchKind = TM_MATCH_NUMERIC_VARIANT;
    }
    if (matchKind === null) return;
    const [hit] = matchTmBatch([entry], [{ sourceText: source, ...options }], direction, options)[0];
    const match = { ...hit, matchKind };
    candidates.push({ match, order });
  });
  candidates.sort((a, b) => {
    const rankDiff = MATCH_RANK[a.match.matchKind] - MATCH_RANK[b.match.matchKind];
    if (rankDiff !== 0) return rankDiff;
    const useDiff = b.match.entry.use_count - a.match.entry.use_count;
    if (useDiff !== 0) return useDiff;
    const timeDiff = compareTmInstants(b.match.entry.updated_at, a.match.entry.updated_at);
    if (timeDiff !== 0) return timeDiff;
    return a.order - b.order;
  });
  return candidates.slice(0, limit).map(item => item.match);
}

function assertSameAsScan(index, entries, source, direction, options = {}) {
  const indexed = matchTmLookupIndex(index, source, direction, options);
  assert.deepEqual(
    indexed,
    scanTmLookup(entries, source, direction, options),
    `indexed != scan for ${JSON.stringify(source)} (${direction}) ${JSON.stringify(options)}`,
  );
  return indexed;
}

test('indexed lookup preserves exact/context/numeric/normalized ranking and classification', () => {
  const prev = '准备';
  const next = '奖励';
  const entries = [
    makeEntry({
      target_text: 'ctx',
      prev_source_hash: sourceHash(prev),
      next_source_hash: sourceHash(next),
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 1,
      updated_at: STAMP,
    }),
    makeEntry({
      target_text: 'plain',
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 99,
      updated_at: LATER,
    }),
    makeEntry({
      // Double space: normalized-equal to the query, but its raw numeric
      // mask (double space) differs from the query mask (single space).
      source_text: '攻击力提高  20%，持续 10 秒',
      target_text: 'normalized',
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 99,
      updated_at: LATER,
    }),
    makeEntry({
      source_text: '攻击力提高 25%，持续 12 秒',
      target_text: 'numeric',
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 50,
      updated_at: LATER,
    }),
    makeEntry({
      direction: 'zh',
      target_text: 'wrong-direction',
      use_count: 99,
      updated_at: LATER,
    }),
  ];
  const index = buildTmLookupIndex(entries);
  const source = '攻击力提高 20%，持续 10 秒';
  const basis = { currentTermsDbRevision: 'r14', currentGameVersion: '3.0' };

  // context_exact outranks exact even at far lower use_count; numeric_variant
  // (rank 2) outranks normalized_exact (rank 3) regardless of use_count.
  const withCtx = assertSameAsScan(index, entries, source, 'en', { prevSource: prev, nextSource: next, ...basis });
  assert.deepEqual(kindsAndTargets(withCtx), [
    ['context_exact', 'ctx'],
    ['exact', 'plain'],
    ['numeric_variant', 'numeric'],
    ['normalized_exact', 'normalized'],
  ]);
  assert.equal(withCtx[0].freshness, 'verified_fresh');
  assert.deepEqual(withCtx[2].staleReasons, ['numeric_changed']);
  assert.equal(withCtx[2].freshness, 'known_stale');
  assert.equal(withCtx[2].needsRecheck, true);
  assert.equal(withCtx[3].numericChanged, false);
  assert.deepEqual(withCtx[3].staleReasons, []);

  // No request context: the ctx entry downgrades to exact and loses the
  // use_count tie-break against the plain entry.
  const noCtx = assertSameAsScan(index, entries, source, 'en', basis);
  assert.deepEqual(kindsAndTargets(noCtx), [
    ['exact', 'plain'],
    ['exact', 'ctx'],
    ['numeric_variant', 'numeric'],
    ['normalized_exact', 'normalized'],
  ]);

  // A digits-only change matches every same-mask entry as numeric_variant,
  // including entries that a normalized-only index would never bucket for
  // this query. The double-space entry stays out: its raw mask differs.
  const numericQuery = assertSameAsScan(index, entries, '攻击力提高 30%，持续 15 秒', 'en', basis);
  assert.deepEqual(kindsAndTargets(numericQuery), [
    ['numeric_variant', 'plain'],
    ['numeric_variant', 'numeric'],
    ['numeric_variant', 'ctx'],
  ]);
  for (const hit of numericQuery) {
    assert.equal(hit.freshness, 'known_stale');
    assert.deepEqual(hit.staleReasons, ['numeric_changed']);
  }

  // Direction isolation.
  assert.deepEqual(kindsAndTargets(assertSameAsScan(index, entries, source, 'zh', basis)), [
    ['exact', 'wrong-direction'],
  ]);
});

test('indexed lookup keeps same-source context, freshness, and tie order identical to scan', () => {
  const prev = '准备开始';
  const next = '奖励结算';
  const source = '挑战成功';
  const entries = [
    makeEntry({
      source_text: source,
      target_text: 'ctx-fresh',
      prev_source_hash: sourceHash(prev),
      next_source_hash: sourceHash(next),
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 1,
      updated_at: STAMP,
    }),
    makeEntry({
      source_text: source,
      target_text: 'plain-fresh',
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 10,
      updated_at: STAMP,
    }),
    makeEntry({
      source_text: source,
      target_text: 'plain-stale-rev',
      terms_db_revision: 'r13',
      game_version: '3.0',
      use_count: 10,
      updated_at: LATER,
    }),
    makeEntry({
      source_text: source,
      target_text: 'plain-unknown',
      terms_db_revision: null,
      game_version: null,
      use_count: 10,
      updated_at: LATER,
    }),
    makeEntry({
      direction: 'zh',
      source_text: source,
      target_text: 'zh-entry',
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 99,
      updated_at: LATER,
    }),
  ];
  const index = buildTmLookupIndex(entries);
  const basis = { currentTermsDbRevision: 'r14', currentGameVersion: '3.0' };

  // Freshness does not reorder hits: within `exact`, use_count desc, then
  // updated_at desc, then list order puts the stale/unknown entries first.
  const withCtx = assertSameAsScan(index, entries, source, 'en', { prevSource: prev, nextSource: next, ...basis });
  assert.deepEqual(
    withCtx.map(m => [m.matchKind, m.entry.target_text, m.freshness, m.staleReasons]),
    [
      ['context_exact', 'ctx-fresh', 'verified_fresh', []],
      ['exact', 'plain-stale-rev', 'known_stale', ['terms_revision_changed']],
      ['exact', 'plain-unknown', 'provenance_unknown', ['provenance_unknown']],
      ['exact', 'plain-fresh', 'verified_fresh', []],
    ],
  );

  // Changing one neighbour downgrades ctx-fresh to a plain exact hit.
  const changedNext = assertSameAsScan(index, entries, source, 'en', { prevSource: prev, nextSource: '别的结算', ...basis });
  assert.deepEqual(kindsAndTargets(changedNext), [
    ['exact', 'plain-stale-rev'],
    ['exact', 'plain-unknown'],
    ['exact', 'plain-fresh'],
    ['exact', 'ctx-fresh'],
  ]);

  // Limits slice after the full ordering, including the batch planner's 1.
  assert.deepEqual(
    assertSameAsScan(index, entries, source, 'en', { prevSource: prev, nextSource: next, ...basis, limit: 1 })
      .map(m => m.entry.target_text),
    ['ctx-fresh'],
  );
  assert.deepEqual(
    assertSameAsScan(index, entries, source, 'en', { prevSource: prev, nextSource: next, ...basis, limit: 2 })
      .map(m => m.entry.target_text),
    ['ctx-fresh', 'plain-stale-rev'],
  );

  // A newer service basis reclassifies freshness without changing the scan result.
  assertSameAsScan(index, entries, source, 'en', {
    prevSource: prev,
    nextSource: next,
    currentTermsDbRevision: 'r15',
    currentGameVersion: '3.1',
  });
  assert.deepEqual(kindsAndTargets(assertSameAsScan(index, entries, source, 'zh', { prevSource: prev, nextSource: next, ...basis })), [
    ['exact', 'zh-entry'],
  ]);
});

test('indexed lookup keeps distinct contexts, rejects duplicate identities and skips invalid queries', () => {
  const shared = makeEntry({ source_text: '重复句子', target_text: 'dup' });
  assert.throws(() => matchTmLookupIndex(buildTmLookupIndex([shared, shared]), '重复句子', 'en'), /tm_invalid_content/);
  const dupEntries = [shared, { ...shared, prev_source_hash: sourceHash('前文') },
    makeEntry({ source_text: '重复句子', target_text: 'dup-other', use_count: 2 })];
  const dupIndex = buildTmLookupIndex(dupEntries);
  assert.deepEqual(
    kindsAndTargets(assertSameAsScan(dupIndex, dupEntries, '重复句子', 'en')),
    [['exact', 'dup-other'], ['exact', 'dup'], ['exact', 'dup']],
  );

  const overNeighbour = '邻'.repeat(2001);
  const next = '奖励';
  const entries = [
    makeEntry({
      source_text: '超长邻段测试',
      target_text: 'cap',
      prev_source_hash: sourceHash(overNeighbour),
      next_source_hash: sourceHash(next),
      terms_db_revision: 'r14',
      game_version: '3.0',
    }),
    makeEntry({ source_text: '攻击力提高 20% 持续 10 秒', target_text: 'ascii-digits' }),
    makeEntry({ source_text: '攻击  20% 提升', target_text: 'double-space' }),
    makeEntry({ source_text: ' 挑战成功 ', target_text: 'padded' }),
  ];
  const index = buildTmLookupIndex(entries);

  for (const bad of ['', '   ', 'a\u0000b', '\ud800', 'x'.repeat(2001)]) {
    assert.deepEqual(matchTmLookupIndex(index, bad, 'en'), [], JSON.stringify(bad.slice(0, 20)));
    assert.deepEqual(scanTmLookup(entries, bad, 'en'), []);
  }

  // An overlong neighbour cannot certify context_exact; both degrade to exact.
  const capped = assertSameAsScan(index, entries, '超长邻段测试', 'en', {
    prevSource: overNeighbour,
    nextSource: next,
    currentTermsDbRevision: 'r14',
    currentGameVersion: '3.0',
  });
  assert.deepEqual(kindsAndTargets(capped), [['exact', 'cap']]);

  // Full-width digits are not ASCII numeric variants.
  assert.deepEqual(assertSameAsScan(index, entries, '攻击力提高 ２０％ 持续 １０ 秒', 'en'), []);
  // A whitespace difference defeats the raw numeric mask even when the
  // normalized texts differ only in digits (masking normalized text would
  // wrongly match here).
  assert.deepEqual(assertSameAsScan(index, entries, '攻击 99% 提升', 'en'), []);
  // Leading/trailing whitespace is normalized away.
  assert.deepEqual(kindsAndTargets(assertSameAsScan(index, entries, '挑战成功', 'en')), [
    ['normalized_exact', 'padded'],
  ]);
});

test('lookup index is a snapshot of the list it was built from', () => {
  const list = [makeEntry({ source_text: '快照句子', target_text: 'before' })];
  const index = buildTmLookupIndex(list);
  list.push(makeEntry({ source_text: '快照句子', target_text: 'after', use_count: 99 }));

  assert.deepEqual(matchTmLookupIndex(index, '快照句子', 'en').map(m => m.entry.target_text), ['before']);
  assert.deepEqual(
    matchTmLookupIndex(buildTmLookupIndex(list), '快照句子', 'en').map(m => m.entry.target_text),
    ['after', 'before'],
  );
});

test('indexed lookup breaks updated_at ties at sub-millisecond precision like scan', () => {
  // Same kind and use_count, same whole second: only the 9-digit fraction
  // differs. The newer fraction must win even though it sits later in the
  // list; a millisecond-precision comparison would tie and fall back to
  // list order in the reference scan only.
  const entries = [
    makeEntry({ source_text: '亚毫秒句子', target_text: 'frac-1ns', updated_at: '2026-11-27T00:00:00.000000001Z' }),
    makeEntry({ source_text: '亚毫秒句子', target_text: 'frac-2ns', updated_at: '2026-11-27T00:00:00.000000002Z' }),
  ];
  const index = buildTmLookupIndex(entries);
  assert.deepEqual(kindsAndTargets(assertSameAsScan(index, entries, '亚毫秒句子', 'en')), [
    ['exact', 'frac-2ns'],
    ['exact', 'frac-1ns'],
  ]);
});

test('indexed lookup matches scan on a deterministic 10000-entry sample', () => {
  let seed = 123456789;
  const randInt = n => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed % n;
  };
  const pick = arr => arr[randInt(arr.length)];
  const prefixes = ['攻击力提高', '暴击率提升', '共鸣效率', '挑战成功，奖励', '护盾抵挡'];
  const verbs = ['持续', '附加', '并使', '额外获得'];
  const stamps = [STAMP, LATER, '2026-11-27T00:00:00.5Z'];
  const entries = Array.from({ length: 10000 }, (_, i) => {
    const plain = `${pick(prefixes)} ${randInt(90) + 1}% ${pick(verbs)} ${randInt(30) + 1} 秒`;
    const variant = randInt(23) === 0 ? plain.replace(' ', '  ') : randInt(29) === 0 ? ` ${plain} ` : plain;
    return makeEntry({
      direction: randInt(11) === 0 ? 'zh' : 'en',
      source_text: variant,
      target_text: `T${i}`,
      prev_source_hash: randInt(7) === 0 ? sourceHash(`前文 ${randInt(50)}`) : null,
      next_source_hash: randInt(7) === 0 ? sourceHash(`后文 ${randInt(50)}`) : null,
      terms_db_revision: pick(['r14', 'r14', 'r13', null]),
      game_version: pick(['3.0', '3.0', '3.1', null]),
      use_count: randInt(21),
      updated_at: pick(stamps),
    });
  });
  entries[9998] = makeEntry({
    source_text: '植入上下文句子 42',
    target_text: 'planted-ctx',
    prev_source_hash: sourceHash('植入前文'),
    next_source_hash: sourceHash('植入后文'),
    terms_db_revision: 'r14',
    game_version: '3.0',
    use_count: 3,
    updated_at: LATER,
  });
  entries[9999] = makeEntry({
    source_text: '植入上下文句子 42',
    target_text: 'planted-plain',
    terms_db_revision: 'r13',
    game_version: '3.1',
    use_count: 3,
    updated_at: LATER,
  });
  const index = buildTmLookupIndex(entries);

  const plantedOpts = { prevSource: '植入前文', nextSource: '植入后文', currentTermsDbRevision: 'r14', currentGameVersion: '3.0' };
  const planted = assertSameAsScan(index, entries, '植入上下文句子 42', 'en', plantedOpts);
  assert.deepEqual(kindsAndTargets(planted), [
    ['context_exact', 'planted-ctx'],
    ['exact', 'planted-plain'],
  ]);
  assert.deepEqual(planted[1].staleReasons, ['terms_revision_changed', 'game_version_changed']);
  const plantedChanged = assertSameAsScan(index, entries, '植入上下文句子 42', 'en', { ...plantedOpts, nextSource: '改动后文' });
  assert.deepEqual(kindsAndTargets(plantedChanged), [
    ['exact', 'planted-ctx'],
    ['exact', 'planted-plain'],
  ]);
  assert.deepEqual(assertSameAsScan(index, entries, '植入上下文句子 42', 'zh', plantedOpts), []);

  const queries = [];
  for (let q = 0; q < 40; q += 1) {
    const fromEntry = entries[randInt(10000)].source_text;
    if (q % 4 === 0) queries.push(fromEntry.trim().replace(/\s+/gu, ' '));
    else if (q % 4 === 1) queries.push(fromEntry.replace(/[0-9]+/g, m => String(Number(m) + 77)));
    else if (q % 4 === 2) queries.push(fromEntry);
    else queries.push(`不存在的句子 ${q} 999`);
  }
  const optionSets = [
    {},
    { currentTermsDbRevision: 'r14', currentGameVersion: '3.0' },
    { prevSource: '植入前文', nextSource: '植入后文', currentTermsDbRevision: 'r14', currentGameVersion: '3.0', limit: 1 },
    { prevSource: '植入前文', nextSource: '改动后文', currentTermsDbRevision: 'r15', currentGameVersion: '3.1', limit: 50 },
  ];
  queries.forEach((query, qi) => {
    assertSameAsScan(index, entries, query, qi % 9 === 0 ? 'zh' : 'en', optionSets[qi % optionSets.length]);
  });
});
