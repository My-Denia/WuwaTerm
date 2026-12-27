import assert from 'node:assert/strict';
import test from 'node:test';
import { Document, edit, plan } from '../lib/ownership.ts';
import { documentOf, setDocument, unalignDraft } from '../lib/draft-ownership.ts';

test('resetting hand pairs keeps rewritten machine source pending when paragraph counts match', () => {
  const source = '甲。\n\n乙。\n\n丙。';
  const target = 'A.\n\nB.\n\nC.';
  const units = [
    { start: 0, end: 6, left: 0, right: 2, drafted: true },
    { start: 8, end: 10, left: 4, right: 10, drafted: true },
  ];
  const doc = edit(Document.seed(source, target, units), 'source', 0, 1, '改');
  const alignments = units.map(({ start, end, left, right }) => ({ source: { start, end }, target: { start: left, end: right } }));
  const before = { source: doc.source, target, alignments };
  const after = { ...before, alignments: null };
  setDocument(before, doc);
  unalignDraft(before, after);
  const pending = plan(doc).pending;
  assert.ok(pending.length);
  assert.deepEqual(plan(documentOf(after)).pending, pending);
});
