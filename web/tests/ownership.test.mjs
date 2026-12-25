// Which text of a manuscript is translated already (lib/ownership.ts).
//
// fixtures/document-ownership.json is a byte-for-byte copy of contracts/document-ownership.json in
// My-Denia/WuwaTerm-Windows at 83687e2 (PR 165 + done-context fix), the case table of the module this one is a port of. Both sides
// run the same file: change it there and copy it again. The driver below follows tests/test_document_ownership.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { Document, plan, replace_pair, translation_of } from '../lib/ownership.ts';
import { consistent, played } from './helpers/ownership-cases.mjs';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/document-ownership.json', import.meta.url), 'utf8'));

for (const item of fixture.cases) {
  test(`ownership case: ${item.name}`, () => {
    const doc = played(item);
    const found = plan(doc);
    consistent(found.document);
    const { translation_of: spans = [], ...expected } = item.expected;
    for (const [a, b, span] of spans) assert.deepEqual(translation_of(doc, a, b), span);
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

test('a segment translated again replaces only its own pair, counted in code points', () => {
  const doc = Document.seed('𠀀\n\n乙', '💠\n\nb', [
    { start: 0, end: 1, left: 0, right: 1 }, { start: 3, end: 4, left: 3, right: 4 }]);
  const next = replace_pair(doc, 0, 1, 0, 1, 'new');
  assert.equal(next.target, 'new\n\nb');
  assert.deepEqual(plan(next).done.map(row => [row.start, row.end, row.target, row.origin]),
    [[0, 1, 'new', 'machine'], [3, 4, 'b', 'machine']]);
});
