import assert from 'node:assert/strict';
import test from 'node:test';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { sha256Hex } from '../lib/sha256.js';
import {
  addParagraphProtection, formatEnvelopeOf, languageDirectionOf, paragraphProtectionForSave, protectedParagraphIndices,
  paragraphProtectionNeeded, remapParagraphProtection, restoreFormatEnvelope, restoreParagraphProtection, textSha256,
} from '../lib/workbench-protection.ts';
import { setSharedTextKernelClientOverride } from '../lib/structure-worker-client.ts';
import { applyAutoPropagateToDraft } from '../lib/workbench-segment-filter.ts';
import { parseCsv, parseSrt, parseStructuredJson } from '../lib/structured-formats.ts';
import { segmentParagraphs } from '../lib/tm-segment.ts';

const fileOf = (name, text) => {
  const bytes = new TextEncoder().encode(text);
  return { name, size: bytes.byteLength, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
};
const entry = (index, target, origin = 'manual', pair = null) => ({
  target_index: index,
  target_hash: sha256Hex(target),
  origin,
  source_hash: pair ? sha256Hex(pair.source) : null,
  direction: pair ? languageDirectionOf(pair.direction) : null,
});

test('a format envelope round-trips each structured kind and rejects a tampered digest or slot list', async () => {
  const srtRaw = '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n声骸\r\n';
  const csvRaw = 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n';
  const jsonRaw = '{"count":9007199254740993,"name":"今汐"}';
  const cases = [
    [(await parseSrt(srtRaw)).envelope, srtRaw],
    [(await parseCsv(csvRaw, 'table.csv', { sourceColIndex: 1, targetColIndex: 2 })).envelope, csvRaw],
    [(await parseStructuredJson(jsonRaw)).envelope, jsonRaw],
  ];
  for (const [structured, raw] of cases) {
    const stored = formatEnvelopeOf(structured, raw);
    const restored = await restoreFormatEnvelope(stored);
    assert.equal(restored.status, 'restored');
    assert.equal(restored.structured.slotCount, structured.slotCount);
    assert.equal(restored.structured.sourceSlotsSha256, structured.sourceSlotsSha256);
    assert.equal(restored.envelope.raw, raw);
    assert.equal((await restoreFormatEnvelope({ ...stored, raw_sha256: '0'.repeat(64) })).reason, 'raw_sha256');
    assert.equal((await restoreFormatEnvelope({ ...stored, source_slots_sha256: '0'.repeat(64) })).reason, 'source_slots_sha256');
    assert.equal((await restoreFormatEnvelope({ ...stored, slot_count: stored.slot_count + 1 })).reason, 'slot_count');
    assert.equal((await restoreFormatEnvelope({ ...stored, raw: `${raw}broken` })).reason, 'raw_sha256');
    if (stored.columns !== null) {
      // A column the table does not have must never be silently accepted.
      assert.deepEqual(await restoreFormatEnvelope({ ...stored, columns: { ...stored.columns, target: 99 } }), { status: 'rejected', reason: 'parse' });
      assert.deepEqual(await restoreFormatEnvelope({ ...stored, columns: { ...stored.columns, source: 99 } }), { status: 'rejected', reason: 'parse' });
    }
  }
  assert.equal((await restoreFormatEnvelope(null)).status, 'absent');
  assert.equal((await restoreFormatEnvelope({ ...formatEnvelopeOf(cases[0][0], srtRaw), kind: 'csv' })).status, 'rejected');
});

test('protection restores exact indices, relocates a unique hash, keeps an unresolvable index, and drops out-of-range entries', () => {
  const target = '今汐出发。\n\n声骸出现。\n\n守岸人等待。';
  const [first, second, third] = segmentParagraphs(target);
  assert.deepEqual(
    restoreParagraphProtection([entry(0, first.text), entry(2, third.text, 'confirmed', { source: '守岸人等待。', direction: 'en' })], target),
    [entry(0, first.text), entry(2, third.text, 'confirmed', { source: '守岸人等待。', direction: 'en' })],
  );
  // The second paragraph moved to index 0: its hash is unique, so protection follows it.
  const moved = restoreParagraphProtection([entry(1, second.text)], `${second.text}\n\n今汐出发。\n\n守岸人等待。`);
  assert.deepEqual(moved.map(e => e.target_index), [0]);
  // Even an out-of-range index first tries a unique hash relocation.
  assert.deepEqual(restoreParagraphProtection([entry(9, second.text)], target).map(e => e.target_index), [1]);
  // Its text is gone: the original index stays protected with the current hash, downgraded to manual (fail-safe,
  // never silently unprotected and never still labelled confirmed).
  const kept = restoreParagraphProtection([entry(1, second.text, 'confirmed', { source: '声骸出现。', direction: 'en' })],
    target.replace(second.text, '改过的译文。'));
  assert.equal(kept.length, 1);
  assert.equal(kept[0].target_index, 1);
  assert.equal(kept[0].target_hash, sha256Hex('改过的译文。'));
  assert.equal(kept[0].origin, 'manual');
  assert.equal(kept[0].source_hash, null);
  assert.equal(kept[0].direction, null);
  assert.deepEqual(restoreParagraphProtection([entry(9, 'nowhere at all')], target), []);
  // Entries that resolve to one index keep the strongest origin.
  const merged = restoreParagraphProtection([entry(0, first.text), entry(0, first.text, 'confirmed', { source: '今汐出发。', direction: 'en' })], target);
  assert.equal(merged.length, 1);
  assert.equal(merged[0].origin, 'confirmed');
});

test('protection remaps across inserts, splits and deletes without re-anchoring another paragraph', async () => {
  const before = '一。\n\n二。\n\n三。';
  const held = addParagraphProtection([], before, [1], 'confirmed', { source: '二原文。', direction: 'en' });
  // Inserting above shifts the entry; it keeps its confirmed origin because its paragraph is unchanged.
  const inserted = remapParagraphProtection(before, '新。\n\n一。\n\n二。\n\n三。', held);
  assert.deepEqual(inserted.map(e => [e.target_index, e.origin]), [[2, 'confirmed']]);
  assert.equal(inserted[0].target_hash, held[0].target_hash);
  // Pure insert right at the start of a protected paragraph shifts protection without marking the new paragraph manual.
  const heldAtZero = addParagraphProtection([], '保护段。', [0], 'confirmed', { source: '原文。', direction: 'en' });
  const prepended = remapParagraphProtection('保护段。', '新机翻。\n\n保护段。', heldAtZero, {
    splice: { start: 0, oldEnd: 0, newEnd: 6 },
    protectTouched: false,
  });
  assert.deepEqual(prepended.map(e => [e.target_index, e.origin]), [[1, 'confirmed']]);
  // Deleting a paragraph above shifts it back.
  assert.deepEqual(remapParagraphProtection(before, '二。\n\n三。', held).map(e => [e.target_index, e.origin]), [[0, 'confirmed']]);
  // Splitting the protected paragraph protects both halves, downgraded because their text changed.
  const split = remapParagraphProtection(before, '一。\n\n二前。\n\n二后。\n\n三。', held);
  assert.deepEqual(split.map(e => [e.target_index, e.origin]), [[1, 'manual'], [2, 'manual']]);
  assert.ok(split.every(e => e.source_hash === null && e.direction === null));
  // A touched paragraph becomes protected only when asked (ordinary typing does not create protection).
  assert.deepEqual(remapParagraphProtection(before, '一。\n\n二改。\n\n三。', []), []);
  const protectedEdit = remapParagraphProtection(before, '一。\n\n二改。\n\n三。', [], { protectTouched: true });
  assert.deepEqual(protectedEdit.map(e => [e.target_index, e.origin]), [[1, 'manual']]);
  assert.equal(protectedEdit[0].target_hash, sha256Hex('二改。'));
  // Save re-anchors hashes and drops entries with no paragraph; a changed confirmed paragraph is downgraded.
  const saved = paragraphProtectionForSave([...held, entry(7, 'gone')], '一。\n\n二改。\n\n三。');
  assert.deepEqual(saved.map(e => [e.target_index, e.origin]), [[1, 'manual']]);
  assert.deepEqual(paragraphProtectionForSave([], before), []);
  assert.equal(paragraphProtectionNeeded({ formatEnvelope: null, paragraphProtection: [], untouchedMachineTargetSegments: [] }), false);
  assert.equal(paragraphProtectionNeeded({ formatEnvelope: null, paragraphProtection: [], untouchedMachineTargetSegments: [0] }), true);
  const srtParsed = await parseSrt('1\n00:00:01,000 --> 00:00:02,000\n今汐\n');
  assert.equal(paragraphProtectionNeeded({ formatEnvelope: formatEnvelopeOf(srtParsed.envelope), paragraphProtection: [] }), true);
});

test('protection matching resolves unreachable, moved, duplicate and out-of-range entries by exact hash rules', () => {
  const target = ['同。', '独一。', '同。', '末。'].join('\n\n');
  assert.deepEqual([...protectedParagraphIndices([entry(0, '同。')], target)], [0]);
  assert.deepEqual([...protectedParagraphIndices([entry(0, '独一。')], target)], [1], 'unique hash relocates');
  assert.deepEqual([...protectedParagraphIndices([entry(3, '同。')], target)], [3], 'duplicate hash keeps the in-range index');
  assert.deepEqual([...protectedParagraphIndices([entry(9, '同。')], target)], [], 'duplicate hash out of range is dropped');
  assert.deepEqual([...protectedParagraphIndices([entry(9, '独一。')], target)], [1], 'unique hash relocates even from out of range');
  assert.deepEqual([...protectedParagraphIndices([entry(1, 'missing')], target)], [1], 'missing hash keeps the in-range index');
  assert.deepEqual(
    [...protectedParagraphIndices([entry(0, '同。'), entry(3, '同。'), entry(9, '同。'), entry(1, 'missing')], target)]
      .sort((a, b) => a - b),
    [0, 1, 3],
  );

  const restored = restoreParagraphProtection(
    [entry(3, '同。', 'confirmed', { source: '同源。', direction: 'en' }), entry(9, '同。'), entry(9, '独一。')],
    target,
  );
  assert.deepEqual(restored.map(e => [e.target_index, e.origin, e.target_hash]), [
    [1, 'manual', sha256Hex('独一。')],
    [3, 'manual', sha256Hex('末。')],
  ]);
  assert.equal(restored[1].source_hash, null);
  assert.equal(restored[1].direction, null);
  const moved = restoreParagraphProtection(
    [entry(0, '独一。', 'confirmed', { source: '独一源。', direction: 'en' })],
    target,
  );
  assert.equal(moved[0].target_index, 1);
  assert.equal(moved[0].origin, 'confirmed');
  assert.equal(moved[0].source_hash, sha256Hex('独一源。'));
  assert.equal(moved[0].direction, 'zh-en');
});

test('protection remap keeps duplicate paragraphs distinct through inserts, deletes and unrelated edits', () => {
  const before = ['甲。', '同。', '乙。', '同。', '丙。'].join('\n\n');
  const held = [
    ...addParagraphProtection([], before, [1], 'confirmed', { source: '同源。', direction: 'en' }),
    ...addParagraphProtection([], before, [3], 'manual'),
  ];
  assert.deepEqual(
    paragraphProtectionForSave(held, before).map(e => [e.target_index, e.origin, e.target_hash]),
    [[1, 'confirmed', sha256Hex('同。')], [3, 'manual', sha256Hex('同。')]],
  );

  const inserted = remapParagraphProtection(before, ['新。', ...before.split('\n\n')].join('\n\n'), held);
  assert.deepEqual(inserted.map(e => [e.target_index, e.origin, e.target_hash]), [
    [2, 'confirmed', sha256Hex('同。')],
    [4, 'manual', sha256Hex('同。')],
  ]);
  assert.equal(inserted[0].source_hash, sha256Hex('同源。'));
  assert.equal(inserted[0].direction, 'zh-en');

  const deleted = remapParagraphProtection(before, ['同。', '乙。', '同。', '丙。'].join('\n\n'), held);
  assert.deepEqual(deleted.map(e => [e.target_index, e.origin]), [[0, 'confirmed'], [2, 'manual']]);
  assert.deepEqual(deleted.map(e => e.target_hash), [sha256Hex('同。'), sha256Hex('同。')]);

  const edited = remapParagraphProtection(before, ['甲改。', '同。', '乙。', '同。', '丙。'].join('\n\n'), held);
  assert.deepEqual(edited.map(e => [e.target_index, e.origin]), [[1, 'confirmed'], [3, 'manual']]);
  assert.equal(edited[0].target_hash, held[0].target_hash);
  assert.equal(edited[1].target_hash, held[1].target_hash);

  const split = remapParagraphProtection(before, ['甲。', '同前。', '同后。', '乙。', '同。', '丙。'].join('\n\n'), held);
  assert.deepEqual(split.map(e => [e.target_index, e.origin]), [[1, 'manual'], [2, 'manual'], [4, 'manual']]);
});

test('protected paragraphs are never overwritten by automatic propagation, even when the target is machine-untouched', () => {
  const source = 'X\n\nA\n\nY\n\nX\n\nA\n\nY';
  const target = 'x\n\na-old\n\ny\n\nx\n\na-saved\n\ny';
  const draft = { source, target, direction: 'en', alignments: null };
  const machine = [3, 4, 5];
  const unprotected = applyAutoPropagateToDraft({
    draft, sourceSegmentIndex: 1, sourceText: 'A', targetText: 'a-new',
    untouchedMachineTargetSegments: machine,
  });
  assert.equal(unprotected.applied, 1);
  assert.equal(unprotected.appliedSegments[0], 4);
  const protection = [entry(4, 'a-saved')];
  const guarded = applyAutoPropagateToDraft({
    draft, sourceSegmentIndex: 1, sourceText: 'A', targetText: 'a-new',
    untouchedMachineTargetSegments: machine, paragraphProtection: protection,
  });
  assert.equal(guarded.applied, 0);
  assert.equal(guarded.skippedProtected, 1);
  assert.deepEqual(guarded.skippedSegments.map(s => s.reason), ['protected_target']);
  assert.deepEqual(guarded.paragraphProtection, protection);
  assert.deepEqual([...protectedParagraphIndices(protection, target)], [4]);
  assert.deepEqual([...protectedParagraphIndices([entry(4, 'nowhere')], target)], [4], 'conservative');
});

test('a saved v6 manuscript reopens with its skeleton and protection, keeps switching columns, and exports the same bytes', async () => {
  const scenarios = [
    { name: 'pv-ep01.srt', raw: '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n声骸\r\n', target: 'Jinhsi\n\nEcho' },
    { name: 'table.csv', raw: 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n', target: 'Jinhsi the Resonator\n\nEcho the resonator', columns: { source: 1, target: 2 } },
    { name: 'strings.json', raw: '{"count":9007199254740993,"name":"今汐"}', target: 'Jinhsi' },
  ];
  for (const scenario of scenarios) {
    const doc = createWorkbenchController();
    assert.equal((await doc.importFile(fileOf(scenario.name, scenario.raw))).status, 'imported', scenario.name);
    const imported = doc.getSnapshot();
    assert.equal(imported.formatEnvelope.raw, scenario.raw, scenario.name);
    if (scenario.columns) assert.deepEqual(imported.formatEnvelope.columns, scenario.columns, scenario.name);
    doc.editText('target', scenario.target);
    const saved = doc.save();
    const v6 = JSON.parse(saved.content);
    assert.equal(v6.format, 'wuwaterm-manuscript-v6', scenario.name);
    assert.deepEqual(v6.paragraph_protection.map(e => [e.target_index, e.origin]),
      scenario.target.split('\n\n').map((_, i) => [i, 'manual']), scenario.name);
    const exported = await doc.exportStructured();
    assert.ok(exported, scenario.name);

    const reopened = createWorkbenchController();
    assert.equal((await reopened.importFile(fileOf('wuwaterm-manuscript.json', saved.content))).status, 'imported', scenario.name);
    const snapshot = reopened.getSnapshot();
    assert.equal(snapshot.structuredFormat.kind, imported.structuredFormat.kind, scenario.name);
    assert.deepEqual(snapshot.formatEnvelope, v6.format_envelope, scenario.name);
    assert.deepEqual(snapshot.paragraphProtection, v6.paragraph_protection, scenario.name);
    assert.equal(snapshot.draft.source, imported.draft.source, `${scenario.name}: the bilingual manuscript is kept`);
    assert.equal(snapshot.draft.target, scenario.target, scenario.name);
    assert.equal(reopened.save().content, saved.content, `${scenario.name}: unchanged reopened bytes`);
    assert.equal((await reopened.exportStructured()).content, exported.content, `${scenario.name}: lossless original-format export`);
  }

  // A column change after reopening is part of the document (dirty) and updates the saved envelope columns.
  const doc = createWorkbenchController();
  const csv = scenarios[1].raw;
  await doc.importFile(fileOf('table.csv', csv));
  doc.editText('target', 'Jinhsi\n\nEcho');
  const saved = doc.save();
  const reopened = createWorkbenchController();
  await reopened.importFile(fileOf('wuwaterm-manuscript.json', saved.content));
  const switched = await reopened.setStructuredCsvColumns(0, 2, { force: true });
  assert.equal(switched.status, 'updated');
  const afterSwitch = reopened.getSnapshot();
  assert.deepEqual(afterSwitch.formatEnvelope.columns, { source: 0, target: 2 });
  assert.equal(afterSwitch.formatEnvelope.raw, csv);
  const resaved = JSON.parse(reopened.save().content);
  assert.deepEqual(resaved.format_envelope.columns, { source: 0, target: 2 });
});

test('a tampered v6 file opens the bilingual manuscript but not the skeleton, and a compatible copy drops both v6 fields', async () => {
  const doc = createWorkbenchController();
  const csv = 'id,zh,en\n1,今汐,Jinhsi\n2,声骸,Echo\n';
  await doc.importFile(fileOf('table.csv', csv));
  doc.editText('target', 'Jinhsi edited\n\nEcho edited');
  const saved = JSON.parse(doc.save().content);
  const tampered = JSON.stringify({ ...saved, format_envelope: { ...saved.format_envelope, raw_sha256: '0'.repeat(64) } });
  const reopened = createWorkbenchController();
  assert.equal((await reopened.importFile(fileOf('wuwaterm-manuscript.json', tampered))).status, 'imported');
  const snapshot = reopened.getSnapshot();
  assert.equal(snapshot.structuredFormat, null, 'the skeleton is rejected');
  assert.equal(snapshot.formatEnvelope, null);
  assert.equal(snapshot.draft.source, '今汐\n\n声骸');
  assert.equal(snapshot.draft.target, 'Jinhsi edited\n\nEcho edited', 'the translation is kept');
  assert.equal(snapshot.notice, 'manuscriptSkeletonRejected');
  assert.equal(await reopened.exportStructured(), null);
  // The protection list survives a rejected skeleton (it does not depend on it).
  assert.equal(snapshot.paragraphProtection.length, 2);

  const copy = reopened.saveCompatibleCopy();
  assert.equal(copy.filename, 'wuwaterm-manuscript-compatible.json');
  const parsedCopy = JSON.parse(copy.content);
  assert.equal(parsedCopy.format === 'wuwaterm-manuscript-v6', false);
  assert.equal(Object.hasOwn(parsedCopy, 'format_envelope'), false);
  assert.equal(Object.hasOwn(parsedCopy, 'paragraph_protection'), false);
});

test('protection follows a manual edit into the saved file and a confirmed origin keeps its source hash and pair', () => {
  const target = '一。\n\n二。\n\n三。';
  const confirmed = addParagraphProtection([], target, [1], 'confirmed', { source: '二原文。', direction: 'en' });
  assert.equal(confirmed[0].origin, 'confirmed');
  assert.equal(confirmed[0].source_hash, sha256Hex('二原文。'));
  assert.equal(confirmed[0].direction, 'zh-en');
  const manual = addParagraphProtection(confirmed, target, [1], 'manual');
  assert.equal(manual[0].origin, 'manual');
  assert.equal(manual[0].source_hash, null);
  assert.equal(textSha256('一。'), sha256Hex('一。'));
});

test('a confirmed segment is held as confirmed protection with its source hash and language pair', async () => {
  const doc = createWorkbenchController();
  await doc.importFile(fileOf('table.csv', 'id,zh,en\n1,今汐,Jinhsi\n2,声骸,Echo\n'));
  assert.equal(doc.recordConfirmedTargetProtection(0, '今汐'), true);
  const [held] = doc.getSnapshot().paragraphProtection;
  assert.equal(held.origin, 'confirmed');
  assert.equal(held.source_hash, sha256Hex('今汐'));
  assert.equal(held.direction, 'zh-en');
  assert.equal(doc.recordConfirmedTargetProtection(0, '今汐'), false, 'an identical confirmation changes nothing');
  assert.equal(doc.recordConfirmedTargetProtection(9, '今汐'), false, 'an unknown segment changes nothing');
});

test('ordinary target typing never creates protection, so an ordinary manuscript keeps its lowest format', () => {
  const doc = createWorkbenchController();
  doc.replaceWithText('今汐出发。\n\n声骸出现。');
  doc.editText('target', 'Jinhsi.\n\nEcho.');
  const snapshot = doc.getSnapshot();
  assert.deepEqual(snapshot.paragraphProtection, []);
  assert.equal(snapshot.formatEnvelope, null);
  assert.equal(JSON.parse(doc.save().content).format, 'wuwaterm-manuscript-v1');
  // A structured skeleton is one of the four cases that do maintain protection.
  const structured = createWorkbenchController();
  return structured.importFile(fileOf('table.csv', 'id,zh,en\n1,今汐,Jinhsi\n')).then(() => {
    structured.editText('target', 'Jinhsi edited');
    assert.equal(structured.getSnapshot().paragraphProtection.length, 1);
    assert.equal(JSON.parse(structured.save().content).format, 'wuwaterm-manuscript-v6');
  });
});

test('whole-document machine translation replaces the target and clears old protection', async () => {
  const maker = createWorkbenchController();
  await maker.importFile(fileOf('table.csv', 'id,zh,en\n1,今汐,Jinhsi\n2,声骸,Echo\n'));
  maker.editText('target', 'Jinhsi edited\n\nEcho edited');
  const v6 = maker.save().content;
  assert.equal(JSON.parse(v6).paragraph_protection.length, 2);

  const doc = createWorkbenchController({
    post: async () => ({
      response: new Response(JSON.stringify({ text: 'Machine target.' }), { status: 200, headers: { 'content-type': 'application/json' } }),
      value: { text: 'Machine target.' },
    }),
  });
  await doc.importFile(fileOf('wuwaterm-manuscript.json', v6));
  assert.equal(doc.getSnapshot().paragraphProtection.length, 2);
  await doc.translateInReview();
  const after = doc.getSnapshot();
  assert.equal(after.draft.target, 'Machine target.');
  assert.deepEqual(after.paragraphProtection, [], 'old anchors cannot survive a replaced target');
});

test('reopening a valid v6 file while the local WASM kernel is unavailable preserves formatEnvelope for saving and disables export cleanly', async () => {
  const maker = createWorkbenchController();
  const csv = 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n';
  await maker.importFile(fileOf('table.csv', csv));
  maker.editText('target', 'Jinhsi edited\n\nEcho edited');
  const savedText = maker.save().content;
  const savedV6 = JSON.parse(savedText);

  setSharedTextKernelClientOverride({
    formatsParse: async () => ({ ok: false, reason: 'wasm_load_failed' }),
  });
  try {
    assert.deepEqual(
      await restoreFormatEnvelope(savedV6.format_envelope),
      { status: 'kernel_unavailable', envelope: savedV6.format_envelope },
    );

    const reopened = createWorkbenchController();
    assert.equal((await reopened.importFile(fileOf('wuwaterm-manuscript.json', savedText))).status, 'imported');
    const snap = reopened.getSnapshot();
    assert.equal(snap.structuredFormat, null, 'original-format export skeleton is disabled while kernel is unavailable');
    assert.deepEqual(snap.formatEnvelope, savedV6.format_envelope, 'valid formatEnvelope must be preserved, never discarded');
    assert.equal(snap.notice, 'manuscriptSkeletonKernelUnavailable');
    assert.equal(await reopened.exportStructured(), null);
    assert.equal(reopened.save().content, savedText, 're-saving must keep the exact v6 format_envelope intact');
  } finally {
    setSharedTextKernelClientOverride(null);
  }
});
