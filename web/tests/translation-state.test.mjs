// `translation_state` (lib/ownership-state.ts), the snapshot a v8 manuscript keeps.
//
// fixtures/translation-state.json is a byte-for-byte copy of contracts/translation-state.json in
// My-Denia/WuwaTerm-Windows at 56d48ad: change it there and copy it again. The driver follows
// tests/test_document_state.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { plan } from '../lib/ownership.ts';
import { decodeState, encodeState } from '../lib/ownership-state.ts';
import { consistent, played } from './helpers/ownership-cases.mjs';

const read = name => JSON.parse(readFileSync(new URL(`./fixtures/${name}`, import.meta.url), 'utf8'));
const contract = read('translation-state.json');
const scenarios = new Map([...read('document-ownership.json').cases, ...contract.cases.filter(item => 'source' in item)]
  .map(item => [item.name, item]));
const dumps = state => JSON.stringify(state);
const decode = (text, doc) => decodeState(JSON.parse(text), doc.source, doc.target);

/** A file holds no source or translation text except where it stands. */
function assertNoDeletedText(state) {
  assert.deepEqual([state.removed_source, state.removed_target], [[], []]);
  const texts = state.units.flatMap(unit => unit.slice(0, 2))
    .concat(state.owners.flatMap(owner => (Array.isArray(owner) ? owner.slice(1, 3) : [])));
  assert.deepEqual(texts.filter(value => typeof value === 'string'), []);
}

for (const item of contract.cases) {
  test(`translation state: ${item.name}`, () => {
    const doc = played(scenarios.get(item.name));
    const inferred = item.inferred ?? false;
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
        assertNoDeletedText(JSON.parse(expected));
      }
    }
  });
}

for (const item of contract.rejected) {
  test(`translation state rejected: ${item.name}`, () => {
    assert.equal(decode(item.state, played(scenarios.get(item.of))), null);
  });
}
