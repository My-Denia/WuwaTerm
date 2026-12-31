// One scenario of fixtures/document-ownership.json, played as tests/test_document_ownership.py plays it.
import assert from 'node:assert/strict';
import { edited } from '../../lib/draft-ownership.ts';
import { decodeState, encodeState } from '../../lib/ownership-state.ts';
import { Document, edit, land, land_over, mark, plan, realign } from '../../lib/ownership.ts';
/** Transactions keep the editor and the shared model in sync. */
export function consistent(doc) {
  assert.equal(doc.query({ op: 'text', side: 'source' }), doc.source);
  assert.equal(doc.query({ op: 'text', side: 'target' }), doc.target);
}

/** The document the scenario ends with. */
export function played(item) {
  let doc = item.reopen ? Document.reopen(item.source, item.target, item.alignments, item.confirmed)
    : Document.seed(item.source, item.target, item.units.map(unit => ({ drafted: true, ...unit })));
  const undo = [];
  const redo = [];
  let request = 0;
  let sent = '';
  for (const step of item.edits) {
    const { op } = step;
    if (op === 'undo') { redo.push(doc); doc = undo.pop(); doc.restore(); continue; }
    if (op === 'redo') { undo.push(doc); doc = redo.pop(); doc.restore(); continue; }
    undo.push(doc);
    redo.length = 0;
    if (op === 'mark') {
      request += 1;
      sent = doc.source;
      doc = mark(doc, request);
    } else if (op === 'land') {
      const result = land(doc, request, sent, step.start, step.end, step.text);
      assert.equal(result === null, step.expect_none ?? false);
      if (result === null) continue;
      doc = result;
    } else if (op === 'confirm_order') {
      assert.ok(plan(doc).proposed.length);
      doc = realign(doc, plan(doc).proposed, 'confirm');
    } else if (op === 'plan') plan(doc);
    else if (op === 'confirm') {
      const unit = doc.query({ op: 'memory' })[step.index];
      assert.ok(unit.trusted);
      assert.deepEqual(unit.target, [step.start, step.end]);
      assert.equal(Array.from(doc.source).slice(...unit.source).join(''), step.source);
      doc = doc.change({ op: 'approve', ids: [unit.id], direction: step.direction });
    } else if (op === 'save' || op === 'legacy') {
      const entries = doc.query({ op: 'protection', listed: true });
      doc = op === 'legacy' ? Document.reopen(doc.source, doc.target, null)
        : decodeState(encodeState(doc, false), doc.source, doc.target);
      if (entries.length) doc = doc.change({ op: 'restore_protection', entries, version: op === 'save' ? 3 : null });
    }
    else if (op === 'replace') doc = edited(doc, step.side, [{ start: step.start, oldEnd: step.end, inserted: step.text, hand: step.hand }]);
    else if (op === 'edit') doc = edit(doc, step.changes);
    else if (op === 'replace_pair') {
      const write = () => {
        const sent = mark(doc, 1, [{ start: step.a, end: step.b }], [step.x, step.y]);
        return land_over(sent, 1, doc.source, step.a, step.b, step.text, step.refs, step.human).document;
      };
      if (step.refused) assert.throws(write, /invalid manuscript/);
      else doc = write();
    }
    else if (op === 'realign') doc = realign(doc, step.alignments, step.action);
    else doc = edit(doc, [step]);
    consistent(doc);
  }
  return doc;
}
