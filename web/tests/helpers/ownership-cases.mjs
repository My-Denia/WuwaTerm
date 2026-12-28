// One scenario of fixtures/document-ownership.json, played as tests/test_document_ownership.py plays it.
import assert from 'node:assert/strict';
import { documentOf, edited, followDraft, setDocument, writePair } from '../../lib/draft-ownership.ts';
import { decodeState, encodeState } from '../../lib/ownership-state.ts';
import { Document, edit, land, mark, plan, realign, replace_pair, target_lines } from '../../lib/ownership.ts';
import {
  confirmTranslation, openProtection, paragraphProtectionOf, protectedLines, sameProtection, standing,
} from '../../lib/workbench-protection.ts';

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
      if (result === null) continue;
      doc = result;
    } else if (op === 'confirm_order') {
      assert.ok(plan(doc).proposed.length);
      doc = realign(doc, plan(doc).proposed, 'confirm');
    } else if (op === 'plan') doc = plan(doc, step.missing ? { missing: step.missing } : undefined).document;
    else if (op === 'save') doc = decodeState(encodeState(doc, false), doc.source, doc.target);
    else if (op === 'replace') doc = edited(doc, step.side, [{ start: step.start, oldEnd: step.end, inserted: step.text, hand: step.hand }]);
    else if (op === 'edit') doc = edit(doc, step.changes);
    else if (op === 'replace_pair') {
      const write = () => replace_pair(doc, step.a, step.b, step.x, step.y, step.text, step.refs, step.human);
      if (step.refused) assert.throws(write, /invalid manuscript/);
      else doc = write();
    }
    else if (op === 'realign') doc = realign(doc, step.alignments, step.action);
    else doc = edit(doc, [step]);
    consistent(doc);
  }
  return doc;
}

/**
 * Who wrote each line of the translation a scenario of `lines` ends with, and what holds it: `[text, by, held]`, `held` as
 * a file says it ("manual", "confirmed") or null where anything automatic may change it.
 */
export function playedLines(item) {
  const drafted = item.units?.map(unit => ({ drafted: true, ...unit })) ?? [];
  let draft = { source: item.source, target: item.target, direction: 'en', alignments: null };
  if (drafted.length) setDocument(draft, Document.seed(item.source, item.target, drafted));
  const undo = [];
  let sent = '';
  /** The same texts, or those of `doc`, with `doc` beside them. */
  const next = doc => {
    undo.push(draft);
    draft = { ...draft, source: doc.source, target: doc.target };
    setDocument(draft, doc);
  };
  const splices = changes => Object.fromEntries(['source', 'target'].map(side => [side, changes.filter(c => c.side === side)
    .map(({ start, end, text, hand }) => ({ start, oldEnd: end, inserted: text, hand }))]));
  for (const { op, ...step } of item.edits) {
    const doc = documentOf(draft);
    if (op === 'undo') draft = undo.pop();
    else if (op === 'confirm_order') next(realign(doc, plan(doc).proposed, 'confirm'));
    else if (op === 'missing') next(plan(doc, { missing: step }).document);
    else if (op === 'machine') next(mark(plan(standing(doc, null)), (sent = doc.source)));
    else if (op === 'land') next(land(doc, sent, sent, step.start, step.end, step.text));
    else if (op === 'retranslate') {
      const at = { start: step.x, end: step.x + Array.from(step.text).length };
      next(writePair(standing(doc, null), { start: step.x, oldEnd: step.y, inserted: step.text }, { start: step.a, end: step.b }, at, [], step.human));
    }
    else if (op === 'realign') next(realign(doc, step.alignments));
    else if (op === 'confirm') {
      next(doc);
      confirmTranslation(draft, null, [step]);
    } else if (op === 'turn') {
      undo.push(draft);
      draft = { ...draft, direction: draft.direction === 'en' ? 'zh' : 'en' };
      followDraft(undo.at(-1), draft);
    } else if (op === 'open') {
      const entries = paragraphProtectionOf(draft, null);
      draft = { ...draft };
      if (!step.without_state) setDocument(draft, decodeState(encodeState(doc, false), doc.source, doc.target));
      openProtection(draft, entries, !step.without_state);
    } else {
      const changes = splices(step.changes ?? [step]);
      next(['source', 'target'].reduce((now, side) => (changes[side].length ? edited(now, side, changes[side]) : now), doc));
      if (op === 'unify') sameProtection(undo.at(-1), draft, null);
    }
    consistent(documentOf(draft));
  }
  const held = new Map(protectedLines(draft, null).map(line => [line, line.stood?.kept.origin ?? 'manual']));
  return target_lines(documentOf(draft)).map(line => (
    [Array.from(draft.target).slice(line.start, line.end).join(''), line.by, held.get(line) ?? null]));
}
