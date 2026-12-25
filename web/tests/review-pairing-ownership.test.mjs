// Tests for ownership-based review pairing, oversized known-pair splitting,
// untrusted paste guards, order-crossing notices, and ordering/cache fixes.
import assert from 'node:assert/strict';
import test from 'node:test';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import { markSaid, noteWritten, readTranslationState, setDocument } from '../lib/draft-ownership.ts';
import { segmentInputs } from '../lib/long-review.ts';
import { Document } from '../lib/ownership.ts';
import { encodeState } from '../lib/ownership-state.ts';
import { pairSegments } from '../lib/segmentation.ts';
import { structurePlan } from '../lib/structure-layer.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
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

  // Compatible copy save (without translation_state) reconciles long records cleanly without long_state_out_of_sync.
  const copy = doc.saveCompatibleCopy();
  assert.ok(copy !== null, 'compatible copy must not throw long_state_out_of_sync');
  assert.equal(doc.getSnapshot().error, null);

  // Saving v8 and reopening into a fresh controller restores ownership pairing (longFromWorkfile receives nextDraft).
  const savedV8 = doc.save();
  assert.ok(savedV8 !== null);
  const reopened = createWorkbenchController({ initialMode: 'manuscript' });
  const outcome = await reopened.importFile(fileFromText('manuscript.json', savedV8.content));
  assert.equal(outcome.status, 'imported');
  const reopenedOut = segmentInputs(reopened.getSnapshot().draft);
  assert.equal(reopenedOut.items.filter(it => it.pair.status !== 'ready').length, 0);
  assert.equal(reopenedOut.items.length, ownOut.items.length);
  assert.equal(reopened.getSnapshot().semantic.long.records.length, reopenedOut.items.length);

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

  // 6. Order crossing: swap paragraph 2 and paragraph 3 in target (moving translated lines out of source order).
  const swappedTarget = [trans[0], trans[2], trans[1], trans[3]].join('\n\n');
  doc.editText('target', swappedTarget, { coalesce: false });
  const crossed = segmentInputs(doc.getSnapshot().draft);
  const crossedItems = crossed.items.filter(it => it.manualReason === 'order_crossed');
  assert.equal(crossedItems.length, 1, 'swapped middle paragraphs merge into one order_crossed block');
  assert.equal(crossedItems[0].pair.status, 'needs_manual_split');
  assert.equal(crossed.items.filter(it => it.pair.status === 'ready').length, 2, 'untouched first and last paragraphs stay ready');

  doc.dispose();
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
  noteWritten(Document.seed(source), owned);
  setDocument(draft, owned);
  markSaid(draft);

  const after = segmentInputs(draft);
  assert.equal(after.items.filter(it => it.pair.status !== 'ready').length, 0);
  assert.ok(structurePlan(draft).items.length > 0);

  // Also test readTranslationState invalidating an already-cached draft.
  const draft2 = { source, target, direction: 'en', alignments: null };
  assert.equal(segmentInputs(draft2).items[0].pair.status, 'needs_manual_split');
  const encoded = encodeState(owned, false, false);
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
