import { memorySlots } from '../lib/tm-segment.ts';
// Personal references: TM few-shot retrieval guardrails, and what a translation request carries of the user's glossary
// and memory.
import assert from 'node:assert/strict';
import test from 'node:test';
import { CAPABILITY_PROMPT_REFERENCES } from '../lib/knowledge-query.js';
import { selectUserGlossaryReferences } from '../lib/termbase.ts';
import {
  MAX_TM_FEW_SHOT_REFERENCES,
  MAX_TM_FEW_SHOT_SIDE_SCALARS,
  selectTmFewShotReferences,
} from '../lib/translation-memory.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { documentResponse, documentRoute } from './helpers/document-fake.mjs';

const REV_A = 'a'.repeat(64);
const REV_B = 'b'.repeat(64);
const STAMP_OLD = '2026-10-01T00:00:00Z';
const STAMP_NEW = '2026-11-20T00:00:00Z';

function tmEntry(over = {}) {
  return {
    direction: 'en',
    source_text: '今汐释放共鸣技能，对前方敌人造成衍射伤害。',
    target_text: 'Jinhsi casts her Resonance Skill, dealing Spectro DMG to enemies ahead.',
    prev_source_hash: null,
    next_source_hash: null,
    origin: 'human_confirmed',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    note: '',
    use_count: 1,
    created_at: STAMP_OLD,
    updated_at: STAMP_OLD,
    ...over,
  };
}

function termbaseEntry(id, source, target, over = {}) {
  return {
    id,
    source,
    target,
    direction: 'en',
    kind: 'preferred_term',
    note: '',
    updated_at: STAMP_NEW,
    ...over,
  };
}

test('TM few-shot retrieval strictly filters stale entries (terms_revision_changed / game_version_changed), even against >32 stale competitors', () => {
  const staleByRevision = tmEntry({
    source_text: '今汐释放共鸣技能，造成高额衍射伤害。',
    target_text: 'DEPRECATED_REV_TERM casts Resonance Skill.',
    terms_db_revision: REV_B,
    game_version: '3.7.0',
    use_count: 99,
    updated_at: STAMP_NEW,
  });
  const staleByGame = tmEntry({
    source_text: '今汐释放共鸣技能，造成 120 点衍射伤害。',
    target_text: 'DEPRECATED_GAME_TERM deals 120 Spectro DMG.',
    terms_db_revision: REV_A,
    game_version: '3.6.0',
    use_count: 99,
    updated_at: STAMP_NEW,
  });
  // Flood 40 stale high-overlap entries to prove they cannot crowd out fresh entries in Top-32 selection.
  const staleFlood = Array.from({ length: 40 }, (_, i) => tmEntry({
    source_text: `今汐释放共鸣技能，造成衍射伤害并回复协奏能量（旧版本条目${i}）。`,
    target_text: `Stale flooding translation ${i}.`,
    terms_db_revision: REV_B,
    game_version: '3.6.0',
    use_count: 50,
    updated_at: STAMP_NEW,
  }));
  const freshNormalized = tmEntry({
    source_text: '今汐释放共鸣技能，造成衍射伤害。',
    target_text: 'Jinhsi casts her Resonance Skill, dealing Spectro DMG.',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 3,
  });
  const freshMasked = tmEntry({
    source_text: '今汐释放共鸣技能，造成 240 点衍射伤害。',
    target_text: 'Jinhsi casts her Resonance Skill, dealing 240 Spectro DMG.',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 2,
  });
  const freshSimilar = tmEntry({
    source_text: '今汐释放共鸣解放，对前方敌人造成衍射伤害。',
    target_text: 'Jinhsi casts her Resonance Liberation, dealing Spectro DMG to enemies ahead.',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 1,
  });
  const oversizedFresh = tmEntry({
    source_text: '今汐释放共鸣技能，' + '衍'.repeat(MAX_TM_FEW_SHOT_SIDE_SCALARS),
    target_text: 'Oversized source entry that must never be returned.',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
  });
  const wrongDirection = tmEntry({
    direction: 'zh',
    source_text: '今汐释放共鸣技能，造成衍射伤害。',
    target_text: 'Wrong direction entry.',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
  });

  const index = [
    staleByRevision,
    staleByGame,
    ...staleFlood,
    oversizedFresh,
    wrongDirection,
    freshSimilar,
    freshMasked,
    freshNormalized,
  ];

  // Exact/normalized query: stale revision match must be excluded, fresh normalized + fresh similar kept.
  const refsNorm = selectTmFewShotReferences(index, '今汐释放共鸣技能，造成衍射伤害。', 'en', {
    currentTermsDbRevision: REV_A,
    currentGameVersion: '3.7.0',
  });
  assert.ok(refsNorm.length >= 1 && refsNorm.length <= MAX_TM_FEW_SHOT_REFERENCES);
  assert.equal(refsNorm[0].match_kind, 'normalized');
  assert.equal(refsNorm[0].target, freshNormalized.target_text);
  for (const ref of refsNorm) {
    assert.ok(!ref.target.includes('DEPRECATED_'));
    assert.ok(!ref.target.includes('Stale flooding'));
    assert.ok(!ref.target.includes('Oversized'));
    assert.ok(!ref.target.includes('Wrong direction'));
    assert.ok(Array.from(ref.source).length <= MAX_TM_FEW_SHOT_SIDE_SCALARS);
    assert.ok(Array.from(ref.target).length <= MAX_TM_FEW_SHOT_SIDE_SCALARS);
  }

  // Numeric-variant query: stale game-version entry excluded; fresh numeric variant returned as `masked`.
  const refsMasked = selectTmFewShotReferences(index, '今汐释放共鸣技能，造成 360 点衍射伤害。', 'en', {
    currentTermsDbRevision: REV_A,
    currentGameVersion: '3.7.0',
  });
  assert.equal(refsMasked[0].match_kind, 'masked');
  assert.equal(refsMasked[0].target, freshMasked.target_text);
  assert.ok(refsMasked.every(r => !r.target.includes('DEPRECATED_GAME_TERM')));

  // Pure similar query: returns <= 3 fresh similar entries, none stale.
  const refsSim = selectTmFewShotReferences(index, '今汐释放共鸣技能，对前方敌人造成衍射伤害并回复协奏能量。', 'en', {
    currentTermsDbRevision: REV_A,
    currentGameVersion: '3.7.0',
  });
  assert.ok(refsSim.length >= 1 && refsSim.length <= MAX_TM_FEW_SHOT_REFERENCES);
  assert.ok(refsSim.every(r => r.match_kind === 'similar'));
  assert.ok(refsSim.every(r => !r.target.includes('Stale flooding') && !r.target.includes('DEPRECATED_')));
});

test('TM few-shot retrieval ranks by Jaccard before Top-32 (32 long-prefix competitors cannot evict concise near-match) and respects verified_fresh tie-break + 3-item cap', () => {
  // Counterexample: 32 long entries share the exact query prefix ("共鸣技能伤害") and therefore have the
  // exact same intersection count as the concise near-match "共鸣技能伤害！", but much lower Jaccard.
  const longCompetitors = Array.from({ length: 32 }, (_, i) => tmEntry({
    source_text: `共鸣技能伤害在触发共鸣回路后的第${i}段派生效果会附加额外协奏能量并重置冷却时间且提升暴击率与暴击伤害加成。`,
    target_text: `Long competitor translation #${i}.`,
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 50,
    updated_at: STAMP_NEW,
  }));
  const conciseNearMatch = tmEntry({
    source_text: '共鸣技能伤害！',
    target_text: 'Resonance Skill DMG!',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 1,
    updated_at: STAMP_OLD,
  });
  const competitionIndex = [...longCompetitors, conciseNearMatch];
  const competitionResult = selectTmFewShotReferences(competitionIndex, '共鸣技能伤害', 'en', {
    currentTermsDbRevision: REV_A,
    currentGameVersion: '3.7.0',
  });
  assert.ok(competitionResult.length >= 1 && competitionResult.length <= MAX_TM_FEW_SHOT_REFERENCES);
  assert.equal(competitionResult[0].source, '共鸣技能伤害！');
  assert.equal(competitionResult[0].target, 'Resonance Skill DMG!');
  assert.equal(competitionResult[0].match_kind, 'similar');

  // Equal-Jaccard tie-break: verified_fresh ranks ahead of provenance_unknown, capped strictly at 3 items.
  const tiedEntries = [
    tmEntry({
      source_text: '角色在空中施放共鸣技能可以触发额外协同攻击效果。',
      target_text: 'Unknown provenance #1.',
      terms_db_revision: null,
      game_version: null,
      use_count: 10,
      updated_at: STAMP_NEW,
    }),
    tmEntry({
      source_text: '角色在空中施放共鸣技能可以触发额外协同攻击效果。',
      target_text: 'Verified fresh winner.',
      terms_db_revision: REV_A,
      game_version: '3.7.0',
      use_count: 1,
      updated_at: STAMP_OLD,
    }),
    ...Array.from({ length: 10 }, (_, i) => tmEntry({
      source_text: `角色在空中施放共鸣技能可以触发额外协同攻击效果${i}。`,
      target_text: `Additional candidate ${i}.`,
      terms_db_revision: null,
      game_version: null,
      use_count: 2,
    })),
  ];
  const tiedResult = selectTmFewShotReferences(tiedEntries, '角色在空中施放共鸣技能可以触发额外协同攻击效果。', 'en', {
    currentTermsDbRevision: REV_A,
    currentGameVersion: '3.7.0',
  });
  assert.equal(tiedResult.length, MAX_TM_FEW_SHOT_REFERENCES);
  assert.equal(tiedResult[0].target, 'Verified fresh winner.');
});

test('TM few-shot retrieval is strictly equivalent to full-scan exact Jaccard even with 2,001 stale high-frequency prefix entries', () => {
  // Exact counterexample: querying "共鸣技能伤害" with 2,001 stale entries starting with "共鸣技能伤"
  // plus 32 short competitors ("能伤害+单字") and "共鸣技能伤势" (which ONLY shares the high-frequency
  // prefix "共鸣技能伤"). No posting list is skipped, so "共鸣技能伤势" is never missed and output
  // matches a reference brute-force exact Jaccard scan identically.
  const staleHighFreqFlood = Array.from({ length: 2_001 }, (_, i) => tmEntry({
    source_text: `共鸣技能伤旧版本记录${i}`,
    target_text: `Stale high-freq entry ${i}.`,
    terms_db_revision: REV_B,
    game_version: '3.6.0',
    use_count: 20,
    updated_at: STAMP_NEW,
  }));
  const shortCompetitors = Array.from({ length: 32 }, (_, i) => tmEntry({
    source_text: `能伤害${String.fromCharCode(0x4e00 + i)}`,
    target_text: `Short competitor ${i}.`,
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 50,
    updated_at: STAMP_NEW,
  }));
  const prefixOnlyNearMatch = tmEntry({
    source_text: '共鸣技能伤势',
    target_text: 'Resonance Skill Injury',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 1,
    updated_at: STAMP_OLD,
  });
  const conciseNearMatch = tmEntry({
    source_text: '共鸣技能伤害！',
    target_text: 'Resonance Skill DMG!',
    terms_db_revision: REV_A,
    game_version: '3.7.0',
    use_count: 1,
    updated_at: STAMP_OLD,
  });

  const allEntries = [...staleHighFreqFlood, ...shortCompetitors, prefixOnlyNearMatch, conciseNearMatch];
  const query = '共鸣技能伤害';
  const refs = selectTmFewShotReferences(allEntries, query, 'en', {
    minScore: 0.15,
    currentTermsDbRevision: REV_A,
    currentGameVersion: '3.7.0',
  });

  // Reference brute-force exact 2/3-gram Jaccard scan over all non-stale entries.
  const gramsOf = (text) => {
    const chars = Array.from(text.trim().replace(/\s+/gu, ' ').toLowerCase());
    const set = new Set();
    for (let i = 0; i + 1 < chars.length; i += 1) {
      set.add(chars[i] + chars[i + 1]);
      if (i + 2 < chars.length) set.add(chars[i] + chars[i + 1] + chars[i + 2]);
    }
    return set;
  };
  const qGrams = gramsOf(query);
  const expected = allEntries
    .map((entry, order) => {
      if (entry.direction !== 'en') return null;
      if (entry.terms_db_revision !== null && entry.terms_db_revision !== REV_A) return null;
      if (entry.game_version !== null && entry.game_version !== '3.7.0') return null;
      const eGrams = gramsOf(entry.source_text);
      let inter = 0;
      for (const g of qGrams) if (eGrams.has(g)) inter += 1;
      const score = inter / (qGrams.size + eGrams.size - inter);
      if (score < 0.15) return null;
      return { entry, score, order };
    })
    .filter(Boolean)
    .sort((a, b) =>
      b.score - a.score
      || b.entry.use_count - a.entry.use_count
      || b.entry.updated_at.localeCompare(a.entry.updated_at)
      || a.order - b.order)
    .slice(0, MAX_TM_FEW_SHOT_REFERENCES)
    .map(item => ({ source: item.entry.source_text, target: item.entry.target_text, match_kind: 'similar' }));

  assert.deepEqual(refs, expected);
  assert.equal(refs[0].source, '共鸣技能伤害！');
  assert.equal(refs[1].source, '共鸣技能伤势');
  assert.ok(refs.every(r => !r.target.includes('Stale high-freq')));
});

test('few-shot selection folds Unicode, uses the kernel threshold and accepts a lower explicit cutoff', () => {
  const entries = [tmEntry({ source_text: 'Straße', target_text: '街道' })];
  assert.equal(selectTmFewShotReferences(entries, 'STRASSE', 'en', { minScore: 1 })[0].target, '街道');
  assert.deepEqual(selectTmFewShotReferences(entries, 'strasbourg', 'en'), []);
  assert.equal(selectTmFewShotReferences(entries, 'strasbourg', 'en', { minScore: 0.15 })[0].target, '街道');
});

test('personal reference preference restores only explicit true and clears on opt-out', t => {
  const values = new Map();
  const browser = new EventTarget();
  browser.localStorage = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  };
  globalThis.window = browser;
  t.after(() => { delete globalThis.window; });
  const ctrl = createWorkbenchController();
  ctrl.activate();
  assert.equal(ctrl.getSnapshot().sendUserMemoryReferences, false);
  ctrl.setSendUserMemoryReferences(true);
  ctrl.dispose();
  const restored = createWorkbenchController();
  restored.activate();
  assert.equal(restored.getSnapshot().sendUserMemoryReferences, true);
  const [key] = values.keys();
  for (const raw of ['false', '1', '"true"', 'TRUE', '{']) {
    restored.setSendUserMemoryReferences(true);
    values.set(key, raw);
    browser.dispatchEvent(new Event('storage'));
    assert.equal(restored.getSnapshot().sendUserMemoryReferences, false, raw);
  }
  restored.setSendUserMemoryReferences(true);
  restored.setSendUserMemoryReferences(false);
  assert.equal(values.size, 0);
  restored.dispose();
});

/** What Core echoes for a unit that used one glossary term and one memory example. */
function echoedReferences(example) {
  const item = (kind, source, en, category, gloss) => ({
    kind, source, zh: source, en, category, entity_id: null, entity_type: null, trust_tier: null, retrieval_channel: null, gloss, call_indexes: [0],
  });
  return {
    calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: null }],
    items: [
      { ...item('user_glossary', '主C', 'main DPS', 'preferred_term', 'team role'), entity_id: 'tb-001' },
      item('memory_reference', example.source_text, example.target_text, 'masked', null),
    ],
    knowledge_revisions: [],
    truncated: false,
  };
}

/**
 * Three equal segments. The user opts in to sharing after the first request and out while the third is being answered,
 * which pauses the run; continuing sends that unit again.
 */
async function consentRun(t) {
  const similarTm = [
    tmEntry({
      source_text: '今汐释放共鸣技能，造成 120 点衍射伤害。',
      target_text: 'Jinhsi casts her Resonance Skill, dealing 120 Spectro DMG.',
    }),
    tmEntry({
      source_text: '旧版本废弃译名：今汐释放共鸣技能，造成 999 点衍射伤害。',
      target_text: 'STALE_OLD_TERM',
      terms_db_revision: REV_B,
      game_version: '3.6.0',
    }),
  ];
  const termbase = [
    termbaseEntry('tb-001', '主C', 'main DPS', { note: 'team role' }),
    termbaseEntry('tb-002', 'other term', 'unused', { direction: 'zh' }),
  ];
  let ctrl;
  const route = documentRoute((_text, body, n) => {
    if (n === 1) ctrl.setSendUserMemoryReferences(true);
    if (n === 3) ctrl.setSendUserMemoryReferences(false);
    return documentResponse(body, `Translated segment ${n}.`,
      body.examples ? { extra: { prompt_references: echoedReferences(similarTm[0]) } } : {});
  });
  ctrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1', CAPABILITY_PROMPT_REFERENCES],
    initialMode: 'manuscript',
    getTmEntries: () => similarTm,
    getTermbaseEntries: () => termbase,
    resolveTmAutoReuseBasis: async () => ({ currentTermsDbRevision: REV_A, currentGameVersion: '3.7.0' }),
    getTmServiceBasis: () => ({ currentTermsDbRevision: REV_A, currentGameVersion: '3.7.0' }),
    streamPost: route.streamPost,
  });
  t.after(() => ctrl.dispose());
  const match = '今汐作为主C，释放共鸣技能，造成 240 点衍射伤害。';
  const paragraphs = ['甲', '乙', '丙'].map(pad => match + pad.repeat(1_050));
  ctrl.edit({ source: paragraphs.join('\n\n'), target: '', direction: 'en', alignments: null });
  await ctrl.startTranslateRun();
  await waitUntil(() => ctrl.getSnapshot().run.phase === 'paused');
  ctrl.resumeRun();
  await waitUntil(() => ctrl.getSnapshot().run.phase === 'done');
  return { ctrl, calls: route.calls.map(call => call.body), similarTm };
}

test('each request reads current consent for glossary and similar TM without changing auto-reuse', async t => {
  const { ctrl, calls, similarTm } = await consentRun(t);
  assert.equal(calls.length, 4);
  // Similar matches never skip a model call.
  assert.equal(ctrl.getSnapshot().tmReceipt?.reused, 0);
  assert.equal(ctrl.getSnapshot().tmReceipt?.modelCalls, 3);
  for (const index of [0, 3]) {
    assert.equal(calls[index].glossary, undefined);
    assert.equal(calls[index].examples, undefined);
  }
  for (const index of [1, 2]) {
    assert.deepEqual(calls[index].glossary, [
      { id: 'tb-001', source: '主C', target: 'main DPS', direction: 'en', kind: 'preferred_term', note: 'team role' },
    ]);
    // Only the fresh similar entry, never the stale one.
    assert.deepEqual([...new Set(calls[index].examples.map(example => example.target))], [similarTm[0].target_text]);
  }
  // Examples are tied to the paragraph they were found for.
  const example = calls[1].examples[0];
  assert.match(Array.from(calls[1].source).slice(example.start, example.end).join(''), /乙/u);
  // While shared, what Core reported for segment 2 goes back with it.
  assert.deepEqual(calls[2].done.flatMap(item => item.refs ?? []).map(ref => ref.kind), ['user_glossary', 'memory_reference']);
  // Opted out: the glossary hit Core reported for segment 2 is not sent back either.
  assert.equal(calls[3].done.flatMap(item => item.refs ?? []).some(ref => ref.kind === 'user_glossary'), false);
  // References Core echoed are recorded on the segment they came with.
  assert.deepEqual(segmentEvidence(ctrl.getSnapshot(), 1)?.references.items.map(i => i.kind), ['user_glossary', 'memory_reference']);
});

test('after opting out, no memory example Core echoed back is sent again', async t => {
  const { calls } = await consentRun(t);
  assert.deepEqual(calls[3].done.flatMap(item => item.refs ?? []).filter(ref => ref.kind === 'memory_reference'), []);
});

test('with document memory off a segment request carries no choices or profiles, and only the context that leads up to it', async t => {
  const paragraphs = ['今汐在第一段出场。', '这一段还没有译。', '今汐在第三段登场。', '今汐在第四段告别。'];
  const source = paragraphs.join('\n\n');
  const targets = ['Jinhsi appears.', 'Jinhsi steps in.'];
  const target = targets.join('\n\n');
  const span = (text, needle) => { const start = text.indexOf(needle); return { start, end: start + needle.length, text: needle }; };
  const alignments = [
    { source: span(source, paragraphs[0]), target: span(target, targets[0]) },
    { source: span(source, paragraphs[1]), target: null },
    { source: span(source, paragraphs[2]), target: span(target, targets[1]) },
    { source: span(source, paragraphs[3]), target: null },
  ];
  const ask = async usePrecedents => {
    const route = documentRoute(() => 'Jinhsi says goodbye.');
    const ctrl = createWorkbenchController({ initialCapabilities: ['document-translation-v1'], initialMode: 'manuscript', streamPost: route.streamPost });
    t.after(() => ctrl.dispose());
    ctrl.setUsePrecedents(usePrecedents);
    ctrl.edit({ source, target, direction: 'en', alignments });
    ctrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
    await ctrl.translatePair(3);
    assert.equal(route.calls.length, 1);
    return route.calls[0].body;
  };
  const off = await ask(false);
  assert.equal(off.document_memory, false);
  assert.equal(off.choices, undefined);
  assert.equal(off.profiles, undefined);
  assert.deepEqual(off.done.map(item => item.target), [undefined, targets[1]]);
  const on = await ask(true);
  assert.equal(on.document_memory, true);
  assert.deepEqual(on.profiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she' }]);
  assert.deepEqual(on.done.map(item => item.target), targets);
});

test('selectUserGlossaryReferences caps at 16 deduplicated entries', () => {
  const entries = Array.from({ length: 20 }, (_, i) => termbaseEntry(`tb-${i}`, `词条${i}`, `Term ${i}`));
  const text = entries.map(e => e.source).join(' ');
  assert.equal(selectUserGlossaryReferences(entries, text, 'en').length, 16);
});

test('quick auto direction matches Core script-ratio for mixed English with Han terms', async t => {
  const source = 'The boss 今汐 hits hard.';
  const route = documentRoute((_text, body) => (body.to === 'en' ? 'Boss Jinhsi hits hard.' : '首领今汐打人很痛。'));
  const termbase = [
    termbaseEntry('tb-zh', 'boss', '首领', { direction: 'zh' }),
    termbaseEntry('tb-en', '今汐', 'Jinhsi custom', { direction: 'en' }),
  ];
  const tmEntries = [
    tmEntry({ direction: 'zh', source_text: source, target_text: '首领今汐打人很痛。' }),
    tmEntry({ direction: 'en', source_text: source, target_text: 'Boss Jinhsi hits hard.' }),
  ];
  const ctrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    initialMode: 'quick',
    getTmEntries: () => tmEntries,
    getTermbaseEntries: () => termbase,
    streamPost: route.streamPost,
  });
  t.after(() => ctrl.dispose());
  const sent = () => route.calls.at(-1).body;

  // 1. Unshared by default: no personal glossary or memory, and no `to`.
  ctrl.edit({ source, target: '', direction: null, alignments: null });
  await ctrl.translateInReview();
  assert.equal(route.calls.length, 1);
  assert.equal(Object.hasOwn(sent(), 'to'), false);
  assert.equal(sent().glossary, undefined);
  assert.equal(sent().examples, undefined);

  // 2. Shared, direction inferred as `zh`: `to` stays omitted and only `zh` references go.
  ctrl.edit({ source, target: '', direction: null, alignments: null });
  ctrl.setSendUserMemoryReferences(true);
  await ctrl.translateInReview();
  assert.equal(Object.hasOwn(sent(), 'to'), false);
  assert.deepEqual(sent().glossary.map(entry => entry.id), ['tb-zh']);
  assert.deepEqual(sent().examples.map(example => example.target), ['首领今汐打人很痛。']);

  // 3. A picked direction overrides the inference.
  ctrl.setQuickDirection('en');
  await ctrl.translateInReview();
  assert.equal(route.calls.length, 3);
  assert.equal(sent().to, 'en');
  assert.deepEqual(sent().glossary.map(entry => entry.id), ['tb-en']);
  assert.deepEqual(sent().examples.map(example => example.target), ['Boss Jinhsi hits hard.']);
});

test('multi-unit document requests include glossary terms past 15,000 chars and stay within the 4 MiB body ceiling', async t => {
  const paragraphs = Array.from({ length: 12 }, (_, i) => (
    i === 9 ? `星海灯塔在第10段。${'甲'.repeat(1600)}` : `第${i + 1}段内容。${'甲'.repeat(1600)}`
  ));
  const source = paragraphs.join('\n\n');
  assert.ok(Array.from(source.slice(0, source.indexOf('星海灯塔'))).length > 14_000);
  const termbase = [termbaseEntry('tb-15k', '星海灯塔', 'Starlight Beacon')];
  const route = documentRoute((_text, body) => documentResponse(body, text => `EN ${text.slice(0, 6)}`));
  const ctrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    initialMode: 'manuscript',
    getTermbaseEntries: () => termbase,
    streamPost: route.streamPost,
  });
  t.after(() => ctrl.dispose());
  ctrl.setSendUserMemoryReferences(true);
  ctrl.edit({ source, target: '', direction: 'en', alignments: null });
  await ctrl.startTranslateRun();
  await waitUntil(() => ctrl.getSnapshot().run.phase === 'done');
  assert.equal(route.calls.length, 1);
  assert.deepEqual(route.calls[0].body.glossary?.map(entry => entry.id), ['tb-15k']);

  // Oversized TM examples across many paragraphs are capped to keep the request strictly within 4 MiB.
  const line = `共鸣测试段落。${'测'.repeat(50)}`;
  const tmEntries = Array.from({ length: 3 }, (_, i) => tmEntry({
    source_text: `${line}${i}`,
    // Two pairs fit the 1,200-scalar budget. Multibyte targets still exhaust the request byte cap.
    target_text: '译'.repeat(390) + i,
  }));
  const denseSource = Array.from({ length: 2_600 }, () => line).join('\n\n');
  const denseRoute = documentRoute((_text, body) => documentResponse(body, text => `EN ${text.slice(0, 2)}`));
  const denseCtrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    initialMode: 'manuscript',
    getTmEntries: () => tmEntries,
    getTermbaseEntries: () => [termbaseEntry('tb-dense', '共鸣测试', 'Resonance Test')],
    streamPost: denseRoute.streamPost,
  });
  t.after(() => denseCtrl.dispose());
  denseCtrl.setSendUserMemoryReferences(true);
  denseCtrl.edit({ source: denseSource, target: '', direction: 'en', alignments: null });
  await denseCtrl.startTranslateRun();
  await waitUntil(() => denseRoute.calls.length >= 1);
  denseCtrl.resetRun();
  const payload = denseRoute.calls[0].body;
  assert.deepEqual(payload.glossary?.map(entry => entry.id), ['tb-dense']);
  assert.ok(payload.examples.length > 0 && payload.examples.length < 2_600 * 2);
  assert.ok(Array.isArray(payload.scope) && payload.scope.length > 0, 'truncated examples clamp scope to the covered prefix');
  assert.ok(Buffer.byteLength(JSON.stringify(payload), 'utf8') <= 4 * 1024 * 1024);

  // 300-paragraph manuscript with a similar TM match at paragraph 250:
  // - With small TM (1 entry), compute budget does not split (1 request still carries paragraph 250's TM example).
  // - With large TM (10,000 entries), splits at 200 paragraphs so paragraph 250 receives its TM example on request 2,
  //   with 0 skipped/duplicated paragraphs, whole-doc progress total preserved, and no done/retrying flicker.
  const { runDisplayState } = await import('../lib/semantic-run.js');
  const p300 = Array.from({ length: 300 }, (_, i) => (
    i === 249 ? '第250段：今汐在今州城高塔释放共鸣技能。' : `第${i + 1}段：海港灯塔巡夜记录第${i + 1}条。`
  ));
  const tm250 = tmEntry({
    source_text: '今汐在今州城高塔释放共鸣技能。',
    target_text: 'Jinhsi casts her Resonance Skill atop Jinzhou Tower.',
  });
  const smallTmRoute = documentRoute((_text, body) => documentResponse(body, text => text.split('\n\n').map(p => `TR:${p.slice(0, 5)}`).join('\n\n')));
  const smallTmCtrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    initialMode: 'manuscript',
    getTmEntries: () => [tm250],
    streamPost: smallTmRoute.streamPost,
  });
  t.after(() => smallTmCtrl.dispose());
  smallTmCtrl.setSendUserMemoryReferences(true);
  smallTmCtrl.edit({ source: p300.join('\n\n'), target: '', direction: 'en', alignments: null });
  await smallTmCtrl.startTranslateRun();
  await waitUntil(() => smallTmCtrl.getSnapshot().run.phase === 'done', 500);
  assert.equal(smallTmRoute.calls.length, 1, 'small TM does not slice unnecessarily');
  assert.ok(smallTmRoute.calls[0].body.examples?.some(e => e.target === tm250.target_text));

  const largeTm = [
    tm250,
    ...Array.from({ length: 9_999 }, (_, i) => tmEntry({ source_text: `无关记忆条目${i}号文本。`, target_text: `Unrelated ${i}.` })),
  ];
  const seenStates = [];
  const splitRoute = documentRoute((_text, body) => documentResponse(body, text => text.split('\n\n').map(p => `TR:${p.slice(0, 5)}`).join('\n\n')));
  const splitCtrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    initialMode: 'manuscript',
    getTmEntries: () => largeTm,
    streamPost: splitRoute.streamPost,
  });
  t.after(() => splitCtrl.dispose());
  splitCtrl.subscribe(() => {
    const snap = splitCtrl.getSnapshot();
    seenStates.push({ reqs: splitRoute.calls.length, state: runDisplayState(snap.run), notice: snap.notice, prog: snap.run.progress });
  });
  splitCtrl.setSendUserMemoryReferences(true);
  splitCtrl.edit({ source: p300.join('\n\n'), target: '', direction: 'en', alignments: null });
  await splitCtrl.startTranslateRun();
  await waitUntil(() => splitCtrl.getSnapshot().run.phase === 'done', 500);
  assert.equal(splitRoute.calls.length, 2);
  assert.equal(splitRoute.calls[0].body.examples, undefined, 'first 200 paragraphs have no TM hit');
  assert.ok(splitRoute.calls[1].body.examples?.some(e => e.target === tm250.target_text), 'paragraph 250 receives its similar TM example');
  const outParas = splitCtrl.getSnapshot().draft.target.split('\n\n');
  assert.equal(outParas.length, 300);
  assert.equal(new Set(outParas).size, 300);
  assert.equal(seenStates.some(s => s.state === 'retrying'), false, 'continuation never flashes retrying');
  assert.equal(seenStates.filter(s => s.reqs < 2).some(s => s.state === 'done' || s.notice === 'sem:translateRunDone' || (s.prog && s.prog.done >= s.prog.total)), false, 'never flashes done before continuation');
  assert.equal(seenStates.some(s => s.reqs === 1 && s.prog && s.prog.total < 4), false, 'sliced progress total stays at whole-document count');
  assert.equal(seenStates.at(-1)?.state, 'done');

  // Single-unit paths (translateInReview and translatePair) must never clamp scope even with >200 blank-line paragraphs and large TM.
  const short260 = Array.from({ length: 260 }, (_, i) => `词${i}`).join('\n\n');
  const shortRoute = documentRoute((_text, body) => documentResponse(body, text => text.split('\n\n').map(p => `T(${p})`).join('\n\n')));
  const shortCtrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    getTmEntries: () => largeTm,
    streamPost: shortRoute.streamPost,
  });
  t.after(() => shortCtrl.dispose());
  shortCtrl.setSendUserMemoryReferences(true);
  shortCtrl.editText('source', short260);
  await shortCtrl.translateInReview();
  assert.equal(shortRoute.calls[0].body.scope, undefined);
  assert.equal((shortCtrl.getSnapshot().draft.target.match(/T\(词\d+\)/gu) || []).length, 260);

  const pairSource = `${'甲'.repeat(1800)}\n\n${short260}`;
  shortCtrl.editText('source', pairSource);
  shortCtrl.editText('target', `Old 0.\n\n${Array.from({ length: 260 }, () => 'a').join('\n\n')}`);
  const pairTarget = shortCtrl.getSnapshot().draft.target;
  const rest = pairTarget.indexOf('\n\n') + 2;
  assert.ok(shortCtrl.recordAlignment(
    { start: 1802, end: pairSource.length, text: short260 },
    { start: rest, end: pairTarget.length, text: pairTarget.slice(rest) },
  ));
  await shortCtrl.translatePair(1);
  assert.equal(shortRoute.calls[1].body.scope.length, 1);
  assert.equal(shortRoute.calls[1].body.scope[0].end, Array.from(pairSource).length);
  assert.equal((shortCtrl.getSnapshot().draft.target.match(/T\(词\d+\)/gu) || []).length, 260);

  // 200k-char manuscript without TM memory is never split and finishes in 1 request.
  const noTmSource = Array.from({ length: 112 }, (_, i) => `第${i + 1}段：${'潮'.repeat(1770)}`).join('\n\n');
  assert.ok(Array.from(noTmSource).length > 195_000 && Array.from(noTmSource).length <= 200_000);
  const noTmRoute = documentRoute((_text, body) => documentResponse(body, text => `OK-${text.slice(0, 4)}`));
  const noTmCtrl = createWorkbenchController({
    initialCapabilities: ['document-translation-v1'],
    initialMode: 'manuscript',
    streamPost: noTmRoute.streamPost,
  });
  t.after(() => noTmCtrl.dispose());
  noTmCtrl.setSendUserMemoryReferences(true);
  noTmCtrl.edit({ source: noTmSource, target: '', direction: 'en', alignments: null });
  await noTmCtrl.startTranslateRun();
  await waitUntil(() => noTmCtrl.getSnapshot().run.phase === 'done', 500);
  assert.equal(noTmRoute.calls.length, 1);
  assert.equal(noTmCtrl.getSnapshot().draft.target.split('\n\n').length, 112);
});

async function waitUntil(predicate, limit = 200) {
  for (let i = 0; i < limit; i += 1) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 5));
  }
  assert.fail('condition did not settle in time');
}

function segmentEvidence(snapshot, index) {
  const { receipt } = memorySlots(snapshot.draft)[index];
  assert.ok(receipt);
  return snapshot.segmentPromptReferences[receipt];
}
