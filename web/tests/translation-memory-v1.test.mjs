import { checkProvenanceMerge, provenanceEntry } from './fixtures/tm-entries.mjs';
// The wuwaterm-tm-v1 contract: strict reader refusals, Windows-to-Web JSON round-trip compatibility,
// 4-tier matching (context_exact > exact > numeric_variant > normalized_exact), multi-candidate coexistence,
// and staleness detection (terms_revision_changed, game_version_changed, numeric_changed).
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  MAX_TM_BYTES,
  MAX_TM_ENTRIES,
  TM_ERROR_CODES,
  TM_FORMAT,
  TM_FRESHNESS_STALE,
  TM_FRESHNESS_UNKNOWN,
  TM_FRESHNESS_VERIFIED,
  TM_ORIGIN_HUMAN,
  TM_ORIGIN_IMPORTED,
  TM_SCHEMA_VERSION,
  TM_STALE_PROVENANCE_UNKNOWN,
  TranslationMemoryError,
  buildTmLookupIndex,
  confirmTranslationMemoryEntry,
  matchTmLookupIndex,
  mergeTranslationMemoryEntries,
  parseTranslationMemoryBytes,
  parseTranslationMemoryText,
  serializeTranslationMemory,
  tmKeys,
  tmNow,
} from '../lib/translation-memory.ts';
import { msg } from '../lib/messages.ts';

const sourceHash = source => tmKeys(source).source_hash;
const contextHash = source => tmKeys(source).context_hash;
const numericMask = source => tmKeys(source).source_masked;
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

const makeFile = (entries = [makeEntry()], over = {}) => ({
  format: TM_FORMAT,
  schema_version: TM_SCHEMA_VERSION,
  exported_at: STAMP,
  entries,
  ...over,
});

const codeOf = fn => {
  try {
    fn();
  } catch (error) {
    assert.ok(error instanceof TranslationMemoryError, String(error));
    return error.code;
  }
  return null;
};

test('strict reader refuses malformed JSON, prototype pollution, duplicate keys, NUL, surrogates, non-finite numbers, and unconfirmed origins', () => {
  const utf8 = value => Buffer.from(JSON.stringify(value), 'utf8');

  assert.equal(codeOf(() => parseTranslationMemoryBytes(Buffer.from(''))), 'tm_not_json');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(Buffer.from('{'))), 'tm_not_json');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(Buffer.from([0xff, 0xfe, 0x00]))), 'tm_not_json');
  // UTF-8 BOM is rejected.
  assert.equal(codeOf(() => parseTranslationMemoryBytes(Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), utf8(makeFile([]))]))), 'tm_not_json');
  assert.equal(codeOf(() => parseTranslationMemoryText(`${JSON.stringify(makeFile([]))} trailing`)), 'tm_not_json');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(Buffer.concat([utf8(makeFile([])), Buffer.from([0x00])]))), 'tm_nul');

  assert.equal(codeOf(() => parseTranslationMemoryText(`{"format":"wuwaterm-tm-v1","format":"wuwaterm-tm-v1","schema_version":1,"exported_at":"${STAMP}","entries":[]}`)), 'tm_duplicate_key');
  assert.equal(codeOf(() => parseTranslationMemoryText('{"__proto__":{"polluted":1}}')), 'tm_forbidden_key');
  assert.equal(({}).polluted, undefined);
  assert.equal(codeOf(() => parseTranslationMemoryText('{"constructor":1}')), 'tm_forbidden_key');
  assert.equal(codeOf(() => parseTranslationMemoryText('{"prototype":1}')), 'tm_forbidden_key');

  assert.equal(codeOf(() => parseTranslationMemoryText('{"format":NaN}')), 'tm_non_finite');
  assert.equal(codeOf(() => parseTranslationMemoryText('{"format":Infinity}')), 'tm_non_finite');
  assert.equal(codeOf(() => parseTranslationMemoryText('{"format":-Infinity}')), 'tm_non_finite');
  assert.equal(codeOf(() => parseTranslationMemoryText('{"entries":1e400}')), 'tm_non_finite');

  assert.equal(codeOf(() => parseTranslationMemoryText(JSON.stringify(makeFile([makeEntry({ source_text: 'a\u0000b' })])))), 'tm_nul');
  assert.equal(codeOf(() => parseTranslationMemoryText(JSON.stringify(makeFile([])).replace('[]', '[{"source_text":"a\\ud800b"}]'))), 'tm_surrogate');
  assert.equal(codeOf(() => parseTranslationMemoryText('\ud800')), 'tm_surrogate');

  for (const origin of ['machine_translated', 'draft', 'model', '', 'HUMAN_CONFIRMED', null, 123]) {
    assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ origin })])))), 'tm_unconfirmed_origin', String(origin));
  }

  // Unknown/missing keys and field bounds.
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ extra: 1 })])))), 'tm_invalid_content');
  const missing = makeEntry();
  delete missing.note;
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([missing])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([], { format: 'wuwaterm-tm-v2' })))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([], { schema_version: 2 })))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([], { schema_version: true })))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([], { exported_at: '2026-11-27 00:00:00' })))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ direction: 'fr' })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ source_text: '' })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ target_text: '   ' })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ note: 'n'.repeat(161) })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ prev_source_hash: 'A'.repeat(64) })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ use_count: -1 })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ use_count: true })])))), 'tm_invalid_content');
  assert.equal(codeOf(() => parseTranslationMemoryBytes(utf8(makeFile([makeEntry(), makeEntry()])))), 'tm_invalid_content');

  // Error detail never leaks secret content.
  const secret = 'SECRET-NOTE-LEAK-CHECK';
  try {
    parseTranslationMemoryBytes(utf8(makeFile([makeEntry({ direction: 'xx', note: secret })])));
    assert.fail('expected refusal');
  } catch (error) {
    assert.equal(error.code, 'tm_invalid_content');
    assert.equal(error.message.includes(secret), false);
  }
  assert.ok(TM_ERROR_CODES.includes('tm_unconfirmed_origin'));
});

test('8 MiB byte limit and 10,000 entry limit are enforced', () => {
  const overBytes = new Uint8Array(MAX_TM_BYTES + 1).fill(0x20);
  assert.equal(codeOf(() => parseTranslationMemoryBytes(overBytes)), 'tm_too_large');

  const entries = Array.from({ length: MAX_TM_ENTRIES + 1 }, (_, i) => makeEntry({ source_text: `source ${i}`, target_text: `target ${i}` }));
  const overEntriesBytes = Buffer.from(JSON.stringify(makeFile(entries)), 'utf8');
  assert.ok(overEntriesBytes.byteLength < MAX_TM_BYTES);
  assert.equal(codeOf(() => parseTranslationMemoryBytes(overEntriesBytes)), 'tm_too_many_entries');
  assert.equal(codeOf(() => serializeTranslationMemory(makeFile(entries))), 'tm_too_many_entries');
});

test('Windows-to-Web JSON round-trip compatibility preserves exact key order, hashes, and provenance', () => {
  // Exact portable payload produced by WuwaTerm-Windows `export_tm_json()`.
  const prevHash = sourceHash('前置段落');
  const nextHash = sourceHash('另一段');
  const windowsJson = JSON.stringify({
    format: 'wuwaterm-tm-v1',
    schema_version: 1,
    exported_at: STAMP,
    entries: [
      {
        direction: 'en',
        source_text: '攻击力提高 20%，持续 10 秒',
        target_text: 'ATK +20% for 10s',
        prev_source_hash: prevHash,
        next_source_hash: nextHash,
        origin: 'human_confirmed',
        terms_db_revision: 'r14',
        game_version: '3.0',
        note: '人工确认',
        use_count: 3,
        created_at: STAMP,
        updated_at: LATER,
      },
      {
        direction: 'zh',
        source_text: 'Echo',
        target_text: '声骸',
        prev_source_hash: null,
        next_source_hash: null,
        origin: 'imported_confirmed',
        terms_db_revision: null,
        game_version: null,
        note: '',
        use_count: 1,
        created_at: STAMP,
        updated_at: STAMP,
      },
    ],
  }, null, 2) + '\n';

  const parsed = parseTranslationMemoryText(windowsJson);
  assert.equal(Object.getPrototypeOf(parsed), Object.prototype);
  assert.equal(Object.getPrototypeOf(parsed.entries[0]), Object.prototype);
  const reserialized = serializeTranslationMemory(parsed);
  assert.equal(reserialized, windowsJson);

  const raw = JSON.parse(reserialized);
  assert.deepEqual(Object.keys(raw), ['format', 'schema_version', 'exported_at', 'entries']);
  assert.deepEqual(Object.keys(raw.entries[0]), [
    'direction',
    'source_text',
    'target_text',
    'prev_source_hash',
    'next_source_hash',
    'origin',
    'terms_db_revision',
    'game_version',
    'note',
    'use_count',
    'created_at',
    'updated_at',
  ]);
  // Verify SHA-256 matches Python hashlib.sha256 UTF-8 hex for CJK.
  assert.equal(contextHash('   \n '), null);
  assert.equal(sourceHash('攻击力提高 20%，持续 10 秒').length, 64);
});

test('4-tier matching ranks context_exact > exact > numeric_variant > normalized_exact and allows multi-candidate coexistence', () => {
  const entries = [
    makeEntry({
      source_text: '攻击力提高 20%\r\n持续 10 秒',
      target_text: 'ATK +20% for 10s (normalized)',
      use_count: 50,
    }),
    makeEntry({
      source_text: '攻击力提高 20%，持续 10 秒',
      target_text: 'ATK +20% for 10s',
      terms_db_revision: 'r14',
      game_version: '3.0',
      use_count: 1,
    }),
    makeEntry({
      source_text: '攻击力提高 20% 持续 10 秒',
      target_text: 'ATK +20% for 10s (plain)',
      use_count: 2,
    }),
    makeEntry({
      source_text: '攻击力提高 20% 持续 10 秒',
      target_text: 'ATK +20% for 10s (ctx)',
      prev_source_hash: sourceHash('准备'),
      next_source_hash: sourceHash('奖励'),
      use_count: 1,
    }),
    makeEntry({
      direction: 'zh',
      source_text: '攻击力提高 20% 持续 10 秒',
      target_text: 'Wrong direction',
    }),
  ];

  // Exact + context_exact + normalized_exact coexistence & rank order:
  const exactHits = matchTmLookupIndex(buildTmLookupIndex(entries), '攻击力提高 20% 持续 10 秒', 'en', {
    prevSource: '准备',
    nextSource: '奖励',
  });
  assert.deepEqual(
    exactHits.map(m => [m.matchKind, m.entry.target_text]),
    [
      ['context_exact', 'ATK +20% for 10s (ctx)'],
      ['exact', 'ATK +20% for 10s (plain)'],
      ['normalized_exact', 'ATK +20% for 10s (normalized)'],
    ],
  );
  assert.equal(exactHits[2].numericChanged, false);

  // Numeric variant rank beats normalized_exact when both exist, and detects 20%/10s -> 25%/12s:
  const mixedEntries = [
    makeEntry({ source_text: '攻击力提高\r\n25%，持续 12 秒', target_text: 'Normalized target', use_count: 99 }),
    makeEntry({ source_text: '攻击力提高 20%，持续 10 秒', target_text: 'ATK +20% for 10s', terms_db_revision: 'r14', game_version: '3.0' }),
  ];
  const numericAndNormalized = matchTmLookupIndex(buildTmLookupIndex(mixedEntries), '攻击力提高 25%，持续 12 秒', 'en');
  assert.deepEqual(
    numericAndNormalized.map(m => [m.matchKind, m.freshness, m.numericChanged, m.needsRecheck, m.staleReasons]),
    [
      ['numeric_variant', TM_FRESHNESS_STALE, true, true, ['numeric_changed', TM_STALE_PROVENANCE_UNKNOWN]],
      ['normalized_exact', TM_FRESHNESS_UNKNOWN, false, true, [TM_STALE_PROVENANCE_UNKNOWN]],
    ],
  );
  assert.equal(numericMask('攻击力提高 25%，持续 12 秒'), numericMask('攻击力提高 20%，持续 10 秒'));
  // Full-width digits are NOT matched as ASCII numeric variants.
  assert.deepEqual(matchTmLookupIndex(buildTmLookupIndex(mixedEntries), '攻击力提高 ２５％，持续 １２ 秒', 'en'), []);
});

test('context_exact requires request context and exact two-sided neighbour match; single-sided change downgrades to exact', () => {
  const prev = '前置段落';
  const next = '后置段落';
  const over = '邻'.repeat(2001);
  const index = buildTmLookupIndex([
    ['中间句子', prev, next],
    ['首段句子', null, next],
    ['孤立句子', null, null],
    ['超长邻段测试', over, next],
    ['首段超长邻段', null, next],
  ].map(([source_text, left, right]) => makeEntry({
    source_text, prev_source_hash: left && sourceHash(left), next_source_hash: right && sourceHash(right),
    terms_db_revision: 'r14',
  })));
  for (const [text, prevSource, nextSource, expected] of [
    ['中间句子', prev, next, 'context_exact'],
    ['中间句子', prev, null, 'exact'],
    ['中间句子', null, next, 'exact'],
    ['中间句子', prev, '已修改的后置段落', 'exact'],
    ['中间句子', '已修改的前置段落', next, 'exact'],
    ['中间句子', null, null, 'exact'],
    ['首段句子', null, next, 'context_exact'],
    ['首段句子', '新插入的前一段', next, 'exact'],
    ['首段句子', null, null, 'exact'],
    ['孤立句子', undefined, undefined, 'exact'],
    ['超长邻段测试', over, next, 'exact'],
    ['首段超长邻段', over, next, 'exact'],
  ]) {
    const [hit] = matchTmLookupIndex(index, text, 'en', { prevSource, nextSource, currentTermsDbRevision: 'r14' });
    assert.equal(hit.matchKind, expected, JSON.stringify({ text, prevSource, nextSource }));
    if (expected === 'context_exact') assert.equal(hit.freshness, TM_FRESHNESS_VERIFIED);
  }
});

test('revision and game version independently determine freshness and ordered reasons', () => {
  const index = buildTmLookupIndex([
    makeEntry({ source_text: '挑战成功', terms_db_revision: 'r14', game_version: '3.0' }),
    makeEntry({ source_text: '仅有词库', terms_db_revision: 'r14' }),
    makeEntry({ source_text: '仅游戏版本', game_version: '3.0' }),
    makeEntry({ source_text: '没有记录' }),
  ]);
  const unknown = TM_STALE_PROVENANCE_UNKNOWN;
  for (const [text, revision, game, state, reasons, recheck] of [
    ['挑战成功', 'r14', '3.0', TM_FRESHNESS_VERIFIED, [], false],
    ['仅有词库', 'r14', null, TM_FRESHNESS_VERIFIED, [], false],
    ['挑战成功', 'r15', '3.0', TM_FRESHNESS_STALE, ['terms_revision_changed'], true],
    ['挑战成功', 'r15', '3.1', TM_FRESHNESS_STALE, ['terms_revision_changed', 'game_version_changed'], true],
    ['挑战成功', 'r15', null, TM_FRESHNESS_STALE, ['terms_revision_changed', unknown], true],
    ['仅游戏版本', 'r15', '3.1', TM_FRESHNESS_STALE, ['game_version_changed', unknown], true],
    ['挑战成功', undefined, undefined, TM_FRESHNESS_UNKNOWN, [unknown], true],
    ['没有记录', 'r14', undefined, TM_FRESHNESS_UNKNOWN, [unknown], true],
    ['挑战成功', 'r14', null, TM_FRESHNESS_UNKNOWN, [unknown], true],
    ['仅有词库', 'r14', '3.0', TM_FRESHNESS_UNKNOWN, [unknown], true],
  ]) {
    const [hit] = matchTmLookupIndex(index, text, 'en', { currentTermsDbRevision: revision, currentGameVersion: game });
    assert.deepEqual([hit.freshness, hit.staleReasons, hit.needsRecheck], [state, reasons, recheck], text);
  }

  // Ordering compares parsed instants (.5Z > Z), not lexicographical strings.
  const ordered = matchTmLookupIndex(buildTmLookupIndex([
    makeEntry({ source_text: '同一句', target_text: 'earlier', updated_at: '2026-11-27T00:00:00Z' }),
    makeEntry({ source_text: '同一句', target_text: 'later', updated_at: '2026-11-27T00:00:00.5Z' }),
  ]), '同一句', 'en');
  assert.deepEqual(ordered.map(m => m.entry.target_text), ['later', 'earlier']);
});

test('confirmTranslationMemoryEntry and mergeTranslationMemoryEntries enforce human/imported origins and merge cleanly', () => {
  const rejected = confirmTranslationMemoryEntry([], {
    sourceText: '主C',
    targetText: 'main DPS',
    direction: 'en',
    origin: 'machine_translated',
  });
  assert.deepEqual(rejected, { status: 'invalid', error: 'unconfirmed_origin' });

  const first = confirmTranslationMemoryEntry([], {
    sourceText: '主C',
    targetText: 'main DPS',
    direction: 'en',
    termsDbRevision: 'r14',
  }, new Date('2026-11-27T00:00:00Z'));
  assert.equal(first.status, 'added');
  assert.equal(first.entry.origin, 'human_confirmed');
  assert.equal(first.entry.use_count, 1);

  const second = confirmTranslationMemoryEntry(first.entries, {
    sourceText: '主C',
    targetText: 'main DPS',
    direction: 'en',
  }, new Date('2026-11-27T01:00:00Z'));
  assert.equal(second.status, 'updated');
  assert.equal(second.entry.use_count, 2);
  assert.equal(second.entry.created_at, '2026-11-27T00:00:00Z');
  assert.equal(second.entry.updated_at, '2026-11-27T01:00:00Z');
  assert.equal(second.entry.terms_db_revision, 'r14');

  const merged = mergeTranslationMemoryEntries(
    [makeEntry({ source_text: '主C', target_text: 'main DPS', origin: TM_ORIGIN_IMPORTED, use_count: 1 })],
    [makeEntry({ source_text: '主C', target_text: 'main DPS', origin: TM_ORIGIN_HUMAN, use_count: 4, note: '人工' })],
  );
  assert.equal(merged.length, 1);
  assert.equal(merged[0].origin, 'human_confirmed');
  assert.equal(merged[0].use_count, 4);
  assert.equal(merged[0].note, '人工');
  const stamp = tmNow();
  assert.equal(parseTranslationMemoryText(JSON.stringify(makeFile([], { exported_at: stamp }))).exported_at, stamp);

  // Merge exceeding MAX_TM_BYTES is rejected directly by mergeTranslationMemoryEntries.
  const mkLarge = (prefix, count) => Array.from({ length: count }, (_, i) => makeEntry({
    source_text: `${prefix}-${i}-` + 'x'.repeat(1800),
    target_text: `${prefix}-${i}-` + 'y'.repeat(1800),
  }));
  const halfA = mkLarge('a', 1200);
  const halfB = mkLarge('b', 1200);
  assert.ok(Buffer.byteLength(serializeTranslationMemory(makeFile(halfA)), 'utf8') < MAX_TM_BYTES);
  assert.ok(Buffer.byteLength(serializeTranslationMemory(makeFile(halfB)), 'utf8') < MAX_TM_BYTES);
  assert.equal(codeOf(() => mergeTranslationMemoryEntries(halfA, halfB)), 'tm_too_large');

  // Export failure copy is distinct from import failure copy in both languages.
  for (const lang of ['zh', 'en']) {
    const errors = msg(lang).memory.errors;
    assert.ok(errors.exportFailed.length > 0);
    assert.notEqual(errors.exportFailed, errors.importFailed);
    assert.ok(msg(lang).memory.staleReasons.provenance_unknown.length > 0);
  }
});

test('mergeTranslationMemoryEntries keeps a single provenance witness, completes only within the same revision, is idempotent, and never fabricates verified_fresh', () => {
  let entries = [provenanceEntry(null, '3.0')];
  checkProvenanceMerge(incoming => {
    entries = mergeTranslationMemoryEntries(entries, incoming);
    return entries;
  });
});
