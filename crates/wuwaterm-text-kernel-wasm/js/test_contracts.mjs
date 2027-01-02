#!/usr/bin/env node
/**
 * Node.js verification for `wuwaterm-text-kernel-wasm`:
 * - Verifies all 40 fixtures in `contracts/segmentation-v1.json` (20 segment + 20 pair)
 *   with 0 diffs (including error cases).
 * - Verifies `scanTerms`, reusable `TermAutomatonHandle`, overlapping/priority semantics,
 *   and scalar <-> UTF-16 coordinate parity against JS UTF-16 string slicing.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  GAP_SEGMENTATION_VERSION,
  PROOFSHEET_EXPORT_VERSION,
  SEGMENTATION_VERSION,
  STRUCTURE_CHECK_VERSION,
  STRUCTURED_FORMATS_VERSION,
  SUBTITLE_QA_VERSION,
  WuwaTermKernelError,
  loadKernel,
} from "./index.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..", "..", "..");
const defaultWasmPath = path.join(
  repoRoot,
  "crates",
  "target",
  "wasm32-unknown-unknown",
  "release",
  "wuwaterm_text_kernel_wasm.wasm",
);

const wasmPath = process.argv[2] ? path.resolve(process.argv[2]) : defaultWasmPath;
const wasmBytes = fs.readFileSync(wasmPath);
const kernel = await loadKernel(wasmBytes);

const openDocument = { key: "1".repeat(32), source: "甲🌙", target: "Moon",
  units: [{ start: 0, end: 2, left: 0, right: 4, drafted: true }] };
for (let i = 0; i < 20; ++i) {
  const session = kernel.openManuscriptSession(openDocument);
  const state = session.saveStateJson();
  assert.equal(JSON.parse(state).version, 3);
  assert.throws(() => session.transfer("target", [0, 1], 3, "M", ""), WuwaTermKernelError);
  assert.equal(session.saveStateJson(), state);
  assert.equal(session.focus("target", 2).index, 0);
  assert.deepEqual(session.reading("source", 1), [[0, 2], [0, 4]]);
  const [key] = session.reviewKeys();
  assert.equal(session.info().linked, true);
  assert.equal(session.overview().insert, false);
  assert.deepEqual(session.deliveryCheck(), {});
  assert.deepEqual(session.reviewKeysForRanges([[[0, 2], [0, 4]], [[1, 2], [0, 4]]]), [key, null]);
  assert.deepEqual(session.reviewKeysForRanges([]), []);
  const step = session.editText("target", 0, 0, "🌙");
  assert.deepEqual(step.delta.changed_units, [0]);
  assert.deepEqual(step.stats, session.unitStats());
  assert.deepEqual(step.info, session.info());
  assert.deepEqual(session.stepUnit("target", 1, 0), {
    source_start: 0, source_end: 2, target_start: 0, target_end: 5, index: 0, count: 1,
  });
  const branch = session.fork();
  branch.beginGroup();
  branch.editText("source", 1, 1, "a");
  const grouped = branch.editText("target", 1, 1, "b");
  branch.endGroup();
  assert.equal(branch.undo().step_id, step.step_id);
  assert.equal(branch.saveStateJson(), session.saveStateJson());
  assert.equal(branch.redoTo(grouped.step_id).splices.length, 2);
  branch.free();
  assert.deepEqual(step.review, { changed_windows: [0], window_count: 1, window_structural_change: false });
  assert.equal(session.unitStats().target_non_ws_chars, 5);
  assert.equal(session.reviewSlice(0, 1).pairs[0].target.end, 5);
  assert.notEqual(session.reviewKeys()[0], key);
  assert.deepEqual(session.undoTo(0).splices, [{ side: "target", start: 0, end: 1, text: "" }]);
  assert.equal(session.saveStateJson(), state);
  assert.equal(session.redo().step_id, 1);
  session.free();
  session.free();
  assert.throws(() => session.undo(), WuwaTermKernelError);
}

// 0b. Incremental UTF-16 hot-path exports, BMP O(1) shortcut, 64 KiB scratch
// buffer + >64 KiB wasm_alloc fallback, readSlice, stateDigest, utf16_splices.
{
  const s = kernel.openManuscriptSession({
    key: "3".repeat(32),
    source: "甲🌙乙🚀丙",
    target: "Hello",
    units: [{ start: 0, end: 5, left: 0, right: 5, drafted: true }],
  });
  const initStats = s.unitStats();
  assert.equal(initStats.source_chars, 5);
  assert.equal(initStats.source_utf16, 7);
  assert.equal(initStats.target_chars, 5);
  assert.equal(initStats.target_utf16, 5);
  assert.equal(s.isBmp("source"), false);
  assert.equal(s.isBmp("target"), true);
  assert.equal(s.textLen("source"), 5);
  assert.equal(s.textLenUtf16("source"), 7);
  assert.equal(s.textLen("target"), 5);
  assert.equal(s.textLenUtf16("target"), 5);

  // BMP O(1) identity shortcut & OOB fail-closed on target.
  assert.equal(s.utf16ToScalar("target", 3), 3);
  assert.equal(s.scalarToUtf16("target", 5), 5);
  assert.deepEqual(Array.from(s.mapCoords("target", "utf16_to_scalar", [0, 2, 5])), [0, 2, 5]);
  assert.throws(() => s.utf16ToScalar("target", 6), WuwaTermKernelError);
  assert.throws(() => s.scalarToUtf16("target", 6), WuwaTermKernelError);

  // Astral coordinates on source & split-surrogate fail-closed.
  const expectedU16 = [0, 1, 3, 4, 6, 7];
  for (let sc = 0; sc <= 5; sc += 1) {
    assert.equal(s.scalarToUtf16("source", sc), expectedU16[sc]);
    assert.equal(s.utf16ToScalar("source", expectedU16[sc]), sc);
  }
  assert.throws(() => s.utf16ToScalar("source", 2), WuwaTermKernelError);
  assert.throws(() => s.utf16ToScalar("source", 5), WuwaTermKernelError);
  assert.throws(() => s.utf16ToScalar("source", 8), WuwaTermKernelError);
  assert.deepEqual(
    Array.from(s.mapCoords("source", "scalar_to_utf16", [0, 1, 2, 3, 4, 5])),
    expectedU16,
  );
  assert.deepEqual(
    Array.from(s.mapCoords("source", "utf16_to_scalar", expectedU16)),
    [0, 1, 2, 3, 4, 5],
  );
  assert.throws(() => s.mapCoords("source", "utf16_to_scalar", [0, 2]), WuwaTermKernelError);

  // Direct readSlice / readText without JSON escaping (includes quotes & backslashes).
  assert.equal(s.readText("source"), "甲🌙乙🚀丙");
  assert.equal(s.readSlice("source", 1, 4), "🌙乙🚀");
  assert.equal(s.readSlice("source", 2, 2), "");
  assert.equal(s.readSlice("source", 2), "乙🚀丙");
  assert.throws(() => s.readSlice("source", 4, 2), WuwaTermKernelError);
  assert.throws(() => s.readSlice("source", 0, 6), WuwaTermKernelError);

  // stateDigest invariance on markStep, change on edit, restoration on undo.
  const d0 = s.stateDigest();
  assert.equal(d0.length, 64);
  s.markStep();
  assert.equal(s.stateDigest(), d0);
  s.undo();

  // Direct editUtf16 fails closed on split surrogate, succeeds on valid boundary.
  assert.throws(() => s.editUtf16("source", 2, 3, "X"), WuwaTermKernelError);
  const edited = s.editUtf16("source", 1, 4, '🌊"\\');
  assert.equal(s.readText("source"), '甲🌊"\\🚀丙');
  assert.equal(edited.stats.source_chars, 6);
  assert.equal(edited.stats.source_utf16, 8);
  assert.notEqual(s.stateDigest(), d0);

  // Undo emits utf16_splices matching JS String.prototype.slice!
  const beforeUndo = s.readText("source");
  const undone = s.undo();
  assert.equal(undone.utf16_splices.length, 1);
  const [sp] = undone.utf16_splices;
  assert.equal(
    beforeUndo.slice(0, sp.from_u16) + sp.text + beforeUndo.slice(sp.to_u16),
    "甲🌙乙🚀丙",
  );
  assert.equal(s.stateDigest(), d0);

  // Multi-edit batch with coord: "utf16"
  const batched = s.editBatch(
    [
      { side: "source", start: 1, end: 3, text: "A" },
      { side: "source", start: 3, end: 5, text: "B" },
    ],
    false,
    "utf16",
  );
  assert.equal(s.readText("source"), "甲A乙B丙");
  assert.equal(batched.stats.source_chars, 5);
  assert.equal(batched.stats.source_utf16, 5);
  assert.equal(s.isBmp("source"), true);
  s.undo();
  assert.equal(s.isBmp("source"), false);
  assert.equal(s.stateDigest(), d0);

  // > 64 KiB payload overflow automatically falls back from scratch buffer to wasm_alloc
  // for both editUtf16 (UTF-8 > 64 KiB) and mapCoords (Uint32Array > 64 KiB = > 16384 ints).
  const bigInsert = "🌊".repeat(18_000); // 72,000 UTF-8 bytes > 65,536
  const bigStep = s.editUtf16("target", 5, 5, bigInsert);
  assert.equal(bigStep.stats.target_chars, 18_005);
  assert.equal(bigStep.stats.target_utf16, 36_005);
  assert.equal(s.isBmp("target"), false);
  assert.equal(s.readText("target"), "Hello" + bigInsert);
  const bigCoords = new Uint32Array(17_000); // 68,000 bytes > 65,536
  for (let i = 0; i < bigCoords.length; i += 1) bigCoords[i] = i + 5;
  const bigMapped = s.mapCoords("target", "scalar_to_utf16", bigCoords);
  assert.equal(bigMapped.length, bigCoords.length);
  assert.equal(bigMapped[0], 5);
  assert.equal(bigMapped[1], 7);
  assert.equal(bigMapped[bigMapped.length - 1], 5 + (bigCoords.length - 1) * 2);
  s.undo();
  assert.equal(s.readText("target"), "Hello");
  assert.equal(s.isBmp("target"), true);
  assert.equal(s.stateDigest(), d0);

  s.free();
  assert.throws(() => s.readText("source"), WuwaTermKernelError);
  assert.throws(() => s.utf16ToScalar("target", 0), WuwaTermKernelError);
  assert.throws(() => s.editUtf16("target", 0, 0, "a"), WuwaTermKernelError);
  assert.throws(() => s.stateRev(), WuwaTermKernelError);
  assert.throws(() => s.markSaved(), WuwaTermKernelError);
  assert.throws(() => s.clearSaved(), WuwaTermKernelError);
  assert.throws(() => s.isDirty(), WuwaTermKernelError);
}

// 0c. Native O(1) stateRev / markSaved / clearSaved / isDirty contract.
{
  const s = kernel.openManuscriptSession({
    key: "4".repeat(32),
    source: "hello",
    target: "今汐",
  });
  assert.equal(s.stateRev(), 0);
  assert.equal(s.isDirty(), true);
  s.markSaved();
  assert.equal(s.isDirty(), false);

  // No-op edit leaves stateRev and dirty state untouched.
  s.editUtf16("source", 0, 1, "h");
  assert.equal(s.stateRev(), 0);
  assert.equal(s.isDirty(), false);

  // Equal-length replacement immediately marks dirty and restores clean on undo.
  s.editUtf16("source", 0, 1, "j");
  const rev1 = s.stateRev();
  assert.ok(rev1 > 0);
  assert.equal(s.isDirty(), true);
  s.undo();
  assert.equal(s.stateRev(), 0);
  assert.equal(s.isDirty(), false);
  s.redo();
  assert.equal(s.stateRev(), rev1);
  assert.equal(s.isDirty(), true);

  // markSaved breaks typing coalescing across save boundary.
  const firstType = s.editUtf16("source", 5, 5, "a", { coalesce: true });
  const secondType = s.editUtf16("source", 6, 6, "b", { coalesce: true });
  assert.equal(secondType.step_id, firstType.step_id);
  const revSaved = s.stateRev();
  s.markSaved();
  assert.equal(s.isDirty(), false);
  const afterSaveType = s.editUtf16("source", 7, 7, "c", { coalesce: true });
  assert.notEqual(afterSaveType.step_id, secondType.step_id);
  assert.ok(s.stateRev() > revSaved);
  assert.equal(s.isDirty(), true);
  s.undo();
  assert.equal(s.stateRev(), revSaved);
  assert.equal(s.isDirty(), false);
  s.redo();
  assert.equal(s.isDirty(), true);

  // Fork clones stateRev & saved baseline independently.
  s.undo();
  assert.equal(s.isDirty(), false);
  const forked = s.fork();
  assert.equal(forked.stateRev(), s.stateRev());
  assert.equal(forked.isDirty(), false);
  forked.editUtf16("target", 0, 1, "椿");
  assert.equal(forked.isDirty(), true);
  assert.equal(s.isDirty(), false);
  forked.undo();
  assert.equal(forked.isDirty(), false);
  forked.free();

  s.clearSaved();
  assert.equal(s.isDirty(), true);
  s.free();
}

const original = "同".repeat(32);
const copied = kernel.openManuscriptSession({
  ...openDocument, source: original, target: original,
  units: [{ start: 0, end: 32, left: 0, right: 32, drafted: true }],
});
assert.deepEqual(copied.deliveryCheck().unchanged.source, [0, 32]);
assert.deepEqual(copied.deliveryCheck().unchanged, copied.info().unchanged);
copied.editText("target", 32, 32, "!");
assert.deepEqual(copied.deliveryCheck(), {});
copied.undo();
assert.equal(copied.deliveryCheck().unchanged.index, 0);
const decision = copied.markStep();
assert.equal(decision.tx_id, 2);
assert.deepEqual(decision.truncated_tx_ids, [1]);
assert.equal(decision.can_undo, true);
assert.equal(decision.can_redo, false);
assert.deepEqual(decision.splices, []);
for (let i = 1; i < 50; ++i) copied.markStep();
assert.deepEqual(copied.markStep().evicted_tx_ids, [decision.tx_id]);
// A loose selection can move even when a replacement invalidates its evidence.
const edits = [[0, 0, 2], [4, 5, 1]];
assert.deepEqual(copied.request({ op: "review_positions", edits, ranges: [[0, 4], [4, 8]] }),
  [[2, 6, false], [6, 10, true]]);
assert.deepEqual(copied.request({ op: "review_map", edits, old: [[0, 4], [4, 8]],
  new: [[2, 6], [6, 10]], current: 1, completed: [0, 1] }),
  { owner: [0, null], current: 1, completed: [0] });
copied.free();

// 1. Version metadata
const ver = kernel.version();
assert.equal(ver.segment_limit, 1800);
assert.equal(ver.structured_formats_version, STRUCTURED_FORMATS_VERSION);
assert.ok(Array.isArray(ver.capabilities));
assert.ok(ver.capabilities.includes(STRUCTURED_FORMATS_VERSION));
assert.ok(ver.capabilities.includes("wuwaterm-tm-v1"));

const tmRaw = fs.readFileSync(path.join(repoRoot, "crates/wuwaterm-text-kernel/tests/tm-v1.json"), "utf8");
const tm = kernel.tmDispatch({ op: "parse", raw: tmRaw });
assert.deepEqual(tm, { ok: true, data: JSON.parse(tmRaw) });
assert.deepEqual(kernel.tmDispatch({ op: "format", file: tm.data }), { ok: true, data: tmRaw });

// 2. contracts/segmentation-v1.json (20 segment + 20 pair = 40 cases)
const fixturePath = path.join(repoRoot, "contracts", "segmentation-v1.json");
const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf-8"));
const limit = fixture.limit;

let segPassed = 0;
for (const c of fixture.segment_cases) {
  const got = kernel.segmentText(c.text, limit);
  assert.deepEqual(got, c.segments, `segment_case mismatch on ${c.name}`);
  segPassed += 1;
}

let pairPassed = 0;
for (const c of fixture.pair_cases) {
  const alignments = Object.prototype.hasOwnProperty.call(c, "alignments")
    ? c.alignments
    : null;
  if (Object.prototype.hasOwnProperty.call(c, "error")) {
    let threw = false;
    try {
      kernel.pairSegments(c.source, c.target, limit, alignments);
    } catch (err) {
      threw = err instanceof WuwaTermKernelError;
    }
    assert.ok(threw, `expected error on pair_case ${c.name}`);
  } else {
    const got = kernel.pairSegments(c.source, c.target, limit, alignments);
    assert.deepEqual(got, c.pairs, `pair_case mismatch on ${c.name}`);
  }
  pairPassed += 1;
}

// 3. UTF-16 <-> Unicode scalar coordinate conversion & JS String.prototype.slice parity
const astralText = "🌊椿A🚀𠀀终";
const scalars = Array.from(astralText);
const maps = kernel.coordinateMaps(astralText);
assert.equal(maps.scalar_len, scalars.length);
assert.equal(maps.utf16_len, astralText.length);

let expectedU16 = 0;
for (let s = 0; s <= scalars.length; s += 1) {
  assert.equal(kernel.scalarToUtf16(astralText, s), expectedU16);
  assert.equal(maps.scalar_to_utf16[s], expectedU16);
  assert.equal(kernel.utf16ToScalar(astralText, expectedU16), s);
  assert.equal(maps.utf16_to_scalar[expectedU16], s);
  if (s < scalars.length) {
    const width = scalars[s].length;
    if (width === 2) {
      // Mid-surrogate offset clamps back to owning scalar index
      assert.equal(kernel.utf16ToScalar(astralText, expectedU16 + 1), s);
      assert.equal(maps.utf16_to_scalar[expectedU16 + 1], s);
    }
    expectedU16 += width;
  }
}

// 4. Aho-Corasick scanTerms + reusable TermAutomatonHandle + overlaps & UTF-16 slicing
const surfaces = ["声骸", "声骸技能", "技能", "ab", "bab"];
const scanText = "🌊使用声骸技能ababa✨";

const oneShotSelected = kernel.scanTerms(surfaces, scanText, {
  select: true,
  includeUtf16: true,
});
assert.deepEqual(
  oneShotSelected.map((m) => [m.start, m.end, m.order]),
  [
    [3, 7, 1],
    [8, 11, 4],
  ],
);
// Verify UTF-16 slices match exact matched substrings in JS!
assert.equal(
  scanText.slice(oneShotSelected[0].utf16_start, oneShotSelected[0].utf16_end),
  "声骸技能",
);
assert.equal(
  scanText.slice(oneShotSelected[1].utf16_start, oneShotSelected[1].utf16_end),
  "bab",
);

const rawOverlaps = kernel.scanTerms(surfaces, scanText, { select: false });
// Must emit all overlapping occurrences: 声骸(3,5), 声骸技能(3,7), 技能(5,7), ab(7,9), bab(8,11), ab(9,11)
const rawTriples = rawOverlaps
  .map((m) => [m.start, m.end, m.order])
  .sort((a, b) => a[0] - b[0] || a[1] - b[1] || a[2] - b[2]);
assert.deepEqual(rawTriples, [
  [3, 5, 0],
  [3, 7, 1],
  [5, 7, 2],
  [7, 9, 3],
  [8, 11, 4],
  [9, 11, 3],
]);

// Reusable handle lifecycle
const ac = kernel.createTermAutomaton(surfaces);
assert.equal(ac.patternCount, surfaces.length);
assert.ok(ac.stateCount > 0);
assert.deepEqual(ac.scan(scanText, { select: true, includeUtf16: true }), oneShotSelected);
ac.free();
assert.throws(() => ac.scan(scanText), WuwaTermKernelError);

// 5. textSpans sanity check
const spans = kernel.textSpans("1. First item. 3.7 和 3²．5。下一句。");
assert.deepEqual(spans.sentences_v2, [
  [0, 2],
  [2, 14],
  [14, 26],
  [26, 30],
]);
assert.deepEqual(spans.review_sentences_v2, [
  [0, 14],
  [14, 26],
  [26, 30],
]);

// 6. Gap-tolerant pairing (pairSegmentsWithGaps) contract checks
const gapRes = kernel.pairSegmentsWithGaps(
  "甲。\n\n乙。\n\n丙。",
  "A.\n\nC.",
  limit,
  [
    { source: { start: 0, end: 2, text: "甲。" }, target: { start: 0, end: 2, text: "A." } },
    { source: { start: 8, end: 10, text: "丙。" }, target: { start: 4, end: 6, text: "C." } },
  ],
);
assert.equal(gapRes.version, GAP_SEGMENTATION_VERSION);
assert.deepEqual(
  gapRes.pairs.map((p) => p.status),
  ["ready", "untranslated", "ready"],
);
const coveredRes = kernel.pairSegmentsWithGaps("甲。", "A.", limit, null);
assert.equal(coveredRes.version, SEGMENTATION_VERSION);
assert.equal(coveredRes.pairs.length, 1);

// 7. structure-check-v1 batch contract & fixture verification
const numericFixturePath = path.join(repoRoot, "tests", "fixtures", "structure-numeric-facts.json");
const numericFixture = JSON.parse(fs.readFileSync(numericFixturePath, "utf-8"));
const negBuckets = new Set(numericFixture.negative_buckets);
const outBuckets = new Set(numericFixture.out_of_scope_buckets);
const batchRes = kernel.checkStructureBatch(
  numericFixture.cases.map((c) => ({ segment_id: c.id, source: c.source, target: c.target })),
  { includeUtf16: true },
);
assert.equal(batchRes.check_version, STRUCTURE_CHECK_VERSION);
assert.equal(batchRes.segments.length, numericFixture.cases.length);
for (let i = 0; i < numericFixture.cases.length; i += 1) {
  const c = numericFixture.cases[i];
  const res = batchRes.segments[i];
  assert.equal(res.index, i);
  assert.equal(res.segment_id, c.id);
  for (const f of res.findings) {
    if (f.source_span) {
      assert.equal(
        c.source.slice(f.source_span.utf16_start, f.source_span.utf16_end),
        f.source_span.text,
        `source utf16 slice mismatch on ${c.id}`,
      );
    }
    if (f.target_span) {
      assert.equal(
        c.target.slice(f.target_span.utf16_start, f.target_span.utf16_end),
        f.target_span.text,
        `target utf16 slice mismatch on ${c.id}`,
      );
    }
  }
  if (negBuckets.has(c.bucket)) {
    assert.deepEqual(res.findings, [], `unexpected findings on negative case ${c.id}`);
  } else if (!outBuckets.has(c.bucket)) {
    assert.ok(res.findings.length > 0, `expected finding on positive case ${c.id}`);
  }
}

const edgeBatch = kernel.checkStructureBatch(
  [
    { segment_id: "astral", source: "🌊暴击率 +20%", target: "🌊CRIT Rate −20%" },
    { segment_id: "trunc", source: "1 2 3", target: "none" },
    { segment_id: "tags", source: "<b><i>x</i></b>", target: "<b><i>x</b></i>" },
    { segment_id: "blank", source: "原文 5", target: " \u200b\u3000" },
  ],
  { maxFindings: 2, includeUtf16: true },
);
assert.equal(
  "🌊暴击率 +20%".slice(
    edgeBatch.segments[0].findings[0].source_span.utf16_start,
    edgeBatch.segments[0].findings[0].source_span.utf16_end,
  ),
  "+20%",
);
assert.equal(edgeBatch.segments[1].findings.length, 2);
assert.equal(edgeBatch.segments[1].omitted_findings, 1);
assert.deepEqual(
  edgeBatch.segments[2].findings.map((f) => [f.rule_id, f.target_span.text]),
  [
    ["tag_unbalanced", "<b>"],
    ["tag_unbalanced", "</b>"],
  ],
);
assert.deepEqual(
  edgeBatch.segments[3].findings.map((f) => f.rule_id),
  ["empty_target"],
);

// 8. wasm32 32-bit overflow & raw ABI allocation boundary regression checks
assert.throws(
  () =>
    kernel.pairSegments("a", "b", limit, [
      { source: { start: 4294967296, end: 4294967297, text: "a" }, target: null },
    ]),
  WuwaTermKernelError,
);
assert.throws(
  () => kernel.pairSegments("a", "b", 4294967296, null),
  WuwaTermKernelError,
);
assert.equal(kernel._exports.wasm_segment_text(0, 4), 1);
assert.equal(kernel._exports.wasm_segment_text(16, 4), 1);
assert.equal(kernel._exports.wasm_check_structure_batch(0, 4), 1);
assert.equal(kernel._exports.wasm_formats_parse_v1(0, 4), 1);

// 9. structured-formats-v1 golden contract fixtures
const formatsFixturePath = path.join(
  repoRoot,
  "contracts",
  "structured-formats-v1",
  "cases.json",
);
const formatsFixture = JSON.parse(fs.readFileSync(formatsFixturePath, "utf-8"));
assert.equal(formatsFixture.version, STRUCTURED_FORMATS_VERSION);

function assertExpectedFields(caseLabel, actual, expected) {
  for (const [key, expVal] of Object.entries(expected)) {
    assert.deepEqual(actual[key], expVal, `${caseLabel}: mismatch on field '${key}'`);
  }
}

let formatsPassed = 0;
function runFormatsSuite(suiteName, cases, fn) {
  for (const c of cases) {
    const res = fn(c.request);
    if (Object.prototype.hasOwnProperty.call(c, "expect_error")) {
      assert.equal(res.ok, false, `${suiteName}/${c.name}: expected error, got ${JSON.stringify(res)}`);
      assertExpectedFields(`${suiteName}/${c.name}`, res.error, c.expect_error);
    } else {
      assert.equal(res.ok, true, `${suiteName}/${c.name}: expected ok, got ${JSON.stringify(res)}`);
      assert.equal(res.data.format_version, STRUCTURED_FORMATS_VERSION);
      assertExpectedFields(`${suiteName}/${c.name}`, res.data, c.expect);
    }
    formatsPassed += 1;
  }
}

runFormatsSuite("parse", formatsFixture.parse_cases, (req) => kernel.formatsParse(req));
runFormatsSuite("export", formatsFixture.export_cases, (req) => kernel.formatsExport(req));
runFormatsSuite("validate", formatsFixture.validate_cases, (req) => kernel.formatsValidateSlots(req));
runFormatsSuite("rfc4180_parse", formatsFixture.rfc4180_parse_cases, (req) => kernel.rfc4180ParseRows(req));
runFormatsSuite("rfc4180_format", formatsFixture.rfc4180_format_cases, (req) => kernel.rfc4180FormatRows(req));

// 9b. subtitle-qa-v1 and proofsheet-export-v1 golden contract fixtures
const qaFixturePath = path.join(
  repoRoot,
  "contracts",
  "structured-formats-v1",
  "qa_cases.json",
);
const qaFixture = JSON.parse(fs.readFileSync(qaFixturePath, "utf-8"));
assert.equal(qaFixture.version, SUBTITLE_QA_VERSION);
assert.equal(qaFixture.proofsheet_version, PROOFSHEET_EXPORT_VERSION);
assert.ok(ver.capabilities.includes(SUBTITLE_QA_VERSION));
assert.ok(ver.capabilities.includes(PROOFSHEET_EXPORT_VERSION));

let qaPassed = 0;
function runVersionedSuite(suiteName, cases, fn, versionKey, version) {
  for (const c of cases) {
    const res = fn(c.request);
    if (Object.prototype.hasOwnProperty.call(c, "expect_error")) {
      assert.equal(res.ok, false, `${suiteName}/${c.name}: expected error, got ${JSON.stringify(res)}`);
      assertExpectedFields(`${suiteName}/${c.name}`, res.error, c.expect_error);
    } else {
      assert.equal(res.ok, true, `${suiteName}/${c.name}: expected ok, got ${JSON.stringify(res)}`);
      assert.equal(res.data[versionKey], version);
      assertExpectedFields(`${suiteName}/${c.name}`, res.data, c.expect);
    }
    qaPassed += 1;
  }
}

runVersionedSuite("qa", qaFixture.qa_cases, (req) => kernel.formatsSrtQa(req), "qa_version", SUBTITLE_QA_VERSION);
runVersionedSuite(
  "proofsheet",
  qaFixture.proofsheet_cases,
  (req) => kernel.formatsExportProofsheet(req),
  "proofsheet_version",
  PROOFSHEET_EXPORT_VERSION,
);

// The cached document answers exactly like the stateless endpoint, and QA
// refuses a non-SRT document instead of pretending.
const qaDocRaw = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n";
const qaDoc = kernel.openFormatsDocument({ raw: qaDocRaw, filename: "ep01.srt" });
const qaSelection = { target: "Jinhsi", preset: "cjk_standard" };
assert.deepEqual(
  qaDoc.srtQa(qaSelection),
  kernel.formatsSrtQa({ raw: qaDocRaw, filename: "ep01.srt", ...qaSelection }),
);
const sheetSelection = { target: "Jinhsi", eol: "\n", include_bom: false };
assert.deepEqual(
  qaDoc.exportProofsheet(sheetSelection),
  kernel.formatsExportProofsheet({ raw: qaDocRaw, filename: "ep01.srt", ...sheetSelection }),
);
qaDoc.free();
assert.throws(() => qaDoc.srtQa(qaSelection), WuwaTermKernelError);
assert.throws(() => qaDoc.exportProofsheet(sheetSelection), WuwaTermKernelError);

const qaCsvDoc = kernel.openFormatsDocument({ raw: "src\n甲\n", filename: "table.csv" });
const qaRejected = qaCsvDoc.srtQa(qaSelection);
assert.equal(qaRejected.ok, false);
assert.equal(qaRejected.error.code, "structured_unsupported_type");
const csvSheet = qaCsvDoc.exportProofsheet({ target: "A" });
assert.equal(csvSheet.ok, true);
assert.equal(csvSheet.data.column_count, 5);
qaCsvDoc.free();

// `JSON.stringify` maps NaN/Infinity to null, which would silently disable a
// limit; every QA entry point must reject those values instead.
const qaThresholdRaw = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n";
const qaThresholdDoc = kernel.openFormatsDocument({ raw: qaThresholdRaw, filename: "ep01.srt" });
for (const bad of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
  assert.throws(
    () =>
      kernel.formatsSrtQa({
        raw: qaThresholdRaw,
        filename: "ep01.srt",
        target: "Jinhsi",
        preset: "cjk_standard",
        thresholds: { max_cps: bad },
      }),
    WuwaTermKernelError,
  );
  assert.throws(
    () =>
      kernel.formatsExportProofsheet({
        raw: qaThresholdRaw,
        filename: "ep01.srt",
        target: "Jinhsi",
        qa_config: { preset: "cjk_standard", thresholds: { max_cps: bad } },
      }),
    WuwaTermKernelError,
  );
  assert.throws(
    () =>
      qaThresholdDoc.srtQa({
        target: "Jinhsi",
        preset: "cjk_standard",
        thresholds: { max_cps: bad },
      }),
    WuwaTermKernelError,
  );
  assert.throws(
    () =>
      qaThresholdDoc.exportProofsheet({
        target: "Jinhsi",
        qa_config: { preset: "cjk_standard", thresholds: { max_cps: bad } },
      }),
    WuwaTermKernelError,
  );
}
qaThresholdDoc.free();

const finiteThreshold = kernel.formatsSrtQa({
  raw: qaThresholdRaw,
  filename: "ep01.srt",
  target: "Jinhsi",
  preset: "cjk_standard",
  thresholds: { max_cps: 40 },
});
assert.equal(finiteThreshold.ok, true);
assert.equal(finiteThreshold.data.thresholds.max_cps, 40);

const disabledThreshold = kernel.formatsSrtQa({
  raw: qaThresholdRaw,
  filename: "ep01.srt",
  target: "Jinhsi",
  preset: "cjk_standard",
  thresholds: { max_cps: null },
});
assert.equal(disabledThreshold.ok, true);
assert.equal(disabledThreshold.data.thresholds.max_cps, null);

// A wrong type is not a JavaScript serialization problem: it still reaches the
// kernel and comes back as an error envelope.
const typeMismatch = kernel.formatsSrtQa({
  raw: qaThresholdRaw,
  filename: "ep01.srt",
  target: "Jinhsi",
  preset: "cjk_standard",
  thresholds: { max_cps: "40" },
});
assert.equal(typeMismatch.ok, false);
assert.equal(typeMismatch.error.code, "structured_invalid_request");

const readContract = file => JSON.parse(fs.readFileSync(path.join(repoRoot, "contracts", file), "utf8"));
const review = readContract("consistency-lqa-v1/cases.json");
assert.equal(ver.consistency_lqa_version, review.version);
assert.equal(ver.document_anchor_extract_version, "document-anchor-extract-v1");
assert.ok(ver.capabilities.includes(review.version));
assert.ok(ver.capabilities.includes(ver.document_anchor_extract_version));
for (const { name, method, request, expected } of review.cases) {
  assert.deepEqual(kernel[method](request), expected, name);
}
const established = [
  ...readContract("established-renderings-v1.json").cases,
  ...review.anchor_cases,
];
const harvest = kernel.anchorExtract({
  segments: established.map(({ source_text, target_text, official_pairs, already_established }) =>
    ({ source_text, target_text, official_pairs, already_established })),
});
assert.ok(harvest.ok);
assert.equal(harvest.data.length, established.length);
established.forEach(({ name, expected, bounded_expected }, i) => {
  assert.deepEqual(harvest.data[i].renderings, expected, name);
  assert.deepEqual(harvest.data[i].bounded, bounded_expected ?? expected, name);
});

// 10. Cached LQA session and structured-format document handles
const sessionSnapshot = {
  direction: "en",
  segments: [
    { source: "心：来了。", target: "Heart: Here." },
    { source: "心：走了。", target: "Hsin: Gone." },
  ],
};
const lqaSession = kernel.openLqaSession(sessionSnapshot);
const plainScan = kernel.lqaScan(sessionSnapshot);
assert.deepEqual(lqaSession.scan().data, plainScan.data);

const anchored = lqaSession.scan({ includeAnchorRenderings: true });
assert.equal(anchored.ok, true);
assert.deepEqual(anchored.data.anchor_renderings.renderings, [["心", "Heart"], ["心", "Hsin"]]);
assert.deepEqual(anchored.data.anchor_renderings.bounded, [["心", "Heart"], ["心", "Hsin"]]);
assert.equal(anchored.data.anchor_renderings.truncated, false);
const { anchor_renderings: _ignored, ...anchoredRest } = anchored.data;
assert.deepEqual(anchoredRest, plainScan.data);

const located = lqaSession.scan({ includePositions: true });
assert.deepEqual(located, kernel.lqaScan({ ...sessionSnapshot, include_positions: true }));
assert.deepEqual(located.data.variants["心"].hsin.positions, [[1, 0, 1, 0, 4]]);
assert.deepEqual(lqaSession.scan(), plainScan);

const sessionPlan = lqaSession.plan({
  source: "心",
  replacement: "Hsin",
  segment_indices: [0],
});
const statelessPlan = kernel.lqaPlan({
  snapshot: sessionSnapshot,
  source: "心",
  replacement: "Hsin",
  segment_indices: [0],
});
assert.deepEqual(sessionPlan, statelessPlan);
assert.equal(sessionPlan.data.patches[0].expected_target, "Heart: Here.");
// Auto-scope must survive both JS entry points without turning the user's
// explicit empty selection into a request for every matching segment.
const allMentions = { source: "心", replacement: "Hsin", segment_indices: "matching", omit_expected_target: true };
const matching = lqaSession.plan(allMentions);
assert.deepEqual(matching, kernel.lqaPlan({ ...allMentions, snapshot: sessionSnapshot }));
assert.deepEqual(matching.data.patches.map(p => p.segment_index), [0]);
assert.deepEqual(matching.data.skipped, [{ segment_index: 1, reason: "already_matches" }]);
assert.deepEqual(lqaSession.plan({ ...allMentions, segment_indices: [] }).data.patches, []);
const omittedPlan = lqaSession.plan({
  source: "心",
  replacement: "Hsin",
  segment_indices: [0],
  omit_expected_target: true,
});
assert.equal("expected_target" in omittedPlan.data.patches[0], false);
assert.equal(omittedPlan.data.patches[0].expected_slice, "Heart");
const statelessOmitted = kernel.lqaPlan({
  snapshot: sessionSnapshot,
  source: "心",
  replacement: "Hsin",
  segment_indices: [0],
  omit_expected_target: true,
});
assert.equal(statelessOmitted.ok, true);
assert.equal("expected_target" in statelessOmitted.data.patches[0], false);
assert.equal(statelessOmitted.data.patches[0].expected_slice, "Heart");
const statelessFull = kernel.lqaPlan({
  snapshot: sessionSnapshot,
  source: "心",
  replacement: "Hsin",
  segment_indices: [0],
  omit_expected_target: false,
});
assert.equal(statelessFull.data.patches[0].expected_target, "Heart: Here.");
lqaSession.free();
assert.throws(() => lqaSession.scan(), WuwaTermKernelError);

const srtRaw = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n";
const formatsDoc = kernel.openFormatsDocument({ raw: srtRaw, filename: "ep01.srt" });
assert.equal(formatsDoc.parsed.source, "今汐");
assert.deepEqual(
  formatsDoc.export({ target: "Jinhsi" }),
  kernel.formatsExport({ raw: srtRaw, filename: "ep01.srt", target: "Jinhsi" }),
);
formatsDoc.free();
assert.throws(() => formatsDoc.export({ target: "Jinhsi" }), WuwaTermKernelError);

const csvRaw = "src,tgt\n甲,乙\n丙,丁\n";
const csvDoc = kernel.openFormatsDocument({
  raw: csvRaw,
  filename: "table.csv",
  columns: { source: 0, target: 1 },
});
assert.equal(csvDoc.parsed.columns.source, 0);
const reconfigured = csvDoc.reconfigureCsv({ columns: { source: 1, target: 0 } });
assert.equal(reconfigured.ok, true);
assert.deepEqual(
  reconfigured,
  kernel.formatsParse({ raw: csvRaw, filename: "table.csv", columns: { source: 1, target: 0 } }),
);
assert.deepEqual(csvDoc.parsed, reconfigured.data);
csvDoc.free();

console.log(
  `WASM_CONTRACTS PASS: segment=${segPassed}/${fixture.segment_cases.length} ` +
    `pair=${pairPassed}/${fixture.pair_cases.length} ` +
    `structure=${numericFixture.cases.length} ` +
    `formats=${formatsPassed} qa=${qaPassed} review=${review.cases.length} anchors=${established.length} ` +
    `wasm_bytes=${wasmBytes.length} version=${ver.version}`,
);
