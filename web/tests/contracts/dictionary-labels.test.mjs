import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { CATEGORY_LABEL_KEYS, REASON_LABEL_KEYS, categoryLabel, reasonLabel } from '../../lib/dictionary-labels.ts';
import { requireBackendCheckout } from './backend-source.mjs';
import { requireWindowsRoot } from './windows-source.mjs';

const root = requireBackendCheckout();
const read = name => readFileSync(join(root, name), 'utf8');
const windowsRoot = requireWindowsRoot();

function categoryOrderKeys() {
  const source = read('src/wuwaterm/constants.py');
  const block = source.match(/CATEGORY_ORDER = \{([\s\S]*?)\n\}/);
  assert.ok(block, 'CATEGORY_ORDER block missing');
  return [...block[1].matchAll(/"([^"]+)":/g)].map(match => match[1]);
}

// The service attaches a lookup reason in two places: TermService's own reason="..."
// arguments in lookup.py, and the pinyin/fuzzy family that FuzzyIndex's
// record(idx, score, "...") closure passes through in fuzzy_index.py. Reading both keeps
// the contract on the code that emits reasons instead of on a retired scorer.
function coreReasonLiterals() {
  const literals = (file, pattern) => [...read(file).matchAll(pattern)].map(match => match[1]);
  const lookup = literals('src/wuwaterm/lookup.py', /reason="([^"]+)"/gu);
  assert.ok(lookup.length > 0, 'Core lookup.py has no reason="..." literal');
  const fuzzy = literals('src/wuwaterm/fuzzy_index.py', /\brecord\([^()]*,\s*"([^"]+)"\s*\)/gu);
  assert.ok(fuzzy.length > 0, 'Core fuzzy_index.py has no record(idx, score, "...") literal');
  return new Set([...lookup, ...fuzzy]);
}

function clientAssignments(prefix) {
  const source = readFileSync(join(windowsRoot, 'src/wuwaterm_client/strings.py'), 'utf8');
  return Object.fromEntries([...source.matchAll(new RegExp(`^${prefix}(\\w+) = "([^"]+)"`, 'gm'))].map(match => [match[1], match[2]]));
}

test('category map equals the service keys and the desktop Chinese copy', () => {
  assert.deepEqual([...CATEGORY_LABEL_KEYS].sort(), categoryOrderKeys().sort());

  const categories = clientAssignments('CATEGORY_LABEL_');
  assert.deepEqual(Object.keys(categories).map(name => name.toLowerCase()).sort(), [...CATEGORY_LABEL_KEYS].sort());
  for (const [name, text] of Object.entries(categories)) {
    assert.equal(categoryLabel('zh', name.toLowerCase()), text);
  }
});

// Every desktop reason constant mapped to the key the service sends. `low-score` has no
// producer any more, but the desktop client still maps it in strings.py and ui/terms_view.py
// (`_REASON_LABELS`), so both label tables keep the word.
const DESKTOP_REASONS = {
  EXACT: 'exact',
  PINYIN_FULL: 'pinyin',
  PINYIN_INITIALS: 'pinyin-abbrev',
  PINYIN_PREFIX: 'pinyin-prefix',
  PINYIN_CONTAINS: 'pinyin-substring',
  FUZZY: 'fuzzy',
  LOW_SCORE: 'low-score',
};

test('reason labels cover every emitted reason plus the desktop vocabulary', () => {
  const clientReasons = clientAssignments('REASON_LABEL_');
  assert.deepEqual(Object.keys(clientReasons).sort(), Object.keys(DESKTOP_REASONS).sort());
  // A reason the service can send without a label would leak its raw key into the panel,
  // and a label outside this union would be a value nothing can ever display.
  assert.deepEqual(
    [...REASON_LABEL_KEYS].sort(),
    [...new Set([...coreReasonLiterals(), ...Object.values(DESKTOP_REASONS)])].sort(),
  );
  for (const [name, key] of Object.entries(DESKTOP_REASONS)) {
    assert.equal(reasonLabel('zh', key), clientReasons[name]);
  }
});
