// Tests for ownership-based review pairing, oversized known-pair splitting,
// untrusted paste guards, order-crossing notices, and ordering/cache fixes.
import assert from 'node:assert/strict';
import test from 'node:test';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import { planOf, pairingKnown, readTranslationState, setDocument, translationStateFor } from '../lib/draft-ownership.ts';
import { exportSegments, segmentInputs, termPlan, termSegments } from '../lib/long-review.ts';
import { serializeWorkfile } from '../lib/manuscript.js';
import { Document } from '../lib/ownership.ts';
import { encodeState } from '../lib/ownership-state.ts';
import { pairSegments } from '../lib/segmentation.ts';
import { editorKernel, setSharedTextKernelClientOverride } from '../lib/structure-worker-client.ts';
import { structurePlan, structureViews } from '../lib/structure-layer.ts';
import { canonicalOf, createWorkbenchController } from '../lib/workbench-controller.ts';
import { allowsSingleRequestTranslation } from '../lib/workbench-document-ops.ts';
import { documentResponse } from './helpers/document-fake.mjs';

const fileFromText = (name, text) => ({
  name,
  size: Buffer.byteLength(text, 'utf8'),
  arrayBuffer: async () => new TextEncoder().encode(text).buffer,
});

async function waitDone(doc) {
  for (let i = 0; i < 100 && doc.getSnapshot().run.phase !== 'done'; i++) {
    await new Promise(r => setTimeout(r, 2));
  }
}

test('main translation keeps short CSV rows, SRT cues and single-slot structured files on the unit-planned run path', async t => {
  const srt = '1\r\n00:00:01,000 --> 00:00:03,000\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n声骸\r\n';
  for (const [name, raw, expected, expectedScope] of [
    ['lines.csv', 'id,zh,en\r\n1,今汐,\r\n2,声骸,\r\n', 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n', [{ start: 0, end: 2 }, { start: 4, end: 6 }]],
    ['single.csv', 'id,zh,en\r\n1,今汐,\r\n', 'id,zh,en\r\n1,今汐,Jinhsi\r\n', [{ start: 0, end: 2 }]],
    ['single.json', '{"hero": "今汐"}\n', '{"hero": "Jinhsi"}\n', [{ start: 0, end: 2 }]],
    ['lines.srt', srt, srt.replace('今汐', 'Jinhsi').replace('声骸', 'Echo'), [{ start: 0, end: 2 }, { start: 4, end: 6 }]],
  ]) {
    const scopes = [];
    const doc = createWorkbenchController({
      initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
      streamPost: async (_path, body) => {
        scopes.push(body.scope);
        return documentResponse(body, text => text.replace('今汐', 'Jinhsi').replace('声骸', 'Echo'));
      },
    });
    t.after(() => doc.dispose());
    assert.equal((await doc.importFile(fileFromText(name, raw))).status, 'imported');
    await doc.translateInReview();
    await waitDone(doc);
    assert.deepEqual(scopes, [expectedScope], name);
    assert.equal(doc.getSnapshot().run.phase, 'done', name);
    assert.equal((await doc.exportStructured())?.content, expected, name);
  }
});

test('allowsSingleRequestTranslation whitelists only unstructured short plain prose without omitted or multi-unit TM conflicts', () => {
  const base = {
    source: '今汐。',
    target: '',
    workspaceMode: 'manuscript',
    structuredFormat: null,
    formatEnvelope: null,
    unitCount: 1,
    omittedCount: 0,
    hasTmEntries: false,
    replace: false,
    priorQuick: false,
  };
  assert.equal(allowsSingleRequestTranslation(base), true);
  assert.equal(allowsSingleRequestTranslation({ ...base, structuredFormat: { slotCount: 1 } }), false);
  assert.equal(allowsSingleRequestTranslation({ ...base, formatEnvelope: { kind: 'csv' } }), false);
  assert.equal(allowsSingleRequestTranslation({ ...base, source: '甲'.repeat(2001) }), false);
  assert.equal(allowsSingleRequestTranslation({ ...base, omittedCount: 1 }), false);
  assert.equal(allowsSingleRequestTranslation({ ...base, unitCount: 2, hasTmEntries: true }), false);
  assert.equal(allowsSingleRequestTranslation({ ...base, unitCount: 2, hasTmEntries: false }), true);
  assert.equal(allowsSingleRequestTranslation({ ...base, target: 'Hand translation.' }), false);
  assert.equal(allowsSingleRequestTranslation({ ...base, target: 'Hand translation.', replace: true }), true);
  assert.equal(allowsSingleRequestTranslation({ ...base, target: 'Quick reply.', priorQuick: true }), true);
  assert.equal(allowsSingleRequestTranslation({ ...base, workspaceMode: 'quick', target: 'Old quick.' }), true);
});

test('reopened formatEnvelope-only structured manuscript keeps per-slot translation scopes when structuredFormat is unavailable', async t => {
  const maker = createWorkbenchController({ initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION] });
  t.after(() => maker.dispose());
  assert.equal((await maker.importFile(fileFromText('lines.csv', 'id,zh,en\r\n1,今汐,\r\n2,声骸,\r\n'))).status, 'imported');
  const saved = maker.save().content;

  const scopes = [];
  setSharedTextKernelClientOverride({
    formatsParse: async () => ({ ok: false, reason: 'wasm_load_failed' }),
  });
  t.after(() => setSharedTextKernelClientOverride(null));

  const reopened = createWorkbenchController({
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_path, body) => {
      scopes.push(body.scope);
      return documentResponse(body, text => text.replace('今汐', 'Jinhsi').replace('声骸', 'Echo'));
    },
  });
  t.after(() => reopened.dispose());

  assert.equal((await reopened.importFile(fileFromText('wuwaterm-manuscript.json', saved))).status, 'imported');
  assert.equal(reopened.getSnapshot().structuredFormat, null);
  assert.equal(reopened.getSnapshot().formatEnvelope?.kind, 'csv');

  await reopened.translateInReview();
  await waitDone(reopened);
  assert.deepEqual(scopes, [[{ start: 0, end: 2 }, { start: 4, end: 6 }]]);
  assert.equal(reopened.getSnapshot().run.phase, 'done');
  assert.equal(reopened.getSnapshot().draft.target, 'Jinhsi\n\nEcho');
});

test('translated oversized paragraphs with unequal sentence counts and paragraph shifts pair with 0 needs_manual_split, while pasting without record still prompts', async () => {
  // 4 long paragraphs: para 1 expands > 1,800 chars with different sentence count; para 2 adds an extra blank line.
  const p1 = `${'漂泊者前往今州城查看共鸣者的异常记录。'.repeat(30)}`; // ~540 chars, 30 sentences
  const p2 = `${'第二段描述声骸吸收与共鸣解放的机制。'.repeat(25)}`;
  const p3 = `${'第三段记录瑝珑地区的巡逻路线与补给点。'.repeat(25)}`;
  const p4 = `${'第四段总结近期终端同步的档案变动。'.repeat(25)}`;
  const source = [p1, p2, p3, p4].join('\n\n');

  const t1 = `${'Rover inspects the Resonator anomaly archive in Jinzhou and reviews every field log carefully. '.repeat(24)}Final summary sentence.`; // > 2200 chars, 25 sentences (differs from 30)
  const t2 = 'Paragraph two part A explains Echo absorption.\n\nParagraph two part B explains Resonance Liberation.'; // extra blank line
  const t3 = 'Paragraph three documents the Huanglong patrol routes and supply stations.';
  const t4 = 'Paragraph four summarizes recent terminal archive synchronization changes.';
  const replies = [t1, t2, t3, t4];
  let idx = 0;

  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION, 'review-v2'],
    streamPost: async (_path, body) => documentResponse(body, () => replies[idx++] ?? 'Extra.'),
  });

  doc.editText('source', source);
  await doc.startTranslateRun();
  await waitDone(doc);
  const translated = doc.getSnapshot().draft;

  // Freshly translated via controller: 0 needs_manual_split!
  const ownOut = segmentInputs(translated);
  assert.equal(ownOut.items.filter(it => it.pair.status !== 'ready').length, 0);
  assert.ok(ownOut.items.some(it => it.pair.hard_cut), 'oversized known paragraph is split into bounded ready sub-pairs');
  for (const it of ownOut.items) {
    assert.ok(it.sourceCore.length <= 1800 && it.targetCore.length <= 1800);
  }

  // Same exact texts pasted without ownership record: still triggers needs_manual_split (4 source vs 5 target paragraphs).
  const pasted = createWorkbenchController({ initialMode: 'manuscript' });
  pasted.editText('source', translated.source);
  pasted.editText('target', translated.target);
  const pasteOut = segmentInputs(pasted.getSnapshot().draft);
  assert.equal(pasteOut.items.length, 1);
  assert.equal(pasteOut.items[0].pair.status, 'needs_manual_split');

  // Saving v8 and reopening into a fresh controller restores ownership pairing (longFromWorkfile receives nextDraft).
  const savedV8 = doc.save();
  assert.ok(savedV8 !== null);
  const reopened = createWorkbenchController({ initialMode: 'manuscript' });
  const outcome = await reopened.importFile(fileFromText('manuscript.json', savedV8.content));
  assert.equal(outcome.status, 'imported');
  const reopenedOut = segmentInputs(reopened.getSnapshot().draft);
  assert.equal(reopenedOut.items.filter(it => it.pair.status !== 'ready').length, 0);
  assert.equal(reopenedOut.items.length, ownOut.items.length);
  const state = reopened.getSnapshot();
  assert.equal(state.semantic.long.records.length, 0);
  assert.equal(termPlan(state.semantic.long, { draft: state.draft, basis: null }).due, reopenedOut.items.length);

  doc.dispose();
  pasted.dispose();
  reopened.dispose();
});

test('edits, hand rewrites, mismatched paste-over, undo, and order crossing behave safely', async () => {
  const paras = [
    `第一段原文：${'甲'.repeat(1000)}。`,
    `第二段原文：${'乙'.repeat(1000)}。`,
    `第三段原文：${'丙'.repeat(1000)}。`,
    `第四段原文：${'丁'.repeat(1000)}。`,
  ];
  const trans = [
    `First paragraph translation: ${'a'.repeat(500)}.`,
    `Second paragraph translation: ${'b'.repeat(500)}.`,
    `Third paragraph translation: ${'c'.repeat(500)}.`,
    `Fourth paragraph translation: ${'d'.repeat(500)}.`,
  ];
  const source = paras.join('\n\n');
  let i = 0;
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION, 'review-v2'],
    streamPost: async (_path, body) => documentResponse(body, text => {
      const idx = paras.findIndex(p => text.includes(p.slice(0, 6)));
      return trans[idx >= 0 ? idx : i++];
    }),
  });
  doc.editText('source', source);
  await doc.startTranslateRun();
  await waitDone(doc);

  // Clean 1:1 translation matches pairSegments ranges exactly.
  const afterTrans = doc.getSnapshot().draft;
  const basePairs = pairSegments(afterTrans.source, afterTrans.target);
  const ownPairs = segmentInputs(afterTrans).items.map(it => it.pair);
  assert.deepEqual(ownPairs, basePairs);

  // 1. Edit one source paragraph -> still 0 needs_manual_split.
  doc.editText('source', afterTrans.source.replace('第二段原文', '第二段改写原文'), { coalesce: false });
  assert.equal(segmentInputs(doc.getSnapshot().draft).items.filter(it => it.pair.status !== 'ready').length, 0);

  // 2. Hand-edit one target paragraph -> still 0 needs_manual_split.
  doc.editText('target', doc.getSnapshot().draft.target.replace('Third paragraph', 'Revised third paragraph'), { coalesce: false });
  assert.equal(segmentInputs(doc.getSnapshot().draft).items.filter(it => it.pair.status !== 'ready').length, 0);

  // 3. Paste mismatched paragraph count (3 paras over 4 paras) over target -> mixed -> needs_manual_split (never silent mispair!).
  doc.editText('target', 'Unrelated paste one.\n\nUnrelated paste two.\n\nUnrelated paste three.', { coalesce: false });
  const afterPaste = segmentInputs(doc.getSnapshot().draft);
  assert.ok(afterPaste.items.some(it => it.pair.status === 'needs_manual_split'));

  // 4. Undo paste -> back to 0 needs_manual_split!
  doc.undo();
  assert.equal(segmentInputs(doc.getSnapshot().draft).items.filter(it => it.pair.status !== 'ready').length, 0);

  // 5. Undo hand-edit and source edit -> back to exact original pairs!
  doc.undo();
  doc.undo();
  assert.deepEqual(segmentInputs(doc.getSnapshot().draft).items.map(it => it.pair), basePairs);

  // A paste makes no claim that the middle paragraphs moved. Only a
  // recorded pairing can put a translated occurrence in a different order.
  const splitFirst = [`${trans[0].slice(0, 40)}\n\n${trans[0].slice(40)}`, trans[1], trans[2], trans[3]].join('\n\n');
  doc.editText('target', splitFirst, { coalesce: false });
  const swappedTarget = [`${trans[0].slice(0, 40)}\n\n${trans[0].slice(40)}`, trans[2], trans[1], trans[3]].join('\n\n');
  doc.editText('target', swappedTarget, { coalesce: false });
  const part = (value, text) => ({ start: value.indexOf(text), end: value.indexOf(text) + text.length, text });
  for (const index of [1, 2]) {
    assert.ok(doc.recordAlignment(part(source, paras[index]), part(swappedTarget, trans[index])));
  }
  const crossed = segmentInputs(doc.getSnapshot().draft);
  const crossedItems = crossed.items.filter(it => it.manualReason === 'order_crossed');
  assert.equal(crossedItems.length, 1, 'swapped middle paragraphs merge into one order_crossed block');
  assert.equal(crossedItems[0].pair.status, 'needs_manual_split');
  assert.equal(crossed.items.filter(it => it.pair.status === 'ready').length, 2, 'untouched first and last paragraphs stay ready');

  doc.dispose();
});

test('data safety: user-inserted paragraph inside an owner span (target or source) stays needs_manual_split and is never overwritten', async () => {
  const paras = [
    `第一段甲：${'甲'.repeat(1000)}。`,
    `第二段乙前：${'乙'.repeat(500)}。\n第二段乙后：${'乙'.repeat(500)}。`,
    `第三段丙：${'丙'.repeat(1000)}。`,
  ];
  const trans = ['Alpha one. Alpha two.', 'Beta one. Beta two.', 'Gamma one. Gamma two.'];
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_p, body) => documentResponse(body, text => {
      if (body.done) return 'BETA_RETRANSLATED.';
      const idx = paras.findIndex(p => text.includes(p.slice(0, 4)));
      return trans[idx >= 0 ? idx : 0];
    }),
  });
  doc.editText('source', paras.join('\n\n'));
  await doc.startTranslateRun();
  await waitDone(doc);

  // Target side: inserting a hand-written paragraph inside P2's translation taints P2 -> needs_manual_split, refuses translatePair.
  const withUserTarget = doc.getSnapshot().draft.target.replace(
    'Beta one. Beta two.',
    'Beta one.\n\nUSER_HAND_WRITTEN_PARAGRAPH.\n\nBeta two.',
  );
  doc.editText('target', withUserTarget, { coalesce: false });
  const tgtItems = segmentInputs(doc.getSnapshot().draft).items;
  assert.deepEqual(tgtItems.map(it => it.pair.status), ['ready', 'needs_manual_split', 'ready']);
  await doc.translatePair(1);
  assert.ok(doc.getSnapshot().draft.target.includes('USER_HAND_WRITTEN_PARAGRAPH.'), 'user hand-written paragraph must survive');

  // Symmetric source side: inserting a new untranslated paragraph inside P2's source also taints P2 -> needs_manual_split.
  doc.undo();
  const withUserSource = doc.getSnapshot().draft.source.replace(
    '。\n第二段乙后',
    '。\n\n用户新插的未译原文段落。\n\n第二段乙后',
  );
  doc.editText('source', withUserSource, { coalesce: false });
  const srcItems = segmentInputs(doc.getSnapshot().draft).items;
  assert.deepEqual(srcItems.map(it => it.pair.status), ['ready', 'needs_manual_split', 'ready']);
  doc.dispose();
});

test('worker canonicalOf with translationState, v1-v7 retranslate save, and clean multi-line >1800-char ranges stay in sync', async () => {
  // B3: multi-line >1800-char paragraph with equal sentence counts keeps exact pairSegments ranges.
  const p1s = Array.from({ length: 15 }, (_, i) => `第${i + 1}行甲句记录着码头货物。第${i + 1}行乙句说明了渡船数量。`).join('\n');
  const p1t = Array.from({ length: 15 }, (_, i) => `Line ${i + 1} sentence A records the harbor cargo in full detail for the ledger. Line ${i + 1} sentence B explains the exact ferry boat count at dawn for every vessel.`).join('\n');
  const p2s = `第二段：${'终'.repeat(200)}。`;
  const p2t = `Second paragraph: ${'z'.repeat(200)}.`;
  const cleanDoc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_p, body) => documentResponse(body, text => [text.includes('第1行') ? p1t : '', text.includes('第二段') ? p2t : ''].filter(Boolean).join('\n\n')),
  });
  cleanDoc.editText('source', `${p1s}\n\n${p2s}`);
  await cleanDoc.startTranslateRun();
  await waitDone(cleanDoc);
  const dClean = cleanDoc.getSnapshot().draft;
  assert.deepEqual(segmentInputs(dClean).items.map(it => it.pair), pairSegments(dClean.source, dClean.target));
  cleanDoc.dispose();

  // B4: canonicalOf on a structuredClone draft (Web Worker path) restores translationState and matches main thread.
  const paras = Array.from({ length: 4 }, (_, i) => `第${i + 1}段：${'甲'.repeat(1000)}。`);
  const trans = ['P1a.\n\nP1b.', 'P2.', 'P3.', 'P4.'];
  const workerDoc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_p, body) => documentResponse(body, text => paras.flatMap((p, i) => (text.includes(p.slice(0, 3)) ? [trans[i]] : [])).join('\n\n')),
  });
  workerDoc.editText('source', paras.join('\n\n'));
  await workerDoc.startTranslateRun();
  await waitDone(workerDoc);
  const ws = workerDoc.getSnapshot();
  const mainC = canonicalOf(ws.draft, ws.choices, ws.reports, ws.semantic, ws.basis);
  const workerC = canonicalOf(structuredClone(ws.draft), structuredClone(ws.choices), structuredClone(ws.reports), structuredClone(ws.semantic), ws.basis, {
    translationState: translationStateFor(ws.draft),
  });
  assert.ok(mainC !== null && workerC === mainC);
  workerDoc.dispose();

  // B5: importing v1-v7 workfile then running single-unit translateInReview marks said and saves cleanly.
  const shortSrc = `${'漂泊者前往今州城查看共鸣者的异常记录。'.repeat(30)}\n\n第二段。`;
  const longTgt = `${'Rover inspects the Resonator anomaly archive in Jinzhou and reviews every field log carefully. '.repeat(24)}Final.\n\nPara 2a.\n\nPara 2b.`;
  const v1Doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_p, body) => documentResponse(body, () => longTgt),
  });
  const v1 = JSON.stringify({ format: 'wuwaterm-manuscript-v1', source: shortSrc, target: 'Old pasted translation.', direction: 'en', alignments: null, choices: [], history: [] });
  await v1Doc.importFile(fileFromText('old.json', v1));
  await v1Doc.retranslate();
  assert.deepEqual(planOf(v1Doc.getSnapshot().draft).unresolved, []);
  assert.ok(v1Doc.save() !== null);
  assert.equal(v1Doc.getSnapshot().error, null);
  v1Doc.dispose();
});

test('oversized pairs use matching line boundaries and preserve per-place findings when split', async () => {
  // Matching 15-vs-15 lines with unequal sentence counts -> 0 hard_cut.
  const sLines = Array.from({ length: 15 }, (_, i) => `第${i + 1}条记录编号${100 + i}，内容保持完整。`).join('\n');
  const tLines = Array.from({ length: 15 }, (_, i) => `Entry #${100 + i} describes the patrol route in Jinzhou. Additional detail for line ${i + 1} adds a second sentence to keep sentence counts unequal across the paragraph.`).join('\n');
  const lineDoc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_p, body) => documentResponse(body, () => tLines),
  });
  lineDoc.editText('source', sLines);
  await lineDoc.translateInReview();
  const lineItems = segmentInputs(lineDoc.getSnapshot().draft).items;
  assert.ok(lineItems.length >= 2 && lineItems.every(it => it.pair.status === 'ready' && !it.pair.hard_cut));
  lineDoc.dispose();

  // Single oversized unit (>1800 chars, unequal paragraph & sentence counts) requires a forced split.
  const src = `${'尤诺与漂泊者在今州城，查看记录1.2并继续巡查。'.repeat(25)}\n\n${'共鸣者检查档案1,000。'.repeat(20)}`;
  const tgt = `${'Yunuo and Rover inspect log 1.2 in Jinzhou and continue patrol. '.repeat(40)}Extra note.\n\n${'Resonator reviews archive 1,000. '.repeat(25)}\n\nExtra trailing paragraph.`;
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    streamPost: async (_p, body) => documentResponse(body, () => tgt),
  });
  doc.editText('source', src);
  await doc.translateInReview();
  const draft = doc.getSnapshot().draft;
  const items = segmentInputs(draft).items;
  assert.ok(items.length >= 2 && items.every(it => it.pair.status === 'ready' && it.pair.hard_cut));

  // A hit in another cut or another occurrence cannot settle this one.
  // Both the interactive list and the export preserve Core's unanswered places.
  const long = doc.getSnapshot().semantic.long;
  const rec0 = {
    ...long.records[0],
    result: { truncated: false, evaluated: 2, not_evaluated: 0, findings: [] },
    report: {
      request_id: 'req-1',
      source_revision: 's',
      target_revision: 't',
      rule_version: 'r',
      dictionary: { schema_version: '2', source_commit: 'c', term_count: 2, revision: 'rev' },
      coverage: { evaluated: 2, not_evaluated: 0, rules: [] },
      truncated: false,
      findings: [
        {
          id: 'f-rover',
          verdict: 'needs_review',
          rule_id: 'official_term_missing',
          source_span: { start: 3, end: 6, text: '漂泊者' },
          target_span: null,
          candidates: [{ candidate_id: 'c1', zh: '漂泊者', en: 'Rover', category: 'character', sources: [] }],
          candidates_truncated: false,
        },
        {
          id: 'f-iuno',
          verdict: 'needs_review',
          rule_id: 'official_term_missing',
          source_span: { start: 0, end: 2, text: '尤诺' },
          target_span: null,
          candidates: [{ candidate_id: 'c2', zh: '尤诺', en: 'Iuno', category: 'character', sources: [] }],
          candidates_truncated: false,
        },
      ],
    },
  };
  const testLong = { ...long, records: [rec0, ...long.records.slice(1)] };
  const ctx = { draft, basis: null };
  const uiFindings = termSegments(testLong, ctx)[0].report.findings.map(f => f.source_span.text);
  const expFindings = exportSegments(testLong, ctx)[0].findings.map(f => f.source_span.text);
  assert.deepEqual(uiFindings, ['漂泊者', '尤诺']);
  assert.deepEqual(expFindings, uiFindings);
  doc.dispose();

  // Multi-alignment draft with an oversized mismatched alignment keeps ownership lookup via real `draft` in structurePlan (CE4).
  const a1Src = '提高 10% {0}。' + '甲一，继续巡查。'.repeat(160);
  const a1Tgt = 'Increased by 20%. ' + 'Alpha one. Extra sentence. '.repeat(90);
  const a2Src = '乙二。10% 20%';
  const a2Tgt = 'Beta two. 10% 20%';
  const ce4Source = `${a1Src}\n\n${a2Src}`;
  const ce4Target = `${a1Tgt}\n\n${a2Tgt}`;
  const ce4Draft = {
    source: ce4Source,
    target: ce4Target,
    direction: 'en',
    alignments: [
      { source: { start: 0, end: a1Src.length, text: a1Src }, target: { start: 0, end: a1Tgt.length, text: a1Tgt } },
      { source: { start: a1Src.length + 2, end: ce4Source.length, text: a2Src }, target: { start: a1Tgt.length + 2, end: ce4Target.length, text: a2Tgt } },
    ],
  };
  const ce4Owned = Document.seed(ce4Source, ce4Target, [
    { start: 0, end: a1Src.length, left: 0, right: a1Tgt.length, drafted: true },
    { start: a1Src.length + 2, end: ce4Source.length, left: a1Tgt.length + 2, right: ce4Target.length, drafted: true },
  ]);
  setDocument(ce4Draft, ce4Owned);
  const plan = structurePlan(ce4Draft);
  assert.equal(plan.items.length, 3);
  // Both numbers occur in the second, unrelated unit. Neither occurrence
  // answers the 10% / 20% mismatch at the start of the first unit.
  const { segments, checks } = editorKernel().checkStructureBatch(
    plan.items.map(({ id, source, target }) => ({ segment_id: id, source, target })),
    { maxFindings: 16, includeUtf16: false },
  );
  const views = structureViews(ce4Draft, {
    phase: 'done', checks, skipped: 0, error: null,
    results: Object.fromEntries(plan.items.map(({ key }, i) => [key, segments[i]])),
  });
  assert.deepEqual(views.map(v => v.hardCut), [true, true, false]);
  const found = views[0].result.findings;
  assert.ok(found.some(f => f.rule_id === 'number_missing' && f.source_span.text === '10%'));
  assert.ok(found.some(f => f.rule_id === 'number_unexpected' && f.target_span.text === '20%'));
  assert.ok(found.some(f => f.rule_id === 'placeholder_missing' && f.source_span.text === '{0}'));
  assert.deepEqual(views.at(-1).result.findings, []);
});

test('translating around hand-aligned paragraphs pairs and checks the manuscript as translating it at once does, and a paragraph moved elsewhere still prompts', async () => {
  const paras = ['甲段原文。', '乙段原文。', '丙段原文。', '丁段原文。', '戊段原文。', '己段原文。'];
  const trans = ['Alpha.', 'Beta.', 'Gamma.', 'Delta.', 'Epsilon.', 'Zeta.'];
  const reviews = [];
  const open = () => createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION, 'review-v2'],
    streamPost: async (_path, body) => documentResponse(body, text => text.split('\n\n').map(p => trans[paras.indexOf(p)]).join('\n\n')),
    post: async (_path, body) => { reviews.push(body); return { response: new Response('{}', { status: 503 }), value: {} }; },
  });
  // Every character is in the BMP, so string offsets are scalar offsets.
  const span = (text, part) => ({ start: text.indexOf(part), end: text.indexOf(part) + part.length, text: part });
  const pairsOf = doc => segmentInputs(doc.getSnapshot().draft).items.map(it => it.pair);

  const atOnce = open();
  atOnce.editText('source', paras.join('\n\n'));
  await atOnce.startTranslateRun();
  await waitDone(atOnce);

  const doc = open();
  doc.editText('source', paras.join('\n\n'));
  doc.editText('target', `${trans[1]}\n\n${trans[3]}`);
  for (const i of [1, 3]) {
    const { source, target } = doc.getSnapshot().draft;
    assert.equal(doc.recordAlignment(span(source, paras[i]), span(target, trans[i])), true);
  }
  await doc.startTranslateRun();
  await waitDone(doc);
  const { draft } = doc.getSnapshot();
  assert.equal(draft.target, trans.join('\n\n'));
  assert.deepEqual(pairsOf(doc), pairsOf(atOnce));

  // Core judges no term outside the rows it is given, in a check of the whole text or of one segment.
  const rows = paras.slice(0, 4).map((p, i) => ({ source: span(draft.source, p), target: span(draft.target, trans[i]) }));
  rows.push({
    source: span(draft.source, paras.slice(4).join('\n\n')),
    target: span(draft.target, trans.slice(4).join('\n\n')),
  });
  await doc.check();
  assert.deepEqual(reviews.at(-1).alignments, rows);
  assert.deepEqual(segmentInputs(draft).items[0].alignments, rows);

  // Two translations changed places: which answers which is asked, not claimed in a request.
  doc.editText('target', [...trans.slice(0, 4), trans[5], trans[4]].join('\n\n'), { coalesce: false });
  for (const i of [4, 5]) {
    assert.ok(doc.recordAlignment(span(draft.source, paras[i]), span(doc.getSnapshot().draft.target, trans[i])));
  }
  assert.deepEqual(segmentInputs(doc.getSnapshot().draft).items.map(it => it.manualReason), [undefined, 'order_crossed']);
  await doc.check();
  assert.deepEqual(reviews.at(-1).alignments, rows.slice(0, 4));
  doc.undo();
  doc.undo();
  doc.undo();

  // "Gamma." moved past the aligned "Delta.": its own paragraph has nothing beside it, and the end has one too many.
  const without = trans.filter((_, i) => i !== 2).join('\n\n');
  doc.editText('target', without, { coalesce: false });
  doc.editText('target', `${without}\n\n${trans[2]}`, { coalesce: false });
  assert.equal(planOf(doc.getSnapshot().draft).done.some(row => row.start === draft.source.indexOf(paras[2])), false);
  assert.deepEqual(pairsOf(doc).map(pair => pair.status), ['ready', 'untranslated', 'ready', 'unpaired_target']);
  atOnce.dispose();
  doc.dispose();
});

test('short manuscripts with many confirmed rows keep every alignment across review requests', () => {
  // One paragraph of three lines, its middle line aligned by hand, then more short paragraphs than a request has rows for.
  const paras = ['甲一。\n甲二。\n甲三。', ...Array.from({ length: 65 }, (_, i) => `第${i}段。`)];
  const trans = ['One.\nTwo.\nThree.', ...paras.slice(1).map((_, i) => `No. ${i}.`)];
  const [source, target] = [paras.join('\n\n'), trans.join('\n\n')];
  const starts = texts => texts.map((_, i) => texts.slice(0, i).join('').length + 2 * i);
  const [from, to] = [starts(paras), starts(trans)];
  const draft = { source, target, direction: 'en', alignments: [{ source: { start: 4, end: 7, text: '甲二。' }, target: { start: 5, end: 9, text: 'Two.' } }] };
  const owned = Document.seed(source, target, paras.map((p, i) => ({ start: from[i], end: from[i] + p.length, left: to[i], right: to[i] + trans[i].length, drafted: true })));
  setDocument(draft, owned);

  const { items, long } = segmentInputs(draft);
  assert.equal(long, true);
  assert.deepEqual(items.map(it => it.pair.status), ['ready', 'ready']);
  assert.deepEqual(items.map(it => it.alignments.length), [64, 2]);
  assert.deepEqual(items.flatMap(it => it.alignments.map(row => row.source.text)), paras);
  assert.deepEqual(items.flatMap(it => it.alignments.map(row => row.target.text)), trans);
  assert.ok(items.every(it => it.alignmentInput !== 'automatic'));
});

test('segmentInputs and structurePlan caches invalidate when ownership attaches to an existing Draft object', () => {
  const s1 = `甲一。${'文'.repeat(700)}`;
  const s2 = `甲二。${'文'.repeat(700)}`;
  const s3 = `甲三。${'文'.repeat(700)}`;
  const source = `${s1}\n\n${s2}\n\n${s3}`;
  const t1 = 'One A.\n\nOne B.';
  const t2 = 'Two.';
  const t3 = 'Three.';
  const target = `${t1}\n\n${t2}\n\n${t3}`;
  const draft = { source, target, direction: 'en', alignments: null };

  // Before ownership attaches: falls back to pairSegments (>1800 chars, 3 vs 4 paras -> 1 needs_manual_split).
  const before = segmentInputs(draft);
  assert.equal(before.items.length, 1);
  assert.equal(before.items[0].pair.status, 'needs_manual_split');
  assert.equal(structurePlan(draft).items.length, 0);

  // Attach known ownership to the same Draft object (as sendTranslate / readTranslationState do).
  const s1End = s1.length;
  const s2Start = s1End + 2;
  const s2End = s2Start + s2.length;
  const s3Start = s2End + 2;
  const s3End = s3Start + s3.length;
  const t1End = t1.length;
  const t2Start = t1End + 2;
  const t2End = t2Start + t2.length;
  const t3Start = t2End + 2;
  const t3End = t3Start + t3.length;
  const owned = Document.seed(source, target, [
    { start: 0, end: s1End, left: 0, right: t1End, drafted: true },
    { start: s2Start, end: s2End, left: t2Start, right: t2End, drafted: true },
    { start: s3Start, end: s3End, left: t3Start, right: t3End, drafted: true },
  ]);
  setDocument(draft, owned);

  const after = segmentInputs(draft);
  assert.equal(after.items.filter(it => it.pair.status !== 'ready').length, 0);
  assert.ok(structurePlan(draft).items.length > 0);

  // Also test readTranslationState invalidating an already-cached draft.
  const draft2 = { source, target, direction: 'en', alignments: null };
  assert.equal(segmentInputs(draft2).items[0].pair.status, 'needs_manual_split');
  const encoded = encodeState(owned, false);
  assert.equal(readTranslationState(draft2, encoded), true);
  assert.equal(segmentInputs(draft2).items.filter(it => it.pair.status !== 'ready').length, 0);

  // Manual recordAlignment after pasting keeps the aligned pair ready and turns only the uncovered remainder into a gap.
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.editText('source', '甲一。\n\n甲二。');
  doc.editText('target', 'One.\n\nTwo.');
  assert.equal(doc.recordAlignment(
    { start: 0, end: 3, text: '甲一。' },
    { start: 0, end: 4, text: 'One.' },
  ), true);
  assert.deepEqual(
    segmentInputs(doc.getSnapshot().draft).items.map(it => [it.pair.status, it.sourceCore, it.targetCore]),
    [['ready', '甲一。', 'One.'], ['needs_manual_split', '甲二。', 'Two.']],
  );
  doc.dispose();
});

test('confirming imported pairs changes only the current draft and survives undo and saving', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  const text = serializeWorkfile({ source: '甲😀\n\n乙', target: 'Same\n\nSame', direction: 'en', alignments: null, choices: [], history: [] });
  await doc.importFile(fileFromText('old.json', text));
  const current = () => doc.getSnapshot().draft;
  const shown = current();
  const pendingConfirmation = draft => planOf(draft).proposed.length === 2;
  assert.ok(pendingConfirmation(shown));
  doc.confirmOrder(shown);
  assert.equal(pendingConfirmation(current()), false);
  assert.equal(pendingConfirmation(shown), true);
  assert.equal(pairingKnown(current()), true);
  assert.equal(current().target, shown.target);
  const loaded = { ...current() };
  assert.ok(readTranslationState(loaded, translationStateFor(current())));
  assert.equal(pendingConfirmation(loaded), false);
  assert.equal(pairingKnown(loaded), true);
  doc.undo();
  assert.ok(pendingConfirmation(current()));
  assert.equal(pairingKnown(current()), false);
  doc.redo();
  assert.equal(pendingConfirmation(current()), false);
  const result = await doc.importFile(fileFromText('another.json', text));
  if (result.status === 'needs_confirm_workfile') doc.replaceWithWorkfile(result.pendingWorkfile);
  assert.notEqual(current(), shown);
  doc.confirmOrder(shown);
  assert.ok(pendingConfirmation(current()));
  doc.dispose();
});
