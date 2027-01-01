// The shared scenarios run directly against the native history.
import assert from 'node:assert/strict';
import { decodeState, encodeState } from '../../lib/ownership-state.ts';
import { openSession, land } from '../../lib/ownership.ts';

export const seed = (source, target = '', units = []) => openSession(source, target, { units });
export const text = (session, side) => session.request({ op: 'text', side });

export function played(item) {
  let doc = item.reopen ? openSession(item.source, item.target, { alignments: item.alignments, confirmed: item.confirmed })
    : seed(item.source, item.target, item.units.map(unit => ({ drafted: true, ...unit })));
  let sent;
  for (const step of item.edits) {
    const { op } = step;
    const source = text(doc, 'source'), target = text(doc, 'target');
    if (op === 'undo' || op === 'redo' || op === 'plan') doc[op]();
    else if (op === 'mark') {
      sent = source;
      doc.mark();
    } else if (op === 'land') {
      const result = land(doc, target, sent, step.start, step.end, step.text);
      assert.equal(result === null, step.expect_none ?? false);
      if (result) assert.equal(result.target, text(doc, 'target'));
    } else if (op === 'confirm_order') {
      assert.ok(doc.plan().proposed.length);
      doc.request({ op });
    } else if (op === 'confirm') {
      const unit = doc.request({ op: 'memory' })[step.index];
      assert.ok(unit.trusted);
      assert.deepEqual(unit.target, [step.start, step.end]);
      assert.equal(Array.from(source).slice(...unit.source).join(''), step.source);
      doc.request({ op: 'approve', ids: [unit.id], direction: step.direction });
    } else if (op === 'save' || op === 'legacy') {
      const entries = doc.protection(null, false, true);
      const old = doc;
      doc = op === 'legacy' ? openSession(source, target, { alignments: null })
        : decodeState(encodeState(doc, false), source, target);
      old.free();
      if (entries.length) doc.request({ op: 'restore_protection', entries, version: op === 'save' ? 3 : null });
    } else if (op === 'replace') doc.editText(step.side, step.start, step.end, step.text);
    else if (op === 'replace_pair') {
      const write = () => {
        doc.mark([[step.a, step.b]], [step.x, step.y]);
        assert.ok(land(doc, target, source, step.a, step.b, step.text, step.refs, step.human));
      };
      if (step.refused) assert.throws(write, /invalid manuscript/);
      else write();
    } else if (op === 'realign') {
      if (step.alignments.length) doc.request({ op: 'align', pairs: step.alignments, action: step.action ?? 'align' });
    } else doc.editBatch(op === 'edit' ? step.changes : [step]);
  }
  return doc;
}
