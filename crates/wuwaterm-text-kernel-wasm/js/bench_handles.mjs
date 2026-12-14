#!/usr/bin/env node
/**
 * Reproducible 512-segment handle-vs-stateless benchmark for the WASM kernel.
 *
 * Builds one deterministic 512-cue SRT, one 512-row CSV and one maximum-sized
 * LQA snapshot (512 segments, 2,000 terms), verifies that the cached-handle
 * results equal the stateless results field by field, then times both paths.
 *
 * Usage (after `cargo build -p wuwaterm-text-kernel-wasm --target wasm32-unknown-unknown --release`):
 *   node crates/wuwaterm-text-kernel-wasm/js/bench_handles.mjs [path/to/kernel.wasm]
 *
 * The numbers are host-dependent; compare them inside one run, not across
 * machines.
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { performance } from "node:perf_hooks";
import { fileURLToPath } from "node:url";

import { loadKernel } from "./index.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..", "..", "..");
const wasmPath = process.argv[2]
  ? path.resolve(process.argv[2])
  : path.join(
      repoRoot,
      "crates",
      "target",
      "wasm32-unknown-unknown",
      "release",
      "wuwaterm_text_kernel_wasm.wasm",
    );
const kernel = await loadKernel(fs.readFileSync(wasmPath));

const SEGMENTS = 512;
const TERMS = 2000;
// One term is the live prefer rule for the plan selection; the rest fill the
// snapshot to its 2,000-entry ceiling.
const TERM_SURFACES = TERMS - 1;
const ROUNDS = 20;
const WARMUP = 3;

const timecode = (ms) => {
  const hours = Math.floor(ms / 3_600_000);
  const minutes = Math.floor((ms % 3_600_000) / 60_000);
  const seconds = Math.floor((ms % 60_000) / 1000);
  const millis = ms % 1000;
  const pad = (value, width) => String(value).padStart(width, "0");
  return `${pad(hours, 2)}:${pad(minutes, 2)}:${pad(seconds, 2)},${pad(millis, 3)}`;
};

function sourceLine(index) {
  return `心：第${index}句，术语${index % TERM_SURFACES}。`;
}

function targetLine(index) {
  return `Heart: line ${index}, Term ${index % TERM_SURFACES}.`;
}

// RFC 4180: the target text contains commas, so every field is quoted and
// inner quotes are doubled.
function csvCell(value) {
  return `"${String(value).replaceAll('"', '""')}"`;
}

function buildFixtures() {
  const srt = [];
  const csv = ["id,source,target"];
  const segments = [];
  const terms = [{ direction: "en", source: "心", target: "Hsin", kind: "prefer" }];
  for (let index = 0; index < SEGMENTS; index += 1) {
    const start = index * 2000;
    srt.push(`${index + 1}`);
    srt.push(`${timecode(start)} --> ${timecode(start + 1500)}`);
    srt.push(sourceLine(index));
    srt.push("");
    csv.push([index, sourceLine(index), targetLine(index)].map(csvCell).join(","));
    segments.push({ source: sourceLine(index), target: targetLine(index) });
  }
  for (let index = 0; index < TERM_SURFACES; index += 1) {
    terms.push({ direction: "en", source: `术语${index}`, target: `Term ${index}`, kind: "prefer" });
  }
  const target = Array.from({ length: SEGMENTS }, (_, index) => targetLine(index)).join("\n\n");
  return {
    srtRaw: srt.join("\n"),
    csvRaw: csv.join("\n"),
    target,
    snapshot: { direction: "en", segments, terms },
  };
}

function bench(label, run) {
  for (let round = 0; round < WARMUP; round += 1) {
    run();
  }
  const samples = [];
  for (let round = 0; round < ROUNDS; round += 1) {
    const started = performance.now();
    run();
    samples.push(performance.now() - started);
  }
  samples.sort((a, b) => a - b);
  const median = samples[Math.floor(samples.length / 2)];
  const total = samples.reduce((sum, value) => sum + value, 0);
  return { label, median, mean: total / samples.length };
}

function report(stateless, cached, openMs) {
  const speedup = stateless.mean / cached.mean;
  console.log(
    `${cached.label.padEnd(28)} stateless ${stateless.mean.toFixed(2)} ms  ` +
      `handle ${cached.mean.toFixed(2)} ms  speedup ${speedup.toFixed(2)}x  ` +
      `(open ${openMs.toFixed(2)} ms)`,
  );
}

const fixtures = buildFixtures();

// --- LQA: scan + plan -------------------------------------------------------
const statelessScan = kernel.lqaScan(fixtures.snapshot);
let opened = performance.now();
const session = kernel.openLqaSession(fixtures.snapshot);
const lqaOpenMs = performance.now() - opened;
assert.deepEqual(session.scan().data, statelessScan.data);
const anchored = session.scan({ includeAnchorRenderings: true });
assert.equal(anchored.ok, true);
assert.ok(Array.isArray(anchored.data.anchor_renderings.renderings));

const planSelection = {
  source: "心",
  replacement: "Hsin",
  segment_indices: Array.from({ length: SEGMENTS }, (_, index) => index),
};
const statelessPlanRequest = { snapshot: fixtures.snapshot, ...planSelection };
const statelessPlan = kernel.lqaPlan(statelessPlanRequest);
const handlePlan = session.plan(planSelection);
assert.deepEqual(handlePlan, statelessPlan);
assert.ok(handlePlan.data.patches.length > 0);

report(
  bench("lqa plan (512 segments)", () => kernel.lqaPlan(statelessPlanRequest)),
  bench("lqa plan (512 segments)", () => session.plan(planSelection)),
  lqaOpenMs,
);
report(
  bench("lqa scan", () => kernel.lqaScan(fixtures.snapshot)),
  bench("lqa scan", () => session.scan()),
  lqaOpenMs,
);
session.free();

// --- SRT export ------------------------------------------------------------
const srtExportRequest = {
  raw: fixtures.srtRaw,
  filename: "ep01.srt",
  target: fixtures.target,
};
const statelessSrt = kernel.formatsExport(srtExportRequest);
assert.equal(statelessSrt.ok, true);
assert.equal(statelessSrt.data.exported_count, SEGMENTS);
opened = performance.now();
const srtDoc = kernel.openFormatsDocument({ raw: fixtures.srtRaw, filename: "ep01.srt" });
const srtOpenMs = performance.now() - opened;
const cachedSrt = srtDoc.export({ target: fixtures.target });
assert.equal(cachedSrt.ok, true);
assert.equal(cachedSrt.data.exported_count, SEGMENTS);
assert.deepEqual(cachedSrt, statelessSrt);
report(
  bench("srt export (512 cues)", () => kernel.formatsExport(srtExportRequest)),
  bench("srt export (512 cues)", () => srtDoc.export({ target: fixtures.target })),
  srtOpenMs,
);
srtDoc.free();

// --- CSV export ------------------------------------------------------------
const csvExportRequest = {
  raw: fixtures.csvRaw,
  filename: "table.csv",
  columns: { source: 1, target: 2 },
  target: fixtures.target,
};
const statelessCsv = kernel.formatsExport(csvExportRequest);
assert.equal(statelessCsv.ok, true);
assert.equal(statelessCsv.data.exported_count, SEGMENTS);
opened = performance.now();
const csvDoc = kernel.openFormatsDocument({
  raw: fixtures.csvRaw,
  filename: "table.csv",
  columns: { source: 1, target: 2 },
});
const csvOpenMs = performance.now() - opened;
const cachedCsv = csvDoc.export({ target: fixtures.target });
assert.equal(cachedCsv.ok, true);
assert.equal(cachedCsv.data.exported_count, SEGMENTS);
assert.deepEqual(cachedCsv, statelessCsv);
report(
  bench("csv export (512 rows)", () => kernel.formatsExport(csvExportRequest)),
  bench("csv export (512 rows)", () => csvDoc.export({ target: fixtures.target })),
  csvOpenMs,
);
csvDoc.free();
