import assert from 'node:assert/strict';
import test from 'node:test';

import { scanConsistencyLqa } from '../lib/consistency-lqa.ts';
import { documentOf } from '../lib/draft-ownership.ts';
import { segmentInputs } from '../lib/long-review.ts';
import { target_lines } from '../lib/ownership.ts';
import { freshSemantic } from '../lib/semantic-state.js';
import { structureViews } from '../lib/structure-layer.ts';
import {
  MAX_TM_BYTES,
  MAX_TM_ENTRIES,
  TM_FORMAT,
  TM_ORIGIN_HUMAN,
  TM_SCHEMA_VERSION,
  confirmTranslationMemoryEntry,
  parseTranslationMemoryText,
  serializeTranslationMemory,
  tmNow,
} from '../lib/translation-memory.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { scalarOffset, segmentIndex } from '../lib/workbench-model.ts';
import { confirmTranslation } from '../lib/workbench-protection.ts';
import {
  applyAutoPropagateToDraft,
  batchConfirmSegmentsToTm,
  buildSegmentStatusRows,
  captureSegmentRowSnapshotStamp,
  countSegmentStatuses,
  filterSegmentRows,
  isSegmentRowSnapshotCurrent,
  selectBatchConfirmEligible,
} from '../lib/workbench-segment-filter.ts';
import { directionOf } from '../lib/direction.js';
import { documentRoute } from './helpers/document-fake.mjs';

const STAMP = new Date('2026-12-14T00:00:00Z');

function makeDraft(source, target, direction = 'en', alignments = null) {
  return { source, target, direction, alignments };
}

/** The lines of the translation that read as a machine wrote them. */
function machineLines(doc) {
  const { draft } = doc.getSnapshot();
  return target_lines(documentOf(draft)).filter(line => line.by === 'machine').map(line => draft.target.slice(line.start, line.end));
}

function makeTmEntry(sourceText, targetText, overrides = {}) {
  const res = confirmTranslationMemoryEntry([], {
    sourceText,
    targetText,
    direction: overrides.direction ?? 'en',
    origin: TM_ORIGIN_HUMAN,
    prevSource: overrides.prevSource ?? null,
    nextSource: overrides.nextSource ?? null,
    termsDbRevision: overrides.termsDbRevision ?? null,
    gameVersion: overrides.gameVersion ?? null,
  }, STAMP);
  assert.equal(res.status, 'added');
  return res.entry;
}

function loadDraft(doc, draft) {
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: freshSemantic(draft), importedBody: null });
}

function makeAlignedDraft(sourceParas, targetParas, direction = 'en') {
  let sCursor = 0;
  let tCursor = 0;
  const alignments = sourceParas.map((text, idx) => {
    const sStart = sCursor;
    const sEnd = sStart + Array.from(text).length;
    sCursor = sEnd + 2;
    const tText = targetParas[idx];
    if (tText === null || tText === undefined) {
      return { source: { start: scalarOffset(sStart), end: scalarOffset(sEnd), text }, target: null };
    }
    const tStart = tCursor;
    const tEnd = tStart + Array.from(tText).length;
    tCursor = tEnd + 2;
    return {
      source: { start: scalarOffset(sStart), end: scalarOffset(sEnd), text },
      target: { start: scalarOffset(tStart), end: scalarOffset(tEnd), text: tText },
    };
  });
  return makeDraft(sourceParas.join('\n\n'), targetParas.filter(t => t != null).join('\n\n'), direction, alignments);
}

function makeMockReport(draft, findings) {
  return {
    source: draft.source,
    target: draft.target,
    direction: draft.direction,
    alignments: draft.alignments,
    trusted: true,
    resolutions: null,
    report: {
      request_id: 'req-mock',
      source_revision: 'a'.repeat(64),
      target_revision: 'b'.repeat(64),
      rule_version: 'review-v2',
      dictionary: { schema_version: '2', source_commit: 'abc', term_count: 10, revision: 'c'.repeat(64) },
      coverage: { evaluated: findings.length, not_evaluated: 0, rules: ['review.term_pair'] },
      findings: findings.map(f => ({
        id: `${f.start}:${f.end}:${f.text}`,
        rule_id: 'review.term_pair',
        verdict: f.verdict,
        ...(f.reason ? { reason: f.reason } : {}),
        source_span: { start: scalarOffset(f.start), end: scalarOffset(f.end), text: f.text },
        target_span: null,
        candidates: [],
        candidates_truncated: false,
      })),
      truncated: false,
    },
  };
}

function makeMockLayer1(draft, findingIdx, findingText, offsetInSeg = 0, paragraphCount = 1) {
  const baseViews = structureViews(draft, { phase: 'done', results: {}, skipped: 0, checks: ['numbers'], error: null });
  return baseViews.map((v, idx) => (idx === findingIdx ? {
    ...v,
    result: {
      findings: [{
        rule_id: 'number_missing',
        source_span: {
          start: scalarOffset(v.sourceStart + offsetInSeg),
          end: scalarOffset(v.sourceStart + offsetInSeg + Array.from(findingText).length),
          text: findingText,
        },
        target_span: null,
      }],
      omitted: 0,
      layout: { source_paragraphs: paragraphCount, target_paragraphs: paragraphCount, source_lines: paragraphCount, target_lines: paragraphCount },
    },
  } : v));
}

function makeMachineDoc(replyTarget) {
  const targetRef = typeof replyTarget === 'function' ? replyTarget : () => replyTarget;
  return createWorkbenchController({
    disableLocalStructureWorker: true,
    // `replyTarget` is what the model writes for one unit, a string or a function of the unit's text.
    streamPost: documentRoute(text => targetRef(text)).streamPost,
  });
}

test('classifies all 5 segment statuses, computes exact counts, and combines status + case-insensitive search', async () => {
  const sParas = ['领取奖励', '获得 3 个声骸', '今汐与椿出发', '秧秧：准备战斗。', '秧秧：立刻前往。', '活动时间说明'];
  const tParas = ['Claim Rewards', 'Obtain Echoes', 'Jinhsi and Camellya depart', 'Yangyang: Prepare for battle.', 'Yanyang: Head out now.', null];
  const draft = makeAlignedDraft(sParas, tParas, 'en');
  const layer1 = makeMockLayer1(draft, 1, '3', 3);
  const s2Start = draft.alignments[2].source.start;
  const latestReport = makeMockReport(draft, [
    { start: 0, end: 4, text: '领取奖励', verdict: 'verified_constraint' },
    { start: s2Start, end: s2Start + 2, text: '今汐', verdict: 'confirmed_conflict' },
    { start: s2Start + 3, end: s2Start + 4, text: '椿', verdict: 'not_evaluated', reason: 'ambiguous_mention' },
  ]);
  const consistencyScan = await scanConsistencyLqa(draft);
  assert.equal(consistencyScan.inconsistencies.length, 1);

  const pairViews = [{
    pair: {
      index: segmentIndex(3),
      status: 'ready',
      hard_cut: false,
      source: {
        start: draft.alignments[3].source.start,
        end: draft.alignments[3].source.end,
        core_start: draft.alignments[3].source.start,
        core_end: draft.alignments[3].source.end,
      },
      target: {
        start: draft.alignments[3].target.start,
        end: draft.alignments[3].target.end,
        core_start: draft.alignments[3].target.start,
        core_end: draft.alignments[3].target.end,
      },
    },
    sCore: sParas[3],
    tCore: tParas[3],
    key: 'k3',
    itemKey: 'k3#0',
    termKey: 't3',
    result: null,
    edited: true,
    record: null,
  }];

  const rows = buildSegmentStatusRows({
    draft,
    layer1,
    consistencyScan,
    latestReport,
    pairViews,
    tmEntries: [makeTmEntry(sParas[0], tParas[0])],
  });

  assert.deepEqual(countSegmentStatuses(rows), { all: 6, untranslated: 1, issues: 4, dirty: 1, confirmed: 1 });
  assert.equal(rows[0].tmConfirmed, true);
  assert.equal(rows[1].hasL1Issue, true);
  assert.equal(rows[2].hasTermIssue, true);
  assert.equal(rows[3].hasConsistencyIssue && rows[3].dirty, true);
  assert.equal(rows[4].hasConsistencyIssue, true);
  assert.equal(rows[5].untranslated, true);

  assert.deepEqual(filterSegmentRows(rows, 'all', 'CAMELLYA').map(r => r.index), [2]);
  assert.deepEqual(filterSegmentRows(rows, 'issues', 'yanyang').map(r => r.index), [4]);
  assert.deepEqual(filterSegmentRows(rows, 'untranslated', '活动').map(r => r.index), [5]);
  assert.deepEqual(filterSegmentRows(rows, 'confirmed', 'claim').map(r => r.index), [0]);
  assert.deepEqual(filterSegmentRows(rows, 'dirty', 'prepare').map(r => r.index), [3]);
  assert.deepEqual(filterSegmentRows(rows, 'confirmed', 'prepare'), []);
});

test('short-mode report drift preserves term alerts on unchanged segments and excludes drifted segments from batch confirm', () => {
  const source = '今汐准备出发。\n\n前往下一处营地。';
  const latestReport = makeMockReport(
    makeDraft(source, 'WrongName prepares to leave.\n\nHead to the next camp.', 'en'),
    [{ start: 0, end: 2, text: '今汐', verdict: 'confirmed_conflict' }],
  );

  const rowsAfterEdit = buildSegmentStatusRows({
    draft: makeDraft(source, 'WrongName prepares to leave.\n\nProceed to the next camp.', 'en'),
    latestReport,
  });
  assert.equal(rowsAfterEdit[0].hasTermIssue, true);
  assert.equal(rowsAfterEdit[0].dirty, false);
  assert.equal(rowsAfterEdit[1].dirty, true);
  assert.deepEqual(selectBatchConfirmEligible(rowsAfterEdit), []);

  const driftedRows = buildSegmentStatusRows({
    draft: makeDraft(`${source}\n\n第三段。`, 'WrongName prepares to leave.\n\nProceed to the next camp.\n\nThird.', 'en'),
    latestReport,
  });
  assert.equal(driftedRows.every(row => row.dirty && !row.eligibleForBatchConfirm), true);
});

test('batch confirm filters eligible segments, deduplicates identical contexts, and stops cleanly at MAX_TM_ENTRIES', () => {
  const draft = makeDraft(
    ['第一段', '第二段', '第三段', '第四段'].join('\n\n'),
    ['First paragraph', 'Second paragraph', 'Third paragraph', 'Fourth paragraph'].join('\n\n'),
    'en',
  );
  const seg1Start = Array.from('第一段\n\n').length;
  const layer1 = makeMockLayer1(draft, 0, '第二段', seg1Start, 4);
  const tmEntries = [makeTmEntry('第一段', 'First paragraph')];

  const rows = buildSegmentStatusRows({ draft, layer1, tmEntries });
  const eligible = selectBatchConfirmEligible(rows);
  assert.deepEqual(eligible.map(r => r.index), [2, 3]);

  const result = batchConfirmSegmentsToTm(tmEntries, eligible, {
    direction: 'en',
    termsDbRevision: 'rev-1234',
    gameVersion: '2.4',
    now: new Date('2026-12-14T12:00:00Z'),
  });
  assert.equal(result.stoppedError, null);
  assert.deepEqual(result.confirmedIndices, [2, 3]);
  assert.equal(result.entries[1].terms_db_revision, 'rev-1234');

  // Unaligned draft is ineligible
  assert.deepEqual(selectBatchConfirmEligible(buildSegmentStatusRows({ draft: makeDraft('段一\n\n段二\n\n段三', 'P1\n\nP2', 'en') })), []);

  // Near-cap deduplication: 9,998 existing + 2 identical-context duplicates + 2 new -> confirms 3, stops with list_full
  const nearCapEntries = Array.from({ length: MAX_TM_ENTRIES - 2 }, (_, i) => ({
    direction: 'en',
    source_text: `s-${i}`,
    target_text: `t-${i}`,
    prev_source_hash: null,
    next_source_hash: null,
    origin: TM_ORIGIN_HUMAN,
    terms_db_revision: null,
    game_version: null,
    note: '',
    use_count: 1,
    created_at: '2026-12-14T00:00:00Z',
    updated_at: '2026-12-14T00:00:00Z',
  }));
  const dupRows = buildSegmentStatusRows({
    draft: makeDraft(
      ['前文', '重复词', '后文', '前文', '重复词', '后文', '新增甲', '新增乙'].join('\n\n'),
      ['Prev', 'Dup Term', 'Next', 'Prev', 'Dup Term', 'Next', 'New A', 'New B'].join('\n\n'),
      'en',
    ),
  });
  const capOutcome = batchConfirmSegmentsToTm(nearCapEntries, [dupRows[1], dupRows[4], dupRows[6], dupRows[7]], {
    direction: 'en',
    now: STAMP,
  });
  assert.equal(capOutcome.stoppedError, 'list_full');
  assert.equal(capOutcome.entries.length, MAX_TM_ENTRIES);
  assert.deepEqual(capOutcome.confirmedIndices, [1, 4, 6]);
  assert.equal(capOutcome.batchEntries.length, 2);
  assert.equal(capOutcome.batchEntries[0].use_count, 2);
  const reparsed = parseTranslationMemoryText(serializeTranslationMemory({
    format: TM_FORMAT,
    schema_version: TM_SCHEMA_VERSION,
    exported_at: tmNow(STAMP),
    entries: capOutcome.batchEntries,
  }));
  assert.equal(reparsed.entries.length, 2);
});

test('batch confirm accepts an exact 8 MiB (8,388,608-byte) TM document and rejects 8,388,609 bytes', () => {
  const fixedNow = new Date('2026-12-14T12:00:00Z');
  const stamp = tmNow(fixedNow);
  const encoder = new TextEncoder();

  // Build existing entries (~8 MiB minus ~1,200 bytes) using 2,000-char source/target entries (~4,375 bytes each).
  const chunkCount = 1917;
  const existing = Array.from({ length: chunkCount }, (_, i) => {
    const tag = String(i).padStart(4, '0');
    return {
      direction: 'en',
      source_text: `S${tag}${'a'.repeat(1995)}`,
      target_text: `T${tag}${'b'.repeat(1995)}`,
      prev_source_hash: null,
      next_source_hash: null,
      origin: TM_ORIGIN_HUMAN,
      terms_db_revision: null,
      game_version: null,
      note: '',
      use_count: 1,
      created_at: stamp,
      updated_at: stamp,
    };
  });

  // Measure the serialized size of existing + a probe candidate, then pad the final candidate's target_text
  // so total canonical serialized UTF-8 byte length is EXACTLY MAX_TM_BYTES (8,388,608).
  const probeRow = buildSegmentStatusRows({
    draft: makeDraft('exact-cap-source', 'x', 'en'),
  })[0];
  const probeMerged = batchConfirmSegmentsToTm(existing, [probeRow], { direction: 'en', now: fixedNow });
  assert.equal(probeMerged.stoppedError, null);
  const probeBytes = encoder.encode(serializeTranslationMemory({
    format: TM_FORMAT,
    schema_version: TM_SCHEMA_VERSION,
    exported_at: stamp,
    entries: probeMerged.entries,
  })).byteLength;

  const deltaNeeded = MAX_TM_BYTES - probeBytes;
  assert.equal(deltaNeeded > 0 && deltaNeeded < 1999, true, `unexpected deltaNeeded=${deltaNeeded}`);

  const exactFitRow = buildSegmentStatusRows({
    draft: makeDraft('exact-cap-source', `x${'z'.repeat(deltaNeeded)}`, 'en'),
  })[0];
  const exactOutcome = batchConfirmSegmentsToTm(existing, [exactFitRow], { direction: 'en', now: fixedNow });
  assert.equal(exactOutcome.stoppedError, null);
  assert.deepEqual(exactOutcome.confirmedIndices, [0]);
  const exactSerialized = serializeTranslationMemory({
    format: TM_FORMAT,
    schema_version: TM_SCHEMA_VERSION,
    exported_at: stamp,
    entries: exactOutcome.entries,
  });
  assert.equal(encoder.encode(exactSerialized).byteLength, MAX_TM_BYTES);

  // Adding 1 single extra byte (8,388,609 bytes total) MUST be rejected with list_too_large.
  const oneByteOverRow = buildSegmentStatusRows({
    draft: makeDraft('exact-cap-source', `x${'z'.repeat(deltaNeeded + 1)}`, 'en'),
  })[0];
  const overOutcome = batchConfirmSegmentsToTm(existing, [oneByteOverRow], { direction: 'en', now: fixedNow });
  assert.equal(overOutcome.stoppedError, 'list_too_large');
  assert.deepEqual(overOutcome.confirmedIndices, []);
  assert.equal(overOutcome.entries.length, existing.length);
});

test('cross-session whitelist protects reopened targets and context safety gate skips different-context duplicates', async () => {
  // Reopened manuscript has empty whitelist -> existing non-empty translations stay protected
  const reopenedDoc = createWorkbenchController({ disableLocalStructureWorker: true });
  const source = ['提示', '领取奖励', '活动时间', '提示', '领取奖励', '活动时间'].join('\n\n');
  const target = ['Notice', 'Claim Rewards', 'Event Duration', 'Notice', 'Custom Human Translation', 'Event Duration'].join('\n\n');
  loadDraft(reopenedDoc, makeDraft(source, target, 'en'));
  const reopenedProp = reopenedDoc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: '领取奖励', targetText: 'Claim Rewards' });
  assert.equal(reopenedProp.applied, 0);
  assert.equal(reopenedProp.skippedProtected, 1);
  assert.equal(reopenedDoc.getSnapshot().draft.target, target);

  // What a machine wrote is replaced, until it is confirmed.
  for (const confirmed of [false, true]) {
    const translated = makeMachineDoc(target);
    translated.replaceWithText(source);
    await translated.translateInReview();
    const { draft } = translated.getSnapshot();
    if (confirmed) confirmTranslation(draft, null, [{ ...buildSegmentStatusRows({ draft })[4].targetSpan, source: '领取奖励' }]);
    const { applied, skippedProtected } = translated.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: '领取奖励', targetText: 'Claim Rewards' });
    assert.deepEqual({ applied, skippedProtected }, confirmed ? { applied: 0, skippedProtected: 1 } : { applied: 1, skippedProtected: 0 });
  }

  // Different-context duplicate is skipped even when untouched machine-translated or empty
  const ctxSource = ['角色A：出发。', '知道了。', '角色B：小心。', '知道了。'].join('\n\n');
  const machineTarget = ['Char A: Move out.', 'Got it.', 'Char B: Watch out.', 'Understood.'].join('\n\n');
  const machineDoc = makeMachineDoc(machineTarget);
  machineDoc.replaceWithText(ctxSource);
  await machineDoc.translateInReview();
  const propMachine = machineDoc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: '知道了。', targetText: 'Got it.' });
  assert.equal(propMachine.applied, 0);
  assert.equal(propMachine.skippedDifferentContext, 1);
  assert.equal(propMachine.undoSerial, null);

  const emptyDoc = createWorkbenchController({ disableLocalStructureWorker: true });
  emptyDoc.replaceWithText(ctxSource);
  assert.equal(emptyDoc.applyMemorySuggestion(1, 'Got it.').applied, true);
  const propEmpty = emptyDoc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: '知道了。', targetText: 'Got it.' });
  assert.equal(propEmpty.applied, 0);
  assert.equal(propEmpty.skippedDifferentContext, 1);
});

test('lines split or run together are no longer a machine\'s, and those beside them still are', async () => {
  const splitTarget = ['Prev', 'Alpha Beta', 'Next', 'Prev', 'Untouched', 'Next'].join('\n\n');
  const splitDoc = makeMachineDoc(splitTarget);
  splitDoc.replaceWithText(['前', '甲', '后', '前', '甲', '后'].join('\n\n'));
  await splitDoc.translateInReview();
  assert.equal(splitDoc.splitParagraphs([{ side: 'target', offset: scalarOffset(Array.from('Prev\n\nAlpha').length) }]), true);
  assert.deepEqual(machineLines(splitDoc), ['Prev', 'Next', 'Prev', 'Untouched', 'Next']);

  const mergeDoc = makeMachineDoc('DraftA\n\nDraftB\n\nUntouched');
  mergeDoc.replaceWithText('A\n\nB\n\nC');
  await mergeDoc.translateInReview();
  assert.equal(mergeDoc.mergeParagraphsAt('target', Array.from('DraftA').length, Array.from('DraftA\n\n').length), true);
  assert.deepEqual(machineLines(mergeDoc), ['Untouched']);

  // A blank line between lines changes none of them.
  const lineDoc = makeMachineDoc('Line1\nLine2\n\nUntouched');
  lineDoc.replaceWithText('甲\n\n乙');
  await lineDoc.translateInReview();
  assert.equal(lineDoc.convertLinesToParagraphs({ side: 'target' }), true);
  assert.deepEqual(machineLines(lineDoc), ['Line1', 'Line2', 'Untouched']);
});

test('snapshot stamp invalidates on alignment, target edit, source context drift, direction switch, or document replace', async () => {
  const initialSource = ['A', 'X', 'B', 'C', 'X', 'B'].join('\n\n');
  const initialTarget = ['tA', 'Confirmed X', 'tB', 'tC', 'Old X', 'tB'].join('\n\n');
  const doc = makeMachineDoc(initialTarget);
  doc.replaceWithText(initialSource);
  await doc.translateInReview();

  const mutations = [
    ['alignment', () => doc.recordAlignment({ start: scalarOffset(0), end: scalarOffset(1), text: 'A' }, { start: scalarOffset(0), end: scalarOffset(2), text: 'tA' })],
    ['target edit', () => doc.editText('target', initialTarget.replace('tA', 'tA!'), { coalesce: false })],
    ['direction', () => doc.setDirection(directionOf(doc.getSnapshot().draft) === 'en' ? 'zh' : 'en')],
    ['replace', () => doc.replaceWithText('丙\n\n丁')],
  ];
  for (const [label, mutate] of mutations) {
    const stamp = captureSegmentRowSnapshotStamp(doc.getSnapshot());
    assert.equal(isSegmentRowSnapshotCurrent(doc.getSnapshot(), stamp), true, label);
    mutate();
    assert.equal(isSegmentRowSnapshotCurrent(doc.getSnapshot(), stamp), false, `${label} must invalidate stamp`);
  }

  // In-flight source edit cancels auto-propagate when expectedStamp is stale, then fresh stamp succeeds
  const raceDoc = makeMachineDoc(initialTarget);
  raceDoc.replaceWithText(initialSource);
  await raceDoc.translateInReview();
  const staleStamp = captureSegmentRowSnapshotStamp(raceDoc.getSnapshot());
  raceDoc.editText('source', ['C', 'X', 'B', 'C', 'X', 'B'].join('\n\n'), { coalesce: false });
  assert.equal(
    raceDoc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: 'X', targetText: 'Confirmed X', expectedStamp: staleStamp }).applied,
    0,
  );
  const freshStamp = captureSegmentRowSnapshotStamp(raceDoc.getSnapshot());
  const okProp = raceDoc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: 'X', targetText: 'Confirmed X', expectedStamp: freshStamp });
  assert.equal(okProp.applied, 1);
  assert.deepEqual(okProp.appliedSegments, [4]);
});

test('partial machine retranslation inside a shared explicitly-aligned target paragraph leaves the human text beside it a person\'s', async () => {
  const fillerA = `前文：${'鸣潮剧情背景说明。'.repeat(110)}`;
  const dupSource = `重复台词：${'今汐站在今州城头。'.repeat(110)}`;
  const fillerB = `后文：${'远方残象潮逐渐退去。'.repeat(110)}`;
  const sourceParas = [fillerA, dupSource, fillerB, fillerA, dupSource, fillerB];
  const targetParas = ['Prev A', 'Confirmed', 'Tail B', 'Prev A', 'HUMAN old'];

  let sCur = 0;
  const srcSpans = sourceParas.map(text => {
    const start = sCur;
    const end = start + Array.from(text).length;
    sCur = end + 2;
    return { start: scalarOffset(start), end: scalarOffset(end), text };
  });
  let tCur = 0;
  const tgtSpans = targetParas.map(text => {
    const start = tCur;
    const end = start + Array.from(text).length;
    tCur = end + 2;
    return { start, end, text };
  });
  const sharedStart = tgtSpans[4].start;
  const alignments = [
    { source: srcSpans[0], target: { start: scalarOffset(tgtSpans[0].start), end: scalarOffset(tgtSpans[0].end), text: 'Prev A' } },
    { source: srcSpans[1], target: { start: scalarOffset(tgtSpans[1].start), end: scalarOffset(tgtSpans[1].end), text: 'Confirmed' } },
    { source: srcSpans[2], target: { start: scalarOffset(tgtSpans[2].start), end: scalarOffset(tgtSpans[2].end), text: 'Tail B' } },
    { source: srcSpans[3], target: { start: scalarOffset(tgtSpans[3].start), end: scalarOffset(tgtSpans[3].end), text: 'Prev A' } },
    { source: srcSpans[4], target: { start: scalarOffset(sharedStart), end: scalarOffset(sharedStart + 5), text: 'HUMAN' } },
    { source: srcSpans[5], target: { start: scalarOffset(sharedStart + 6), end: scalarOffset(sharedStart + 9), text: 'old' } },
  ];

  let replyText = 'new';
  const doc = makeMachineDoc(() => replyText);
  loadDraft(doc, makeDraft(sourceParas.join('\n\n'), targetParas.join('\n\n'), 'en', alignments));
  await doc.translatePair(5);
  assert.equal(doc.getSnapshot().draft.target.endsWith('HUMAN new'), true);
  assert.deepEqual(machineLines(doc), []);

  const prop = doc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: dupSource, targetText: 'Confirmed' });
  assert.equal(prop.applied, 0);
  assert.equal(prop.skippedProtected, 1);

  replyText = 'Retranslated Tail';
  await doc.translatePair(2);
  assert.deepEqual(machineLines(doc), ['Retranslated Tail']);
});

test('auto-propagate updates same-context untouched machine duplicates in one undo step and skips edited, confirmed, finished, and multi-paragraph targets', async () => {
  const fillerSrc = `说明段落：${'鸣潮版本更新内容详情。'.repeat(120)}`;
  const fillerTgt = `Notes: ${'Wuthering Waves patch update details. '.repeat(35).trim()}`;
  const fullSource = [
    '提示', '领取奖励', fillerSrc,
    '提示', '领取奖励', fillerSrc,
    '提示', '领取奖励', fillerSrc,
    '提示', '领取奖励', fillerSrc,
    '提示', '领取奖励', fillerSrc,
    '其他标题', '领取奖励',
  ].join('\n\n');
  const fullTargetList = [
    'Notice', 'Claim Rewards', fillerTgt,
    'Notice', 'Old reward text', fillerTgt,
    'Notice', 'Collect Rewards', fillerTgt,
    'Notice', 'Old reward text', fillerTgt,
    'Notice', 'Finished reward text', fillerTgt,
    'Other Heading', 'Old reward text',
  ];

  let paraCursor = 0;
  const doc = makeMachineDoc(text => text.split('\n\n').map(() => fullTargetList[paraCursor++] ?? 'Fallback').join('\n\n'));
  doc.replaceWithText(fullSource);
  await doc.startTranslateRun();
  for (let tick = 0; tick < 80 && doc.getSnapshot().run.phase !== 'done'; tick += 1) {
    await new Promise(resolve => setTimeout(resolve, 1));
  }
  assert.equal(doc.getSnapshot().run.phase, 'done');

  // Edit seg 4 -> protected; mark seg 13 pair finished -> locked_finished; seg 7 TM-confirmed
  const editedTargetList = doc.getSnapshot().draft.target.split('\n\n');
  editedTargetList[4] = 'Redeem Bonus';
  doc.editText('target', editedTargetList.join('\n\n'), { coalesce: false });

  const seg13Start = buildSegmentStatusRows({ draft: doc.getSnapshot().draft })[13].sourceSpan.start;
  const finishedPairIdx = segmentInputs(doc.getSnapshot().draft).items.findIndex(
    item => item.range.source_start <= seg13Start && seg13Start < item.range.source_end,
  );
  doc.getSnapshot().semantic.long.records[finishedPairIdx] = {
    ...doc.getSnapshot().semantic.long.records[finishedPairIdx],
    result: { truncated: false, evaluated: 0, not_evaluated: 0, findings: [] },
  };
  assert.equal(doc.toggleSegmentFinished(finishedPairIdx, true), true);

  const tmEntries = [makeTmEntry('领取奖励', 'Collect Rewards'), makeTmEntry('领取奖励', 'Claim Rewards')];
  doc.setTmEntries(tmEntries);
  const targetBefore = doc.getSnapshot().draft.target;

  const prop = doc.autoPropagateConfirmedSegment({ segmentIndex: 1, sourceText: '领取奖励', targetText: 'Claim Rewards', tmEntries });
  assert.equal(prop.applied, 1);
  assert.deepEqual(prop.appliedSegments, [10]);
  assert.equal(prop.skippedProtected, 1);
  assert.equal(prop.skippedConfirmed, 2);
  assert.equal(prop.skippedDifferentContext, 1);
  assert.notEqual(prop.undoSerial, null);

  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, targetBefore);
  assert.equal(doc.redo(), true);
  assert.equal(doc.getSnapshot().draft.target.split('\n\n')[10], 'Claim Rewards');

  const multiParaRefused = applyAutoPropagateToDraft({
    draft: makeDraft('领取奖励\n\n领取奖励', 'Line 1\n\nLine 2', 'en'),
    sourceSegmentIndex: 0,
    sourceText: '领取奖励',
    targetText: 'Part A\n\nPart B',
  });
  assert.equal(multiParaRefused.applied, 0);
  assert.equal(multiParaRefused.skippedSegments[0]?.reason, 'multi_paragraph_target');
});
