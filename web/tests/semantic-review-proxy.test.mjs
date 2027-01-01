import assert from 'node:assert/strict';
import test from 'node:test';
import { lookupCapabilities, proxyCapabilitiesRequest, proxySemanticReviewRequest } from '../lib/wuwaterm-proxy.js';
import { applySemanticSuggestion } from '../lib/semantic-review.js';
import { fixtureEnvironment } from './helpers/pool-fixture.mjs';
import { core, json, withPool } from './helpers/bff.mjs';
import { semanticResponse } from './helpers/semantic-fixture.mjs';

const SEM = 'semantic-review-v1';
const input = { source: '今汐', target: 'Jinhsi', direction: 'en', review_version: SEM, explain_language: 'zh' };
const precedent = { surface: '今汐', choice: 'official_pair', rendering: 'Jinhsi', snippet: '今汐来了', anchor: { segment_index: 0, source_start: 0, source_end: 2 }, scope: 'occurrence' };
const upstream = ({ semantic } = {}) => core([SEM], () => json(semantic));
const reportFor = (request, end) => semanticResponse(request, [
  { category: 'meaning_shift', source: null, target: [0, end], confidence: 'high' },
]);
const reason = async (response) => (await response.json()).reason;

test('missing or malformed capabilities fail closed', async () => {
  const old = await proxyCapabilitiesRequest({ environment: fixtureEnvironment(null), fetchImpl: async () => new Response('no', { status: 404 }) });
  assert.equal(old.status, 502);
  assert.equal(await reason(old), 'upstream_not_found');
  const bad = await proxyCapabilitiesRequest({ environment: fixtureEnvironment(null), fetchImpl: async () => json({ api_version: 'v1', request_id: 'req', capabilities: 'all' }) });
  assert.equal(bad.status, 502);
  assert.equal(await reason(bad), 'upstream_schema_mismatch');
  const down = await proxyCapabilitiesRequest({ environment: {}, fetchImpl: upstream().fetchImpl });
  assert.equal(await reason(down), 'site_not_configured');
});

test('capabilities are cached per environment: successes for 300 s, failures for 30 s', async () => {
  const environment = fixtureEnvironment(null);
  const up = upstream();
  let clock = 1_000_000;
  const ask = () => lookupCapabilities({ environment, fetchImpl: up.fetchImpl, now: () => clock });
  await ask(); await ask();
  assert.equal(up.count('v1/capabilities'), 1);
  clock += 299_000; await ask();
  assert.equal(up.count('v1/capabilities'), 1);
  clock += 2_000; await ask();
  assert.equal(up.count('v1/capabilities'), 2);

  const failing = fixtureEnvironment(null);
  let calls = 0;
  const denied = () => lookupCapabilities({ environment: failing, now: () => clock, fetchImpl: async () => {
    calls++;
    return json({ error: { code: 'rate_limited', message: 'slow down' }, request_id: 'req-429' }, 429);
  } });
  assert.equal((await denied()).response.status, 429);
  assert.equal((await denied()).response.status, 429);
  assert.equal(calls, 1);
  clock += 31_000; await denied();
  assert.equal(calls, 2);
});

test('a failed capability lookup refuses semantic review without charging', async () => {
  await withPool(async (DB, environment) => {
    const response = await proxySemanticReviewRequest({ environment, input, fetchImpl: async () => json({ error: { code: 'unauthorized', message: 'no' }, request_id: 'req-401' }, 401) });
    assert.equal(response.status, 401);
    assert.equal(DB.count(), 0);
  });
});

test('a listed semantic review is admitted once as a translation, charged the longer side in scalars, and forwarded byte for byte', async () => {
  await withPool(async (DB, environment) => {
    const full = { ...input, target: 'Jinhsi ' + '😀'.repeat(10), context: { before: { source: 'a', target: 'b' } }, precedents: [precedent] };
    const report = await reportFor(full, 6);
    const up = upstream({ semantic: report });
    const response = await proxySemanticReviewRequest({ environment, input: full, fetchImpl: up.fetchImpl });
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), report);
    assert.deepEqual(up.calls.find(call => call.path === 'v1/semantic-reviews').body, full);
    const row = DB.row();
    assert.equal(row.translation_used, 1);
    assert.equal(row.character_used, 17);
    assert.equal(row.review_used, 0);
  });
});

test('invalid semantic requests are rejected before any lookup, admission or upstream call', async () => {
  const many = Array.from({ length: 13 }, () => precedent);
  const bad = [
    { ...input, extra: true }, { source: input.source, target: input.target, direction: 'en', review_version: SEM },
    { ...input, source: '  ' }, { ...input, target: '😀'.repeat(2001) }, { ...input, precedents: many },
    { ...input, precedents: [{ ...precedent, choice: 'not_a_term' }] },
    { ...input, context: { before: { source: 'a', target: 'b' }, extra: 1 } },
    { ...input, review_version: 'review-v2' }, null,
  ];
  for (const value of bad) {
    await withPool(async (DB, environment) => {
      const up = upstream();
      const response = await proxySemanticReviewRequest({ environment, input: value, fetchImpl: up.fetchImpl });
      assert.equal(response.status, 400);
      assert.equal(await reason(response), 'site_invalid_request');
      assert.equal(DB.count(), 0);
      assert.equal(up.calls.length, 0);
    });
  }
});

test('the translation switch also closes semantic review, with no semantic upstream call', async () => {
  await withPool(async (DB, environment) => {
    const up = upstream({ semantic: await semanticResponse(input, []) });
    const response = await proxySemanticReviewRequest({ environment: { ...environment, WUWATERM_TRANSLATION_ENABLED: 'false' }, input, fetchImpl: up.fetchImpl });
    assert.equal(await reason(response), 'translation_disabled');
    assert.equal(up.count('v1/semantic-reviews'), 0);
    assert.equal(DB.row()?.translation_used ?? 0, 0);
  });
});

test('a response for other texts, a forged id or a wrong excerpt is an upstream_schema_mismatch', async () => {
  const good = () => reportFor(input, 3);
  const tamper = [
    r => { r.source_revision = '0'.repeat(64); },
    r => { r.target_revision = '0'.repeat(64); },
    r => { r.issues[0].id = 'f'.repeat(32); },
    r => { r.issues[0].target_excerpt = 'Jin '; },
    r => { r.issues[0].target_span.text = 'Xyz'; },
  ];
  for (const mutate of tamper) {
    await withPool(async (_DB, environment) => {
      const report = await good();
      mutate(report);
      const response = await proxySemanticReviewRequest({ environment, input, fetchImpl: upstream({ semantic: report }).fetchImpl });
      assert.equal(response.status, 502);
      assert.equal(await reason(response), 'upstream_schema_mismatch');
    });
  }
});

test('a truncated suggestion span can never be adopted: BFF rejects it and the guard refuses it', async () => {
  const target = 'a'.repeat(300);
  const replacement = 'b'.repeat(240);
  const long = { ...input, target };
  const suggestion = text => ({ target_span: { start: 0, end: 300, text }, replacement, term_effect: 'none' });
  const truncated = suggestion(target.slice(0, 200));
  for (const draft of [truncated, suggestion(target)]) {
    await withPool(async (_DB, environment) => {
      const report = await reportFor(long, 300);
      report.issues[0].suggestion = draft;
      const response = await proxySemanticReviewRequest({ environment, input: long, fetchImpl: upstream({ semantic: report }).fetchImpl });
      assert.equal(response.status, 502);
      assert.equal(await reason(response), 'upstream_schema_mismatch');
    });
  }
  const issue = { suggestion: truncated, suggestion_withheld: null };
  const refused = applySemanticSuggestion({ target, issue, offset: 0 });
  assert.deepEqual(refused, { error: 'needs_reconfirmation' });
  assert.equal(refused.target, undefined);
  const withheld = applySemanticSuggestion({ target, issue: { ...issue, suggestion: null, suggestion_withheld: 'span_too_long' }, offset: 0 });
  assert.deepEqual(withheld, { error: 'suggestion_unavailable' });
  const valid = applySemanticSuggestion({ target, offset: 0, issue: { suggestion: { target_span: { start: 0, end: 200, text: target.slice(0, 200) }, replacement, term_effect: 'none' }, suggestion_withheld: null } });
  assert.equal(Array.from(valid.target).length, 340);
  assert.equal(valid.target, replacement + 'a'.repeat(100));
  assert.deepEqual(valid.span, { start: 0, end: 240, text: replacement });
});
