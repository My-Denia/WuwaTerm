import { paired, translateSeparately } from './helpers/paired.mjs';
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applyConsistencyPatchesToDraft,
  buildOfficialTermIndex,
  collectSessionOfficialTerms,
  extractConsistencySegments,
  findOfficialTermCollision,
  officialTargetForDirection,
  planConsistencyPropagation,
  scanConsistencyLqa,
  sourceTermOccursIn,
} from '../lib/consistency-lqa.ts';
import { Document } from '../lib/ownership.ts';
import { memorySlots } from '../lib/tm-segment.ts';
import { documentOf, setDocument } from '../lib/draft-ownership.ts';
import { paragraphProtectionOf } from '../lib/workbench-protection.ts';
import { emptySemantic } from '../lib/semantic-state.js';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { buildSegmentStatusRows } from '../lib/workbench-segment-filter.ts';
import { documentRoute } from './helpers/document-fake.mjs';

function makeDraft(source, target, direction = 'en', alignments = null) {
  return paired({ source, target, direction, alignments });
}

function makeTermbaseEntry(overrides = {}) {
  return {
    id: overrides.id ?? 'tb-001',
    source: overrides.source ?? '大保底',
    target: overrides.target ?? 'Hard Pity',
    direction: overrides.direction ?? 'en',
    kind: overrides.kind ?? 'community_term',
    note: overrides.note ?? '',
    updated_at: '2026-12-14T00:00:00Z',
  };
}

/** `draft` as opened from a file that protects the paragraphs at `indices`. */
function guarded(draft, ...indices) {
  const doc = documentOf(draft);
  const ids = doc.query({ op: 'memory' }).filter((_, i) => indices.includes(i)).map(row => row.id);
  assert.equal(ids.length, indices.length);
  const next = { ...draft };
  setDocument(next, doc.change({ op: 'approve', ids, direction: draft.direction === 'en' ? 'zh-en' : 'en-zh' }));
  return next;
}

test('an imported manuscript has no propagation candidates until confirmed', () => {
  const draft = { source: '秧秧。\n\n秧秧。', target: 'Yangyang.\n\nYanyang.', direction: 'en', alignments: null };
  assert.deepEqual(extractConsistencySegments(draft), []);
  assert.equal(extractConsistencySegments(paired(draft)).length, 2);
});

async function applyAll(doc, request, { officialTerms = [] } = {}) {
  const index = buildOfficialTermIndex(officialTerms);
  const preview = await doc.previewConsistencyFix(request, index);
  return preview.apply(new Set(preview.plan.appliedSegments), index) ?? { applied: 0, skipped: preview.plan.skippedSegments.length };
}

function loadDraft(doc, draft) {
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null });
}

test('WASM LQA scan detects cross-segment inconsistencies, strict DNT drift, and NFKC official collision suppression', async () => {
  // Cross-segment inconsistency across speakers, book titles, headings, and bilingual brackets
  const draft = makeDraft(
    [
      '## 乘霄山\n秧秧：准备出发。\n我们去看看《星炬学院》的档案。',
      '## 乘霄山\n秧秧：快跟我来。\n这是《星炬学院》的新记录。',
      '锁暝（Suoming）',
      '锁暝（Suoming）',
    ].join('\n\n'),
    [
      '## Mt. Firmament\nYangyang: Ready to depart.\nLet us check the "Startorch Academy" archive.',
      '## Mount Firmament\nYanyang: Follow me quickly.\nHere is a new "Star Torch Academy" record.',
      'Lock (Suoming)',
      'Suoming (Suoming)',
    ].join('\n\n'),
    'en',
  );
  const scan = await scanConsistencyLqa(draft);
  assert.equal(scan.scannedSegments, 4);
  assert.equal(scan.termbaseDrifts.length, 0);
  const bySource = new Map(scan.inconsistencies.map(item => [item.source, item]));
  assert.deepEqual(bySource.get('秧秧')?.variants.map(v => v.display), ['Yangyang', 'Yanyang']);
  assert.deepEqual(bySource.get('乘霄山')?.variants.map(v => v.display), ['Mt. Firmament', 'Mount Firmament']);
  assert.deepEqual(bySource.get('星炬学院')?.variants.map(v => v.display), ['Startorch Academy', 'Star Torch Academy']);

  // Strict DNT rule (Core consistency-lqa-v1): DNT requires the source term itself in target;
  // an old translation or note placed in `entry.target` (e.g. "玫瑰" / "保留不译") is flagged as drift.
  const dntEntries = [
    makeTermbaseEntry({ id: 'tb-dnt', source: 'Rose', target: '玫瑰', direction: 'zh', kind: 'do_not_translate' }),
    makeTermbaseEntry({ id: 'tb-official', source: 'Jinhsi', target: '自定义今汐', direction: 'zh', kind: 'preferred_term' }),
  ];
  const dntDraft = makeDraft(
    ['Rose: Hello.', 'Rose: Ready.', 'Jinhsi arrived.'].join('\n\n'),
    ['玫瑰：你好。', 'Rose：准备好了。', '自定义今汐抵达了。'].join('\n\n'),
    'zh',
  );
  // Full-width NFKC official term suppresses `tb-official` drift automatically
  const dntScan = await scanConsistencyLqa(dntDraft, {
    termbaseEntries: dntEntries,
    officialTerms: [{ zh: '今汐', en: 'Ｊｉｎｈｓｉ' }],
  });
  assert.deepEqual(
    dntScan.termbaseDrifts.map(d => ({ id: d.entryId, expected: d.expectedTarget, segments: d.segmentIndices })),
    [{ id: 'tb-dnt', expected: 'Rose', segments: [0] }],
  );
});

test('previewed propagation applies uniquely locatable WASM patches in one Undo/Redo step and rejects stale termbase/draft state', async () => {
  const initialSource = [
    '秧秧：请看这里。',
    '秧秧：快跟我来。',
    '秧秧：小心前方。',
    '秧秧：等等我。',
  ].join('\n\n');
  const initialTarget = [
    'Yangyang: Look over here.',
    'Yanyang: Follow me quickly.',
    'Yanyang: Watch out ahead, Yanyang warned.',
    'Yanyang: Wait for me.',
  ].join('\n\n');

  const doc = createWorkbenchController({ disableLocalStructureWorker: true });
  loadDraft(doc, makeDraft(initialSource, initialTarget, 'en'));
  const historyBefore = doc.getSnapshot().history.length;

  const outcome = await applyAll(doc, {
    kind: 'source_rendering_inconsistency',
    source: '秧秧',
    chosenTarget: 'Yangyang',
  });
  assert.equal(outcome.applied, 2);
  assert.equal(outcome.skipped, 1);
  assert.deepEqual(outcome.appliedSegments, [1, 3]);
  assert.deepEqual(outcome.skippedSegments, [{ segmentIndex: 2, reason: 'ambiguous' }]);
  assert.equal(doc.getSnapshot().history.length, historyBefore + 1);
  assert.equal(doc.getSnapshot().notice, 'consistencyPropagated');

  // Single undo restores both segments; single redo reapplies both
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, initialTarget);
  assert.equal(doc.getSnapshot().history.length, historyBefore);
  assert.equal(doc.redo(), true);
  assert.equal(doc.getSnapshot().draft.target.split('\n\n')[1], 'Yangyang: Follow me quickly.');

  // Stale chosenTarget (not a live variant) applies nothing and pushes no undo step
  const hBeforeStale = doc.getSnapshot().history.length;
  const stale = await applyAll(doc, {
    kind: 'source_rendering_inconsistency',
    source: '秧秧',
    chosenTarget: 'NonExistentVariant',
  });
  assert.equal(stale.applied, 0);
  assert.equal(doc.getSnapshot().history.length, hBeforeStale);

  // Strict DNT propagation + live termbase edit/delete staleness guard
  let liveEntries = [
    makeTermbaseEntry({ id: 'tb-dnt', source: 'Rose', target: '玫瑰', direction: 'zh', kind: 'do_not_translate' }),
  ];
  const tbDoc = createWorkbenchController({
    disableLocalStructureWorker: true,
    getTermbaseEntries: () => liveEntries,
  });
  loadDraft(tbDoc, makeDraft('Rose: Hi.\n\nRose is here.', '玫瑰：你好。\n\n玫瑰在这里。', 'zh'));
  const dntApplied = await applyAll(tbDoc, {
    kind: 'termbase_drift',
    entryId: 'tb-dnt',
    source: 'Rose',
    rawTarget: '玫瑰',
    expectedTarget: 'Rose',
    entryKind: 'do_not_translate',
  });
  assert.equal(dntApplied.applied, 1);
  assert.deepEqual(dntApplied.appliedSegments, [0]);
  assert.deepEqual(dntApplied.skippedSegments, [{ segmentIndex: 1, reason: 'not_found' }]);
  assert.equal(tbDoc.getSnapshot().draft.target, 'Rose：你好。\n\n玫瑰在这里。');

  // Calling again when only unlocatable segment remains pushes no undo step
  const hNoop = tbDoc.getSnapshot().history.length;
  const noop = await applyAll(tbDoc, {
    kind: 'termbase_drift',
    entryId: 'tb-dnt',
    source: 'Rose',
    rawTarget: '玫瑰',
    expectedTarget: 'Rose',
    entryKind: 'do_not_translate',
  });
  assert.equal(noop.applied, 0);
  assert.equal(tbDoc.getSnapshot().history.length, hNoop);

  // Mutating or deleting the termbase entry rejects stale UI card clicks
  liveEntries = [makeTermbaseEntry({ id: 'tb-dnt', source: 'Rose', target: '蔷薇', direction: 'zh', kind: 'preferred_term' })];
  const afterEdit = await applyAll(tbDoc, {
    kind: 'termbase_drift',
    entryId: 'tb-dnt',
    source: 'Rose',
    rawTarget: '玫瑰',
    expectedTarget: 'Rose',
    entryKind: 'do_not_translate',
  });
  assert.equal(afterEdit.applied, 0);
  assert.equal(afterEdit.skipped, 0);

  // Async staleness: editing draft while planning is in flight discards the stale plan
  const raceDoc = createWorkbenchController({ disableLocalStructureWorker: true });
  loadDraft(raceDoc, makeDraft('秧秧：一。\n\n秧秧：二。', 'Yangyang: One.\n\nYanyang: Two.', 'en'));
  const inflight = applyAll(raceDoc, {
    kind: 'source_rendering_inconsistency',
    source: '秧秧',
    chosenTarget: 'Yangyang',
  });
  raceDoc.editText('target', 'Yangyang: One.\n\nEdited mid-flight.', { coalesce: false });
  const raceOut = await inflight;
  assert.equal(raceOut.applied, 0);
  assert.equal(raceDoc.getSnapshot().draft.target, 'Yangyang: One.\n\nEdited mid-flight.');

  doc.dispose();
  tbDoc.dispose();
  raceDoc.dispose();
});

test('collectSessionOfficialTerms, NFKC findOfficialTermCollision, and extractConsistencySegments prompt-ref lookup work synchronously', async () => {
  const index = collectSessionOfficialTerms({
    reports: [{
      direction: 'en',
      report: {
        findings: [{
          source_span: { start: 0, end: 2, text: '声骸' },
          candidates: [{ zh: '声骸', en: 'Echo' }],
        }],
      },
    }],
    documentPromptReference: {
      references: {
        items: [
          { kind: 'locked_term', source: '今汐', zh: '今汐', en: 'Jinhsi' },
          { kind: 'user_glossary', source: '大保底', zh: '大保底', en: 'Hard Pity' },
        ],
      },
    },
    lookupMatches: [{ zh: '守岸人', en: 'Shorekeeper' }],
  });

  const hit = findOfficialTermCollision({ source: 'Ｊｉｎｈｓｉ', direction: 'zh' }, index);
  assert.ok(hit);
  assert.equal(officialTargetForDirection(hit, 'zh'), '今汐');
  assert.equal(findOfficialTermCollision({ source: '大保底', direction: 'en' }, index), null);
  assert.ok(findOfficialTermCollision({ source: '声骸', direction: 'en' }, buildOfficialTermIndex([{ zh: '声骸', en: 'Echo' }])));

  // Direct WASM planConsistencyPropagation respects protected segments
  const draft = makeDraft('秧秧：一。\n\n秧秧：二。', 'Yangyang: One.\n\nYanyang: Two.', 'en');
  assert.equal(extractConsistencySegments(draft).length, 2);
  const locked = guarded(draft, 1);
  const before = extractConsistencySegments(locked);
  assert.deepEqual(before.map(row => row.protected), [false, true]);
  memorySlots(locked);
  assert.deepEqual(extractConsistencySegments(locked), before);
  const protectedPlan = await planConsistencyPropagation(
    locked,
    { kind: 'source_rendering_inconsistency', source: '秧秧', chosenTarget: 'Yangyang' },
  );
  assert.equal(protectedPlan.patches.length, 0);
  assert.deepEqual(protectedPlan.skippedSegments, [{ segmentIndex: 1, reason: 'protected' }]);
});

test('more than 2,000 official terms marks snapshot truncated and blocks all propagation patches fail-closed', async () => {
  const officialTerms = [
    ...Array.from({ length: 2000 }, (_, i) => ({ zh: `无关官方词${i}`, en: `OfficialTerm${i}` })),
    { zh: '秧秧', en: 'Yangyang' },
  ];
  const tb = [makeTermbaseEntry({ id: 'tb-yy', source: '秧秧', target: 'ZZ', direction: 'en', kind: 'preferred_term' })];
  const draft = makeDraft('秧秧：一。\n\n秧秧：二。', 'Yangyang: One.\n\nYangyang: Two.', 'en');

  const scan = await scanConsistencyLqa(draft, { termbaseEntries: tb, officialTerms });
  assert.equal(scan.truncated, true);

  const plan = await planConsistencyPropagation(
    draft,
    { kind: 'termbase_drift', entryId: 'tb-yy', source: '秧秧', rawTarget: 'ZZ', expectedTarget: 'ZZ', entryKind: 'preferred_term' },
    { termbaseEntries: tb, officialTerms },
  );
  assert.equal(plan.truncated, true);
  assert.deepEqual(plan.patches, []);
  assert.equal(plan.skippedSegments.length > 0 && plan.skippedSegments.every(s => s.reason === 'truncated'), true);

  const doc = createWorkbenchController({ disableLocalStructureWorker: true, getTermbaseEntries: () => tb });
  loadDraft(doc, draft);
  const out = await applyAll(doc,
    { kind: 'termbase_drift', entryId: 'tb-yy', source: '秧秧', rawTarget: 'ZZ', expectedTarget: 'ZZ', entryKind: 'preferred_term' },
    { officialTerms },
  );
  assert.equal(out.applied, 0);
  assert.equal(doc.getSnapshot().draft.target, draft.target);
  doc.dispose();
});

test('preview binds 12 safe patches to the draft, maps protection and review spans, and undoes only the selected edits', async () => {
  const source = Array.from({ length: 14 }, (_, i) => `秧秧：第${i}句。`).join('\n\n');
  const target = [...Array.from({ length: 13 }, (_, i) => `Yanyang: Line ${i}.`), 'No speaker here.'].join('\n\n');
  const draft = makeDraft(source, target);
  const entry = makeTermbaseEntry({ source: '秧秧', target: 'Yangyang' });
  const entries = [entry];
  const doc = createWorkbenchController({ disableLocalStructureWorker: true });
  doc.setTermbaseEntries(entries);
  const load = draft => doc.replaceWithWorkfile({
    draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null,
  });
  load(guarded(draft, 12));
  const index = buildOfficialTermIndex([]);
  const scan = await scanConsistencyLqa(draft, { termbaseEntries: entries });
  const request = scan.termbaseDrifts[0];
  const preview = await doc.previewConsistencyFix(request, index);
  assert.equal(preview.plan.patches.length, 12);
  assert.deepEqual(preview.plan.skippedSegments, [
    { segmentIndex: 12, reason: 'protected' }, { segmentIndex: 13, reason: 'not_found' },
  ]);
  const selected = new Set(preview.plan.appliedSegments.slice(1));
  const official = buildOfficialTermIndex([{ zh: '秧秧', en: 'Yangyang' }]);
  assert.equal(preview.apply(selected, official), null);
  const collision = await doc.previewConsistencyFix(request, official);
  assert.equal(collision.collision.en, 'Yangyang');
  assert.equal(collision.plan.skippedSegments.length, 14);
  assert.equal(collision.apply(selected, official), null);
  const result = preview.apply(selected, index);
  assert.equal(result.applied, 11);
  assert.deepEqual(result.reviewIndices, [0]);
  assert.equal(doc.getSnapshot().draft.target.split('\n\n')[0], 'Yanyang: Line 0.');
  assert.equal(doc.getSnapshot().draft.target.split('\n\n')[12], 'Yanyang: Line 12.');
  assert.equal(preview.apply(selected, index), null);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().draft, draft);
  const span = text => ({ start: 0, end: text.length, text });
  const joined = makeDraft('秧秧：你好。', 'Yanyang: Hello.\n\nOther.');
  joined.alignments = [{ source: span(joined.source), target: span(joined.target) }];
  load(guarded({ ...joined }, 0));
  const locked = await doc.previewConsistencyFix({ ...request, segmentIndices: [0] }, index);
  assert.deepEqual(locked.plan.skippedSegments, [{ segmentIndex: 0, reason: 'protected' }]);
  assert.equal(locked.plan.patches.length, 0);
  // Pairing splits at 1,800 scalars, but a manuscript up to 2,000 still uses a single review request.
  const boundary = makeDraft('例。'.repeat(900) + '\n\n秧秧：你好。', 'A.'.repeat(900) + '\n\nYanyang: Hello.');
  load(boundary);
  const lastOnly = await doc.previewConsistencyFix({ ...request, segmentIndices: [1] }, index);
  assert.deepEqual(lastOnly.apply(new Set([1]), index).reviewIndices, [0]);
  const long = makeDraft(boundary.source + '例。'.repeat(120), boundary.target + 'A.'.repeat(120));
  load(long);
  const secondUnit = await doc.previewConsistencyFix({ ...request, segmentIndices: [1] }, index);
  assert.deepEqual(secondUnit.apply(new Set([1]), index).reviewIndices, [1]);
  const longManuscript = makeDraft(
    Array.from({ length: 600 }, (_, i) => `秧秧：第${i}句。`).join('\n\n'),
    Array.from({ length: 600 }, (_, i) => (i === 0 ? 'Yangyang: Line 0.' : `Yanyang: Line ${i}.`)).join('\n\n'),
  );
  const longScan = await scanConsistencyLqa(longManuscript, { termbaseEntries: entries });
  assert.equal(longScan.truncated, false);
  assert.equal(longScan.scannedSegments, 600);
  assert.deepEqual(longScan.inconsistencies[0].variants.map(v => v.segmentIndices.length), [599, 1]);
  const longPlan = await planConsistencyPropagation(
    longManuscript,
    { kind: 'source_rendering_inconsistency', source: '秧秧', chosenTarget: 'Yangyang', segmentIndices: [512, 599] },
    { termbaseEntries: entries },
  );
  assert.equal(longPlan.truncated, false);
  assert.deepEqual(longPlan.appliedSegments, [512, 599]);
  const longApplied = applyConsistencyPatchesToDraft(longManuscript, longPlan.patches);
  assert.equal(longApplied.appliedCount, 2);
  assert.equal(longApplied.draft.target.split('\n\n')[512], 'Yangyang: Line 512.');
  assert.equal(longApplied.draft.target.split('\n\n')[599], 'Yangyang: Line 599.');
  doc.dispose();
});

test('making a name the same everywhere leaves the confirmed paragraphs, and only those', async () => {
  const entries = [makeTermbaseEntry({ source: '秧秧', target: 'Yangyang' })];
  const index = buildOfficialTermIndex([]);
  const options = {
    disableLocalStructureWorker: true, onPoolRefresh() {},
    streamPost: documentRoute(text => text.replace(/秧秧：第(\d+)句[^\n]*/g, 'Yanyang: Line $1.')).streamPost,
  };
  // The checks take a manuscript in parts of up to 1,800 characters: one holds all four, two the fifty.
  for (const [count, rest, confirmed] of [
    [4, '', [2]], [4, '', [0]], [50, '，风从山谷那边吹过来，带着潮湿的气味，灯火一盏盏亮起，人们慢慢往回走', [1, 3]],
  ]) {
    const doc = createWorkbenchController(options);
    doc.editText('source', Array.from({ length: count }, (_, i) => `秧秧：第${i}句${rest}。`).join('\n\n'));
    await translateSeparately(doc);
    doc.recordConfirmedTargetProtection(buildSegmentStatusRows({ draft: doc.getSnapshot().draft }).filter(row => confirmed.includes(row.index)));
    const again = createWorkbenchController(options);
    const file = new TextEncoder().encode(doc.save().content);
    await again.importFile({ name: 'saved.json', size: file.byteLength, arrayBuffer: async () => file.slice().buffer });
    for (const opened of [doc, again]) {
      const { draft } = opened.getSnapshot();
      assert.deepEqual(paragraphProtectionOf(draft).map(entry => [entry.target_index, entry.origin]),
        confirmed.map(at => [at, 'confirmed']));
      opened.setTermbaseEntries(entries);
      const preview = await opened.previewConsistencyFix((await scanConsistencyLqa(draft, { termbaseEntries: entries })).termbaseDrifts[0], index);
      assert.equal(preview.apply(new Set(preview.plan.appliedSegments), index).applied, count - confirmed.length);
      assert.deepEqual(opened.getSnapshot().draft.target.split('\n\n'), Array.from({ length: count }, (_, i) => (
        `${confirmed.includes(i) ? 'Yanyang' : 'Yangyang'}: Line ${i}.`)));
      opened.dispose();
    }
  }
});

test('a grouped speaker block keeps every observed spelling after intervening mentions and gaps', async () => {
  const first = '🌓我听到心了。\r\n心：来了。\r\n心：再会。';
  const answer = '🌓I heard Hsin.\r\nHeart: Here.\r\nHsin: Bye.';
  const source = first + '\n\n待译\n\n心：再来。';
  const target = answer + '\n\nHsin: Back.';
  const a = [...first].length, b = [...answer].length;
  const draft = { source, target, direction: 'en' };
  setDocument(draft, Document.seed(source, target, [
    { start: 0, end: a, left: 0, right: b, drafted: true },
    { start: a + 6, end: [...source].length, left: b + 2, right: [...target].length, drafted: true },
  ]));
  const scan = await scanConsistencyLqa(draft);
  assert.equal(scan.truncated, false);
  const [issue] = scan.inconsistencies;
  assert.deepEqual(issue.segmentIndices, [0, 2]);
  const [hsin, heart] = issue.variants;
  assert.deepEqual(hsin.segmentIndices, [0, 2]);
  assert.deepEqual(hsin.occurrences.map(o => [o.sourceSpan.start, o.targetSpan.start, o.targetSpan.text]), [
    [16, 30, 'Hsin'], [a + 6, b + 2, 'Hsin'],
  ]);
  assert.deepEqual(heart.occurrences[0].sourceSpan, { start: 9, end: 10, text: '心' });
  assert.deepEqual(heart.occurrences[0].targetSpan, { start: 16, end: 21, text: 'Heart' });
});

test('official collision preview and planning only select segments whose source contains the term', async () => {
  const officialTerms = [{ zh: '共鸣者', en: 'Resonator' }];
  const index = buildOfficialTermIndex(officialTerms);
  const entry = makeTermbaseEntry({ id: 'tb-res', source: '共鸣者', target: 'ResonatorX', direction: 'en' });
  const request = {
    kind: 'termbase_drift', entryId: 'tb-res', source: '共鸣者',
    rawTarget: 'ResonatorX', expectedTarget: 'ResonatorX', entryKind: 'community_term',
  };
  const sourceParas = Array.from({ length: 25 }, (_, i) => `无关段落${i}：普通文本。`);
  sourceParas[7] = '共鸣者：这里是唯一提及。';
  const source = sourceParas.join('\n\n');
  const target = Array.from({ length: 25 }, (_, i) => `Unrelated line ${i}.`).join('\n\n');
  const draft = makeDraft(source, target, 'en');

  const doc = createWorkbenchController({ disableLocalStructureWorker: true });
  doc.setTermbaseEntries([entry]);
  const load = next => doc.replaceWithWorkfile({
    draft: next, choices: [], reports: [], semantic: emptySemantic(), importedBody: null,
  });
  load(guarded(draft, 3));

  // Only segment 7 really contains 共鸣者; the unrelated protected segment 3 must not be listed.
  const preview = await doc.previewConsistencyFix(request, index);
  assert.equal(preview.collision.en, 'Resonator');
  assert.deepEqual(preview.plan.patches, []);
  assert.deepEqual(preview.plan.skippedSegments, [{ segmentIndex: 7, reason: 'official_collision' }]);

  // The kernel sees only that segment, so it can no longer mark all 25 as official collisions.
  const plan = await planConsistencyPropagation(draft, request, { termbaseEntries: [entry], officialTerms });
  assert.deepEqual(plan.patches, []);
  assert.deepEqual(plan.skippedSegments, [{ segmentIndex: 7, reason: 'official_collision' }]);

  // A protected segment that does contain the term keeps the kernel's `protected` reason.
  load(guarded(draft, 3, 7));
  const protectedPreview = await doc.previewConsistencyFix(request, index);
  assert.deepEqual(protectedPreview.plan.skippedSegments, [{ segmentIndex: 7, reason: 'protected' }]);
  const protectedPlan = await planConsistencyPropagation(guarded(draft, 3, 7), request, {
    termbaseEntries: [entry], officialTerms,
  });
  assert.deepEqual(protectedPlan.skippedSegments, [{ segmentIndex: 7, reason: 'protected' }]);

  // Zero occurrences: the collision is still reported, with no patches and no unrelated skips.
  const zeroSource = Array.from({ length: 25 }, (_, i) => `无关段落${i}：普通文本。`).join('\n\n');
  const zeroDraft = makeDraft(zeroSource, target, 'en');
  load(zeroDraft);
  const zeroPreview = await doc.previewConsistencyFix(request, index);
  assert.equal(zeroPreview.collision.zh, '共鸣者');
  assert.deepEqual(zeroPreview.plan.patches, []);
  assert.deepEqual(zeroPreview.plan.skippedSegments, []);
  const zeroPlan = await planConsistencyPropagation(zeroDraft, request, { termbaseEntries: [entry], officialTerms });
  assert.deepEqual(zeroPlan.patches, []);
  assert.deepEqual(zeroPlan.skippedSegments, []);
  doc.dispose();
});

test('ASCII source terms respect kernel word boundaries in collision previews and plans', async () => {
  assert.equal(sourceTermOccursIn('category note', 'cat'), false);
  assert.equal(sourceTermOccursIn('The CAT sat.', 'cat'), true);
  assert.equal(sourceTermOccursIn('共鸣者：唯一。', '共鸣者'), true);
  // Kernel source-hit rule: raw literal text, ASCII case folding only, raw boundaries.
  assert.equal(sourceTermOccursIn('cat①', 'cat'), true);
  assert.equal(sourceTermOccursIn('CAFÉ', 'café'), false);
  assert.equal(sourceTermOccursIn('New  York', 'New York'), false);
  assert.equal(sourceTermOccursIn('ｃａｔ', 'cat'), false);

  const officialTerms = [{ zh: 'cat', en: '猫' }];
  const index = buildOfficialTermIndex(officialTerms);
  const entry = makeTermbaseEntry({ id: 'tb-cat', source: 'cat', target: '猫', direction: 'en' });
  const request = {
    kind: 'termbase_drift', entryId: 'tb-cat', source: 'cat',
    rawTarget: '猫', expectedTarget: '猫', entryKind: 'community_term',
  };
  const sourceParas = Array.from({ length: 20 }, (_, i) => `category note ${i}.`);
  sourceParas[4] = 'The cat sat here.';
  const source = sourceParas.join('\n\n');
  const target = Array.from({ length: 20 }, (_, i) => `译文 ${i}。`).join('\n\n');
  const draft = makeDraft(source, target, 'en');

  const doc = createWorkbenchController({ disableLocalStructureWorker: true });
  doc.setTermbaseEntries([entry]);
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null });
  const preview = await doc.previewConsistencyFix(request, index);
  assert.equal(preview.collision.en, '猫');
  assert.deepEqual(preview.plan.patches, []);
  assert.deepEqual(preview.plan.skippedSegments, [{ segmentIndex: 4, reason: 'official_collision' }]);

  const plan = await planConsistencyPropagation(draft, request, { termbaseEntries: [entry], officialTerms });
  assert.deepEqual(plan.patches, []);
  assert.deepEqual(plan.skippedSegments, [{ segmentIndex: 4, reason: 'official_collision' }]);
  doc.dispose();
});

test('a manuscript over the request limit says the check is partial instead of asking for a retry', async () => {
  const lines = (text, pad) => Array.from({ length: 3000 }, (_, i) => `${text}${i}${pad.repeat(900)}`).join('\n\n');
  const draft = makeDraft(lines('心：第', '长'), lines('Heart: Line ', 'x'));
  assert.equal((await scanConsistencyLqa(draft)).truncated, true);
  const plan = await planConsistencyPropagation(draft, { kind: 'source_rendering_inconsistency', source: '心', chosenTarget: 'Hsin' });
  assert.deepEqual([plan.truncated, plan.patches.length, plan.skippedSegments.length], [true, 0, 3000]);
});
