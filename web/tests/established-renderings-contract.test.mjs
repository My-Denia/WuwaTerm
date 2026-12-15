// Shared `established-renderings-v1` contract: Web's `extractEstablishedRenderings`
// must reproduce Core's `wuwaterm.document_anchor.extract_established_renderings`
// on every fixture case exactly, and the 6-pair anchor bound must match Core's
// `build_document_anchor` bound.
//
// Fixture provenance: vendored byte-identical copy of
// `My-Denia/WuwaTerm:contracts/established-renderings-v1.json` at Core commit
// 9f8b1362928f86b134f18d9bbcc58f937101982d (sha256
// 43e69c6d83e36827448eed76598317c177ea0477b98f860be2de7ce0a0e99e94), stored at
// `tests/fixtures/established-renderings-v1.json`. It is vendored rather than
// read from the pinned backend checkout because Web CI's contract job pins
// Core v0.24.0 (`contracts/backend-ref.txt` = f48597a...), which predates the
// fixture; flipping that release pin to the unreleased 9f8b1362 would break
// the Web v0.13.0 / Core v0.24.0 release pairing. When the pin catches up,
// `tests/contracts/established-renderings.test.mjs` cross-checks this copy
// against the backend checkout's own fixture.
//
// Adapter mapping from Core's pure function to Web's production shapes:
// - `official_pairs` -> verified `promptReferences` (kind
//   `dictionary_reference`): Web's presence-checked channel, mirroring Core's
//   "both sides present or dropped" rule. Web's unconditional `explicit`
//   option is human-confirmed choices aggregated across segments, not a
//   per-segment verified pair, so it is not the equivalent channel.
// - `already_established` -> a prior completed segment establishing the pair,
//   asserted by subtraction: output(prior + current) minus output(prior) is
//   the NEW harvest, which is what Core's `expected` means under
//   `already_established`. Web production aggregates all completed segments in
//   one call with internal first-wins, so there is no separate input channel.
// - `bounded_expected` -> Web's extractor already caps at 6 pairs (Core's raw
//   extractor does not), so extractor output must equal `bounded_expected`;
//   the anchor cap is additionally asserted through `extractDocumentAnchor`
//   fed with the raw `expected` pairs, mirroring Core's
//   `build_document_anchor` check.
// - Direction is inferred from the target side's majority script (Latin
//   letters vs Han), matching how a manuscript direction is chosen; the
//   bracket cases are direction-agnostic by design.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  extractDocumentAnchor,
  extractEstablishedRenderings,
} from '../lib/document-anchor.ts';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/established-renderings-v1.json', import.meta.url), 'utf8'));

const toPayloads = pairs => pairs.map(([source, target]) => ({ source, target }));

function directionFor(case_) {
  const latin = (case_.target_text.match(/[A-Za-z]/g) ?? []).length;
  const han = (case_.target_text.match(/[\u4e00-\u9fff]/g) ?? []).length;
  return latin >= han ? 'en' : 'zh';
}

function verifiedRefs(pairs, direction) {
  return pairs.map(([source, target]) => ({
    kind: 'dictionary_reference',
    source,
    zh: direction === 'en' ? source : target,
    en: direction === 'en' ? target : source,
  }));
}

test('vendored fixture is the 20-case established-renderings-v1 snapshot shape', () => {
  assert.equal(fixture.version, 'established-renderings-v1');
  assert.equal(fixture.function, 'wuwaterm.document_anchor.extract_established_renderings');
  assert.equal(fixture.cases.length, 20);
  const names = fixture.cases.map(case_ => case_.name);
  assert.equal(new Set(names).size, names.length);
  for (const case_ of fixture.cases) {
    assert.ok(case_.source_text && case_.target_text, case_.name);
    assert.ok(case_.description, case_.name);
    assert.ok(Array.isArray(case_.expected), case_.name);
  }
});

for (const case_ of fixture.cases) {
  test(`established-renderings case ${case_.name}`, async () => {
    const direction = directionFor(case_);
    const priorSegments = (case_.already_established ?? []).map(([source, target]) => ({
      source,
      target,
      promptReferences: verifiedRefs([[source, target]], direction),
    }));
    const segment = {
      source: case_.source_text,
      target: case_.target_text,
      promptReferences: verifiedRefs(case_.official_pairs ?? [], direction),
    };
    const got = (await extractEstablishedRenderings([...priorSegments, segment], { direction }))
      .map(pair => [pair.source, pair.target]);

    if (priorSegments.length > 0) {
      const before = new Set(
        (await extractEstablishedRenderings(priorSegments, { direction }))
          .map(pair => JSON.stringify([pair.source, pair.target])),
      );
      const newlyEstablished = got.filter(pair => !before.has(JSON.stringify(pair)));
      assert.deepEqual(newlyEstablished, case_.expected, case_.name);
    } else if ('bounded_expected' in case_) {
      assert.deepEqual(got, case_.bounded_expected, case_.name);
    } else {
      assert.deepEqual(got, case_.expected, case_.name);
    }

    if ('bounded_expected' in case_) {
      const anchor = extractDocumentAnchor(
        [case_.source_text, '当前段落'],
        1,
        toPayloads(case_.expected),
      );
      assert.deepEqual(anchor?.established_renderings, toPayloads(case_.bounded_expected), case_.name);
      assert.equal(anchor?.established_renderings?.length, 6, case_.name);
    }
  });
}
