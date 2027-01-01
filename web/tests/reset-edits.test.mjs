import assert from 'node:assert/strict';
import test from 'node:test';
import { seed, text } from './helpers/ownership-cases.mjs';
import { openSession } from '../lib/ownership.ts';

test('unlinking just the neighbouring pair keeps the stale machine range pending', () => {
  const source = '甲。\n\n乙。\n\n丙。';
  const target = 'A.\n\nB.\n\nC.';
  const units = [
    { start: 0, end: 6, left: 0, right: 2, drafted: true },
    { start: 8, end: 10, left: 4, right: 10, drafted: true },
  ];
  const doc = seed(source, target, units);
  doc.editText('source', 0, 1, '改');
  const alignments = units.map(({ start, end, left, right }) => ({ source: { start, end }, target: { start: left, end: right } }));
  const pending = doc.plan().pending;
  doc.request({ op: 'align', pairs: [alignments[1]], action: 'release' });
  assert.deepEqual(doc.plan().unresolved, [[8, 10]]);
  assert.equal(text(doc, 'target'), target);
  assert.ok(pending.length);
  assert.deepEqual(doc.plan().pending, pending);
});

test('mixed original ranges keep following edits on their own emoji and CRLF lines', () => {
  const doc = openSession('甲\r\n乙\r\n丙', 'a😀A\r\nb😀B\r\nc😀C', { alignments: null });
  doc.editBatch([
    { start: 0, oldEnd: 1, inserted: '' },
    { start: 2, oldEnd: 3, inserted: '雨' },
    { start: 5, oldEnd: 7, inserted: '' },
    { start: 7, oldEnd: 7, inserted: '风' },
    { start: 12, oldEnd: 13, inserted: '光' },
  ].reverse().map(({ start, oldEnd, inserted }) => ({ side: 'target', start, end: oldEnd, text: inserted })));
  assert.equal(text(doc, 'target'), '😀雨\r\n风B\r\nc😀光');
});
