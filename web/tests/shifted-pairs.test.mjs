// A paragraph is confirmed, replaced or translated again only with its own translation, also when the paragraph counts agree
// although the texts have moved against each other.
import assert from 'node:assert/strict';
import test from 'node:test';
import { project } from '../lib/draft-ownership.ts';
import { memorySlots, describeTmSegmentAlignment, resolveActiveSegment, segmentParagraphs } from '../lib/tm-segment.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { buildSegmentStatusRows } from '../lib/workbench-segment-filter.ts';
import { documentRoute } from './helpers/document-fake.mjs';

const SOURCE = '甲一。\n甲二。\n甲三。\n\n乙。\n\n丙。\n\n丁。';
const TARGET = 'A1.\nA2.\nA3.\n\nB.\n\nC.\n\nD. Dee.';

/** A manuscript this page translated. What it asks for after that comes back as `Anew.` */
async function translated(source = SOURCE, target = TARGET, reply = () => 'Anew.') {
  const { streamPost, calls } = documentRoute(reply);
  const doc = createWorkbenchController({ initialMode: 'manuscript', streamPost, initialCapabilities: ['document-translation-v1'] });
  doc.editText('source', source);
  // One reported reply per occurrence. A whole-document reply would not
  // certify the same boundaries even with the same paragraph count.
  const targets = segmentParagraphs(target);
  const units = segmentParagraphs(source).map((s, i) => ({
    start: s.coreStart, end: s.coreEnd, left: targets[i].coreStart, right: targets[i].coreEnd, drafted: true,
  }));
  doc.editText('target', target);
  const session = doc.session;
  project(doc.getSnapshot().draft, session, session.request({ op: 'replace_target', target, units }));
  return { doc, calls };
}
const draftOf = doc => doc.getSnapshot().draft;
/** The person makes the first `text` of a side read `next`: typed over it, or before or after it when it stays. */
function type(doc, side, text, next) {
  const base = draftOf(doc)[side];
  const at = base.indexOf(text);
  assert.ok(at >= 0, `${text} in ${base}`);
  const [from, to, insert] = next.endsWith(text) ? [at, at, next.slice(0, next.length - text.length)]
    : next.startsWith(text) ? [at + text.length, at + text.length, next.slice(text.length)] : [at, at + text.length, next];
  doc.editText(side, base.slice(0, from) + insert + base.slice(to), { typed: { base, ranges: [{ from, to, insert }], hand: true }, coalesce: false });
}
const source = (text, insert) => doc => type(doc, 'source', text, insert);
const target = (text, insert) => doc => type(doc, 'target', text, insert);
const span = ({ coreStart, coreEnd, text }) => ({ start: coreStart, end: coreEnd, text });
const align = (i, j) => doc => {
  const { source: a, target: b } = draftOf(doc);
  assert.ok(doc.recordAlignment(span(segmentParagraphs(a)[i]), span(segmentParagraphs(b)[j])));
};
/** Pairs a part of the source with a part of the translation. */
const pair = (...texts) => doc => {
  const [a, b] = ['source', 'target'].map((side, i) => ({ start: draftOf(doc)[side].indexOf(texts[i]), text: texts[i] }));
  assert.ok(doc.recordAlignment({ ...a, end: a.start + a.text.length }, { ...b, end: b.start + b.text.length }));
};
const pasted = doc => { for (const [side, text] of [['target', ''], ['source', ''], ['source', SOURCE], ['target', TARGET]]) doc.editText(side, text); };
const reset = doc => doc.undo();
const firstToEnd = [target('A1.\nA2.\nA3.\n\n', ''), target('Dee.', 'Dee.\n\nA1.\nA2.\nA3.')];

const WAIT = 'untranslated';
const APART = 'alignment_ambiguous';
const PARTLY = 'partly_translated';
const cases = [
  // The edits, then what each source paragraph can be confirmed with, or why it can not.
  ['untouched', [], ['A1.\nA2.\nA3.', 'B.', 'C.', 'D. Dee.']],
  ['words changed on both sides', [target('B.', 'Bee.'), source('丙。', '丙改。')], ['A1.\nA2.\nA3.', 'Bee.', PARTLY, 'D. Dee.']],
  ['a translation rewritten, and one deleted and written again', [target('B.', 'Quite another.'), target('C.\n\n', ''), target('D.', 'Sea.\n\nD.')],
    ['A1.\nA2.\nA3.', 'Quite another.', APART, 'D. Dee.']],
  ['its lines joined and cut inside a paragraph', [target('A1.\nA2.', 'A1. A2.'), source('甲三。', '甲\n三。')], ['A1. A2.\nA3.', 'B.', 'C.', 'D. Dee.']],
  ['cut in the same place, and a paragraph added, on both sides', [source('甲二。\n', '甲二。\n\n'), target('A2.\n', 'A2.\n\n'), source('丁。', '丁。\n\n戊。'), target('Dee.', 'Dee.\n\nE.')],
    ['A1.\nA2.\n\nA3.', 'B.', 'C.', 'D. Dee.', APART]],

  ['a translation moved', firstToEnd, [WAIT, 'B.', 'C.', 'D. Dee.']],
  ['two translations joined, another cut', [target('B.\n\nC.', 'B. C.'), target('A2.\nA3.', 'A2.\n\nA3.')], ['A1.\nA2.\n\nA3.', APART, APART, 'D. Dee.']],
  ['a paragraph dropped from the source and one added', [source('甲一。\n甲二。\n甲三。\n\n', ''), source('丁。', '丁。\n\n戊。')], ['B.', 'C.', 'D. Dee.', WAIT]],
  ['a line cut over two paragraphs, two others joined', [target('D. Dee.', 'D.\n\nDee.'), target('B.\n\nC.', 'B. C.')], ['A1.\nA2.\nA3.', APART, APART, 'D.\n\nDee.']],
  ['a line deleted from the source only', [source('甲二。\n', '')], [APART, 'B.', 'C.', 'D. Dee.']],
  ['… and its translation joined to the line before', [source('甲二。\n', ''), target('A1.\nA2.', 'A1. A2.')], [APART, 'B.', 'C.', 'D. Dee.']],
  ['one source paragraph left of four', [source('\n\n乙。\n\n丙。\n\n丁。', '')], ['A1.\nA2.\nA3.']],
  ['one source paragraph, and a paragraph that translates nothing', [source('\n\n乙。\n\n丙。\n\n丁。', ''), target('\n\nB.\n\nC.\n\nD. Dee.', ''), target('A3.', 'A3.\n\nA note.')], ['A1.\nA2.\nA3.']],
  ['a line of the translation in the next paragraph', [target('A3.\n\n', ''), target('B.', '\nA3.\nB.')], [APART, 'B.', 'C.', 'D. Dee.']],
  ['a line that waits for its translation', [source('乙。', '乙。\n乙二。')], ['A1.\nA2.\nA3.', 'B.', WAIT, 'C.', 'D. Dee.']],

  ['a moved translation, paired by hand', [...firstToEnd, align(0, 3)], ['A1.\nA2.\nA3.', 'B.', 'C.', 'D. Dee.']],
  ['… and that pair dropped again', [...firstToEnd, align(0, 3), reset], [WAIT, 'B.', 'C.', 'D. Dee.']],
  ['a waiting line said to be translated, and the pair dropped', [source('乙。', '乙。\n乙二。'), align(1, 1), reset], ['A1.\nA2.\nA3.', 'B.', WAIT, 'C.', 'D. Dee.']],
  ['a wrong pair by hand, then the right ones, dropped again', [align(0, 1), reset, align(0, 0), align(1, 1), reset], ['A1.\nA2.\nA3.', 'B.', 'C.', 'D. Dee.']],
  ['paired by hand with the translation of another among its own', [pasted, target('\n\nD. Dee.', ''), target('A2.', 'A2.\nD. Dee.'), align(0, 0)],
    ['A1.\nA2.\nD. Dee.\nA3.', APART, APART, APART]],
  ['another translation moved into a pair made by hand', [align(0, 0), target('\n\nD. Dee.', ''), target('A1.', 'A1.\n\nD. Dee.\n')], [APART, 'B.', 'C.', WAIT]],
  ['joined with the next one after it was paired by hand, and that one changed', [align(0, 0), target('A3.\n\nB.', 'A3. B.'), target('B.', 'Bee.')], [APART, APART, 'C.', 'D. Dee.']],
  ['… and the source of that one moved into the pair', [align(0, 0), target('A3.\n\nB.', 'A3. B.'), source('乙。\n\n', ''), source('甲二。', '甲二。\n乙。')],
    [APART, 'C.', 'D. Dee.']],
  ['a line moved out of a pair made by hand, then another pair made', [align(0, 0), target('A1.\n', ''), target('B.', 'B.\nA1.'), align(2, 2)],
    [APART, 'B.', 'C.', 'D. Dee.']],
  ['two pairs made by hand in one paragraph, the second also over a paragraph that translates nothing', [
    target('C.\n\nD. Dee.', 'C.\nD. Dee.'), pair('丙。', 'C.'), pair('丁。', 'D. Dee.'), target('Dee.', '\n\nA note.\n\nDee.'), target('\n\nDee.', ''),
  ], ['A1.\nA2.\nA3.', 'B.', 'C.', APART]],
];

for (const [name, edits, offered] of cases) {
  test(`confirmed and replaced only with its own translation: ${name}`, async () => {
    const { doc } = await translated();
    for (const edit of edits) edit(doc);
    const draft = draftOf(doc);
    const baseTarget = draft.target;
    const rows = buildSegmentStatusRows({ draft });
    const refused = text => text === APART || text === PARTLY || text === WAIT;
    assert.deepEqual(rows.map(row => (row.confirmable ? row.targetText : null)), offered.map(text => (refused(text) ? null : text)), 'the list');
    offered.forEach((text, i) => {
      if (refused(text)) assert.equal(rows[i].eligibleForBatchConfirm, false, `batch, paragraph ${i}`);
      const at = { kind: 'offset', side: 'source', offset: rows[i].sourceSpan.start };
      const active = resolveActiveSegment(draftOf(doc), at);
      const { status } = describeTmSegmentAlignment(active);
      if (text === WAIT) assert.deepEqual([active.targetText, active.hasAlignedTarget, status], ['', false, 'ok']);
      else if (refused(text)) assert.equal(status, text, `the panel, paragraph ${i}`);
      else assert.equal(active.targetText, text, `the panel, paragraph ${i}`);
      const applied = doc.applyMemorySuggestion(i, 'Taken.');
      if (text === APART || text === PARTLY) {
        assert.equal(applied, false, `taking a memory entry, paragraph ${i}`);
        assert.equal(draftOf(doc).target, baseTarget);
      } else if (text === WAIT) {
        assert.ok(applied);
        assert.equal(resolveActiveSegment(draftOf(doc), at).targetText, 'Taken.');
        doc.undo();
      } else {
        const [from, to] = [rows[i].targetSpan.start, rows[i].targetSpan.end];
        assert.equal(draftOf(doc).target, `${baseTarget.slice(0, from)}Taken.${baseTarget.slice(to)}`);
        doc.undo();
      }
    });
    doc.dispose();
  });
}

test('one part is translated again only in place of its own translation', async () => {
  const [S, T] = [
    ['甲', '乙', '丙'].map(x => `${x}一。\n${`${x}的一句话。`.repeat(200)}`),
    ['A', 'B', 'C'].map(x => `${x}1.\n${x}${' and more words'.repeat(60)}.`),
  ];
  const short = target => target.replaceAll(' and more words', '');
  const [text, translation] = [S.join('\n\n'), T.join('\n\n')];
  const toEnd = [target(`${T[0]}\n\n`, ''), target(T[2], `${T[2]}\n\n${T[0]}`)];
  for (const [name, edits, part, result] of [
    ['untouched', [], '乙一。', [T[0], 'Anew.', T[2]]],
    ['a line of its source deleted', [source('乙一。\n', '')], '乙的', null],
    ['a translation moved', toEnd, '甲一。', null],
    ['a moved translation, paired by hand', [...toEnd, align(0, 2)], '甲一。', [T[1], T[2], 'Anew.']],
    ['a long paragraph cut into parts, a line of its translation joined and another cut', [
      source('\n\n乙一。', '\n乙一。'), target('\n\nB1.', '\nB1.'), target('B1.\n', 'B1. '), target('A and more', 'A and more\nand more'),
    ], '乙的', null],
    ['a line of another translation moved into a pair made by hand', [align(1, 1), target('C1.\n', ''), target('B1.', 'Bee.\nC1.')], '乙一。', null],
  ]) {
    const { doc, calls } = await translated(text, translation);
    for (const edit of edits) edit(doc);
    const before = draftOf(doc).target;
    const sent = calls.length;
    const view = name === 'a moved translation, paired by hand' ? memorySlots(draftOf(doc))[0]
      : doc.host.viewsFor().items.find(({ pair, sCore }) => pair.status === 'ready' && sCore.startsWith(part));
    if (!result && view) assert.equal(doc.retranslationNeedsConfirm(view), false, `${name}: no question before a refusal`);
    await doc.translatePair(view);
    assert.equal(short(draftOf(doc).target), short(result?.join('\n\n') ?? before), name);
    assert.equal(calls.length, sent + (result ? 1 : 0), name);
    if (view) assert.equal(doc.getSnapshot().notice, result ? 'sem:retranslated' : 'sem:segmentApart', name);
    doc.dispose();
  }
});

test('a delayed retranslation follows the second copy on both sides and stops on a new edit there', async t => {
  for (const which of ['elsewhere', 'target', 'source', 'paste-target', 'paste-source', 'undo']) {
    const started = Promise.withResolvers();
    const response = Promise.withResolvers();
    const { doc, calls } = await translated('今汐到了。\n\n今汐到了。', 'Jinhsi came.\n\nJinhsi came.', () => {
      started.resolve();
      return response.promise;
    });
    t.after(() => doc.dispose());
    const run = doc.translatePair(memorySlots(draftOf(doc))[1]);
    await started.promise;
    if (which === 'elsewhere') {
      source('今汐', '第一位玩家')(doc);
      target('Jinhsi', 'A visitor 🌙')(doc);
    } else if (which === 'undo') {
      doc.undo();
    } else {
      const side = which.endsWith('target') ? 'target' : 'source';
      const base = draftOf(doc)[side];
      const from = base.lastIndexOf('\n') + 2;
      const to = from + 2;
      const insert = which.startsWith('paste') ? base.slice(from, to) : 'NEW';
      doc.editText(side, base.slice(0, from) + insert + base.slice(to), {
        typed: { base, ranges: [{ from, to, insert }], pasted: true },
      });
    }
    const current = draftOf(doc);
    assert.equal(calls[0].signal.aborted, which !== 'elsewhere', which);
    response.resolve('Later reply.');
    await run;
    assert.equal(calls.length, 1);
    if (which === 'elsewhere') {
      assert.equal(draftOf(doc).target, 'A visitor 🌙 came.\n\nLater reply.');
      assert.equal(doc.getSnapshot().notice, 'sem:retranslated');
      doc.undo();
      assert.equal(draftOf(doc).target, current.target);
    } else {
      assert.equal(draftOf(doc), current, which);
    }
  }
});

test('retry follows the chosen occurrence, including identical sentences in different manuscripts', async t => {
  const calls = [];
  const doc = createWorkbenchController({
    initialMode: 'manuscript', initialCapabilities: ['document-translation-v1'],
    streamPost: async (_, body, { run }) => {
      calls.push([body.scope[0].start, run]);
      throw new Error('dropped before receipt');
    },
  });
  t.after(() => doc.dispose());
  doc.editText('source', '甲。\n\n甲。');
  doc.editText('target', 'One.\n\nTwo.');
  const units = () => memorySlots(draftOf(doc));
  await doc.translatePair(units()[0]);
  assert.equal(calls.length, 0, 'an unconfirmed target is not vacant');
  assert.ok(doc.confirmOrder(draftOf(doc)));
  const first = units()[0];
  for (const slot of [first, units()[1], first]) await doc.translatePair(slot);
  assert.deepEqual(calls.map(([a]) => a), [0, 4, 0]);
  assert.ok(calls[0][1]);
  assert.equal(calls[2][1], calls[0][1]);
  assert.notEqual(calls[1][1], calls[0][1]);
  doc.editText('source', '甲。\n\n乙。');
  await doc.translatePair(units()[0]);
  assert.equal(calls.length, 4);
  assert.equal(calls[3][1], calls[0][1], 'only the other occurrence changed');
  doc.editText('target', 'First.\n\nTwo.');
  await doc.translatePair(units()[0]);
  assert.notEqual(calls[4][1], calls[0][1], 'the selected passage now has a different target');
  doc.replaceWithText('甲。\n\n甲。');
  doc.editText('target', 'One.\n\nTwo.');
  assert.ok(doc.confirmOrder(draftOf(doc)));
  await doc.translatePair(units()[0]);
  assert.notEqual(calls[5][1], calls[0][1], 'new manuscript, identical text on both sides');
});
