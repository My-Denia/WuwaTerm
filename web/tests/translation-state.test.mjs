// `translation_state` (lib/ownership-state.ts), the snapshot a v8 manuscript keeps.
//
// fixtures/translation-state.json is a byte-for-byte copy of contracts/translation-state.json in
// My-Denia/WuwaTerm-Windows at 83687e2: change it there and copy it again. The driver follows
// tests/test_document_state.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { edit, plan } from '../lib/ownership.ts';
import { decodeState, encodeState, STATE_VERSION } from '../lib/ownership-state.ts';
import { consistent, played } from './helpers/ownership-cases.mjs';

const read = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), 'utf8'));
const contract = read('translation-state.json');
const scenarios = new Map([...read('document-ownership.json').cases, ...contract.cases.filter(item => 'source' in item)]
  .map(item => [item.name, item]));
const decode = (text, doc) => decodeState(JSON.parse(text), doc.source, doc.target);
const status = doc => {
  const { document: _document, ...rest } = plan(doc);
  return rest;
};

for (const item of contract.cases) {
  test(`translation state: ${item.name}`, () => {
    const doc = played(scenarios.get(item.name));
    for (const key of ['legacy', 'state', 'file', 'reopened']) {
      if (!item[key]) continue;
      const old = decode(item[key], doc);
      consistent(old);
      const state = encodeState(old, key === 'state');
      assert.equal(state.version, STATE_VERSION);
      const back = decodeState(state, doc.source, doc.target);
      assert.ok(back);
      assert.deepEqual(encodeState(back, key === 'state'), state);
      assert.deepEqual(status(back), status(old));
      assert.equal(new Set(state.units.map(u => u.record.id)).size, state.units.length);
      for (const { record } of encodeState(old, false).units) {
        if ('before' in record) {
          assert.equal(record.before, '');
          assert.equal(record.refs, undefined);
        }
      }
    }
  });
}

for (const item of contract.rejected) {
  test(`translation state rejected: ${item.name}`, () => {
    assert.equal(decode(item.state, played(scenarios.get(item.of))), null);
  });
}

test('a v1 owner cannot authorize overwriting a translation after migration', () => {
  const source = '甲。\n\n乙。';
  const target = 'a.\n\nb.';
  const v1 = {
    version: 1, flags: 0, source: [4, 1, 2, 2], target: [4, 1, 2, 2],
    attrs: [[0], [1, 0], [1, 1]], owners: [0, 1],
    units: [0, 4].map(a => [[a, 2], [a, 2], [a, 2], 0, 1, 1, []]), removed_source: [], removed_target: [],
  };
  const back = decodeState(v1, source, target);
  consistent(back);
  const state = encodeState(back, false);
  assert.equal(state.version, 3);
  assert.equal(plan(back).done.length, 2);
  for (const d of [back, decodeState(state, source, target)]) {
    const found = plan(edit(d, 'source', 1, 1, '新'));
    assert.deepEqual(found.pending, []);
    assert.deepEqual(found.notices.map(n => n.kind), ['rewrite']);
  }
});

test('same length is insufficient to associate a saved manuscript or two occurrences', () => {
  const { source, target, translation_state: state } = JSON.parse(readFileSync(
    new URL('../contracts/manuscript-v8/valid-v8-stable-units.json', import.meta.url), 'utf8'));
  assert.equal(decodeState(state, source.replace('今夜', '明日'), target), null);
  assert.equal(decodeState(state, source, target.toUpperCase()), null);
  for (const corrupt of [
    a => { a.units[1].record.id = a.units[0].record.id; },
    a => { a.units[1].t = a.units[0].t; },
    a => { a.units[0].s[1]--; },
    a => { a.units[1].record.origin = 'omitted'; },
    a => { a.units[0].record.unknown = true; },
    a => { a.orphans = [a.units[1].t]; },
    a => { a.units[0].record.id = ''; },
  ]) {
    const bad = structuredClone(state);
    corrupt(bad);
    assert.equal(decodeState(bad, source, target), null);
  }
});
