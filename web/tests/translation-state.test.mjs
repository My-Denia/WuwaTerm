// `translation_state` (lib/ownership-state.ts), the snapshot a v8 manuscript keeps.
//
// fixtures/translation-state.json is a byte-for-byte copy of contracts/translation-state.json in
// My-Denia/WuwaTerm-Windows at 83687e2: change it there and copy it again. The driver follows
// tests/test_document_state.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { Document, edit, plan } from '../lib/ownership.ts';
import { decodeState, encodeState, STATE_VERSION } from '../lib/ownership-state.ts';
import { consistent, played } from './helpers/ownership-cases.mjs';

const read = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), 'utf8'));
const contract = read('translation-state.json');
const scenarios = new Map([...read('document-ownership.json').cases, ...contract.cases.filter(item => 'source' in item)]
  .map(item => [item.name, item]));
const dumps = state => JSON.stringify(state);
const decode = (text, doc) => decodeState(JSON.parse(text), doc.source, doc.target);

/** A file holds no source or translation text that the document does not say. */
function assertNoDeletedText(state, doc) {
  assert.deepEqual([state.removed_source, state.removed_target], [[], []]);
  const words = text => text.replace(/[\t\n\v\f\r \x1c-\x1f\x85\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/g, '');
  for (const [side, body] of [[0, doc.source], [1, doc.target]]) {
    const texts = state.units.map(unit => unit[side])
      .concat(state.owners.flatMap(owner => (Array.isArray(owner) ? [owner[side + 1]] : [])));
    const said = words(body);
    for (const value of texts) {
      if (typeof value !== 'string') continue;
      for (const line of value.split(/\r\n|\r|\n/)) assert.ok(said.includes(words(line)));
    }
  }
}

for (const item of contract.cases) {
  test(`translation state: ${item.name}`, () => {
    const doc = played(scenarios.get(item.name));
    const inferred = item.inferred ?? false;
    if (item.legacy) assert.equal(dumps(encodeState(decode(item.legacy, doc).document)), item.state);
    for (const [draft, expected] of [[true, item.state], [false, item.file ?? item.state]]) {
      assert.equal(dumps(encodeState(doc, inferred, draft)), expected);
      const back = decode(expected, doc);
      consistent(back.document);
      assert.equal(back.inferred, inferred);
      assert.equal(dumps(encodeState(back.document, back.inferred, draft)), expected);
      const [was, now] = [plan(doc), plan(back.document)];
      assert.deepEqual([now.pending, now.done, now.notices], [was.pending, was.done, was.notices]);
      if (!draft) {
        const recovered = encodeState(back.document, back.inferred);
        assert.equal(dumps(recovered), item.reopened ?? expected);
        const again = decodeState(recovered, doc.source, doc.target);
        assert.equal(dumps(encodeState(again.document, back.inferred, false)), expected);
        assertNoDeletedText(JSON.parse(expected), doc);
      }
    }
  });
}

for (const item of contract.rejected) {
  test(`translation state rejected: ${item.name}`, () => {
    assert.equal(decode(item.state, played(scenarios.get(item.of))), null);
  });
}

test('version 1 state keeps progress and unit baselines, clears owner baselines, and never auto-replaces', () => {
  const source = '甲。\n\n乙。';
  const target = 'a.\n\nb.';
  const v2 = encodeState(Document.seed(source, target, [
    { start: 0, end: 2, left: 0, right: 2, drafted: true },
    { start: 4, end: 6, left: 4, right: 6, drafted: true },
  ]), false, false);
  assert.equal(v2.version, STATE_VERSION);
  assert.equal(STATE_VERSION, 2);
  const back = decodeState({ ...v2, version: 1 }, source, target);
  assert.ok(back);
  assert.equal(back.inferred, false);
  consistent(back.document);
  for (const part of back.document.src) {
    for (const owner of part.owners) {
      assert.equal(owner.baseline, null);
      assert.notEqual(owner.unit.baseline, null);
    }
  }
  const found = plan(edit(back.document, 'source', 1, 1, '新'));
  assert.deepEqual(found.pending, []);
  assert.deepEqual(found.notices.map(n => n.kind), ['rewrite']);
  const upgraded = encodeState(back.document, false, false);
  assert.equal(upgraded.version, 2);
  const again = decodeState(upgraded, source, target);
  assert.ok(again);
  assert.deepEqual(plan(edit(again.document, 'source', 1, 1, '新')).pending, []);
});
