import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  MAX_V5_WORKFILE_BYTES, REASON_AMBIGUOUS_MENTION, REASON_VALUES, REASON_VALUES_V5, REPORT_V4, REPORT_V5, REVIEW_FEATURE_VALUES,
  SEGMENTATION_VERSIONS_V5, WORKFILE_FORMAT_V4, WORKFILE_FORMAT_V5, parseWorkfile, serializeWorkfile, validReport,
} from '../lib/manuscript.js';
import { GAP_SEGMENTATION_VERSION, SEGMENTATION_VERSION } from '../lib/segmentation.ts';
import {
  REASON_VALUES_V5 as GENERATED_REASONS_V5, REVIEW_FEATURE_VALUES as GENERATED_FEATURES, SEGMENTATION_VERSION_V5_VALUES,
} from '../lib/generated/manuscript-contract.ts';
import { validateJsonSchema } from '../scripts/validate-json-schema.mjs';

const V5_FORMAT = 'wuwaterm-manuscript-v5';
const MAX_V5_BYTES = 46_137_344;
const REFERENCE_REASONS = ['not_a_term', 'ordinary_word', 'no_target_region', 'found_outside_region', 'ambiguous_repeat', 'ambiguous_mention'];
const REVIEW_FEATURES = ['ambiguous-mention-v1'];
const SEGMENTATION_VERSIONS = ['segmentation-v1', 'segmentation-v1-gaps'];

const read = (name, v = 5) => readFileSync(new URL(`../contracts/manuscript-v${v}/${name}`, import.meta.url), 'utf8');
const cases = JSON.parse(read('cases.json'));
const fullSchema = JSON.parse(readFileSync(new URL('../contracts/schemas/manuscript.schema.json', import.meta.url), 'utf8'));
const v4Only = { ...fullSchema, $ref: '#/$defs/ManuscriptV4' };
delete v4Only.oneOf;

// Standalone schemas start at v5. Padding only changes byte limits, checked by the shipped-reader matrix.
for (const version of [5, 6, 7, 8]) {
  test(`v${version}: full, standalone and previous schemas agree with the frozen fixtures`, () => {
    const { valid, invalid, format } = JSON.parse(read('cases.json', version));
    const own = JSON.parse(read('schema.json', version));
    const older = version === 5 ? v4Only : JSON.parse(read('schema.json', version - 1));
    const accepts = (schema, value) => validateJsonSchema(schema, value).valid;
    for (const c of valid) {
      if (c.pad_to_bytes) continue;
      const x = JSON.parse(read(c.file, version));
      assert.equal(accepts(fullSchema, x), true, `${c.file}: full`);
      if (version === 5 && x.format !== format) continue; // v1 and v4 companions
      assert.equal(accepts(own, x), true, c.file);
      assert.equal(accepts(older, x), false, `${c.file}: previous schema`);
      if (version === 5) assert.equal(accepts(older, { ...x, format: WORKFILE_FORMAT_V4 }), false, c.file);
    }
    if (version === 6 || version === 7) for (const c of invalid) {
      if (c.pad_to_bytes) continue;
      const x = JSON.parse(read(c.file, version));
      const readerOnly = c.schema === 'reader-only';
      assert.equal(accepts(fullSchema, x), readerOnly || c.schema === 'full-only', `${c.file}: full`);
      if (version === 7) assert.equal(accepts(own, x), readerOnly, c.file);
    }
    if (version < 8) for (const [key, value] of Object.entries(own.$defs)) assert.deepEqual(value, fullSchema.$defs[key], key);
  });
}

test('b. constants: six reasons, one recorded feature, two segmentation labels, the v4 codes and 44 MiB, the same in code, SPEC and schema', () => {
  const spec = read('SPEC.md');
  const v4cases = JSON.parse(read('cases.json', 4));
  assert.deepEqual(cases.codes, v4cases.codes);
  assert.equal(cases.limits.file_bytes, MAX_V5_BYTES);
  assert.deepEqual([...REASON_VALUES_V5], REFERENCE_REASONS);
  assert.deepEqual([...GENERATED_REASONS_V5], REFERENCE_REASONS);
  assert.deepEqual([...REASON_VALUES_V5], [...REASON_VALUES, REASON_AMBIGUOUS_MENTION]);
  assert.deepEqual([...REVIEW_FEATURE_VALUES], REVIEW_FEATURES);
  assert.deepEqual([...GENERATED_FEATURES], REVIEW_FEATURES);
  assert.deepEqual([...SEGMENTATION_VERSIONS_V5], SEGMENTATION_VERSIONS);
  assert.deepEqual([...SEGMENTATION_VERSION_V5_VALUES], SEGMENTATION_VERSIONS);
  assert.deepEqual([SEGMENTATION_VERSION, GAP_SEGMENTATION_VERSION], SEGMENTATION_VERSIONS);
  assert.equal(WORKFILE_FORMAT_V5, V5_FORMAT);
  assert.equal(MAX_V5_WORKFILE_BYTES, MAX_V5_BYTES);
  for (const token of [...REFERENCE_REASONS, ...REVIEW_FEATURES, ...SEGMENTATION_VERSIONS, V5_FORMAT]) assert.ok(spec.includes(`\`${token}\``), token);
  const used = new Set(cases.invalid.map(c => c.error));
  for (const code of used) assert.ok(cases.codes.includes(code), code);
});

test('v4 rejects v5 content under a v4 label', () => {
  // A v4 label with v5 content: the shipped v4 reader rejects each of the three things v5 adds.
  for (const name of ['invalid-v5-v4-format-ambiguous-document.json', 'invalid-v5-v4-format-ambiguous-segment.json', 'invalid-v5-v4-format-gaps.json', 'invalid-v5-v4-format-review-features.json']) {
    const content = read(name);
    assert.equal(JSON.parse(content).format, WORKFILE_FORMAT_V4, name);
    assert.throws(() => parseWorkfile(content), undefined, name);
    assert.equal(validateJsonSchema(v4Only, JSON.parse(content)).valid, false, `${name}: v4 schema`);
  }
});

test('g. a review report validates its reason against the limits it is read with: ambiguous_mention only under the v5 limits', () => {
  const x = JSON.parse(read('valid-v5-document-ambiguous.json'));
  const { report, source, target } = x.history[0];
  assert.equal(validReport(report, source, target, REPORT_V5), true);
  assert.equal(validReport(report, source, target, REPORT_V4), false);
  assert.equal(report.findings.at(-1).reason, REASON_AMBIGUOUS_MENTION);
});

test('h. the writer records the features of done results, and writes a done result made under other features stale', () => {
  const x = parseWorkfile(read('valid-v5-features-without-ambiguous.json'));
  assert.deepEqual(x.review_features, ['ambiguous-mention-v1']);
  assert.deepEqual(x.segments.map(r => r.status), ['done', 'stale', 'pending']);
  const withFeatures = (r, features, status = r.status) => Object.defineProperty({ ...r, status }, 'features', { value: features, enumerable: false });
  // Two done results made under different feature sets: the file records the union, and the one made without the feature is stale.
  const mixed = [withFeatures(x.segments[0], ['ambiguous-mention-v1']), withFeatures(x.segments[1], [], 'done'), x.segments[2]];
  const written = JSON.parse(serializeWorkfile({ ...x, segments: mixed }));
  assert.equal(written.format, 'wuwaterm-manuscript-v8');
  assert.deepEqual(written.review_features, ['ambiguous-mention-v1']);
  assert.deepEqual(written.segments.map(r => r.status), ['done', 'stale', 'pending']);
  // An unused feature must not make a current result stale.
  const none = [withFeatures(x.segments[0], []), x.segments[1], x.segments[2]];
  const plain = JSON.parse(serializeWorkfile({ ...x, segments: none }));
  assert.deepEqual(plain.review_features, []);
  assert.deepEqual(plain.segments.map(r => r.status), ['done', 'stale', 'pending']);
});
