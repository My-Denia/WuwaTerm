#!/usr/bin/env node
// Deterministic LPT sharding for `web/tests/browser/*.spec.mjs`.
//
// Playwright's built-in `--shard=N/M` slices spec files alphabetically, which
// clustered several heavy specs onto shard 1 (161s vs 98s on shard 3 in CI).
// This script discovers every `*.spec.mjs` file dynamically and assigns them
// longest-processing-time first so every spec runs once and all shards finish
// close together. Shard 2 is pre-seeded for `local-workbench-smoke.mjs`
// (~18s wall time * 3 Playwright workers = 54 worker-seconds).
//
// Usage (from web/ or repo root):
//   node .github/scripts/web-browser-shards.mjs <shard> <total>
import { readdirSync } from 'node:fs';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const DEFAULT_SPEC_WEIGHT = 15;
export const SMOKE_SHARD = 2;
export const SMOKE_WEIGHT = 54;

// Measured cumulative per-spec test durations (seconds, rounded) from Web CI
// run 53100307826 (351 browser tests across 43 spec files).
export const SPEC_WEIGHTS = Object.freeze({
  'local-draft.spec.mjs': 80,
  'long-review.spec.mjs': 67,
  'target-revision.spec.mjs': 58,
  'manuscript-replace-undo.spec.mjs': 49,
  'manuscript-leave.spec.mjs': 48,
  'slim-workbench.spec.mjs': 44,
  'review-navigation.spec.mjs': 36,
  'semantic-run.spec.mjs': 33,
  'translation-memory.spec.mjs': 32,
  'semantic-segments.spec.mjs': 30,
  'term-groups.spec.mjs': 29,
  'long-paste.spec.mjs': 25,
  'manuscript-import.spec.mjs': 25,
  'asset-load.spec.mjs': 23,
  'knowledge-lookup-ui.spec.mjs': 22,
  'semantic-manuscript.spec.mjs': 21,
  'term-interactions.spec.mjs': 20,
  'layered-review.spec.mjs': 19,
  'review-primary-actions.spec.mjs': 19,
  'unified-workspace.spec.mjs': 18,
  'streaming-and-context-inspect.spec.mjs': 18,
  'my-terms.spec.mjs': 17,
  'localized-terms.spec.mjs': 17,
  'semantic-decisions.spec.mjs': 17,
  'workbench-ux-enhancements.spec.mjs': 15,
  'ui-language.spec.mjs': 14,
  'segment-draft.spec.mjs': 14,
  'imported-linebreak-location.spec.mjs': 14,
  'manuscript-resume.spec.mjs': 14,
  'semantic-fallback.spec.mjs': 13,
  'dictionary-provenance.spec.mjs': 13,
  'long-doc-consistency.spec.mjs': 13,
  'hand-edits.spec.mjs': 12,
  'term-correction.spec.mjs': 10,
  'review-quota.spec.mjs': 9,
  'markdown-export.spec.mjs': 8,
  'subtitle-qa-proofsheet.spec.mjs': 7,
  'request-failures.spec.mjs': 7,
  'edit-transactions.spec.mjs': 5,
  'translation-import.spec.mjs': 5,
  'locate-in-box.spec.mjs': 5,
  'dictionary-labels.spec.mjs': 4,
  'report-import.spec.mjs': 2,
});

export function discoverBrowserSpecs() {
  const dir = fileURLToPath(new URL('../../web/tests/browser', import.meta.url));
  return readdirSync(dir)
    .filter(name => name.endsWith('.spec.mjs'))
    .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
}

export function partitionBrowserSpecs(
  specFiles,
  totalShards,
  { weights = SPEC_WEIGHTS, smokeShard = SMOKE_SHARD, smokeWeight = SMOKE_WEIGHT } = {},
) {
  if (!Number.isInteger(totalShards) || totalShards < 1) {
    throw new RangeError(`totalShards must be a positive integer, got ${totalShards}`);
  }
  const loads = new Array(totalShards).fill(0);
  const shards = Array.from({ length: totalShards }, () => []);
  if (smokeShard >= 1 && smokeShard <= totalShards) {
    loads[smokeShard - 1] += smokeWeight;
  }
  const weightOf = name => weights[name] ?? DEFAULT_SPEC_WEIGHT;
  const ordered = [...specFiles].sort(
    (a, b) => weightOf(b) - weightOf(a) || (a < b ? -1 : a > b ? 1 : 0),
  );
  for (const file of ordered) {
    let target = 0;
    for (let i = 1; i < totalShards; i += 1) {
      if (loads[i] < loads[target]) target = i;
    }
    shards[target].push(`tests/browser/${file}`);
    loads[target] += weightOf(file);
  }
  return shards;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  const shard = Number(process.argv[2]);
  const total = Number(process.argv[3]);
  if (!Number.isInteger(total) || total < 1 || !Number.isInteger(shard) || shard < 1 || shard > total) {
    console.error('Usage: node web-browser-shards.mjs <shard 1..total> <total>');
    process.exit(2);
  }
  const specs = partitionBrowserSpecs(discoverBrowserSpecs(), total)[shard - 1];
  for (const spec of specs) console.log(spec);
}
