import assert from 'node:assert/strict';
import test from 'node:test';
import {
  buildRepairPreviewRequest,
  emptyTargetedReview,
  focusedTermOrder,
  hasTargetedRepairCapability,
  hasTargetedReviewCapability,
  prioritizeTargetedSegments,
  targetedReviewPlan,
} from '../lib/long-review.ts';
import { revisionOf } from '../lib/review-report.js';
import {
  CAPABILITY_TARGETED_REPAIR,
  CAPABILITY_TARGETED_REVIEW,
  TARGETED_REPAIR_VERSION,
  TARGETED_REVIEW_REASONS,
  TARGETED_REVIEW_VERSION,
  targetedReviewBatches,
} from '../lib/targeted-review.js';
import { emptySemantic } from '../lib/semantic-state.js';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import {
  parseTargetedRepairPreviewRequest,
  parseTargetedReviewRequest,
  proxyTargetedRepairPreviewRequest,
  proxyTargetedReviewRequest,
} from '../lib/wuwaterm-proxy.js';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';

const json = (body, status = 200) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

function upstream({ capabilities = [CAPABILITY_TARGETED_REVIEW, CAPABILITY_TARGETED_REPAIR], reply } = {}) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    calls.push({ path, body: init.body === undefined ? undefined : JSON.parse(init.body) });
    if (path === 'v1/capabilities') {
      return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
    }
    return reply(path, init);
  };
  return { fetchImpl, calls, count: path => calls.filter(call => call.path === path).length };
}

async function withPool(run) {
  const DB = createPool();
  try { return await run(DB, fixtureEnvironment(DB)); } finally { DB.close(); }
}

const reviewsUsed = DB => DB.row()?.review_used ?? 0;

test('targeted review BFF forwards valid targets, gates capability without charging, projects errors, and rejects invalid payloads', async () => {
  const input = {
    targets_version: TARGETED_REVIEW_VERSION,
    direction: 'en',
    segments: [
      { segment_id: 's0', source: '今汐来了。', target: 'Jinhsi arrives.' },
      { segment_id: 's1', source: '获得 3 个声骸。', target: 'Obtain Echoes.' },
    ],
  };
  const okAnswer = {
    request_id: 'req-targets',
    targets_version: TARGETED_REVIEW_VERSION,
    reasons: [...TARGETED_REVIEW_REASONS],
    segments_checked: 2,
    targets: [{ index: 1, segment_id: 's1', priority: 1, reasons: ['structure'] }],
  };

  await withPool(async (DB, environment) => {
    const up = upstream({ reply: () => json(okAnswer) });
    const parsed = await parseTargetedReviewRequest(new Request('https://site.test/api/reviews/targets', {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(input),
    }));
    assert.equal(parsed.ok, true);
    const response = await proxyTargetedReviewRequest({ environment, input: parsed.input, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), okAnswer);
    assert.equal(up.count('v1/reviews/targets'), 1);
    assert.deepEqual(up.calls.find(c => c.path === 'v1/reviews/targets').body, input);
    assert.equal(reviewsUsed(DB), 1);
  });

  // Missing capability fails closed without touching upstream or charging review quota.
  await withPool(async (DB, environment) => {
    const up = upstream({ capabilities: ['structure-check-v1'], reply: () => json(okAnswer) });
    const response = await proxyTargetedReviewRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 503);
    assert.equal((await response.json()).reason, 'targeted_review_unavailable');
    assert.equal(up.count('v1/reviews/targets'), 0);
    assert.equal(reviewsUsed(DB), 0);
  });

  // Core error envelope is projected cleanly and invalid client payloads are rejected before upstream.
  await withPool(async (_, environment) => {
    const up = upstream({
      reply: () => json({ error: { code: 'input_too_long', message: 'too long' }, request_id: 'req-long' }, 422),
    });
    const response = await proxyTargetedReviewRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 422);
    assert.deepEqual(await response.json(), { status: 'unavailable', reason: 'input_too_long', request_id: 'req-long' });
  });

  for (const bad of [
    { ...input, targets_version: 'targeted-review-v2' },
    { ...input, direction: 'jp' },
    { ...input, segments: [] },
    { ...input, segments: [input.segments[0], { ...input.segments[1], segment_id: 's0' }] },
    { ...input, extra: 1 },
  ]) {
    const parsed = await parseTargetedReviewRequest(new Request('https://site.test/api/reviews/targets', {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(bad),
    }));
    assert.equal(parsed.ok, false, JSON.stringify(bad));
    assert.equal((await parsed.response.json()).reason, 'site_invalid_request');
  }
});

test('repair preview BFF verifies revisions and repaired target, projects 422 invalid_request, gates capability, and rejects malformed edits', async () => {
  const input = {
    repair_version: TARGETED_REPAIR_VERSION,
    segment_id: 's0',
    source: '获得 3 个声骸。',
    target: 'Obtain Echoes.',
    direction: 'en',
    edit: {
      target_span: { start: 7, end: 13, text: 'Echoes' },
      replacement: '3 Echoes',
    },
  };
  const repaired = 'Obtain 3 Echoes.';
  const validReply = async (overrides = {}) => ({
    request_id: 'req-repair',
    repair_version: TARGETED_REPAIR_VERSION,
    segment_id: 's0',
    repaired_target: repaired,
    target_revision_before: await revisionOf(input.target),
    target_revision_after: await revisionOf(repaired),
    term_effect: 'none',
    structure_delta: { resolved_rules: ['number_missing'], introduced_rules: [] },
    attribution_cleared: false,
    safe_to_apply: true,
    ...overrides,
  });

  await withPool(async (DB, environment) => {
    const answer = await validReply();
    const up = upstream({ reply: () => json(answer) });
    const parsed = await parseTargetedRepairPreviewRequest(new Request('https://site.test/api/reviews/repair-preview', {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(input),
    }));
    assert.equal(parsed.ok, true);
    const response = await proxyTargetedRepairPreviewRequest({ environment, input: parsed.input, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), answer);
    assert.equal(reviewsUsed(DB), 1);
  });

  // Inconsistent safe_to_apply or forged revision hash fails closed with upstream_schema_mismatch.
  for (const badOverride of [
    { safe_to_apply: false },
    { target_revision_after: '0'.repeat(64) },
    { repaired_target: 'Obtain 4 Echoes.' },
  ]) {
    await withPool(async (_, environment) => {
      const answer = await validReply(badOverride);
      const up = upstream({ reply: () => json(answer) });
      const response = await proxyTargetedRepairPreviewRequest({ environment, input, fetchImpl: up.fetchImpl });
      assert.equal(response.status, 502);
      assert.equal((await response.json()).reason, 'upstream_schema_mismatch');
    });
  }

  // Core documents 422 + invalid_request on repair-preview refusal; BFF projects it rather than returning 502.
  await withPool(async (_, environment) => {
    const up = upstream({
      reply: () => json({ error: { code: 'invalid_request', message: 'span mismatch' }, request_id: 'req-stale' }, 422),
    });
    const response = await proxyTargetedRepairPreviewRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 400);
    assert.deepEqual(await response.json(), { status: 'unavailable', reason: 'invalid_request', request_id: 'req-stale' });
  });

  // Missing capability does not hit upstream or charge quota.
  await withPool(async (DB, environment) => {
    const up = upstream({ capabilities: [], reply: () => json({}) });
    const response = await proxyTargetedRepairPreviewRequest({ environment, input, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 503);
    assert.equal((await response.json()).reason, 'targeted_repair_unavailable');
    assert.equal(up.count('v1/reviews/repair-preview'), 0);
    assert.equal(reviewsUsed(DB), 0);
  });

  // Stale span text or oversized replacement is refused locally as site_invalid_request.
  for (const bad of [
    { ...input, edit: { target_span: { start: 7, end: 13, text: 'Wrong!' }, replacement: '3 Echoes' } },
    { ...input, edit: { target_span: { start: 7, end: 13, text: 'Echoes' }, replacement: 'x'.repeat(241) } },
  ]) {
    const parsed = await parseTargetedRepairPreviewRequest(new Request('https://site.test/api/reviews/repair-preview', {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(bad),
    }));
    assert.equal(parsed.ok, false);
    assert.equal((await parsed.response.json()).reason, 'site_invalid_request');
  }
});

test('targeted review degrades cleanly without capability and prioritizes flagged segments by urgency', () => {
  assert.equal(hasTargetedReviewCapability(null), false);
  assert.equal(hasTargetedReviewCapability(['structure-check-v1']), false);
  assert.equal(hasTargetedReviewCapability([CAPABILITY_TARGETED_REVIEW]), true);
  assert.equal(hasTargetedRepairCapability(['structure-check-v1']), false);
  assert.equal(hasTargetedRepairCapability([CAPABILITY_TARGETED_REPAIR]), true);

  const pad = (prefix, fill) => `${prefix}${fill.repeat(1000)}`;
  const draft = {
    source: `${pad('今汐来了。', '文')}\n\n${pad('获得 3 个声骸。', '记')}\n\n${pad('不要回头。', '字')}`,
    target: `${pad('Jinhsi arrives.', 'a')}\n\n${pad('Obtain Echoes.', 'b')}\n\n${pad('Look back.', 'c')}`,
    direction: 'en',
    alignments: null,
  };
  const plan = targetedReviewPlan(draft);
  assert.equal(plan.items.length, 3);
  assert.equal(plan.batches.length, 1);

  const state = {
    ...emptyTargetedReview(),
    phase: 'done',
    draft,
    results: {
      s0: null,
      s2: { priority: 3, reasons: ['negation_polarity'] },
      s1: { priority: 1, reasons: ['structure'] },
    },
  };
  const { flagged, checked, unchecked } = prioritizeTargetedSegments(draft, state);
  assert.equal(checked, 3);
  assert.equal(unchecked, 0);
  assert.deepEqual(flagged.map(f => f.index), [1, 2]);
  assert.deepEqual(focusedTermOrder([0, 1, 2], flagged), [1, 2]);
});

test('a preview is read only and rejects a late answer after a direction change', async () => {
  const draft = { source: '获得 3 个声骸。', target: 'Obtain Echoes.', direction: 'en', alignments: null };
  const targetSpan = { start: 7, end: 13, text: 'Echoes' };
  const built = buildRepairPreviewRequest(draft, 0, targetSpan, '3 Echoes');
  assert.equal(built.ok, true);

  assert.equal(buildRepairPreviewRequest(draft, 0, { ...targetSpan, text: 'Echo' }, '3 Echoes').ok, false);
  const calls = [];
  const doc = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TARGETED_REPAIR],
    post: async (path, body) => {
      calls.push({ path, body });
      return {
        response: json({}),
        value: {
          request_id: 'req-live',
          repair_version: TARGETED_REPAIR_VERSION,
          segment_id: 's0',
          repaired_target: 'Obtain 3 Echoes.',
          target_revision_before: await revisionOf('Obtain Echoes.'),
          target_revision_after: await revisionOf('Obtain 3 Echoes.'),
          term_effect: 'none',
          structure_delta: { resolved_rules: ['number_missing'], introduced_rules: [] },
          attribution_cleared: false,
          safe_to_apply: true,
        },
      };
    },
  });
  doc.edit(draft);
  const previewOut = await doc.previewTargetedRepair({ segmentIndex: 0, targetSpan, replacement: '3 Echoes' });
  assert.equal(previewOut.ok, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/reviews/repair-preview');
  assert.equal(doc.getSnapshot().draft.target, 'Obtain Echoes.', 'preview must not mutate the editor buffer');

  const late = doc.previewTargetedRepair({ segmentIndex: 0, targetSpan, replacement: '3 Echoes' });
  doc.setDirection('zh');
  assert.deepEqual(await late, { ok: false, reason: 'stale' });
  assert.equal(doc.getSnapshot().draft.target, draft.target);
  doc.dispose();
});

test('a copied paragraph is unchecked until a resume scans only that occurrence', async () => {
  const calls = [];
  const doc = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TARGETED_REVIEW],
    post: async (path, body) => {
      assert.equal(path, '/api/reviews/targets');
      calls.push(body.segments.map(s => s.segment_id));
      return { response: json({}), value: {
        request_id: 'scan', targets_version: body.targets_version, segments_checked: body.segments.length,
        reasons: [...TARGETED_REVIEW_REASONS], targets: calls.length > 1 ? [] : [
          { index: 0, segment_id: body.segments[0].segment_id, priority: 1, reasons: ['structure'] },
        ],
      } };
    },
  });
  const p = { source: '今汐。' + '文'.repeat(1065), target: 'Jinhsi.' + 'x'.repeat(1035) };
  const draft = { source: [p.source, p.source].join('\n\n'), target: [p.target, p.target].join('\n\n'), direction: 'en', alignments: null };
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null });
  const summary = () => prioritizeTargetedSegments(doc.getSnapshot().draft, doc.getSnapshot().targetedReview);
  const scan = () => doc.runTargetedReview(targetedReviewPlan(doc.getSnapshot().draft, summary()));
  const pending = scan();
  for (const side of ['source', 'target']) {
    const base = draft[side], insert = p[side] + '\n\n';
    doc.editText(side, insert + base, {
      typed: { base, ranges: [{ from: 0, to: 0, insert }], pasted: true },
      range: { beforeRevision: doc.getSnapshot()[side + 'Revision'], fromUtf16: 0, oldToUtf16: 0, newToUtf16: insert.length },
    });
  }
  await pending;
  assert.deepEqual(summary().flagged.map(f => f.index), [1]);
  assert.equal(summary().checked, 2);
  assert.equal(summary().unchecked, 1);
  await scan();
  assert.deepEqual(calls, [['s0', 's1'], ['s0']]);
  assert.equal(summary().checked, 3);
  assert.deepEqual(summary().flagged.map(f => f.index), [1]);
  doc.setDirection('zh');
  assert.equal(summary().unchecked, 3);
  doc.dispose();
});

test('batch budgets count exact UTF-8 bytes, including quotes, escapes and commas', () => {
  const items = ['鸣潮', '雪"📝', '\t\\'].map((source, i) => ({ id: String(i), source, target: '\n' }));
  const size = n => Buffer.byteLength(JSON.stringify(targetedReviewBatches(items.slice(0, n), 'zh').batches[0]));
  assert.deepEqual(targetedReviewBatches(items, 'zh', size(3)).batches.map(b => b.segments.length), [3]);
  assert.deepEqual(targetedReviewBatches(items, 'zh', size(3) - 1).batches.map(b => b.segments.length), [2, 1]);
  assert.deepEqual(targetedReviewBatches(items.slice(0, 1), 'zh', size(1) - 1).skipped, ['0']);
});
