// Which text of a manuscript is translated already (lib/ownership.ts).
//
// fixtures/document-ownership.json is a byte-for-byte copy of contracts/document-ownership.json in
// My-Denia/WuwaTerm-Windows at 2f31ee96, the case table of the module this one is a port of. Both sides run the same
// file: change it there and copy it again. The driver below follows tests/test_document_ownership.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { Document, edit, export_alignments, land, mark, plan, realign, replace_pair } from '../lib/ownership.ts';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/document-ownership.json', import.meta.url), 'utf8'));

/** The pieces spell the two texts they index. */
function consistent(doc) {
  assert.equal(doc.src.map(part => part.text).join(''), doc.source);
  assert.equal(doc.tgt.map(part => part.text).join(''), doc.target);
}

for (const item of fixture.cases) {
  test(`ownership case: ${item.name}`, () => {
    let doc = item.reopen ? Document.reopen(item.source, item.target) : Document.seed(item.source, item.target, item.units);
    const undo = [];
    const redo = [];
    let request = 0;
    let sent = '';
    for (const step of item.edits) {
      const { op } = step;
      if (op === 'undo') { redo.push(doc); doc = undo.pop(); continue; }
      if (op === 'redo') { undo.push(doc); doc = redo.pop(); continue; }
      undo.push(doc);
      redo.length = 0;
      if (op === 'mark') {
        request += 1;
        sent = doc.source;
        doc = mark(plan(doc), request);
      } else if (op === 'land') {
        const result = land(doc, request, sent, step.start, step.end, step.text);
        assert.equal(result === null, step.expect_none ?? false);
        if (result === null) break;
        doc = result;
      } else if (op === 'plan') doc = plan(doc).document;
      else if (op === 'edit') doc = edit(doc, step.changes);
      else if (op === 'replace_pair') doc = replace_pair(doc, step.a, step.b, step.x, step.y, step.text);
      else if (op === 'realign') doc = realign(doc, step.alignments);
      else doc = edit(doc, step.side, step.start, step.end, step.text);
      consistent(doc);
    }
    const found = plan(doc);
    consistent(found.document);
    const { alignments, ...expected } = item.expected;
    if (alignments !== undefined) assert.deepEqual(export_alignments(doc), alignments);
    assert.ok(found.pending.every(slot => found.done.every(row => slot.end <= row.start || slot.start >= row.end)));
    assert.deepEqual({
      source: doc.source,
      target: doc.target,
      pending: found.pending,
      notices: found.notices,
      done: found.done,
    }, expected);
  });
}

test('saved alignments keep both sides and reopen as the user\'s own pairs', () => {
  const doc = Document.seed('甲\n乙\n丙', 'a\nc', [
    { start: 0, end: 1, left: 0, right: 1 }, { start: 4, end: 5, left: 2, right: 3 }]);
  const rows = export_alignments(doc);
  assert.deepEqual(rows.map(row => row.source.text), ['甲', '乙', '丙']);
  assert.equal(rows[1].target, null);
  assert.equal(rows[2].target.start, 2);
  const again = plan(Document.reopen(doc.source, doc.target, rows));
  assert.deepEqual(again.pending, plan(doc).pending);
  assert.deepEqual(again.done.map(row => row.origin), ['human', 'human']);
});

test('a segment translated again replaces only its own pair, counted in code points', () => {
  const doc = Document.seed('𠀀\n\n乙', '💠\n\nb', [
    { start: 0, end: 1, left: 0, right: 1 }, { start: 3, end: 4, left: 3, right: 4 }]);
  const next = replace_pair(doc, 0, 1, 0, 1, 'new');
  assert.equal(next.target, 'new\n\nb');
  assert.deepEqual(plan(next).done.map(row => [row.start, row.end, row.target, row.origin]),
    [[0, 1, 'new', 'machine'], [3, 4, 'b', 'machine']]);
});
