import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';
import {
  MAX_SEGMENTS, MAX_SEGMENT_HISTORY, MAX_V3_WORKFILE_BYTES, MAX_WORKFILE_BYTES, WORKFILE_FORMAT_V3, canonicalManuscript, canonicalSnapshot, parseWorkfile, serializeWorkfile,
} from '../lib/manuscript.js';
import { padContent } from './helpers/manuscript-fixture.mjs';

// Shared shipped-reader matrix. The v3 reference reader and v4 fixture checks stay independent.
const directory = v => new URL(`../contracts/manuscript-v${v}/`, import.meta.url);
const read = (name, v = 3) => readFileSync(new URL(name, directory(v)), 'utf8');
const codeOf = fn => { try { fn(); return null; } catch (error) { return error.code ?? error; } };

// The message of each code, from the SPEC "Error codes" table.
const specMessages = Object.fromEntries(read('SPEC.md').split('\n').filter(line => /^\| `workfile_/u.test(line))
  .map(line => { const cells = line.split(' | '); return [cells[0].slice(3, -1), cells.at(-1).replace(/ \|$/u, '')]; }));

const reverseKeys = x => {
  if (Array.isArray(x)) return x.map(reverseKeys);
  return x && typeof x === 'object' ? Object.fromEntries(Object.entries(x).reverse().map(([k, v]) => [k, reverseKeys(v)])) : x;
};

test('lib: exports the v3 limits and keeps the v1/v2 limit', () => {
  assert.equal(WORKFILE_FORMAT_V3, 'wuwaterm-manuscript-v3');
  assert.equal(MAX_V3_WORKFILE_BYTES, 44 * 1_048_576);
  assert.equal(MAX_WORKFILE_BYTES, 1_048_576);
  assert.equal(MAX_SEGMENTS, 512);
  assert.equal(MAX_SEGMENT_HISTORY, 512);
  assert.equal(Object.keys(specMessages).length, 13);
});

function checkRecordOrder(parsed, upgraded, canonical, file) {
  if (!parsed.segments) return;
  const extra = r => ({ ...r, report: { runtime: true }, sent: 'x', prior: null });
  const shuffled = Object.fromEntries(Object.entries({
    ...upgraded,
    segments: reverseKeys(parsed.segments.map(extra)),
    segment_choice_history: reverseKeys(parsed.segment_choice_history),
    progress: reverseKeys(parsed.progress),
  }).reverse());
  assert.equal(serializeWorkfile(shuffled), canonical, `${file} (reversed key order)`);
}

for (const version of [2, 3, 4, 5, 6, 7, 8]) {
  const { valid, invalid, tampered = [] } = JSON.parse(read('cases.json', version));
  const content = ({ file, pad_to_bytes: size }) => {
    const raw = read(file, version);
    return size ? padContent(raw, size) : raw;
  };

  test(`v${version}: cases.json indexes each fixture and its canonical companion`, () => {
    const files = readdirSync(directory(version)).filter(n => n.endsWith('.json') && !['cases.json', 'schema.json'].includes(n));
    const cases = [...valid, ...invalid, ...tampered];
    const listed = cases.filter(c => !c.pad_to_bytes).map(c => c.file);
    for (const c of cases) assert.ok(listed.includes(c.file), c.file);
    // v6 and v7 include downgrade files that are only canonical outputs.
    if (version === 6) listed.push('valid-v5-fits-v6.json');
    if (version === 7) listed.push('valid-v5-fits-v7.json', 'valid-v6-fits-v7.json');
    assert.deepEqual(listed.sort(), files.sort());
    if (version !== 2) for (const c of valid) assert.ok(files.includes(c.canonical), c.file);
  });

  test(`v${version}: migrate to v8 and reopen without losing manuscript state`, () => {
    for (const c of valid) {
      const parsed = parseWorkfile(content(c));
      const saved = serializeWorkfile(parsed);
      const upgraded = parseWorkfile(saved);
      assert.equal(upgraded.format, 'wuwaterm-manuscript-v8', c.file);
      assert.equal(upgraded.translation_state.version, 3, c.file);
      assert.equal(serializeWorkfile(upgraded), saved, c.file);
      if (version === 8) {
        assert.deepEqual({ ...upgraded, translation_state: parsed.translation_state }, parsed, c.file);
        if (parsed.translation_state.version === 3) assert.equal(saved, read(c.canonical, version), c.file);
        continue;
      }
      for (const [key, value] of Object.entries(parsed)) {
        if (key === 'format') continue;
        // Only retained review results contribute features on save.
        const unused = key === 'review_features' && c.file === 'valid-v5-features-without-results.json';
        assert.deepEqual(upgraded[key], unused ? [] : value, `${c.file}: ${key}`);
      }
      if (version === 5) assert.deepEqual(upgraded.segments, parsed.segments ?? [], c.file);
      if (version === 3 || version === 4) {
        assert.equal(canonicalManuscript(upgraded), saved, c.file);
        checkRecordOrder(parsed, upgraded, saved, c.file);
      }
    }
  });

  test(`v${version}: reject invalid fixtures with their specified errors`, () => {
    for (const c of invalid) {
      const raw = content(c);
      // The frozen v3 reader rejects the then-unknown label. Today's reader supports it.
      if (c.file === 'invalid-v3-format-v4.json') {
        assert.equal(parseWorkfile(raw).format, 'wuwaterm-manuscript-v4', c.file);
        continue;
      }
      const expected = { code: c.error };
      if (version === 3 || version === 4) expected.message = specMessages[c.error];
      assert.throws(() => parseWorkfile(raw), expected, c.file);
    }
  });
}

test('lib: malformed JSON, missing format fields and the legacy size cap', () => {
  // Entry points the cases do not reach.
  assert.equal(codeOf(() => parseWorkfile('{')), 'workfile_not_json');
  assert.equal(codeOf(() => parseWorkfile(' '.repeat(MAX_WORKFILE_BYTES + 1))), 'workfile_too_large');
  assert.equal(codeOf(() => parseWorkfile(' '.repeat(MAX_WORKFILE_BYTES))), 'workfile_not_json');
  assert.equal(codeOf(() => parseWorkfile(null)), 'workfile_too_large');
  assert.equal(codeOf(() => parseWorkfile(JSON.stringify({ format: WORKFILE_FORMAT_V3 }))), 'workfile_unsupported_format');
  assert.equal(codeOf(() => parseWorkfile('[]')), 'workfile_unsupported_format');
});

test('lib: a v1/v2 array over 128 items is too_many_entries in a v3 file as in a v2 file; under 128 its own count gives invalid_content (SPEC "Reading", step 5)', () => {
  const v3 = JSON.parse(read('valid-v3-all-parts.json'));
  const v2 = JSON.parse(read('valid-all-parts.json', 2));
  // 129 decisions: the v2 array cap of 128 applies to the v1/v2 part of either format, so both report the same code.
  assert.equal(codeOf(() => parseWorkfile(JSON.stringify({ ...v2, semantic_decisions: Array(129).fill(v2.semantic_decisions[0]) }))), 'workfile_too_many_entries');
  assert.equal(codeOf(() => parseWorkfile(JSON.stringify({ ...v3, semantic_decisions: Array(129).fill(v2.semantic_decisions[0]) }))), 'workfile_too_many_entries');
  assert.equal(codeOf(() => parseWorkfile(JSON.stringify({ ...v3, history: Array(129).fill(null) }))), 'workfile_too_many_entries');
  assert.equal(codeOf(() => parseWorkfile(JSON.stringify({ ...v3, choices: Array(33).fill(null) }))), 'workfile_invalid_content');
  assert.equal(codeOf(() => parseWorkfile(JSON.stringify({ ...v3, semantic_decisions: Array(513).fill(null) }))), 'workfile_too_many_entries');
});

test('lib: hashes must be strings, and ranges count scalars, not UTF-16 units', () => {
  const v3 = JSON.parse(read('valid-v3-all-parts.json'));
  const withRecord = (index, change) => JSON.stringify({ ...v3, segments: v3.segments.map((r, i) => (i === index ? { ...r, ...change } : r)) });
  assert.equal(codeOf(() => parseWorkfile(withRecord(1, { source_hash: [v3.segments[1].source_hash] }))), 'workfile_segment_invalid');
  assert.equal(codeOf(() => parseWorkfile(withRecord(1, { source_hash: v3.segments[1].source_hash.toUpperCase() }))), 'workfile_segment_invalid');
  assert.equal(codeOf(() => parseWorkfile(withRecord(0, { index: 1 }))), 'workfile_segment_order');

  // Two astral scalars (two UTF-16 units each) before the choice's text: scalar offsets 2..5 read it, UTF-16 offsets 4..7 do not.
  const source = '\u{20BB7}\u{20BB7}示例名。';
  const choice = (start, end) => ({ source_span: { start, end, text: '示例名' }, choice: 'not_a_term', candidate: null, offered: [], confirmed: false });
  const astral = start => JSON.stringify({
    ...v3, source, target: 'Sample.', segments: [{
      ...v3.segments[0], index: 0, source_start: 0, source_end: 6, target_start: 0, target_end: 7, choices: [choice(start, start + 3)],
    }], segment_choice_history: [], progress: { current: 0, completed: [] },
  });
  assert.doesNotThrow(() => parseWorkfile(astral(2)));
  assert.equal(codeOf(() => parseWorkfile(astral(4))), 'workfile_segment_anchor_invalid');
  // The 2,000-scalar text limit counts scalars too: 2,000 astral scalars are 4,000 UTF-16 units.
  const entry = length => JSON.stringify({
    ...v3, segment_choice_history: [{ source_hash: v3.segments[1].source_hash, source_span: { start: 0, end: length, text: '\u{20BB7}'.repeat(length) },
      choice: 'not_a_term', candidate: null, offered: [] }],
  });
  assert.doesNotThrow(() => parseWorkfile(entry(2000)));
  assert.equal(codeOf(() => parseWorkfile(entry(2001))), 'workfile_segment_invalid');
});

test('lib: absent segments, history and progress mean empty, and the format follows SPEC "Writing"', () => {
  const v3 = parseWorkfile(read('valid-v3-all-parts.json'));
  // History choices survive even without segment records.
  const noProgress = { ...v3, segments: [] };
  delete noProgress.progress;
  const content = serializeWorkfile(noProgress);
  assert.equal(JSON.parse(content).format, 'wuwaterm-manuscript-v8');
  assert.deepEqual(parseWorkfile(content).progress, { current: null, completed: [] });
  assert.equal(parseWorkfile(content).segment_choice_history.length, 1);
  assert.equal(content.includes('\n'), false, 'minified');
  // 513 records are more than a file holds.
  const full = parseWorkfile(read('valid-v3-512-segments.json'));
  const error = (() => { try { serializeWorkfile({ ...full, segments: [...full.segments, { ...full.segments[511], index: 512 }] }); } catch (cause) { return cause; } return null; })();
  assert.equal(error?.code, 'workfile_too_many_entries');
  assert.match(error.message, /选择历史过多/u);
  // A record that is not shaped like one fails with a code, not a TypeError, and a draft with such a record has no canonical string.
  assert.equal(codeOf(() => serializeWorkfile({ ...full, segments: [{ index: 0 }] })), 'workfile_segment_invalid');
  assert.equal(canonicalManuscript({ ...full, segments: [{ index: 0 }] }), null);
});

test('lib: semantic_history is dropped oldest-first only above 44 MiB, then the save fails', () => {
  const snapshot = text => ({ source: text, target: '', direction: 'en', segments: [] });
  const payload = (sourceLength, history) => ({
    source: 'a'.repeat(sourceLength), target: '', direction: 'en', alignments: null, choices: [], history: [],
    semantic_decisions: [], semantic_texts: [], semantic_history: history,
  });
  const first = snapshot('b'.repeat(8_000_000));
  const second = snapshot('c'.repeat(8_000_000));
  // 38 + 8 + 8 million bytes is over the cap (46.1 million): the oldest snapshot goes, and 46 million fit. 30 + 8 + 8 fit as they are.
  assert.deepEqual(parseWorkfile(serializeWorkfile(payload(30_000_000, [first, second]))).semantic_history, [first, second]);
  const trimmed = canonicalSnapshot(payload(38_000_000, [first, second]));
  assert.equal(trimmed.capExceeded, false);
  assert.deepEqual(parseWorkfile(trimmed.canonical).semantic_history, [second]);
  assert.equal(codeOf(() => serializeWorkfile(payload(MAX_V3_WORKFILE_BYTES, [first, second]))), 'workfile_too_large');
  // The draft keeps a canonical string for the restore baseline even when the save would fail.
  assert.equal(typeof canonicalManuscript(payload(MAX_V3_WORKFILE_BYTES, [])), 'string');
  assert.equal(canonicalSnapshot(payload(MAX_V3_WORKFILE_BYTES, [first])).capExceeded, true);
});
