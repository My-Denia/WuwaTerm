// Unit tests for per-segment TM slicing, active-segment resolution, neighbour context matching,
// explicit alignment synchronization, whitespace preservation, and single-segment apply (MY-491).
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  TM_MATCH_CONTEXT_EXACT,
  TM_MATCH_EXACT,
  buildTmLookupIndex,
  confirmTranslationMemoryEntry,
  matchTmLookupIndex,
} from '../lib/translation-memory.ts';
import {
  adopt, liveReferences, memorySlots, resolveActiveSegment, segmentParagraphs, selectionReferences,
} from '../lib/tm-segment.ts';
import { projection, project, planOf } from '../lib/draft-ownership.ts';
import { core, textSpans } from '../lib/segmentation.ts';

const fresh = (source, target = '', alignments = null) => ({ source, target, direction: 'en', alignments });

function take(draft, i, text) {
  const copy = { ...draft };
  project(copy, projection(draft).session.fork());
  return adopt(copy, [{ slot: memorySlots(copy)[i], text }])?.draft ?? null;
}

function confirmed(draft) {
  const { session } = projection(draft);
  project(draft, session, session.request({ op: 'align', pairs: planOf(draft).proposed, action: 'confirm' }));
  return draft;
}

test('segmentParagraphs handles empty, whitespace-only, single-paragraph, and CRLF multi-paragraph texts', () => {
  assert.deepEqual(segmentParagraphs(''), []);
  assert.deepEqual(segmentParagraphs('  \n\n\t '), []);

  const single = segmentParagraphs('  今汐。\n');
  assert.equal(single.length, 1);
  assert.equal(single[0].text, '今汐。');

  const multi = segmentParagraphs('第一段。\r\n\r\n第二段。\n\n第三段。');
  assert.deepEqual(multi.map(s => s.text), ['第一段。', '第二段。', '第三段。']);
});

test('segmentParagraphs keeps exact scalar offsets for non-BMP characters, CRLF and surrounding whitespace', () => {
  const text = '  😀甲𠀀。\r\n\r\n  乙😀\r\n \r\n丙𠀀。  ';
  assert.deepEqual(segmentParagraphs(text), [
    { index: 0, start: 0, end: 12, coreStart: 2, coreEnd: 6, text: '😀甲𠀀。' },
    { index: 1, start: 12, end: 19, coreStart: 12, coreEnd: 14, text: '乙😀' },
    { index: 2, start: 19, end: 24, coreStart: 19, coreEnd: 22, text: '丙𠀀。' },
  ]);

  // The kernel paragraph ranges and scalar-array cores must agree scalar for scalar,
  // including lone surrogates, astral characters, CRLF and non-ASCII whitespace.
  const samples = [
    '', '   ', '😀', '𠀀\r\n\r\n燥😀', 'a\u3000\u3000b\n\n\t𠀀\u2028c\r\n \r\nd',
    '\ud800\n\n😀\udc00', '\r\n\r\n甲', '甲\r\n\r\n',
  ];
  for (const sample of samples) {
    const chars = Array.from(sample);
    const expected = textSpans(sample).paragraphs.map(([start, end], index) => {
      const [coreStart, coreEnd] = core(chars, start, end);
      return { index, start, end, coreStart, coreEnd, text: chars.slice(coreStart, coreEnd).join('') };
    });
    assert.deepEqual(segmentParagraphs(sample), expected, JSON.stringify(sample));
  }
});

test('prevSource/nextSource differentiate context_exact from plain exact in multi-segment manuscripts', () => {
  const repeated = '共鸣效率提高 10%。';
  const source = `开场说明。\n\n${repeated}\n\n结算说明。\n\n${repeated}\n\n尾声说明。`;
  const segs = segmentParagraphs(source);

  const first = confirmTranslationMemoryEntry([], {
    sourceText: repeated,
    targetText: 'Energy Regen +10% (opening context).',
    direction: 'en',
    prevSource: '开场说明。',
    nextSource: '结算说明。',
  });
  const second = confirmTranslationMemoryEntry(first.entries, {
    sourceText: repeated,
    targetText: 'Energy Regen +10% (epilogue context).',
    direction: 'en',
    prevSource: '结算说明。',
    nextSource: '尾声说明。',
  });
  assert.equal(second.status, 'added');

  const activeAtSeg1 = resolveActiveSegment(fresh(source), { kind: 'offset', side: 'source', offset: segs[1].coreStart });
  const hits1 = matchTmLookupIndex(buildTmLookupIndex(second.entries), activeAtSeg1.sourceText, 'en', {
    prevSource: activeAtSeg1.prevSource,
    nextSource: activeAtSeg1.nextSource,
  });
  assert.equal(hits1.length, 2);
  assert.equal(hits1[0].matchKind, TM_MATCH_CONTEXT_EXACT);
  assert.equal(hits1[0].entry.target_text, 'Energy Regen +10% (opening context).');
  assert.equal(hits1[1].matchKind, TM_MATCH_EXACT);

  const activeAtSeg3 = resolveActiveSegment(fresh(source), { kind: 'offset', side: 'source', offset: segs[3].coreStart });
  const hits3 = matchTmLookupIndex(buildTmLookupIndex(second.entries), activeAtSeg3.sourceText, 'en', {
    prevSource: activeAtSeg3.prevSource,
    nextSource: activeAtSeg3.nextSource,
  });
  assert.equal(hits3.length, 2);
  assert.equal(hits3[0].matchKind, TM_MATCH_CONTEXT_EXACT);
  assert.equal(hits3[0].entry.target_text, 'Energy Regen +10% (epilogue context).');
  assert.equal(hits3[1].matchKind, TM_MATCH_EXACT);
});


test('the panel cannot put memory into either an occupied gap or a guessed pairing', () => {
  for (const target of ['A\n\nB\n\nC', 'A\n\nC', 'A\n\nX\n\nC\n\nD']) {
    const d = fresh('甲\n\n乙\n\n丙', target);
    assert.equal(take(d, 1, 'B'), null);
    assert.equal(resolveActiveSegment(d, { kind: 'offset', side: 'target', offset: 3 }).targetOffsetUnaligned, true);
    assert.ok(memorySlots(d).every(s => !s.aligned && !s.targetText));
  }
});

test('confirmed pairs preserve whitespace, scalar offsets, non-BMP text and neighbours', () => {
  const d = confirmed(fresh('甲😀\r\n\r\n乙\r\n\r\n丙', '  A😀\r\n\r\n  B  \r\n\r\nC'));
  const active = resolveActiveSegment(d, { kind: 'offset', side: 'target', offset: 10 });
  assert.equal(active.index, 1);
  assert.equal(active.prevSource, '甲😀');
  assert.equal(active.nextSource, '丙');
  assert.equal(active.targetText, 'B');
  const next = take(d, 1, '𠀀\n\nBeta');
  assert.equal(next.target, '  A😀\r\n\r\n  𠀀\n\nBeta  \r\n\r\nC');
  assert.deepEqual(memorySlots(next).map(s => s.targetText), ['A😀', '𠀀\n\nBeta', 'C']);
  assert.equal(adopt(next, [{ slot: memorySlots(d)[1], text: 'stale' }]), null);
});

test('a saved memory suggestion cannot replace a newly approved occurrence with identical text and id', () => {
  const d = confirmed(fresh('甲\n\n甲', 'A\n\nA'));
  const slot = memorySlots(d)[1];
  const later = { ...d };
  const session = projection(d).session.fork();
  project(later, session, session.request({ op: 'approve', ids: [slot.id], direction: 'zh-en' }));
  assert.equal(memorySlots(later)[1].id, slot.id);
  assert.equal(adopt(later, [{ slot, text: 'earlier suggestion' }]), null);
  assert.equal(adopt(d, [{ slot, text: 'B' }]).draft.target, 'A\n\nB');
});

test('memory edits keep original scalar offsets when target occurrences are reversed', () => {
  const d = fresh('甲\n乙\n甲', 'A\nKeep\nA', [[0, 7, 8], [2, 2, 6], [4, 0, 1]].map(([s, x, y]) => ({
    source: { start: s, end: s + 1 }, target: { start: x, end: y },
  })));
  const [first, , last] = memorySlots(d);
  const choice = { slot: first, text: 'last' };
  assert.equal(adopt(d, [choice, choice]), null);
  const { draft, splices } = adopt(d, [choice, { slot: last, text: '🌙first' }]);
  assert.equal(draft.target, '🌙first\nKeep\nlast');
  assert.deepEqual(splices, [{ start: 0, oldEnd: 1, newEnd: 6 }, { start: 7, oldEnd: 8, newEnd: 11 }]);
  assert.deepEqual(memorySlots(draft).map(r => r.id), memorySlots(d).map(r => r.id));
});

test('inspection matches the selected live delivery, never its identical neighbour or a failed attempt', () => {
  const draft = take(take(fresh('甲\n\n甲'), 0, 'A'), 1, 'A');
  const second = resolveActiveSegment(draft, { kind: 'offset', side: 'source', offset: 3 });
  const term = { zh: '甲', en: 'A', source: '甲', call_indexes: [1] };
  const parts = { [second.receipt]: { ...second, references: {
    items: [term, { ...term, en: 'wrong', call_indexes: [0] }],
    calls: [{ outcome: 'failed' }, { outcome: 'response_received' }],
  } } };
  const inspect = (d, side, start, end, text) =>
    selectionReferences(d, side, { start, end, text }, text, 'en', null, parts);
  assert.deepEqual(inspect(draft, 'source', 3, 4, '甲').items, [term]);
  assert.deepEqual(inspect(draft, 'target', 3, 4, 'A').items, [term]);
  assert.equal(inspect(draft, 'target', 0, 1, 'A'), null);
  assert.equal(inspect(draft, 'target', 1, 4, 'A'), null);
  assert.equal(inspect(take(draft, 1, 'A'), 'target', 3, 4, 'A'), null);
  const session = projection(draft).session.fork();
  const next = fresh('甲\n\n乙', draft.target);
  project(next, session, session.editText('source', 3, 4, '乙'));
  assert.equal(inspect(next, 'target', 3, 4, 'A'), null);
});

test('the memory panel uses only the delivery for this occurrence, even beside an identical pair', () => {
  const both = take(take(fresh('甲\n\n甲'), 0, 'A'), 1, 'A');
  const at = (draft, offset) => resolveActiveSegment(draft, { kind: 'offset', side: 'target', offset });
  const first = { receipt: at(both, 0).receipt };
  const second = at(both, 3);
  assert.ok(second.receipt);
  assert.notEqual(second.receipt, at(both, 0).receipt);
  const session = projection(both).session.fork();
  const draft = fresh('甲\n\n乙', both.target);
  project(draft, session, session.editText('source', 3, 4, '乙'));
  assert.equal(at(draft, 0).receipt, first.receipt);
  assert.equal(at(draft, 3).targetOffsetUnaligned, true);
  assert.equal(resolveActiveSegment(draft, { kind: 'index', index: 1 }).receipt, null);
  assert.equal(draft.target, both.target);

  const parts = { [second.receipt]: second };
  for (const current of [both, draft, both]) {
    const expected = current === both ? [first, second] : [first];
    assert.deepEqual([...liveReferences(current, first, parts)], expected);
    memorySlots(current);
    assert.deepEqual([...liveReferences(current, first, parts)], expected);
  }
  const replaced = take(both, 1, 'A');
  assert.deepEqual([...liveReferences(replaced, second, parts)], []);
});

test('skipping a unit and filling the earlier gap keeps its neighbour even past 64 rows', () => {
  for (const alignments of [[], null]) {
    const d = fresh(Array.from({ length: 100 }, (_, i) => String(i)).join('\n\n'), '', alignments);
    const last = take(d, 99, 'Last');
    const next = take(last, 98, 'Earlier');
    assert.deepEqual(memorySlots(next).slice(-2).map(s => s.targetText), ['Earlier', 'Last']);
    assert.equal(next.alignments, null);
    assert.equal(memorySlots(next).at(-1).id, memorySlots(last).at(-1).id);
    assert.equal(memorySlots(next)[97].targetSpan, null);
  }
});

test('a manual range can run backwards in the other pane and span multiple paragraphs', () => {
  const d = fresh('甲\n\n甲\n\n丙', 'A\n\nB');
  const { session } = projection(d);
  project(d, session, session.request({ op: 'align', action: 'align', pairs: [
    { source: { start: 0, end: 4 }, target: { start: 3, end: 4 } },
    { source: { start: 6, end: 7 }, target: { start: 0, end: 1 } },
  ] }));
  const active = resolveActiveSegment(d, { kind: 'offset', side: 'target', offset: 0 });
  assert.equal(active.sourceText, '丙');
  assert.equal(active.index, 1);
  assert.equal(take(d, 0, 'B2').target, 'A\n\nB2');
  assert.equal(take(d, 1, 'A2').target, 'A2\n\nB');
});

test('structured rows are shifted without moving another row into an empty slot', () => {
  const source = '甲\n\n乙\n\n丙';
  const rows = segmentParagraphs(source).map(({ coreStart: start, coreEnd: end, text }, i) => ({
    source: { start, end, text },
    target: [ { start: 0, end: 1, text: 'A' }, null, { start: 3, end: 4, text: 'C' } ][i],
  }));
  const d = fresh(source, 'A\n\nC', rows);
  const next = take(d, 1, 'B');
  assert.equal(next.target, 'A\n\nB\n\nC');
  assert.deepEqual(memorySlots(next).map(r => r.targetText), ['A', 'B', 'C']);
  assert.equal(take(fresh(source, 'A\n\n?\n\nC', [rows[0], rows[1],
    { ...rows[2], target: { start: 6, end: 7, text: 'C' } }]), 1, 'B'), null);
});
