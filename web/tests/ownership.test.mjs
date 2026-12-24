// Which text of a manuscript is translated already (lib/ownership.ts).
//
// fixtures/document-ownership.json is a byte-for-byte copy of contracts/document-ownership.json in
// My-Denia/WuwaTerm-Windows at 04a58c77, the case table of the module this one is a port of. Both sides run the same
// file: change it there and copy it again. The driver below follows tests/test_document_ownership.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { Document, edit, export_alignments, inferable, land, mark, plan, realign, replace_pair } from '../lib/ownership.ts';
import { documentOf, draftForSave, setDocument, startDocument, writePair } from '../lib/draft-ownership.ts';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/document-ownership.json', import.meta.url), 'utf8'));

/** The pieces spell the two texts they index. */
function consistent(doc) {
  assert.equal(Array.from(doc.src, part => part.text).join(''), doc.source);
  assert.equal(Array.from(doc.tgt, part => part.text).join(''), doc.target);
}

for (const item of fixture.cases) {
  test(`ownership case: ${item.name}`, () => {
    let doc = item.reopen ? Document.reopen(item.source, item.target, item.alignments, item.confirmed)
      : Document.seed(item.source, item.target, item.units);
    const undo = [];
    const redo = [];
    let request = 0;
    let sent = '';
    for (const step of item.edits) {
      const { op } = step;
      if (op === 'undo') { redo.push(doc); doc = undo.pop(); continue; }
      if (op === 'redo') { undo.push(doc); doc = redo.pop(); continue; }
      undo.push(doc);
      redo.length = 0;
      if (op === 'mark') {
        request += 1;
        sent = doc.source;
        doc = mark(plan(doc), request);
      } else if (op === 'land') {
        const result = land(doc, request, sent, step.start, step.end, step.text);
        assert.equal(result === null, step.expect_none ?? false);
        if (result === null) break;
        doc = result;
      } else if (op === 'plan') doc = plan(doc).document;
      else if (op === 'edit') doc = edit(doc, step.changes);
      else if (op === 'replace_pair') doc = replace_pair(doc, step.a, step.b, step.x, step.y, step.text, step.refs, step.human);
      else if (op === 'realign') doc = realign(doc, step.alignments);
      else doc = edit(doc, step.side, step.start, step.end, step.text);
      consistent(doc);
    }
    const found = plan(doc);
    consistent(found.document);
    // `translation_of` asks what a selection's translation is; only the Windows client has that command.
    const { alignments, inferable: inferred, translation_of: _, ...expected } = item.expected;
    if (alignments !== undefined) assert.deepEqual(export_alignments(doc), alignments);
    if (inferred !== undefined) assert.equal(inferable(doc), inferred);
    assert.ok(found.pending.every(slot => found.done.every(row => slot.end <= row.start || slot.start >= row.end)));
    assert.deepEqual({
      source: doc.source,
      target: doc.target,
      pending: found.pending,
      notices: found.notices,
      done: found.done,
    }, expected);
  });
}

test('saved alignments keep both sides and claim no confirmation on reopen', () => {
  const doc = Document.seed('甲\n乙\n丙', 'a\nc', [
    { start: 0, end: 1, left: 0, right: 1 }, { start: 4, end: 5, left: 2, right: 3 }]);
  const rows = export_alignments(doc);
  assert.deepEqual(rows.map(row => row.source.text), ['甲', '乙', '丙']);
  assert.equal(rows[1].target, null);
  assert.equal(rows[2].target.start, 2);
  const again = plan(Document.reopen(doc.source, doc.target, rows));
  assert.deepEqual(again.pending, plan(doc).pending);
  assert.deepEqual(again.done.map(row => row.origin), ['machine', 'machine']);
});

test('a segment translated again replaces only its own pair, counted in code points', () => {
  const doc = Document.seed('𠀀\n\n乙', '💠\n\nb', [
    { start: 0, end: 1, left: 0, right: 1 }, { start: 3, end: 4, left: 3, right: 4 }]);
  const next = replace_pair(doc, 0, 1, 0, 1, 'new');
  assert.equal(next.target, 'new\n\nb');
  assert.deepEqual(plan(next).done.map(row => [row.start, row.end, row.target, row.origin]),
    [[0, 1, 'new', 'machine'], [3, 4, 'b', 'machine']]);
});

// A unit of long paragraphs holds more than one workfile row takes; its lines still pair, so each gets a row of its own.
// Without it the file held no alignments, and reopening by paragraphs gave an inserted line its neighbour's translation.
test('a long unit whose lines pair is saved line by line', () => {
  const source = '甲。\n\n乙。\n\n丙。';
  const target = `${'A'.repeat(1100)}\n\n${'B'.repeat(1100)}\n\nC`;
  const seeded = Document.seed(source, target, [{ start: 0, end: 10, left: 0, right: target.length }]);
  const doc = edit(seeded, 'source', 8, 8, '丁。\n\n');
  const rows = export_alignments(doc);
  assert.ok(rows);
  const again = plan(Document.reopen(doc.source, doc.target, rows));
  assert.deepEqual(again.pending, plan(doc).pending);
});

/** A two-paragraph manuscript this page translated, as the workbench holds it. */
function translated() {
  const empty = { source: '甲。\n\n乙。', target: '', direction: 'zh_en', alignments: null };
  startDocument(empty);
  let doc = writePair(documentOf(empty), { start: 0, oldEnd: 0, inserted: 'A.' }, { start: 0, end: 2 }, { start: 0, end: 2 });
  doc = writePair(doc, { start: 2, oldEnd: 2, inserted: '\n\nB.' }, { start: 4, end: 6 }, { start: 4, end: 6 });
  const draft = { ...empty, target: doc.target };
  setDocument(draft, doc);
  return draft;
}
/** What would be asked for after saving the draft and opening the file again. */
function waitingAfterReopen(draft) {
  const saved = draftForSave(draft).draft;
  assert.ok(saved.alignments, 'the file says which part is translated');
  return plan(Document.reopen(saved.source, saved.target, saved.alignments)).pending.map(slot => [slot.start, slot.end]);
}

test('a manuscript this page translated is saved with what is translated', () => {
  assert.deepEqual(waitingAfterReopen(translated()), []);
});

// The translation is all paired but a source paragraph is not, as after moving text. Kept as they were, the file would
// reopen with that paragraph waiting and translate it a second time.
test('alignments that miss translated source are written again on save', () => {
  const draft = translated();
  const first = { source: { start: 0, end: 2, text: '甲。' }, target: { start: 0, end: 6, text: 'A.\n\nB.' } };
  const stale = { ...draft, alignments: [first] };
  setDocument(stale, documentOf(draft));
  assert.deepEqual(waitingAfterReopen(stale), []);
});

// Its alignments were all invalidated and the file cannot hold what replaced them: saved without a word, reopening
// would no longer offer the paragraph that was still waiting.
test('a manuscript whose waiting part the file cannot mark is saved with a warning', () => {
  const first = `${'甲'.repeat(2100)}。`;
  const draft = { source: `${first}\n\n乙。`, target: 'A.', direction: 'zh_en', alignments: [] };
  setDocument(draft, Document.seed(draft.source, draft.target, [{ start: 0, end: 2101, left: 0, right: 2 }]));
  assert.equal(draftForSave(draft).unaligned, true);
});
