import { isTranslated } from '../lib/draft-ownership.ts';
import { memorySlots } from '../lib/tm-segment.ts';
// Unit tests for Part 5: Batch trusted TM reuse & incremental re-translation in WorkbenchController.
import assert from 'node:assert/strict';
import test from 'node:test';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { confirmTranslationMemoryEntry } from '../lib/translation-memory.ts';
import { RuntimeStore } from '../lib/runtime-store.ts';
import { resolveTmAutoReuseBasisFromRuntime } from '../lib/tm-live-provenance.ts';
import { CAPABILITY_DICTIONARY_IDENTITY } from '../lib/semantic-review.js';
import { emptySemantic, semanticSegmentViews } from '../lib/semantic-state.js';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import { CAPABILITY_STRUCTURE_CHECK, STRUCTURE_CHECKS } from '../lib/structure-check.js';
import { layerTwoRows, structurePlan, structureSummary, structureViews } from '../lib/structure-layer.ts';
import { scalarOffset } from '../lib/workbench-model.ts';
import { documentRoute, doneTexts, plan, refusal } from './helpers/document-fake.mjs';

const REV = 'd'.repeat(64);
const GAME = '3.7.0';
const BASIS = { currentTermsDbRevision: REV, currentGameVersion: GAME };
const CAPS = [CAPABILITY_STRUCTURE_CHECK, CAPABILITY_DOCUMENT_TRANSLATION];
const sentTexts = route => route.calls.map(call => plan(call.body).text);

function okStructureResponse(batch, findingsById = {}) {
  return {
    request_id: 'req-struct',
    check_version: 'structure-check-v1',
    checks: [...STRUCTURE_CHECKS],
    segments: batch.segments.map((seg, index) => ({
      index,
      segment_id: seg.segment_id,
      findings: findingsById[seg.segment_id] ?? [],
      omitted_findings: 0,
      layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
    })),
  };
}

function buildEntries() {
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
  return { s1, s2, s3, entries };
}

async function flushMicrotasks(rounds = 12) {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise(resolve => setImmediate(resolve));
  }
}

test('full context_exact + verified_fresh document reuses all 3 segments with 0 model calls, runs Layer 1 structure check, and emits non-text receipt', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const calls = [];
  const route = documentRoute();
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: route.streamPost,
    post: async (path, body) => {
      calls.push({ path, body });
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected POST to ${path}`);
    },
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await doc.translateInReview();

  const snap = doc.getSnapshot();
  assert.equal(snap.draft.target, 'Para 1: ATK +10%.\n\nPara 2: CRIT Rate +20%.\n\nPara 3: Energy Regen +30%.');
  assert.deepEqual(memorySlots(snap.draft).map(s => s.targetText), snap.draft.target.split('\n\n'));
  assert.equal(route.calls.length, 0);
  assert.equal(calls.filter(c => c.path === '/api/structure-checks').length, 1);

  assert.deepEqual(snap.tmReceipt, {
    reused: 3,
    referenced: 0,
    staleOrUnknown: 0,
    retranslated: 0,
    demotedByStructureCheck: 0,
    demotedSegmentIndices: [],
    modelCalls: 0,
    termsDbRevision: REV,
    gameVersion: GAME,
    structureCheckStatus: 'passed',
  });
  const l1Views = structureViews(snap.draft, snap.structure);
  assert.equal(l1Views.length, 3);
  assert.deepEqual(structureSummary(l1Views), { checked: 3, withFindings: 0, findings: 0, omitted: 0, unchecked: 0 });
  // Receipt must contain ZERO segment text!
  const receiptJson = JSON.stringify(snap.tmReceipt);
  for (const text of [s1, s2, s3, 'ATK', 'CRIT', 'Energy']) {
    assert.equal(receiptJson.includes(text), false);
  }
});

test('resuming fills both gaps around a reviewed translation without consuming the middle suggestion', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const route = documentRoute();
  const doc = createWorkbenchController({
    initialMode: 'manuscript', initialCapabilities: CAPS, getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS, streamPost: route.streamPost,
    post: async (_, body) => ({ response: new Response(null, { status: 200 }), value: okStructureResponse(body) }),
  });
  const middle = '🌙 My version.';
  const source = [s1, s2, s3].join('\n\n');
  const draft = { source, target: middle, direction: 'en', alignments: [{
    source: { start: s1.length + 2, end: s1.length + 2 + s2.length, text: s2 },
    target: { start: 0, end: Array.from(middle).length, text: middle },
  }] };
  const semantic = emptySemantic();
  const span = { start: 2, end: 4, text: 'My' };
  semantic.placed.push({ stale: false, live: { source_span: null, target_span: span, suggestion_span: span } });
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic, importedBody: null });
  const ids = () => memorySlots(doc.getSnapshot().draft).map(slot => slot.id);
  const before = ids();
  await doc.startTranslateRun();
  await flushMicrotasks();
  assert.equal(doc.getSnapshot().tmReceipt?.reused, 2);
  const prefix = 'Para 1: ATK +10%.\n\n';
  for (const step of [null, 'undo', 'redo']) {
    if (step) doc[step]();
    const { draft: live, semantic: { placed } } = doc.getSnapshot();
    assert.deepEqual(ids(), before);
    assert.equal(live.target, step === 'undo' ? middle : prefix + middle + '\n\nPara 3: Energy Regen +30%.');
    assert.equal(placed[0].stale, false);
    assert.equal(placed[0].live.suggestion_span.start, (step === 'undo' ? 0 : prefix.length) + 2);
  }
  await doc.startTranslateRun();
  await flushMicrotasks();
  assert.equal(route.calls.length, 0);
  doc.dispose();
});

test('edited third segment reuses untouched first segment, demotes second to exact reference, and sends only the other 2 to be translated', async () => {
  const { s1, s2, entries } = buildEntries();
  const s3Edited = '第三段已修改：暴击伤害提升 40%。';
  const calls = [];
  const route = documentRoute(text => (text === s2 ? 'Model Para 2.' : 'Model Para 3 edited.'));
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: route.streamPost,
    post: async (path, body) => {
      calls.push({ path, body });
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected POST to ${path}`);
    },
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  const snap = doc.getSnapshot();
  // Segment 0 (`s1`, prev: null, next: s2) stayed context_exact + verified_fresh -> reused!
  // Segment 1 (`s2`, next changed from s3 to s3Edited) downgraded to `exact` -> referenced only, sent to model!
  // Segment 2 (`s3Edited`) -> unmatched, sent to model!
  assert.equal(snap.draft.target, 'Para 1: ATK +10%.\n\nModel Para 2.\n\nModel Para 3 edited.');
  assert.deepEqual(sentTexts(route), [s2, s3Edited]);
  // The reused paragraph goes along as the user's own translation.
  assert.deepEqual(doneTexts(route.calls[0].body), [s1]);
  assert.equal(route.calls[0].body.done[0].origin, 'human');
  // And translating its part again asks before replacing it.
  assert.equal(doc.retranslationNeedsConfirm(semanticSegmentViews(snap.draft, snap.semantic, null).items[0]), true);
  assert.deepEqual(snap.tmReceipt, {
    reused: 1,
    referenced: 1,
    staleOrUnknown: 0,
    retranslated: 2,
    demotedByStructureCheck: 0,
    demotedSegmentIndices: [],
    modelCalls: 2,
    termsDbRevision: REV,
    gameVersion: GAME,
    structureCheckStatus: 'passed',
  });
});

test('Layer 1 structure-check-v1 finding on a reused segment demotes it to needs_review and surfaces finding in Layer 1', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return {
        response: new Response(null, { status: 200 }),
        value: okStructureResponse(body, {
          'tm-1': [{ rule_id: 'number_missing', source_span: { start: 12, end: 14, text: '20' }, target_span: null }],
        }),
      };
    },
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await doc.startTranslateRun();

  const snap = doc.getSnapshot();
  assert.equal(snap.tmReceipt?.reused, 3);
  assert.equal(snap.tmReceipt?.demotedByStructureCheck, 1);
  assert.deepEqual(snap.tmReceipt?.demotedSegmentIndices, [1]);
  assert.equal(snap.tmReceipt?.structureCheckStatus, 'findings');
  assert.equal(snap.structure.phase, 'done');
});

test('auto-reuse fails closed (0 reused) when live server dictionary identity is unavailable or on unaligned partial target (P1-03)', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const calls = [];
  const route = documentRoute(() => 'Full model output.');
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => ({ currentTermsDbRevision: null, currentGameVersion: null }),
    streamPost: route.streamPost,
    post: async (path, body) => {
      calls.push({ path, body });
      throw new Error(`Unexpected POST to ${path}`);
    },
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  assert.equal(doc.getSnapshot().tmReceipt?.reused, 0);
  assert.equal(doc.getSnapshot().tmReceipt?.staleOrUnknown, 3);
  assert.equal(calls.filter(c => c.path === '/api/structure-checks').length, 0);
  assert.ok(route.calls.length > 0);

  // P1-03: unaligned non-empty partial target (`A'/C'` against `A/B/C`, `alignments: null`) NEVER auto-reuses!
  const callsPartial = [];
  const routePartial = documentRoute(() => 'Tail translated.');
  const docPartial = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: routePartial.streamPost,
    post: async (path, body) => {
      callsPartial.push({ path, body });
      throw new Error(`Unexpected POST to ${path}`);
    },
  });
  docPartial.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  docPartial.editText('target', 'Para 1: ATK +10%.\n\nPara 3: Energy Regen +30%.');
  await docPartial.startTranslateRun();
  await flushMicrotasks();
  assert.equal(docPartial.getSnapshot().tmReceipt, null);
  assert.equal(callsPartial.filter(c => c.path === '/api/structure-checks').length, 0);
});

test('explicit alignments with target: null reuses only the null segment with 0 model calls when context_exact + verified_fresh', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const source = `${s1}\n\n${s2}\n\n${s3}`;
  const target = 'Para 1: ATK +10%.\n\nPara 3: Energy Regen +30%.';
  const s1Len = Array.from(s1).length;
  const s2Start = s1Len + 2;
  const s2End = s2Start + Array.from(s2).length;
  const s3Start = s2End + 2;
  const s3End = s3Start + Array.from(s3).length;
  const t1Len = Array.from('Para 1: ATK +10%.').length;
  const t3Start = t1Len + 2;
  const t3End = t3Start + Array.from('Para 3: Energy Regen +30%.').length;

  const calls = [];
  const route = documentRoute();
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: route.streamPost,
    post: async (path, body) => {
      calls.push({ path, body });
      return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
    },
  });
  doc.edit({
    source,
    target,
    direction: 'en',
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(s1Len), text: s1 }, target: { start: scalarOffset(0), end: scalarOffset(t1Len), text: 'Para 1: ATK +10%.' } },
      { source: { start: scalarOffset(s2Start), end: scalarOffset(s2End), text: s2 }, target: null },
      { source: { start: scalarOffset(s3Start), end: scalarOffset(s3End), text: s3 }, target: { start: scalarOffset(t3Start), end: scalarOffset(t3End), text: 'Para 3: Energy Regen +30%.' } },
    ],
  });

  await doc.startTranslateRun();
  const snap = doc.getSnapshot();
  assert.equal(snap.draft.target, 'Para 1: ATK +10%.\n\nPara 2: CRIT Rate +20%.\n\nPara 3: Energy Regen +30%.');
  assert.equal(route.calls.length, 0);
  assert.equal(snap.tmReceipt?.reused, 1);
  assert.equal(snap.tmReceipt?.modelCalls, 0);
});

test('blank draft with short reused paragraph and 1999-scalar unreused paragraph sub-segments and translates the long paragraph without dropping it', async () => {
  const shortPara = '首段文';
  const longPara = '长'.repeat(1999);
  const confirmed = confirmTranslationMemoryEntry([], {
    sourceText: shortPara,
    targetText: 'First short paragraph.',
    direction: 'en',
    prevSource: null,
    nextSource: longPara,
    origin: 'human_confirmed',
    termsDbRevision: REV,
    gameVersion: '3.7.0',
  });
  assert.equal(confirmed.status, 'added');

  const route = documentRoute(text => `Translated(${Array.from(text).length})`);
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => confirmed.entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: route.streamPost,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
    },
  });

  doc.editText('source', `${shortPara}\n\n${longPara}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  assert.deepEqual(sentTexts(route).map(text => Array.from(text).length), [1800, 199]);
  const snap = doc.getSnapshot();
  // The two requests are parts of one source paragraph, so their translations stay one paragraph.
  assert.equal(snap.draft.target, 'First short paragraph.\n\nTranslated(1800)Translated(199)');
  assert.equal(snap.tmReceipt?.reused, 1);
  assert.equal(snap.tmReceipt?.retranslated, 2);
  assert.ok(isTranslated(snap.draft));
  assert.equal(snap.tmReceipt?.modelCalls, 2);
});

test('Finding #1: swapped 10%/20% findings appear in structureViews per segment, survive partial reuse completion, and 64 reused segments stay in 1 batch', async () => {
  // Part A: Swapped 10% and 20% between paragraph 1 and paragraph 2 on a 3-para short doc.
  // A merged whole-doc check would see both 10 and 20 and report 0 findings, but per-segment checks catch both!
  const s1 = '首段：攻击力提高 10%。';
  const s2 = '中段：暴击率提高 20%。';
  const s3 = '末段：共鸣效率提高 30%。';
  let entries = [];
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s1,
    targetText: 'Para 1: ATK +20%.', // swapped 20% instead of 10%!
    direction: 'en',
    prevSource: null,
    nextSource: s2,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s2,
    targetText: 'Para 2: CRIT Rate +10%.', // swapped 10% instead of 20%!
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

  const structBatches = [];
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      structBatches.push(body);
      return {
        response: new Response(null, { status: 200 }),
        value: okStructureResponse(body, {
          'tm-0': [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '10' }, target_span: null }],
          'tm-1': [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '20' }, target_span: null }],
        }),
      };
    },
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await doc.startTranslateRun();

  const snap = doc.getSnapshot();
  assert.equal(structBatches.length, 1);
  assert.equal(structBatches[0].segments.length, 3, 'must send only the 3 reused segments, never an extra merged tmv-0');
  assert.equal(snap.tmReceipt?.demotedByStructureCheck, 2);
  assert.deepEqual(snap.tmReceipt?.demotedSegmentIndices, [0, 1]);

  const views = structureViews(snap.draft, snap.structure);
  const summary = structureSummary(views);
  assert.equal(views.length, 3);
  assert.deepEqual(summary, { checked: 3, withFindings: 2, findings: 2, omitted: 0, unchecked: 0 });
  assert.equal(views[0].result?.findings[0].rule_id, 'number_missing');
  assert.equal(views[0].result?.findings[0].source_span?.text, '10');
  assert.equal(views[1].result?.findings[0].rule_id, 'number_missing');
  assert.equal(views[1].result?.findings[0].source_span?.text, '20');
  assert.equal(views[2].result?.findings.length, 0);

  // Part B: Partial reuse where segment 0 has a finding and segments 1..2 finish translating afterwards:
  // segment 0's Layer 1 finding MUST remain visible after translation finishes!
  const s3Edited = '末段已改：暴伤提高 40%。';
  const routePartial = documentRoute(() => 'Model translated segment.');
  const docPartial = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return {
          response: new Response(null, { status: 200 }),
          value: okStructureResponse(body, {
            'tm-0': [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '10' }, target_span: null }],
          }),
        };
      }
      throw new Error(`Unexpected path: ${path}`);
    },
    streamPost: routePartial.streamPost,
  });
  docPartial.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  await docPartial.startTranslateRun();
  await flushMicrotasks();

  const partialSnap = docPartial.getSnapshot();
  const partialViews = structureViews(partialSnap.draft, partialSnap.structure);
  assert.equal(partialViews.length, 3);
  assert.equal(partialViews[0].result?.findings.length, 1);
  assert.equal(partialViews[0].result?.findings[0].rule_id, 'number_missing');
  assert.equal(partialViews[1].result, null);
  assert.equal(partialViews[2].result, null);

  // Part C: 64 reused segments stay in exactly 1 structure-checks batch of 64 (never 65 items / 2 batches)!
  const segs64 = Array.from({ length: 64 }, (_, i) => `段${i + 1}。`);
  let entries64 = [];
  for (let i = 0; i < 64; i += 1) {
    entries64 = confirmTranslationMemoryEntry(entries64, {
      sourceText: segs64[i],
      targetText: `S${i + 1}.`,
      direction: 'en',
      prevSource: i > 0 ? segs64[i - 1] : null,
      nextSource: i + 1 < 64 ? segs64[i + 1] : null,
      termsDbRevision: REV,
      gameVersion: GAME,
    }).entries;
  }
  const batches64 = [];
  const doc64 = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries64,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      batches64.push(body);
      return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
    },
  });
  doc64.editText('source', segs64.join('\n\n'));
  await doc64.startTranslateRun();
  assert.equal(batches64.length, 1);
  assert.equal(batches64[0].segments.length, 64);
  assert.equal(doc64.getSnapshot().tmReceipt?.reused, 64);
});

test('a manually paired A/C target leaves exactly B to translate', async () => {
  const pA = `甲段：${'文'.repeat(640)}`;
  const pB = `乙段：${'文'.repeat(640)}`;
  const pC = `丙段：${'文'.repeat(600)}`;
  const route = documentRoute(() => 'Third.');
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    streamPost: route.streamPost,
  });
  doc.editText('source', `${pA}\n\n${pB}\n\n${pC}`);
  doc.editText('target', 'Alpha translated.\n\nGamma translated.');
  assert.equal(doc.resumableTranslate(), null);
  await doc.startTranslateRun();
  assert.equal(route.calls.length, 0);
  const pair = (text, value) => {
    const { source, target } = doc.getSnapshot().draft;
    const span = (body, t) => ({ text: t, start: body.indexOf(t), end: body.indexOf(t) + t.length });
    assert.equal(doc.recordAlignment(span(source, text), span(target, value)), true);
  };
  pair(pA, 'Alpha translated.');
  pair(pC, 'Gamma translated.');
  assert.equal(doc.resumableTranslate(), 'known');
  await doc.startTranslateRun();
  await flushMicrotasks();
  assert.deepEqual(sentTexts(route), [pB]);
  assert.equal(doc.getSnapshot().draft.target, 'Alpha translated.\n\nThird.\n\nGamma translated.');
});

test('Finding #6: source-dirty update reuses untouched verified TM segments, and undo/redo/edit/editText clear tmReceipt', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const s3Edited = '末段修改：暴击伤害提升 50%。';
  const route = documentRoute(text => (text === s2 ? 'Model Para 2.' : 'Model Para 3 updated.'));
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: route.streamPost,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
    },
  });

  // A deliberate full replacement can reuse known examples and replace the rest.
  doc.edit({
    source: `${s1}\n\n${s2}\n\n${s3}`,
    target: 'Para 1: ATK +10%.\n\nPara 2: CRIT Rate +20%.\n\nPara 3: Energy Regen +30%.',
    direction: 'en',
    alignments: null,
  });
  doc.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  await doc.retranslate();
  await flushMicrotasks();

  const afterUpdate = doc.getSnapshot();
  assert.equal(afterUpdate.draft.target, 'Para 1: ATK +10%.\n\nModel Para 2.\n\nModel Para 3 updated.');
  assert.deepEqual(sentTexts(route), [s2, s3Edited]);
  assert.equal(afterUpdate.tmReceipt?.reused, 1);
  assert.equal(afterUpdate.tmReceipt?.retranslated, 2);
  assert.ok(isTranslated(afterUpdate.draft));
  assert.equal(afterUpdate.tmReceipt?.modelCalls, 2);

  // undo() and redo() clear tmReceipt
  doc.undo();
  assert.equal(doc.getSnapshot().tmReceipt, null);
  doc.redo();
  assert.equal(doc.getSnapshot().tmReceipt, null);

  // Re-run to produce a receipt, then editText() clears it
  doc.editText('target', '');
  await doc.startTranslateRun();
  await flushMicrotasks();
  assert.notEqual(doc.getSnapshot().tmReceipt, null);
  doc.editText('target', 'Manual edit.');
  assert.equal(doc.getSnapshot().tmReceipt, null);
});

test('Finding #7: local pool 429/503 rejection on first remaining segment keeps modelCalls=0, retranslated=0, and the non-reused units pending', async () => {
  const { s1, s2, entries } = buildEntries();
  const s3Edited = '第三段：暴击伤害提升 40%。';
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected path: ${path}`);
    },
    streamPost: documentRoute(() => refusal(429, 'translation_pool_exhausted')).streamPost,
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  await doc.startTranslateRun();
  await flushMicrotasks();

  const snap = doc.getSnapshot();
  assert.equal(snap.tmReceipt?.reused, 1);
  assert.equal(snap.tmReceipt?.modelCalls, 0, 'locally pool-rejected 429 must not increment modelCalls');
  assert.equal(snap.tmReceipt?.retranslated, 0, 'untranslated segments rejected by pool must not count as completed');
  assert.equal(memorySlots(snap.draft).filter(row => row.aligned && !row.targetSpan).length, 2, 'both remaining segments must remain reported as pending');
});

test('Explicit replacement keeps original 3-paragraph target intact when first remaining request is pool-rejected', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const s3Edited = '末段修改：暴击伤害提升 50%。';
  const originalTarget = 'Para 1: ATK +10%.\n\nPara 2: CRIT Rate +20%.\n\nPara 3: Energy Regen +30%.';
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected path: ${path}`);
    },
    streamPost: documentRoute(() => refusal(429, 'translation_pool_exhausted')).streamPost,
  });

  doc.edit({ source: `${s1}\n\n${s2}\n\n${s3}`, target: originalTarget, direction: 'en', alignments: null });
  doc.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  await doc.retranslate();
  await flushMicrotasks();

  const snap = doc.getSnapshot();
  assert.equal(snap.draft.target, originalTarget, 'existing 3-paragraph translation must stay intact when first remaining request fails');
  assert.equal(snap.tmReceipt, null, 'uncommitted staged update must not emit a fake reuse receipt when first request fails');
});

test('Item #1 (staged invariants): late failure after edit does not restore receipt, and late first success after new alignment does not overwrite it', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const s3Edited = '末段修改：暴击伤害提升 50%。';
  const originalTarget = 'Para 1: ATK +10%.\n\nPara 2: CRIT Rate +20%.\n\nPara 3: Energy Regen +30%.';

  // Scenario B: user edits target while first staged request is in flight -> late 429 must keep tmReceipt null.
  let resolveFail;
  const failGate = new Promise(resolve => { resolveFail = resolve; });
  const docEdit = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected path: ${path}`);
    },
    streamPost: documentRoute(async () => { await failGate; return refusal(429, 'translation_pool_exhausted'); }).streamPost,
  });
  docEdit.edit({ source: `${s1}\n\n${s2}\n\n${s3}`, target: originalTarget, direction: 'en', alignments: null });
  docEdit.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  const runPromiseB = docEdit.retranslate();
  await flushMicrotasks();
  docEdit.editText('target', `${originalTarget} edited`);
  resolveFail();
  await runPromiseB;
  await flushMicrotasks();
  assert.equal(docEdit.getSnapshot().tmReceipt, null);
  assert.equal(docEdit.getSnapshot().draft.target, `${originalTarget} edited`);

  // Scenario C: user adds an explicit alignment while first staged request is in flight -> late 200 must abort commit and preserve new alignment!
  let resolveOk;
  const okGate = new Promise(resolve => { resolveOk = resolve; });
  const routeOk = documentRoute(async () => { await okGate; return 'Late translated Para 2.'; });
  const docAlign = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected path: ${path}`);
    },
    streamPost: routeOk.streamPost,
  });
  docAlign.edit({ source: `${s1}\n\n${s2}\n\n${s3}`, target: originalTarget, direction: 'en', alignments: null });
  docAlign.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  const runPromiseC = docAlign.retranslate();
  await flushMicrotasks();
  const s1Len = Array.from(s1).length;
  const t1Len = Array.from('Para 1: ATK +10%.').length;
  assert.equal(routeOk.calls.length, 1);
  docAlign.resetRun();
  const recorded = docAlign.recordAlignment(
    { start: scalarOffset(0), end: scalarOffset(s1Len), text: s1 },
    { start: scalarOffset(0), end: scalarOffset(t1Len), text: 'Para 1: ATK +10%.' },
  );
  assert.equal(recorded, true);
  const { documentOf } = await import('../lib/draft-ownership.ts');
  const before = documentOf(docAlign.getSnapshot().draft);
  assert.equal(routeOk.calls.length, 1, 'the request was in flight when the alignment was added');
  resolveOk();
  await runPromiseC;
  await flushMicrotasks();
  assert.equal(docAlign.getSnapshot().draft.target, originalTarget, 'late staged success must not overwrite draft after user added alignment');
  assert.equal(documentOf(docAlign.getSnapshot().draft), before, 'user-added alignment must be preserved');
  assert.equal(docAlign.getSnapshot().tmReceipt, null);
});

test('Item #2 (PRRT_kwDOVe07hM68zizN): 1899-scalar split para + 2 merged TM-reused short paras (3 alignments vs 3 semantic pairs) keeps Layer 1 findings visible and layerTwoRows scoped', async () => {
  const longSource = `长首段：${'文'.repeat(1895)}`; // 1899 scalars -> hard-split into 2 semantic pairs by segmentation-v1
  const longTarget = `Long first para: ${'a'.repeat(1882)}`; // 1899 scalars
  const s2 = '中段：暴击率提高 20%。';
  const s3 = '末段：共鸣效率提高 30%。';
  const t2Wrong = 'Para 2: CRIT Rate +99%.'; // triggers number_missing on alignment 1
  const t3Ok = 'Para 3: Energy Regen +30%.';

  let entries = [];
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s2,
    targetText: t2Wrong,
    direction: 'en',
    prevSource: longSource,
    nextSource: s3,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;
  entries = confirmTranslationMemoryEntry(entries, {
    sourceText: s3,
    targetText: t3Ok,
    direction: 'en',
    prevSource: s2,
    nextSource: null,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;

  const s0Len = Array.from(longSource).length;
  const s1Start = s0Len + 2;
  const s1End = s1Start + Array.from(s2).length;
  const s2Start = s1End + 2;
  const s2End = s2Start + Array.from(s3).length;
  const t0Len = Array.from(longTarget).length;

  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return {
        response: new Response(null, { status: 200 }),
        value: okStructureResponse(body, {
          'tm-1': [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '20' }, target_span: null }],
        }),
      };
    },
  });

  doc.edit({
    source: `${longSource}\n\n${s2}\n\n${s3}`,
    target: longTarget,
    direction: 'en',
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(s0Len), text: longSource }, target: { start: scalarOffset(0), end: scalarOffset(t0Len), text: longTarget } },
      { source: { start: scalarOffset(s1Start), end: scalarOffset(s1End), text: s2 }, target: null },
      { source: { start: scalarOffset(s2Start), end: scalarOffset(s2End), text: s3 }, target: null },
    ],
  });

  await doc.startTranslateRun();
  const snap = doc.getSnapshot();
  assert.equal(snap.tmReceipt?.reused, 2);
  assert.equal(snap.tmReceipt?.demotedByStructureCheck, 1);

  // Explicit alignments (3) equal semantic pair count (3) because para 0 hard-split into 2 while para 1+2 merged into 1,
  // yet boundaries differ -> structureViews MUST pick explicit alignment units so para 1's number_missing stays visible!
  const l1Views = structureViews(snap.draft, snap.structure);
  assert.equal(l1Views.length, 3);
  assert.deepEqual(structureSummary(l1Views), { checked: 2, withFindings: 1, findings: 1, omitted: 0, unchecked: 1 });
  assert.equal(l1Views[1].result?.findings[0].rule_id, 'number_missing');
  assert.equal(l1Views[1].result?.findings[0].source_span?.text, '20');

  // Also verify layerTwoRows does NOT index l1Views[1] for semantic pair 1 (which is the 2nd half of para 0, [950..1899))!
  const l1WithEmptyAt1 = l1Views.map((v, idx) => (idx === 1 ? {
    ...v,
    result: {
      findings: [{ rule_id: 'empty_target', source_span: null, target_span: null }],
      omitted: 0,
      layout: { source_paragraphs: 1, target_paragraphs: 0, source_lines: 1, target_lines: 0 },
    },
  } : v));
  const semanticPairViews = [
    {
      pair: {
        index: 0,
        status: 'ready',
        hard_cut: true,
        source: { start: scalarOffset(0), end: scalarOffset(950), core_start: scalarOffset(0), core_end: scalarOffset(950) },
        target: { start: scalarOffset(0), end: scalarOffset(950), core_start: scalarOffset(0), core_end: scalarOffset(950) },
      },
    },
    {
      pair: {
        index: 1,
        status: 'ready',
        hard_cut: true,
        source: { start: scalarOffset(950), end: scalarOffset(s0Len), core_start: scalarOffset(950), core_end: scalarOffset(s0Len) },
        target: { start: scalarOffset(950), end: scalarOffset(t0Len), core_start: scalarOffset(950), core_end: scalarOffset(t0Len) },
      },
    },
    {
      pair: {
        index: 2,
        status: 'ready',
        hard_cut: false,
        source: { start: scalarOffset(s1Start), end: scalarOffset(s2End), core_start: scalarOffset(s1Start), core_end: scalarOffset(s2End) },
        target: { start: scalarOffset(t0Len + 2), end: scalarOffset(Array.from(snap.draft.target).length), core_start: scalarOffset(t0Len + 2), core_end: scalarOffset(Array.from(snap.draft.target).length) },
      },
    },
  ];
  const semanticState = {
    results: [{
      id: 'res-p0-second-half',
      imported: false,
      region: { source: { start: scalarOffset(950), end: scalarOffset(s0Len) }, target: { start: scalarOffset(950), end: scalarOffset(t0Len) } },
    }],
    placed: [{
      id: 'pl-omission-p0-half2',
      resultId: 'res-p0-second-half',
      stale: false,
      issue: { category: 'omission', confidence: 'high' },
      live: { source_span: { start: scalarOffset(960), end: scalarOffset(965), text: '文文文文文' }, target_span: null },
    }],
    decisions: [],
    outcomes: [],
    long: { records: [], history: [], progress: { current: null, completed: [] } },
  };
  const l2Rows = layerTwoRows(semanticState, semanticPairViews, l1WithEmptyAt1);
  assert.equal(l2Rows.length, 1);
  assert.equal(l2Rows[0].covered, false, 'equal counts with mismatched boundaries must not index l1Views[1] for semantic pair 1');
});

test('Item #3a & #3b: whitespace-padded TM target matches Layer 1 core key, and empty_target on para 1 does not hide para 3 omission', async () => {
  // #3a: TM target with leading/trailing spaces must hash by core so structureViews finds the stored finding.
  const s1 = '首段：攻击力提高 10%。';
  const s2 = '中段：暴击率提高 20%。';
  let paddedEntries = [];
  paddedEntries = confirmTranslationMemoryEntry(paddedEntries, {
    sourceText: s1,
    targetText: '  Para 1: ATK +99%.  ',
    direction: 'en',
    prevSource: null,
    nextSource: s2,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;
  paddedEntries = confirmTranslationMemoryEntry(paddedEntries, {
    sourceText: s2,
    targetText: 'Para 2: CRIT Rate +20%.',
    direction: 'en',
    prevSource: s1,
    nextSource: null,
    termsDbRevision: REV,
    gameVersion: GAME,
  }).entries;

  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => paddedEntries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return {
        response: new Response(null, { status: 200 }),
        value: okStructureResponse(body, {
          'tm-0': [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '10' }, target_span: null }],
        }),
      };
    },
  });
  doc.editText('source', `${s1}\n\n${s2}`);
  await doc.startTranslateRun();

  const snap = doc.getSnapshot();
  const views = structureViews(snap.draft, snap.structure);
  assert.equal(views.length, 2);
  assert.equal(views[0].result?.findings.length, 1, 'whitespace-padded TM target must still resolve its Layer 1 finding');
  assert.equal(views[0].result?.findings[0].rule_id, 'number_missing');
  assert.equal(views[1].result?.findings.length, 0);

  // #3b (PRRT_kwDOVe07hM68zFpd): empty_target on aligned para 1 MUST NOT cover an independent omission in para 3!
  const p1 = '甲段原文。';
  const p2 = '乙段原文。';
  const p3 = '丙段原文。';
  const src3 = `${p1}\n\n${p2}\n\n${p3}`;
  const tgt23 = 'Para 2.\n\nPara 3.';
  const p1End = Array.from(p1).length;
  const p2Start = p1End + 2;
  const p2End = p2Start + Array.from(p2).length;
  const p3Start = p2End + 2;
  const p3End = p3Start + Array.from(p3).length;

  const layer1 = [
    {
      index: 0,
      checkable: true,
      sourceStart: scalarOffset(0),
      sourceEnd: scalarOffset(p1End),
      targetStart: scalarOffset(0),
      targetEnd: scalarOffset(0),
      result: {
        findings: [{ rule_id: 'empty_target', source_span: null, target_span: null }],
        omitted: 0,
        layout: { source_paragraphs: 1, target_paragraphs: 0, source_lines: 1, target_lines: 0 },
      },
    },
    {
      index: 1,
      checkable: true,
      sourceStart: scalarOffset(p2Start),
      sourceEnd: scalarOffset(p2End),
      targetStart: scalarOffset(0),
      targetEnd: scalarOffset(7),
      result: { findings: [], omitted: 0, layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 } },
    },
    {
      index: 2,
      checkable: true,
      sourceStart: scalarOffset(p3Start),
      sourceEnd: scalarOffset(p3End),
      targetStart: scalarOffset(9),
      targetEnd: scalarOffset(16),
      result: { findings: [], omitted: 0, layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 } },
    },
  ];
  const pairViews = [
    {
      pair: {
        index: 0,
        status: 'untranslated',
        hard_cut: false,
        source: { start: scalarOffset(0), end: scalarOffset(p1End), core_start: scalarOffset(0), core_end: scalarOffset(p1End) },
        target: { start: scalarOffset(0), end: scalarOffset(0), core_start: scalarOffset(0), core_end: scalarOffset(0) },
      },
    },
    {
      pair: {
        index: 1,
        status: 'ready',
        hard_cut: false,
        source: { start: scalarOffset(p2Start), end: scalarOffset(p3End), core_start: scalarOffset(p2Start), core_end: scalarOffset(p3End) },
        target: { start: scalarOffset(0), end: scalarOffset(tgt23.length), core_start: scalarOffset(0), core_end: scalarOffset(tgt23.length) },
      },
    },
  ];
  const semantic = {
    results: [{
      id: 'res-1',
      imported: false,
      region: { source: { start: scalarOffset(p2Start), end: scalarOffset(p3End) }, target: { start: scalarOffset(0), end: scalarOffset(tgt23.length) } },
    }],
    placed: [{
      id: 'pl-omission-p3',
      resultId: 'res-1',
      stale: false,
      issue: { category: 'omission', confidence: 'high' },
      live: { source_span: { start: scalarOffset(p3Start), end: scalarOffset(p3End), text: p3 }, target_span: null },
    }],
    decisions: [],
    outcomes: [],
    long: { records: [], history: [], progress: { current: null, completed: [] } },
  };
  const rows = layerTwoRows(semantic, pairViews, layer1);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].covered, false, 'empty_target on paragraph 1 must not hide an independent omission in paragraph 3');
  assert.equal(src3.slice(p3Start, p3End), p3);
});

test('Item #4: controller refreshes recovered capabilities from fetchCapabilities before Layer 1 check', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  let capAttempt = 0;
  let structCalls = 0;
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    fetchCapabilities: async () => {
      capAttempt += 1;
      return capAttempt === 1 ? [] : [CAPABILITY_STRUCTURE_CHECK];
    },
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      structCalls += 1;
      return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
    },
  });

  // Initial load simulates transient 503 -> []
  await doc.loadCapabilities();
  assert.deepEqual(doc.getSnapshot().capabilities, []);

  // Service recovers; TM reuse re-syncs capabilities and executes Layer 1 check instead of reporting unavailable!
  doc.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await doc.startTranslateRun();
  assert.equal(structCalls, 1);
  assert.equal(doc.getSnapshot().tmReceipt?.structureCheckStatus, 'passed');
  assert.deepEqual(doc.getSnapshot().capabilities, [CAPABILITY_STRUCTURE_CHECK]);
});

test('Item #5: dictionary-only responses do not increment modelCalls, a grouped answer can require several calls, and translatePair clears tmReceipt', async () => {
  const { s1, s2, entries } = buildEntries();
  const s3Edited = '末段：纯词典命中。';

  // #5a: kind !== 'llm' (exact/fuzzy/noop) must NOT count as modelCalls
  const routeDict = documentRoute(() => 'Exact dictionary hit.', { kind: 'exact' });
  const docDict = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    post: async (path, body) => {
      if (path === '/api/structure-checks') {
        return { response: new Response(null, { status: 200 }), value: okStructureResponse(body) };
      }
      throw new Error(`Unexpected path: ${path}`);
    },
    streamPost: routeDict.streamPost,
  });
  docDict.editText('source', `${s1}\n\n${s2}\n\n${s3Edited}`);
  await docDict.startTranslateRun();
  await flushMicrotasks();
  assert.equal(docDict.getSnapshot().tmReceipt?.reused, 1);
  assert.equal(docDict.getSnapshot().tmReceipt?.retranslated, 2);
  assert.ok(isTranslated(docDict.getSnapshot().draft));
  assert.equal(docDict.getSnapshot().tmReceipt?.modelCalls, 0, 'dictionary exact/fuzzy/noop replies must not increment modelCalls');

  // #5c: single-pair translatePair clears stale tmReceipt on start
  const beforePair = routeDict.calls.length;
  await docDict.translatePair(0);
  assert.equal(routeDict.calls.length, beforePair + 1);
  assert.equal(docDict.getSnapshot().tmReceipt, null);

  // One answer for three paragraphs, after two upstream calls. Only Core knows the count.
  const routeZero = documentRoute(() => 'T1.\n\nT2.\n\nT3.', { modelCalls: 2 });
  const docZeroReuse = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: async () => BASIS,
    streamPost: routeZero.streamPost,
  });
  docZeroReuse.editText('source', '全新第一段。\n\n全新第二段。\n\n全新第三段。');
  await docZeroReuse.startTranslateRun();
  await flushMicrotasks();
  assert.equal(routeZero.calls.length, 1);
  const zSnap = docZeroReuse.getSnapshot();
  assert.equal(zSnap.tmReceipt?.reused, 0);
  assert.equal(zSnap.tmReceipt?.retranslated, 1);
  assert.ok(isTranslated(zSnap.draft));
  assert.equal(zSnap.tmReceipt?.modelCalls, 2);
});

test('PRRT_kwDOVe07hM68z371: oversized (3001-scalar & 2100-scalar) explicit alignment + 2 short TM-reused paragraphs preserve bounded splits AND per-alignment short checks', async () => {
  const s2 = '中段：暴击率提高 20%。';
  const s3 = '末段：共鸣效率提高 30%。';
  const t2Wrong = 'Para 2: CRIT Rate +99%.'; // missing 20
  const t3Ok = 'Para 3: Energy Regen +30%.';

  // Case A: 3,001-scalar 2-sentence aligned paragraph (1,500 + 1,501) + 2 short aligned paragraphs.
  // Full-doc segmentation would merge sentence 2 (1,501) with s2 + s3 into a single pair; per-alignment projection
  // must split the 3,001-scalar paragraph into two checkable sub-units (<= 2,000 each) AND keep s2/s3 separate!
  const sent1Src = `首句777：${'文'.repeat(1493)}。`; // 1500 scalars
  const sent2Src = `次句888：${'字'.repeat(1494)}。`; // 1501 scalars
  const long3001Src = `${sent1Src}${sent2Src}`; // 3001 scalars
  assert.equal(Array.from(long3001Src).length, 3001);
  const sent1Tgt = `First 777: ${'a'.repeat(1488)}.`; // 1500 scalars
  const sent2Tgt = `Second err: ${'b'.repeat(1488)}.`; // 1501 scalars (missing 888)
  const long3001Tgt = `${sent1Tgt}${sent2Tgt}`; // 3001 scalars
  assert.equal(Array.from(long3001Tgt).length, 3001);

  const s0End3 = 3001;
  const s1Start3 = s0End3 + 2;
  const s1End3 = s1Start3 + Array.from(s2).length;
  const s2Start3 = s1End3 + 2;
  const s2End3 = s2Start3 + Array.from(s3).length;
  const t0End3 = 3001;
  const t1Start3 = t0End3 + 2;
  const t1End3 = t1Start3 + Array.from(t2Wrong).length;
  const t2Start3 = t1End3 + 2;
  const t2End3 = t2Start3 + Array.from(t3Ok).length;

  const doc3001 = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return {
        response: new Response(null, { status: 200 }),
        value: okStructureResponse(body, {
          s1: [{ rule_id: 'number_missing', source_span: { start: 2, end: 5, text: '888' }, target_span: null }],
          s2: [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '20' }, target_span: null }],
        }),
      };
    },
  });
  doc3001.edit({
    source: `${long3001Src}\n\n${s2}\n\n${s3}`,
    target: `${long3001Tgt}\n\n${t2Wrong}\n\n${t3Ok}`,
    direction: 'en',
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(s0End3), text: long3001Src }, target: { start: scalarOffset(0), end: scalarOffset(t0End3), text: long3001Tgt } },
      { source: { start: scalarOffset(s1Start3), end: scalarOffset(s1End3), text: s2 }, target: { start: scalarOffset(t1Start3), end: scalarOffset(t1End3), text: t2Wrong } },
      { source: { start: scalarOffset(s2Start3), end: scalarOffset(s2End3), text: s3 }, target: { start: scalarOffset(t2Start3), end: scalarOffset(t2End3), text: t3Ok } },
    ],
  });

  const plan3001 = structurePlan(doc3001.getSnapshot().draft);
  assert.equal(plan3001.skipped.length, 0, '3001-scalar aligned paragraph must be split into checkable sub-units, not skipped');
  assert.equal(plan3001.items.length, 4, 'must emit 2 split sub-units for long para + 2 independent short paragraphs');
  for (const item of plan3001.items) {
    assert.ok(Array.from(item.source).length <= 2000 && Array.from(item.target).length <= 2000);
  }
  assert.equal(plan3001.items[2].source, s2);
  assert.equal(plan3001.items[3].source, s3);

  await doc3001.runStructureChecks();
  const snap3001 = doc3001.getSnapshot();
  const views3001 = structureViews(snap3001.draft, snap3001.structure);
  assert.equal(views3001.length, 4);
  assert.deepEqual(structureSummary(views3001), { checked: 4, withFindings: 2, findings: 2, omitted: 0, unchecked: 0 });
  assert.equal(views3001[1].result?.findings[0].rule_id, 'number_missing');
  assert.equal(views3001[1].result?.findings[0].source_span?.text, '888');
  assert.equal(views3001[1].result?.findings[0].source_span?.start, 1502);
  assert.equal(views3001[2].result?.findings[0].rule_id, 'number_missing');
  assert.equal(views3001[2].result?.findings[0].source_span?.text, '20');
  assert.equal(views3001[2].result?.findings[0].source_span?.start, s1Start3 + 9);

  // Verify layerTwoRows does not leak findings across sentence 2, s2, and s3 when full-doc segmentation merges them.
  const l1EmptyAtS2 = views3001.map((v, idx) => (idx === 2 ? {
    ...v,
    result: {
      findings: [{ rule_id: 'empty_target', source_span: null, target_span: null }],
      omitted: 0,
      layout: { source_paragraphs: 1, target_paragraphs: 0, source_lines: 1, target_lines: 0 },
    },
  } : v));
  const mergedSemanticViews = [
    {
      pair: {
        index: 0,
        status: 'ready',
        hard_cut: false,
        source: { start: scalarOffset(0), end: scalarOffset(1500), core_start: scalarOffset(0), core_end: scalarOffset(1500) },
        target: { start: scalarOffset(0), end: scalarOffset(1500), core_start: scalarOffset(0), core_end: scalarOffset(1500) },
      },
    },
    {
      pair: {
        index: 1,
        status: 'ready',
        hard_cut: false,
        source: { start: scalarOffset(1500), end: scalarOffset(s2End3), core_start: scalarOffset(1500), core_end: scalarOffset(s2End3) },
        target: { start: scalarOffset(1500), end: scalarOffset(t2End3), core_start: scalarOffset(1500), core_end: scalarOffset(t2End3) },
      },
    },
  ];
  const l2Semantic = {
    results: [{
      id: 'res-merged',
      imported: false,
      region: { source: { start: scalarOffset(1500), end: scalarOffset(s2End3) }, target: { start: scalarOffset(1500), end: scalarOffset(t2End3) } },
    }],
    placed: [
      {
        id: 'pl-sent2-num',
        resultId: 'res-merged',
        stale: false,
        issue: { category: 'omission', confidence: 'high' },
        live: { source_span: { start: scalarOffset(1502), end: scalarOffset(1505), text: '888' }, target_span: null },
      },
      {
        id: 'pl-sent2-other',
        resultId: 'res-merged',
        stale: false,
        issue: { category: 'omission', confidence: 'high' },
        live: { source_span: { start: scalarOffset(1510), end: scalarOffset(1515), text: '字字字字字' }, target_span: null },
      },
      {
        id: 'pl-s3',
        resultId: 'res-merged',
        stale: false,
        issue: { category: 'omission', confidence: 'high' },
        live: { source_span: { start: scalarOffset(s2Start3), end: scalarOffset(s2End3), text: s3 }, target_span: null },
      },
    ],
    decisions: [],
    outcomes: [],
    long: { records: [], history: [], progress: { current: null, completed: [] } },
  };
  const l2Rows3001 = layerTwoRows(l2Semantic, mergedSemanticViews, l1EmptyAtS2);
  assert.equal(l2Rows3001.length, 3);
  assert.equal(l2Rows3001[0].covered, true, 'sentence 2 own number_missing covers matching omission at 888');
  assert.equal(l2Rows3001[1].covered, false, 'empty_target on s2 must not cover unrelated omission in sentence 2 of long paragraph');
  assert.equal(l2Rows3001[2].covered, false, 'empty_target on s2 must not cover omission in s3');

  // Case B: 2,100-scalar single-sentence aligned paragraph (fallback hard-cut) + 2 short aligned paragraphs.
  const long2100Src = `首段555，${'文，'.repeat(1047)}`; // 6 + 2094 = 2100 scalars (comma natural cut points, 1 sentence)
  const long2100Tgt = `First err, ${'a, '.repeat(696)}a`; // 11 + 2088 + 1 = 2100 scalars (missing 555)
  assert.equal(Array.from(long2100Src).length, 2100);
  assert.equal(Array.from(long2100Tgt).length, 2100);

  const s1Start2 = 2102;
  const s1End2 = s1Start2 + Array.from(s2).length;
  const s2Start2 = s1End2 + 2;
  const s2End2 = s2Start2 + Array.from(s3).length;
  const t1Start2 = 2102;
  const t1End2 = t1Start2 + Array.from(t2Wrong).length;
  const t2Start2 = t1End2 + 2;
  const t2End2 = t2Start2 + Array.from(t3Ok).length;

  const doc2100 = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: CAPS,
    post: async (path, body) => {
      assert.equal(path, '/api/structure-checks');
      return {
        response: new Response(null, { status: 200 }),
        value: okStructureResponse(body, {
          s0: [{ rule_id: 'number_missing', source_span: { start: 2, end: 5, text: '555' }, target_span: null }],
          s2: [{ rule_id: 'number_missing', source_span: { start: 9, end: 11, text: '20' }, target_span: null }],
        }),
      };
    },
  });
  doc2100.edit({
    source: `${long2100Src}\n\n${s2}\n\n${s3}`,
    target: `${long2100Tgt}\n\n${t2Wrong}\n\n${t3Ok}`,
    direction: 'en',
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(2100), text: long2100Src }, target: { start: scalarOffset(0), end: scalarOffset(2100), text: long2100Tgt } },
      { source: { start: scalarOffset(s1Start2), end: scalarOffset(s1End2), text: s2 }, target: { start: scalarOffset(t1Start2), end: scalarOffset(t1End2), text: t2Wrong } },
      { source: { start: scalarOffset(s2Start2), end: scalarOffset(s2End2), text: s3 }, target: { start: scalarOffset(t2Start2), end: scalarOffset(t2End2), text: t3Ok } },
    ],
  });

  const plan2100 = structurePlan(doc2100.getSnapshot().draft);
  assert.equal(plan2100.skipped.length, 0, '2100-scalar aligned paragraph must be split into checkable sub-units, not skipped');
  assert.equal(plan2100.items.length, 4);
  for (const item of plan2100.items) {
    assert.ok(Array.from(item.source).length <= 2000 && Array.from(item.target).length <= 2000);
  }
  assert.equal(plan2100.items[2].source, s2);
  assert.equal(plan2100.items[3].source, s3);

  await doc2100.runStructureChecks();
  const afterFull = doc2100.getSnapshot();
  const viewsFull = structureViews(afterFull.draft, afterFull.structure);
  assert.equal(viewsFull.length, 4);
  assert.deepEqual(structureSummary(viewsFull), { checked: 4, withFindings: 2, findings: 2, omitted: 0, unchecked: 0 });
  assert.equal(viewsFull[0].result?.findings[0].rule_id, 'number_missing');
  assert.equal(viewsFull[0].result?.findings[0].source_span?.text, '555');
  assert.equal(viewsFull[2].result?.findings[0].rule_id, 'number_missing');
  assert.equal(viewsFull[2].result?.findings[0].source_span?.text, '20');
});

test('auto TM batch reuse force-refreshes cached dictionary identity within 10m TTL and refuses stale entries when backend dictionary changes', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  let clock = 1_700_000_000_000;
  const revV1 = REV;
  const revV2 = 'e'.repeat(64);
  let activeDict = {
    revision: revV1,
    schema_version: '2',
    source_commit: 'commit-v1',
    game_version: '3.7.0',
    term_count: 1200,
    request_id: 'dict-v1',
  };
  let dictFetches = 0;

  const runtime = new RuntimeStore({
    pool: false,
    now: () => clock,
    fetch: async (path) => {
      if (path === '/api/capabilities') {
        return new Response(JSON.stringify({
          capabilities: [CAPABILITY_DICTIONARY_IDENTITY, ...CAPS],
          request_id: 'cap-1',
        }), { status: 200 });
      }
      if (path === '/api/dictionary' || path === '/api/dictionary?refresh=1') {
        dictFetches += 1;
        return new Response(JSON.stringify(activeDict), { status: 200 });
      }
      throw new Error(`Unexpected runtime fetch: ${path}`);
    },
  });

  // Pre-warm RuntimeStore (e.g. user opened TM panel earlier, caching revV1 for 10 minutes).
  await runtime.loadDictionary();
  assert.equal(dictFetches, 1);

  // Within 10-minute TTL (2 minutes later), backend /v1/dictionary changes to revV2 / 3.8.0.
  clock += 2 * 60 * 1000;
  activeDict = {
    revision: revV2,
    schema_version: '2',
    source_commit: 'commit-v2',
    game_version: '3.8.0',
    term_count: 1250,
    request_id: 'dict-v2',
  };

  const calls = [];
  const route = documentRoute(text => `Fresh(${text})`);
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DICTIONARY_IDENTITY, ...CAPS],
    getTmEntries: () => entries,
    resolveTmAutoReuseBasis: (liveLatest) => resolveTmAutoReuseBasisFromRuntime(runtime, liveLatest, { now: clock }),
    post: async (path, body) => {
      calls.push({ path, body });
      throw new Error(`Unexpected POST to ${path}`);
    },
    streamPost: route.streamPost,
  });

  doc.editText('source', `${s1}\n\n${s2}\n\n${s3}`);
  await doc.translateInReview();
  await flushMicrotasks();

  const snap = doc.getSnapshot();
  assert.equal(dictFetches, 2, 'batch auto-reuse must force-refresh /api/dictionary even within 10m TTL');
  assert.equal(snap.tmReceipt?.reused, 0, 'entries from old dictionary revision must never be auto-reused');
  assert.equal(snap.tmReceipt?.staleOrUnknown, 3);
  assert.equal(snap.tmReceipt?.termsDbRevision, revV2);
  assert.equal(snap.tmReceipt?.gameVersion, '3.8.0');
  assert.equal(route.calls.length, 1);
  assert.equal(calls.filter(c => c.path === '/api/structure-checks').length, 0);
  assert.equal(snap.draft.target, `Fresh(${s1}\n\n${s2}\n\n${s3})`);
});

test('replacing a translation through translation memory is one undo step, whatever the memory gives back', async () => {
  const { s1, s2, s3, entries } = buildEntries();
  const cases = [
    [[s1, s2, s3], 3],
    [[s1, s2, '第三段已修改：暴击伤害提升 40%。'], 1],
    [['全新的第一段。', '全新的第二段。'], 0],
  ];
  for (const [paragraphs, reused] of cases) {
    const doc = createWorkbenchController({
      initialMode: 'manuscript',
      initialCapabilities: CAPS,
      getTmEntries: () => entries,
      resolveTmAutoReuseBasis: async () => BASIS,
      post: async (path, body) => ({ response: new Response(null, { status: 200 }), value: okStructureResponse(body) }),
      streamPost: documentRoute(() => 'Model.').streamPost,
    });
    const revised = 'Revised one.\n\nRevised two.\n\nRevised three.';
    doc.editText('source', paragraphs.join('\n\n'));
    doc.editText('target', revised);

    // Undo while the memory is still being read cancels the retranslation, not the edit before it.
    const cancelled = doc.replaceTranslationByRun();
    assert.equal(doc.getSnapshot().tmPreparing, true);
    doc.undo();
    await cancelled;
    assert.deepEqual([doc.getSnapshot().draft.target, doc.getSnapshot().tmPreparing, doc.getSnapshot().run.kind], [revised, false, null]);

    await doc.replaceTranslationByRun();
    await flushMicrotasks();
    assert.notEqual(doc.getSnapshot().draft.target, revised);
    // The receipt says what the memory gave back, also when that is nothing.
    assert.equal(doc.getSnapshot().tmReceipt?.reused, reused);
    doc.undo();
    assert.equal(doc.getSnapshot().draft.target, revised);
    doc.dispose();
  }
});

test('matching a protected line or a memory entry does not reauthor another occurrence', async () => {
  const { documentBody } = await import('../lib/workbench-tm-translate.ts');
  const { Document } = await import('../lib/ownership.ts');
  const { setDocument, planOf } = await import('../lib/draft-ownership.ts');
  const draft = { source: '甲\n乙\n丙\n丁', target: '同\n同\n另', direction: 'en', alignments: null };
  const doc = Document.seed(draft.source, draft.target, [0, 2, 4].map(start => ({
    start, end: start + 1, left: start, right: start + 1, human: start === 0, drafted: start > 0,
  })));
  setDocument(draft, doc.change({ op: 'approve', ids: [doc.query({ op: 'memory' })[0].id], direction: 'zh-en' }));
  let reads = 0;
  const body = documentBody({
    getState: () => ({ usePrecedents: true, entityProfiles: [], semantic: { long: { progress: { completed: [] }, records: [] } } }),
    currentTmEntries: () => { reads++; return [{ direction: 'en', source_text: '丙', target_text: '另' }]; },
    precedentItems: () => [],
  }, { draft, scope: [{ start: 6, end: 7 }], done: planOf(draft).done, drafts: true });
  assert.deepEqual(body.done.map(row => row.origin), ['human', 'machine', 'machine']);
  assert.equal(reads, 0);
});

test('cancelled TM replacement releases its preview without touching the live session', async t => {
  const { Document } = await import('../lib/ownership.ts');
  const { documentOf } = await import('../lib/draft-ownership.ts');
  const { s1, s2, s3, entries } = buildEntries();
  let proceed;
  const pending = new Promise(resolve => { proceed = resolve; });
  const doc = createWorkbenchController({
    initialMode: 'manuscript', initialCapabilities: [],
    getTmEntries: () => entries, resolveTmAutoReuseBasis: async () => BASIS,
    fetchCapabilities: () => pending,
  });
  doc.editText('source', [s1, s2, s3].join('\n\n'));
  doc.editText('target', 'Keep this');
  const live = documentOf(doc.getSnapshot().draft).session;
  const open = Document.open;
  let preview;
  t.mock.method(Document, 'open', (...args) => {
    const doc = open(...args);
    preview = doc.session;
    return doc;
  });
  const replacing = doc.replaceTranslationByRun();
  await new Promise(setImmediate);
  assert.ok(preview && preview !== live);
  doc.undo();
  proceed([]);
  await replacing;
  assert.throws(() => preview.unitStats(), /freed/);
  assert.equal(documentOf(doc.getSnapshot().draft).session, live);
  assert.equal(live.request({ op: 'text', side: 'target' }), 'Keep this');
  doc.dispose();
  assert.throws(() => live.unitStats(), /freed/);
});

test('a replacement with no writable scope frees the preview before returning', async t => {
  const { Document } = await import('../lib/ownership.ts');
  const { documentOf } = await import('../lib/draft-ownership.ts');
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.editText('source', '原文');
  doc.editText('target', 'Keep this');
  const live = documentOf(doc.getSnapshot().draft).session;
  const open = Document.open;
  let preview;
  t.mock.method(Document, 'open', (...args) => {
    const copy = open(...args);
    preview = copy.session;
    t.mock.method(preview, 'plan', () => ({ pending: [], omitted: [[0, 2]], unresolved: [] }));
    return copy;
  });
  await doc.replaceTranslationByRun();
  assert.throws(() => preview.unitStats(), /freed/);
  assert.equal(live.request({ op: 'text', side: 'target' }), 'Keep this');
  doc.dispose();
});
