// Unit tests for diffSplice with editor range hints (lib/ only).
// The incremental segmentInputs/reconcileLong fast path was retired after
// benchmarking full recomputation at <= 16 ms on 3,000-paragraph drafts.
import assert from 'node:assert/strict';
import test from 'node:test';
import { diffSplice } from '../lib/semantic-run.js';

const scalars = text => Array.from(text);
const utf16Of = (text, scalar) => scalars(text).slice(0, scalar).join('').length;

test('diffSplice with a range hint always equals the full scan, valid hint or not', () => {
  const cases = [
    ['abcd', 'abXYd', { fromUtf16: 2, oldToUtf16: 3, newToUtf16: 4 }],
    ['abc', 'abXc', { fromUtf16: 2, oldToUtf16: 2, newToUtf16: 2 }],
    ['中文abc', '中文axc', { fromUtf16: 3, oldToUtf16: 4, newToUtf16: 4 }],
    ['aaaa', 'aa', { fromUtf16: 1, oldToUtf16: 3, newToUtf16: 1 }],
  ];
  for (const [oldText, newText, hint] of cases) {
    assert.deepEqual(diffSplice(oldText, newText, hint), diffSplice(oldText, newText), JSON.stringify(hint));
  }
  const oldText = '😀😀abcXYZdef';
  const newText = '😀😀abcXdef';
  const from = utf16Of(oldText, 6);
  const good = { fromUtf16: from, oldToUtf16: from + 2, newToUtf16: from };
  assert.deepEqual(diffSplice(oldText, newText, good), diffSplice(oldText, newText));
  const split = { ...good, fromUtf16: 1, oldToUtf16: 1 + 2, newToUtf16: 1 };
  assert.deepEqual(diffSplice(oldText, newText, split), diffSplice(oldText, newText));
  for (const bogus of [
    { fromUtf16: 0, oldToUtf16: 1, newToUtf16: 1 },
    { fromUtf16: 3, oldToUtf16: 4, newToUtf16: 4 },
    { fromUtf16: 2, oldToUtf16: 2, newToUtf16: 5 },
    { fromUtf16: 99, oldToUtf16: 99, newToUtf16: 99 },
  ]) {
    assert.deepEqual(diffSplice(oldText, newText, bogus), diffSplice(oldText, newText), JSON.stringify(bogus));
    assert.deepEqual(diffSplice('中文abc', '中文axc', bogus), diffSplice('中文abc', '中文axc'), JSON.stringify(bogus));
  }
  assert.deepEqual(diffSplice('中文abc', '中文axc'), { start: 3, oldEnd: 4, newEnd: 4 });
  assert.deepEqual(diffSplice('😀a', '😀b'), { start: 1, oldEnd: 2, newEnd: 2 });
});
