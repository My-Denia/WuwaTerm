// The same 19 editor transactions and three history traces run through the Qt client.
import { documentOf, planOf } from '../lib/draft-ownership.ts';
import { land, mark } from '../lib/ownership.ts';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import {
  computeMinimalScalarSplice, serializeWorkfile,
} from '../lib/manuscript.js';
import * as L from '../lib/long-review.ts';
import { diffSplice } from '../lib/semantic-run.js';
import { emptySemantic } from '../lib/semantic-state.js';
import { applyDomChangesToRawWithRange, normalizeLineBreaks } from '../lib/editor-coords.ts';
import { MAX_UNDO, TYPING_COALESCE_MS, createWorkbenchController } from '../lib/workbench-controller.ts';

const fixture = JSON.parse(readFileSync(new URL('../contracts/workbench-state/edit-transactions.json', import.meta.url), 'utf8'));

const units = draft => documentOf(draft).query({ op: 'memory' });

function spliceIn(doc, tx) {
  const base = doc.getSnapshot().draft[tx.side];
  const chars = Array.from(base);
  const from = chars.slice(0, tx.start).join('').length, to = chars.slice(0, tx.end).join('').length;
  doc.editText(tx.side, base.slice(0, from) + tx.replacement + base.slice(to), {
    typed: { base, ranges: [{ from, to, insert: tx.replacement }] },
  });
}

function applied(draft, tx) {
  const { doc } = loaded(draft);
  spliceIn(doc, tx);
  const result = doc.getSnapshot().draft;
  doc.dispose();
  return result;
}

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
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null });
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

test('editor transactions keep only proven relationships and undo restores the original snapshot', () => {
  assert.equal(fixture.schema, 'wuwaterm-edit-transaction-cases-v2');
  assert.deepEqual(fixture.undo, { limit: MAX_UNDO, coalesce_ms: TYPING_COALESCE_MS });
  for (const { id, draft, transaction: tx, expect } of fixture.cases) {
    const { doc } = loaded(draft);
    const original = documentOf(draft);
    let after;
    if (tx.kind === 'fill') {
      const { start, end } = tx.pair_source;
      after = land(mark(documentOf(draft), 1), 1, draft.source, start, end, tx.insert);
      assert.ok(after, id);
    } else {
      if (tx.kind === 'direction') doc.setDirection(tx.direction);
      else if (tx.kind === 'splice') spliceIn(doc, tx);
      else doc.editText(tx.side, tx.text);
      const result = doc.getSnapshot().draft;
      assert.equal(result.direction, expect.direction, id);
      after = documentOf(result);
      doc.undo();
      assert.equal(documentOf(doc.getSnapshot().draft), original, id);
      doc.redo();
      assert.equal(documentOf(doc.getSnapshot().draft), after, id);
    }
    assert.equal(after.source, expect.source, id);
    assert.equal(after.target, expect.target, id);
    const live = after.query({ op: 'memory' }).filter(r => r.trusted);
    assert.equal(live.length, expect.trusted, id);
    for (const i of expect.kept) {
      const row = draft.alignments[i];
      const prior = units(draft).find(r => r.source[0] === row.source.start);
      const kept = live.find(r => r.id === prior.id);
      assert.ok(kept, id);
      assert.equal(Array.from(after.source).slice(...kept.source).join(''), row.source.text, id);
      assert.equal(Array.from(after.target).slice(...kept.target).join(''), row.target.text, id);
    }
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
      if ('source' in e) assert.equal(snap.draft.source, e.source, `${label}: source`);
      if ('target' in e) assert.equal(snap.draft.target, e.target, `${label}: target`);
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
  assert.ok(planOf(doc.getSnapshot().draft).unresolved.length);
  // …but the committed text only inserts inside Alpha, so judged against the base every entry stays.
  doc.editText('source', 'AlpXha Beta', { composing: true });
  doc.editText('source', 'AlpXha Beta');
  const [one, two] = units(doc.getSnapshot().draft);
  assert.equal(one.trusted, false);
  assert.deepEqual(one.source, [0, 6]);
  assert.equal(two.trusted, true);
  assert.deepEqual(two.source, [7, 11]);
  assert.deepEqual(two.target, [2, 3]);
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
  for (const [i, it] of L.segmentInputs(draft).items.entries()) {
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
  const out = applied(LONG_DRAFT, { kind: 'splice', side: 'source', start: 1303 + 10, end: 1303 + 10, replacement: '戊' });
  const after = L.reconcileLong(before, LONG_DRAFT, out);
  assert.deepEqual(states(after, out), ['current+finished', 'pending', 'current+finished', 'current+finished']);
});

test('long mode R1/R5: whitespace typed between aligned paragraphs keeps every segment current and finished', () => {
  const before = checkedLong(LONG_DRAFT);
  const out = applied(LONG_DRAFT, { kind: 'splice', side: 'target', start: 1302, end: 1302, replacement: ' ' });
  assert.equal(units(out).filter(r => r.trusted).length, 4);
  const after = L.reconcileLong(before, LONG_DRAFT, out);
  assert.deepEqual(states(after, out), Array(4).fill('current+finished'));
});

test('long mode R4: deleting one paragraph\'s translation keeps its source anchor; only that segment needs work again', () => {
  const before = checkedLong(LONG_DRAFT);
  const t = LONG_ALIGNMENTS[2].target;
  const out = applied(LONG_DRAFT, { kind: 'splice', side: 'target', start: t.start, end: t.end, replacement: '' });
  assert.equal(units(out)[2].target, null);
  const { items } = L.segmentInputs(out);
  assert.deepEqual(items.map(x => x.pair.status), ['ready', 'ready', 'untranslated', 'ready']);
  const after = L.reconcileLong(before, LONG_DRAFT, out);
  assert.deepEqual(states(after, out), ['current+finished', 'current+finished', 'pending', 'current+finished']);
});

// segmentation-v1 (Core contracts/segmentation-v1.json) pairs explicit alignments only when they cover every non-whitespace
// scalar; otherwise the whole manuscript is one needs_manual_split pair. Once an edit invalidates an entry of a covering list,
// the kept list leaves an uncovered gap, so the records pair with gap regions instead (manuscript-v5 SPEC "Gap-tolerant segment
// records"): the two kept alignments keep their segments, results and finished marks, and only the gap needs a manual split.
// Undo restores the records exactly (next test).
test('long mode R3 with covering alignments: the kept list leaves a gap, and only the gap becomes a manual segment', () => {
  const before = checkedLong(LONG_DRAFT);
  const out = applied(LONG_DRAFT, { kind: 'splice', side: 'source', start: 1303 + 1290, end: 2 * 1303 + 10, replacement: '' });
  assert.equal(units(out).filter(r => r.trusted).length, 2);
  const inputs = L.segmentInputs(out);
  assert.equal(inputs.version, 'segmentation-v1-gaps');
  assert.deepEqual(inputs.items.map(x => x.pair.status), ['ready', 'needs_manual_split', 'ready']);
  const after = L.reconcileLong(before, LONG_DRAFT, out);
  assert.deepEqual(states(after, out), ['current+finished', 'pending', 'current+finished']);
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
  assert.equal(units(edited.draft).filter(r => r.trusted).length, 2);
  assert.equal(edited.semantic.long.records.length, 3);
  doc.undo();
  const undone = doc.getSnapshot();
  assert.deepEqual(undone.draft, opened.draft);
  assert.equal(undone.semantic.long, opened.semantic.long);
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
    assert.deepEqual(diffSplice('aa', 'aaa'), { start: 2, oldEnd: 2, newEnd: 3 }, `diffSplice aa pos=${pos}`);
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
    assert.deepEqual(computeMinimalScalarSplice(c.before, c.after), refComputeMinimalScalarSpliceUtf16(c.before, c.after));
    assert.deepEqual(computeMinimalScalarSplice(c.before, c.after, c.hint),
      refComputeMinimalScalarSpliceUtf16(c.before, c.after, c.before.length - c.hint.oldToUtf16));
  }
  assert.deepEqual(diffSplice('\uD800a', '\uD800b'), { start: 1, oldEnd: 2, newEnd: 2 });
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
  assert.deepEqual(planOf(doc.getSnapshot().draft).done.map(({ start, end }) => doc.getSnapshot().draft.source.slice(start, end).trim()), ['第一段。', '第三段。']);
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

  const ids = units(draft).map(r => r.id);
  const next1 = 'Alpha! Beta\r\nGamma';
  doc.editText('source', next1, { range: { beforeRevision: rev0, fromUtf16: 5, oldToUtf16: 5, newToUtf16: 6 } });
  const snap1 = doc.getSnapshot();
  assert.equal(snap1.sourceRevision, rev0 + 1);
  assert.deepEqual(
    units(snap1.draft).map(r => r.id), ids,
  );

  // 2) Stale revision (rev0 instead of rev0 + 1) or wrong range coordinates still fall back cleanly to exact remap.
  const next2 = 'Alpha! Beta?\r\nGamma';
  doc.editText('source', next2, { range: { beforeRevision: rev0, fromUtf16: 0, oldToUtf16: 0, newToUtf16: 1 } });
  const snap2 = doc.getSnapshot();
  assert.equal(snap2.sourceRevision, rev0 + 2);
  assert.deepEqual(
    units(snap2.draft).map(r => r.id), ids,
  );

  // 3) Matching revision with deliberately wrong range coordinates falls back cleanly.
  const next3 = 'Alpha! Beta?\r\nGamma!';
  doc.editText('source', next3, { range: { beforeRevision: snap2.sourceRevision, fromUtf16: 0, oldToUtf16: 0, newToUtf16: 1 } });
  const snap3 = doc.getSnapshot();
  assert.deepEqual(
    units(snap3.draft).map(r => r.id), ids,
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
    units(doc.getSnapshot().draft).map(r => r.id), ids,
  );
  doc.undo();
  assert.deepEqual(doc.getSnapshot().draft, beforeIme);
  doc.dispose();
});

test('a repeated insertion moves the existing review suggestion with its aligned occurrence', () => {
  const draft = {
    source: '甲', target: 'aa', direction: 'en',
    alignments: [{ source: { start: 0, end: 1, text: '甲' }, target: { start: 0, end: 1, text: 'a' } }],
  };
  const { doc } = loaded(draft);
  const semantic = emptySemantic();
  semantic.placed.push({ live: { source_span: null, target_span: draft.alignments[0].target, suggestion_span: null }, stale: false });
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic, importedBody: null });
  doc.editText('target', 'aaa', {
    range: { beforeRevision: doc.getSnapshot().targetRevision, fromUtf16: 0, oldToUtf16: 0, newToUtf16: 1 },
  });
  const state = doc.getSnapshot();
  const span = state.semantic.placed[0].live.target_span;
  assert.deepEqual(span, { start: 1, end: 2, text: 'a' });
  assert.equal(units(state.draft)[0].id, units(draft)[0].id);
  doc.dispose();
});

test('a single disjoint edit keeps the middle review finished and its suggestion actionable, also after redo', () => {
  for (const [side, picker] of [['source', false], ['target', false], ['target', true]]) {
    const draft = { ...LONG_DRAFT };
    const { doc } = loaded(draft);
    const semantic = emptySemantic();
    semantic.long = checkedLong(draft);
    const { source, target } = draft.alignments[1];
    semantic.placed.push({ live: { source_span: source, target_span: target, suggestion_span: target }, stale: false });
    doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic, importedBody: null });
    const base = draft[side];
    const ranges = picker
      ? [{ from: 10, to: 11, insert: '🌙夜' }, { from: 4000, to: 4001, insert: '🌙夜' }]
      : [{ from: 0, to: 1, insert: '🌙夜' }, { from: base.length - 1, to: base.length, insert: '' }];
    const next = ranges.reduceRight((s, { from, to, insert }) => s.slice(0, from) + insert + s.slice(to), base);
    if (picker) {
      const picked = doc.applyTargetSpansReplacement([
        { start: 4000, end: 4001, text: 'd' }, { start: 10, end: 11, text: 'a' },
      ], '🌙夜');
      assert.deepEqual(picked, { appliedCount: 2, firstSpan: { start: 10, end: 12, text: '🌙夜' } });
    } else {
      doc.setWorkspaceMode('manuscript');
      doc.editText(side, next, {
        typed: { base, ranges }, coalesce: false,
        range: { beforeRevision: doc.getSnapshot()[side + 'Revision'], fromUtf16: 0, oldToUtf16: base.length, newToUtf16: next.length },
      });
    }
    assert.equal(doc.getSnapshot().draft[side], next);
    const check = () => {
      const { semantic: { long, placed }, draft: edited } = doc.getSnapshot();
      assert.equal(edited.direction, draft.direction);
      assert.deepEqual(states(long, edited), ['pending', 'current+finished', 'current+finished', 'pending']);
      assert.deepEqual(L.termPlan(long, { draft: edited, basis: BASIS }).order, [0, 3]);
      assert.equal(placed[0].stale, false);
      assert.equal(placed[0].live.source_span.start, source.start + Number(side === 'source'));
      assert.equal(placed[0].live.suggestion_span.start, target.start + Number(side === 'target'));
    };
    check();
    doc.undo();
    assert.deepEqual(doc.getSnapshot().semantic.long.progress.completed, [0, 1, 2, 3]);
    doc.redo();
    check();
    doc.dispose();
  }
});
