import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';
import { parseWorkfile as parseWeb045 } from './legacy/web-0.4.5/manuscript.js';
import {
  ENTITY_PROFILE_PRONOUNS, MAX_ENTITY_PROFILE_ADDRESS_SCALARS, MAX_ENTITY_PROFILE_NAME_SCALARS,
  MAX_ENTITY_PROFILE_RENDERING_SCALARS, MAX_ENTITY_PROFILE_SCALARS, MAX_ENTITY_PROFILES, MAX_V7_WORKFILE_BYTES,
  WORKFILE_FORMAT_V6, WORKFILE_FORMAT_V7, canonicalManuscript, entityProfileNameKey, parseWorkfile, serializeWorkfile,
  validEntityProfiles,
} from '../lib/manuscript.js';
import { ENTITY_PROFILE_PRONOUN_VALUES } from '../lib/generated/manuscript-contract.ts';
import { buildFixtures } from '../scripts/build-manuscript-v7-fixtures.mjs';
import { padContent } from '../scripts/build-manuscript-v3-fixtures.mjs';
import { validateJsonSchema } from '../scripts/validate-json-schema.mjs';

// contracts/manuscript-v7/SPEC.md: the shared fixtures, their generator, the shipped reader and writer, the frozen Web 0.4.5
// reader that stands for every older client, both JSON Schemas, and the unchanged v1-v6 canonicals.

const dir = new URL('../contracts/manuscript-v7/', import.meta.url);
const root = new URL('../', import.meta.url);
const read = name => readFileSync(new URL(name, dir), 'utf8');
const cases = JSON.parse(read('cases.json'));
const contentOf = c => (c.pad_to_bytes ? padContent(read(c.file), c.pad_to_bytes) : read(c.file));
const codeOf = (parse, content) => { try { parse(content); return null; } catch (error) { return error.code; } };
const fullSchema = JSON.parse(readFileSync(new URL('contracts/schemas/manuscript.schema.json', root), 'utf8'));
const v7Schema = JSON.parse(read('schema.json'));
const v6Schema = JSON.parse(readFileSync(new URL('contracts/manuscript-v6/schema.json', root), 'utf8'));
const small = c => !c.pad_to_bytes || c.pad_to_bytes <= 2 * 1_048_576;
const profile = (name, rest = {}) => ({ name, rendering: '', pronoun: '', address: '', ...rest });

test('a. the generator output equals the committed bytes and cases.json indexes every fixture once', () => {
  const files = buildFixtures();
  for (const [name, content] of files) assert.equal(read(name), content, name);
  const onDisk = readdirSync(dir).filter(n => n.endsWith('.json') && !['cases.json', 'schema.json'].includes(n)).sort();
  const listed = [...cases.valid, ...cases.invalid].filter(c => !c.pad_to_bytes).map(c => c.file).sort();
  // The canonical downgrades are companions, not v7 cases of their own.
  const companions = ['valid-v5-fits-v7.json', 'valid-v6-fits-v7.json'];
  assert.deepEqual(listed.filter(n => !companions.includes(n)), onDisk.filter(n => !companions.includes(n)));
  for (const c of cases.valid) assert.ok(onDisk.includes(c.canonical), `${c.file}: canonical ${c.canonical}`);
});

test('b. constants: six profiles, 180/60/60/24 scalars, five pronouns and 44 MiB, the same in code, SPEC and schema', () => {
  const spec = read('SPEC.md');
  assert.equal(cases.format, WORKFILE_FORMAT_V7);
  assert.equal(MAX_V7_WORKFILE_BYTES, cases.limits.max_workfile_bytes);
  assert.equal(MAX_ENTITY_PROFILES, cases.limits.max_entity_profiles);
  assert.equal(MAX_ENTITY_PROFILE_SCALARS, cases.limits.max_entity_profile_scalars);
  assert.equal(MAX_ENTITY_PROFILE_NAME_SCALARS, cases.limits.max_name_scalars);
  assert.equal(MAX_ENTITY_PROFILE_RENDERING_SCALARS, cases.limits.max_rendering_scalars);
  assert.equal(MAX_ENTITY_PROFILE_ADDRESS_SCALARS, cases.limits.max_address_scalars);
  assert.deepEqual([...ENTITY_PROFILE_PRONOUNS], cases.pronouns);
  assert.deepEqual([...ENTITY_PROFILE_PRONOUN_VALUES], cases.pronouns);
  for (const token of [WORKFILE_FORMAT_V7, ...cases.pronouns.filter(Boolean), '46,137,344', '180', '60', '24']) {
    assert.ok(spec.includes(`\`${token}\``), token);
  }
});

test('c. the shipped reader accepts every valid case and writes back its canonical bytes; every invalid case gets its code', () => {
  for (const c of cases.valid) {
    const parsed = parseWorkfile(contentOf(c));
    assert.equal(serializeWorkfile(parsed), read(c.canonical), c.file);
  }
  for (const c of cases.invalid) assert.equal(codeOf(parseWorkfile, contentOf(c)), c.error, c.file);
});

test('d. entity profiles survive a read/write round trip, and clearing them writes the lower format back', () => {
  const parsed = parseWorkfile(read('valid-v7-six-profiles.json'));
  assert.equal(parsed.format, WORKFILE_FORMAT_V7);
  assert.deepEqual(parsed.entity_profiles.map(p => p.name), ['今汐', '长离', '漂泊者', '忌炎', '吟霖', '维里奈']);
  assert.equal(serializeWorkfile(parsed), read('valid-v7-six-profiles.json'));
  // Every profile needs the whole 17-key v7 shape, even with no v6 field.
  const written = JSON.parse(serializeWorkfile(parsed));
  assert.deepEqual(Object.keys(written), ['format', 'source', 'target', 'direction', 'alignments', 'choices', 'history',
    'semantic_decisions', 'semantic_texts', 'semantic_history', 'segments', 'segment_choice_history', 'progress', 'review_features',
    'format_envelope', 'paragraph_protection', 'entity_profiles']);
  assert.equal(written.format_envelope, null);
  assert.deepEqual(written.paragraph_protection, []);
  for (const cleared of [{ ...parsed, entity_profiles: [] }, { ...parsed, entity_profiles: undefined }]) {
    assert.equal(JSON.parse(serializeWorkfile(cleared)).format, 'wuwaterm-manuscript-v5');
  }
  const withEnvelope = parseWorkfile(read('valid-v7-fits-v6.json'));
  assert.equal(JSON.parse(serializeWorkfile({ ...withEnvelope, entity_profiles: [] })).format, WORKFILE_FORMAT_V6);
});

test('e. the frozen Web 0.4.5 reader rejects every v7 file: unsupported up to 1 MiB, too large over it', () => {
  for (const c of [...cases.valid, ...cases.invalid]) {
    assert.equal(codeOf(parseWeb045, contentOf(c)), c.legacy_error, c.file);
    const bytes = Buffer.byteLength(contentOf(c), 'utf8');
    if (c.legacy_error !== 'workfile_forbidden_field') {
      assert.equal(c.legacy_error, bytes > 1_048_576 ? 'workfile_too_large' : 'workfile_unsupported_format', c.file);
    }
  }
});

test('f. the v1-v7 and standalone v7 schemas accept every valid case; the v6 schema rejects a v7 file', () => {
  for (const c of cases.valid.filter(small)) {
    const x = JSON.parse(contentOf(c));
    assert.equal(validateJsonSchema(fullSchema, x).valid, true, `${c.file}: v1-v7 schema`);
    assert.equal(validateJsonSchema(v7Schema, x).valid, true, `${c.file}: v7 schema`);
    assert.equal(validateJsonSchema(v6Schema, x).valid, false, `${c.file}: the v6 schema rejects v7`);
  }
  for (const c of cases.invalid.filter(small)) {
    const x = JSON.parse(contentOf(c));
    // `full-only`: the content is valid in a lower format (the escaped-label duplicate is a v5 file), never as v7.
    const schemaAccepts = c.schema !== 'full-only' && (c.schema ?? 'invalid') !== 'invalid';
    const fullAccepts = schemaAccepts || c.schema === 'full-only';
    assert.equal(validateJsonSchema(fullSchema, x).valid, fullAccepts, `${c.file}: full schema (reader-only checks are not expressible)`);
    assert.equal(validateJsonSchema(v7Schema, x).valid, schemaAccepts, `${c.file}: v7 schema`);
  }
  for (const [key, value] of Object.entries(v7Schema.$defs)) assert.deepEqual(value, fullSchema.$defs[key], key);
});

test('g. the name key is the frozen rule, and the strict profile validator rejects every boundary the SPEC names', () => {
  for (const vector of cases.name_key_vectors) assert.equal(entityProfileNameKey(vector.name), vector.key, vector.name);
  assert.notEqual(entityProfileNameKey('Straße'), entityProfileNameKey('STRASSE'));
  const good = profile('Alice', { rendering: 'Alicia', pronoun: 'she' });
  assert.equal(validEntityProfiles([]), true);
  assert.equal(validEntityProfiles([good]), true);
  assert.equal(validEntityProfiles([good, profile('ALICE')]), false, 'a duplicate key');
  assert.equal(validEntityProfiles([profile('Straße'), profile('STRASSE')]), true, 'non-ASCII case pairs are distinct');
  assert.equal(validEntityProfiles([profile('Ａlice'), profile('Alice')]), true, 'no NFKC: fullwidth A is another name');
  assert.equal(validEntityProfiles(Array.from({ length: 6 }, (_, i) => profile(`N${i}`))), true);
  assert.equal(validEntityProfiles(Array.from({ length: 7 }, (_, i) => profile(`N${i}`))), false, 'seven');
  assert.equal(validEntityProfiles([profile('🌊'.repeat(60))]), true, '60 astral scalars count 60');
  assert.equal(validEntityProfiles([profile('🌊'.repeat(61))]), false, '61 astral scalars');
  assert.equal(validEntityProfiles([profile('A'.repeat(60))]), true);
  assert.equal(validEntityProfiles([profile('A'.repeat(61))]), false, 'name over its cap');
  assert.equal(validEntityProfiles([profile('Alice', { rendering: 'B'.repeat(61) })]), false, 'rendering over its cap');
  assert.equal(validEntityProfiles([profile('Alice', { address: 'C'.repeat(25) })]), false, 'address over its cap');
  assert.equal(validEntityProfiles([profile('A'.repeat(60), { rendering: 'B'.repeat(60), pronoun: 'they', address: 'C'.repeat(24) })]), true, 'exactly 148');
  assert.equal(validEntityProfiles([profile('A'.repeat(60), { rendering: 'B'.repeat(60), pronoun: 'they', address: 'C'.repeat(24) }), profile('D'.repeat(33))]), false, '181 together');
  assert.equal(validEntityProfiles([profile('Alice', { pronoun: 'xe' })]), false, 'unknown pronoun');
  assert.equal(validEntityProfiles([profile('')]), false, 'empty name');
  assert.equal(validEntityProfiles([profile('   ')]), false, 'blank name');
  assert.equal(validEntityProfiles([profile(' Alice')]), false, 'untrimmed name');
  assert.equal(validEntityProfiles([profile('Alice', { rendering: 'Alicia ' })]), false, 'untrimmed rendering');
  assert.equal(validEntityProfiles([profile('Ali\u0000ce')]), false, 'NUL');
  assert.equal(validEntityProfiles([profile('Ali\uD800ce')]), false, 'lone surrogate');
  assert.equal(validEntityProfiles([{ name: 'Alice', rendering: '', pronoun: '' }]), false, 'missing key');
  assert.equal(validEntityProfiles([{ ...good, note: 'x' }]), false, 'unknown key');
});

test('h. every v1-v6 canonical fixture is still read and written byte for byte', () => {
  for (const versionDir of ['manuscript-v2', 'manuscript-v3', 'manuscript-v4', 'manuscript-v5', 'manuscript-v6']) {
    const base = new URL(`contracts/${versionDir}/`, root);
    const indexed = JSON.parse(readFileSync(new URL('cases.json', base), 'utf8'));
    for (const c of indexed.valid) {
      if (c.pad_to_bytes || !c.canonical) continue;
      const content = readFileSync(new URL(c.file, base), 'utf8');
      const canonical = readFileSync(new URL(c.canonical, base), 'utf8');
      assert.equal(serializeWorkfile(parseWorkfile(content)), canonical, `${versionDir}/${c.file}`);
    }
  }
});

test('i. duplicate keys in a v7 text are rejected before JSON.parse can hide one, and dangerous keys stay rejected', () => {
  const content = read('valid-v7-one-profile.json');
  assert.ok(content.startsWith('{"format"'), 'the fixture starts with format');
  assert.throws(() => parseWorkfile(`{"format":"wuwaterm-manuscript-v7",${content.slice(1)}`), { code: 'workfile_invalid_content' });
  const escaped = content.replace('"entity_profiles":', '"entity_profiles":[],"entity\\u005fprofiles":');
  assert.throws(() => parseWorkfile(escaped), { code: 'workfile_invalid_content' }, 'an escaped duplicate is the same key');
  const dangerous = content.replace('{"format"', '{"__proto__":{"polluted":true},"format"');
  assert.throws(() => parseWorkfile(dangerous), { code: 'workfile_forbidden_field' });
  assert.equal({}.polluted, undefined);
  assert.throws(() => parseWorkfile(content.replace('{"format"', '{"__proto__":{},"__proto__":{},"format"')),
    { code: 'workfile_forbidden_field' });
  // A duplicate ordinary key before a dangerous one: the dangerous key wins whatever the order.
  assert.throws(() => parseWorkfile(content.replace('{"format"', '{"x":1,"x":2,"__proto__":{},"format"')),
    { code: 'workfile_forbidden_field' });
  assert.throws(() => parseWorkfile(content.replace('{"format"', '{"x":1,"x":2,"format"')),
    { code: 'workfile_invalid_content' });
  // An escaped label is not a literal match, but the text scan still sees the duplicate format key: the last label would win.
  const v5 = readFileSync(new URL('contracts/manuscript-v5/valid-v5-segments-ambiguous.json', root), 'utf8');
  for (const label of ['wuwaterm-manuscript-v\\u0036', 'wuwaterm-manuscript-v\\u0037']) {
    assert.throws(() => parseWorkfile(`{"format":"${label}",${v5.slice(1)}`), { code: 'workfile_invalid_content' }, label);
  }
});

test('j. a v7 payload over 44 MiB fails closed: the writer drops no profile, the envelope or the protection to fit', () => {
  const parsed = parseWorkfile(read('valid-v7-one-profile.json'));
  const oversized = { ...parsed, source: 'a'.repeat(MAX_V7_WORKFILE_BYTES) };
  assert.throws(() => serializeWorkfile(oversized), { code: 'workfile_too_large' });
  assert.equal(canonicalManuscript(oversized), null);
  // Only `undefined` or `[]` may degrade to a lower format; any other value is rejected instead of dropped.
  for (const bad of [null, { name: 'A' }, 'Alice', 1, true]) {
    assert.throws(() => serializeWorkfile({ ...parsed, entity_profiles: bad }), { code: 'workfile_invalid_content' }, JSON.stringify(bad));
  }
  assert.equal(JSON.parse(serializeWorkfile({ ...parsed, entity_profiles: [] })).format, 'wuwaterm-manuscript-v5');
});
