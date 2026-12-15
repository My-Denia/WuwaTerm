import assert from 'node:assert/strict';
import test from 'node:test';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
} from '../lib/knowledge-query.js';
import { CAPABILITY_TRANSLATION_CONTEXT } from '../lib/semantic-review.js';
import { CAPABILITY_STRUCTURE_CHECK, STRUCTURE_CHECKS } from '../lib/structure-check.js';
import { confirmTranslationMemoryEntry } from '../lib/translation-memory.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

const REV = 'a'.repeat(64);
const GAME = '3.7.0';
const BASIS = { currentTermsDbRevision: REV, currentGameVersion: GAME };

const quiet = { setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {} };
const clock = (now = 1_700_000_000_000) => ({ now: () => now, ...quiet });

function jsonReply(body, status = 200) {
  return {
    response: new Response(JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json' },
    }),
    value: body,
  };
}

function okStructureResponse(batch) {
  return {
    request_id: 'req-struct',
    check_version: 'structure-check-v1',
    checks: [...STRUCTURE_CHECKS],
    segments: batch.segments.map((seg, index) => ({
      index,
      segment_id: seg.segment_id,
      findings: [],
      omitted_findings: 0,
      layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
    })),
  };
}

function samplePromptReferences(revision = REV) {
  return {
    calls: [
      {
        index: 0,
        attempt_kind: 'initial',
        outcome: 'response_received',
        knowledge_revision: revision,
      },
    ],
    items: [
      {
        kind: 'locked_term',
        source: '今汐',
        zh: '今汐',
        en: 'Jinhsi',
        category: null,
        entity_id: null,
        entity_type: null,
        trust_tier: null,
        retrieval_channel: null,
        gloss: null,
        call_indexes: [0],
      },
      {
        kind: 'domain_knowledge',
        source: '夜归',
        zh: '夜归',
        en: 'Midnight Rangers',
        category: null,
        entity_id: 'faction:midnight_rangers',
        entity_type: 'faction',
        trust_tier: 'official_authoritative',
        retrieval_channel: 'lexical_alias',
        gloss: 'Jinzhou military faction',
        call_indexes: [0],
      },
    ],
    knowledge_revisions: [revision],
    truncated: false,
  };
}

async function flushMicrotasks(rounds = 14) {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

test('session defaults, setters, and clearPromptReferences behave as specified', () => {
  const doc = createWorkbenchController({ clock: clock(), onPoolRefresh: () => {} });
  const init = doc.getSnapshot();
  assert.equal(init.retrievalMode, 'auto');
  assert.equal(init.includePromptReferences, true);
  assert.equal(init.documentPromptReference, null);
  assert.deepEqual(init.segmentPromptReferences, {});

  doc.setRetrievalMode('lexical');
  doc.setIncludePromptReferences(false);
  assert.equal(doc.getSnapshot().retrievalMode, 'lexical');
  assert.equal(doc.getSnapshot().includePromptReferences, false);

  doc.setRetrievalMode('off');
  assert.equal(doc.getSnapshot().retrievalMode, 'off');
  doc.clearPromptReferences();
  assert.equal(doc.getSnapshot().documentPromptReference, null);
  assert.deepEqual(doc.getSnapshot().segmentPromptReferences, {});
  doc.dispose();
});

test('retrieval_mode and include_prompt_references obey strict capability and toggle gating across quick, single, batch, and pair entries', async () => {
  // 1. Missing translation-context-v1: NEVER synthesize context or retrieval_mode even when knowledge-retrieval-v1 is present
  {
    const bodies = [];
    const doc = createWorkbenchController({
      clock: clock(),
      onPoolRefresh: () => {},
      initialCapabilities: [CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
      post: async (_path, body) => {
        bodies.push(body);
        return jsonReply({
          kind: 'llm',
          text: 'Jinhsi',
          direction: 'en',
          dictionary_miss: false,
          request_id: 'req-no-ctx',
          prompt_references: samplePromptReferences(),
        });
      },
    });
    doc.setRetrievalMode('lexical');
    doc.editText('source', '今汐');
    await doc.translateInReview();
    assert.deepEqual(bodies, [{ text: '今汐', include_prompt_references: true }]);
    assert.equal(Object.hasOwn(bodies[0], 'context'), false);
    doc.dispose();
  }

  // 2. Has translation-context-v1, missing knowledge-retrieval-v1 and prompt-references-v1: sends context without retrieval_mode or include_prompt_references
  {
    const bodies = [];
    const doc = createWorkbenchController({
      clock: clock(),
      onPoolRefresh: () => {},
      initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT],
      post: async (_path, body) => {
        bodies.push(body);
        return jsonReply({ kind: 'llm', text: 'Jinhsi', direction: 'en', dictionary_miss: false, request_id: 'req-ctx-only' });
      },
    });
    doc.setRetrievalMode('off');
    doc.editText('source', '今汐');
    await doc.translateInReview();
    assert.deepEqual(bodies, [{ text: '今汐', context: {} }]);
    assert.equal(doc.getSnapshot().documentPromptReference, null);
    doc.dispose();
  }

  // 3. Full capabilities with includePromptReferences toggled off then on
  {
    const bodies = [];
    const doc = createWorkbenchController({
      clock: clock(),
      onPoolRefresh: () => {},
      initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
      post: async (_path, body) => {
        bodies.push(body);
        return jsonReply({
          kind: 'llm',
          text: 'Jinhsi.',
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-${bodies.length}`,
          ...(body.include_prompt_references ? { prompt_references: samplePromptReferences() } : {}),
        });
      },
    });
    doc.setRetrievalMode('off');
    doc.setIncludePromptReferences(false);
    doc.editText('source', '今汐');
    await doc.translateInReview();
    assert.deepEqual(bodies[0], { text: '今汐', context: { retrieval_mode: 'off' } });
    // Toggle off on an LLM translation must NOT create a references:null pseudo-record.
    assert.equal(doc.getSnapshot().documentPromptReference, null);

    doc.setIncludePromptReferences(true);
    doc.setRetrievalMode('lexical');
    doc.setWorkspaceMode('manuscript');
    await doc.translateInReview();
    assert.deepEqual(bodies[1], {
      text: '今汐',
      to: 'en',
      context: { retrieval_mode: 'lexical' },
      include_prompt_references: true,
    });
    const snap = doc.getSnapshot();
    assert.equal(snap.documentPromptReference?.entryKind, 'single');
    assert.equal(snap.documentPromptReference?.sourceRevision, snap.sourceRevision);
    assert.equal(snap.documentPromptReference?.targetRevision, snap.targetRevision);
    assert.deepEqual(snap.documentPromptReference?.references, samplePromptReferences());
    doc.dispose();
  }
});

test('quick and single translation record PromptReferenceRecord, keep lastTranslation unchanged, and fallback exact/fuzzy/noop to empty calls', async () => {
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async () => jsonReply({
      kind: 'exact',
      text: 'Jinhsi',
      direction: 'en',
      dictionary_miss: false,
      request_id: 'req-exact',
    }),
  });
  doc.editText('source', '今汐');
  await doc.translateInReview();
  const snap = doc.getSnapshot();
  assert.deepEqual(snap.lastTranslation, {
    source: '今汐',
    text: 'Jinhsi',
    kind: 'exact',
    direction: 'en',
    dictionaryMiss: false,
    requestId: 'req-exact',
  });
  assert.deepEqual(snap.documentPromptReference, {
    scope: 'document',
    segmentIndex: null,
    entryKind: 'quick',
    translationKind: 'exact',
    sourceText: '今汐',
    targetText: 'Jinhsi',
    sourceRevision: snap.sourceRevision,
    targetRevision: snap.targetRevision,
    references: { calls: [], items: [], knowledge_revisions: [], truncated: false },
    requestId: 'req-exact',
  });

  // Malformed prompt_references on an llm response does NOT write a references:null record
  const docBad = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async () => jsonReply({
      kind: 'llm',
      text: 'Bad refs',
      direction: 'en',
      dictionary_miss: false,
      request_id: 'req-bad',
      prompt_references: { calls: [], items: [], knowledge_revisions: ['not-hex'], truncated: false },
    }),
  });
  docBad.setWorkspaceMode('manuscript');
  docBad.editText('source', '测试');
  await docBad.translateInReview();
  assert.equal(docBad.getSnapshot().documentPromptReference, null);

  doc.dispose();
  docBad.dispose();
});

test('disabling includePromptReferences on llm quick, batch, and pair translations never writes references:null records', async () => {
  const refs = samplePromptReferences();
  let calls = 0;
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async (_path, body) => {
      calls += 1;
      return jsonReply({
        kind: 'llm',
        text: `LLM translation ${calls}.`,
        direction: 'en',
        dictionary_miss: false,
        request_id: `req-llm-${calls}`,
        ...(body.include_prompt_references ? { prompt_references: refs } : {}),
      });
    },
  });

  // 1. Record an initial translation with toggle ON, then turn toggle OFF and translate again:
  //    the prior record stays intact (now stale against new targetRevision) rather than being replaced by references:null.
  doc.editText('source', '今汐。');
  await doc.translateInReview();
  const firstRecord = doc.getSnapshot().documentPromptReference;
  assert.ok(firstRecord && firstRecord.references !== null);

  doc.setIncludePromptReferences(false);
  doc.editText('source', '今汐与夜归。');
  await doc.translateInReview();
  const afterToggleOff = doc.getSnapshot();
  assert.equal(afterToggleOff.documentPromptReference, firstRecord);
  assert.notEqual(afterToggleOff.documentPromptReference.targetText, afterToggleOff.draft.target);
  assert.notEqual(afterToggleOff.documentPromptReference.targetRevision, afterToggleOff.targetRevision);

  // 2. Batch translation and pair retranslation with toggle OFF never create references:null segment records.
  const p1 = '第一段：今汐。' + '甲'.repeat(1100);
  const p2 = '第二段：夜归。' + '乙'.repeat(1100);
  doc.replaceWithText(`${p1}\n\n${p2}`);
  assert.equal(doc.getSnapshot().includePromptReferences, false);
  await doc.startTranslateRun();
  await flushMicrotasks();
  assert.deepEqual(doc.getSnapshot().segmentPromptReferences, {});

  await doc.translatePair(0);
  assert.deepEqual(doc.getSnapshot().segmentPromptReferences, {});
  doc.dispose();
});

test('batch segment translation (blank + partial_tail) and translatePair record segmentPromptReferences with exact retrieval_mode & include_prompt_references', async () => {
  const sent = [];
  const p1 = '第一段：今汐。' + '甲'.repeat(1100);
  const p2 = '第二段：忌炎。' + '乙'.repeat(1100);
  const p3 = '第三段：夜归。' + '丙'.repeat(1100);
  const refs = samplePromptReferences();

  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async (_path, body) => {
      sent.push(body);
      const n = sent.length;
      if (n === 4) {
        return jsonReply({ kind: 'llm', text: 'Para 2 retranslated.', direction: 'en', dictionary_miss: false, request_id: `req-${n}`, prompt_references: refs });
      }
      if (body.text.startsWith('第一段')) {
        return jsonReply({ kind: 'llm', text: 'Para 1.', direction: 'en', dictionary_miss: false, request_id: `req-${n}`, prompt_references: refs });
      }
      if (body.text.startsWith('第二段')) {
        return jsonReply({ kind: 'exact', text: 'Para 2.', direction: 'en', dictionary_miss: false, request_id: `req-${n}` });
      }
      return jsonReply({ kind: 'llm', text: 'Para 3.', direction: 'en', dictionary_miss: false, request_id: `req-${n}`, prompt_references: refs });
    },
  });

  doc.setRetrievalMode('lexical');
  doc.editText('source', `${p1}\n\n${p2}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  assert.equal(sent.length, 2);
  assert.equal(sent[0].context.retrieval_mode, 'lexical');
  assert.equal(sent[0].include_prompt_references, true);
  assert.equal(sent[1].context.retrieval_mode, 'lexical');
  assert.equal(sent[1].include_prompt_references, true);

  let snap = doc.getSnapshot();
  assert.equal(snap.segmentPromptReferences[0]?.entryKind, 'batch_segment');
  assert.equal(snap.segmentPromptReferences[0]?.segmentIndex, 0);
  assert.equal(snap.segmentPromptReferences[0]?.sourceText, p1);
  assert.equal(snap.segmentPromptReferences[0]?.targetText, 'Para 1.');
  assert.deepEqual(snap.segmentPromptReferences[0]?.references, refs);
  assert.equal(snap.segmentPromptReferences[1]?.translationKind, 'exact');
  assert.deepEqual(snap.segmentPromptReferences[1]?.references, { calls: [], items: [], knowledge_revisions: [], truncated: false });

  // partial_tail batch translation appends segment 2
  doc.editText('source', `${p1}\n\n${p2}\n\n${p3}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  snap = doc.getSnapshot();
  assert.equal(snap.segmentPromptReferences[2]?.entryKind, 'batch_segment');
  assert.equal(snap.segmentPromptReferences[2]?.segmentIndex, 2);
  assert.equal(snap.segmentPromptReferences[2]?.sourceText, p3);
  assert.equal(snap.segmentPromptReferences[2]?.targetText, 'Para 3.');
  assert.equal(snap.segmentPromptReferences[2]?.targetRevision, snap.targetRevision);

  // Single-pair retranslation updates segment 1 with entryKind: 'pair'
  doc.setRetrievalMode('off');
  await doc.translatePair(1);
  snap = doc.getSnapshot();
  assert.equal(sent[3].context.retrieval_mode, 'off');
  assert.equal(sent[3].include_prompt_references, true);
  assert.equal(snap.segmentPromptReferences[1]?.entryKind, 'pair');
  assert.equal(snap.segmentPromptReferences[1]?.segmentIndex, 1);
  assert.equal(snap.segmentPromptReferences[1]?.sourceText, p2);
  assert.equal(snap.segmentPromptReferences[1]?.targetText, 'Para 2 retranslated.');
  assert.equal(snap.segmentPromptReferences[1]?.targetRevision, snap.targetRevision);

  doc.dispose();
});

test('incremental TM reuse and manual applyMemorySuggestion record tm_reuse zero-model-call records (including staged defer)', async () => {
  const s1 = '第一段原文：攻击力提升 10%。';
  const s2 = '第二段原文：暴击率提升 20%。';
  const s3 = '第三段原文：共鸣效率提升 30%。';
  let entries = [];
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s1,
    targetText: 'Para 1: ATK +10%.',
    direction: 'en',
    prevSource: null,
    nextSource: s2,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s2,
    targetText: 'Para 2: CRIT Rate +20%.',
    direction: 'en',
    prevSource: s1,
    nextSource: s3,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s3,
    targetText: 'Para 3: Energy Regen +30%.',
    direction: 'en',
    prevSource: s2,
    nextSource: null,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;

  // 1. Staged incremental TM reuse when sourceDirtyForTranslation is true
  const s3Edited = '第三段已修改：暴击伤害提升 40%。';
  let rejectSecond = false;
  let resolveSecondGate;
  const docStaged = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [
      CAPABILITY_STRUCTURE_CHECK,
      CAPABILITY_TRANSLATION_CONTEXT,
      CAPABILITY_KNOWLEDGE_RETRIEVAL,
      CAPABILITY_PROMPT_REFERENCES,
    ],
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return jsonReply(okStructureResponse(body));
      }
      if (rejectSecond) {
        return jsonReply({ reason: 'upstream_timeout' }, 504);
      }
      if (resolveSecondGate) await resolveSecondGate();
      return jsonReply({
        kind: 'llm',
        text: body.text === s2 ? 'Model Para 2.' : 'Model Para 3 edited.',
        direction: 'en',
        dictionary_miss: false,
        request_id: 'req-staged',
        prompt_references: samplePromptReferences(),
      });
    },
  });

  docStaged.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  docStaged.editText('target', 'Para 1: ATK +10%.\n\nOld Para 2.\n\nOld Para 3.');
  // Editing source sets sourceDirtyForTranslation = true
  docStaged.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  assert.equal(docStaged.getSnapshot().sourceDirtyForTranslation, true);

  // First try fails before first segment succeeds -> staged must NOT commit segmentPromptReferences
  rejectSecond = true;
  await docStaged.translateInReview();
  await flushMicrotasks();
  assert.deepEqual(docStaged.getSnapshot().segmentPromptReferences, {});

  // Retry succeeds -> staged TM reuse for segment 0 commits alongside translated segments 1 & 2
  rejectSecond = false;
  await docStaged.translateInReview();
  await flushMicrotasks();
  const stagedSnap = docStaged.getSnapshot();
  assert.equal(stagedSnap.segmentPromptReferences[0]?.entryKind, 'tm_reuse');
  assert.equal(stagedSnap.segmentPromptReferences[0]?.translationKind, 'tm');
  assert.equal(stagedSnap.segmentPromptReferences[0]?.sourceText, s1);
  assert.equal(stagedSnap.segmentPromptReferences[0]?.targetText, 'Para 1: ATK +10%.');
  assert.deepEqual(stagedSnap.segmentPromptReferences[0]?.references, {
    calls: [],
    items: [],
    knowledge_revisions: [],
    truncated: false,
  });
  assert.equal(stagedSnap.segmentPromptReferences[0]?.requestId, null);
  assert.equal(stagedSnap.segmentPromptReferences[0]?.targetRevision, 2);
  assert.equal(stagedSnap.segmentPromptReferences[1]?.entryKind, 'batch_segment');
  assert.equal(stagedSnap.segmentPromptReferences[1]?.targetRevision, stagedSnap.targetRevision);

  // 1b. Full TM reuse (remainingCount === 0) via startTranslateRun records tm_reuse for all reused segments
  const docFullTm = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK, CAPABILITY_PROMPT_REFERENCES],
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return jsonReply(okStructureResponse(body));
    },
  });
  docFullTm.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await docFullTm.startTranslateRun();
  const fullSnap = docFullTm.getSnapshot();
  assert.equal(fullSnap.segmentPromptReferences[0]?.entryKind, 'tm_reuse');
  assert.equal(fullSnap.segmentPromptReferences[1]?.entryKind, 'tm_reuse');
  assert.equal(fullSnap.segmentPromptReferences[2]?.entryKind, 'tm_reuse');
  assert.equal(fullSnap.segmentPromptReferences[2]?.targetRevision, fullSnap.targetRevision);
  docFullTm.dispose();
  docStaged.dispose();

  // 2. Manual applyMemorySuggestion on single-segment and multi-segment documents
  const docSingle = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_PROMPT_REFERENCES],
  });
  docSingle.editText('source', s1);
  const outcome1 = docSingle.applyMemorySuggestion(0, 'Para 1: ATK +10%.');
  assert.equal(outcome1.applied, true);
  const singleSnap = docSingle.getSnapshot();
  assert.equal(singleSnap.segmentPromptReferences[0]?.entryKind, 'tm_reuse');
  assert.equal(singleSnap.segmentPromptReferences[0]?.translationKind, 'tm');
  assert.equal(singleSnap.segmentPromptReferences[0]?.sourceRevision, singleSnap.sourceRevision);
  assert.equal(singleSnap.segmentPromptReferences[0]?.targetRevision, singleSnap.targetRevision);
  assert.equal(singleSnap.documentPromptReference?.entryKind, 'tm_reuse');
  assert.equal(singleSnap.documentPromptReference?.translationKind, 'tm');
  assert.deepEqual(singleSnap.documentPromptReference?.references, {
    calls: [],
    items: [],
    knowledge_revisions: [],
    truncated: false,
  });

  // Multi-segment applyMemorySuggestion updates only segmentPromptReferences[activeIndex]
  const docMulti = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_PROMPT_REFERENCES],
  });
  docMulti.editText('source', `${s1}\n\n${s2}`);
  docMulti.editText('target', 'Old 1\n\nOld 2');
  const outcome2 = docMulti.applyMemorySuggestion(1, 'Para 2: CRIT Rate +20%.');
  assert.equal(outcome2.applied, true);
  const multiSnap = docMulti.getSnapshot();
  assert.equal(multiSnap.documentPromptReference, null);
  assert.equal(multiSnap.segmentPromptReferences[1]?.entryKind, 'tm_reuse');
  assert.equal(multiSnap.segmentPromptReferences[1]?.targetText, 'Para 2: CRIT Rate +20%.');

  docSingle.dispose();
  docMulti.dispose();
});

test('failed or cancelled translations preserve existing documentPromptReference and segmentPromptReferences', async () => {
  let mode = 'ok';
  let releasePending;
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async () => {
      if (mode === 'ok') {
        return jsonReply({
          kind: 'llm',
          text: 'Jinhsi.',
          direction: 'en',
          dictionary_miss: false,
          request_id: 'req-ok',
          prompt_references: samplePromptReferences(),
        });
      }
      if (mode === 'hold') {
        await new Promise(resolve => { releasePending = resolve; });
        return jsonReply({ kind: 'llm', text: 'Should not land', direction: 'en', dictionary_miss: false, request_id: 'req-late' });
      }
      return jsonReply({ reason: 'upstream_timeout' }, 504);
    },
  });

  doc.editText('source', '今汐');
  await doc.translateInReview();
  const initialDocRef = doc.getSnapshot().documentPromptReference;
  assert.ok(initialDocRef);

  // Trigger a failure
  mode = 'fail';
  await doc.translateInReview();
  assert.equal(doc.getSnapshot().documentPromptReference, initialDocRef);

  // Trigger cancelWait while request is in flight
  mode = 'hold';
  const pending = doc.translateInReview();
  await flushMicrotasks(4);
  doc.cancelWait();
  releasePending?.();
  await pending;
  assert.equal(doc.getSnapshot().phase, 'cancelled');
  assert.equal(doc.getSnapshot().documentPromptReference, initialDocRef);

  // Pair failure also preserves segmentPromptReferences
  const docPair = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async (_path, body) => {
      if (mode === 'ok') {
        return jsonReply({
          kind: 'llm',
          text: body.text.includes('一') ? 'One.' : 'Two.',
          direction: 'en',
          dictionary_miss: false,
          request_id: 'req-pair-ok',
          prompt_references: samplePromptReferences(),
        });
      }
      return jsonReply({ reason: 'upstream_timeout' }, 504);
    },
  });
  mode = 'ok';
  const p1 = '第一段。' + '甲'.repeat(1100);
  const p2 = '第二段。' + '乙'.repeat(1100);
  docPair.editText('source', `${p1}\n\n${p2}`);
  await docPair.startTranslateRun();
  await flushMicrotasks();
  const savedSeg0 = docPair.getSnapshot().segmentPromptReferences[0];
  assert.ok(savedSeg0);

  mode = 'fail';
  await docPair.translatePair(0);
  assert.equal(docPair.getSnapshot().segmentPromptReferences[0], savedSeg0);

  doc.dispose();
  docPair.dispose();
});

test('editing text increments revisions for staleness detection, replaceWithText/clearDraft clear records, and save() never persists session fields', async () => {
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_KNOWLEDGE_RETRIEVAL, CAPABILITY_PROMPT_REFERENCES],
    post: async () => jsonReply({
      kind: 'llm',
      text: 'Jinhsi.',
      direction: 'en',
      dictionary_miss: false,
      request_id: 'req-rev',
      prompt_references: samplePromptReferences(),
    }),
  });
  doc.setRetrievalMode('lexical');
  doc.setIncludePromptReferences(true);
  doc.setWorkspaceMode('manuscript');
  doc.editText('source', '今汐');
  await doc.translateInReview();

  const afterTr = doc.getSnapshot();
  assert.equal(afterTr.documentPromptReference?.sourceRevision, afterTr.sourceRevision);
  assert.equal(afterTr.documentPromptReference?.targetRevision, afterTr.targetRevision);

  // Edit target -> targetRevision increments, existing record stays detectable as stale
  doc.editText('target', 'Jinhsi edited.');
  const afterEdit = doc.getSnapshot();
  assert.equal(afterEdit.targetRevision, afterTr.targetRevision + 1);
  assert.equal(afterEdit.documentPromptReference?.targetRevision, afterTr.targetRevision);
  assert.notEqual(afterEdit.documentPromptReference?.targetText, afterEdit.draft.target);

  // doc.save() MUST NOT serialize any prompt-reference or retrieval session state
  const saved = doc.save();
  assert.ok(saved);
  const parsed = JSON.parse(saved.content);
  for (const forbidden of [
    'promptReferences',
    'documentPromptReference',
    'segmentPromptReferences',
    'retrievalMode',
    'includePromptReferences',
  ]) {
    assert.equal(Object.hasOwn(parsed, forbidden), false, `.wuwaterm must not contain ${forbidden}`);
    assert.equal(saved.content.includes(forbidden), false, `.wuwaterm JSON string must not contain ${forbidden}`);
  }

  // replaceWithText clears documentPromptReference & segmentPromptReferences while preserving retrievalMode & includePromptReferences
  doc.replaceWithText('新的稿件');
  const afterReplace = doc.getSnapshot();
  assert.equal(afterReplace.documentPromptReference, null);
  assert.deepEqual(afterReplace.segmentPromptReferences, {});
  assert.equal(afterReplace.retrievalMode, 'lexical');
  assert.equal(afterReplace.includePromptReferences, true);

  // Translate again then clearDraft -> clears records while preserving session toggles
  await doc.translateInReview();
  assert.ok(doc.getSnapshot().documentPromptReference);
  assert.equal(doc.clearDraft(), true);
  const afterClear = doc.getSnapshot();
  assert.equal(afterClear.documentPromptReference, null);
  assert.deepEqual(afterClear.segmentPromptReferences, {});
  assert.equal(afterClear.retrievalMode, 'lexical');
  assert.equal(afterClear.includePromptReferences, true);

  doc.dispose();
});
