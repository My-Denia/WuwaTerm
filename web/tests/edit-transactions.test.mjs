// The same 19 editor transactions and three history traces run through the Qt client.
import { materializeDraft, summary, projection, planOf, project } from '../lib/draft-ownership.ts';
import { seed, text } from './helpers/ownership-cases.mjs';
import { land } from '../lib/ownership.ts';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { serializeWorkfile } from '../lib/manuscript.js';
import * as L from '../lib/long-review.ts';
import { diffSplice } from '../lib/semantic-run.js';
import { emptySemantic } from '../lib/semantic-state.js';
import { MAX_UNDO, TYPING_COALESCE_MS, createWorkbenchController } from '../lib/workbench-controller.ts';

const fixture = JSON.parse(readFileSync(new URL('../contracts/workbench-state/edit-transactions.json', import.meta.url), 'utf8'));

const units = draft => projection(draft).query({ op: 'memory' });

function spliceIn(doc, tx) {
  const base = doc.getSnapshot().draft[tx.side];
  const chars = Array.from(base);
  const from = chars.slice(0, tx.start).join('').length, to = chars.slice(0, tx.end).join('').length;
  doc.editText(tx.side, base.slice(0, from) + tx.replacement + base.slice(to), {
    typed: { base, ranges: [{ from, to, insert: tx.replacement }] },
  });
}

function applied(draft, tx) {
  const { doc } = loaded({ ...draft });
  spliceIn(doc, tx);
  const result = materializeDraft(doc.getSnapshot().draft);
  project(result, doc.session.fork());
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
    const original = doc.session.saveStateJson(true);
    const priorUnits = units(draft);
    if (tx.kind === 'fill') {
      const { start, end } = tx.pair_source;
      doc.session.mark();
      assert.ok(land(doc.session, draft.target, draft.source, start, end, tx.insert), id);
    } else {
      if (tx.kind === 'direction') doc.setDirection(tx.direction);
      else if (tx.kind === 'splice') spliceIn(doc, tx);
      else doc.editText(tx.side, tx.text);
      const result = doc.getSnapshot().draft;
      assert.equal(result.direction, expect.direction, id);
      const saved = doc.session.saveStateJson(true);
      doc.undo();
      assert.equal(doc.session.saveStateJson(true), original, id);
      doc.redo();
      assert.equal(doc.session.saveStateJson(true), saved, id);
    }
    const after = { source: text(doc.session, 'source'), target: text(doc.session, 'target') };
    assert.equal(after.source, expect.source, id);
    assert.equal(after.target, expect.target, id);
    const live = doc.session.request({ op: 'memory' }).filter(r => r.trusted);
    assert.equal(live.length, expect.trusted, id);
    for (const i of expect.kept) {
      const row = draft.alignments[i];
      const prior = priorUnits.find(r => r.source[0] === row.source.start);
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

test('repeated checkpoint restores keep earlier edits undoable beyond the native handle limit', t => {
  const doc = createWorkbenchController();
  t.after(() => doc.dispose());
  doc.editText('source', '稿');
  for (let i = 0; i < 18; i++) {
    doc.replaceWithText('Other');
    assert.equal(doc.restoreDocumentCheckpoint(), true);
    assert.equal(doc.getSnapshot().draft.source, '稿' + '。'.repeat(i));
    doc.editText('source', '稿' + '。'.repeat(i + 1));
  }
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '稿' + '。'.repeat(17));
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Other');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '稿' + '。'.repeat(17));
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
  assert.deepEqual(materializeDraft(doc.getSnapshot().draft), draft);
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
  const after = L.applyReviewEdit(before, LONG_DRAFT, out);
  assert.deepEqual(states(after, out), ['current+finished', 'pending', 'current+finished', 'current+finished']);
});

test('long mode R1/R5: whitespace typed between aligned paragraphs keeps every segment current and finished', () => {
  const before = checkedLong(LONG_DRAFT);
  const out = applied(LONG_DRAFT, { kind: 'splice', side: 'target', start: 1302, end: 1302, replacement: ' ' });
  assert.equal(units(out).filter(r => r.trusted).length, 4);
  const after = L.applyReviewEdit(before, LONG_DRAFT, out);
  assert.deepEqual(states(after, out), Array(4).fill('current+finished'));
});

test('long mode R4: deleting one paragraph\'s translation keeps its source anchor; only that segment needs work again', () => {
  const before = checkedLong(LONG_DRAFT);
  const t = LONG_ALIGNMENTS[2].target;
  const out = applied(LONG_DRAFT, { kind: 'splice', side: 'target', start: t.start, end: t.end, replacement: '' });
  assert.equal(units(out)[2].target, null);
  const { items } = L.segmentInputs(out);
  assert.deepEqual(items.map(x => x.pair.status), ['ready', 'ready', 'untranslated', 'ready']);
  const after = L.applyReviewEdit(before, LONG_DRAFT, out);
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
  const after = L.applyReviewEdit(before, LONG_DRAFT, out);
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
  assert.deepEqual(materializeDraft(undone.draft), opened.draft);
  assert.equal(undone.semantic.long, opened.semantic.long);
  doc.dispose();
});

// Text-only fallback when an editor cannot supply the actual changes.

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

test('exact repeated edits share an undo step only when adjacent in the editor', () => {
  const { doc } = loaded({ source: '月月月月', target: '', direction: 'en', alignments: null });
  const insert = start => spliceIn(doc, { side: 'source', start, end: start, replacement: '月' });
  insert(0);
  insert(1);
  insert(5);
  assert.equal(doc.getSnapshot().draft.source, '月'.repeat(7));
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '月'.repeat(6));
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '月'.repeat(4));
  doc.redo();
  assert.equal(doc.getSnapshot().draft.source, '月'.repeat(6));
  doc.dispose();
});

test('snapshot fallback matches scalar boundaries across lone surrogates, emoji, repeats and line breaks', () => {
  for (const [a, b] of [
    ['\uD800a', '\uD800b'], ['a\uDC00', 'b\uDC00'], ['😀', '😁'], ['😀', '\uD83Dx'],
    ['x\uDC00', 'x\uD83D\uDC00'], ['\uD83D\uDC00', '\uD83D\uD83D\uDC00'],
  ]) assert.deepEqual(diffSplice(a, b), refDiffSpliceScalar(a, b));
  // Deterministic Mulberry32 PRNG with documented seed 20261201.
  let seed = 20261201 >>> 0;
  const nextRand = () => {
    seed = (seed + 0x6D2B79F5) >>> 0;
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  const randInt = max => Math.floor(nextRand() * max);
  const alphabet = ['a', 'a', 'b', '今', '汐', '😀', '😁', '\n', '\uD800', '\uD83D', '\uDC00', '\uDE00', ' '];
  const randomText = (maxTokens = 14) => {
    const len = randInt(maxTokens + 1);
    let out = '';
    for (let i = 0; i < len; i += 1) out += alphabet[randInt(alphabet.length)];
    return out;
  };

  for (let trial = 0; trial < 2000; trial += 1) {
    const before = trial < 40 ? '' : randomText(14);
    let after;
    if (trial % 4 === 0 && before.length > 0) {
      const cut1 = randInt(before.length + 1);
      const cut2 = cut1 + randInt(before.length - cut1 + 1);
      const cut3 = cut2 + randInt(before.length - cut2 + 1);
      const cut4 = cut3 + randInt(before.length - cut3 + 1);
      after = cut3 > cut2
        ? before.slice(0, cut1) + randomText(4) + before.slice(cut2, cut3) + randomText(4) + before.slice(cut4)
        : before.slice(0, cut1) + randomText(4) + before.slice(cut2);
    } else {
      const fromUtf16 = randInt(before.length + 1);
      const oldToUtf16 = fromUtf16 + randInt(before.length - fromUtf16 + 1);
      const inserted = randomText(6);
      after = before.slice(0, fromUtf16) + inserted + before.slice(oldToUtf16);
    }
    assert.deepEqual(diffSplice(before, after), refDiffSpliceScalar(before, after), `trial=${trial}`);
  }
});

test('a paragraph pasted before an aligned one that begins alike belongs to neither row', () => {
  const { doc } = loaded({ source: '第一段。\n\n第三段。', target: 'One.\n\nThree.', direction: 'en', alignments: [
    { source: { start: 0, end: 4, text: '第一段。' }, target: { start: 0, end: 4, text: 'One.' } },
    { source: { start: 6, end: 10, text: '第三段。' }, target: { start: 6, end: 12, text: 'Three.' } },
  ] });
  doc.editText('source', '第一段。\n\n第二段。\n\n第三段。', {
    typed: { base: doc.getSnapshot().draft.source, ranges: [{ from: 6, to: 6, insert: '第二段。\n\n' }], pasted: true },
  });
  assert.deepEqual(planOf(doc.getSnapshot().draft).done.map(({ start, end }) => doc.getSnapshot().draft.source.slice(start, end).trim()), ['第一段。', '第三段。']);
  doc.dispose();
});

test('editor ranges must describe the live base and the resulting text, including the whole IME transaction', () => {
  const draft = {
    source: 'Alpha Beta\nGamma',
    target: '甲 乙\n丙',
    direction: 'en',
    alignments: [
      { source: { start: 0, end: 5, text: 'Alpha' }, target: { start: 0, end: 1, text: '甲' } },
      { source: { start: 6, end: 10, text: 'Beta' }, target: { start: 2, end: 3, text: '乙' } },
      { source: { start: 11, end: 16, text: 'Gamma' }, target: { start: 4, end: 5, text: '丙' } },
    ],
  };
  const { doc } = loaded(draft);
  const rev0 = doc.getSnapshot().sourceRevision;

  const ids = units(draft).map(r => r.id);
  const next1 = 'Alpha! Beta\nGamma';
  doc.editText('source', next1, { typed: { base: draft.source, ranges: [{ from: 5, to: 5, insert: '!' }] } });
  const snap1 = doc.getSnapshot();
  assert.equal(snap1.sourceRevision, rev0 + 1);
  assert.deepEqual(
    units(snap1.draft).map(r => r.id), ids,
  );

  // The reported edit started on a different base.
  const next2 = 'Alpha! Beta?\nGamma';
  doc.editText('source', next2, { typed: { base: draft.source, ranges: [{ from: 0, to: 0, insert: '?' }] } });
  const snap2 = doc.getSnapshot();
  assert.equal(snap2.sourceRevision, rev0 + 2);
  assert.deepEqual(
    units(snap2.draft).map(r => r.id), ids,
  );

  // Matching base, incorrect location.
  const next3 = 'Alpha! Beta?\nGamma!';
  doc.editText('source', next3, { typed: { base: next2, ranges: [{ from: 0, to: 0, insert: '!' }] } });
  const snap3 = doc.getSnapshot();
  assert.deepEqual(
    units(snap3.draft).map(r => r.id), ids,
  );

  // Only the composed changes against the original are authoritative.
  const beforeIme = materializeDraft(snap3.draft);
  doc.editText('source', 'Alpha!Xeta?\nGamma!', {
    composing: true,
    typed: { base: next3, ranges: [{ from: 6, to: 8, insert: 'X' }] },
  });
  doc.editText('source', 'AlpXha! Beta?\nGamma!', {
    composing: false,
    typed: { base: next3, ranges: [{ from: 3, to: 3, insert: 'X' }] },
  });
  assert.deepEqual(
    units(doc.getSnapshot().draft).map(r => r.id), ids,
  );
  doc.undo();
  assert.deepEqual(materializeDraft(doc.getSnapshot().draft), beforeIme);
  doc.dispose();
});

test('a repeated insertion moves the existing review suggestion with its aligned occurrence', () => {
  const draft = {
    source: '甲', target: 'aa', direction: 'en',
    alignments: [{ source: { start: 0, end: 1, text: '甲' }, target: { start: 0, end: 1, text: 'a' } }],
  };
  const doc = createWorkbenchController();
  const semantic = emptySemantic();
  semantic.placed.push({ live: { source_span: null, target_span: draft.alignments[0].target, suggestion_span: null }, stale: false });
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic, importedBody: null });
  const priorId = units(draft)[0].id;
  doc.editText('target', 'aaa', {
    typed: { base: draft.target, ranges: [{ from: 0, to: 0, insert: 'a' }] },
  });
  const state = doc.getSnapshot();
  const span = state.semantic.placed[0].live.target_span;
  assert.deepEqual(span, { start: 1, end: 2, text: 'a' });
  assert.equal(units(state.draft)[0].id, priorId);
  doc.dispose();
});

test('a single disjoint edit keeps the middle review finished and its suggestion actionable, also after redo', () => {
  for (const [side, picker] of [['source', false], ['target', false], ['target', true]]) {
    const draft = { ...LONG_DRAFT };
    const doc = createWorkbenchController();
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

test('52 typed characters use one native step and pending imports release their own session', async t => {
  const { doc } = loaded({ source: 'A😀', target: '甲', direction: 'en', alignments: null });
  const current = () => projection(doc.getSnapshot().draft);
  const handle = doc.session;
  const start = handle.saveStateJson(true);
  const request = t.mock.method(handle, 'request');
  const edit = t.mock.method(handle, 'editUtf16');
  for (let i = 0; i < MAX_UNDO + 2; i++) {
    const from = 3 + i; // A and the two UTF-16 units of 😀
    doc.editText('source', { ranges: [{ from, to: from, insert: '字' }] });
  }
  assert.deepEqual(edit.mock.calls.map(call => call.arguments.slice(0, 4)),
    Array.from({ length: MAX_UNDO + 2 }, (_, i) => ['source', i + 3, i + 3, '字']));
  assert.equal(request.mock.callCount(), 0, 'typing bypasses the JSON command dispatcher');
  const end = doc.session.saveStateJson(true);
  assert.equal(current().step, 1);
  assert.equal(current().stats.source_chars, MAX_UNDO + 4);
  doc.undo();
  assert.equal(doc.session, handle);
  assert.equal(doc.session.saveStateJson(true), start);
  assert.equal(doc.redo(), true);
  assert.equal(doc.session.saveStateJson(true), end);
  assert.equal(doc.session, handle);
  const bytes = new TextEncoder().encode(serializeWorkfile({
    source: 'Other', target: '另一段', direction: 'en', alignments: null, choices: [], history: [],
  }));
  const pending = await doc.importFile({ name: 'pending.json', size: bytes.length, arrayBuffer: async () => bytes.buffer });
  assert.equal(pending.status, 'needs_confirm_workfile');
  assert.equal(summary(pending.pendingWorkfile.draft), undefined);
  assert.equal(doc.session, handle);
  assert.equal(handle.saveStateJson(true), end);
  load(doc, { source: 'Other', target: '', direction: null, alignments: null });
  doc.undo();
  assert.equal(doc.session, handle);
  assert.equal(doc.session.saveStateJson(true), end);
  doc.dispose();
  assert.throws(() => handle.unitStats(), /freed/);
});

test('switching files keeps a full journal without replaying it and restores the exact protected revision', async t => {
  const file = readFileSync(new URL('../contracts/manuscript-v6/valid-v6-protected.json', import.meta.url));
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await doc.importFile({
    name: 'protected.json', size: file.length, arrayBuffer: async () => Uint8Array.from(file).buffer,
  })).status, 'imported');
  const base = doc.getSnapshot().draft.source;
  const first = doc.session;
  for (let i = 1; i <= MAX_UNDO; i++) doc.editText('source', base + '!'.repeat(i), { coalesce: false });
  const saved = doc.save().content;
  assert.ok(JSON.parse(saved).paragraph_protection.length);
  const save = t.mock.method(first, 'saveStateJson');
  const undo = t.mock.method(first, 'undoTo');
  load(doc, { source: 'Other', target: '', direction: null, alignments: null });
  assert.equal(doc.getSnapshot().history.length, MAX_UNDO);
  assert.equal(save.mock.callCount(), 0);
  assert.equal(undo.mock.callCount(), 0);
  const other = doc.session;
  doc.undo();
  assert.equal(doc.session, first);
  assert.equal(doc.save().content, saved);
  assert.throws(() => other.unitStats(), /freed/);
  for (let i = MAX_UNDO - 1; i > 0; i--) {
    doc.undo();
    assert.equal(text(doc.session, 'source'), base + '!'.repeat(i));
  }
  for (let i = 1; i < MAX_UNDO; i++) assert.equal(doc.redo(), true);
  assert.equal(doc.save().content, saved);
  assert.equal(doc.redo(), true);
  assert.equal(doc.getSnapshot().draft.source, 'Other');
  doc.dispose();
  assert.throws(() => first.unitStats(), /freed/);
});

test('multiple replacements restore their own edits and discarding redo releases their sessions', () => {
  const { doc } = loaded({ source: 'A', target: '', direction: null, alignments: null });
  const edit = (base, count) => {
    for (let i = 1; i <= count; i++) doc.editText('source', base + '!'.repeat(i), { coalesce: false });
    return doc.session;
  };
  const a = edit('A', 2);
  const saved = doc.save().content;
  load(doc, { source: 'B', target: '', direction: null, alignments: null });
  const b = edit('B', 3);
  load(doc, { source: 'C', target: '', direction: null, alignments: null });
  doc.undo();
  assert.equal(doc.session, b);
  for (let i = 0; i < 4; i++) doc.undo();
  assert.equal(doc.save().content, saved);
  assert.equal(doc.session, a);
  doc.editText('source', 'A?');
  assert.equal(doc.redo(), false);
  assert.throws(() => b.unitStats(), /freed/);
  doc.dispose();
});

test('typing at the end of a packed unit invalidates its window without reading the other pages', t => {
  const units = Array.from({ length: 3200 }, (_, i) => ({
    start: 3 * i, end: 3 * i + 2, left: 3 * i, right: 3 * i + 2, drafted: true,
  }));
  const draft = { source: units.map(() => '甲乙').join('\n'), target: units.map(() => 'AB').join('\n'), direction: 'en', alignments: null };
  project(draft, seed(draft.source, draft.target, units));
  const long = checkedLong(draft);
  const doc = createWorkbenchController();
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: { ...emptySemantic(), long }, importedBody: null });
  const session = projection(draft).session;
  const request = t.mock.method(session, 'request');
  const cold = long.records[32];
  const choices = cold.choices;
  let reads = 0;
  Object.defineProperty(cold, 'choices', { get() { reads++; return choices; } });
  spliceIn(doc, { side: 'target', start: 302, end: 302, replacement: 'x' });
  const after = doc.getSnapshot();
  assert.deepEqual(projection(after.draft).review.changed_windows, [1]);
  assert.equal(after.semantic.long.records[1].status, 'pending');
  assert.equal(after.semantic.long.records[32], cold);
  assert.equal(reads, 0);
  for (const { arguments: [action] } of request.mock.calls) {
    assert.ok(!['undo', 'undo_to', 'redo', 'review_map', 'review_positions'].includes(action.op));
    if (action.op === 'review_slice') assert.ok(action.to <= 32);
    if (action.op === 'review_keys') assert.ok(action.ranges?.length <= 32);
  }
  doc.dispose();
});

test('IME candidate changes keep a third-window choice when the last two windows merge', t => {
  const draft = {
    source: LONG_S.slice(0, 3).join('\n\n'), target: LONG_T.slice(0, 3).join('\n\n'),
    direction: 'en', alignments: LONG_ALIGNMENTS.slice(0, 3),
  };
  const long = checkedLong(draft);
  const choice = { source_span: { start: 20, end: 21, text: '丙' }, choice: 'not_a_term', candidate: null, offered: [], confirmed: true };
  long.records[2].choices = [choice];
  const doc = createWorkbenchController();
  t.after(() => doc.dispose());
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: { ...emptySemantic(), long }, importedBody: null });
  const left = LONG_S[1].slice(0, -11);
  const merged = candidate => LONG_S[0] + '\n\n' + left + candidate + LONG_S[2].slice(10);
  doc.editText('source', merged('pin'), { composing: true });
  doc.editText('source', merged('拼'), { composing: false });
  const updated = doc.getSnapshot().semantic.long;
  const start = left.length + 1 + 10;
  assert.deepEqual(states(updated, doc.getSnapshot().draft), ['current+finished', 'pending']);
  assert.deepEqual(updated.records.map(r => r.choices), [[], [{
    ...choice, source_span: { start, end: start + 1, text: '丙' }, confirmed: false,
  }]]);
  assert.deepEqual(updated.history, []);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().semantic.long.records[2].choices, [choice]);
  assert.equal(doc.getSnapshot().draft.source, draft.source);
});

test('cold choice windows project from the original coordinates', () => {
  const draft = { ...LONG_DRAFT };
  const long = checkedLong({ ...draft });
  const choice = { source_span: { start: 10, end: 11, text: '乙' }, choice: 'not_a_term', candidate: null, offered: [], confirmed: true };
  long.records[1].choices = [choice];
  const doc = createWorkbenchController();
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: { ...emptySemantic(), long }, importedBody: null });
  const base = draft.source;
  const ranges = [{ from: 1, to: 1, insert: '字' }, { from: 1305, to: 1305, insert: '文' }];
  const text = ranges.reduceRight((s, r) => s.slice(0, r.from) + r.insert + s.slice(r.to), base);
  doc.editText('source', text, { typed: { base, ranges } });
  const updated = doc.getSnapshot().semantic.long;
  assert.deepEqual(updated.history, []);
  assert.deepEqual(updated.records[1].choices.map(c => c.source_span), [{ start: 11, end: 12, text: '乙' }]);
  doc.dispose();
});

test('re-pairing an imported semantic result checks its original uncached window', () => {
  const draft = { source: '甲。\n乙。', target: 'A.\nB.', direction: 'en', alignments: null };
  const semantic = emptySemantic();
  semantic.results.push({
    id: 'first', direction: 'en', sentSource: draft.source, sentTarget: draft.target,
    region: { source: { start: 0, end: 5 }, target: { start: 0, end: 5 } },
  });
  semantic.placed.push({ resultId: 'first', stale: false });
  const doc = createWorkbenchController();
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic, importedBody: null });
  assert.equal(doc.recordAlignment({ start: 0, end: 2, text: '甲。' }, { start: 3, end: 5, text: 'B.' }), true);
  assert.equal(doc.getSnapshot().semantic.results[0].invalid, true);
  assert.equal(doc.getSnapshot().semantic.placed[0].stale, true);
  doc.dispose();
});
