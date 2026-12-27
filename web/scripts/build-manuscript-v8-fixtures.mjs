// Builds contracts/manuscript-v8/: the shared golden fixtures of the v8 container (translation state) and their
// cases.json index. `node scripts/build-manuscript-v8-fixtures.mjs --write` regenerates the committed bytes;
// without --write it only checks that they are current.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { WORKFILE_FORMAT_V7, WORKFILE_FORMAT_V8 } from '../lib/manuscript.js';
import { Document, edit, offsets } from '../lib/ownership.ts';
import { encodeState } from '../lib/ownership-state.ts';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const OUT_DIR = join(ROOT, 'contracts', 'manuscript-v8');
const V5_FILE = join(ROOT, 'contracts', 'manuscript-v5', 'valid-v5-segments-ambiguous.json');
const V6_PROTECTED_FILE = join(ROOT, 'contracts', 'manuscript-v6', 'valid-v6-protected.json');
const MAX_V8_BYTES = 46_137_344;

/**
 * A translation of `rows` (source paragraph, translation or null while it waits), as a run writes it.
 * @param {readonly (readonly [string, string | null])[]} rows
 */
function translated(rows) {
  const source = rows.map(([text]) => text).join('\n\n');
  const target = rows.flatMap(([, text]) => (text === null ? [] : [text])).join('\n\n');
  const units = [];
  let from = 0;
  let to = 0;
  for (const [given, made] of rows) {
    const start = from;
    from += [...given].length + 2;
    if (made === null) continue;
    const left = to;
    to += [...made].length + 2;
    units.push({ start, end: start + [...given].length, left, right: left + [...made].length, drafted: true });
  }
  return Document.seed(source, target, units);
}

/** `doc` with the one occurrence of `old` on a side typed over by `text`. */
function typed(doc, side, old, text) {
  const at = offsets(doc[side]);
  const found = doc[side].indexOf(old);
  if (found < 0) throw new Error(`no ${old} in the ${side}`);
  return edit(doc, side, at.point(found), at.point(found + old.length), text);
}

/** The bytes of a v8 file holding `doc`, in the key order of the SPEC. */
function fileOf(doc, extra = {}, state = encodeState(doc, false)) {
  return JSON.stringify({
    format: WORKFILE_FORMAT_V8,
    source: doc.source,
    target: doc.target,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [],
    semantic_texts: [],
    semantic_history: [],
    segments: [],
    segment_choice_history: [],
    progress: { current: null, completed: [] },
    review_features: [],
    format_envelope: null,
    paragraph_protection: [],
    entity_profiles: [],
    translation_state: state,
    ...extra,
  });
}

export function buildFixtures() {
  /** @type {Map<string, string>} */
  const files = new Map();
  const rows = /** @type {[string, string | null][]} */ ([
    ['今汐出发。', 'Jinhsi sets out.'],
    ['声骸出现。', 'An Echo appears.'],
    ['我们先在黑海岸集合。', null],
  ]);
  // One paragraph as translated, one reworded by hand, one waiting.
  const basic = typed(translated(rows), 'target', 'appears', 'shows up');
  files.set('valid-v8-basic.json', fileOf(basic));
  // The middle source paragraph is deleted after its translation was reworded: neither its source nor the old wording of
  // a deleted line is in the file; the machine wording of a translation the user changed is.
  const deleted = typed(typed(translated([...rows.slice(0, 2), ['忌炎守在城门。', 'Jiyan holds the gate.']]),
    'target', 'sets out', 'departs'), 'source', '声骸出现。\n\n', '');
  files.set('valid-v8-deleted-source.json', fileOf(deleted));
  // Read from its paragraphs when it was opened, and no press has said so yet.
  const paragraphs = [[0, 5, 0, 16], [7, 12, 18, 35]].map(([start, end, left, right]) => ({ start, end, left, right }));
  files.set('valid-v8-inferred.json', fileOf(basic, {}, encodeState(Document.seed(basic.source, basic.target, paragraphs).with({ inferred: true }), false)));
  // Lengths and offsets are Unicode scalars; the run blanks are the text kernel's, so U+0085, U+FEFF and U+001C are not.
  const wide = typed(translated([
    ['🌊𠀀今汐。', '🌊 Jinhsi.'],
    ['　\u001C声骸\uFEFF\u0085。', '\u001CEcho\u0085\uFEFF.'],
  ]), 'target', 'Jinhsi', 'Jinhsi 𠀀');
  files.set('valid-v8-wide-characters.json', fileOf(wide));
  // The state has its own reader: none of the tree limits of the container apply to it.
  const many = translated(Array.from({ length: 600 }, (_, i) => /** @type {[string, string]} */ ([`第${i}段。`, `Paragraph ${i}.`])));
  files.set('valid-v8-many-units.json', fileOf(many));
  // A confirmed pairing with protection, an export skeleton, profiles and records.
  const held = JSON.parse(readFileSync(V6_PROTECTED_FILE, 'utf8'));
  files.set('valid-v8-with-v6-v7-fields.json', JSON.stringify({
    ...held,
    format: WORKFILE_FORMAT_V8,
    entity_profiles: [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }],
    translation_state: encodeState(Document.reopen(held.source, held.target, held.alignments).with({ inferred: false }), false),
  }));
  // Runs that do not add up to the text: the manuscript opens, the state is set aside and the reader says so.
  const state = encodeState(basic, false);
  files.set('valid-v8-state-unreadable.json', fileOf(basic, {}, { ...state, source: [state.source[0] + 1, ...state.source.slice(1)] }));

  const base = fileOf(basic);
  const x = () => JSON.parse(base);
  const without = x();
  delete without.translation_state;
  files.set('invalid-v8-missing-state.json', JSON.stringify(without));
  files.set('invalid-v8-format-v7.json', JSON.stringify({ ...x(), format: WORKFILE_FORMAT_V7 }));
  files.set('invalid-v8-unknown-top-level.json', JSON.stringify({ ...x(), future_field: 1 }));
  files.set('invalid-v8-forbidden-key.json', base.replace('"translation_state":{', '"translation_state":{"__proto__":{"polluted":true},'));
  files.set('invalid-v8-duplicate-key.json', base.replace('"translation_state":{', '"translation_state":{"version":2,'));
  // The v8 label spelled `\u0038` before a real v5 one: JSON.parse keeps the last, so only a scan of the text sees both.
  files.set('invalid-escaped-v8-format-duplicate.json', `{"format":"wuwaterm-manuscript-v\\u0038",${readFileSync(V5_FILE, 'utf8').slice(1)}`);

  /** @param {string} file @param {'read' | 'ignored'} held @param {string} note */
  const valid = (file, held, note) => ({ file, canonical: file, state: held, note });
  /** @param {string} file @param {string} error @param {string} [schema] */
  const invalid = (file, error, schema) => ({ file, error, ...(schema ? { schema } : {}) });
  const cases = {
    format: WORKFILE_FORMAT_V8,
    limits: { max_workfile_bytes: MAX_V8_BYTES, state_version: 2 },
    valid: [
      valid('valid-v8-basic.json', 'read', 'One paragraph as translated, one reworded by hand (its machine wording stays), one waiting.'),
      valid('valid-v8-deleted-source.json', 'read', 'A deleted source paragraph leaves no text behind.'),
      valid('valid-v8-inferred.json', 'read', 'Flag 4: the pairing was read from the paragraphs and no press has said so.'),
      valid('valid-v8-wide-characters.json', 'read', 'Astral characters count one; U+001C, U+0085 and U+FEFF are not run blanks.'),
      valid('valid-v8-many-units.json', 'read', '600 units: the container tree limits do not apply to the state.'),
      valid('valid-v8-with-v6-v7-fields.json', 'read', 'Skeleton, protection, records and profiles beside the state.'),
      valid('valid-v8-state-unreadable.json', 'ignored', 'Runs that miss the text length: the file opens without the state.'),
    ],
    invalid: [
      invalid('invalid-v8-missing-state.json', 'workfile_unsupported_format'),
      invalid('invalid-v8-format-v7.json', 'workfile_unsupported_format'),
      invalid('invalid-v8-unknown-top-level.json', 'workfile_unsupported_format'),
      invalid('invalid-v8-forbidden-key.json', 'workfile_forbidden_field'),
      invalid('invalid-v8-duplicate-key.json', 'workfile_invalid_content', 'reader-only'),
      invalid('invalid-escaped-v8-format-duplicate.json', 'workfile_invalid_content', 'full-only'),
    ],
  };
  // The padded cases reuse a committed file: exactly 44 MiB is accepted, one byte over is not.
  cases.valid.push({
    file: 'valid-v8-basic.json', pad_to_bytes: MAX_V8_BYTES, canonical: 'valid-v8-basic.json', state: 'read',
    note: 'The same file padded with spaces to exactly 44 MiB: still accepted.',
  });
  cases.invalid.push({
    file: 'valid-v8-basic.json', pad_to_bytes: MAX_V8_BYTES + 1, error: 'workfile_too_large', schema: 'reader-only',
    note: 'One byte over the 44 MiB cap: rejected before any content check.',
  });
  files.set('cases.json', `${JSON.stringify(cases, null, 2)}\n`);
  return files;
}

const invokedDirectly = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (invokedDirectly) {
  const files = buildFixtures();
  const write = process.argv.includes('--write');
  let drift = 0;
  mkdirSync(OUT_DIR, { recursive: true });
  for (const [name, content] of files) {
    const path = join(OUT_DIR, name);
    if (write) {
      writeFileSync(path, content, 'utf8');
      continue;
    }
    let committed = null;
    try { committed = readFileSync(path, 'utf8'); } catch { /* missing counts as drift */ }
    if (committed !== content) {
      drift += 1;
      console.error(`stale: contracts/manuscript-v8/${name}`);
    }
  }
  if (drift) process.exitCode = 1;
  else console.log(`${write ? 'wrote' : 'current'}: ${files.size} files`);
}
