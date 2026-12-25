// The shared edit-transaction contract (contracts/workbench-state/edit-transactions.json) on Web: the pure transaction in
// lib/manuscript.js, the controller's free edits, notices and undo/redo steps, and the saved manuscript (R9).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  INVALIDATION_REASONS, applyEditTransaction, computeMinimalScalarSplice, parseWorkfile, remapForFreeEdit, serializeWorkfile,
} from '../lib/manuscript.js';
import * as L from '../lib/long-review.ts';
import { diffSplice } from '../lib/semantic-run.js';
import { freshSemantic } from '../lib/semantic-state.js';
import { applyDomChangesToRawWithRange, normalizeLineBreaks } from '../lib/editor-coords.ts';
import { MAX_UNDO, TYPING_COALESCE_MS, canonicalOf, createWorkbenchController } from '../lib/workbench-controller.ts';

const fixture = JSON.parse(readFileSync(new URL('../contracts/workbench-state/edit-transactions.json', import.meta.url), 'utf8'));

const NOTICE = { all: 'editedAlignments', partial: 'editedAlignmentsPartial' };
const toTx = tx => (tx.kind === 'fill'
  ? { kind: 'fill', pairSource: tx.pair_source, at: tx.at, insert: tx.insert, core: tx.core }
  : tx);
const snake = out => ({
  source: out.draft.source,
  target: out.draft.target,
  direction: out.draft.direction,
  alignments: out.draft.alignments,
  invalidated: out.invalidated.map(x => ({ original_index: x.originalIndex, reason: x.reason, entry: x.entry })),
  emptied_targets: out.emptiedTargets.map(x => ({ original_index: x.originalIndex, entry: x.entry })),
  fallback_all: out.fallbackAll,
});
const utf16 = (text, scalar) => Array.from(text).slice(0, scalar).join('').length;

function stepClock(start = 1_700_000_000_000) {
  let now = start;
  let id = 0;
  return {
    clock: {
      now: () => now,
      setTimeout: () => ++id,
      clearTimeout: () => {},
      setInterval: () => ++id,
      clearInterval: () => {},
    },
    at: ms => { now = start + ms; },
  };
}

/** Load `draft` as a new document through the public replacement path (one protected undo step, fresh semantic state). */
function load(doc, draft) {
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: freshSemantic(draft), importedBody: null });
}

/** A controller holding `draft`; trace depths count only steps after this load. */
function loaded(draft) {
  const { clock, at } = stepClock();
  const doc = createWorkbenchController({ clock, onPoolRefresh: () => {} });
  load(doc, draft);
  const base = doc.getSnapshot().history.at(-1).serial;
  const undoDepth = () => {
    const history = doc.getSnapshot().history;
    return history.length - (history[0]?.serial === base ? 1 : 0);
  };
  return { doc, at, undoDepth };
}

test('the fixture names its schema, reasons and undo limits as Web implements them', () => {
  assert.equal(fixture.schema, 'wuwaterm-edit-transaction-cases-v1');
  assert.deepEqual(fixture.reasons, [...INVALIDATION_REASONS]);
  assert.deepEqual(fixture.undo, { limit: MAX_UNDO, coalesce_ms: TYPING_COALESCE_MS });
  assert.ok(fixture.cases.length >= 19);
  // Every rule the contract states has at least one case or trace.
  const covered = new Set([...fixture.cases, ...fixture.traces].flatMap(c => c.rules));
  for (const rule of ['R1', 'R2', 'R3', 'R4', 'R5', 'R6', 'R7', 'R8']) assert.ok(covered.has(rule), `${rule} has no case`);
  for (const reason of INVALIDATION_REASONS) {
    assert.ok(fixture.cases.some(c => c.expect.invalidated.some(x => x.reason === reason)), `${reason} has no case`);
  }
});

test('every case: applyEditTransaction gives the expected draft, invalidated and emptied entries, and never falls back', () => {
  for (const c of fixture.cases) {
    const out = applyEditTransaction(c.draft, toTx(c.transaction));
    const want = Object.fromEntries(Object.entries(c.expect).filter(([key]) => key !== 'alignment_notice'));
    assert.deepEqual(snake(out), want, c.id);
    assert.equal(out.fallbackAll, false, `${c.id}: fallback_all must not trigger`);
    if (c.splice) {
      const { side } = c.splice;
      const got = computeMinimalScalarSplice(c.draft[side], c.expect[side]);
      assert.deepEqual({ side, start: got.start, old_end: got.oldEnd, new_end: got.newEnd }, c.splice, `${c.id}: splice`);
    }
    if (c.utf16_splice) {
      const { side } = c.splice;
      assert.deepEqual({
        side,
        start: utf16(c.draft[side], c.splice.start),
        old_end: utf16(c.draft[side], c.splice.old_end),
        new_end: utf16(c.expect[side], c.splice.new_end),
      }, c.utf16_splice, `${c.id}: UTF-16 reference`);
    }
  }
});

test('the 64-alignment case touches one entry: 31 before it stay identical, 32 after it shift with the same texts', () => {
  const c = fixture.cases.find(x => x.id === 'sixty-four-alignments-one-affected');
  assert.equal(c.draft.alignments.length, 64);
  const out = applyEditTransaction(c.draft, toTx(c.transaction));
  assert.equal(out.draft.alignments.length, 63);
  assert.deepEqual(out.invalidated.map(x => x.originalIndex), [31]);
  assert.deepEqual(out.draft.alignments.slice(0, 31), c.draft.alignments.slice(0, 31));
  assert.deepEqual(out.draft.alignments.slice(31).map(a => a.target.text), c.draft.alignments.slice(32).map(a => a.target.text));
});

test('free-edit and direction cases through the controller: the same alignments, notice and session list', () => {
  for (const c of fixture.cases.filter(x => x.transaction.kind === 'edit' || x.transaction.kind === 'direction')) {
    const { doc } = loaded(c.draft);
    if (c.transaction.kind === 'edit') doc.editText(c.transaction.side, c.transaction.text);
    else doc.setDirection(c.transaction.direction);
    const snap = doc.getSnapshot();
    assert.deepEqual(
      { source: snap.draft.source, target: snap.draft.target, direction: snap.draft.direction, alignments: snap.draft.alignments },
      { source: c.expect.source, target: c.expect.target, direction: c.expect.direction, alignments: c.expect.alignments },
      c.id,
    );
    if (c.expect.alignment_notice) assert.equal(snap.notice, NOTICE[c.expect.alignment_notice], `${c.id}: notice`);
    else assert.ok(!['editedAlignments', 'editedAlignmentsPartial'].includes(snap.notice), `${c.id}: notice ${snap.notice}`);
    assert.deepEqual(
      snap.alignmentInvalidations.map(x => ({ original_index: x.originalIndex, reason: x.reason, entry: x.entry })),
      c.expect.invalidated,
      `${c.id}: session list`,
    );
    // R8: one undo restores the draft before the transaction, with every invalidated entry.
    doc.undo();
    assert.deepEqual(doc.getSnapshot().draft, c.draft, `${c.id}: undo`);
    assert.deepEqual(doc.getSnapshot().alignmentInvalidations, [], `${c.id}: undo session list`);
    doc.dispose();
  }
});

test('R9: a saved manuscript holds only the kept alignments and nothing of the session list', () => {
  for (const c of fixture.cases.filter(x => x.transaction.kind === 'edit' && x.expect.invalidated.length > 0)) {
    const { doc } = loaded(c.draft);
    doc.editText(c.transaction.side, c.transaction.text);
    const snap = doc.getSnapshot();
    assert.ok(snap.alignmentInvalidations.length > 0, c.id);
    const canonical = canonicalOf(snap.draft, snap.choices, snap.reports, snap.semantic, snap.basis);
    assert.ok(canonical, c.id);
    assert.deepEqual(parseWorkfile(canonical).alignments, c.expect.alignments, c.id);
    assert.doesNotMatch(canonical, /invalidat|originalIndex|original_index|fallback|emptied/u, c.id);
    const written = serializeWorkfile({ ...snap.draft, choices: [], history: [] });
    assert.deepEqual(Object.keys(JSON.parse(written)).sort(), ['alignments', 'choices', 'direction', 'format', 'history', 'source', 'target']);
    doc.dispose();
  }
});

test('every trace: undo, redo, coalescing and IME composition steps match through the controller', () => {
  for (const trace of fixture.traces) {
    const { doc, at, undoDepth } = loaded(trace.initial);
    trace.steps.forEach((step, i) => {
      const label = `${trace.id} step ${i} (${step.op})`;
      if (step.op === 'edit') {
        at(step.at_ms);
        doc.editText(step.side, step.text, step.composing ? { composing: true } : {});
      } else if (step.op === 'undo') doc.undo();
      else if (step.op === 'redo') doc.redo();
      else assert.equal(step.op, 'check', label);
      const e = step.expect;
      if (!e) return;
      const snap = doc.getSnapshot();
      if ('undo_depth' in e) assert.equal(undoDepth(), e.undo_depth, `${label}: undo depth`);
      if ('redo_depth' in e) assert.equal(doc.redoDepth(), e.redo_depth, `${label}: redo depth`);
      if ('alignments_count' in e) assert.equal(snap.draft.alignments?.length, e.alignments_count, `${label}: alignments`);
      if ('alignments' in e) assert.deepEqual(snap.draft.alignments, e.alignments, `${label}: alignments`);
      if ('session_invalidated' in e) assert.deepEqual(snap.alignmentInvalidations.map(x => x.reason), e.session_invalidated, `${label}: session`);
      if ('source' in e) assert.equal(snap.draft.source, e.source, `${label}: source`);
      if ('target' in e) assert.equal(snap.draft.target, e.target, `${label}: target`);
      if ('alignment_notice' in e) assert.equal(snap.notice, NOTICE[e.alignment_notice], `${label}: notice`);
    });
    doc.dispose();
  }
});

test('redo of a document replacement restores the replaced text and its protected checkpoint', () => {
  const { doc } = loaded({ source: 'Alpha', target: '甲', direction: 'en', alignments: null });
  doc.editText('source', 'Alpha!');
  load(doc, { source: 'Other', target: '乙', direction: 'en', alignments: null });
  const checkpoint = doc.getSnapshot().documentCheckpoint;
  assert.ok(checkpoint);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha!');
  assert.equal(doc.getSnapshot().documentCheckpoint, null);
  assert.equal(doc.redo(), true);
  const snap = doc.getSnapshot();
  assert.equal(snap.draft.source, 'Other');
  assert.equal(snap.notice, 'redoLocal');
  assert.equal(snap.documentCheckpoint?.kind, checkpoint.kind);
  assert.equal(snap.documentCheckpoint?.entry.draft.source, 'Alpha!');
  assert.equal(snap.documentCheckpoint?.entry, snap.history.at(-1));
  assert.equal(doc.redo(), false);
  doc.dispose();
});

test('an IME composition judges alignments against the text before it: a crossing intermediate state that the end undoes keeps every entry', () => {
  const draft = {
    source: 'Alpha Beta', target: '甲 乙', direction: 'en',
    alignments: [
      { source: { start: 0, end: 5, text: 'Alpha' }, target: { start: 0, end: 1, text: '甲' } },
      { source: { start: 6, end: 10, text: 'Beta' }, target: { start: 2, end: 3, text: '乙' } },
    ],
  };
  const { doc, undoDepth } = loaded(draft);
  // An intermediate composition state that replaces the gap and Beta's start would cross a boundary on its own…
  doc.editText('source', 'AlphaXeta', { composing: true });
  assert.equal(doc.getSnapshot().draft.alignments.length, 1);
  // …but the committed text only inserts inside Alpha, so judged against the base nothing is invalidated.
  doc.editText('source', 'AlpXha Beta', { composing: true });
  doc.editText('source', 'AlpXha Beta');
  assert.deepEqual(doc.getSnapshot().draft.alignments, [
    { source: { start: 0, end: 6, text: 'AlpXha' }, target: { start: 0, end: 1, text: '甲' } },
    { source: { start: 7, end: 11, text: 'Beta' }, target: { start: 2, end: 3, text: '乙' } },
  ]);
  assert.deepEqual(doc.getSnapshot().alignmentInvalidations, []);
  assert.equal(undoDepth(), 1);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().draft, draft);
  doc.dispose();
});

// ---- Long mode: which segment records an edit transaction leaves current --------------------------------------------------
// Four paragraphs of 1,301 scalars on each side, so no two ready pairs merge (segmentation-v1 merges neighbours up to 2,000),
// and explicit alignments covering every paragraph core, as an imported aligned manuscript has them.
const V3 = new URL('../contracts/manuscript-v3/', import.meta.url);
const BASIS = JSON.parse(readFileSync(new URL('valid-v3-all-parts.json', V3), 'utf8')).segments[1].basis;
const FILL_S = ['甲', '乙', '丙', '丁'];
const FILL_T = ['a', 'b', 'c', 'd'];
const LONG_S = FILL_S.map(x => `${x.repeat(1300)}。`);
const LONG_T = FILL_T.map(x => `${x.repeat(1300)}.`);
const LONG_SOURCE = LONG_S.join('\n\n');
const LONG_TARGET = LONG_T.join('\n\n');
const LONG_ALIGNMENTS = LONG_S.map((p, i) => {
  const s = i * 1303; const t = i * 1303;
  return { source: { start: s, end: s + 1301, text: p }, target: { start: t, end: t + 1301, text: LONG_T[i] } };
});
const LONG_DRAFT = { source: LONG_SOURCE, target: LONG_TARGET, direction: 'en', alignments: LONG_ALIGNMENTS };
const EMPTY_RESULT = { truncated: false, evaluated: 1, not_evaluated: 0, findings: [] };

/** Every record checked under BASIS with an empty result and marked finished. */
function checkedLong(draft) {
  let long = L.longFromWorkfile(draft);
  const context = { draft, basis: BASIS };
  for (let i = 0; i < long.records.length; i++) {
    const it = L.segmentInputs(draft).items[i];
    const report = {
      ...L.expandResult({ source_hash: it.sourceHash, target_hash: it.targetHash, basis: BASIS, result: EMPTY_RESULT }, it.sourceCore, it.targetCore),
      request_id: `long-${i}`,
    };
    const out = L.applyResult(long, context, L.segmentRequest(long, i, context), report);
    assert.equal(out.error, null);
    long = L.setFinished(out.long, i, true);
  }
  return long;
}
const states = (long, draft) => long.records.map((_, i) => {
  const view = L.recordView(long, i, { draft, basis: BASIS });
  return `${view.state}${view.finished ? '+finished' : ''}`;
});

test('long mode: the aligned draft pairs into four ready segments, all current and finished after a check', () => {
  const { long, items } = L.segmentInputs(LONG_DRAFT);
  assert.equal(long, true);
  assert.deepEqual(items.map(x => x.pair.status), ['ready', 'ready', 'ready', 'ready']);
  assert.deepEqual(states(checkedLong(LONG_DRAFT), LONG_DRAFT), Array(4).fill('current+finished'));
});

test('long mode R2: an edit inside one aligned paragraph leaves the other three segments current and finished', () => {
  const before = checkedLong(LONG_DRAFT);
  const out = applyEditTransaction(LONG_DRAFT, { kind: 'splice', side: 'source', start: 1303 + 10, end: 1303 + 10, replacement: '戊' });
  assert.deepEqual(out.invalidated, []);
  const after = L.reconcileLong(before, LONG_DRAFT, out.draft);
  assert.deepEqual(states(after, out.draft), ['current+finished', 'pending', 'current+finished', 'current+finished']);
});

test('long mode R1/R5: whitespace typed between aligned paragraphs keeps every segment current and finished', () => {
  const before = checkedLong(LONG_DRAFT);
  const out = applyEditTransaction(LONG_DRAFT, { kind: 'splice', side: 'target', start: 1302, end: 1302, replacement: ' ' });
  assert.deepEqual(out.invalidated, []);
  assert.equal(out.draft.alignments.length, 4);
  const after = L.reconcileLong(before, LONG_DRAFT, out.draft);
  assert.deepEqual(states(after, out.draft), Array(4).fill('current+finished'));
});

test('long mode R4: deleting one paragraph\'s translation keeps its source anchor; only that segment needs work again', () => {
  const before = checkedLong(LONG_DRAFT);
  const t = LONG_ALIGNMENTS[2].target;
  const out = applyEditTransaction(LONG_DRAFT, { kind: 'splice', side: 'target', start: t.start, end: t.end, replacement: '' });
  assert.deepEqual(out.emptiedTargets.map(x => x.originalIndex), [2]);
  assert.equal(out.draft.alignments[2].target, null);
  const { items } = L.segmentInputs(out.draft);
  assert.deepEqual(items.map(x => x.pair.status), ['ready', 'ready', 'untranslated', 'ready']);
  const after = L.reconcileLong(before, LONG_DRAFT, out.draft);
  assert.deepEqual(states(after, out.draft), ['current+finished', 'current+finished', 'pending', 'current+finished']);
});

// segmentation-v1 (Core contracts/segmentation-v1.json) pairs explicit alignments only when they cover every non-whitespace
// scalar; otherwise the whole manuscript is one needs_manual_split pair. Once an edit invalidates an entry of a covering list,
// the kept list leaves an uncovered gap, so the records pair with gap regions instead (manuscript-v5 SPEC "Gap-tolerant segment
// records"): the two kept alignments keep their segments, results and finished marks, and only the gap needs a manual split.
// Undo restores the records exactly (next test).
test('long mode R3 with covering alignments: the kept list leaves a gap, and only the gap becomes a manual segment', () => {
  const before = checkedLong(LONG_DRAFT);
  const out = applyEditTransaction(LONG_DRAFT, { kind: 'splice', side: 'source', start: 1303 + 1290, end: 2 * 1303 + 10, replacement: '' });
  assert.deepEqual(out.invalidated.map(x => [x.originalIndex, x.reason]), [[1, 'crossed_boundary'], [2, 'crossed_boundary']]);
  assert.equal(out.draft.alignments.length, 2);
  const inputs = L.segmentInputs(out.draft);
  assert.equal(inputs.version, 'segmentation-v1-gaps');
  assert.deepEqual(inputs.items.map(x => x.pair.status), ['ready', 'needs_manual_split', 'ready']);
  const after = L.reconcileLong(before, LONG_DRAFT, out.draft);
  assert.deepEqual(states(after, out.draft), ['current+finished', 'pending', 'current+finished']);
});

test('long mode: undo after an invalidating edit restores the segment records, results and finished marks exactly', async () => {
  const long = checkedLong(LONG_DRAFT);
  const content = serializeWorkfile({ ...LONG_DRAFT, choices: [], history: [], ...L.workfileParts(long, LONG_DRAFT, { basis: BASIS }) });
  const bytes = new TextEncoder().encode(content);
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, post: async () => { throw new Error('unexpected network call'); } });
  const outcome = await doc.importFile({ name: 'long.json', size: bytes.byteLength, arrayBuffer: async () => bytes.buffer.slice(0) });
  assert.equal(outcome.status, 'imported');
  const opened = doc.getSnapshot();
  assert.equal(opened.semantic.long.records.length, 4);
  assert.deepEqual(opened.semantic.long.progress.completed, [0, 1, 2, 3]);
  const chars = Array.from(LONG_SOURCE);
  doc.editText('source', chars.slice(0, 1303 + 1290).join('') + chars.slice(2 * 1303 + 10).join(''));
  const edited = doc.getSnapshot();
  assert.equal(edited.notice, 'editedAlignmentsPartial');
  assert.equal(edited.draft.alignments.length, 2);
  assert.equal(edited.semantic.long.records.length, 3);
  doc.undo();
  const undone = doc.getSnapshot();
  assert.deepEqual(undone.draft, opened.draft);
  assert.equal(undone.semantic.long, opened.semantic.long);
  assert.deepEqual(undone.alignmentInvalidations, []);
  doc.dispose();
});

// ---- EditRangeHint: diffSplice (scalar) reads as without it, computeMinimalScalarSplice (UTF-16) stays inside it --------------------------------

function refDiffSpliceScalar(oldText, newText) {
  if (oldText === newText) return null;
  const a = Array.from(oldText);
  const b = Array.from(newText);
  const max = Math.min(a.length, b.length);
  let prefix = 0;
  while (prefix < max && a[prefix] === b[prefix]) prefix += 1;
  let suffix = 0;
  while (suffix < max - prefix && a[a.length - 1 - suffix] === b[b.length - 1 - suffix]) suffix += 1;
  return { start: prefix, oldEnd: a.length - suffix, newEnd: b.length - suffix };
}

// `tail`: how much text after the reported range stays as it was; the common prefix never reaches into it.
function refComputeMinimalScalarSpliceUtf16(before, after, tail = 0) {
  if (before === after) return null;
  let prefixU = 0;
  const minU = Math.min(before.length, after.length);
  while (prefixU < minU - tail && before.charCodeAt(prefixU) === after.charCodeAt(prefixU)) prefixU += 1;
  if (prefixU > 0) {
    const prev = before.charCodeAt(prefixU - 1);
    if (prev >= 0xD800 && prev <= 0xDBFF) prefixU -= 1;
  }
  let suffixU = 0;
  const maxSuffixU = minU - prefixU;
  while (
    suffixU < maxSuffixU
    && before.charCodeAt(before.length - 1 - suffixU) === after.charCodeAt(after.length - 1 - suffixU)
  ) {
    suffixU += 1;
  }
  if (suffixU > 0) {
    const first = before.charCodeAt(before.length - suffixU);
    if (first >= 0xDC00 && first <= 0xDFFF) suffixU -= 1;
  }
  const start = Array.from(before.slice(0, prefixU)).length;
  const oldMid = Array.from(before.slice(prefixU, before.length - suffixU)).length;
  const newMid = Array.from(after.slice(prefixU, after.length - suffixU)).length;
  return { start, oldEnd: start + oldMid, newEnd: start + newMid, replacementLength: newMid };
}

test('EditRangeHint keeps an edit where it was made on repeated chars (aa -> aaa) and lone surrogates, and keeps diffSplice vs computeMinimalScalarSplice semantics separate', () => {
  // Inserting 'a' at position 0, 1 or 2 of 'aa': a full scan reads it at the end, the alignments follow where it was typed.
  for (const pos of [0, 1, 2]) {
    const hint = { fromUtf16: pos, oldToUtf16: pos, newToUtf16: pos + 1 };
    assert.deepEqual(diffSplice('aa', 'aaa', hint), { start: 2, oldEnd: 2, newEnd: 3 }, `diffSplice aa pos=${pos}`);
    assert.deepEqual(
      computeMinimalScalarSplice('aa', 'aaa', hint),
      { start: pos, oldEnd: pos, newEnd: pos + 1, replacementLength: 1 },
      `computeMinimalScalarSplice aa pos=${pos}`,
    );
  }

  // Lone surrogate cases where scalar comparison (diffSplice) and UTF-16 comparison (computeMinimalScalarSplice) legitimately differ:
  // each must stay strictly identical to its own reference.
  const loneCases = [
    { before: '\uD800a', after: '\uD800b', hint: { fromUtf16: 1, oldToUtf16: 2, newToUtf16: 2 } },
    { before: 'a\uDC00', after: 'b\uDC00', hint: { fromUtf16: 0, oldToUtf16: 1, newToUtf16: 1 } },
    { before: '\uD83D\uDE00', after: '\uD83D\uDE01', hint: { fromUtf16: 1, oldToUtf16: 2, newToUtf16: 2 } },
    { before: '\uD83D\uDE00', after: '\uD83Dx', hint: { fromUtf16: 1, oldToUtf16: 2, newToUtf16: 2 } },
    { before: 'x\uDC00', after: 'x\uD83D\uDC00', hint: { fromUtf16: 1, oldToUtf16: 1, newToUtf16: 2 } },
    { before: '\uD83D\uDC00', after: '\uD83D\uD83D\uDC00', hint: { fromUtf16: 0, oldToUtf16: 0, newToUtf16: 1 } },
  ];
  for (const c of loneCases) {
    assert.deepEqual(diffSplice(c.before, c.after), refDiffSpliceScalar(c.before, c.after));
    assert.deepEqual(diffSplice(c.before, c.after, c.hint), refDiffSpliceScalar(c.before, c.after));
    assert.deepEqual(computeMinimalScalarSplice(c.before, c.after), refComputeMinimalScalarSpliceUtf16(c.before, c.after));
    assert.deepEqual(computeMinimalScalarSplice(c.before, c.after, c.hint),
      refComputeMinimalScalarSpliceUtf16(c.before, c.after, c.before.length - c.hint.oldToUtf16));
  }
  assert.deepEqual(diffSplice('\uD800a', '\uD800b', { fromUtf16: 1, oldToUtf16: 2, newToUtf16: 2 }), { start: 1, oldEnd: 2, newEnd: 2 });
  assert.deepEqual(
    computeMinimalScalarSplice('\uD800a', '\uD800b', { fromUtf16: 1, oldToUtf16: 2, newToUtf16: 2 }),
    { start: 0, oldEnd: 2, newEnd: 2, replacementLength: 2 },
  );
});

test('randomized equivalence (seed=20261201): diffSplice and computeMinimalScalarSplice match references across emoji, repeated chars, CRLF, empty, lone surrogates, multi-edits, and bad ranges', () => {
  // Deterministic Mulberry32 PRNG with documented seed 20261201.
  let seed = 20261201 >>> 0;
  const nextRand = () => {
    seed = (seed + 0x6D2B79F5) >>> 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const randInt = max => Math.floor(nextRand() * max);
  const alphabet = ['a', 'a', 'b', '今', '汐', '😀', '😁', '\r\n', '\r', '\n', '\uD800', '\uD83D', '\uDC00', '\uDE00', ' '];
  const randomText = (maxTokens = 14) => {
    const len = randInt(maxTokens + 1);
    let out = '';
    for (let i = 0; i < len; i += 1) out += alphabet[randInt(alphabet.length)];
    return out;
  };

  for (let trial = 0; trial < 2000; trial += 1) {
    const before = trial < 40 ? '' : randomText(14);
    let after;
    let validRange;
    if (trial % 4 === 0 && before.length > 0) {
      // Multi-change merged range via applyDomChangesToRawWithRange (real CM6 multi-edit path).
      const dom = normalizeLineBreaks(before);
      const cut1 = randInt(dom.length + 1);
      const cut2 = cut1 + randInt(dom.length - cut1 + 1);
      const cut3 = cut2 + randInt(dom.length - cut2 + 1);
      const cut4 = cut3 + randInt(dom.length - cut3 + 1);
      const changes = [
        { fromA: cut1, toA: cut2, inserted: randomText(4) },
        ...(cut3 > cut2 ? [{ fromA: cut3, toA: cut4, inserted: randomText(4) }] : []),
      ];
      const applied = applyDomChangesToRawWithRange(before, changes);
      assert.notEqual(applied, null);
      after = applied.text;
      validRange = { fromUtf16: applied.fromUtf16, oldToUtf16: applied.oldToUtf16, newToUtf16: applied.newToUtf16 };
      assert.equal(before.slice(0, validRange.fromUtf16), after.slice(0, validRange.fromUtf16));
      assert.equal(before.slice(validRange.oldToUtf16), after.slice(validRange.newToUtf16));
    } else {
      const fromUtf16 = randInt(before.length + 1);
      const oldToUtf16 = fromUtf16 + randInt(before.length - fromUtf16 + 1);
      const inserted = randomText(6);
      after = before.slice(0, fromUtf16) + inserted + before.slice(oldToUtf16);
      validRange = { fromUtf16, oldToUtf16, newToUtf16: fromUtf16 + inserted.length };
    }

    const expectedDiff = refDiffSpliceScalar(before, after);
    const expectedMinimal = refComputeMinimalScalarSpliceUtf16(before, after);

    // Unhinted
    assert.deepEqual(diffSplice(before, after), expectedDiff, `trial=${trial} unhinted diffSplice`);
    assert.deepEqual(computeMinimalScalarSplice(before, after), expectedMinimal, `trial=${trial} unhinted computeMinimal`);

    // Valid range hint
    assert.deepEqual(diffSplice(before, after, validRange), expectedDiff, `trial=${trial} valid hint diffSplice`);
    assert.deepEqual(computeMinimalScalarSplice(before, after, validRange),
      refComputeMinimalScalarSpliceUtf16(before, after, before.length - validRange.oldToUtf16), `trial=${trial} valid hint computeMinimal`);

    // Deliberately malformed / mismatched range hints must fall back to the full scan, unless on repeated characters the
    // shifted one describes the same change.
    const tailOf = r => (r.fromUtf16 >= 0 && r.fromUtf16 <= r.oldToUtf16 && r.oldToUtf16 <= before.length && r.fromUtf16 <= r.newToUtf16
      && before.length - r.oldToUtf16 === after.length - r.newToUtf16 && before.slice(0, r.fromUtf16) === after.slice(0, r.fromUtf16)
      && before.slice(r.oldToUtf16) === after.slice(r.newToUtf16) ? before.length - r.oldToUtf16 : 0);
    const badRanges = [
      { fromUtf16: -1, oldToUtf16: validRange.oldToUtf16, newToUtf16: validRange.newToUtf16 },
      { fromUtf16: validRange.oldToUtf16 + 1, oldToUtf16: validRange.oldToUtf16, newToUtf16: validRange.newToUtf16 },
      { fromUtf16: validRange.fromUtf16, oldToUtf16: before.length + 5, newToUtf16: after.length + 5 },
      { fromUtf16: Math.min(before.length, validRange.fromUtf16 + 1), oldToUtf16: Math.min(before.length, validRange.oldToUtf16 + 1), newToUtf16: Math.min(after.length, validRange.newToUtf16 + 1) },
      { fromUtf16: 0, oldToUtf16: 0, newToUtf16: 0 },
      { fromUtf16: Number.NaN, oldToUtf16: 0, newToUtf16: 0 },
    ];
    for (const bad of badRanges) {
      assert.deepEqual(diffSplice(before, after, bad), expectedDiff, `trial=${trial} bad hint diffSplice`);
      assert.deepEqual(computeMinimalScalarSplice(before, after, bad), refComputeMinimalScalarSpliceUtf16(before, after, tailOf(bad)), `trial=${trial} bad hint computeMinimal`);
    }
  }
});

test('a paragraph pasted before an aligned one that begins alike belongs to neither row', () => {
  const { doc } = loaded({ source: '第一段。\n\n第三段。', target: 'One.\n\nThree.', direction: 'en', alignments: [
    { source: { start: 0, end: 4, text: '第一段。' }, target: { start: 0, end: 4, text: 'One.' } },
    { source: { start: 6, end: 10, text: '第三段。' }, target: { start: 6, end: 12, text: 'Three.' } },
  ] });
  doc.editText('source', '第一段。\n\n第二段。\n\n第三段。', {
    range: { beforeRevision: doc.getSnapshot().sourceRevision, fromUtf16: 6, oldToUtf16: 6, newToUtf16: 12 },
  });
  assert.deepEqual(doc.getSnapshot().draft.alignments.map(row => row.source.text), ['第一段。', '第三段。']);
  doc.dispose();
});

test('controller editText honors valid EditRangeHint, falls back on stale revision or wrong range, and ignores range during IME composition', () => {
  const draft = {
    source: 'Alpha Beta\r\nGamma',
    target: '甲 乙\r\n丙',
    direction: 'en',
    alignments: [
      { source: { start: 0, end: 5, text: 'Alpha' }, target: { start: 0, end: 1, text: '甲' } },
      { source: { start: 6, end: 10, text: 'Beta' }, target: { start: 2, end: 3, text: '乙' } },
      { source: { start: 12, end: 17, text: 'Gamma' }, target: { start: 5, end: 6, text: '丙' } },
    ],
  };
  const { doc } = loaded(draft);
  const rev0 = doc.getSnapshot().sourceRevision;

  // 1) Valid range hint updates alignments identically to unhinted remapForFreeEdit and advances sourceRevision.
  const next1 = 'Alpha! Beta\r\nGamma';
  doc.editText('source', next1, { range: { beforeRevision: rev0, fromUtf16: 5, oldToUtf16: 5, newToUtf16: 6 } });
  const snap1 = doc.getSnapshot();
  assert.equal(snap1.sourceRevision, rev0 + 1);
  assert.deepEqual(
    snap1.draft.alignments,
    remapForFreeEdit(draft.alignments, 'source', draft.source, draft.target, next1, draft.target).alignments,
  );

  // 2) Stale revision (rev0 instead of rev0 + 1) or wrong range coordinates still fall back cleanly to exact remap.
  const next2 = 'Alpha! Beta?\r\nGamma';
  doc.editText('source', next2, { range: { beforeRevision: rev0, fromUtf16: 0, oldToUtf16: 0, newToUtf16: 1 } });
  const snap2 = doc.getSnapshot();
  assert.equal(snap2.sourceRevision, rev0 + 2);
  assert.deepEqual(
    snap2.draft.alignments,
    remapForFreeEdit(snap1.draft.alignments, 'source', next1, draft.target, next2, draft.target).alignments,
  );

  // 3) Matching revision with deliberately wrong range coordinates falls back cleanly.
  const next3 = 'Alpha! Beta?\r\nGamma!';
  doc.editText('source', next3, { range: { beforeRevision: snap2.sourceRevision, fromUtf16: 0, oldToUtf16: 0, newToUtf16: 1 } });
  const snap3 = doc.getSnapshot();
  assert.deepEqual(
    snap3.draft.alignments,
    remapForFreeEdit(snap2.draft.alignments, 'source', next2, draft.target, next3, draft.target).alignments,
  );

  // 4) IME composition must ignore any range hint and compute against open.base.
  const beforeIme = snap3.draft;
  const revBeforeIme = snap3.sourceRevision;
  doc.editText('source', 'Alpha!Xeta?\r\nGamma!', {
    composing: true,
    range: { beforeRevision: revBeforeIme, fromUtf16: 6, oldToUtf16: 8, newToUtf16: 7 },
  });
  doc.editText('source', 'AlpXha! Beta?\r\nGamma!', {
    composing: false,
    range: { beforeRevision: doc.getSnapshot().sourceRevision, fromUtf16: 3, oldToUtf16: 3, newToUtf16: 4 },
  });
  assert.deepEqual(
    doc.getSnapshot().draft.alignments,
    remapForFreeEdit(beforeIme.alignments, 'source', beforeIme.source, beforeIme.target, 'AlpXha! Beta?\r\nGamma!', beforeIme.target).alignments,
  );
  doc.undo();
  assert.deepEqual(doc.getSnapshot().draft, beforeIme);
  doc.dispose();
});
