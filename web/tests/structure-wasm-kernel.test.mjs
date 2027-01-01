import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import {
  CAPABILITY_STRUCTURE_CHECK,
  STRUCTURE_CHECK_VERSION,
  STRUCTURE_LIMITS,
  validStructureCheckResponse,
} from '../lib/structure-check.js';
import { structurePlan, structureViews } from '../lib/structure-layer.ts';
import {
  STRUCTURE_KERNEL_SOURCE_COMMIT,
  STRUCTURE_KERNEL_VERSION,
  STRUCTURE_KERNEL_WASM_PATH,
  STRUCTURE_KERNEL_WASM_SHA256,
  TEXT_KERNEL_REQUIRED_CAPABILITIES,
  retainSharedTextKernelClient,
  warmupTextKernel,
  createAutoScan,
  createStructureKernelClient,
  resolveStructureKernelWasmUrl,
} from '../lib/structure-worker-client.ts';
import { confirmTranslationMemoryEntry } from '../lib/translation-memory.ts';
import {
  CONSISTENCY_LQA_VERSION,
  DOCUMENT_ANCHOR_EXTRACT_VERSION,
  PROOFSHEET_EXPORT_VERSION,
  STRUCTURED_FORMATS_VERSION,
  SUBTITLE_QA_VERSION,
  loadKernel,
} from '../lib/wasm/index.mjs';
import {
  acquireFormatsDocument,
  createKernelSessions,
  exportFormatsFromSession,
  exportProofsheetFromSession,
  formatsDocumentKey,
  planLqaSession,
  reconfigureFormatsSession,
  releaseFormatsSession,
  scanLqaSession,
  srtQaFormatsFromSession,
} from '../lib/kernel-sessions.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

const ROOT = fileURLToPath(new URL('..', import.meta.url));
const WASM_PATH = join(ROOT, 'public', 'wasm', 'wuwaterm_text_kernel_wasm.wasm');
const MANIFEST_PATH = join(ROOT, 'public', 'wasm', 'manifest.json');

const sha256 = buffer => createHash('sha256').update(buffer).digest('hex');
const jsonResponse = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json' },
});

let cachedKernelPromise = null;
function loadLocalTestKernel() {
  cachedKernelPromise ??= loadKernel(readFileSync(WASM_PATH));
  return cachedKernelPromise;
}

class FakeWorker {
  constructor(handler) {
    this.handler = handler;
    this.listeners = new Map();
    this.terminated = false;
    this.messages = [];
  }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) ?? [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  emit(type, event) {
    for (const fn of this.listeners.get(type) ?? []) fn(event);
  }
  postMessage(data) {
    this.messages.push(data);
    if (!(data instanceof WebAssembly.Module)) this.handler(data, this);
  }
  terminate() {
    this.terminated = true;
  }
}

test('WASM manifest, committed binary, wrapper files, and pinned client metadata match exact SHA-256', () => {
  const manifest = JSON.parse(readFileSync(MANIFEST_PATH, 'utf8'));
  assert.equal(manifest.name, 'wuwaterm-text-kernel-wasm');
  assert.equal(manifest.source_commit, STRUCTURE_KERNEL_SOURCE_COMMIT);
  assert.equal(manifest.kernel_version, STRUCTURE_KERNEL_VERSION);

  const byName = new Map(manifest.files.map(entry => [entry.name, entry]));
  const targets = [
    ['wuwaterm_text_kernel_wasm.wasm', WASM_PATH],
    ['index.mjs', join(ROOT, 'lib', 'wasm', 'index.mjs')],
    ['index.d.mts', join(ROOT, 'lib', 'wasm', 'index.d.mts')],
  ];
  for (const [name, filePath] of targets) {
    const entry = byName.get(name);
    assert.ok(entry, `manifest must declare ${name}`);
    const bytes = readFileSync(filePath);
    assert.equal(bytes.length, entry.size, `${name} byte size must match manifest`);
    assert.equal(sha256(bytes), entry.sha256, `${name} sha256 must match manifest`);
  }
  assert.equal(byName.get('wuwaterm_text_kernel_wasm.wasm').sha256, STRUCTURE_KERNEL_WASM_SHA256);
});

test('the shipped manuscript ABI only exposes session operations', () => {
  const wasm = new WebAssembly.Module(readFileSync(WASM_PATH));
  const exports = new Map(WebAssembly.Module.exports(wasm).map(({ name, kind }) => [name, kind]));
  for (const op of ['open', 'call', 'free']) assert.equal(exports.get('wasm_manuscript_session_' + op), 'function');
  for (const name of ['wasm_manuscript', 'wasm_manuscript_release']) assert.equal(exports.has(name), false, name);
});

test('real WASM kernel 0.4.0 advertises all capabilities and runs structure-check, structured-formats, subtitle-qa, proofsheet-export, rfc4180, consistency-lqa, and anchor-extract', async () => {
  const kernel = await loadLocalTestKernel();
  const ver = kernel.version();
  assert.equal(ver.version, STRUCTURE_KERNEL_VERSION);
  assert.equal(ver.segment_limit, 1800);
  assert.equal(ver.structured_formats_version, STRUCTURED_FORMATS_VERSION);
  assert.equal(ver.consistency_lqa_version, CONSISTENCY_LQA_VERSION);
  assert.equal(ver.document_anchor_extract_version, DOCUMENT_ANCHOR_EXTRACT_VERSION);
  assert.ok(ver.capabilities.includes(SUBTITLE_QA_VERSION));
  assert.ok(ver.capabilities.includes(PROOFSHEET_EXPORT_VERSION));
  for (const cap of TEXT_KERNEL_REQUIRED_CAPABILITIES) {
    assert.ok(ver.capabilities.includes(cap), `missing capability ${cap}`);
  }

  // structured-formats-v1 & RFC 4180
  const srtRaw = '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500\r\n今汐\r\n';
  const parsedSrt = kernel.formatsParse({ raw: srtRaw, kind: 'srt', filename: 'ep01.srt', include_srt_metrics: true });
  assert.equal(parsedSrt.ok, true);
  assert.equal(parsedSrt.data.source, '今汐');
  assert.equal(parsedSrt.data.srt_metrics?.[0]?.duration_ms, 2500);
  const exportedSrt = kernel.formatsExport({ raw: srtRaw, kind: 'srt', filename: 'ep01.srt', target: 'Jinhsi' });
  assert.equal(exportedSrt.ok, true);
  assert.equal(exportedSrt.data.content, '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500\r\nJinhsi\r\n');
  const validated = kernel.formatsValidateSlots({
    raw: srtRaw,
    kind: 'srt',
    target: 'Jinhsi',
    expected_raw_sha256: parsedSrt.data.raw_sha256,
    expected_source_slots_sha256: parsedSrt.data.source_slots_sha256,
  });
  assert.equal(validated.ok, true);
  assert.equal(validated.data.valid, true);

  const formattedCsv = kernel.rfc4180FormatRows({
    rows: [['source', 'target'], ['主C', 'Main DPS, "Carry"']],
    delimiter: ',',
    eol: '\r\n',
    include_bom: true,
    trailing_newline: true,
  });
  assert.equal(formattedCsv.ok, true);
  const parsedRows = kernel.rfc4180ParseRows({ raw: formattedCsv.data.content, delimiter: ',', strip_bom: true });
  assert.equal(parsedRows.ok, true);
  assert.equal(parsedRows.data.has_bom, true);
  assert.deepEqual(parsedRows.data.rows[1].values, ['主C', 'Main DPS, "Carry"']);

  // consistency-lqa-v1 & document-anchor-extract-v1
  const lqa = kernel.lqaScan({
    direction: 'zh',
    terms: [{ direction: 'zh', source: 'Rose', target: '玫瑰', kind: 'do_not_translate' }],
    segments: [
      { source: 'Rose: Hi.', target: '玫瑰：你好。' },
      { source: 'Rose: Bye.', target: 'Rose：再见。' },
    ],
  });
  assert.equal(lqa.ok, true);
  assert.deepEqual(lqa.data.drifts['0'], [0]);
  const plan = kernel.lqaPlan({
    snapshot: {
      direction: 'zh',
      terms: [{ direction: 'zh', source: 'Rose', target: '玫瑰', kind: 'do_not_translate' }],
      segments: [{ source: 'Rose: Hi.', target: '玫瑰：你好。' }],
    },
    source: 'Rose',
    replacement: 'Rose',
    segment_indices: [0],
  });
  assert.equal(plan.ok, true);
  assert.equal(plan.data.patches.length, 1);
  assert.equal(plan.data.patches[0].expected_slice, '玫瑰');

  const anchors = kernel.anchorExtract({
    segments: [{ source_text: '## 乘霄山\n今汐：出发。', target_text: '## Mt. Firmament\nJinhsi: Move out.' }],
  });
  assert.equal(anchors.ok, true);
  assert.deepEqual(anchors.data[0].headings, [[2, '乘霄山']]);
  assert.deepEqual(anchors.data[0].renderings, [['今汐', 'Jinhsi'], ['乘霄山', 'Mt. Firmament']]);

  const segments = [
    {
      segment_id: 's0',
      source: '今汐、椿姐、守岸人一起出发。途中获得 3 个声骸。',
      target: 'Jinhsi, Camellya and the Shorekeeper set out. On the way they obtain Echoes.',
    },
    {
      segment_id: 's1',
      source: '😀前往{0}。',
      target: '😀Go there.',
    },
    {
      segment_id: 's2',
      source: '空译文测试。',
      target: '',
    },
    {
      segment_id: 's3',
      source: '第一行\n第二行',
      target: 'Single line only',
    },
    {
      segment_id: 's4',
      source: '1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18',
      target: 'no digits here',
    },
    {
      segment_id: 's5',
      source: '<b>高亮</b>',
      target: '</b>bold<b>',
    },
  ];
  const result = kernel.checkStructureBatch(segments, { maxFindings: STRUCTURE_LIMITS.findings, includeUtf16: false });
  assert.equal(result.check_version, STRUCTURE_CHECK_VERSION);
  assert.equal(validStructureCheckResponse({ request_id: 'local-wasm', ...result }, { segments }), true);

  // s0: missing number '3' at exact scalar span
  assert.deepEqual(result.segments[0].findings, [
    { rule_id: 'number_missing', source_span: { start: 19, end: 20, text: '3' }, target_span: null },
  ]);
  // s1: surrogate emoji '😀' counts as 1 Unicode scalar -> '{0}' starts at scalar index 3
  const placeholderFinding = result.segments[1].findings.find(f => f.rule_id === 'placeholder_missing');
  assert.deepEqual(placeholderFinding?.source_span, { start: 3, end: 6, text: '{0}' });
  // s2: empty target
  assert.deepEqual(result.segments[2].findings.map(f => f.rule_id), ['empty_target']);
  // s3: line count mismatch
  assert.ok(result.segments[3].findings.some(f => f.rule_id === 'line_count_mismatch'));
  // s4: capped at 16 findings with 2 omitted
  assert.equal(result.segments[4].findings.length, STRUCTURE_LIMITS.findings);
  assert.equal(result.segments[4].omitted_findings, 2);
  // s5: unbalanced tags
  assert.ok(result.segments[5].findings.some(f => f.rule_id === 'tag_unbalanced'));
});

test('resolveStructureKernelWasmUrl honors root and self-host base paths with SHA-256 cache-busting query', () => {
  const prevSelfhost = process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
  const prevBase = process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH;
  try {
    delete process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
    delete process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH;
    const rootUrl = resolveStructureKernelWasmUrl('https://wuwaterm.example/workbench');
    assert.equal(rootUrl, `https://wuwaterm.example${STRUCTURE_KERNEL_WASM_PATH}?v=${STRUCTURE_KERNEL_WASM_SHA256.slice(0, 12)}`);

    process.env.NEXT_PUBLIC_WUWATERM_SELFHOST = '1';
    process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH = '/private';
    const selfhostUrl = resolveStructureKernelWasmUrl('https://wuwaterm.example/private/');
    assert.equal(selfhostUrl, `https://wuwaterm.example/private${STRUCTURE_KERNEL_WASM_PATH}?v=${STRUCTURE_KERNEL_WASM_SHA256.slice(0, 12)}`);
  } finally {
    if (prevSelfhost === undefined) delete process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
    else process.env.NEXT_PUBLIC_WUWATERM_SELFHOST = prevSelfhost;
    if (prevBase === undefined) delete process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH;
    else process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH = prevBase;
  }
});

test('StructureKernelClient caches Worker, discards aborted stale replies, and tears down on load/worker error', async () => {
  const kernel = await loadLocalTestKernel();
  let spawned = 0;
  let lastWorker = null;
  let holdFirst = null;

  const client = createStructureKernelClient({
    workerFactory: () => {
      spawned += 1;
      lastWorker = new FakeWorker((req, worker) => {
        if (req.id === 1) {
          holdFirst = () => {
            const result = kernel.checkStructureBatch(req.segments, { maxFindings: req.maxFindings, includeUtf16: false });
            worker.emit('message', { data: { id: req.id, ok: true, result } });
          };
          return;
        }
        const result = kernel.checkStructureBatch(req.segments, { maxFindings: req.maxFindings, includeUtf16: false });
        queueMicrotask(() => worker.emit('message', { data: { id: req.id, ok: true, result } }));
      });
      return lastWorker;
    },
  });

  // 1) Aborted request settles immediately and ignores late worker reply.
  const abort1 = new AbortController();
  const p1 = client.checkBatch([{ segment_id: 's0', source: '测试 3', target: 'test' }], abort1.signal);
  abort1.abort();
  assert.deepEqual(await p1, { ok: false, reason: 'aborted' });
  holdFirst();

  // 2) Subsequent call reuses the same Worker instance and returns exact WASM result.
  const out2 = await client.checkBatch([{ segment_id: 's0', source: '获得 3 个声骸。', target: 'Obtain Echoes.' }]);
  assert.equal(spawned, 1);
  assert.equal(out2.ok, true);
  assert.equal(out2.result.segments[0].findings[0].rule_id, 'number_missing');

  assert.deepEqual(lastWorker.messages.map(data => data instanceof WebAssembly.Module ? 'module' : data.id), ['module', 1, 2]);
  // 3) A failed worker is discarded. An explicit retry gets a fresh one.
  client.dispose();
  assert.equal(lastWorker.terminated, true);

  let failSpawns = 0;
  let failingWorker = null;
  const failingClient = createStructureKernelClient({
    workerFactory: () => {
      failSpawns += 1;
      failingWorker = new FakeWorker((req, worker) => {
        queueMicrotask(() => worker.emit('message', {
          data: { id: req.id, ok: false, reason: 'wasm_load_failed', message: 'HTTP 404' },
        }));
      });
      return failingWorker;
    },
  });
  assert.deepEqual(
    await failingClient.checkBatch([{ segment_id: 's0', source: 'a', target: 'b' }]),
    { ok: false, reason: 'wasm_load_failed' },
  );
  assert.equal(failingWorker.terminated, true);
  assert.deepEqual(
    await failingClient.checkBatch([{ segment_id: 's0', source: 'a', target: 'b' }]),
    { ok: false, reason: 'wasm_load_failed' },
  );
  assert.equal(failSpawns, 2);
});

test('StructureKernelClient times out a hung Worker, tears it down, and triggers HTTP fallback', async () => {
  let hungWorker = null;
  const hungClient = createStructureKernelClient({
    timeoutMs: 25,
    workerFactory: () => {
      hungWorker = new FakeWorker(() => { /* never replies */ });
      return hungWorker;
    },
  });
  const httpCalls = [];
  const doc = createWorkbenchController({
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK],
    onPoolRefresh: () => {},
    localStructureCheck: (segments, signal) => hungClient.checkBatch(segments, signal),
    post: async (path, body) => {
      httpCalls.push(path);
      return {
        response: jsonResponse({}),
        value: {
          request_id: 'req-timeout-fallback',
          check_version: STRUCTURE_CHECK_VERSION,
          checks: ['numbers'],
          segments: body.segments.map((seg, index) => ({
            index,
            segment_id: seg.segment_id,
            findings: [{ rule_id: 'number_missing', source_span: { start: 3, end: 4, text: '3' }, target_span: null }],
            omitted_findings: 0,
            layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
          })),
        },
      };
    },
  });
  doc.editText('source', '获得 3 个声骸。');
  doc.editText('target', 'Obtain Echoes.');
  await doc.runStructureChecks();
  assert.equal(hungWorker?.terminated, true);
  assert.equal(doc.getSnapshot().structure.phase, 'done');
  assert.deepEqual(httpCalls, ['/api/structure-checks']);
  hungClient.dispose();
  assert.deepEqual(await hungClient.warmup(), { ok: false, reason: 'aborted' });
  doc.dispose();
});

test('runStructureChecks runs a 500-segment manuscript locally via WASM with 0 HTTP requests', async () => {
  const kernel = await loadLocalTestKernel();
  const httpCalls = [];
  let localCalls = 0;

  const doc = createWorkbenchController({
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK],
    onPoolRefresh: () => {},
    post: async (path, body) => {
      httpCalls.push({ path, body });
      throw new Error(`Unexpected HTTP call: ${path}`);
    },
    localStructureCheck: async (segments) => {
      localCalls += 1;
      return {
        ok: true,
        result: kernel.checkStructureBatch(segments, { maxFindings: STRUCTURE_LIMITS.findings, includeUtf16: false }),
      };
    },
  });

  // 500 distinct long paragraphs (> 1000 scalars each so segmentation-v1 keeps all 500 separate).
  const padZh = '文'.repeat(1000);
  const padEn = 'a'.repeat(1000);
  const source = Array.from({ length: 500 }, (_, i) => (i % 25 === 0 ? `获得 7 个声骸。${padZh}` : `普通段落。${padZh}`)).join('\n\n');
  const target = Array.from({ length: 500 }, () => `Obtain Echoes.${padEn}`).join('\n\n');
  doc.editText('source', source);
  doc.editText('target', target);

  const plan = structurePlan(doc.getSnapshot().draft);
  assert.equal(plan.items.length, 500);
  assert.ok(plan.batches.length >= 8, 'HTTP path would have needed >= 8 batches');

  await doc.runStructureChecks();
  const snap = doc.getSnapshot();
  assert.equal(snap.structure.phase, 'done');
  assert.equal(localCalls, 1, 'all 500 segments must run in one local WASM batch');
  assert.equal(httpCalls.length, 0, 'zero HTTP /api/structure-checks requests');

  const views = structureViews(snap.draft, snap.structure);
  assert.equal(views.length, 500);
  assert.equal(views.filter(v => v.result !== null).length, 500);
  assert.equal(views.filter(v => v.result && v.result.findings.length > 0).length, 20);
  doc.dispose();
});

test('runStructureChecks transparently falls back to HTTP on local failure or schema mismatch, and discards stale local results', async () => {
  // Part A: Local WASM failure -> automatic HTTP fallback
  const httpCalls = [];
  const docFallback = createWorkbenchController({
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK],
    onPoolRefresh: () => {},
    localStructureCheck: async () => ({ ok: false, reason: 'wasm_load_failed' }),
    post: async (path, body) => {
      httpCalls.push(path);
      return {
        response: jsonResponse({}),
        value: {
          request_id: 'req-fallback',
          check_version: STRUCTURE_CHECK_VERSION,
          checks: ['empty_target', 'numbers', 'placeholders', 'paragraphs'],
          segments: body.segments.map((seg, index) => ({
            index,
            segment_id: seg.segment_id,
            findings: [{ rule_id: 'number_missing', source_span: { start: 3, end: 4, text: '3' }, target_span: null }],
            omitted_findings: 0,
            layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
          })),
        },
      };
    },
  });
  docFallback.editText('source', '获得 3 个声骸。');
  docFallback.editText('target', 'Obtain Echoes.');
  await docFallback.runStructureChecks();
  assert.equal(docFallback.getSnapshot().structure.phase, 'done');
  assert.deepEqual(httpCalls, ['/api/structure-checks']);
  docFallback.dispose();

  // Part B: Local WASM returns invalid/tampered payload -> schema validator triggers HTTP fallback
  const mismatchHttpCalls = [];
  const docMismatch = createWorkbenchController({
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK],
    onPoolRefresh: () => {},
    localStructureCheck: async () => ({
      ok: true,
      result: {
        check_version: 'structure-check-v1',
        checks: ['numbers'],
        segments: [{
          index: 0,
          segment_id: 's0',
          findings: [{ rule_id: 'number_missing', source_span: { start: 0, end: 1, text: 'WRONG' }, target_span: null }],
          omitted_findings: 0,
          layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
        }],
      },
    }),
    post: async (path, body) => {
      mismatchHttpCalls.push(path);
      return {
        response: jsonResponse({}),
        value: {
          request_id: 'req-mismatch-fallback',
          check_version: STRUCTURE_CHECK_VERSION,
          checks: ['numbers'],
          segments: body.segments.map((seg, index) => ({
            index,
            segment_id: seg.segment_id,
            findings: [{ rule_id: 'number_missing', source_span: { start: 3, end: 4, text: '3' }, target_span: null }],
            omitted_findings: 0,
            layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
          })),
        },
      };
    },
  });
  docMismatch.editText('source', '获得 3 个声骸。');
  docMismatch.editText('target', 'Obtain Echoes.');
  await docMismatch.runStructureChecks();
  assert.equal(docMismatch.getSnapshot().structure.phase, 'done');
  assert.deepEqual(mismatchHttpCalls, ['/api/structure-checks']);
  docMismatch.dispose();

  // Part C: Stale revision cancellation when document is replaced while local WASM check is in flight
  const kernel = await loadLocalTestKernel();
  let releaseLocal;
  const docStale = createWorkbenchController({
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK],
    onPoolRefresh: () => {},
    localStructureCheck: (segments) => new Promise(resolve => {
      releaseLocal = () => resolve({
        ok: true,
        result: kernel.checkStructureBatch(segments, { maxFindings: STRUCTURE_LIMITS.findings, includeUtf16: false }),
      });
    }),
  });
  docStale.editText('source', '获得 3 个声骸。');
  docStale.editText('target', 'Obtain Echoes.');
  const inflight = docStale.runStructureChecks();
  assert.equal(docStale.getSnapshot().structure.phase, 'running');
  docStale.replaceWithText('全新文档，无数字。');
  releaseLocal();
  await inflight;
  assert.equal(docStale.getSnapshot().structure.phase, 'idle');
  assert.deepEqual(docStale.getSnapshot().structure.results, {});
  docStale.dispose();
});

test('incremental TM reuse runs unified local WASM structure verification with 0 HTTP structure calls and demotes findings', async () => {
  const kernel = await loadLocalTestKernel();
  const httpPaths = [];
  const dictRev = 'a'.repeat(64);
  const s1 = '首段：今汐共鸣效率提高 10%。';
  const t1 = 'First: Jinhsi Energy Regen +10%.';
  const s2 = '中段：获得 3 个声骸。';
  const t2Bad = 'Middle: Obtain Echoes.'; // missing number '3' -> WASM must catch and demote!

  const tmEntries = [
    confirmTranslationMemoryEntry([], {
      direction: 'en',
      sourceText: s1,
      targetText: t1,
      prevSource: null,
      nextSource: s2,
      termsDbRevision: dictRev,
      gameVersion: '3.7.0',
    }).entries[0],
    confirmTranslationMemoryEntry([], {
      direction: 'en',
      sourceText: s2,
      targetText: t2Bad,
      prevSource: s1,
      nextSource: null,
      termsDbRevision: dictRev,
      gameVersion: '3.7.0',
    }).entries[0],
  ];

  let localCalls = 0;
  const doc = createWorkbenchController({
    initialCapabilities: [CAPABILITY_STRUCTURE_CHECK],
    onPoolRefresh: () => {},
    getTmEntries: () => tmEntries,
    resolveTmAutoReuseBasis: async () => ({ currentTermsDbRevision: dictRev, currentGameVersion: '3.7.0' }),
    localStructureCheck: async (segments) => {
      localCalls += 1;
      return {
        ok: true,
        result: kernel.checkStructureBatch(segments, { maxFindings: STRUCTURE_LIMITS.findings, includeUtf16: false }),
      };
    },
    post: async (path) => {
      httpPaths.push(path);
      throw new Error(`Unexpected HTTP call: ${path}`);
    },
  });

  doc.editText('source', `${s1}\n\n${s2}`);
  await doc.startTranslateRun();

  const snap = doc.getSnapshot();
  assert.equal(localCalls, 1);
  assert.deepEqual(httpPaths, [], 'zero /api/structure-checks HTTP requests on local WASM path');
  assert.equal(snap.tmReceipt?.reused, 2);
  assert.equal(snap.tmReceipt?.structureCheckStatus, 'findings');
  assert.equal(snap.tmReceipt?.demotedByStructureCheck, 1);
  assert.deepEqual(snap.tmReceipt?.demotedSegmentIndices, [1]);
  assert.equal(snap.structure.phase, 'done');
  doc.dispose();
});

test('kernel session cache keeps one LQA and one formats handle, frees on switch, and matches stateless results', async () => {
  const kernel = await loadLocalTestKernel();
  const sessions = createKernelSessions();

  // Twenty different documents through the single-slot cache: a leaked handle
  // would exhaust the kernel's 16-entry table at the seventeenth open.
  for (let i = 0; i < 20; i += 1) {
    const raw = `1\n00:00:0${i % 10},000 --> 00:00:02,000\n第${i}段\n`;
    const request = { raw, kind: 'srt', filename: `ep${i}.srt` };
    const parsed = acquireFormatsDocument(sessions, kernel, request);
    assert.deepEqual(parsed, kernel.formatsParse(request), `parse ${i} must equal the stateless envelope`);
    const key = formatsDocumentKey(parsed.data);
    assert.deepEqual(
      exportFormatsFromSession(sessions, kernel, key, { target: `T${i}` }),
      kernel.formatsExport({ ...request, target: `T${i}` }),
      `export ${i} must equal the stateless export`,
    );
    assert.deepEqual(
      srtQaFormatsFromSession(sessions, kernel, key, { target: `T${i}`, preset: 'latin_standard' }),
      kernel.formatsSrtQa({ ...request, target: `T${i}`, preset: 'latin_standard' }),
      `srtQa ${i} must equal the stateless QA`,
    );
    assert.deepEqual(
      exportProofsheetFromSession(sessions, kernel, key, { target: `T${i}`, qa_config: { preset: 'latin_standard' } }),
      kernel.formatsExportProofsheet({ ...request, target: `T${i}`, qa_config: { preset: 'latin_standard' } }),
      `proofsheet ${i} must equal the stateless proofsheet`,
    );
  }
  // A stale document key must miss, never export another document's content.
  assert.equal(exportFormatsFromSession(sessions, kernel, 'srt|stale|0|', { target: 'x' }), null);
  assert.equal(srtQaFormatsFromSession(sessions, kernel, 'srt|stale|0|', { target: 'x', preset: 'latin_standard' }), null);
  assert.equal(exportProofsheetFromSession(sessions, kernel, 'srt|stale|0|', { target: 'x' }), null);
  assert.equal(reconfigureFormatsSession(sessions, kernel, 'srt|stale|0|', { source: 0 }), null);

  // CSV column switch through the handle, then export with the updated key.
  const csvRaw = 'id,zh,en\r\n1,今汐,\r\n2,声骸,\r\n';
  const csv = acquireFormatsDocument(sessions, kernel, { raw: csvRaw, kind: 'csv', filename: 't.csv' });
  const reconfigured = reconfigureFormatsSession(sessions, kernel, formatsDocumentKey(csv.data), { source: 0, target: 2 });
  assert.equal(reconfigured.ok, true);
  assert.deepEqual(
    exportFormatsFromSession(sessions, kernel, formatsDocumentKey(reconfigured.data), { target: '1\n\n2' }),
    kernel.formatsExport({ raw: csvRaw, kind: 'csv', filename: 't.csv', columns: { source: 0, target: 2 }, target: '1\n\n2' }),
  );

  // Twenty different LQA snapshots: scan reuses/frees the one session, plan hits
  // it only for the very same snapshot.
  for (let i = 0; i < 20; i += 1) {
    const snapshot = {
      direction: 'en',
      segments: [{ source: `心${i}：来了。`, target: `Heart${i}: Here.` }],
    };
    const result = scanLqaSession(sessions, kernel, snapshot);
    assert.deepEqual(result, kernel.lqaScan(snapshot), `scan ${i} must equal the stateless scan`);
    const selection = { source: `心${i}`, replacement: `Hsin${i}`, segment_indices: [0] };
    assert.deepEqual(
      planLqaSession(sessions, kernel, selection, snapshot),
      kernel.lqaPlan({ snapshot, ...selection, omit_expected_target: true }),
      `plan ${i} must equal the stateless plan`,
    );
    assert.equal(planLqaSession(sessions, kernel, selection, { ...snapshot }), null);
  }

  // Identical bytes under a different file name are a different document: the
  // cached handle owns the export file name, so a shared key would mislabel it.
  const sameRaw = 'id,zh,en\r\n1,今汐,\r\n';
  const docA = acquireFormatsDocument(sessions, kernel, { raw: sameRaw, kind: 'csv', filename: 'a.csv' });
  const keyA = formatsDocumentKey(docA.data);
  const docB = acquireFormatsDocument(sessions, kernel, { raw: sameRaw, kind: 'csv', filename: 'b.csv' });
  const keyB = formatsDocumentKey(docB.data);
  assert.notEqual(keyA, keyB, 'the file name is part of the document identity');
  assert.equal(exportFormatsFromSession(sessions, kernel, keyA, { target: '1' }), null, 'a.csv must not borrow b.csv handle');
  assert.equal(exportFormatsFromSession(sessions, kernel, keyB, { target: '1' })?.data.filename, 'b-translated.csv');

  // Explicit release returns both slots; acquiring afterwards still works.
  assert.equal(releaseFormatsSession(sessions), true);
  assert.equal(releaseFormatsSession(sessions), false);
  const reopened = acquireFormatsDocument(sessions, kernel, { raw: '1\n00:00:01,000 --> 00:00:02,000\n哦\n', kind: 'srt', filename: 'a.srt' });
  assert.equal(reopened.ok, true);
});

test('a selection travels alone only to its own worker session, with one recovery after eviction', async () => {
  const snapshot = { direction: 'en', segments: [{ source: '心：来了。', target: 'Heart: Here.' }] };
  const selection = { source: '心', replacement: 'Hsin', segment_indices: 'matching' };
  const ops = [];
  const client = createStructureKernelClient({
    workerFactory: () => new FakeWorker((req, worker) => {
      ops.push(req);
      const answer = req.sessionKey === 1
        ? { ok: false, reason: 'handle_miss' }
        : { ok: true, result: { ok: true, data: {} } };
      worker.emit('message', { data: { ...answer, id: req.id } });
    }),
  });
  await client.lqaScan(snapshot);
  await client.lqaPlan({ snapshot, ...selection });
  await client.lqaPlan({ snapshot, ...selection });
  await client.lqaPlan({ snapshot: { ...snapshot }, ...selection });
  assert.deepEqual(ops.map(o => [o.op, !!(o.request.segments || o.snapshot), o.sessionKey]), [
    ['lqa_scan', true, undefined], ['lqa_plan', false, 1], ['lqa_plan', true, undefined],
    ['lqa_plan', false, 3], ['lqa_plan', true, undefined],
  ]);
  assert.equal(ops[2].snapshot, snapshot);
  client.dispose();
});

test('structure kernel worker reuses one LQA session and one formats document across requests and misses stale keys', async () => {
  const wasmBytes = readFileSync(WASM_PATH);
  const originalSelf = globalThis.self;
  let messageHandler = null;
  // Replies are consumed in request order: `send` is always awaited before the
  // next request, so no external key ever indexes into a function table.
  const waiters = [];
  let nextId = 1;
  globalThis.self = {
    addEventListener: (type, fn) => { if (type === 'message') messageHandler = fn; },
    postMessage: message => {
      const waiter = waiters.shift();
      if (!waiter) throw new Error(`unexpected worker reply ${message.id}`);
      if (message.id !== waiter.id) {
        waiter.reject(new Error(`worker reply ${message.id} does not match queued request ${waiter.id}`));
        return;
      }
      waiter.resolve(message);
    },
  };
  try {
    await import('../lib/structure-kernel.worker.ts');
    messageHandler({ data: await WebAssembly.compile(wasmBytes) });
    const send = request => new Promise((resolve, reject) => {
      const id = nextId++;
      // Validate before invoking: the handler is installed by the worker module.
      if (typeof messageHandler !== 'function') {
        reject(new Error('worker did not register a message handler'));
        return;
      }
      waiters.push({ id, resolve, reject });
      messageHandler({ data: { ...request, id } });
    });

    const srtRaw = '1\n00:00:01,000 --> 00:00:03,500\n今汐\n\n2\n00:00:04,000 --> 00:00:06,000\n声骸\n';
    const parse = await send({ op: 'formats_parse', request: { raw: srtRaw, kind: 'srt', filename: 'ep01.srt' } });
    assert.equal(parse.ok, true);
    const documentKey = formatsDocumentKey(parse.result.data);

    const exported = await send({
      op: 'formats_export_handle',
      documentKey,
      request: { target: 'Jinhsi\n\nEcho' },
    });
    assert.equal(exported.ok, true);
    assert.equal(exported.result.data.content, '1\n00:00:01,000 --> 00:00:03,500\nJinhsi\n\n2\n00:00:04,000 --> 00:00:06,000\nEcho\n');

    const staleExport = await send({ op: 'formats_export_handle', documentKey: 'srt|stale|0|', request: { target: 'x' } });
    assert.deepEqual(staleExport, { id: staleExport.id, ok: false, reason: 'handle_miss', message: 'formats document handle is not cached' });

    const qaReply = await send({
      op: 'formats_srt_qa_handle',
      documentKey,
      request: { target: 'Jinhsi\n\nEcho', preset: 'latin_standard' },
    });
    assert.equal(qaReply.ok, true);
    assert.equal(qaReply.result.ok, true);
    assert.equal(qaReply.result.data.qa_version, SUBTITLE_QA_VERSION);
    assert.equal(qaReply.result.data.findings.length, 0);

    const staleQa = await send({
      op: 'formats_srt_qa_handle',
      documentKey: 'srt|stale|0|',
      request: { target: 'Jinhsi\n\nEcho', preset: 'latin_standard' },
    });
    assert.deepEqual(staleQa, { id: staleQa.id, ok: false, reason: 'handle_miss', message: 'formats document handle is not cached' });

    const proofsheetReply = await send({
      op: 'formats_export_proofsheet_handle',
      documentKey,
      request: { target: 'Jinhsi\n\nEcho', header_locale: 'zh', qa_config: { preset: 'latin_standard' } },
    });
    assert.equal(proofsheetReply.ok, true);
    assert.equal(proofsheetReply.result.ok, true);
    assert.equal(proofsheetReply.result.data.proofsheet_version, PROOFSHEET_EXPORT_VERSION);
    assert.equal(proofsheetReply.result.data.filename, 'ep01-proofsheet.csv');

    const staleProofsheet = await send({
      op: 'formats_export_proofsheet_handle',
      documentKey: 'srt|stale|0|',
      request: { target: 'Jinhsi\n\nEcho' },
    });
    assert.deepEqual(staleProofsheet, { id: staleProofsheet.id, ok: false, reason: 'handle_miss', message: 'formats document handle is not cached' });

    // Twenty document switches must not exhaust the 16-entry kernel table.
    let lastKey = documentKey;
    for (let i = 0; i < 20; i += 1) {
      const raw = `1\n00:00:0${i % 10},000 --> 00:00:02,000\n第${i}段\n`;
      const reply = await send({ op: 'formats_parse', request: { raw, kind: 'srt', filename: `ep${i}.srt` } });
      assert.equal(reply.ok, true, `parse ${i} must not hit a full handle table`);
      lastKey = formatsDocumentKey(reply.result.data);
    }
    const lastExport = await send({ op: 'formats_export_handle', documentKey: lastKey, request: { target: 'T19' } });
    assert.equal(lastExport.ok, true);

    const snapshot = {
      direction: 'en',
      segments: [
        { source: '心：来了。', target: 'Heart: Here.' },
        { source: '心：走了。', target: 'Hsin: Gone.' },
      ],
    };
    const scan = await send({ op: 'lqa_scan', request: snapshot });
    assert.equal(scan.ok, true);
    assert.equal(scan.result.ok, true);
    assert.deepEqual(scan.result.data.variants['心'].hsin.positions, [[1, 0, 1, 0, 4]]);
    assert.equal(typeof scan.id, 'number');

    const plan = await send({
      op: 'lqa_plan',
      request: { source: '心', replacement: 'Hsin', segment_indices: [0] },
      sessionKey: scan.id,
    });
    assert.equal(plan.ok, true);
    assert.equal(plan.result.ok, true);
    assert.equal(plan.result.data.patches.length, 1);
    assert.equal('expected_target' in plan.result.data.patches[0], false, 'omit_expected_target keeps the payload lean');

    const stalePlan = await send({
      op: 'lqa_plan',
      request: { source: '心', replacement: 'Hsin', segment_indices: [0] },
      sessionKey: scan.id - 1,
    });
    assert.equal(stalePlan.ok, false);
    assert.equal(stalePlan.reason, 'handle_miss');

    const planWithSnapshot = await send({
      op: 'lqa_plan',
      request: { source: '心', replacement: 'Hsin', segment_indices: [0] },
      snapshot,
    });
    assert.equal(planWithSnapshot.ok, true);
    assert.deepEqual(planWithSnapshot.result, plan.result);
    const expired = await send({
      op: 'lqa_plan', sessionKey: scan.id,
      request: { source: '心', replacement: 'Hsin', segment_indices: 'matching' },
    });
    assert.equal(expired.reason, 'handle_miss');
  } finally {
    if (originalSelf === undefined) delete globalThis.self;
    else globalThis.self = originalSelf;
  }
});

test('automatic QA and LQA each keep only the latest edit behind a posted scan, even after abort', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const posted = [];
  const worker = new FakeWorker(req => posted.push(req));
  const client = createStructureKernelClient({ workerFactory: () => worker });
  const qa = createAutoScan();
  const lqa = createAutoScan();
  function edit(target) {
    const stopQa = qa(signal => client.formatsSrtQaHandle('subtitles', { target }, signal));
    const stopLqa = lqa(signal => client.lqaScan({ target }, signal));
    return () => { stopQa(); stopLqa(); };
  }
  let cancel = edit('first');
  t.mock.timers.tick(199);
  assert.equal(posted.length, 0);
  t.mock.timers.tick(1);
  for (let i = 1; i <= 30; i++) {
    cancel();
    cancel = edit(String(i));
    t.mock.timers.tick(200);
    await Promise.resolve();
  }
  assert.deepEqual(posted.map(r => r.op), ['formats_srt_qa_handle', 'lqa_scan']);
  for (const { id } of posted.slice()) worker.emit('message', { data: { id, ok: true, result: {} } });
  await Promise.resolve();
  assert.deepEqual(posted.map(r => r.request.target), ['first', 'first', '30', '30']);
  cancel();
  client.dispose();
  assert.ok(worker.terminated);
});

test('the last workspace releases the shared Worker and reopening starts a fresh one', () => {
  const workers = [];
  const originalWindow = globalThis.window;
  const originalWorker = globalThis.Worker;
  try {
    globalThis.window = {};
    globalThis.Worker = class extends FakeWorker {
      constructor() {
        super(() => {});
        workers.push(this);
      }
    };
    const first = retainSharedTextKernelClient();
    const second = retainSharedTextKernelClient();
    warmupTextKernel();
    first();
    assert.equal(workers[0].terminated, false);
    second();
    assert.equal(workers[0].terminated, true);
    const close = retainSharedTextKernelClient();
    warmupTextKernel();
    close();
    assert.equal(workers.length, 2);
    assert.equal(workers[1].terminated, true);
  } finally {
    globalThis.window = originalWindow;
    globalThis.Worker = originalWorker;
  }
});
