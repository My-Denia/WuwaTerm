// Builds contracts/manuscript-v7/: the shared golden fixtures of the v7 container (entity profiles) and their
// cases.json index. `node scripts/build-manuscript-v7-fixtures.mjs --write` regenerates the committed bytes;
// without --write it only checks that they are current.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { WORKFILE_FORMAT_V5, WORKFILE_FORMAT_V6, WORKFILE_FORMAT_V7, ENTITY_PROFILE_PRONOUNS } from '../lib/manuscript.js';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const OUT_DIR = join(ROOT, 'contracts', 'manuscript-v7');
const BASE_FILE = join(ROOT, 'contracts', 'manuscript-v5', 'valid-v5-segments-ambiguous.json');
const V6_PROTECTED_FILE = join(ROOT, 'contracts', 'manuscript-v6', 'valid-v6-protected.json');
const MAX_V7_BYTES = 46_137_344;
const MAX_PROFILES = 6;
const MAX_PROFILE_SCALARS = 180;
const MAX_NAME_SCALARS = 60;
const MAX_RENDERING_SCALARS = 60;
const MAX_ADDRESS_SCALARS = 24;

const profile = (name, rendering = '', pronoun = '', address = '') => ({ name, rendering, pronoun, address });
const SIX_PROFILES = [
  profile('今汐', 'Jinhsi', 'she'),
  profile('长离', 'Changli', 'she'),
  profile('漂泊者', 'Rover', 'they'),
  profile('忌炎', 'Jiyan', 'he'),
  profile('吟霖', 'Yinlin', 'she'),
  profile('维里奈', 'Verina', 'she'),
];

export function buildFixtures() {
  /** @type {Map<string, string>} */
  const files = new Map();
  const base = JSON.parse(readFileSync(BASE_FILE, 'utf8'));
  const baseContent = readFileSync(BASE_FILE, 'utf8');
  const v6ProtectedContent = readFileSync(V6_PROTECTED_FILE, 'utf8');
  const v6Protected = JSON.parse(v6ProtectedContent);
  /** @param {{ format_envelope?: unknown, paragraph_protection?: unknown, entity_profiles?: unknown }} [patch] */
  const v7File = ({
    format_envelope = null,
    paragraph_protection = [],
    entity_profiles = [],
  } = {}) => JSON.stringify({
    ...base,
    format: WORKFILE_FORMAT_V7,
    format_envelope,
    paragraph_protection,
    entity_profiles,
  });
  /** A v7 file carrying an own `__proto__` key in its first profile. */
  const forbiddenKeyFile = () => {
    const x = JSON.parse(v7File({ entity_profiles: [profile('Alice')] }));
    x.entity_profiles[0] = JSON.parse('{"name":"Alice","rendering":"","pronoun":"","address":"","__proto__":{"polluted":true}}');
    return JSON.stringify(x);
  };

  files.set('valid-v7-one-profile.json', v7File({ entity_profiles: [profile('今汐', 'Jinhsi', 'she')] }));
  files.set('valid-v7-six-profiles.json', v7File({ entity_profiles: SIX_PROFILES }));
  files.set('valid-v7-name-key-vectors.json', v7File({ entity_profiles: [profile('Straße', 'Strasse'), profile('STRASSE', 'Strasse')] }));

  // Empty profiles fall back to the lowest format: v6 with v6 fields, v5 without them.
  files.set('valid-v7-fits-v6.json', JSON.stringify({ ...v6Protected, format: WORKFILE_FORMAT_V7, entity_profiles: [] }));
  files.set('valid-v6-fits-v7.json', v6ProtectedContent);
  files.set('valid-v7-fits-v5.json', v7File());
  files.set('valid-v5-fits-v7.json', baseContent);

  files.set('invalid-v7-seven-profiles.json', v7File({
    entity_profiles: Array.from({ length: 7 }, (_, i) => profile(`Name ${i}`)),
  }));
  files.set('invalid-v7-budget-181.json', v7File({
    entity_profiles: [profile('A'.repeat(60), 'B'.repeat(60), 'they', 'C'.repeat(24)), profile('D'.repeat(33))],
  }));
  files.set('invalid-v7-pronoun.json', v7File({ entity_profiles: [profile('Alice', '', 'xe')] }));
  files.set('invalid-v7-empty-name.json', v7File({ entity_profiles: [profile('')] }));
  files.set('invalid-v7-blank-name.json', v7File({ entity_profiles: [profile('   ')] }));
  files.set('invalid-v7-untrimmed-name.json', v7File({ entity_profiles: [profile(' Alice')] }));
  files.set('invalid-v7-duplicate-name.json', v7File({ entity_profiles: [profile('Alice'), profile('ALICE')] }));
  files.set('invalid-v7-missing-key.json', v7File({
    entity_profiles: [{ name: 'Alice', rendering: '', pronoun: '' }],
  }));
  files.set('invalid-v7-unknown-key.json', v7File({
    entity_profiles: [{ ...profile('Alice'), note: 'extra' }],
  }));
  files.set('invalid-v7-forbidden-key.json', forbiddenKeyFile());
  files.set('invalid-v7-name-61.json', v7File({ entity_profiles: [profile('A'.repeat(61))] }));
  files.set('invalid-v7-rendering-61.json', v7File({ entity_profiles: [profile('Alice', 'B'.repeat(61))] }));
  files.set('invalid-v7-address-25.json', v7File({ entity_profiles: [profile('Alice', '', '', 'C'.repeat(25))] }));
  files.set('invalid-v7-nul.json', v7File({ entity_profiles: [profile('Ali\u0000ce')] }));
  files.set('invalid-v7-lone-surrogate.json', v7File({ entity_profiles: [profile('Ali\uD800ce')] }));
  files.set('invalid-v7-format-v6.json', JSON.stringify({
    ...base,
    format: WORKFILE_FORMAT_V6,
    format_envelope: null,
    paragraph_protection: [],
    entity_profiles: [profile('Alice')],
  }));
  files.set('invalid-v7-unknown-top-level.json', JSON.stringify({
    ...JSON.parse(v7File({ entity_profiles: [profile('Alice')] })),
    future_field: 1,
  }));
  // The v7 label spelled `\u0037` before a real v5 label: JSON.parse keeps the last one, so only a scan of the text sees the duplicate.
  files.set('invalid-escaped-v7-format-duplicate.json', `{"format":"wuwaterm-manuscript-v\\u0037",${baseContent.slice(1)}`);

  const legacy = content => (Buffer.byteLength(content, 'utf8') > 1_048_576 ? 'workfile_too_large' : 'workfile_unsupported_format');
  /** @param {string} file @param {string} [note] */
  const valid = (file, canonical, note) => ({ file, canonical, legacy_error: legacy(files.get(file)), ...(note ? { note } : {}) });
  /** @param {string} file @param {'invalid' | 'reader-only' | 'full-only'} schema @param {string} [note] */
  const invalid = (file, schema, note) => ({
    file,
    error: 'workfile_invalid_content',
    ...(schema === 'invalid' ? {} : { schema }),
    legacy_error: legacy(files.get(file)),
    ...(note ? { note } : {}),
  });

  const cases = {
    format: WORKFILE_FORMAT_V7,
    limits: {
      max_workfile_bytes: MAX_V7_BYTES,
      max_entity_profiles: MAX_PROFILES,
      max_entity_profile_scalars: MAX_PROFILE_SCALARS,
      max_name_scalars: MAX_NAME_SCALARS,
      max_rendering_scalars: MAX_RENDERING_SCALARS,
      max_address_scalars: MAX_ADDRESS_SCALARS,
    },
    pronouns: [...ENTITY_PROFILE_PRONOUNS],
    name_key_vectors: [
      { name: 'Alice', key: 'alice' },
      { name: ' alice  smith ', key: 'alice smith' },
      { name: 'ALICE\u3000SMITH', key: 'alice smith' },
      { name: 'Straße', key: 'straße' },
      { name: 'STRASSE', key: 'strasse' },
      { name: 'Ａlice', key: 'Ａlice' },
      { name: 'Σ', key: 'Σ' },
      { name: '声骸', key: '声骸' },
    ],
    valid: [
      valid('valid-v7-one-profile.json', 'valid-v7-one-profile.json', 'One profile; no v6 fields, so all 17 keys are written with null / [].'),
      valid('valid-v7-six-profiles.json', 'valid-v7-six-profiles.json', 'The maximum six profiles, each name key distinct.'),
      valid('valid-v7-name-key-vectors.json', 'valid-v7-name-key-vectors.json', 'Straße and STRASSE are distinct names under the frozen key.'),
      valid('valid-v7-fits-v6.json', 'valid-v6-fits-v7.json', 'Empty profiles with a v6 envelope: a writer writes the v6 file back.'),
      valid('valid-v7-fits-v5.json', 'valid-v5-fits-v7.json', 'Empty profiles and no v6 fields: a writer writes the v5 file back.'),
    ],
    invalid: [
      { ...invalid('invalid-v7-seven-profiles.json', 'invalid'), error: 'workfile_too_many_entries' },
      invalid('invalid-v7-budget-181.json', 'reader-only', 'The four fields of all profiles sum to 181 scalars.'),
      invalid('invalid-v7-pronoun.json', 'invalid'),
      invalid('invalid-v7-empty-name.json', 'invalid'),
      invalid('invalid-v7-blank-name.json', 'reader-only'),
      invalid('invalid-v7-untrimmed-name.json', 'reader-only'),
      invalid('invalid-v7-duplicate-name.json', 'reader-only'),
      invalid('invalid-v7-missing-key.json', 'invalid'),
      invalid('invalid-v7-unknown-key.json', 'invalid'),
      { ...invalid('invalid-v7-forbidden-key.json', 'invalid'), error: 'workfile_forbidden_field', legacy_error: 'workfile_forbidden_field' },
      invalid('invalid-v7-name-61.json', 'invalid'),
      invalid('invalid-v7-rendering-61.json', 'invalid'),
      invalid('invalid-v7-address-25.json', 'invalid'),
      invalid('invalid-v7-nul.json', 'reader-only'),
      invalid('invalid-v7-lone-surrogate.json', 'reader-only'),
      { ...invalid('invalid-v7-format-v6.json', 'invalid'), error: 'workfile_unsupported_format' },
      { ...invalid('invalid-v7-unknown-top-level.json', 'invalid'), error: 'workfile_unsupported_format' },
      invalid('invalid-escaped-v7-format-duplicate.json', 'full-only', 'An escaped v7 label before the real v5 one: the parsed value is v5, the text has a duplicate format key.'),
    ],
  };

  // The padded cases reuse a committed file: exactly 44 MiB is accepted, one byte over is not.
  cases.valid.push({
    file: 'valid-v7-one-profile.json',
    pad_to_bytes: MAX_V7_BYTES,
    canonical: 'valid-v7-one-profile.json',
    legacy_error: 'workfile_too_large',
    note: 'The same v7 file padded with spaces to exactly 44 MiB: still accepted.',
  });
  cases.invalid.push({
    file: 'invalid-v7-unknown-top-level.json',
    pad_to_bytes: MAX_V7_BYTES + 1,
    error: 'workfile_too_large',
    schema: 'reader-only',
    legacy_error: 'workfile_too_large',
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
      console.error(`stale: contracts/manuscript-v7/${name}`);
    }
  }
  if (!write && drift > 0) process.exit(1);
  console.log(write ? 'Wrote contracts/manuscript-v7 fixtures.' : 'contracts/manuscript-v7 fixtures are current.');
}
