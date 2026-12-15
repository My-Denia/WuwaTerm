import assert from 'node:assert/strict';
import test from 'node:test';
import {
  MAX_TERMBASE_BYTES,
  MAX_TERMBASE_ENTRIES,
  TermbaseError,
  findSameSourceTermbaseEntry,
  selectUserGlossaryReferences,
  validateTermbase,
} from '../lib/termbase.ts';
import {
  detectTermbaseDelimiter,
  mergeTermbaseEntries,
  parseTermbaseCsvBytes,
  parseTermbaseCsvText,
  planTermbaseMerge,
  serializeTermbaseCsv,
  summarizeTermbaseImport,
} from '../lib/termbase-csv.ts';

const STAMP = new Date('2026-12-14T00:00:00Z');

test('CSV export writes UTF-8 BOM + CRLF + RFC 4180 escaping and round-trips losslessly', async () => {
  const entries = [
    {
      id: 'tb-001',
      source: '主C',
      target: 'Main DPS, "Carry"',
      direction: 'en',
      kind: 'preferred_term',
      note: 'Guide shorthand\nLine 2',
      updated_at: '2026-12-14T00:00:00Z',
    },
    {
      id: 'tb-002',
      source: 'Burst Window',
      target: '爆发窗口',
      direction: 'zh',
      kind: 'do_not_translate',
      note: ' hi ',
      updated_at: '2026-12-14T00:00:00Z',
    },
  ];
  const csv = await serializeTermbaseCsv(entries);
  assert.equal(csv.charCodeAt(0), 0xfeff, 'CSV export must include UTF-8 BOM for Excel');
  assert.ok(csv.includes('\r\n'), 'CSV export should use RFC 4180 CRLF');

  const bytes = new TextEncoder().encode(csv);
  const parsed = await parseTermbaseCsvBytes(bytes, { filename: 'wuwaterm-termbase.csv', now: STAMP });
  assert.equal(parsed.ok, true);
  assert.equal(parsed.hasBom, true);
  assert.equal(parsed.hasHeader, true);
  assert.equal(parsed.delimiter, ',');
  assert.deepEqual(
    parsed.termbase.entries.map(({ source, target, direction, kind, note }) => ({ source, target, direction, kind, note })),
    entries.map(({ source, target, direction, kind, note }) => ({ source, target, direction, kind, note })),
  );
  assert.doesNotThrow(() => validateTermbase(parsed.termbase));
});

test('CSV/TSV parser supports Chinese header aliases, bilingual zh/en headers, TSV tabs, and headerless 2-column tables', async () => {
  // Chinese header aliases + Chinese direction/kind values + UTF-8 BOM.
  const zhCsv = '\uFEFF原文,译文,方向,类型,备注\n声骸,Echo,中译英,偏好译法,社区常用\nQuickswap,合轴,英译中,社区用语,\n';
  const r1 = await parseTermbaseCsvText(zhCsv, { now: STAMP });
  assert.equal(r1.ok, true);
  assert.equal(r1.hasHeader, true);
  assert.equal(r1.termbase.entries.length, 2);
  assert.deepEqual(r1.termbase.entries[0], {
    id: 'tb-001', source: '声骸', target: 'Echo', direction: 'en', kind: 'preferred_term', note: '社区常用', updated_at: '2026-12-14T00:00:00Z',
  });
  assert.deepEqual(r1.termbase.entries[1], {
    id: 'tb-002', source: 'Quickswap', target: '合轴', direction: 'zh', kind: 'community_term', note: '', updated_at: '2026-12-14T00:00:00Z',
  });

  // TSV auto-detection with comma inside a cell.
  const tsv = 'Source\tTarget\tNote\n今汐\tJinhsi, Magistrate\tRole note\n';
  assert.equal(detectTermbaseDelimiter(tsv, 'glossary.tsv'), '\t');
  const r2 = await parseTermbaseCsvText(tsv, { filename: 'glossary.tsv', now: STAMP });
  assert.equal(r2.ok, true);
  assert.equal(r2.delimiter, '\t');
  assert.equal(r2.termbase.entries[0].target, 'Jinhsi, Magistrate');
  assert.equal(r2.termbase.entries[0].direction, 'en');

  // Headerless two-column CSV infers direction from source script.
  const headerless = '共鸣回路,Forte Circuit\nConcertos,协奏\n';
  const r3 = await parseTermbaseCsvText(headerless, { now: STAMP });
  assert.equal(r3.ok, true);
  assert.equal(r3.hasHeader, false);
  assert.equal(r3.termbase.entries[0].direction, 'en');
  assert.equal(r3.termbase.entries[1].direction, 'zh');

  // Bilingual zh,en header sets default direction.
  const bilingual = 'en,zh\nRover,漂泊者\n';
  const r4 = await parseTermbaseCsvText(bilingual, { now: STAMP });
  assert.equal(r4.ok, true);
  assert.equal(r4.hasHeader, true);
  assert.equal(r4.termbase.entries[0].direction, 'zh');
});

test('CSV/TSV parser fails closed with exact physical line numbers and never swallows invalid rows', async () => {
  // Row 2 has a 2-line quoted note, so the following invalid rows start at line 4, 5, 6, 7.
  const badCsv = [
    'source,target,direction,kind,note',
    '正常词,Normal,en,community_term,"Line 1',
    'Line 2"',
    '缺译文,,en,community_term,',
    '错方向,BadDir,jp,community_term,',
    '错类型,BadKind,en,official_lock,',
    `${'超'.repeat(121)},TooLong,en,community_term,`,
  ].join('\n');

  const res = await parseTermbaseCsvText(badCsv, { now: STAMP });
  assert.equal(res.ok, false);
  assert.equal(res.errorCode, 'csv_row_errors');
  assert.equal(res.totalRowErrors, 4);
  assert.deepEqual(
    res.rowErrors.map(e => ({ line: e.line, field: e.field, reason: e.reason })),
    [
      { line: 4, field: 'target', reason: 'missing_target' },
      { line: 5, field: 'direction', reason: 'invalid_direction' },
      { line: 6, field: 'kind', reason: 'invalid_kind' },
      { line: 7, field: 'source', reason: 'field_too_long' },
    ],
  );

  // NUL, lone surrogate, and illegal control characters report exact lines.
  const nulRes = await parseTermbaseCsvText('source,target\nok,ok\na\u0000b,c\n');
  assert.equal(nulRes.ok, false);
  assert.equal(nulRes.errorCode, 'csv_row_errors');
  assert.equal(nulRes.rowErrors[0].line, 3);
  assert.equal(nulRes.rowErrors[0].reason, 'nul_char');

  const surRes = await parseTermbaseCsvText('source,target\na,\uD800b\n');
  assert.equal(surRes.ok, false);
  assert.equal(surRes.rowErrors[0].line, 2);
  assert.equal(surRes.rowErrors[0].reason, 'lone_surrogate');

  const ctrlRes = await parseTermbaseCsvText('source,target\na,b\u0007c\n');
  assert.equal(ctrlRes.ok, false);
  assert.equal(ctrlRes.rowErrors[0].reason, 'control_char');

  // Unclosed quote reports syntax error with line number.
  const syntaxRes = await parseTermbaseCsvText('source,target\nok,ok\n"unclosed,val\n');
  assert.equal(syntaxRes.ok, false);
  assert.equal(syntaxRes.errorCode, 'csv_syntax_error');
  assert.equal(syntaxRes.syntaxLine, 3);

  // Size, entry count, and UTF-8 byte limits fail closed.
  const tooLarge = await parseTermbaseCsvBytes(new Uint8Array(MAX_TERMBASE_BYTES + 1).fill(0x61));
  assert.equal(tooLarge.ok, false);
  assert.equal(tooLarge.errorCode, 'csv_too_large');

  const badUtf8 = await parseTermbaseCsvBytes(new Uint8Array([0xff, 0xfe, 0x41]));
  assert.equal(badUtf8.ok, false);
  assert.equal(badUtf8.errorCode, 'csv_invalid_utf8');

  const tooManyRows = ['source,target', ...Array.from({ length: MAX_TERMBASE_ENTRIES + 1 }, (_, i) => `s${i},t${i}`)].join('\n');
  const tooMany = await parseTermbaseCsvText(tooManyRows);
  assert.equal(tooMany.ok, false);
  assert.equal(tooMany.errorCode, 'csv_too_many_entries');

  // Extra non-empty columns beyond declared header width fail closed with exact line number.
  const extraCol = await parseTermbaseCsvText('source,target\n声骸,Echo, Core\n');
  assert.equal(extraCol.ok, false);
  assert.equal(extraCol.errorCode, 'csv_row_errors');
  assert.deepEqual(
    extraCol.rowErrors.map(e => ({ line: e.line, field: e.field, reason: e.reason })),
    [{ line: 2, field: 'row', reason: 'extra_columns' }],
  );

  // Comma-only row is NOT treated as blank and fails closed; genuinely empty physical lines are skipped.
  const commaRow = await parseTermbaseCsvText('source,target\n声骸,Echo\n\n,\n');
  assert.equal(commaRow.ok, false);
  assert.equal(commaRow.errorCode, 'csv_row_errors');
  assert.deepEqual(
    commaRow.rowErrors.map(e => ({ line: e.line, field: e.field, reason: e.reason })),
    [
      { line: 4, field: 'source', reason: 'missing_source' },
      { line: 4, field: 'target', reason: 'missing_target' },
    ],
  );
});

test('merge planner enforces first-entry-wins semantics and keeps preview and execution identical', () => {
  const existing = [
    { id: 'tb-001', source: '声骸', target: 'FirstOld', direction: 'en', kind: 'community_term', note: '', updated_at: '2026-12-01T00:00:00Z' },
    { id: 'tb-002', source: '声骸', target: 'SecondOld', direction: 'en', kind: 'community_term', note: '', updated_at: '2026-12-02T00:00:00Z' },
  ];
  const incoming = [
    { id: 'tb-010', source: '声骸', target: 'UpdatedEcho', direction: 'en', kind: 'preferred_term', note: ' hi ', updated_at: '2026-12-14T00:00:00Z' },
  ];

  const preview = summarizeTermbaseImport(existing, incoming);
  const plan = planTermbaseMerge(existing, incoming, { now: STAMP });
  const merged = mergeTermbaseEntries(existing, incoming, STAMP);

  assert.deepEqual(preview, {
    incomingCount: 1,
    added: 0,
    updated: 1,
    unchanged: 0,
    officialCollisions: 0,
    capacityError: null,
  });
  assert.equal(plan.capacityError, null);
  assert.equal(merged.updated, plan.updated);
  assert.equal(merged.entries[0].id, 'tb-001');
  assert.equal(merged.entries[0].target, 'UpdatedEcho');
  assert.equal(merged.entries[0].note, ' hi ');
  assert.equal(merged.entries[1].target, 'SecondOld');
  // First-entry-wins ensures termbase lookups immediately observe the merged rendering.
  assert.equal(findSameSourceTermbaseEntry(merged.entries, { source: '声骸', direction: 'en' })?.target, 'UpdatedEcho');
  assert.equal(selectUserGlossaryReferences(merged.entries, '装备声骸', 'en')[0]?.target, 'UpdatedEcho');
});

test('multi-row community CSV imports cleanly with zero field drift and merges with official collision summary', async () => {
  const rows = ['source,target,direction,kind,note'];
  for (let i = 0; i < 50; i += 1) {
    rows.push(`社区词${i},"Community Term ${i}, ""v1""",en,community_term,备注 ${i}`);
  }
  const parsed = await parseTermbaseCsvText(`\uFEFF${rows.join('\r\n')}`, { now: STAMP });
  assert.equal(parsed.ok, true);
  assert.equal(parsed.termbase.entries.length, 50);
  assert.equal(parsed.termbase.entries[49].target, 'Community Term 49, "v1"');

  const existing = [
    { id: 'tb-001', source: '社区词0', target: 'Old Rendering', direction: 'en', kind: 'community_term', note: 'Keep me', updated_at: '2026-12-01T00:00:00Z' },
    { id: 'tb-002', source: '社区词1', target: 'Community Term 1, "v1"', direction: 'en', kind: 'community_term', note: '备注 1', updated_at: '2026-12-01T00:00:00Z' },
  ];
  const incoming = [
    { id: 'tb-001', source: '社区词0', target: 'New Rendering', direction: 'en', kind: 'preferred_term', note: '', updated_at: '2026-12-14T00:00:00Z' },
    { id: 'tb-002', source: '社区词1', target: 'Community Term 1, "v1"', direction: 'en', kind: 'community_term', note: '备注 1', updated_at: '2026-12-14T00:00:00Z' },
    { id: 'tb-003', source: '今汐', target: 'Custom Jinhsi', direction: 'en', kind: 'preferred_term', note: '', updated_at: '2026-12-14T00:00:00Z' },
  ];
  const officialTerms = [{ zh: '今汐', en: 'Jinhsi' }];
  const summary = summarizeTermbaseImport(existing, incoming, officialTerms);
  assert.deepEqual(summary, {
    incomingCount: 3,
    added: 1,
    updated: 1,
    unchanged: 1,
    officialCollisions: 1,
    capacityError: null,
  });

  const merged = mergeTermbaseEntries(existing, incoming, STAMP);
  assert.equal(merged.added, 1);
  assert.equal(merged.updated, 1);
  assert.equal(merged.unchanged, 1);
  assert.equal(merged.entries.length, 3);
  assert.equal(merged.entries[0].id, 'tb-001');
  assert.equal(merged.entries[0].target, 'New Rendering');
  assert.equal(merged.entries[0].note, 'Keep me', 'empty incoming note preserves existing note on merge');
  assert.equal(merged.entries[2].id, 'tb-003');
  assert.equal(merged.entries[2].source, '今汐');
});

test('import preview and merge execution agree on 2,000-entry and 1 MiB capacity limits', () => {
  // 2,000-entry limit: adding a 2,001st entry reports capacityError in preview and throws on merge;
  // updating an existing entry at 2,000 stays valid.
  const full = Array.from({ length: MAX_TERMBASE_ENTRIES }, (_, i) => ({
    id: `tb-${String(i + 1).padStart(4, '0')}`,
    source: `词条${i}`,
    target: `Term ${i}`,
    direction: 'en',
    kind: 'community_term',
    note: '',
    updated_at: '2026-12-01T00:00:00Z',
  }));
  const extraNew = [{
    id: 'tb-new',
    source: '新增词条',
    target: 'New Term',
    direction: 'en',
    kind: 'community_term',
    note: '',
    updated_at: '2026-12-14T00:00:00Z',
  }];
  const overEntriesPreview = summarizeTermbaseImport(full, extraNew);
  assert.equal(overEntriesPreview.added, 1);
  assert.equal(overEntriesPreview.capacityError?.code, 'termbase_too_many_entries');
  assert.throws(
    () => mergeTermbaseEntries(full, extraNew, STAMP),
    err => err instanceof TermbaseError && err.code === 'termbase_too_many_entries',
  );

  const inPlaceUpdate = [{
    id: 'tb-upd',
    source: '词条0',
    target: 'Updated Term 0',
    direction: 'en',
    kind: 'preferred_term',
    note: '',
    updated_at: '2026-12-14T00:00:00Z',
  }];
  assert.equal(summarizeTermbaseImport(full, inPlaceUpdate).capacityError, null);
  assert.equal(mergeTermbaseEntries(full, inPlaceUpdate, STAMP).entries.length, MAX_TERMBASE_ENTRIES);

  // 1 MiB byte limit: fewer than 2,000 entries whose combined serialized JSON exceeds MAX_TERMBASE_BYTES.
  // Each entry uses 4-byte astral characters (~1.8 KiB/entry -> 400 + 300 entries > 1 MiB while each side < 1 MiB).
  const bigEntry = (prefix, i) => ({
    id: `${prefix}-${i}`,
    source: `${prefix}${i}-${'\u{20BB7}'.repeat(100)}`,
    target: '\u{20BB7}'.repeat(160),
    direction: 'en',
    kind: 'community_term',
    note: '\u{20BB7}'.repeat(160),
    updated_at: '2026-12-01T00:00:00Z',
  });
  const bigExisting = Array.from({ length: 400 }, (_, i) => bigEntry('a', i));
  const bigIncoming = Array.from({ length: 300 }, (_, i) => bigEntry('b', i));
  const overBytesPreview = summarizeTermbaseImport(bigExisting, bigIncoming);
  assert.equal(overBytesPreview.added, 300);
  assert.equal(overBytesPreview.capacityError?.code, 'termbase_too_large');
  assert.throws(
    () => mergeTermbaseEntries(bigExisting, bigIncoming, STAMP),
    err => err instanceof TermbaseError && err.code === 'termbase_too_large',
  );
});
