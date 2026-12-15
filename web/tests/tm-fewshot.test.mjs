// Behavioral tests for user-memory-context-v1: TM few-shot retrieval guardrails,
// workbench context assembly (glossary + document anchor + few-shot memory),
// and BFF capability-gated forwarding/stripping + prompt_references validation.
import assert from 'node:assert/strict';
import test from 'node:test';
import { extractDocumentAnchor } from '../lib/document-anchor.ts';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_USER_MEMORY_CONTEXT,
  projectPromptReferences,
  validPromptReferences,
} from '../lib/knowledge-query.js';
import {
  CAPABILITY_TRANSLATION_CONTEXT,
  KNOWN_CAPABILITIES,
  validTranslationContext,
} from '../lib/semantic-review.js';
import { fitRequestBody } from '../lib/semantic-run.js';
import { selectUserGlossaryReferences } from '../lib/termbase.ts';
import {
  MAX_TM_FEW_SHOT_REFERENCES,
  MAX_TM_FEW_SHOT_SIDE_SCALARS,
  buildTmSimilarIndex,
  selectTmFewShotReferences,
} from '../lib/translation-memory.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import {
  parseTranslationRequest,
  proxyCapabilitiesRequest,
  proxyTranslationRequest,
} from '../lib/wuwaterm-proxy.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const REV_A = 'a'.repeat(64);
const REV_B = 'b'.repeat(64);
const STAMP_OLD = '2026-10-01T00:00:00Z';
const STAMP_NEW = '2026-11-20T00:00:00Z';

const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json' },
});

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

async function withPool(run) {
  const DB = createPool();
  try {
    return await run(DB, fixtureEnvironment(DB));
  } finally {
    DB.close();
  }
}

function makeUpstream({ capabilities = [], translation } = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    const body = init?.body ? JSON.parse(init.body) : undefined;
    calls.push({ path, method: init?.method ?? 'GET', body });
    if (path === 'v1/capabilities') {
      return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
    }
    if (path === 'v1/translations') {
      if (translation) return translation(body);
      return json({
        kind: 'llm',
        text: 'Translated text.',
        direction: body.to ?? 'en',
        dictionary_miss: false,
        request_id: 'req-tr',
      });
    }
    throw new Error(`Unexpected upstream path: ${path}`);
  };
  return { calls, fetchImpl };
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

  const index = buildTmSimilarIndex([
    staleByRevision,
    staleByGame,
    ...staleFlood,
    oversizedFresh,
    wrongDirection,
    freshSimilar,
    freshMasked,
    freshNormalized,
  ]);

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
  const competitionIndex = buildTmSimilarIndex([...longCompetitors, conciseNearMatch]);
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
  const tiedIndex = buildTmSimilarIndex(tiedEntries);
  const tiedResult = selectTmFewShotReferences(tiedIndex, '角色在空中施放共鸣技能可以触发额外协同攻击效果。', 'en', {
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
  const index = buildTmSimilarIndex(allEntries);
  const query = '共鸣技能伤害';
  const refs = selectTmFewShotReferences(index, query, 'en', {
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

test('each segment reads current consent for glossary and similar TM without changing anchors or auto-reuse', async () => {
  const posted = [];
  const similarTm = [
    tmEntry({
      source_text: '今汐释放共鸣技能，造成 120 点衍射伤害。',
      target_text: 'Jinhsi casts her Resonance Skill, dealing 120 Spectro DMG.',
      terms_db_revision: REV_A,
      game_version: '3.7.0',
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

  const ctrl = createWorkbenchController({
    initialCapabilities: [
      CAPABILITY_TRANSLATION_CONTEXT,
      CAPABILITY_USER_MEMORY_CONTEXT,
      CAPABILITY_PROMPT_REFERENCES,
    ],
    initialMode: 'manuscript',
    getTmEntries: () => similarTm,
    getTermbaseEntries: () => termbase,
    resolveTmAutoReuseBasis: async () => ({ currentTermsDbRevision: REV_A, currentGameVersion: '3.7.0' }),
    getTmServiceBasis: () => ({ currentTermsDbRevision: REV_A, currentGameVersion: '3.7.0' }),
    post: async (path, body) => {
      posted.push({ path, body });
      // Opt in after the first request, then revoke before the third.
      if (posted.length <= 2) ctrl.setSendUserMemoryReferences(posted.length === 1);
      return {
        response: json({
          kind: 'llm',
          text: `Translated segment ${posted.length}.`,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-${posted.length}`,
          prompt_references: {
            calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: null }],
            items: [
              {
                kind: 'user_glossary',
                source: '主C',
                zh: '主C',
                en: 'main DPS',
                category: 'preferred_term',
                entity_id: 'tb-001',
                entity_type: null,
                trust_tier: null,
                retrieval_channel: null,
                gloss: 'team role',
                call_indexes: [0],
              },
              {
                kind: 'memory_reference',
                source: similarTm[0].source_text,
                zh: similarTm[0].source_text,
                en: similarTm[0].target_text,
                category: 'masked',
                entity_id: null,
                entity_type: null,
                trust_tier: null,
                retrieval_channel: null,
                gloss: null,
                call_indexes: [0],
              },
            ],
            knowledge_revisions: [],
            truncated: false,
          },
        }),
        value: {
          kind: 'llm',
          text: `Translated segment ${posted.length}.`,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-${posted.length}`,
          prompt_references: {
            calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: null }],
            items: [
              {
                kind: 'user_glossary',
                source: '主C',
                zh: '主C',
                en: 'main DPS',
                category: 'preferred_term',
                entity_id: 'tb-001',
                entity_type: null,
                trust_tier: null,
                retrieval_channel: null,
                gloss: 'team role',
                call_indexes: [0],
              },
              {
                kind: 'memory_reference',
                source: similarTm[0].source_text,
                zh: similarTm[0].source_text,
                en: similarTm[0].target_text,
                category: 'masked',
                entity_id: null,
                entity_type: null,
                trust_tier: null,
                retrieval_channel: null,
                gloss: null,
                call_indexes: [0],
              },
            ],
            knowledge_revisions: [],
            truncated: false,
          },
        },
      };
    },
  });

  // All three segments match the same personal term and similar (not exact) TM entry.
  const match = '今汐作为主C，释放共鸣技能，造成 240 点衍射伤害。';
  const para1 = '# 瑝珑角色攻略\n\n《共鸣者》与《共鸣者》在主线中的定位介绍。' + match + '甲'.repeat(1_050);
  const para2 = match + '乙'.repeat(1_050);
  ctrl.edit({ source: [para1, para2, para2].join('\n\n'), target: '', direction: 'en', alignments: null });

  await ctrl.startTranslateRun();
  // Wait for serial run to finish all queued items.
  for (let i = 0; i < 50 && ctrl.getSnapshot().run.phase !== 'done'; i += 1) {
    await new Promise(r => setTimeout(r, 10));
  }

  // Similar matches never skip a model call.
  const trCalls = posted.filter(c => c.path === '/api/translations');
  assert.equal(trCalls.length, 3);
  assert.equal(ctrl.getSnapshot().tmReceipt?.reused, 0);
  assert.equal(ctrl.getSnapshot().tmReceipt?.modelCalls, 3);

  for (const index of [0, 2]) {
    const ctx = trCalls[index].body.context;
    assert.equal(Object.hasOwn(ctx, 'user_glossary_references'), false);
    assert.equal(Object.hasOwn(ctx, 'memory_references'), false);
  }
  assert.equal(trCalls[2].body.context.document_anchor.topic, '瑝珑角色攻略');

  const secondCtx = trCalls[1].body.context;
  assert.ok(secondCtx);
  assert.deepEqual(secondCtx.user_glossary_references, [
    { id: 'tb-001', source: '主C', target: 'main DPS', direction: 'en', kind: 'preferred_term', note: 'team role' },
  ]);
  assert.equal(secondCtx.document_anchor.topic, '瑝珑角色攻略');
  assert.equal(secondCtx.document_anchor.section_heading, '瑝珑角色攻略');
  assert.deepEqual(secondCtx.document_anchor.active_entities, ['共鸣者']);
  assert.ok(Array.isArray(secondCtx.memory_references) && secondCtx.memory_references.length === 1);
  assert.equal(secondCtx.memory_references[0].target, similarTm[0].target_text);
  assert.ok(secondCtx.memory_references.every(ref => !ref.target.includes('STALE_OLD_TERM')));
  assert.equal(validTranslationContext(secondCtx), true);

  // Prompt references echoed by Core with user_glossary & memory_reference are recorded on segment 1.
  const segRefs = ctrl.getSnapshot().segmentPromptReferences[1]?.references;
  assert.ok(segRefs);
  assert.deepEqual(segRefs.items.map(i => i.kind), ['user_glossary', 'memory_reference']);
  ctrl.dispose();
});

test('WorkbenchController omits user-memory-context fields when Core does not advertise user-memory-context-v1', async () => {
  const posted = [];
  const ctrl = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT],
    initialMode: 'quick',
    getTmEntries: () => [tmEntry()],
    getTermbaseEntries: () => [termbaseEntry('tb-001', '今汐', 'Jinhsi custom')],
    post: async (_path, body) => {
      posted.push(body);
      const reply = { kind: 'llm', text: 'Jinhsi.', direction: 'en', dictionary_miss: false, request_id: 'req-1' };
      return { response: json(reply), value: reply };
    },
  });
  ctrl.setSendUserMemoryReferences(true);
  ctrl.edit({ source: '今汐释放共鸣技能。', target: '', direction: 'en', alignments: null });
  await ctrl.translateInReview();
  assert.equal(posted.length, 1);
  assert.deepEqual(posted[0].context, {});
  ctrl.dispose();
});

test('WorkbenchController gates document_anchor.established_renderings on usePrecedents across translatePair and sendTranslate', async () => {
  const posted = [];
  const para1 = '今汐在第一段出场。《共鸣者》与《共鸣者》。' + '甲'.repeat(1_050);
  const para2 = '今汐在第二段登场。' + '乙'.repeat(1_050);
  const fullSource = `${para1}\n\n${para2}`;
  const fullTarget = 'Jinhsi appears in paragraph 1.';

  const makeCtrl = (usePrecedents) => {
    const ctrl = createWorkbenchController({
      initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_USER_MEMORY_CONTEXT],
      initialMode: 'manuscript',
      post: async (path, body) => {
        posted.push({ path, body });
        const reply = { kind: 'llm', text: 'Jinhsi enters paragraph 2.', direction: 'en', dictionary_miss: false, request_id: 'req-prec' };
        return { response: json(reply), value: reply };
      },
    });
    ctrl.setUsePrecedents(usePrecedents);
    ctrl.edit({
      source: fullSource,
      target: fullTarget,
      direction: 'en',
      alignments: [
        { source: { start: 0, end: Array.from(para1).length, text: para1 }, target: { start: 0, end: fullTarget.length, text: fullTarget } },
        { source: { start: Array.from(para1).length + 2, end: Array.from(fullSource).length, text: para2 }, target: null },
      ],
    });
    // Seed a human choice in segment 0 so established_renderings would be populated when precedents are enabled.
    const snap = ctrl.getSnapshot();
    const seededChoice = {
      source: fullSource,
      direction: 'en',
      source_span: { start: 0, end: 2, text: '今汐' },
      scope: 'occurrence',
      choice: 'official_pair',
      candidate: { candidate_id: REV_A, zh: '今汐', en: 'Jinhsi', category: 'character' },
      basis: { rule_version: 'review-v2', dictionary: { schema_version: '1', source_commit: null, term_count: 1, revision: REV_A } },
    };
    snap.choices.push(seededChoice);
    return ctrl;
  };

  // 1. translatePair with usePrecedents=false MUST NOT leak established_renderings (or precedents).
  const ctrlOff = makeCtrl(false);
  await ctrlOff.translatePair(1);
  assert.equal(posted.length, 1);
  assert.equal(posted[0].body.context.precedents, undefined);
  assert.equal(posted[0].body.context.document_anchor, undefined);
  ctrlOff.dispose();

  // 2. translatePair with usePrecedents=true includes established_renderings from segment 0.
  const ctrlOn = makeCtrl(true);
  await ctrlOn.translatePair(1);
  assert.equal(posted.length, 2);
  assert.deepEqual(posted[1].body.context.document_anchor?.established_renderings, [
    { source: '今汐', target: 'Jinhsi' },
  ]);
  ctrlOn.dispose();

  // 3. sendTranslate (untranslated_pairs) with usePrecedents=false MUST NOT leak established_renderings either.
  const ctrlRunOff = makeCtrl(false);
  await ctrlRunOff.startTranslateRun();
  for (let i = 0; i < 50 && ctrlRunOff.getSnapshot().run.phase !== 'done'; i += 1) {
    await new Promise(r => setTimeout(r, 10));
  }
  assert.equal(posted.length, 3);
  assert.equal(posted[2].body.context.precedents, undefined);
  assert.equal(posted[2].body.context.document_anchor, undefined);
  ctrlRunOff.dispose();
});

test('selectUserGlossaryReferences caps at 16 deduplicated entries and extractDocumentAnchor enforces 280 base / 420 total bounds', () => {
  const entries = Array.from({ length: 20 }, (_, i) => termbaseEntry(`tb-${i}`, `词条${i}`, `Term ${i}`));
  const text = entries.map(e => e.source).join(' ');
  const selected = selectUserGlossaryReferences(entries, text, 'en');
  assert.equal(selected.length, 16);

  const anchor = extractDocumentAnchor(
    ['# Guide Title\n\n## Boss Mechanics\n\n《鸣式》与《鸣式》的机制。', '当前段落'],
    1,
    [
      { source: '鸣式', target: 'Threnodian' },
      { source: '鸣式', target: 'Threnodian' }, // duplicate deduped
      { source: '主C', target: 'main DPS' },
    ],
  );
  assert.ok(anchor);
  assert.equal(anchor.topic, 'Guide Title');
  assert.equal(anchor.section_heading, 'Boss Mechanics');
  assert.deepEqual(anchor.active_entities, ['鸣式']);
  assert.deepEqual(anchor.established_renderings, [
    { source: '鸣式', target: 'Threnodian' },
    { source: '主C', target: 'main DPS' },
  ]);
  assert.equal(validTranslationContext({ document_anchor: anchor }), true);

  // Extract clamping: topic (120) + heading (120) = 240; only entities fitting inside 280 base budget are kept,
  // while established_renderings may use the remaining 420 total budget.
  const longTopic = 'T'.repeat(120);
  const longHeading = 'H'.repeat(120);
  const entA = 'AlphaEntityNameLongEnough30Chr'; // 30 scalars -> 240 + 30 = 270 <= 280
  const entB = 'BetaEntityExceedingBaseBudget2'; // 30 scalars -> 270 + 30 = 300 > 280 (must drop)
  const clamped = extractDocumentAnchor(
    [`# ${longTopic}\n## ${longHeading}\n${entA} ${entA} ${entB} ${entB}`, '当前段落'],
    1,
    [{ source: 'S'.repeat(60), target: 'R'.repeat(60) }],
  );
  assert.ok(clamped);
  const baseScalars = Array.from(clamped.topic).length
    + Array.from(clamped.section_heading).length
    + clamped.active_entities.reduce((n, e) => n + Array.from(e).length, 0);
  assert.ok(baseScalars <= 280, `baseScalars=${baseScalars} must be <= 280`);
  assert.deepEqual(clamped.active_entities, [entB]);
  assert.equal(clamped.established_renderings?.length, 1);
  assert.equal(validTranslationContext({ document_anchor: clamped }), true);
});

test('BFF proxy strips user-memory-context fields for old Core and forwards + accepts new prompt_references for new Core', async () => {
  assert.ok(KNOWN_CAPABILITIES.includes(CAPABILITY_USER_MEMORY_CONTEXT));

  const fullContext = {
    before: { source: '上一段', target: 'Previous.' },
    retrieval_mode: 'lexical',
    user_glossary_references: [
      { id: 'tb-001', source: '主C', target: 'main DPS', direction: 'en', kind: 'preferred_term', note: 'role' },
    ],
    document_anchor: {
      topic: 'Guide',
      section_heading: 'Combat',
      active_entities: ['Jinhsi'],
      established_renderings: [{ source: '主C', target: 'main DPS' }],
    },
    memory_references: [
      { source: '今汐释放共鸣技能。', target: 'Jinhsi casts her Resonance Skill.', match_kind: 'similar' },
    ],
  };
  const input = { text: '今汐作为主C登场。', to: 'en', context: fullContext, include_prompt_references: true };

  // Request parser accepts valid payload.
  const parsed = await parseTranslationRequest(new Request('https://site.test/api/translations', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(input),
  }));
  assert.equal(parsed.ok, true);

  const newPromptRefs = {
    calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: null }],
    items: [
      {
        kind: 'user_glossary',
        source: '主C',
        zh: '主C',
        en: 'main DPS',
        category: 'preferred_term',
        entity_id: 'tb-001',
        entity_type: null,
        trust_tier: null,
        retrieval_channel: null,
        gloss: 'role',
        call_indexes: [0],
      },
      {
        kind: 'memory_reference',
        source: '今汐释放共鸣技能。',
        zh: '今汐释放共鸣技能。',
        en: 'Jinhsi casts her Resonance Skill.',
        category: 'similar',
        entity_id: null,
        entity_type: null,
        trust_tier: null,
        retrieval_channel: null,
        gloss: null,
        call_indexes: [0],
      },
    ],
    knowledge_revisions: [],
    truncated: false,
  };
  assert.equal(validPromptReferences(newPromptRefs), true);
  assert.deepEqual(projectPromptReferences(newPromptRefs), newPromptRefs);

  // 1. Old Core (v0.23.1: no user-memory-context-v1): BFF MUST strip the 3 new context fields without mutating input!
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      capabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
      translation: () => json({
        kind: 'llm',
        text: 'Jinhsi enters as main DPS.',
        direction: 'en',
        dictionary_miss: false,
        request_id: 'req-old',
        prompt_references: { calls: [], items: [], knowledge_revisions: [], truncated: false },
      }),
    });
    const res = await proxyTranslationRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    const forwarded = up.calls.find(c => c.path === 'v1/translations').body;
    assert.deepEqual(forwarded, {
      text: input.text,
      to: 'en',
      context: { before: fullContext.before, retrieval_mode: 'lexical' },
      include_prompt_references: true,
    });
    assert.ok(Object.hasOwn(input.context, 'user_glossary_references'), 'input must not be mutated');
  });

  // 2. Old Core unexpectedly returns user_glossary/memory_reference in prompt_references -> fail closed 502!
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      capabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_PROMPT_REFERENCES],
      translation: () => json({
        kind: 'llm',
        text: 'Jinhsi enters.',
        direction: 'en',
        dictionary_miss: false,
        request_id: 'req-old-bad',
        prompt_references: newPromptRefs,
      }),
    });
    const res = await proxyTranslationRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 502);
    assert.equal((await res.json()).reason, 'upstream_schema_mismatch');
  });

  // 3. New Core (advertises user-memory-context-v1): BFF forwards all 3 fields and projects new prompt_references!
  await withPool(async (_DB, environment) => {
    const up = makeUpstream({
      capabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_KNOWLEDGE_RETRIEVAL,
        CAPABILITY_PROMPT_REFERENCES,
        CAPABILITY_USER_MEMORY_CONTEXT,
      ],
      translation: () => json({
        kind: 'llm',
        text: 'Jinhsi enters as main DPS.',
        direction: 'en',
        dictionary_miss: false,
        request_id: 'req-new',
        prompt_references: newPromptRefs,
      }),
    });
    const capRes = await proxyCapabilitiesRequest({ environment, fetchImpl: up.fetchImpl });
    assert.ok((await capRes.json()).capabilities.includes(CAPABILITY_USER_MEMORY_CONTEXT));

    const res = await proxyTranslationRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(res.status, 200);
    const forwarded = up.calls.find(c => c.path === 'v1/translations').body;
    assert.deepEqual(forwarded, input);
    const body = await res.json();
    assert.deepEqual(body.prompt_references, newPromptRefs);
  });

  // 4. Boundary checks for 280 base budget / 720 long-doc total budget and invalid wire shapes
  //    (over cap, >400 scalars, blank including Python Unicode whitespace U+0085/U+001C, NUL/surrogate).
  // Exact 280 base scalars + 140 rendering scalars = 420 total -> valid.
  assert.equal(validTranslationContext({
    document_anchor: {
      topic: 'a'.repeat(120),
      section_heading: 'b'.repeat(120),
      active_entities: ['c'.repeat(40)],
      established_renderings: [
        { source: 's'.repeat(60), target: 't'.repeat(60) },
        { source: 'u'.repeat(10), target: 'v'.repeat(10) },
      ],
    },
  }), true);
  // 281 base scalars (even when total <= 420) -> rejected.
  assert.equal(validTranslationContext({
    document_anchor: {
      topic: 'a'.repeat(120),
      section_heading: 'b'.repeat(120),
      active_entities: ['c'.repeat(41)],
    },
  }), false);
  // long-doc-ledger-v1 widens the total budget to 720: 280 base + 141 rendering = 421 -> valid,
  // and the widened bound still rejects 721 (280 base + 3 x 120 + 81).
  assert.equal(validTranslationContext({
    document_anchor: {
      topic: 'a'.repeat(120),
      section_heading: 'b'.repeat(120),
      active_entities: ['c'.repeat(40)],
      established_renderings: [
        { source: 's'.repeat(60), target: 't'.repeat(60) },
        { source: 'u'.repeat(11), target: 'v'.repeat(10) },
      ],
    },
  }), true);
  assert.equal(validTranslationContext({
    document_anchor: {
      topic: 'a'.repeat(120),
      section_heading: 'b'.repeat(120),
      active_entities: ['c'.repeat(40)],
      established_renderings: [
        { source: 's'.repeat(60), target: 't'.repeat(60) },
        { source: 'u'.repeat(60), target: 'v'.repeat(60) },
        { source: 'w'.repeat(60), target: 'x'.repeat(60) },
        { source: 'y'.repeat(41), target: 'z'.repeat(40) },
      ],
    },
  }), false);

  const badContexts = [
    { user_glossary_references: Array.from({ length: 17 }, (_, i) => ({ id: `tb-${i}`, source: `s${i}`, target: `t${i}`, direction: 'en', kind: 'preferred_term' })) },
    { user_glossary_references: [{ id: ' ', source: 'a', target: 'b', direction: 'en', kind: 'preferred_term' }] },
    { user_glossary_references: [{ id: '\u0085', source: 'a', target: 'b', direction: 'en', kind: 'preferred_term' }] },
    { user_glossary_references: [{ id: 'tb-1', source: '\u001c', target: 'b', direction: 'en', kind: 'preferred_term' }] },
    { user_glossary_references: [{ id: 'tb-1', source: 'a', target: 'b', direction: 'en', kind: 'unknown_kind' }] },
    { memory_references: Array.from({ length: 4 }, (_, i) => ({ source: `s${i}`, target: `t${i}`, match_kind: 'similar' })) },
    { memory_references: [{ source: 'x'.repeat(401), target: 'y', match_kind: 'similar' }] },
    { memory_references: [{ source: 'x', target: 'y', match_kind: 'exact' }] },
    { memory_references: [{ source: '\u0085', target: 'y', match_kind: 'similar' }] },
    { memory_references: [{ source: 'x\u0000y', target: 'z', match_kind: 'similar' }] },
    { document_anchor: { established_renderings: [{ source: ' ', target: 'x' }] } },
    { document_anchor: { established_renderings: [{ source: '\u0085', target: 'x' }] } },
    { document_anchor: { unknown_key: 'x' } },
  ];
  for (const bad of badContexts) {
    assert.equal(validTranslationContext(bad), false, JSON.stringify(bad));
  }
  // Prompt references user_glossary entity_id also rejects U+0085-only blank values.
  assert.equal(validPromptReferences({
    ...newPromptRefs,
    items: [{ ...newPromptRefs.items[0], entity_id: '\u0085' }],
  }), false);

  // 5. fitRequestBody trims before, then memory_references -> document_anchor -> user_glossary_references when over maxBytes.
  const fit = fitRequestBody({ text: 'hello', to: 'en', context: fullContext }, 180);
  assert.equal(fit.contextTrimmed, true);
  assert.equal(fit.body.context?.before, undefined);
  assert.equal(fit.body.context?.memory_references, undefined);
  assert.equal(fit.body.context?.document_anchor, undefined);
  assert.equal(fit.body.context?.user_glossary_references, undefined);
});

test('WorkbenchController trims memory_references before the explicit user glossary and surfaces contextTrimmed', async () => {
  const posted = [];
  const sourceTerms = Array.from({ length: 16 }, (_, i) => String.fromCodePoint(0x5000 + i).repeat(120));
  const sourceText = sourceTerms.join(' ');
  const termbase = sourceTerms.map((term, i) => ({
    id: `号${String(i).padStart(2, '0')}${'识'.repeat(61)}`,
    source: term,
    target: '译'.repeat(160),
    direction: 'en',
    kind: 'preferred_term',
    note: '注'.repeat(160),
    updated_at: STAMP_NEW,
  }));
  const sourceChars = Array.from(sourceText);
  const similarTm = [0, Math.floor((sourceChars.length - 400) / 2), sourceChars.length - 400].map((start, i) => tmEntry({
    source_text: sourceChars.slice(start, start + 400).join(''),
    target_text: String.fromCodePoint(0x6000 + i).repeat(400),
    use_count: 3 - i,
  }));

  let currentTm = similarTm;
  let currentTermbase = termbase;
  const ctrl = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_USER_MEMORY_CONTEXT],
    initialMode: 'quick',
    getTmEntries: () => currentTm,
    getTermbaseEntries: () => currentTermbase,
    post: async (_path, body) => {
      posted.push(body);
      const reply = { kind: 'llm', text: 'Translated.', direction: 'en', dictionary_miss: false, request_id: `req-${posted.length}` };
      return { response: json(reply), value: reply };
    },
  });
  try {
    ctrl.setSendUserMemoryReferences(true);
    ctrl.edit({ source: sourceText, target: '', direction: 'en', alignments: null });
    assert.equal(ctrl.getSnapshot().contextTrimmed, false);

    // A trimmed request sets the status; undoing the translated draft clears it.
    await ctrl.translateInReview();
    assert.equal(posted.length, 1);
    const body = posted[0];
    assert.equal(body.text, sourceText);
    assert.equal(body.context.user_glossary_references.length, 16);
    assert.equal(body.context.memory_references, undefined);
    assert.equal(ctrl.getSnapshot().contextTrimmed, true);
    ctrl.undo();
    assert.equal(ctrl.getSnapshot().draft.target, '');
    assert.equal(ctrl.getSnapshot().notice, 'undoLocal');
    assert.equal(ctrl.getSnapshot().contextTrimmed, false);

    // A later trimmed request sets it again, and a subsequent small request clears it.
    await ctrl.translateInReview();
    assert.equal(posted.length, 2);
    assert.equal(posted[1].context.user_glossary_references.length, 16);
    assert.equal(ctrl.getSnapshot().contextTrimmed, true);
    currentTm = [];
    currentTermbase = [];
    await ctrl.translateInReview();
    assert.equal(posted.length, 3);
    assert.equal(posted[2].context?.user_glossary_references, undefined);
    assert.equal(posted[2].context?.memory_references, undefined);
    assert.equal(ctrl.getSnapshot().contextTrimmed, false);
  } finally {
    ctrl.dispose();
  }
});

test('WorkbenchController quick auto direction matches Core script-ratio for mixed English with Han terms', async () => {
  const source = 'The boss 今汐 hits hard.';
  const posted = [];
  const termbase = [
    termbaseEntry('tb-zh', 'boss', '首领', { direction: 'zh' }),
    termbaseEntry('tb-en', '今汐', 'Jinhsi custom', { direction: 'en' }),
  ];
  const tmEntries = [
    tmEntry({ direction: 'zh', source_text: source, target_text: '首领今汐打人很痛。' }),
    tmEntry({ direction: 'en', source_text: source, target_text: 'Boss Jinhsi hits hard.' }),
  ];
  const ctrl = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_USER_MEMORY_CONTEXT],
    initialMode: 'quick',
    getTmEntries: () => tmEntries,
    getTermbaseEntries: () => termbase,
    post: async (_path, body) => {
      posted.push(body);
      const direction = body.to === 'en' ? 'en' : 'zh';
      const reply = {
        kind: 'llm',
        text: direction === 'zh' ? '首领今汐打人很痛。' : 'Boss Jinhsi hits hard.',
        direction,
        dictionary_miss: false,
        request_id: `req-${posted.length}`,
      };
      return { response: json(reply), value: reply };
    },
  });
  try {
    // 1. Default unauthorized state sends zero personal glossary/TM references and omits `to`.
    ctrl.edit({ source, target: '', direction: 'en', alignments: null });
    assert.equal(ctrl.getSnapshot().autoDirection, true);
    await ctrl.translateInReview();
    assert.equal(posted.length, 1);
    assert.equal(Object.hasOwn(posted[0], 'to'), false);
    assert.equal(posted[0].context?.user_glossary_references, undefined);
    assert.equal(posted[0].context?.memory_references, undefined);

    // 2. Authorized auto direction infers `zh` even when draft.direction starts as `en`,
    //    omitting `to` while attaching only `zh` glossary and TM references.
    ctrl.edit({ source, target: '', direction: 'en', alignments: null });
    ctrl.setSendUserMemoryReferences(true);
    await ctrl.translateInReview();
    assert.equal(posted.length, 2);
    assert.equal(Object.hasOwn(posted[1], 'to'), false);
    assert.deepEqual(posted[1].context.user_glossary_references, [
      { id: 'tb-zh', source: 'boss', target: '首领', direction: 'zh', kind: 'preferred_term', note: '' },
    ]);
    assert.deepEqual(posted[1].context.memory_references, [
      { source, target: '首领今汐打人很痛。', match_kind: 'normalized' },
    ]);
    assert.equal(validTranslationContext(posted[1].context), true);

    // 3. Explicit manual direction overrides auto inference and sends `to: 'en'` with `en` references.
    ctrl.setQuickDirection('en');
    await ctrl.translateInReview();
    assert.equal(posted.length, 3);
    assert.equal(posted[2].to, 'en');
    assert.deepEqual(posted[2].context.user_glossary_references, [
      { id: 'tb-en', source: '今汐', target: 'Jinhsi custom', direction: 'en', kind: 'preferred_term', note: '' },
    ]);
    assert.deepEqual(posted[2].context.memory_references, [
      { source, target: 'Boss Jinhsi hits hard.', match_kind: 'normalized' },
    ]);
    assert.equal(validTranslationContext(posted[2].context), true);
  } finally {
    ctrl.dispose();
  }
});
