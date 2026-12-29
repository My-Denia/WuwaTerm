import { memorySlots } from '../lib/tm-segment.ts';
import assert from 'node:assert/strict';
import test from 'node:test';
import { quickReplies } from '../lib/workbench-store.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import { CAPABILITY_PROMPT_REFERENCES } from '../lib/knowledge-query.js';
import { CAPABILITY_STRUCTURE_CHECK, STRUCTURE_CHECKS } from '../lib/structure-check.js';
import { confirmTranslationMemoryEntry } from '../lib/translation-memory.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { documentResponse, documentRoute, refusal } from './helpers/document-fake.mjs';

const REV = 'a'.repeat(64);
const GAME = '3.7.0';
const BASIS = { currentTermsDbRevision: REV, currentGameVersion: GAME };

const CAPS = [CAPABILITY_DOCUMENT_TRANSLATION, CAPABILITY_PROMPT_REFERENCES];
/** A reply that reports references when the request asked for them, as Core does. */
const referenced = (body, translation, references) => documentResponse(body, translation,
  body.include_prompt_references ? { extra: { prompt_references: references } } : {});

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
  assert.equal(init.includePromptReferences, true);
  assert.equal(init.documentPromptReference, null);
  assert.deepEqual(init.segmentPromptReferences, {});

  doc.setIncludePromptReferences(false);
  assert.equal(doc.getSnapshot().includePromptReferences, false);

  doc.clearPromptReferences();
  assert.equal(doc.getSnapshot().documentPromptReference, null);
  assert.deepEqual(doc.getSnapshot().segmentPromptReferences, {});
  doc.dispose();
});

test('include_prompt_references follows the capability and the toggle, for quick and single translation', async () => {
  // Without prompt-references-v1 nothing is asked for and nothing is recorded.
  {
    const route = documentRoute(() => 'Jinhsi', { extra: { prompt_references: samplePromptReferences() } });
    const doc = createWorkbenchController({
      clock: clock(),
      onPoolRefresh: () => {},
      initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
      streamPost: route.streamPost,
    });
    doc.editText('source', '今汐');
    await doc.translateInReview();
    assert.equal(doc.getSnapshot().draft.target, 'Jinhsi');
    assert.equal(route.calls[0].body.include_prompt_references, undefined);
    assert.equal(doc.getSnapshot().documentPromptReference, null);
    doc.dispose();
  }

  // With it, the toggle decides.
  {
    const route = documentRoute((_text, body) => referenced(body, 'Jinhsi.', samplePromptReferences()));
    const doc = createWorkbenchController({
      clock: clock(),
      onPoolRefresh: () => {},
      initialCapabilities: CAPS,
      streamPost: route.streamPost,
    });
    doc.setIncludePromptReferences(false);
    doc.editText('source', '今汐');
    await doc.translateInReview();
    assert.equal(route.calls[0].body.include_prompt_references, undefined);
    // Toggle off on an LLM translation must NOT create a references:null pseudo-record.
    assert.equal(doc.getSnapshot().documentPromptReference, null);

    doc.setIncludePromptReferences(true);
    doc.setWorkspaceMode('manuscript');
    await doc.translateInReview();
    assert.equal(route.calls[1].body.include_prompt_references, true);
    const snap = doc.getSnapshot();
    assert.equal(snap.documentPromptReference?.entryKind, 'single');
    assert.equal(snap.documentPromptReference?.sourceRevision, snap.sourceRevision);
    assert.equal(snap.documentPromptReference?.targetRevision, snap.targetRevision);
    assert.deepEqual(snap.documentPromptReference?.references, samplePromptReferences());
    doc.dispose();
  }
});

test('quick and single translation record PromptReferenceRecord, associate the result with the translated draft, and fallback exact/fuzzy/noop to empty calls', async () => {
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: CAPS,
    streamPost: documentRoute(() => 'Jinhsi', { kind: 'exact', requestId: 'req-exact' }).streamPost,
  });
  doc.editText('source', '今汐');
  await doc.translateInReview();
  const snap = doc.getSnapshot();
  assert.deepEqual(quickReplies.get(snap.draft), {
    kind: 'exact',
    direction: 'en',
    dictionaryMiss: false,
    requestId: 'req-exact',
  });
  assert.deepEqual(snap.documentPromptReference, {
    receipt: memorySlots(snap.draft)[0].receipt,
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

  // An llm reply that reports no references does NOT write a references:null record
  const docBare = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: CAPS,
    streamPost: documentRoute(() => 'No refs', { requestId: 'req-none' }).streamPost,
  });
  docBare.setWorkspaceMode('manuscript');
  docBare.editText('source', '测试');
  await docBare.translateInReview();
  assert.equal(docBare.getSnapshot().draft.target, 'No refs');
  assert.equal(docBare.getSnapshot().documentPromptReference, null);

  doc.dispose();
  docBare.dispose();
});

test('disabling includePromptReferences on llm quick, batch, and pair translations never writes references:null records', async () => {
  const refs = samplePromptReferences();
  const route = documentRoute((_text, body, n) => referenced(body, `LLM translation ${n}.`, refs));
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: CAPS,
    streamPost: route.streamPost,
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

test('batch segment translation (blank + partial_tail) and translatePair record segmentPromptReferences and ask for references', async () => {
  const route = documentRoute((text, body, n) => {
    if (n === 4) return referenced(body, 'Para 2 retranslated.', refs);
    if (text.startsWith('第一段')) return referenced(body, 'Para 1.', refs);
    if (text.startsWith('第二段')) return documentResponse(body, 'Para 2.', { kind: 'exact' });
    return referenced(body, 'Para 3.', refs);
  });
  const sent = route.calls;
  const p1 = '第一段：今汐。' + '甲'.repeat(1100);
  const p2 = '第二段：忌炎。' + '乙'.repeat(1100);
  const p3 = '第三段：夜归。' + '丙'.repeat(1100);
  const refs = samplePromptReferences();

  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    streamPost: route.streamPost,
  });

  doc.editText('source', `${p1}\n\n${p2}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  assert.equal(sent.length, 2);
  assert.deepEqual(sent.map(call => call.body.include_prompt_references), [true, true]);

  let snap = doc.getSnapshot();
  assert.equal(segmentEvidence(snap, 0)?.entryKind, 'batch_segment');
  assert.equal(segmentEvidence(snap, 0)?.segmentIndex, 0);
  assert.equal(segmentEvidence(snap, 0)?.sourceText, p1);
  assert.equal(segmentEvidence(snap, 0)?.targetText, 'Para 1.');
  assert.deepEqual(segmentEvidence(snap, 0)?.references, refs);
  assert.equal(segmentEvidence(snap, 1)?.translationKind, 'exact');
  assert.deepEqual(segmentEvidence(snap, 1)?.references, { calls: [], items: [], knowledge_revisions: [], truncated: false });

  // partial_tail batch translation appends segment 2
  doc.editText('source', `${p1}\n\n${p2}\n\n${p3}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  snap = doc.getSnapshot();
  assert.equal(segmentEvidence(snap, 2)?.entryKind, 'batch_segment');
  assert.equal(segmentEvidence(snap, 2)?.segmentIndex, 2);
  assert.equal(segmentEvidence(snap, 2)?.sourceText, p3);
  assert.equal(segmentEvidence(snap, 2)?.targetText, 'Para 3.');
  assert.equal(segmentEvidence(snap, 2)?.targetRevision, snap.targetRevision);

  // Single-pair retranslation updates segment 1 with entryKind: 'pair'
  await doc.translatePair(1);
  snap = doc.getSnapshot();
  assert.equal(sent[3].body.include_prompt_references, true);
  assert.equal(segmentEvidence(snap, 1)?.entryKind, 'pair');
  assert.equal(segmentEvidence(snap, 1)?.segmentIndex, 1);
  assert.equal(segmentEvidence(snap, 1)?.sourceText, p2);
  assert.equal(segmentEvidence(snap, 1)?.targetText, 'Para 2 retranslated.');
  assert.equal(segmentEvidence(snap, 1)?.targetRevision, snap.targetRevision);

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

  // 1. Explicit whole replacement stages incremental TM reuse.
  const s3Edited = '第三段已修改：暴击伤害提升 40%。';
  let reject = false;
  const stagedRoute = documentRoute((text, body) => (reject
    ? refusal(504, 'upstream_timeout')
    : referenced(body, text === s2 ? 'Model Para 2.' : 'Model Para 3 edited.', samplePromptReferences())));
  const docStaged = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [
      CAPABILITY_STRUCTURE_CHECK,
      ...CAPS,
    ],
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: stagedRoute.streamPost,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return jsonReply(okStructureResponse(body));
    },
  });

  docStaged.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  docStaged.editText('target', 'Para 1: ATK +10%.\n\nOld Para 2.\n\nOld Para 3.');
  docStaged.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);

  // First try is refused before any segment succeeds -> staged must NOT commit segmentPromptReferences
  reject = true;
  await docStaged.retranslate();
  await flushMicrotasks();
  assert.deepEqual(docStaged.getSnapshot().segmentPromptReferences, {});

  // Retry succeeds -> staged TM reuse for segment 0 commits alongside translated segments 1 & 2
  reject = false;
  await docStaged.retranslate();
  await flushMicrotasks();
  const stagedSnap = docStaged.getSnapshot();
  assert.equal(segmentEvidence(stagedSnap, 0)?.entryKind, 'tm_reuse');
  assert.equal(segmentEvidence(stagedSnap, 0)?.translationKind, 'tm');
  assert.equal(segmentEvidence(stagedSnap, 0)?.sourceText, s1);
  assert.equal(segmentEvidence(stagedSnap, 0)?.targetText, 'Para 1: ATK +10%.');
  assert.deepEqual(segmentEvidence(stagedSnap, 0)?.references, {
    calls: [],
    items: [],
    knowledge_revisions: [],
    truncated: false,
  });
  assert.equal(segmentEvidence(stagedSnap, 0)?.requestId, null);
  assert.equal(segmentEvidence(stagedSnap, 0)?.targetRevision, 2);
  assert.equal(segmentEvidence(stagedSnap, 1)?.entryKind, 'batch_segment');
  assert.equal(segmentEvidence(stagedSnap, 1)?.targetRevision, stagedSnap.targetRevision);

  // 1b. Full TM reuse (remainingCount === 0) via startTranslateRun records tm_reuse for all reused segments
  const docFullTm = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK, ...CAPS],
    streamPost: documentRoute(() => { throw new Error('a fully reused manuscript needs no translation'); }).streamPost,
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
  assert.equal(segmentEvidence(fullSnap, 0)?.entryKind, 'tm_reuse');
  assert.equal(segmentEvidence(fullSnap, 1)?.entryKind, 'tm_reuse');
  assert.equal(segmentEvidence(fullSnap, 2)?.entryKind, 'tm_reuse');
  assert.equal(segmentEvidence(fullSnap, 2)?.targetRevision, fullSnap.targetRevision);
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
  assert.equal(outcome1, true);
  const singleSnap = docSingle.getSnapshot();
  assert.equal(segmentEvidence(singleSnap, 0)?.entryKind, 'tm_reuse');
  assert.equal(segmentEvidence(singleSnap, 0)?.translationKind, 'tm');
  assert.equal(segmentEvidence(singleSnap, 0)?.sourceRevision, singleSnap.sourceRevision);
  assert.equal(segmentEvidence(singleSnap, 0)?.targetRevision, singleSnap.targetRevision);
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
  assert.equal(docMulti.applyMemorySuggestion(1, 'unsafe'), false);
  assert.equal(docMulti.confirmOrder(docMulti.getSnapshot().draft), true);
  const outcome2 = docMulti.applyMemorySuggestion(1, 'Para 2: CRIT Rate +20%.');
  assert.equal(outcome2, true);
  const multiSnap = docMulti.getSnapshot();
  assert.equal(multiSnap.documentPromptReference, null);
  assert.equal(segmentEvidence(multiSnap, 1)?.entryKind, 'tm_reuse');
  assert.equal(segmentEvidence(multiSnap, 1)?.targetText, 'Para 2: CRIT Rate +20%.');

  docSingle.dispose();
  docMulti.dispose();
});

test('failed or cancelled translations preserve existing documentPromptReference and segmentPromptReferences', async () => {
  let mode = 'ok';
  let releasePending;
  const route = documentRoute(async (_text, body) => {
    if (mode === 'fail') return refusal(504, 'upstream_timeout');
    if (mode === 'hold') {
      await new Promise(resolve => { releasePending = resolve; });
      return 'Should not land';
    }
    return referenced(body, 'Jinhsi.', samplePromptReferences());
  });
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: CAPS,
    streamPost: route.streamPost,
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
    initialCapabilities: CAPS,
    streamPost: documentRoute((text, body) => (mode === 'ok'
      ? referenced(body, text.includes('一') ? 'One.' : 'Two.', samplePromptReferences())
      : refusal(504, 'upstream_timeout'))).streamPost,
  });
  mode = 'ok';
  const p1 = '第一段。' + '甲'.repeat(1100);
  const p2 = '第二段。' + '乙'.repeat(1100);
  docPair.editText('source', `${p1}\n\n${p2}`);
  await docPair.startTranslateRun();
  await flushMicrotasks();
  const savedSeg0 = segmentEvidence(docPair.getSnapshot(), 0);
  assert.ok(savedSeg0);

  mode = 'fail';
  await docPair.translatePair(0);
  assert.equal(segmentEvidence(docPair.getSnapshot(), 0), savedSeg0);

  doc.dispose();
  docPair.dispose();
});

test('editing text increments revisions for staleness detection, replaceWithText/clearDraft clear records, and save() never persists session fields', async () => {
  const doc = createWorkbenchController({
    clock: clock(),
    onPoolRefresh: () => {},
    initialCapabilities: CAPS,
    streamPost: documentRoute((_text, body) => referenced(body, 'Jinhsi.', samplePromptReferences())).streamPost,
  });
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

  // replaceWithText clears documentPromptReference & segmentPromptReferences while preserving includePromptReferences
  doc.replaceWithText('新的稿件');
  const afterReplace = doc.getSnapshot();
  assert.equal(afterReplace.documentPromptReference, null);
  assert.deepEqual(afterReplace.segmentPromptReferences, {});
  assert.equal(afterReplace.includePromptReferences, true);

  // Translate again then clearDraft -> clears records while preserving session toggles
  await doc.translateInReview();
  assert.ok(doc.getSnapshot().documentPromptReference);
  assert.equal(doc.clearDraft(), true);
  const afterClear = doc.getSnapshot();
  assert.equal(afterClear.documentPromptReference, null);
  assert.deepEqual(afterClear.segmentPromptReferences, {});
  assert.equal(afterClear.includePromptReferences, true);

  doc.dispose();
});

function segmentEvidence(snapshot, index) {
  const { receipt } = memorySlots(snapshot.draft)[index];
  assert.ok(receipt);
  return snapshot.segmentPromptReferences[receipt];
}
