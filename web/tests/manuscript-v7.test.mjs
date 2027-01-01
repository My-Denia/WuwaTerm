import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  ENTITY_PROFILE_PRONOUNS, MAX_ENTITY_PROFILE_ADDRESS_SCALARS, MAX_ENTITY_PROFILE_NAME_SCALARS,
  MAX_ENTITY_PROFILE_RENDERING_SCALARS, MAX_ENTITY_PROFILE_SCALARS, MAX_ENTITY_PROFILES, MAX_V7_WORKFILE_BYTES,
  WORKFILE_FORMAT_V7, canonicalManuscript, entityProfileNameKey, parseWorkfile, serializeWorkfile,
  validEntityProfiles,
} from '../lib/manuscript.js';
import { ENTITY_PROFILE_PRONOUN_VALUES } from '../lib/generated/manuscript-contract.ts';
const dir = new URL('../contracts/manuscript-v7/', import.meta.url);
const root = new URL('../', import.meta.url);
const read = name => readFileSync(new URL(name, dir), 'utf8');
const cases = JSON.parse(read('cases.json'));
const profile = (name, rest = {}) => ({ name, rendering: '', pronoun: '', address: '', ...rest });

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
  // Invalid profile lists must never disappear silently.
  for (const bad of [null, { name: 'A' }, 'Alice', 1, true]) {
    assert.throws(() => serializeWorkfile({ ...parsed, entity_profiles: bad }), { code: 'workfile_invalid_content' }, JSON.stringify(bad));
  }
  assert.deepEqual(JSON.parse(serializeWorkfile({ ...parsed, entity_profiles: [] })).entity_profiles, []);
});
