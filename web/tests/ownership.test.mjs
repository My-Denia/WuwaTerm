// Which text of a manuscript is translated already (lib/ownership.ts).
//
// fixtures/document-ownership.json and contracts/document-ownership.json in My-Denia/WuwaTerm-Windows are the same file,
// byte for byte: a rule is changed on both sides together. The driver below follows tests/test_document_ownership.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { documentRequest } from '../lib/document-plan.ts';
import { decodeState, encodeState } from '../lib/ownership-state.ts';
import { land } from '../lib/ownership.ts';
import { played, seed, text } from './helpers/ownership-cases.mjs';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/document-ownership.json', import.meta.url), 'utf8'));

test('an adjacent translated range supplies context up to the exact start of the pending range', () => {
  const done = [
    { start: 0, end: 2, target: 'Moon', origin: 'human' },
    { start: 3, end: 4, target: 'Wind', origin: 'machine' },
  ];
  const request = documentRequest({
    draft: { source: '月亮星风' }, scope: [{ start: 2, end: 3 }], done, documentMemory: false,
  });
  assert.deepEqual(request.done, [done[0], { start: 3, end: 4, origin: 'machine' }]);
});

for (const item of fixture.cases) {
  test(`ownership case: ${item.name}`, () => {
    const doc = played(item);
    const found = doc.plan();
    assert.equal(doc.info().resumable, !!found.pending.length);
    assert.equal(doc.info().pending, !!(found.pending.length || found.unresolved.length));
    assert.deepEqual(doc.overview(), {
      notices: found.notices, unresolved: found.unresolved.length, proposed: found.proposed.length, omitted: found.omitted.length,
      insert: found.pending.some(p => !p.replace), replace: found.pending.some(p => !!p.replace),
    });
    const { translation_of: spans = [], unresolved = [], proposed = [], omitted = [], ...expected } = item.expected;
    assert.deepEqual(found.unresolved, unresolved);
    assert.deepEqual(found.proposed, proposed);
    assert.deepEqual(found.omitted, omitted);

    for (const [a, b, span] of spans) assert.deepEqual(doc.request({ op: 'translations', ranges: [[a, b]] })[0], span);
    assert.ok(found.pending.every(slot => found.done.every(row => slot.end <= row.start || slot.start >= row.end)));
    assert.deepEqual({
      source: text(doc, 'source'),
      target: text(doc, 'target'),
      pending: found.pending,
      notices: found.notices,
      done: found.done,
    }, expected);
    // What is on screen is what a file keeps: opened again, the same is translated, waits and is asked about.
    for (const draft of [false, true]) {
      const state = encodeState(doc, draft);
      const restored = decodeState(state, text(doc, 'source'), text(doc, 'target'));
      const opened = restored.plan();
      assert.deepEqual(opened, found);
      assert.deepEqual(encodeState(restored, draft), state);
    }
  });
}

for (const item of fixture.decisions) {
  test(`unit decisions: ${item.name}`, () => {
    const doc = played(item);
    assert.equal(text(doc, 'target'), item.target_after);
    assert.deepEqual(doc.request({ op: 'memory' }).map(row => [row.origin, row.target, row.confirmed]), item.units_after);
    assert.deepEqual(doc.request({ op: 'protection' }).map(e => [e.target_index, e.origin]), item.compatibility);
  });
}

test('a segment translated again replaces only its own pair, counted in code points', () => {
  const doc = seed('𠀀\n\n乙', '💠\n\nb', [
    { start: 0, end: 1, left: 0, right: 1 }, { start: 3, end: 4, left: 3, right: 4, drafted: true }]);
  doc.mark([[0, 1]], [0, 1]);
  const next = land(doc, text(doc, 'target'), text(doc, 'source'), 0, 1, 'new');
  assert.equal(next.target, 'new\n\nb');
  assert.deepEqual(doc.plan().done.map(row => [row.start, row.end, row.target, row.origin]),
    [[0, 1, 'new', 'machine'], [3, 4, 'b', 'machine']]);
});

test('identical replies report their own insertion point in scalar coordinates', () => {
  const source = '甲乙';
  const doc = seed(source);
  doc.mark();
  for (const [start, end] of [[-1, 1], [1, 1], [1, 3]]) {
    assert.equal(land(doc, text(doc, 'target'), source, start, end, 'invalid'), null);
  }
  for (let index = 0; index < 2; index++) {
    const result = land(doc, text(doc, 'target'), source, index, index + 1, '🐋');
    assert.equal(result.at, index);
    assert.deepEqual(result.source, [index, index + 1]);
  }
  assert.equal(text(doc, 'target'), '🐋🐋');
});

test('pasting a second occurrence and editing its neighbour undo together', () => {
  const before = seed('甲', 'A', [{ start: 0, end: 1, left: 0, right: 1, drafted: true }]);
  before.editBatch([
    { side: 'target', start: 1, end: 1, text: '\nA', pasted: true },
    { side: 'target', start: 0, end: 1, text: 'B' },
  ]);
  assert.equal(text(before, 'target'), 'B\nA');
  before.undo();
  assert.equal(before.request({ op: 'text', side: 'target' }), 'A');
  assert.equal(before.plan().done[0].origin, 'machine');
  before.redo();
  assert.equal(before.request({ op: 'text', side: 'target' }), 'B\nA');
  before.free();
});
