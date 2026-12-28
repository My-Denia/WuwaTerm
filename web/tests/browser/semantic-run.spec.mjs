import { test, expect } from '@playwright/test';
import { serializeWorkfile } from '../../lib/manuscript.js';
import { openReview } from '../helpers/editor.mjs';
import { S, SE, fill, busy, failure, openWorkbench, switchTo, fillPair, longPair, zhParagraph, enParagraph, TRIO, trioResponse, semanticResponse } from '../helpers/semantic-routes.mjs';

const status = page => page.locator('.run-phase');
const progress = page => page.locator('.segment-progress');
const start = page => page.getByRole('button', { name: S.start, exact: true });

test('a semantic result finishing its document hashes cannot enter a newly opened identical manuscript', async ({ page }) => {
  const pair = {
    source: TRIO.source + zhParagraph(1) + '\n\n' + zhParagraph(2),
    target: TRIO.target + enParagraph(1) + '\n\n' + enParagraph(2),
  };
  const rec = await openWorkbench(page, { respond: trioResponse() });
  const gate = rec.gate(1);
  await fillPair(page, pair.source, pair.target);
  await start(page).click();
  await expect.poll(() => rec.semantic.length).toBe(1);
  expect(rec.semantic[0].source).not.toBe(pair.source);
  expect(rec.semantic[0].target).not.toBe(pair.target);
  // Empty reports no longer need document revisions. Hold only the full
  // manuscript digests needed to record decisions on real suggestions.
  await page.evaluate(({ source, target }) => {
    const original = crypto.subtle.digest.bind(crypto.subtle);
    const pending = new Set([source, target]);
    window.__digestReleases = [];
    crypto.subtle.digest = (algorithm, data) => {
      if (pending.size && pending.delete(new TextDecoder().decode(data))) {
        return new Promise((resolve, reject) => window.__digestReleases.push(() => original(algorithm, data).then(resolve, reject)));
      }
      return original(algorithm, data);
    };
  }, pair);
  gate.release();
  await expect.poll(() => page.evaluate(() => window.__digestReleases.length)).toBe(2);
  const file = serializeWorkfile({ ...pair, direction: 'en', alignments: null, choices: [], history: [] });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'same-text.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expect(page.locator('.notice-state')).toContainText('稿件已打开');
  await page.evaluate(() => Promise.all(window.__digestReleases.splice(0).map(release => release())));
  await openReview(page);
  await expect(page.locator('.segment-chip')).toHaveCount(2);
  await expect(page.locator('.segment-chip').filter({ hasText: S.segReviewed })).toHaveCount(0);
  await expect(page.locator('.semantic-item')).toHaveCount(0);
  expect(rec.semantic).toHaveLength(1);
});

test('an obsolete not-reviewed result cannot fail a new run for the same manuscript text', async ({ page }) => {
  await page.addInitScript(() => {
    const original = crypto.subtle.digest.bind(crypto.subtle);
    window.__holdDigest = false;
    window.__releaseDigest = null;
    crypto.subtle.digest = (algorithm, data) => {
      if (window.__holdDigest && !window.__releaseDigest) {
        return new Promise((resolve, reject) => { window.__releaseDigest = () => original(algorithm, data).then(resolve, reject); });
      }
      return original(algorithm, data);
    };
  });
  const rec = await openWorkbench(page, { respond: (request, call) => call === 1
    ? semanticResponse(request, [], { status: 'not_reviewed', status_reason: 'invalid_model_output', checked: [] })
    : semanticResponse(request, []) });
  const oldResponse = rec.gate(1);
  const newResponse = rec.gate(2);
  try {
    await fillPair(page, TRIO.source, TRIO.target);
    await start(page).click();
    await expect.poll(() => rec.semantic.length).toBe(1);
    await page.evaluate(() => { window.__holdDigest = true; });
    oldResponse.release();
    await expect.poll(() => page.evaluate(() => window.__releaseDigest !== null)).toBe(true);
    const file = serializeWorkfile({ ...TRIO, direction: 'en', alignments: null, choices: [], history: [] });
    await page.getByLabel('选择稿件文件').setInputFiles({ name: 'same-text.json', mimeType: 'application/json', buffer: Buffer.from(file) });
    await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
    await expect(page.locator('.notice-state')).toContainText('稿件已打开');
    await openReview(page);
    await start(page).click();
    await expect.poll(() => rec.semantic.length).toBe(2);
    await page.evaluate(() => { window.__holdDigest = false; window.__releaseDigest(); });
    await page.waitForTimeout(150);
    await expect(status(page)).toHaveAttribute('data-run-state', 'running');
  } finally {
    newResponse.release();
  }
  await expect(status(page)).toHaveAttribute('data-run-state', 'done');
  await expect(page.locator('.segment-chip').first()).toContainText(S.segReviewed);
});

test('the two tracks keep deterministic terms apart from model issues', async ({ page }) => {
  await openWorkbench(page, { respond: trioResponse() });
  await expect(page.getByRole('heading', { name: S.termTrackTitle })).toBeVisible();
  await expect(page.getByRole('heading', { name: S.semanticTrackTitle })).toBeVisible();
  await expect(page.locator('.semantic-track .track-note')).toContainText('可能有误');
  await expect(page.locator('.semantic-track h3')).toContainText(S.experimental);
  await expect(page.locator('.semantic-track .track-note')).toContainText('模型给出');
  await fillPair(page, TRIO.source, TRIO.target);
  await start(page).click();
  await expect(page.locator('.semantic-item')).toHaveCount(3);
  await expect(page.locator('.term-track .term-result')).toHaveCount(0);
});

test('a long manuscript is reviewed one segment at a time with only the previous segment as context', async ({ page }) => {
  const { source, target } = longPair(6);
  const rec = await openWorkbench(page, { delayMs: 120 });
  await fillPair(page, source, target);
  await expect(page.locator('.segment-chip')).toHaveCount(6);
  await start(page).click();
  await expect(progress(page)).toContainText(fill(S.progress, { done: 6, total: 6 }), { timeout: 30_000 });
  await expect(status(page)).toHaveText(S.phaseDone);
  expect(rec.semantic).toHaveLength(6);
  expect(rec.maxInflight).toBe(1);
  rec.semantic.forEach((body, i) => {
    expect(Array.from(body.source).length).toBeLessThanOrEqual(1800);
    expect(Array.from(body.target).length).toBeLessThanOrEqual(1800);
    expect(body.source).toBe(zhParagraph(i + 1));
    expect(body.target).toBe(enParagraph(i + 1));
    expect(body.explain_language).toBe('zh');
    if (i === 0) expect(body.context).toBeUndefined();
    else {
      expect(body.context.before.source).toContain(`第${i}段`);
      expect(body.context.before.target).toContain(`Paragraph ${i} `);
    }
  });
  await expect(page.locator('.segment-chip').first()).toContainText(S.segReviewed);
});

test('explain_language follows the interface language', async ({ page }) => {
  const rec = await openWorkbench(page, { respond: trioResponse() });
  await switchTo(page, 'English');
  await fillPair(page, TRIO.source, TRIO.target);
  await page.getByRole('button', { name: SE.start, exact: true }).click();
  await expect(page.locator('.semantic-item')).toHaveCount(3);
  expect(rec.semantic).toHaveLength(1);
  expect(rec.semantic[0].explain_language).toBe('en');
});

test('pause stops after the request in flight and continue finishes the rest', async ({ page }) => {
  const { source, target } = longPair(6);
  const rec = await openWorkbench(page);
  const hold = rec.gate(2);
  await fillPair(page, source, target);
  await start(page).click();
  await expect.poll(() => rec.semantic.length).toBe(2);
  await page.getByRole('button', { name: S.pause, exact: true }).click();
  hold.release();
  await expect(status(page)).toHaveText(fill(S.phasePaused, { done: 2, total: 6 }));
  await page.waitForTimeout(600);
  expect(rec.semantic).toHaveLength(2);
  await page.getByRole('button', { name: S.resume, exact: true }).click();
  await expect(progress(page)).toContainText(fill(S.progress, { done: 6, total: 6 }), { timeout: 30_000 });
  expect(rec.semantic).toHaveLength(6);
  expect(rec.maxInflight).toBe(1);
});

test('a rate-limited public site makes the run wait and then continue on its own', async ({ page }) => {
  const { source, target } = longPair(3);
  const rec = await openWorkbench(page, { failures: { 2: busy() } });
  await fillPair(page, source, target);
  await start(page).click();
  await expect(status(page)).toContainText('公共站正在限流，请等待约');
  expect(rec.semantic).toHaveLength(2);
  await expect(progress(page)).toContainText(fill(S.progress, { done: 3, total: 3 }), { timeout: 30_000 });
  // The limited segment is sent again, not skipped.
  expect(rec.semantic).toHaveLength(4);
  expect(rec.semantic[2].source).toBe(rec.semantic[1].source);
  expect(rec.maxInflight).toBe(1);
});

test('an upstream rate limit was already charged: the run stops there and nothing is resent until the user continues', async ({ page }) => {
  const { source, target } = longPair(3);
  const rec = await openWorkbench(page, { failures: { 2: failure(429, 'upstream_rate_limited') } });
  await fillPair(page, source, target);
  await start(page).click();
  await expect(status(page)).toContainText(fill(S.phaseStopped, { reason: '' }).trim());
  // No timer resends it: the count stays at the charged request.
  await page.waitForTimeout(2_500);
  expect(rec.semantic).toHaveLength(2);
  await page.getByRole('button', { name: S.resume, exact: true }).click();
  await expect(progress(page)).toContainText(fill(S.progress, { done: 3, total: 3 }), { timeout: 30_000 });
  expect(rec.semantic).toHaveLength(4);
  expect(rec.semantic[2].source).toBe(rec.semantic[1].source);
});

// Product bug: `now` is set once at mount and only refreshed by the 1s timer, so the
// first rendering of the wait line counts down from the page's mount time, not from now.
test('the wait line never shows more seconds than retry_after_seconds', async ({ page }) => {
  const { source, target } = longPair(3);
  await openWorkbench(page, { failures: { 2: busy() } });
  await fillPair(page, source, target);
  await start(page).click();
  await expect(status(page)).toContainText('公共站正在限流，请等待约');
  const seconds = Number(/约 (\d+) 秒/.exec(await status(page).innerText())?.[1]);
  expect(seconds).toBeLessThanOrEqual(5);
});

test('an exhausted daily quota pauses the run, keeps finished segments and sends nothing more', async ({ page }) => {
  const { source, target } = longPair(4);
  const rec = await openWorkbench(page, { failures: { 2: failure(503, 'translation_pool_exhausted') } });
  await fillPair(page, source, target);
  await start(page).click();
  await expect(status(page)).toContainText('今日额度用完');
  await expect(status(page)).toContainText(fill(S.phaseQuota, { done: 1, total: 4 }));
  await page.waitForTimeout(600);
  expect(rec.semantic).toHaveLength(2);
  await expect(progress(page)).toContainText(fill(S.progress, { done: 1, total: 4 }));
  await expect(page.getByRole('button', { name: S.resume, exact: true })).toBeVisible();
});

test('a failed segment is retried alone from the segment list', async ({ page }) => {
  const { source, target } = longPair(4);
  const rec = await openWorkbench(page, { failures: { 2: failure(502, 'upstream_network_error') } });
  await fillPair(page, source, target);
  await start(page).click();
  await expect(progress(page)).toContainText(fill(S.progress, { done: 3, total: 4 }), { timeout: 30_000 });
  await expect(progress(page)).toContainText(fill(S.progressFailed, { n: 1 }));
  // Folded by hand, a list stays folded when its tab comes back; a further result unfolds it again.
  const parts = page.locator('.segment-panel > details');
  const suggestions = page.locator('details.semantic-track');
  await page.evaluate(() => window.__unfoldReview.disconnect());
  await suggestions.locator('> summary').click();
  await parts.locator('> summary').click();
  await page.locator('[data-inspector-tab="terms"]').click();
  await page.locator('[data-inspector-tab="review"]').click();
  await expect(parts).not.toHaveAttribute('open', '');
  await expect(suggestions).not.toHaveAttribute('open', '');
  await parts.locator('> summary').click();
  const failed = page.locator('.segment-chip').nth(1);
  await expect(failed).toContainText(S.segFailed);
  expect(rec.semantic).toHaveLength(4);
  await failed.getByRole('button', { name: S.segRetry, exact: true }).click();
  await expect(failed).toContainText(S.segReviewed);
  await expect(suggestions).toHaveAttribute('open', '');
  expect(rec.semantic).toHaveLength(5);
  expect(rec.semantic[4].source).toBe(zhParagraph(2));
  expect(rec.semantic[4].target).toBe(enParagraph(2));
});

test('two segments in a row failing the same way stops the run', async ({ page }) => {
  const { source, target } = longPair(5);
  const rec = await openWorkbench(page, { failures: { 2: failure(502, 'upstream_network_error'), 3: failure(502, 'upstream_network_error') } });
  await fillPair(page, source, target);
  await start(page).click();
  await expect(status(page)).toContainText(S.stopRepeated);
  await page.waitForTimeout(600);
  expect(rec.semantic).toHaveLength(3);
});
