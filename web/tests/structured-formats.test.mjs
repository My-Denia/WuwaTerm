import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import assert from 'node:assert/strict';
import test from 'node:test';

import { longFromWorkfile } from '../lib/long-review.ts';
import { emptySemantic } from '../lib/semantic-state.js';
import { serializeWorkfile } from '../lib/manuscript.js';
import { formatsEnvelopeKey } from '../lib/kernel-sessions.ts';
import { setSharedTextKernelClientOverride } from '../lib/structure-worker-client.ts';
import { WuwaTermKernelError, loadKernel } from '../lib/wasm/index.mjs';
import {
  MAX_PROOFSHEET_NOTE_BYTES,
  MAX_PROOFSHEET_SEGMENT_NOTES,
  StructuredFormatError,
  buildProofsheetSegmentNotes,
  defaultSrtQaPreset,
  exportProofsheetDocument,
  exportStructuredDocument,
  isReservedWuwaTermJson,
  parseCsv,
  parseSrt,
  parseStructuredFile,
  parseStructuredJson,
  parseTsv,
  reconfigureCsvColumns,
  runSubtitleQaDocument,
  truncateUtf8Bytes,
  validateStructuredSlots,
} from '../lib/structured-formats.ts';
import { createWorkbenchController, currentSubtitleQaView, effectiveSubtitleQaPreset } from '../lib/workbench-controller.ts';
import { captureSegmentRowSnapshotStamp } from '../lib/workbench-segment-filter.ts';
import { scalarOffset } from '../lib/workbench-model.ts';
import { directionOf } from '../lib/direction.js';

function fileFromText(name, text) {
  const bytes = new TextEncoder().encode(text);
  return {
    name,
    size: bytes.byteLength,
    arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  };
}

async function errorCode(fn) {
  try {
    await fn();
  } catch (err) {
    assert.ok(err instanceof StructuredFormatError, `expected StructuredFormatError, got ${err}`);
    return err.code;
  }
  assert.fail('expected StructuredFormatError to be thrown');
}

test('WASM structured-formats round-trips representative SRT, CSV/TSV, and key-value JSON and surfaces kernel errors', async () => {
  // SRT with BOM + CRLF + coordinates + monolingual & bilingual export + CPS metrics
  const crlfSrt = '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500 X1:100\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n声骸\r\n';
  const srt = await parseSrt(crlfSrt, 'pv-ep01.srt', { includeSrtMetrics: true });
  assert.equal(srt.envelope.kind, 'srt');
  assert.equal(srt.envelope.hasBom, true);
  assert.equal(srt.envelope.eol, '\r\n');
  assert.equal(srt.envelope.srtMetrics?.[0]?.duration_ms, 2500);
  assert.equal((await exportStructuredDocument(srt.envelope, srt.source)).content, crlfSrt);
  const srtBilingual = await exportStructuredDocument(srt.envelope, 'Jinhsi\n\nEcho', { bilingual: true });
  assert.equal(srtBilingual.filename, 'pv-ep01-bilingual.srt');
  assert.ok(srtBilingual.content.includes('Jinhsi\r\n今汐\r\n'));

  // CSV with quotes, embedded newline, column switch, and slot validation
  const csvRaw = 'id,zh,en\r\n1,"今汐, 令尹",\r\n2,"第一行\n第二行",\r\n';
  const csv = await parseCsv(csvRaw, 'dialog.csv');
  assert.equal(csv.envelope.kind, 'csv');
  assert.deepEqual(csv.envelope.headers, ['id', 'zh', 'en']);
  const switched = await reconfigureCsvColumns(csv.envelope, 0, 2);
  assert.equal(switched.source, '1\n\n2');
  const csvOut = await exportStructuredDocument(csv.envelope, 'Jinhsi, Magistrate\n\nLine 1\nLine 2');
  assert.equal(csvOut.content, 'id,zh,en\r\n1,"今汐, 令尹","Jinhsi, Magistrate"\r\n2,"第一行\n第二行","Line 1\nLine 2"\r\n');
  const valid = await validateStructuredSlots(csv.envelope, 'Jinhsi\n\nLine 1\nLine 2', {
    expectedRawSha256: csv.envelope.rawSha256,
    expectedSourceSlotsSha256: csv.envelope.sourceSlotsSha256,
  });
  assert.equal(valid.valid, true);

  // TSV partial translations preserve explicit alignments
  const tsv = await parseTsv('key\tsource\ttarget\n1\t今汐\tJinhsi\n2\t声骸\t\n', 'ui.tsv');
  assert.equal(tsv.alignments?.length, 2);
  assert.equal(tsv.alignments?.[1].target, null);

  // JSON preserves 64-bit integer verbatim and rejects forbidden/reserved/unsupported inputs
  const jsonRaw = '{\n  "id": 9007199254740993,\n  "hero": "今汐"\n}\n';
  const kv = await parseStructuredJson(jsonRaw, 'strings.json');
  assert.equal((await exportStructuredDocument(kv.envelope, 'Jinhsi')).content, '{\n  "id": 9007199254740993,\n  "hero": "Jinhsi"\n}\n');
  assert.equal(isReservedWuwaTermJson({ format: 'wuwaterm-manuscript-v6' }), 'wuwaterm-manuscript-v6');
  assert.equal(await errorCode(() => parseStructuredJson('{"__proto__": {"a": "b"}}')), 'structured_forbidden_key');
  assert.equal(await errorCode(() => parseStructuredJson('{"format": "wuwaterm-termbase-v1"}')), 'structured_reserved_wuwaterm_json');
  assert.equal(await errorCode(() => parseStructuredFile('notes.xml', '<a/>')), 'structured_unsupported_type');
});

test('WorkbenchController routes structured vs reserved JSON, protects edits on column switch, and supports undo', async () => {
  const doc = createWorkbenchController({
    post: async () => { throw new Error('unexpected network call'); },
  });

  // Import SRT and edit target
  const srt = '1\n00:00:01,000 --> 00:00:03,000\n今汐\n\n2\n00:00:04,000 --> 00:00:06,000\n声骸\n';
  assert.equal((await doc.importFile(fileFromText('trailer.srt', srt))).status, 'imported');
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  doc.editText('target', 'Jinhsi\n\nEcho');

  // Reserved WuwaTerm JSONs are never stolen by key-value JSON import
  const tbOutcome = await doc.importFile(fileFromText(
    'wuwaterm-termbase.json',
    JSON.stringify({ format: 'wuwaterm-termbase-v1', schema_version: 1, updated_at: '2026-01-01T00:00:00Z', entries: [] }),
  ));
  assert.equal(tbOutcome.status, 'error');
  assert.equal(doc.getSnapshot().error?.code, 'importTermbaseInManuscript');
  assert.equal(doc.getSnapshot().structuredFormat?.kind, 'srt');

  const tmOutcome = await doc.importFile(fileFromText(
    'wuwaterm-tm.json',
    JSON.stringify({ format: 'wuwaterm-tm-v1', schema_version: 1, exported_at: '2026-01-01T00:00:00Z', entries: [] }),
  ));
  assert.equal(tmOutcome.status, 'error');
  assert.equal(doc.getSnapshot().error?.code, 'importTmInManuscript');

  const badJson = await doc.importFile(fileFromText('corrupt.json', 'not json'));
  assert.equal(badJson.status, 'error');
  assert.equal(doc.getSnapshot().error?.code, 'workfile_not_json');

  const wf = serializeWorkfile({ source: '今汐。', target: 'Jinhsi.', direction: 'en', alignments: null, choices: [], history: [] });
  assert.equal((await doc.importFile(fileFromText('saved.json', wf))).status, 'needs_confirm_workfile');

  // Importing KV JSON over dirty SRT asks confirmation; Undo restores SRT skeleton + draft
  const kvOutcome = await doc.importFile(fileFromText('strings.json', '{"id": 9007199254740993, "hero": "今汐"}'));
  assert.equal(kvOutcome.status, 'needs_confirm_structured');
  doc.replaceWithStructured(kvOutcome.pendingStructured);
  doc.editText('target', 'Jinhsi');
  assert.equal(await doc.exportStructured(), null, 'raw pasted sides need an explicit link');
  assert.ok(doc.confirmOrder(doc.getSnapshot().draft));
  const kvExport = await doc.exportStructured();
  assert.equal(kvExport?.content, '{"id": 9007199254740993, "hero": "Jinhsi"}');
  doc.undo();
  assert.equal(await doc.exportStructured(), null, 'undo also withdraws slot approval');
  doc.undo();
  doc.undo();
  assert.equal(doc.getSnapshot().structuredFormat?.kind, 'srt');
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi\n\nEcho');

  // CSV column switch: immediate when clean, gated by confirmation once edited, undoable
  const tableDoc = createWorkbenchController({ post: async () => { throw new Error('unexpected network call'); } });
  await tableDoc.importFile(fileFromText('cols.csv', 'speaker,source,note\n今汐,天光已明,开场\n长离,棋局已成,过场\n'));
  assert.equal((await tableDoc.setStructuredCsvColumns(0, -1)).status, 'updated');
  assert.equal(tableDoc.getSnapshot().draft.source, '今汐\n\n长离');
  tableDoc.editText('target', 'Jinhsi\n\nChangli');
  const gated = await tableDoc.setStructuredCsvColumns(1, -1);
  assert.equal(gated.status, 'needs_confirm');
  tableDoc.replaceWithStructured(gated.pendingStructured);
  assert.equal(tableDoc.getSnapshot().draft.source, '天光已明\n\n棋局已成');
  tableDoc.undo();
  assert.equal(tableDoc.getSnapshot().draft.target, 'Jinhsi\n\nChangli');
  assert.equal(tableDoc.getSnapshot().structuredFormat?.sourceColIndex, 0);
});

test('WorkbenchController fails closed on alignment mismatch and discards stale async exports/column switches', async () => {
  const doc = createWorkbenchController({ post: async () => { throw new Error('unexpected network call'); } });
  await doc.importFile(fileFromText('abc.json', '{"a": "A", "b": "B", "c": "C"}'));

  // Missing target slot fails closed; explicit alignment exports cleanly without shifting
  doc.editText('target', 'AA\n\nCC');
  assert.equal(await doc.exportStructured(), null);
  assert.equal(doc.getSnapshot().error?.code, 'structured_export_alignment_mismatch');

  doc.edit({
    ...doc.getSnapshot().draft,
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(1), text: 'A' }, target: { start: scalarOffset(0), end: scalarOffset(2), text: 'AA' } },
      { source: { start: scalarOffset(3), end: scalarOffset(4), text: 'B' }, target: null },
      { source: { start: scalarOffset(6), end: scalarOffset(7), text: 'C' }, target: { start: scalarOffset(4), end: scalarOffset(6), text: 'CC' } },
    ],
  });
  assert.equal((await doc.exportStructured())?.content, '{"a": "AA", "b": "B", "c": "CC"}');

  // Stale async export / column switch when document is replaced mid-flight must return null / unchanged
  const raceDoc = createWorkbenchController({ post: async () => { throw new Error('unexpected network call'); } });
  await raceDoc.importFile(fileFromText('race.csv', 'a,b\n甲,A\n乙,B\n'));
  const pendingExport = raceDoc.exportStructured();
  const pendingColSwitch = raceDoc.setStructuredCsvColumns(1, -1);
  raceDoc.replaceWithText('全新纯文本');
  assert.equal(await pendingExport, null);
  assert.equal((await pendingColSwitch).status, 'unchanged');
  assert.equal(raceDoc.getSnapshot().structuredFormat, null);
  assert.equal(raceDoc.getSnapshot().draft.source, '全新纯文本');
});

test('concurrent async CSV column switches converge to the latest selection (including switching back to the current column)', async () => {
  const root = fileURLToPath(new URL('..', import.meta.url));
  const kernel = await loadKernel(readFileSync(join(root, 'public', 'wasm', 'wuwaterm_text_kernel_wasm.wasm')));
  const doc = createWorkbenchController({ post: async () => { throw new Error('unexpected network call'); } });
  const csv = 'id,zh,fr,de\n1,今汐,FR-1,DE-1\n2,声骸,FR-2,DE-2\n';
  assert.equal((await doc.importFile(fileFromText('multi.csv', csv))).status, 'imported');
  assert.equal(doc.getSnapshot().structuredFormat?.sourceColIndex, 1);

  const gates = [];
  setSharedTextKernelClientOverride({
    formatsParse: (req) => new Promise(resolve => {
      gates.push(() => resolve({ ok: true, result: kernel.formatsParse(req) }));
    }),
  });
  try {
    // 1. User selects col 2 (FR), then concurrently selects col 3 (DE); FR resolves first -> DE must win.
    const pFr = doc.setStructuredCsvColumns(1, 2);
    const pDe = doc.setStructuredCsvColumns(1, 3);
    assert.equal(gates.length, 2);
    gates[0]();
    assert.deepEqual(await pFr, { status: 'unchanged' });
    gates[1]();
    assert.deepEqual(await pDe, { status: 'updated' });
    assert.equal(doc.getSnapshot().draft.target, 'DE-1\n\nDE-2');
    assert.equal(doc.getSnapshot().structuredFormat?.targetColIndex, 3);

    // 2. User selects col 2 (FR), then immediately selects back to current col 3 (DE) -> FR must be invalidated.
    gates.length = 0;
    const pFr2 = doc.setStructuredCsvColumns(1, 2);
    const pBackToDe = doc.setStructuredCsvColumns(1, 3);
    assert.deepEqual(await pBackToDe, { status: 'unchanged' });
    assert.equal(gates.length, 1);
    gates[0]();
    assert.deepEqual(await pFr2, { status: 'unchanged' });
    assert.equal(doc.getSnapshot().draft.target, 'DE-1\n\nDE-2');
    assert.equal(doc.getSnapshot().structuredFormat?.targetColIndex, 3);
  } finally {
    setSharedTextKernelClientOverride(null);
  }
});

test('structured kernel handle survives repeated exports and CSV switches, and evicts cleanly for another document', async () => {
  const csvRaw = 'id,zh,en\r\n1,今汐,\r\n2,声骸,\r\n';
  const csv = await parseCsv(csvRaw, 'first.csv');
  const firstTarget = 'Jinhsi\n\nEcho';
  const firstExpected = await exportStructuredDocument((await parseCsv(csvRaw, 'first.csv')).envelope, firstTarget);

  // Repeated exports reuse the one cached document and stay exact.
  for (let i = 0; i < 5; i += 1) {
    assert.deepEqual(await exportStructuredDocument(csv.envelope, firstTarget), firstExpected);
  }

  // Column switch goes through the cached document; the switched envelope
  // exports exactly like a fresh parse with the new columns.
  const switched = await reconfigureCsvColumns(csv.envelope, 0, 2);
  assert.equal(switched.envelope.targetColIndex, 2);
  const switchedExpected = await exportStructuredDocument((await parseCsv(csvRaw, 'first.csv', { sourceColIndex: 0, targetColIndex: 2 })).envelope, '1\n\n2');
  assert.deepEqual(await exportStructuredDocument(switched.envelope, '1\n\n2'), switchedExpected);

  // Another document evicts the first handle; the old envelope must fall back
  // to the stateless kernel and still produce the identical export.
  await parseSrt('1\n00:00:01,000 --> 00:00:02,000\n哦\n', 'second.srt');
  assert.deepEqual(await exportStructuredDocument(csv.envelope, firstTarget), firstExpected);
  assert.deepEqual(await exportStructuredDocument(switched.envelope, '1\n\n2'), switchedExpected);
});

test('same bytes under two file names never share a kernel document handle', async () => {
  const raw = 'id,zh,en\r\n1,今汐,\r\n2,声骸,\r\n';
  const a = await parseCsv(raw, 'a.csv');
  const b = await parseCsv(raw, 'b.csv');
  assert.equal(a.envelope.rawSha256, b.envelope.rawSha256, 'the fixture must be byte-identical');
  assert.notEqual(formatsEnvelopeKey(a.envelope), formatsEnvelopeKey(b.envelope));

  // b.csv is the cached document now. If the key ignored the file name, this
  // export would borrow b's handle and return `b-translated.csv`.
  assert.equal((await exportStructuredDocument(a.envelope, 'Jinhsi\n\nEcho')).filename, 'a-translated.csv');
  assert.equal((await exportStructuredDocument(b.envelope, 'Jinhsi\n\nEcho')).filename, 'b-translated.csv');

  // A column switch keeps the switched envelope's own identity too.
  const switched = await reconfigureCsvColumns(a.envelope, 0, 2);
  assert.equal(switched.envelope.filename, 'a.csv');
  assert.equal((await exportStructuredDocument(switched.envelope, '1\n\n2')).filename, 'a-translated.csv');
});

test('subtitle QA and proofsheet export cover handle_miss fallback, CSV BOM + formula neutralization, non-finite thresholds, and segment_notes bounds', async () => {
  const root = fileURLToPath(new URL('..', import.meta.url));
  const kernel = await loadKernel(readFileSync(join(root, 'public', 'wasm', 'wuwaterm_text_kernel_wasm.wasm')));

  const srtRaw = [
    '1',
    '00:00:01,000 --> 00:00:02,000',
    '今汐在今州城外迎战无音区残象。',
    '',
    '2',
    '00:00:01,500 --> 00:00:03,500',
    '=SUM(1,1)',
    '',
    '3',
    '00:00:04,000 --> 00:00:06,000',
    '- 好的，明白。',
    '',
  ].join('\n');
  const parsedSrt = await parseSrt(srtRaw, 'pv02.srt');
  const targetText = '今汐在今州城外迎战无音区残象，准备发动共鸣解放。\n\n=SUM(1,1)\n\n- 对话开始';

  // Direct QA findings: cue 1 exceeds CJK CPS/line limits; cue 2 overlaps cue 1.
  const qaCjk = await runSubtitleQaDocument(parsedSrt.envelope, targetText, {
    sourceText: parsedSrt.source,
    preset: 'cjk_standard',
  });
  assert.equal(qaCjk.qa_version, 'subtitle-qa-v1');
  assert.ok(qaCjk.findings.some(f => f.cue_index === 0 && f.code === 'cps_exceeded'));
  assert.ok(qaCjk.findings.some(f => f.cue_index === 1 && f.code === 'timing_overlap' && f.severity === 'error'));
  assert.equal(qaCjk.cue_metrics.length, 3);
  assert.equal(defaultSrtQaPreset('zh'), 'cjk_standard');
  assert.equal(defaultSrtQaPreset('en'), 'latin_standard');

  // Non-finite thresholds must fail closed both at the adapter and raw kernel wrapper.
  for (const bad of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
    assert.equal(
      await errorCode(() => runSubtitleQaDocument(parsedSrt.envelope, targetText, {
        preset: 'cjk_standard',
        thresholds: { max_cps: bad },
      })),
      'structured_invalid_request',
    );
    assert.equal(
      await errorCode(() => exportProofsheetDocument(parsedSrt.envelope, targetText, {
        qaConfig: { preset: 'cjk_standard', thresholds: { max_cps: bad } },
      })),
      'structured_invalid_request',
    );
    assert.throws(
      () => kernel.formatsSrtQa({ raw: srtRaw, kind: 'srt', target: targetText, preset: 'cjk_standard', thresholds: { max_cps: bad } }),
      WuwaTermKernelError,
    );
    assert.throws(
      () => kernel.formatsExportProofsheet({ raw: srtRaw, kind: 'srt', target: targetText, qa_config: { preset: 'cjk_standard', thresholds: { max_cps: bad } } }),
      WuwaTermKernelError,
    );
  }

  // Proofsheet CSV: UTF-8 BOM + localized headers + formula neutralization (=SUM(1,1), - 对话) + QA flags + segment_notes.
  const proofsheet = await exportProofsheetDocument(parsedSrt.envelope, targetText, {
    sourceText: parsedSrt.source,
    delimiter: ',',
    includeBom: true,
    headerLocale: 'zh',
    neutralizeFormulas: true,
    qaConfig: { preset: 'cjk_standard' },
    segmentNotes: { 0: '结构：占位符缺失', 1: '=HYPERLINK("bad")' },
  });
  assert.equal(proofsheet.filename, 'pv02-proofsheet.csv');
  assert.equal(proofsheet.includeBom, true);
  assert.equal(proofsheet.columnCount, 12);
  assert.equal(proofsheet.rowCount, 3);
  assert.ok(proofsheet.content.startsWith('\uFEFF序号,开始,结束,时长(秒),原文,译文,状态,CPS,最长行字符数,行数,QA 标记,校对备注\r\n'));
  assert.ok(proofsheet.content.includes("'=SUM(1,1)"), 'formula cell starting with = must be neutralized');
  assert.ok(proofsheet.content.includes("'- 对话开始"), 'cell starting with - must be neutralized');
  assert.ok(proofsheet.content.includes(`"'=HYPERLINK(""bad"")"`), 'formula inside lqa_notes must also be neutralized');
  assert.ok(proofsheet.content.includes('timing_overlap'), 'SRT qa_flags column carries finding codes');

  // Verify handle -> handle_miss -> stateless fallback for both QA and proofsheet.
  let qaHandleMisses = 0;
  let qaStatelessCalls = 0;
  let psHandleMisses = 0;
  let psStatelessCalls = 0;
  setSharedTextKernelClientOverride({
    formatsSrtQaHandle: async () => {
      qaHandleMisses += 1;
      return { ok: false, reason: 'handle_miss' };
    },
    formatsSrtQa: async (req) => {
      qaStatelessCalls += 1;
      return { ok: true, result: kernel.formatsSrtQa(req) };
    },
    formatsExportProofsheetHandle: async () => {
      psHandleMisses += 1;
      return { ok: false, reason: 'handle_miss' };
    },
    formatsExportProofsheet: async (req) => {
      psStatelessCalls += 1;
      return { ok: true, result: kernel.formatsExportProofsheet(req) };
    },
  });
  try {
    const qaFallback = await runSubtitleQaDocument(parsedSrt.envelope, targetText, {
      sourceText: parsedSrt.source,
      preset: 'cjk_standard',
    });
    assert.deepEqual(qaFallback, qaCjk);
    assert.equal(qaHandleMisses, 1);
    assert.equal(qaStatelessCalls, 1);

    const psFallback = await exportProofsheetDocument(parsedSrt.envelope, targetText, {
      sourceText: parsedSrt.source,
      delimiter: ',',
      includeBom: true,
      headerLocale: 'zh',
      neutralizeFormulas: true,
      qaConfig: { preset: 'cjk_standard' },
      segmentNotes: { 0: '结构：占位符缺失', 1: '=HYPERLINK("bad")' },
    });
    assert.deepEqual(psFallback, proofsheet);
    assert.equal(psHandleMisses, 1);
    assert.equal(psStatelessCalls, 1);
  } finally {
    setSharedTextKernelClientOverride(null);
  }

  // segment_notes boundaries: <= 512 entries, <= 1024 UTF-8 bytes, all C0 (including \t) cleaned, out-of-range indices dropped.
  const shortCleanedNotes = buildProofsheetSegmentNotes({
    slotCount: 3,
    consistencyScan: {
      issues: [{
        kind: 'termbase_drift',
        id: 'tb:short',
        entryId: 'e-short',
        source: '今\u0000汐\u0007\t令尹\r\n一',
        rawTarget: 'X',
        expectedTarget: 'Jin\u0001hsi\tMagistrate\nLine',
        entryKind: 'community_term',
        segmentIndices: [0],
        segments: [],
      }],
      inconsistencies: [],
      termbaseDrifts: [],
      scannedSegments: 3,
    },
    lang: 'zh',
  });
  assert.deepEqual(shortCleanedNotes, { 0: '我的术语：「今汐 令尹 一」应为「Jinhsi Magistrate Line」' });
  assert.equal(/[\u0000-\u001F]/u.test(shortCleanedNotes[0]), false, 'zero C0 control characters including TAB may survive');

  const hugeLayer1 = Array.from({ length: 600 }, (_, index) => ({
    index,
    result: {
      findings: [{ rule_id: 'placeholder_missing', source_span: null, target_span: null }],
      omitted: 0,
      layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
    },
  }));
  const longSurface = '鸣潮术语'.repeat(160);
  const builtNotes = buildProofsheetSegmentNotes({
    slotCount: 600,
    layer1: hugeLayer1,
    consistencyScan: {
      issues: [{
        kind: 'termbase_drift',
        id: 'tb:1',
        entryId: 'e1',
        source: longSurface,
        rawTarget: 'X',
        expectedTarget: '超长译文'.repeat(160),
        entryKind: 'community_term',
        segmentIndices: [0, 511, 512, 599, -1],
        segments: [],
      }],
      inconsistencies: [],
      termbaseDrifts: [],
      scannedSegments: 600,
    },
    lang: 'zh',
  });
  assert.ok(builtNotes);
  const noteKeys = Object.keys(builtNotes).map(Number);
  assert.equal(noteKeys.length, MAX_PROOFSHEET_SEGMENT_NOTES);
  assert.equal(Math.max(...noteKeys), MAX_PROOFSHEET_SEGMENT_NOTES - 1);
  const encoder = new TextEncoder();
  for (const val of Object.values(builtNotes)) {
    assert.ok(encoder.encode(val).byteLength <= MAX_PROOFSHEET_NOTE_BYTES, 'note exceeds 1024 UTF-8 bytes');
    assert.equal(/[\u0000-\u001F]/u.test(val), false, 'all C0 control chars must be stripped or replaced');
  }
  const truncated = truncateUtf8Bytes('今汐😀'.repeat(300), MAX_PROOFSHEET_NOTE_BYTES);
  assert.ok(encoder.encode(truncated).byteLength <= MAX_PROOFSHEET_NOTE_BYTES);
  assert.ok(truncated.endsWith('…'));
});

test('WorkbenchController unifies Subtitle QA freshness, invalidates in-flight proofsheet export on preset switch, and excludes stale notes', async () => {
  const root = fileURLToPath(new URL('..', import.meta.url));
  const kernel = await loadKernel(readFileSync(join(root, 'public', 'wasm', 'wuwaterm_text_kernel_wasm.wasm')));
  const doc = createWorkbenchController({
    initialCapabilities: ['structure-check-v1'],
    post: async () => { throw new Error('unexpected network call'); },
    localStructureCheck: async (segments) => ({
      ok: true,
      result: kernel.checkStructureBatch(segments, { maxFindings: 16, includeUtf16: false }),
    }),
  });

  // Non-SRT: hidden.
  assert.deepEqual(currentSubtitleQaView(doc.getSnapshot()), { status: 'hidden' });

  const srtRaw = '1\n00:00:01,000 --> 00:00:02,000\n今汐 3 个声骸\n\n2\n00:00:03,000 --> 00:00:05,000\n声骸 7 枚\n';
  assert.equal((await doc.importFile(fileFromText('race-qa.srt', srtRaw))).status, 'imported');
  // Freshly imported SRT before first QA resolves must report loading (never false pass).
  assert.equal(currentSubtitleQaView(doc.getSnapshot()).status, 'loading');

  doc.editText('target', '一二三四五六七八九十一二三四五六七八\n\nEcho');
  assert.ok(doc.confirmOrder(doc.getSnapshot().draft));
  assert.equal(currentSubtitleQaView(doc.getSnapshot()).status, 'loading');

  // Out-of-order async QA replies & preset switching mid-flight during proofsheet export (success & failure).
  const qaGates = [];
  const abortedSignals = [];
  const proofsheetGates = [];
  const proofsheetAborts = [];
  setSharedTextKernelClientOverride({
    formatsSrtQaHandle: (_key, req, signal) => new Promise(resolve => {
      signal?.addEventListener('abort', () => abortedSignals.push(req.preset), { once: true });
      qaGates.push(() => resolve({ ok: true, result: kernel.formatsSrtQa({ raw: srtRaw, kind: 'srt', ...req }) }));
    }),
    formatsExportProofsheetHandle: (_key, req, signal) => new Promise(resolve => {
      signal?.addEventListener('abort', () => proofsheetAborts.push(req.qa_config?.preset ?? 'none'), { once: true });
      proofsheetGates.push({
        succeed: () => resolve({ ok: true, result: kernel.formatsExportProofsheet({ raw: srtRaw, kind: 'srt', ...req }) }),
        fail: () => resolve({ ok: false, reason: 'execution_failed' }),
      });
    }),
  });
  try {
    const pFirst = doc.runSubtitleQa({ preset: 'cjk_strict' });
    assert.equal(currentSubtitleQaView(doc.getSnapshot()).status, 'loading');
    const pSecond = doc.runSubtitleQa({ preset: 'latin_standard' });
    assert.equal(qaGates.length, 2);
    assert.deepEqual(abortedSignals, ['cjk_strict'], 'starting a newer QA run must abort the prior AbortSignal');
    // Resolve newer request first, then older request.
    qaGates[1]();
    const secondRes = await pSecond;
    assert.ok(secondRes);
    assert.equal(secondRes.preset, 'latin_standard');
    assert.equal(currentSubtitleQaView(doc.getSnapshot()).status, 'ready');

    qaGates[0]();
    assert.equal(await pFirst, null, 'stale QA reply must return null');
    assert.equal(doc.getSnapshot().subtitleQa.preset, 'latin_standard', 'stale QA reply must never overwrite newer preset state');

    // Editing target or switching preset immediately marks the unified view loading (never shows old findings).
    doc.setSubtitleQaPreset('cjk_standard');
    assert.deepEqual(currentSubtitleQaView(doc.getSnapshot()), { status: 'loading', preset: 'cjk_standard' });

    // Switching preset while proofsheet export is in flight aborts and silently discards both success and failure replies.
    doc.setNotice(null);
    doc.setError(null);
    const pendingSuccess = doc.exportProofsheet({ delimiter: ',' });
    assert.equal(proofsheetGates.length, 1);
    doc.setSubtitleQaPreset('cjk_strict');
    assert.deepEqual(proofsheetAborts, ['cjk_standard']);
    proofsheetGates[0].succeed();
    assert.equal(await pendingSuccess, null, 'proofsheet export invalidated by preset switch must resolve null');
    assert.equal(doc.getSnapshot().notice, null, 'stale proofsheet export must not emit success notice');
    assert.equal(doc.getSnapshot().error, null);

    proofsheetGates.length = 0;
    const pendingFail = doc.exportProofsheet({ delimiter: ',' });
    assert.equal(proofsheetGates.length, 1);
    doc.setSubtitleQaPreset('latin_strict');
    proofsheetGates[0].fail();
    assert.equal(await pendingFail, null);
    assert.equal(doc.getSnapshot().error, null, 'stale proofsheet failure after preset switch must not surface error');

    // Proofsheet export started before a document replacement must resolve null and not touch notice/error.
    proofsheetGates.length = 0;
    const pendingReplace = doc.exportProofsheet({ delimiter: ',' });
    assert.equal(proofsheetGates.length, 1);
    doc.replaceWithText('替换后的纯文本');
    proofsheetGates[0].succeed();
    assert.equal(await pendingReplace, null);
    assert.equal(doc.getSnapshot().structuredFormat, null);
    assert.deepEqual(currentSubtitleQaView(doc.getSnapshot()), { status: 'hidden' });
  } finally {
    setSharedTextKernelClientOverride(null);
  }

  // Stale deferred notes guard: after an edit, stale consistencyScan is excluded and Layer 1 is recomputed for live draft.
  const staleImport = await doc.importFile(fileFromText('stale-notes.srt', srtRaw));
  assert.equal(staleImport.status, 'needs_confirm_structured');
  doc.replaceWithStructured(staleImport.pendingStructured);
  doc.edit({
    ...doc.getSnapshot().draft,
    target: 'Jinhsi Echo\n\nEcho',
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(8), text: '今汐 3 个声骸' }, target: { start: scalarOffset(0), end: scalarOffset(11), text: 'Jinhsi Echo' } },
      { source: { start: scalarOffset(10), end: scalarOffset(16), text: '声骸 7 枚' }, target: { start: scalarOffset(13), end: scalarOffset(17), text: 'Echo' } },
    ],
  });
  await doc.runStructureChecks();
  const staleStamp = captureSegmentRowSnapshotStamp(doc.getSnapshot());
  const staleConsistency = {
    issues: [{
      kind: 'termbase_drift',
      id: 'tb:stale',
      entryId: 'e1',
      source: '今汐',
      rawTarget: 'Jinhsi',
      expectedTarget: 'OLD_STALE_NOTE',
      entryKind: 'community_term',
      segmentIndices: [0, 1],
      segments: [],
    }],
    inconsistencies: [],
    termbaseDrifts: [],
    scannedSegments: 2,
  };
  const staleLayer1 = [{
    index: 0,
    result: {
      findings: [{ rule_id: 'tag_unbalanced', source_span: null, target_span: null }],
      omitted: 0,
      layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
    },
  }];
  // Edit segment 0 while leaving segment 1 untouched: `staleStamp` is now behind live state.
  doc.edit({
    ...doc.getSnapshot().draft,
    target: 'Jinhsi 3 Echoes\n\nEcho',
    alignments: [
      { source: { start: scalarOffset(0), end: scalarOffset(8), text: '今汐 3 个声骸' }, target: { start: scalarOffset(0), end: scalarOffset(15), text: 'Jinhsi 3 Echoes' } },
      { source: { start: scalarOffset(10), end: scalarOffset(16), text: '声骸 7 枚' }, target: { start: scalarOffset(17), end: scalarOffset(21), text: 'Echo' } },
    ],
  });
  const exportedAfterEdit = await doc.exportProofsheet({
    delimiter: ',',
    consistencyScan: staleConsistency,
    layer1: staleLayer1,
    notesStale: true,
    notesStamp: staleStamp,
    lang: 'zh',
  });
  assert.ok(exportedAfterEdit);
  assert.equal(exportedAfterEdit.content.includes('OLD_STALE_NOTE'), false, 'stale consistencyScan notes must be excluded');
  assert.equal(exportedAfterEdit.content.includes('未闭合'), false, 'stale deferred layer1 notes must not leak onto edited segment');
  assert.ok(exportedAfterEdit.content.includes('译文缺少数字'), 'freshly recomputed Layer 1 note on untouched segment 1 must be preserved');

  // Auto QA never pins `subtitleQaPresetChoice`: switching direction from en -> zh follows `latin_standard` -> `cjk_standard`
  // and catches 16-20 CPS cues that pass Latin (20 CPS) but exceed CJK (15 CPS).
  const dirDoc = createWorkbenchController({ post: async () => { throw new Error('unexpected network call'); } });
  const oneSecSrt = '1\n00:00:01,000 --> 00:00:02,000\nLine one.\n';
  assert.equal((await dirDoc.importFile(fileFromText('dir-follow.srt', oneSecSrt))).status, 'imported');
  // An English cue follows the source to Chinese; this check starts from the other direction.
  assert.equal(directionOf(dirDoc.getSnapshot().draft), 'zh');
  dirDoc.setDirection('en');
  dirDoc.editText('target', '一二三四五六七八九十一二三四五六七八'); // 18 chars / 1s = 18 CPS
  assert.equal(dirDoc.getSnapshot().draft.direction, 'en');
  assert.equal(effectiveSubtitleQaPreset(dirDoc.getSnapshot()), 'latin_standard');
  assert.ok(dirDoc.confirmOrder(dirDoc.getSnapshot().draft));
  const enQa = await dirDoc.runSubtitleQa();
  assert.ok(enQa);
  assert.equal(enQa.preset, 'latin_standard');
  assert.equal(enQa.findings.some(f => f.code === 'cps_exceeded'), false);
  assert.equal(dirDoc.getSnapshot().subtitleQaPresetChoice, null, 'automatic QA must not lock preset choice');

  dirDoc.setDirection('zh');
  assert.equal(effectiveSubtitleQaPreset(dirDoc.getSnapshot()), 'cjk_standard');
  assert.deepEqual(currentSubtitleQaView(dirDoc.getSnapshot()), { status: 'loading', preset: 'cjk_standard' });
  const zhQa = await dirDoc.runSubtitleQa();
  assert.ok(zhQa);
  assert.equal(zhQa.preset, 'cjk_standard');
  assert.equal(zhQa.findings.some(f => f.code === 'cps_exceeded'), true, '18 CPS must be flagged after switching direction to zh');
  assert.equal(currentSubtitleQaView(dirDoc.getSnapshot()).status, 'ready');
  dirDoc.dispose();
  doc.dispose();
});

test('switching clean CSV columns still asks before discarding long review history', async () => {
  const file = JSON.parse(readFileSync(new URL('../contracts/manuscript-v3/valid-v3-all-parts.json', import.meta.url), 'utf8'));
  const { source, target, envelope } = await parseCsv('source,note\n今汐,开场\n', 'lines.csv');
  const draft = { source, target, direction: 'en', alignments: null };
  const long = longFromWorkfile({ ...file, ...draft });
  assert.ok(long.history.length > 0);
  const doc = createWorkbenchController();
  doc.replaceWithWorkfile({
    draft, structuredFormat: envelope, semantic: { ...emptySemantic(), long },
    choices: [], reports: [], importedBody: null,
  });
  assert.equal((await doc.setStructuredCsvColumns(1, -1)).status, 'needs_confirm');
  assert.equal(doc.getSnapshot().draft.source, source);
  assert.deepEqual(doc.getSnapshot().semantic.long.history, long.history);
  doc.dispose();
});
