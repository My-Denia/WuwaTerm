// One scenario of fixtures/document-ownership.json, played as tests/test_document_ownership.py plays it.
import assert from 'node:assert/strict';
import { edited } from '../../lib/draft-ownership.ts';
import { decodeState, encodeState } from '../../lib/ownership-state.ts';
import { Document, edit, land, mark, plan, realign, replace_pair } from '../../lib/ownership.ts';

/** The pieces spell the two texts they index. */
export function consistent(doc) {
  assert.equal(Array.from(doc.src, part => part.text).join(''), doc.source);
  assert.equal(Array.from(doc.tgt, part => part.text).join(''), doc.target);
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
    } else if (op === 'plan') doc = plan(doc, step.missing ? { missing: step.missing } : undefined).document;
    else if (op === 'save') doc = decodeState(encodeState(doc, true, false), doc.source, doc.target).document;
    else if (op === 'replace') doc = edited(doc, step.side, [{ start: step.start, oldEnd: step.end, inserted: step.text }]);
    else if (op === 'edit') doc = edit(doc, step.changes);
    else if (op === 'replace_pair') doc = replace_pair(doc, step.a, step.b, step.x, step.y, step.text, step.refs, step.human);
    else if (op === 'realign') doc = realign(doc, step.alignments);
    else doc = edit(doc, step.side, step.start, step.end, step.text);
    consistent(doc);
  }
  return doc;
}
