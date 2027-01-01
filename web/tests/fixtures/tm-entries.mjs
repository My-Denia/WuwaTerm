import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { buildTmLookupIndex, confirmTranslationMemoryEntry, matchTmLookupIndex, TM_STALE_PROVENANCE_UNKNOWN } from '../../lib/translation-memory.ts';

export function confirmedEntries(pairs, termsDbRevision, gameVersion) {
  let entries = [];
  for (const [i, [sourceText, targetText]] of pairs.entries()) {
    if (targetText === null) continue; // Context only.
    entries = confirmTranslationMemoryEntry(entries, {
      sourceText, targetText, termsDbRevision, gameVersion, direction: 'en',
      prevSource: pairs[i - 1]?.[0] ?? null,
      nextSource: pairs[i + 1]?.[0] ?? null,
    }).entries;
  }
  return entries;
}

export function threeParagraphs(revision, game) {
  const s1 = '第一段原文：攻击力提升 10%。';
  const s2 = '第二段原文：暴击率提升 20%。';
  const s3 = '第三段原文：共鸣效率提升 30%。';
  const entries = confirmedEntries([
    [s1, 'Para 1: ATK +10%.'],
    [s2, 'Para 2: CRIT Rate +20%.'],
    [s3, 'Para 3: Energy Regen +30%.'],
  ], revision, game);
  return { s1, s2, s3, entries };
}

const prevSource = '前一句。';
const nextSource = '后一句。';
const hash = value => createHash('sha256').update(value).digest('hex');

export function provenanceEntry(terms_db_revision, game_version) {
  return {
    direction: 'en', source_text: '主C', target_text: 'main DPS',
    prev_source_hash: hash(prevSource), next_source_hash: hash(nextSource),
    origin: 'imported_confirmed', terms_db_revision, game_version, note: '', use_count: 1,
    created_at: '2026-11-27T00:00:00Z', updated_at: '2026-11-27T00:00:00Z',
  };
}

// Both memory and SQLite must keep a single provenance witness.
export function checkProvenanceMerge(merge) {
  const incoming = [{ ...provenanceEntry('r14', null), origin: 'human_confirmed', note: '人工' }];
  const once = merge(incoming);
  assert.deepEqual(merge(incoming), once);
  assert.equal(once.length, 1);
  const [row] = once;
  assert.deepEqual([row.origin, row.use_count, row.terms_db_revision, row.game_version, row.note],
    ['human_confirmed', 1, 'r14', null, '人工']);
  const lookup = entries => matchTmLookupIndex(buildTmLookupIndex(entries), '主C', 'en', {
    prevSource, nextSource, currentTermsDbRevision: 'r14', currentGameVersion: '3.0',
  })[0];
  const hit = lookup(once);
  assert.equal(hit.matchKind, 'context_exact');
  assert.equal(hit.freshness, 'provenance_unknown');
  assert.equal(hit.needsRecheck, true);
  assert.deepEqual(hit.staleReasons, [TM_STALE_PROVENANCE_UNKNOWN]);

  const [cross] = merge([provenanceEntry('r15', '3.1')]);
  assert.deepEqual([cross.terms_db_revision, cross.game_version], ['r14', null]);
  const completed = merge([provenanceEntry('r14', '3.0')]);
  assert.deepEqual([completed[0].terms_db_revision, completed[0].game_version], ['r14', '3.0']);
  const verified = lookup(completed);
  assert.equal(verified.freshness, 'verified_fresh');
  assert.equal(verified.needsRecheck, false);
}
