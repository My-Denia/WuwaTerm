import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  FORMAT_ENVELOPE_KINDS, LANGUAGE_DIRECTIONS_V6, MAX_FORMAT_ENVELOPE_RAW_BYTES, MAX_PROTECTED_PARAGRAPHS, MAX_V6_WORKFILE_BYTES,
  PARAGRAPH_PROTECTION_ORIGINS, WORKFILE_FORMAT_V6, parseWorkfile,
  validFormatEnvelope, validParagraphProtection,
} from '../lib/manuscript.js';
import {
  FORMAT_ENVELOPE_KIND_VALUES, LANGUAGE_DIRECTION_V6_VALUES, PARAGRAPH_PROTECTION_ORIGIN_VALUES,
} from '../lib/generated/manuscript-contract.ts';
import { sourceSlotsSha256, textSha256 } from '../lib/workbench-protection.ts';
import { parseCsv, parseSrt } from '../lib/structured-formats.ts';
const read = name => readFileSync(new URL(`../contracts/manuscript-v6/${name}`, import.meta.url), 'utf8');
const cases = JSON.parse(read('cases.json'));

test('the v6 downgrade companion matches the v5 original', () => {
  const v5 = new URL('../contracts/manuscript-v5/valid-v5-segments-ambiguous.json', import.meta.url);
  assert.equal(read('valid-v5-fits-v6.json'), readFileSync(v5, 'utf8'));
});

test('b. constants: four kinds, two origins, two language pairs and 1 MiB / 512 / 44 MiB, the same in code, SPEC and schema', () => {
  const spec = read('SPEC.md');
  assert.deepEqual([...FORMAT_ENVELOPE_KINDS], cases.kinds);
  assert.deepEqual([...PARAGRAPH_PROTECTION_ORIGINS], cases.origins);
  assert.deepEqual([...LANGUAGE_DIRECTIONS_V6], cases.directions);
  assert.deepEqual([...FORMAT_ENVELOPE_KIND_VALUES], cases.kinds);
  assert.deepEqual([...PARAGRAPH_PROTECTION_ORIGIN_VALUES], cases.origins);
  assert.deepEqual([...LANGUAGE_DIRECTION_V6_VALUES], cases.directions);
  assert.equal(MAX_FORMAT_ENVELOPE_RAW_BYTES, cases.limits.max_format_envelope_raw_bytes);
  assert.equal(MAX_PROTECTED_PARAGRAPHS, cases.limits.max_paragraph_protection);
  assert.equal(MAX_V6_WORKFILE_BYTES, cases.limits.max_workfile_bytes);
  assert.equal(cases.format, WORKFILE_FORMAT_V6);
  for (const token of [WORKFILE_FORMAT_V6, ...cases.kinds, ...cases.origins, ...cases.directions, '1,048,576', '46,137,344']) {
    assert.ok(spec.includes(`\`${token}\``), token);
  }
});

test('a tampered digest still parses so its manuscript can open', async () => {
  for (const c of cases.tampered) {
    const envelope = parseWorkfile(read(c.file)).format_envelope;
    const parsed = envelope.kind === 'csv'
      ? await parseCsv(envelope.raw, 'table.csv', { sourceColIndex: envelope.columns.source, targetColIndex: envelope.columns.target ?? -1 })
      : await parseSrt(envelope.raw);
    const actual = c.check === 'raw_sha256' ? textSha256(envelope.raw) : parsed.envelope.sourceSlotsSha256;
    assert.notEqual(actual, envelope[c.check], c.file);
    assert.equal(validFormatEnvelope(envelope), true, `${c.file}: the container shape is valid`);
  }
});

test('i. duplicate keys in a v6 text are rejected before JSON.parse can hide one, and dangerous keys stay rejected', () => {
  const content = read('valid-v6-srt-bom-crlf.json');
  assert.throws(() => parseWorkfile(`{"format":"wuwaterm-manuscript-v6",${content.slice(1)}`), { code: 'workfile_invalid_content' });
  const escaped = content.replace('"slot_count":', '"slot_count":9,"slot\\u005fcount":');
  assert.throws(() => parseWorkfile(escaped), { code: 'workfile_invalid_content' }, 'an escaped duplicate is the same key');
  const dangerous = content.replace('{"format"', '{"__proto__":{"polluted":true},"format"');
  assert.throws(() => parseWorkfile(dangerous), { code: 'workfile_forbidden_field' });
  assert.equal({}.polluted, undefined);
  // A repeated dangerous key is a forbidden field, not merely a duplicate.
  assert.throws(() => parseWorkfile(content.replace('{"format"', '{"__proto__":{},"__proto__":{},"format"')),
    { code: 'workfile_forbidden_field' });
  // The v6 label first and v5 last must not skip the scan, nor may an escaped \u0036 bypass it.
  assert.throws(() => parseWorkfile(`{"format":"wuwaterm-manuscript-v6","format":"wuwaterm-manuscript-v5",${content.slice(1)}`),
    { code: 'workfile_invalid_content' });
  const escapedV6 = content
    .replace('"wuwaterm-manuscript-v6"', '"wuwaterm-manuscript-v\\u0036"')
    .replace('"slot_count":', '"slot_count":9,"slot_count":');
  assert.throws(() => parseWorkfile(escapedV6), { code: 'workfile_invalid_content' });
  // Depth 16 (the safeTree limit) is legal for the key scanner: the error is the progress check, never too_deep.
  const deep = JSON.parse(content);
  deep.progress.completed = [JSON.parse('['.repeat(14) + ']'.repeat(14))];
  assert.throws(() => parseWorkfile(JSON.stringify(deep)), { code: 'workfile_progress_invalid' });
});

test('j. the envelope and protection validators reject each boundary the SPEC names', () => {
  const envelope = parseWorkfile(read('valid-v6-csv-columns.json')).format_envelope;
  assert.equal(validFormatEnvelope(envelope), true);
  for (const bad of [
    { ...envelope, kind: 'vtt' },
    { ...envelope, raw: `${envelope.raw}\u0000` },
    { ...envelope, raw: `${envelope.raw}\ud800` },
    { ...envelope, raw: `${envelope.raw}\u0001` },
    { ...envelope, raw: 'a'.repeat(MAX_FORMAT_ENVELOPE_RAW_BYTES + 1) },
    { ...envelope, columns: { source: 1, target: 1 } },
    { ...envelope, columns: { source: -1, target: null } },
    { ...envelope, columns: null },
    { ...envelope, slot_count: 0 },
    { ...envelope, slot_count: 513 },
    { ...envelope, raw_sha256: 'A'.repeat(64) },
    { ...envelope, extra: true },
  ]) assert.equal(validFormatEnvelope(bad), false, JSON.stringify(Object.keys(bad)));
  const srt = parseWorkfile(read('valid-v6-srt-bom-crlf.json')).format_envelope;
  assert.equal(validFormatEnvelope(srt), true);
  assert.equal(validFormatEnvelope({ ...srt, columns: { source: 0, target: 1 } }), false, 'srt columns are null');

  const entry = { target_index: 0, target_hash: 'a'.repeat(64), origin: 'manual', source_hash: null, direction: null };
  assert.equal(validParagraphProtection([]), true);
  assert.equal(validParagraphProtection([entry, { ...entry, target_index: 2 }]), true);
  assert.equal(validParagraphProtection([entry, { ...entry, target_index: 2, origin: 'confirmed' }]), false, 'confirmed needs its pair');
  assert.equal(validParagraphProtection([entry, { ...entry, target_index: 2, origin: 'confirmed', source_hash: 'b'.repeat(64), direction: 'zh-en' }]), true);
  assert.equal(validParagraphProtection([entry, { ...entry }]), false, 'strictly ascending');
  assert.equal(validParagraphProtection([{ ...entry, origin: 'imported' }]), false);
  assert.equal(validParagraphProtection([{ ...entry, direction: 'zh-fr' }]), false);
  assert.equal(validParagraphProtection([{ ...entry, extra: 1 }]), false);
  assert.equal(validParagraphProtection(Array.from({ length: 513 }, (_, i) => ({ ...entry, target_index: i }))), false);
  assert.equal(sourceSlotsSha256(['今汐', '声骸']), textSha256('今汐\u0000声骸'));
  assert.throws(() => sourceSlotsSha256(['a\u0000b']), TypeError);
});
