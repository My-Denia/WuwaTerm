// Differential tests for the splice-aware incremental edit hot path (lib/ only):
// every edit below is run through both the incremental path and a full recompute
// (a fresh draft object whose pairing was forced in full, after evicting the
// module's last-draft memory with unrelated drafts), and segmentInputs,
// reconcileLong, semanticSegmentViews, structureViews and layerTwoRows must
// agree deeply. Object-reference reuse is asserted on the untouched segments.
import assert from 'node:assert/strict';
import test from 'node:test';
import * as L from '../lib/long-review.ts';
import { diffSplice, segmentKey } from '../lib/semantic-run.js';
import { emptySemantic, mapSemanticEdit, semanticSegmentViews } from '../lib/semantic-state.js';
import { emptyStructure, layerTwoRows, structureViews } from '../lib/structure-layer.ts';

const scalars = text => Array.from(text);
const sliceScalars = (text, start, end) => scalars(text).slice(start, end).join('');
const scalarIndexOf = (text, needle, fromScalar = 0) => {
  const chars = scalars(text);
  const parts = scalars(needle);
  for (let i = fromScalar; i + parts.length <= chars.length; i++) {
    let found = true;
    for (let j = 0; j < parts.length; j++) {
      if (chars[i + j] !== parts[j]) { found = false; break; }
    }
    if (found) return i;
  }
  return -1;
};
const utf16Of = (text, scalar) => scalars(text).slice(0, scalar).join('').length;
const applySplice = (text, start, oldEnd, insert) => sliceScalars(text, 0, start) + insert + sliceScalars(text, oldEnd, scalars(text).length);

const BASIS = {
  rule_version: 'review-v2',
  dictionary: { schema_version: 'schema', source_commit: 'commit', term_count: 3, revision: 'a'.repeat(64) },
  matcher_revision: 'b'.repeat(64),
};

// Eight paragraph pairs, sizes chosen so the finishPairs merge groups are
// [p0+p1], [p2+p3], [p4+p5 at exactly 1800 scalars], [p6+p7]; emoji throughout.
const para = (marker, len) => {
  const head = `${marker}`;
  const filler = scalars('a字😀b').join('').repeat(Math.ceil(len)) ;
  return head + scalars(filler).slice(0, len - scalars(head).length).join('');
};
const SRC_LENS = [400, 400, 1100, 400, 899, 899, 500, 1200];
const TGT_LENS = [420, 380, 1000, 450, 850, 948, 550, 1150];
const BASE = {
  source: SRC_LENS.map((len, i) => para(`P${i}-`, len)).join('\n\n'),
  target: TGT_LENS.map((len, i) => para(`T${i}-`, len)).join('\n\n'),
  direction: 'en',
  alignments: null,
};
const COMPACT = {
  truncated: false, evaluated: 1, not_evaluated: 0,
  findings: [{ verdict: 'needs_review', source: [0, 1], target: null, candidates: [], candidates_truncated: false }],
};

const dummy = n => ({
  source: `dummy-${n} ${'x'.repeat(3000)}`,
  target: `dummy-t-${n} ${'y'.repeat(3000)}`,
  direction: 'en',
  alignments: null,
});
/** A fresh draft object paired in full: unrelated drafts evict the incremental memory first. */
function primeFull(template) {
  const fresh = { ...template };
  for (let n = 0; n < 3; n++) L.segmentInputs(dummy(n));
  L.segmentInputs(fresh);
  return fresh;
}
const fullInputsOf = template => L.segmentInputs(primeFull(template));

/** A long state whose records line up with the draft's pairing (odd records done with a choice, progress set). */
function makeLong(draft) {
  const { items } = L.segmentInputs(draft);
  const records = items.map((item, j) => {
    const done = j % 2 === 1;
    const spanText = sliceScalars(item.sourceCore, 0, 2);
    return {
      index: j,
      segmentation_version: 'segmentation-v1',
      ...item.range,
      source_hash: item.sourceHash,
      target_hash: item.targetHash,
      status: done ? 'done' : 'pending',
      direction: done ? draft.direction : null,
      alignment_input: done ? item.alignmentInput : null,
      basis: done ? BASIS : null,
      result: done ? COMPACT : null,
      choices: [{ source_span: { start: 0, end: 2, text: spanText }, choice: 'not_a_term', candidate: null, offered: [], confirmed: true }],
      report: null,
      sent: done ? JSON.stringify([{ mention_id: `0:2:${spanText}`, choice: 'not_a_term' }]) : null,
      prior: null,
      features: [],
    };
  });
  return {
    records,
    history: [],
    progress: { current: items.length > 1 ? 1 : 0, completed: records.flatMap((r, j) => (r.result ? [j] : [])) },
  };
}

function makeSemantic(template, draft, long) {
  const { items } = L.segmentInputs(draft);
  const results = [];
  const placed = [];
  for (const index of [1, items.length - 1]) {
    const item = items[index];
    if (!item) continue;
    const id = `res-${index}`;
    results.push({
      id,
      segmentKey: segmentKey(draft.direction, item.sourceCore, item.targetCore),
      index,
      sentSource: item.sourceCore,
      sentTarget: item.targetCore,
      report: {},
      imported: false,
      doc: { source: draft.source, target: draft.target, sourceRevision: 's', targetRevision: 't' },
      region: {
        source: { start: item.range.source_start, end: item.range.source_end },
        target: { start: item.range.target_start, end: item.range.target_end },
      },
    });
  }
  const spanIn = (text, start, len) => ({ start, end: start + len, text: sliceScalars(text, start, start + len) });
  const first = items[1];
  const last = items[items.length - 1];
  if (first && last) {
    placed.push({
      id: 'pl-source', resultId: `res-${items.length - 1}`, occurrence: 'occ-source', stale: false,
      issue: { category: 'omission', confidence: 'high', fingerprint: 'f1' },
      live: { source_span: spanIn(template.source, last.range.source_start + 1, 2), target_span: null, suggestion_span: null },
    });
    placed.push({
      id: 'pl-target', resultId: 'res-1', occurrence: 'occ-target', stale: false,
      issue: { category: 'quantity_change', confidence: 'low', fingerprint: 'f2' },
      live: {
        source_span: null,
        target_span: spanIn(template.target, first.range.target_start + 3, 2),
        suggestion_span: null,
      },
    });
    placed.push({
      id: 'pl-region', resultId: 'res-1', occurrence: 'occ-region', stale: false,
      issue: { category: 'omission', confidence: 'medium', fingerprint: 'f3' },
      live: { source_span: null, target_span: null, suggestion_span: null },
    });
  }
  const structKeyItem = items[items.length - 1];
  const structure = emptyStructure();
  if (structKeyItem) {
    structure.results[`${structKeyItem.sourceHash}:${structKeyItem.targetHash}`] = {
      findings: [{
        rule_id: 'empty_target', source_span: null,
        target_span: { start: 0, end: 2, text: sliceScalars(structKeyItem.targetCore, 0, 2) },
      }],
      omitted: 0,
      layout: { source_paragraphs: 8, target_paragraphs: 8, source_lines: 8, target_lines: 8 },
    };
  }
  return { semantic: { ...emptySemantic(), long, results, placed }, structure };
}

test('edit steps: incremental and full paths stay deeply equal across segmentInputs, reconcileLong, views and layer rows', () => {
  let incDraft = { ...BASE };
  let fullDraft = primeFull(BASE);
  let incLong = makeLong(incDraft);
  let fullLong = makeLong(fullDraft);
  assert.deepEqual(L.segmentInputs(incDraft), L.segmentInputs(fullDraft));
  let { semantic: semInc, structure } = makeSemantic(BASE, incDraft, incLong);
  let { semantic: semFull } = makeSemantic(BASE, fullDraft, fullLong);
  let current = BASE;

  const checkViewsAndRows = () => {
    const viewsInc = semanticSegmentViews(incDraft, semInc, BASIS);
    const viewsFull = semanticSegmentViews(fullDraft, semFull, BASIS);
    assert.deepEqual(viewsInc, viewsFull);
    const structInc = structureViews(incDraft, structure);
    const structFull = structureViews(fullDraft, structure);
    assert.deepEqual(structInc, structFull);
    assert.deepEqual(
      layerTwoRows(semInc, viewsInc.items, structInc),
      layerTwoRows(semFull, viewsFull.items, structFull),
    );
  };
  checkViewsAndRows();

  const step = afterTemplate => {
    const changed = ['source', 'target'].filter(side => current[side] !== afterTemplate[side]);
    const splicesOf = (from, to) => changed.length === 1
      ? { source: changed[0] === 'source' ? diffSplice(from.source, to.source) : null, target: changed[0] === 'target' ? diffSplice(from.target, to.target) : null }
      : { source: null, target: null };
    const afterInc = { ...afterTemplate };
    semInc = mapSemanticEdit(semInc, incDraft, afterInc, splicesOf(incDraft, afterInc));
    const afterFull = primeFull(afterTemplate);
    semFull = mapSemanticEdit(semFull, fullDraft, afterFull, splicesOf(fullDraft, afterFull));
    incDraft = afterInc;
    fullDraft = afterFull;
    assert.deepEqual(L.segmentInputs(incDraft), L.segmentInputs(fullDraft));
    assert.deepEqual(semInc, semFull);
    checkViewsAndRows();
    current = afterTemplate;
  };
  const editAt = (side, marker, offset, oldLen, insert) => {
    const pos = scalarIndexOf(current[side], marker) + offset;
    assert.ok(pos >= 0 && pos + oldLen <= scalars(current[side]).length, `${side} ${marker}`);
    return { ...current, [side]: applySplice(current[side], pos, pos + oldLen, insert) };
  };

  step(editAt('source', 'P2-', 100, 0, 'X')); // insert mid-paragraph
  step(editAt('target', 'T3-', 50, 1, '')); // delete one scalar
  step(editAt('source', 'P1-', 200, 0, '😀')); // insert a surrogate pair
  const emojiAt = scalarIndexOf(current.source, '😀', scalarIndexOf(current.source, 'P1-'));
  step({ ...current, source: applySplice(current.source, emojiAt, emojiAt + 1, '') }); // delete the pair
  step(editAt('source', 'P4-', 0, 0, 'Z')); // insert at a paragraph core start
  const p5End = scalarIndexOf(current.target, '\n\n', scalarIndexOf(current.target, 'T5-'));
  step({ ...current, target: applySplice(current.target, p5End, p5End, '!') }); // insert at a paragraph core end
  step(editAt('source', 'P6-', 0, 1, '')); // delete the first scalar of a paragraph
  const p7End = scalarIndexOf(current.target, '\n\n', scalarIndexOf(current.target, 'T7-'));
  const docEnd = scalars(current.target).length;
  step({ ...current, target: applySplice(current.target, (p7End < 0 ? docEnd : p7End) - 1, p7End < 0 ? docEnd : p7End, '') }); // delete last scalar
  step(editAt('source', 'P2-', 300, 0, '\n\n')); // paragraph split (fallback)
  const sep = scalarIndexOf(current.source, '\n\n', scalarIndexOf(current.source, 'P0-'));
  step({ ...current, source: applySplice(current.source, sep, sep + 2, ' ')}); // paragraph join (fallback)
  step({ ...current, direction: 'zh' }); // direction switch
  step({ ...current, direction: 'en' }); // and back
  step({ ...current, alignments: [] }); // alignments kind change
  step({
    ...current,
    alignments: [{
      source: { start: 0, end: 2, text: sliceScalars(current.source, 0, 2) },
      target: { start: 0, end: 2, text: sliceScalars(current.target, 0, 2) },
    }],
  }); // explicit alignments with gaps
  step({ ...current, alignments: null });
  step(editAt('source', 'P3-', SRC_LENS[3] - 3, 0, 'a'.repeat(400))); // grow past the 1800 merge boundary, regrouping neighbours
  const grownAt = scalarIndexOf(current.source, 'a'.repeat(400), scalarIndexOf(current.source, 'P3-'));
  step({ ...current, source: applySplice(current.source, grownAt, grownAt + 400, '') }); // shrink back

  // Seeded single-scalar edits (plus occasional newline insertions) over the same manuscript.
  let seed = 1234567;
  const rand = n => {
    seed = (seed * 1103515245 + 12345) % 2147483648;
    return seed % n;
  };
  for (let k = 0; k < 24; k++) {
    const side = rand(2) === 0 ? 'source' : 'target';
    const len = scalars(current[side]).length;
    const pos = rand(len);
    if (k % 7 === 6) {
      step({ ...current, [side]: applySplice(current[side], pos, pos, '\n\n') });
    } else if (rand(2) === 0) {
      step({ ...current, [side]: applySplice(current[side], pos, pos, ['x', '字', '😀', ' ', '.'][rand(5)]) });
    } else {
      step({ ...current, [side]: applySplice(current[side], pos, pos + 1, '') });
    }
  }
});

test('incremental paths reuse untouched segment items and records by reference', () => {
  const before = { ...BASE };
  const prev = L.segmentInputs(before);
  assert.equal(prev.items.length, 4);
  // Delete one scalar inside p4: the [p4+p5] pair stays merged (1800 -> 1799), so
  // the window resynchronises at p6 and items 0-1 and the shifted item 3 reuse parts.
  const pos = scalarIndexOf(before.source, 'P4-') + 10;
  const after = { ...before, source: applySplice(before.source, pos, pos + 1, '') };
  const next = L.segmentInputs(after); // before is the last computed draft: incremental
  assert.deepEqual(next.items.map(i => [i.sourceCore, i.targetCore, i.sourceHash, i.targetHash]),
    fullInputsOf(after).items.map(i => [i.sourceCore, i.targetCore, i.sourceHash, i.targetHash]));
  assert.equal(next.items[0], prev.items[0]);
  assert.equal(next.items[1], prev.items[1]);
  assert.notEqual(next.items[2], prev.items[2]);
  assert.equal(next.items[3].sourceCore, prev.items[3].sourceCore);
  assert.equal(next.items[3].pair.target, prev.items[3].pair.target);

  let long = makeLong(before);
  const afterLong = { ...before, source: applySplice(before.source, pos, pos + 1, '') };
  const reconciled = L.reconcileLong(long, before, afterLong, {
    source: diffSplice(before.source, afterLong.source),
    target: null,
  });
  assert.equal(reconciled.records[0], long.records[0]);
  assert.equal(reconciled.records[1], long.records[1]);
});

test('diffSplice with a range hint always equals the full scan, valid hint or not', () => {
  const cases = [
    ['abcd', 'abXYd', { fromUtf16: 2, oldToUtf16: 3, newToUtf16: 4 }],
    ['abc', 'abXc', { fromUtf16: 2, oldToUtf16: 2, newToUtf16: 2 }],
    ['😀😀abcXYZdef', '😀😀abcXdef', null], // filled below from the scalar edit
    ['中文abc', '中文axc', { fromUtf16: 3, oldToUtf16: 4, newToUtf16: 4 }],
    ['aaaa', 'aa', { fromUtf16: 1, oldToUtf16: 3, newToUtf16: 1 }],
  ];
  for (const [oldText, newText, hint] of cases) {
    if (hint) assert.deepEqual(diffSplice(oldText, newText, hint), diffSplice(oldText, newText), hint);
  }
  // A correct hint after a surrogate pair, and a hint split inside the pair.
  const oldText = '😀😀abcXYZdef';
  const newText = '😀😀abcXdef';
  const scalarPos = 6; // the 'Y' after the two emoji and 'abcX'
  const from = utf16Of(oldText, scalarPos);
  const good = { fromUtf16: from, oldToUtf16: from + 2, newToUtf16: from };
  assert.deepEqual(diffSplice(oldText, newText, good), diffSplice(oldText, newText));
  const split = { ...good, fromUtf16: 1, oldToUtf16: 1 + 2, newToUtf16: 1 };
  assert.deepEqual(diffSplice(oldText, newText, split), diffSplice(oldText, newText));
  // Bogus hints fall back to the full scan rather than trusting the range.
  for (const bogus of [
    { fromUtf16: 0, oldToUtf16: 1, newToUtf16: 1 },
    { fromUtf16: 3, oldToUtf16: 4, newToUtf16: 4 },
    { fromUtf16: 2, oldToUtf16: 2, newToUtf16: 5 },
    { fromUtf16: 99, oldToUtf16: 99, newToUtf16: 99 },
  ]) {
    assert.deepEqual(diffSplice(oldText, newText, bogus), diffSplice(oldText, newText), JSON.stringify(bogus));
    assert.deepEqual(diffSplice('中文abc', '中文axc', bogus), diffSplice('中文abc', '中文axc'), JSON.stringify(bogus));
  }
  // The expected splice itself on a BMP text (scalar positions, not UTF-16).
  assert.deepEqual(diffSplice('中文abc', '中文axc'), { start: 3, oldEnd: 4, newEnd: 4 });
  assert.deepEqual(diffSplice('😀a', '😀b'), { start: 1, oldEnd: 2, newEnd: 2 });
});

test('regression B1: shrinking back under the merge limit merges left', () => {
  const draft = {
    source: [900, 899, 400].map((len, i) => para(`P${i}-`, len)).join('\n\n'),
    target: [900, 898, 400].map((len, i) => para(`T${i}-`, len)).join('\n\n'),
    direction: 'en',
    alignments: null,
  };
  const before = L.segmentInputs(draft);
  // p0+p1 cores are 1801 scalars, so p0 stands alone and p1+p2 are merged.
  assert.equal(before.items.length, 2);
  assert.equal(scalars(before.items[0].sourceCore).length, 900);
  const pos = scalarIndexOf(draft.source, 'P1-') + 10;
  const after = { ...draft, source: applySplice(draft.source, pos, pos + 1, '') };
  const got = L.segmentInputs(after, { before: draft, splices: { source: diffSplice(draft.source, after.source), target: null } });
  assert.deepEqual(got, fullInputsOf(after));
  // One scalar less and p0+p1 merge at exactly 1800: the window must look left.
  assert.equal(got.items.length, 2);
  assert.ok(got.items[0].sourceCore.includes('P1-'));
  assert.equal(scalars(got.items[0].sourceCore).length, 1800);
});

test('regression B1: a sentence split by one inserted scalar merges left', () => {
  const p1s = `${'甲'.repeat(899)}。${'乙'.repeat(900)}`;
  const p1t = `${'a'.repeat(899)}.${'b'.repeat(900)}`;
  const draft = {
    source: [para('P0-', 500), p1s, para('P2-', 200)].join('\n\n'),
    target: [para('T0-', 500), p1t, para('T2-', 200)].join('\n\n'),
    direction: 'en',
    alignments: null,
  };
  const before = L.segmentInputs(draft);
  // The 1800-scalar middle paragraph is one pair; nothing merges.
  assert.equal(before.items.length, 3);
  const p1Start = scalarIndexOf(draft.source, '甲');
  const p1End = scalarIndexOf(draft.source, '\n\n', p1Start);
  assert.equal(p1End - p1Start, 1800);
  const after = { ...draft, source: applySplice(draft.source, p1End, p1End, '乙') };
  const got = L.segmentInputs(after, { before: draft, splices: { source: diffSplice(draft.source, after.source), target: null } });
  assert.deepEqual(got, fullInputsOf(after));
  // At 1801 the middle paragraph splits by sentence and its first sentence merges into P0's pair.
  assert.equal(got.items.length, 2);
  assert.ok(got.items[0].sourceCore.startsWith('P0-'));
  assert.equal(scalars(got.items[0].sourceCore).length, 1402);
  assert.ok(got.items[1].sourceCore.startsWith('乙'));
});

test('regression B2: the splice hint never applies to an unrelated cached draft', () => {
  const beforeFresh = { ...BASE }; // never computed: no cached pairing under this object
  const pos = scalarIndexOf(BASE.source, 'P2-') + 10;
  const after = { ...BASE, source: applySplice(BASE.source, pos, pos, 'X') };
  const splice = diffSplice(BASE.source, after.source);
  // Unrelated cached draft: identical target text and paragraph lengths, different source text.
  const unrelated = {
    source: scalars(BASE.source).map(ch => (ch === '\n' ? '\n' : 'z')).join(''),
    target: BASE.target,
    direction: 'en',
    alignments: null,
  };
  L.segmentInputs(unrelated);
  const got = L.segmentInputs(after, { before: beforeFresh, splices: { source: splice, target: null } });
  const want = fullInputsOf(after);
  assert.deepEqual(got, want);
  assert.equal(got.items[0].sourceCore, want.items[0].sourceCore);
  assert.ok(got.items[0].sourceCore.startsWith('P0-'));
});

test('regression B3: one scalar across the 1800 merge boundary splits the pair', () => {
  const draft = {
    source: [para('P0-', 899), para('P1-', 899), para('P2-', 200)].join('\n\n'),
    target: [para('T0-', 899), para('T1-', 899), para('T2-', 200)].join('\n\n'),
    direction: 'en',
    alignments: null,
  };
  const before = L.segmentInputs(draft);
  assert.equal(before.items.length, 2); // [p0+p1 at exactly 1800], [p2]
  const p1End = scalarIndexOf(draft.source, '\n\n', scalarIndexOf(draft.source, 'P1-'));
  const after = { ...draft, source: applySplice(draft.source, p1End, p1End, 'x') };
  const got = L.segmentInputs(after, { before: draft, splices: { source: diffSplice(draft.source, after.source), target: null } });
  assert.deepEqual(got, fullInputsOf(after));
  assert.equal(got.items.length, 2);
  assert.equal(scalars(got.items[0].sourceCore).length, 899);
  assert.ok(got.items[1].sourceCore.includes('P1-') && got.items[1].sourceCore.includes('P2-'));
});

test('regression B3: a parity-flipping merge cascade falls back instead of re-pairing quadratically', () => {
  const n = 300;
  const draft = {
    source: Array.from({ length: n }, (_, i) => para(`P${i}-`, 899)).join('\n\n'),
    target: Array.from({ length: n }, (_, i) => para(`T${i}-`, 899)).join('\n\n'),
    direction: 'en',
    alignments: null,
  };
  const before = L.segmentInputs(draft);
  assert.equal(before.items.length, 150); // pairs merged at exactly 1800
  const p0End = scalarIndexOf(draft.source, '\n\n');
  assert.equal(p0End, 899);
  const after = { ...draft, source: applySplice(draft.source, p0End, p0End, 'x') };
  const got = L.segmentInputs(after, { before: draft, splices: { source: diffSplice(draft.source, after.source), target: null } });
  assert.deepEqual(got, fullInputsOf(after));
  // Merge parity flips for the rest of the manuscript: 151 pairs, the second now holding P1+P2.
  assert.equal(got.items.length, 151);
  assert.ok(got.items[1].sourceCore.includes('P2-'));
  // The window never resynchronises, so the paragraph cap forces the full pairing (no reused items).
  assert.notEqual(got.items[0], before.items[0]);
});
