// Builds contracts/manuscript-v6/: the shared golden fixtures of the v6 container (format envelope and paragraph
// protection) and their cases.json index. `node scripts/build-manuscript-v6-fixtures.mjs --write` regenerates the
// committed bytes; without --write it only checks that they are current.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { WORKFILE_FORMAT_V5, WORKFILE_FORMAT_V6 } from '../lib/manuscript.js';
import { sha256Hex } from '../lib/sha256.js';
import { parseCsv, parseSrt, parseStructuredJson, parseTsv } from '../lib/structured-formats.ts';
import { segmentParagraphs } from '../lib/tm-segment.ts';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const OUT_DIR = join(ROOT, 'contracts', 'manuscript-v6');
const BASE_FILE = join(ROOT, 'contracts', 'manuscript-v5', 'valid-v5-segments-ambiguous.json');
const MAX_V6_BYTES = 46_137_344;
const MAX_RAW_BYTES = 1_048_576;
const MAX_PROTECTION = 512;

const SRT_RAW = '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n声骸\r\n';
const CSV_RAW = 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n';
const JSON_RAW = '{"count":9007199254740993,"name":"今汐"}';

/**
 * One format envelope, with the slot count and slot digest taken from the real structured parser so a fixture cannot
 * claim a skeleton the raw text does not hold.
 * @param {'srt' | 'csv' | 'tsv' | 'json'} kind
 * @param {string} raw
 * @param {{ source: number, target: number | null } | null} columns
 */
async function envelopeOf(kind, raw, columns) {
  const parsed = kind === 'srt' ? await parseSrt(raw)
    : kind === 'csv' ? await parseCsv(raw, 'table.csv', { sourceColIndex: columns.source, targetColIndex: columns.target ?? -1 })
      : kind === 'tsv' ? await parseTsv(raw, 'table.tsv', { sourceColIndex: columns.source, targetColIndex: columns.target ?? -1 })
        : await parseStructuredJson(raw);
  return {
    kind,
    raw,
    columns,
    raw_sha256: parsed.envelope.rawSha256,
    slot_count: parsed.envelope.slotCount,
    source_slots_sha256: parsed.envelope.sourceSlotsSha256,
  };
}

/** The language-pair string of a manuscript Direction (the app's direction is the target language). */
const pairOf = direction => (direction === 'en' ? 'zh-en' : 'en-zh');

export async function buildFixtures() {
  /** @type {Map<string, string>} */
  const files = new Map();
  const base = JSON.parse(readFileSync(BASE_FILE, 'utf8'));
  const baseContent = readFileSync(BASE_FILE, 'utf8');
  const targetParas = segmentParagraphs(base.target);
  const sourceParas = segmentParagraphs(base.source);
  const direction = pairOf(base.direction);
  /** @param {{ format_envelope?: unknown, paragraph_protection?: unknown }} [patch] */
  const v6File = ({ format_envelope = null, paragraph_protection = [] } = {}) => JSON.stringify({
    ...base,
    format: WORKFILE_FORMAT_V6,
    format_envelope,
    paragraph_protection,
  });
  /** @param {number} index @param {'manual' | 'confirmed'} origin */
  const protection = (index, origin) => ({
    target_index: index,
    target_hash: sha256Hex(targetParas[index].text),
    origin,
    source_hash: origin === 'confirmed' ? sha256Hex(sourceParas[index]?.text ?? '') : null,
    direction: origin === 'confirmed' ? direction : null,
  });

  const srtEnvelope = await envelopeOf('srt', SRT_RAW, null);
  const csvEnvelope = await envelopeOf('csv', CSV_RAW, { source: 1, target: 2 });
  const jsonEnvelope = await envelopeOf('json', JSON_RAW, null);

  files.set('valid-v6-srt-bom-crlf.json', v6File({ format_envelope: srtEnvelope }));
  files.set('valid-v6-csv-columns.json', v6File({ format_envelope: csvEnvelope }));
  files.set('valid-v6-json-bigint.json', v6File({ format_envelope: jsonEnvelope }));
  files.set('valid-v6-protected.json', v6File({
    format_envelope: csvEnvelope,
    paragraph_protection: [protection(0, 'manual'), protection(2, 'confirmed')],
  }));
  files.set('valid-v6-fits-v5.json', v6File());

  files.set('tampered-v6-raw-sha256.json', v6File({
    format_envelope: { ...srtEnvelope, raw_sha256: '0'.repeat(64) },
  }));
  files.set('tampered-v6-source-slots.json', v6File({
    format_envelope: { ...csvEnvelope, source_slots_sha256: '0'.repeat(64) },
  }));

  files.set('invalid-v6-unknown-field.json', JSON.stringify({
    ...JSON.parse(v6File({ format_envelope: csvEnvelope })),
    future_field: 1,
  }));
  files.set('invalid-v6-protection-order.json', v6File({
    paragraph_protection: [protection(2, 'manual'), protection(0, 'manual')],
  }));
  files.set('invalid-v6-columns-same.json', v6File({
    format_envelope: { ...csvEnvelope, columns: { source: 1, target: 1 } },
  }));
  files.set('invalid-v6-srt-columns.json', v6File({
    format_envelope: { ...srtEnvelope, columns: { source: 0, target: 1 } },
  }));
  files.set('invalid-v6-confirmed-missing-source.json', v6File({
    paragraph_protection: [{ ...protection(0, 'confirmed'), source_hash: null }],
  }));
  files.set('invalid-v6-raw-too-large.json', v6File({
    format_envelope: { ...jsonEnvelope, raw: 'a'.repeat(MAX_RAW_BYTES + 1) },
  }));
  files.set('invalid-v6-format-v5.json', JSON.stringify({
    ...JSON.parse(baseContent),
    format_envelope: null,
    paragraph_protection: [],
  }));

  const legacy = content => (Buffer.byteLength(content, 'utf8') > 1_048_576 ? 'workfile_too_large' : 'workfile_unsupported_format');
  /** @param {string} file @param {string} [note] */
  const valid = (file, canonical, note) => ({ file, canonical, legacy_error: legacy(files.get(file)), ...(note ? { note } : {}) });

  const cases = {
    format: WORKFILE_FORMAT_V6,
    limits: {
      max_workfile_bytes: MAX_V6_BYTES,
      max_format_envelope_raw_bytes: MAX_RAW_BYTES,
      max_paragraph_protection: MAX_PROTECTION,
    },
    kinds: ['srt', 'csv', 'tsv', 'json'],
    origins: ['manual', 'confirmed'],
    directions: ['en-zh', 'zh-en'],
    valid: [
      valid('valid-v6-srt-bom-crlf.json', 'valid-v6-srt-bom-crlf.json', 'SRT with a leading BOM and CRLF lines: raw keeps both.'),
      valid('valid-v6-csv-columns.json', 'valid-v6-csv-columns.json', 'CSV with source column 1 and target column 2.'),
      valid('valid-v6-json-bigint.json', 'valid-v6-json-bigint.json', 'JSON with a 64-bit integer the raw text keeps verbatim.'),
      valid('valid-v6-protected.json', 'valid-v6-protected.json', 'A skeleton and both protection origins.'),
      valid('valid-v6-fits-v5.json', 'valid-v5-fits-v6.json', 'Empty v6 fields: a writer writes the v5 file back.'),
    ],
    tampered: [
      { file: 'tampered-v6-raw-sha256.json', check: 'raw_sha256', legacy_error: legacy(files.get('tampered-v6-raw-sha256.json')), note: 'The raw digest does not match: the skeleton is rejected, the bilingual draft opens.' },
      { file: 'tampered-v6-source-slots.json', check: 'source_slots_sha256', legacy_error: legacy(files.get('tampered-v6-source-slots.json')), note: 'The slot digest does not match: the skeleton is rejected, the bilingual draft opens.' },
    ],
    invalid: [
      { file: 'invalid-v6-unknown-field.json', error: 'workfile_unsupported_format', schema: 'invalid', legacy_error: legacy(files.get('invalid-v6-unknown-field.json')) },
      { file: 'invalid-v6-protection-order.json', error: 'workfile_invalid_content', schema: 'reader-only', legacy_error: legacy(files.get('invalid-v6-protection-order.json')) },
      { file: 'invalid-v6-columns-same.json', error: 'workfile_invalid_content', schema: 'reader-only', legacy_error: legacy(files.get('invalid-v6-columns-same.json')) },
      { file: 'invalid-v6-srt-columns.json', error: 'workfile_invalid_content', schema: 'reader-only', legacy_error: legacy(files.get('invalid-v6-srt-columns.json')) },
      { file: 'invalid-v6-confirmed-missing-source.json', error: 'workfile_invalid_content', schema: 'reader-only', legacy_error: legacy(files.get('invalid-v6-confirmed-missing-source.json')) },
      { file: 'invalid-v6-raw-too-large.json', error: 'workfile_invalid_content', schema: 'invalid', legacy_error: legacy(files.get('invalid-v6-raw-too-large.json')) },
      { file: 'invalid-v6-format-v5.json', error: 'workfile_unsupported_format', schema: 'invalid', legacy_error: legacy(files.get('invalid-v6-format-v5.json')) },
    ],
  };

  // A v6 file with empty fields is written back as v5: its canonical form is the v5 fixture it was made from.
  const fits = files.get('valid-v6-fits-v5.json');
  if (typeof fits !== 'string') throw new Error('missing valid-v6-fits-v5.json');
  if (JSON.parse(fits).format !== WORKFILE_FORMAT_V6) throw new Error('valid-v6-fits-v5.json must carry the v6 label');
  files.set('valid-v5-fits-v6.json', baseContent);
  if (JSON.parse(baseContent).format !== WORKFILE_FORMAT_V5) throw new Error('the canonical downgrade must be a v5 file');

  files.set('cases.json', `${JSON.stringify(cases, null, 2)}\n`);
  return files;
}

const invokedDirectly = process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1];
if (invokedDirectly) {
  const files = await buildFixtures();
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
      console.error(`stale: contracts/manuscript-v6/${name}`);
    }
  }
  if (!write && drift > 0) process.exit(1);
  console.log(write ? 'Wrote contracts/manuscript-v6 fixtures.' : 'contracts/manuscript-v6 fixtures are current.');
}
