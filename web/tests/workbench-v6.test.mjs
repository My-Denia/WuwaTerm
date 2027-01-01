import { replacements } from '../lib/workbench-document-ops.ts';
import assert from 'node:assert/strict';
import test from 'node:test';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import {
  fileProtection, formatEnvelopeOf, languageDirectionOf, openProtection, paragraphProtectionOf, restoreFormatEnvelope, textSha256 as sha256Hex,
} from '../lib/workbench-protection.ts';
import { seed } from './helpers/ownership-cases.mjs';
import { projection, planOf, project } from '../lib/draft-ownership.ts';
import { makeDraftFile } from '../lib/local-draft.ts';
import { setSharedTextKernelClientOverride } from '../lib/structure-worker-client.ts';
import { parseCsv, parseSrt, parseStructuredJson } from '../lib/structured-formats.ts';
import { segmentParagraphs } from '../lib/tm-segment.ts';
import { buildSegmentStatusRows } from '../lib/workbench-segment-filter.ts';
import { documentResponse, documentRoute } from './helpers/document-fake.mjs';

const restoreParagraphProtection = (entries, target) => paragraphProtectionOf(opened(target, entries));
const csv = 'id,zh,en\n1,今汐,Jinhsi\n2,声骸,Echo\n';
const csvCrlf = csv.replaceAll('\n', '\r\n');
const srt = '\uFEFF1\r\n00:00:01,000 --> 00:00:03,500\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n声骸\r\n';
const json = '{"count":9007199254740993,"name":"今汐"}';

async function importedFile(text, name = 'wuwaterm-manuscript.json', options) {
  const doc = createWorkbenchController(options);
  assert.equal((await doc.importFile(new File([text], name))).status, 'imported', name);
  return doc;
}

async function editedTable(raw = csv) {
  const doc = await importedFile(raw, 'table.csv');
  doc.editText('target', 'Jinhsi edited\n\nEcho edited');
  return doc;
}

const span = (doc, field, text) => {
  const start = doc.getSnapshot().draft[field].indexOf(text);
  return { start, end: start + text.length, text };
};
const entry = (index, target, origin = 'manual', pair = null) => ({
  target_index: index,
  target_hash: sha256Hex(target),
  origin,
  source_hash: pair ? sha256Hex(pair.source) : null,
  direction: pair ? languageDirectionOf(pair.direction) : null,
});
/** A manuscript whose file protects `entries`, and the same after its translation was typed into. */
const opened = (target, entries) => {
  const draft = { source: '源。', target, direction: 'en', alignments: null };
  openProtection(draft, entries);
  return draft;
};
const typed = (draft, target) => {
  if (target === draft.target) return draft;
  const next = { ...draft, target };
  const current = projection(draft);
  const session = current.session.fork();
  project(next, session, session.editBatch(replacements(draft, next)), current.restoredProtection);
  return next;
};
const rowsOf = doc => buildSegmentStatusRows({ draft: doc.getSnapshot().draft });
const protection = doc => paragraphProtectionOf(doc.getSnapshot().draft, false);
/** A saved manuscript opened again: from its file, and from the draft the browser kept, over other work. */
const openedAgain = async content => {
  const file = await importedFile(content, 'many.json', { onPoolRefresh() {} });
  const kept = createWorkbenchController({ onPoolRefresh() {} });
  kept.replaceWithText('别的内容。');
  kept.replaceWithWorkfile((await kept.importFile(makeDraftFile(content), { localDraft: true })).pendingWorkfile);
  return [file, kept];
};

test('a format envelope round-trips each structured kind and rejects a tampered digest or slot list', async () => {
  const cases = [
    [(await parseSrt(srt)).envelope, srt],
    [(await parseCsv(csvCrlf, 'table.csv', { sourceColIndex: 1, targetColIndex: 2 })).envelope, csvCrlf],
    [(await parseStructuredJson(json)).envelope, json],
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
  assert.equal((await restoreFormatEnvelope({ ...formatEnvelopeOf(cases[0][0], srt), kind: 'csv' })).status, 'rejected');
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
  assert.deepEqual(kept, [entry(1, '改过的译文。')]);
  assert.deepEqual(restoreParagraphProtection([entry(9, 'nowhere at all')], target), []);
  // Entries that resolve to one index keep the strongest origin.
  const merged = restoreParagraphProtection([entry(0, first.text), entry(0, first.text, 'confirmed', { source: '今汐出发。', direction: 'en' })], target);
  assert.equal(merged.length, 1);
  assert.equal(merged[0].origin, 'confirmed');
});

test('protection stays with its paragraph through inserts, splits and deletes', () => {
  const held = opened('一。\n\n二。\n\n三。', [entry(1, '二。', 'confirmed', { source: '二原文。', direction: 'en' })]);
  const after = target => paragraphProtectionOf(typed(held, target));
  assert.deepEqual(after('新。\n\n一。\n\n二。\n\n三。').map(e => [e.target_index, e.origin, e.source_hash]),
    [[0, 'manual', null], [2, 'confirmed', sha256Hex('二原文。')]], 'what is typed next to it is protected too');
  assert.deepEqual(after('二。\n\n三。').map(e => [e.target_index, e.origin]), [[0, 'confirmed']]);
  // Both halves of a split paragraph stay protected; neither reads as it was confirmed.
  const split = after('一。\n\n二前。\n\n二后。\n\n三。');
  assert.deepEqual(split.map(e => [e.target_index, e.origin]), [[1, 'manual'], [2, 'manual']]);
  assert.ok(split.every(e => e.source_hash === null && e.direction === null));
  assert.deepEqual(after('一。\n\n二改。\n\n三。'), [entry(1, '二改。')]);
  assert.deepEqual(after('一。\n\n三。'), []);
});

test('protection matching resolves unreachable, moved, duplicate and out-of-range entries by exact hash rules', () => {
  const target = ['同。', '独一。', '同。', '末。'].join('\n\n');
  const at = (...entries) => restoreParagraphProtection(entries, target).map(e => e.target_index);
  assert.deepEqual(at(entry(0, '同。')), [0]);
  assert.deepEqual(at(entry(0, '独一。')), [1], 'unique hash relocates');
  assert.deepEqual(at(entry(3, '同。')), [3], 'duplicate hash keeps the in-range index');
  assert.deepEqual(at(entry(9, '同。')), [], 'duplicate hash out of range is dropped');
  assert.deepEqual(at(entry(9, '独一。')), [1], 'unique hash relocates even from out of range');
  assert.deepEqual(at(entry(1, 'missing')), [1], 'missing hash keeps the in-range index');
  assert.deepEqual(at(entry(0, '同。'), entry(3, '同。'), entry(9, '同。'), entry(1, 'missing')), [0, 1, 3]);

  const restored = restoreParagraphProtection(
    [entry(3, '同。', 'confirmed', { source: '同源。', direction: 'en' }), entry(9, '同。'), entry(9, '独一。')],
    target,
  );
  assert.deepEqual(restored, [entry(1, '独一。'), entry(3, '末。')]);
  const moved = restoreParagraphProtection(
    [entry(0, '独一。', 'confirmed', { source: '独一源。', direction: 'en' })],
    target,
  );
  assert.deepEqual(moved, [entry(1, '独一。', 'confirmed', { source: '独一源。', direction: 'en' })]);
  assert.equal(moved[0].direction, 'zh-en');
});

test('protection tells paragraphs of the same text apart', () => {
  const texts = ['甲。', '同。', '乙。', '同。', '丙。'];
  const held = opened(texts.join('\n\n'), [entry(1, '同。', 'confirmed', { source: '同源。', direction: 'en' }), entry(3, '同。')]);
  const after = changed => paragraphProtectionOf(typed(held, changed.join('\n\n'))).map(e => [e.target_index, e.origin]);
  assert.deepEqual(after(texts), [[1, 'confirmed'], [3, 'manual']]);
  assert.deepEqual(after(['新。', ...texts]), [[0, 'manual'], [2, 'confirmed'], [4, 'manual']]);
  assert.deepEqual(after(texts.slice(1)), [[0, 'confirmed'], [2, 'manual']]);
  assert.deepEqual(after(['甲。', '同前。', '同后。', '乙。', '同。', '丙。']), [[1, 'manual'], [2, 'manual'], [4, 'manual']]);
});

test('a saved v8 manuscript reopens with its skeleton and protection, keeps switching columns, and exports the same bytes', async () => {
  const scenarios = [
    { name: 'pv-ep01.srt', raw: srt, target: 'Jinhsi\n\nEcho' },
    { name: 'table.csv', raw: csvCrlf, target: 'Jinhsi the Resonator\n\nEcho the resonator', columns: { source: 1, target: 2 } },
    { name: 'strings.json', raw: json, target: 'Jinhsi' },
  ];
  for (const scenario of scenarios) {
    const doc = await importedFile(scenario.raw, scenario.name);
    const imported = doc.getSnapshot();
    assert.equal(imported.formatEnvelope.raw, scenario.raw, scenario.name);
    if (scenario.columns) assert.deepEqual(imported.formatEnvelope.columns, scenario.columns, scenario.name);
    doc.editText('target', scenario.target, { typed: {
      base: imported.draft.target, hand: true, pasted: true,
      ranges: [{ from: 0, to: imported.draft.target.length, insert: scenario.target }],
    } });
    assert.ok(doc.confirmOrder(doc.getSnapshot().draft), scenario.name);
    const saved = doc.save();
    const v6 = JSON.parse(saved.content);
    assert.equal(v6.format, 'wuwaterm-manuscript-v8', scenario.name);
    assert.deepEqual(v6.paragraph_protection, []);
    assert.equal(v6.alignments, null);
    assert.deepEqual(protection(doc).map(e => [e.target_index, e.origin]),
      scenario.target.split('\n\n').map((_, i) => [i, 'manual']), scenario.name);
    const exported = await doc.exportStructured();
    assert.ok(exported, scenario.name);

    const reopened = await importedFile(saved.content);
    const snapshot = reopened.getSnapshot();
    assert.equal(snapshot.structuredFormat.kind, imported.structuredFormat.kind, scenario.name);
    assert.deepEqual(snapshot.formatEnvelope, v6.format_envelope, scenario.name);
    assert.deepEqual(protection(reopened), protection(doc), scenario.name);
    assert.equal(snapshot.draft.source, imported.draft.source, `${scenario.name}: the bilingual manuscript is kept`);
    assert.equal(snapshot.draft.target, scenario.target, scenario.name);
    assert.equal(reopened.save().content, saved.content, `${scenario.name}: unchanged reopened bytes`);
    assert.equal((await reopened.exportStructured()).content, exported.content, `${scenario.name}: lossless original-format export`);
  }

  // A column change after reopening is part of the document (dirty) and updates the saved envelope columns.
  const doc = await importedFile(csvCrlf, 'table.csv');
  doc.editText('target', 'Jinhsi\n\nEcho');
  const reopened = await importedFile(doc.save().content);
  const switched = await reopened.setStructuredCsvColumns(0, 2, { force: true });
  assert.equal(switched.status, 'updated');
  const afterSwitch = reopened.getSnapshot();
  assert.deepEqual(afterSwitch.formatEnvelope.columns, { source: 0, target: 2 });
  assert.equal(afterSwitch.formatEnvelope.raw, csvCrlf);
  const resaved = JSON.parse(reopened.save().content);
  assert.deepEqual(resaved.format_envelope.columns, { source: 0, target: 2 });
});

test('a tampered v6 file opens the bilingual manuscript but not the skeleton', async () => {
  const doc = await editedTable();
  const saved = JSON.parse(doc.save().content);
  saved.format = 'wuwaterm-manuscript-v6';
  delete saved.entity_profiles;
  delete saved.translation_state;
  saved.paragraph_protection = protection(doc);
  saved.format_envelope.raw_sha256 = '0'.repeat(64);
  const reopened = await importedFile(JSON.stringify(saved));
  const snapshot = reopened.getSnapshot();
  assert.equal(snapshot.structuredFormat, null, 'the skeleton is rejected');
  assert.equal(snapshot.formatEnvelope, null);
  assert.equal(snapshot.draft.source, '今汐\n\n声骸');
  assert.equal(snapshot.draft.target, 'Jinhsi edited\n\nEcho edited', 'the translation is kept');
  assert.equal(snapshot.notice, 'manuscriptSkeletonRejected');
  assert.equal(await reopened.exportStructured(), null);
  // The protection list survives a rejected skeleton (it does not depend on it).
  assert.equal(protection(reopened).length, 2);

  const upgraded = JSON.parse(reopened.save().content);
  assert.equal(upgraded.format_envelope, null);
  assert.deepEqual([upgraded.source, upgraded.target], [saved.source, saved.target]);
  assert.deepEqual(upgraded.paragraph_protection, protection(reopened));
});

test('a confirmed segment is held as confirmed protection with its source hash and language pair', async () => {
  const doc = await importedFile('id,zh,en\n1,今汐,Jinhsi\n', 'table.csv');
  const [row] = rowsOf(doc);
  // The memory panel gives the whole box when there is only one paragraph.
  doc.recordConfirmedTargetProtection([{ ...row, targetText: `${row.targetText}\n` }]);
  const held = entry(0, 'Jinhsi', 'confirmed', { source: '今汐', direction: 'en' });
  assert.deepEqual(protection(doc), [held]);
  doc.recordConfirmedTargetProtection([row, { ...row, index: 9, targetText: 'Echo' }]);
  assert.deepEqual(protection(doc), [held], 'an identical confirmation or an unknown paragraph changes nothing');
  doc.editText('target', 'Jinhsi edited');
  assert.deepEqual(protection(doc), [entry(0, 'Jinhsi edited')]);
});

test('a pending confirmation cannot be reassigned to a moved occurrence', () => {
  const doc = createWorkbenchController();
  doc.editText('source', '今汐\n\n声骸\n\n今州\n\n声骸');
  doc.editText('target', 'Jinhsi\n\nEcho\n\nJinzhou\n\nEcho');
  assert.equal(doc.confirmOrder(doc.getSnapshot().draft), true);
  const rows = rowsOf(doc);
  doc.editText('source', '声骸\n\n今州\n\n声骸');
  doc.editText('target', 'Echo\n\nJinzhou\n\nEcho');
  // Of two that read the same nobody can tell which one was meant.
  doc.recordConfirmedTargetProtection([rows[2], rows[3]]);
  assert.ok(!protection(doc).some(entry => entry.origin === 'confirmed'));
});

test('unpaired typed content is protected without making it known', async () => {
  const doc = createWorkbenchController();
  doc.replaceWithText('今汐出发。\n\n声骸出现。');
  doc.editText('target', 'Jinhsi.\n\nEcho.');
  const snapshot = doc.getSnapshot();
  assert.equal(snapshot.formatEnvelope, null);
  for (const again of await openedAgain(doc.save().content)) assert.deepEqual(protection(again), [entry(0, 'Jinhsi.'), entry(1, 'Echo.')]);
  assert.equal(planOf(snapshot.draft).done.length, 0);
  // In an imported table what is changed is protected, and the translation it came with is not.
  const structured = await importedFile(csv, 'table.csv');
  assert.deepEqual(protection(structured), []);
  structured.editText('target', 'Jinhsi edited\n\nEcho');
  assert.deepEqual(protection(structured), [entry(0, 'Jinhsi edited')]);
});

async function translatedLines(source) {
  const route = documentRoute(text => text.replace(/第(\d+)句。/g, 'Line $1.'));
  const doc = createWorkbenchController({ onPoolRefresh() {}, streamPost: route.streamPost });
  doc.editText('source', source);
  await doc.startTranslateRun();
  await new Promise(setImmediate);
  assert.equal(doc.getSnapshot().run.phase, 'done');
  return doc;
}

test('more hand edits than a file lists are saved, and all are protected when it is opened again', async () => {
  const numbers = Array.from({ length: 520 }, (_, i) => i + 1);
  const doc = await translatedLines(numbers.map(n => `第${n}句。`).join('\n\n'));
  const edited = numbers.map(n => (n === 2 ? 'Line 2.' : `Line ${n}, mine.`));
  doc.editText('target', edited.join('\n\n'));
  doc.editText('target', [...edited, 'My own note.'].join('\n\n'));
  // One large paste cannot certify that an identical inner line survived.
  assert.equal(protection(doc).length, 521);
  const { content } = doc.save();
  assert.deepEqual(JSON.parse(content).paragraph_protection, []);
  for (const reopened of await openedAgain(content)) {
    assert.deepEqual(protection(reopened), protection(doc));
    reopened.editText('target', [...edited, 'My own note, longer.', 'And one more.'].join('\n\n'));
    assert.equal(protection(reopened).length, 522);
    for (const again of await openedAgain(reopened.save().content)) assert.deepEqual(protection(again), protection(reopened));
  }
});

test('hundreds of own paragraphs beside one a machine wrote are saved and stay protected', async () => {
  const doc = await translatedLines('第1句。');
  const numbers = Array.from({ length: 600 }, (_, i) => i + 2);
  doc.editText('source', ['第1句。', ...numbers.map(n => `第${n}句。`)].join('\n\n'));
  doc.editText('target', ['Line 1.', ...numbers.map(n => `Mine ${n}.`)].join('\n\n'));
  assert.equal(protection(doc).length, 600);
  const reopened = await importedFile(doc.save().content, 'many.json', { onPoolRefresh() {} });
  assert.deepEqual(protection(reopened), protection(doc));
});

test('legacy import preserves approved origin at the relocated target, not at the old index', async () => {
  const doc = createWorkbenchController();
  doc.editText('source', '甲。\n\n乙。');
  doc.editText('target', 'A.\n\nB.😀');
  const file = JSON.parse(doc.save().content);
  file.format = 'wuwaterm-manuscript-v7';
  delete file.translation_state;
  file.paragraph_protection = [entry(0, 'B.😀', 'confirmed', { source: '乙。', direction: 'en' })];
  const reopened = await importedFile(JSON.stringify(file), 'older.json');
  const rows = planOf(reopened.getSnapshot().draft).done;
  assert.deepEqual(rows, []);
  const relocated = [entry(1, 'B.😀', 'confirmed', { source: '乙。', direction: 'en' })];
  assert.deepEqual(protection(reopened), relocated);
  const saved = reopened.save().content;
  assert.deepEqual(JSON.parse(saved).paragraph_protection, relocated);
  for (const again of await openedAgain(saved)) assert.deepEqual(protection(again), relocated);
});

test('an older file that lists 512 paragraphs says nothing of its others', async () => {
  const lines = Array.from({ length: 520 }, (_, i) => `Line ${i}.`);
  const doc = createWorkbenchController({ onPoolRefresh() {} });
  doc.editText('source', lines.map((_, i) => `第${i}句。`).join('\n\n'));
  doc.editText('target', lines.join('\n\n'));
  assert.equal(doc.confirmOrder(doc.getSnapshot().draft), true);
  doc.recordConfirmedTargetProtection(rowsOf(doc));
  const file = JSON.parse(doc.save().content);
  file.format = 'wuwaterm-manuscript-v7';
  delete file.translation_state;
  file.paragraph_protection = paragraphProtectionOf(doc.getSnapshot().draft);
  assert.equal(file.paragraph_protection.length, 512);
  const reopened = await importedFile(JSON.stringify(file), 'older.json', { onPoolRefresh() {} });
  assert.equal(protection(reopened).length, 512);
});

test('more confirmed paragraphs than a file lists are saved, and all are protected when it is opened again', async () => {
  const numbers = Array.from({ length: 700 }, (_, i) => i + 1);
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.editText('source', numbers.map(n => `第${n}句。`).join('\n\n'));
  doc.editText('target', numbers.map(n => `Line ${n}.`).join('\n\n'));
  assert.ok(doc.confirmOrder(doc.getSnapshot().draft));
  assert.equal(rowsOf(doc).length, 700);
  const rows = rowsOf(doc).slice(100);
  doc.recordConfirmedTargetProtection(rows);
  const held = rows.map(row => row.index);
  assert.deepEqual(protection(doc).filter(e => e.origin === 'confirmed').map(entry => entry.target_index), held);
  assert.equal(protection(doc).length, 700, 'the first 100 typed paragraphs are protected, too');
  const { content } = doc.save();
  assert.deepEqual(JSON.parse(content).paragraph_protection, []);
  for (const reopened of await openedAgain(content)) {
    assert.deepEqual(protection(reopened), protection(doc), 'the 512-entry legacy limit does not drop approvals');
    assert.equal(reopened.save().content, content);
  }
});

test('recording an alignment and taking it away again changes no protection', async () => {
  const route = documentRoute(text => text.replace(/第(\d)句。/g, 'Line $1.'));
  const doc = createWorkbenchController({ onPoolRefresh() {}, streamPost: route.streamPost });
  doc.editText('source', '第1句。\n\n第2句。\n\n第3句。');
  doc.editText('target', 'Brought 1.\n\nBrought 2.\n\nBrought 3.');
  assert.equal(doc.confirmOrder(doc.getSnapshot().draft), true);
  doc.editText('source', '第1句。\n\n第2句。\n\n第3句。\n\n第4句。');
  await doc.startTranslateRun();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(doc.getSnapshot().run.phase, 'done');
  const target = 'Brought 1.\n\nBrought 2.\n\nBrought 3.\n\nLine 4.';
  assert.equal(doc.getSnapshot().draft.target, target);
  doc.editText('target', target.replace('Brought 1', 'Mine 1'));
  const held = [entry(0, 'Mine 1.'), entry(1, 'Brought 2.'), entry(2, 'Brought 3.')];
  assert.deepEqual(protection(doc), held);
  assert.equal(doc.recordAlignment(span(doc, 'source', '第2句。'), span(doc, 'target', 'Brought 2.')), true);
  assert.equal(doc.recordAlignment(span(doc, 'source', '第4句。'), span(doc, 'target', 'Line 4.')), true);
  assert.deepEqual(protection(doc), held);
  doc.recordAlignment(span(doc, 'source', '第4句。'), null, 'release');
  doc.undo();
  assert.deepEqual(protection(doc), held);
  // Opened again, each line is held as it was: the changed and the confirmed one now, a brought and a machine's once changed.
  doc.recordConfirmedTargetProtection([rowsOf(doc)[1]]);
  held[1] = entry(1, 'Brought 2.', 'confirmed', { source: '第2句。', direction: 'en' });
  for (const again of [doc, ...await openedAgain(doc.save().content)]) {
    assert.deepEqual(protection(again), held);
    again.editText('target', 'Mine 1.\n\nBrought 2.\n\nMine 3.\n\nMine 4.');
    assert.deepEqual(protection(again), [...held.slice(0, 2), entry(2, 'Mine 3.'), entry(3, 'Mine 4.')]);
  }
});

test('whole-document machine translation replaces the target and clears old protection', async () => {
  const maker = await editedTable();
  const v6 = maker.save().content;
  assert.equal(protection(maker).length, 2);

  const doc = await importedFile(v6, 'wuwaterm-manuscript.json', {
    streamPost: async (_path, body) => documentResponse(body, text => text === '今汐' ? 'First.' : 'Second.'),
  });
  assert.equal(protection(doc).length, 2);
  await doc.retranslate();
  await new Promise(resolve => setImmediate(resolve));
  const after = doc.getSnapshot();
  assert.equal(after.run.phase, 'done');
  assert.equal(after.draft.target, 'First.\n\nSecond.');
  assert.deepEqual(protection(doc), [], 'old anchors cannot survive a replaced target');
  assert.equal((await doc.exportStructured())?.content, 'id,zh,en\n1,今汐,First.\n2,声骸,Second.\n');
});

test('reopening a valid v6 file while the local WASM kernel is unavailable preserves formatEnvelope for saving and disables export cleanly', async () => {
  const maker = await editedTable(csvCrlf);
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

    const reopened = await importedFile(savedText);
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

test('a restored loose paragraph stays protected when the other paragraph changes', () => {
  const draft = { source: '甲', target: 'A\n\nKeep', direction: 'en', alignments: null };
  const loose = entry(1, 'Keep');
  project(draft, seed(draft.source, draft.target, [
    { start: 0, end: 1, left: 0, right: 1, drafted: true },
  ]));
  openProtection(draft, [loose], 3);
  assert.deepEqual(fileProtection(draft), [loose]);
  const revised = typed(draft, 'Revised\n\nKeep');
  assert.deepEqual(fileProtection(revised), [entry(0, 'Revised'), loose]);
  // Removing the loose paragraph leaves only the edited, linked translation.
  assert.deepEqual(fileProtection(typed(revised, 'Revised')), [entry(0, 'Revised')]);
});
