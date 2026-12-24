import { test, expect } from '@playwright/test';
import { openMenu } from '../helpers/editor.mjs';
import { S, fill, openWorkbench, fillPair, longPair, TRIO, trioResponse, downloadFrom } from '../helpers/semantic-routes.mjs';

const WITHOUT = [
  ['an empty capability list', []],
  ['only document translation', ['document-translation-v1']],
  ['a 404 from an older service', 'not-found'],
  ['a network error', 'network-error'],
];

for (const [name, capabilities] of WITHOUT) {
  test.describe(`without semantic review: ${name}`, () => {
    test('the semantic track and its button are absent and term review works as before', async ({ page }) => {
      const rec = await openWorkbench(page, { capabilities });
      await fillPair(page, '今汐。\n声骸。', 'Jinhsi.\nEcho.');
      await expect(page.locator('.semantic-track')).toHaveCount(0);
      await expect(page.getByRole('button', { name: S.start, exact: true })).toHaveCount(0);
      await expect(page.getByText('AI 检查', { exact: false })).toHaveCount(0);
      // A short pair has no segment panel or long-manuscript tools.
      await expect(page.locator('.segment-panel')).toHaveCount(0);
      await expect(page.locator('.long-tools')).toHaveCount(0);
      await page.getByRole('button', { name: '检查术语', exact: true }).click();
      await page.getByRole('button', { name: '全部 2', exact: true }).click();
      await expect(page.locator('.review-findings .term-result')).toHaveCount(2);
      expect(rec.reviews).toHaveLength(1);
      expect(rec.semantic).toHaveLength(0);
    });
  });
}

test('a long manuscript keeps its segment panel, per-segment term check and manual split without semantic review', async ({ page }) => {
  const rec = await openWorkbench(page, { capabilities: ['document-translation-v1'] });
  const { source, target } = longPair(4);
  await fillPair(page, source, target);
  await expect(page.locator('.semantic-track')).toHaveCount(0);
  await expect(page.locator('.segment-chip')).toHaveCount(4);
  await expect(page.locator('.segment-chip').first()).toContainText(S.segTermPending);
  await page.getByRole('button', { name: fill(S.runTerm, { n: 4 }), exact: true }).click();
  await expect(page.locator('.segment-progress')).toContainText('术语已查 4/4 段', { timeout: 30_000 });
  await expect(page.locator('.segment-chip').first()).toContainText(S.segTermChecked);
  expect(rec.reviews).toHaveLength(4);
  expect(rec.semantic).toHaveLength(0);
  // manuscript-v3 SPEC "Writing": the finished per-segment term results are saved with the manuscript (they used to be
  // export-only), and they are also exported.
  const saved = JSON.parse((await downloadFrom(page, '保存稿件')).text);
  expect(saved.format).toBe('wuwaterm-manuscript-v8');
  expect(saved.segments.map(r => r.status)).toEqual(['done', 'done', 'done', 'done']);
  const result = JSON.parse((await downloadFrom(page, '导出当前结果')).text);
  expect(result.segment_term_reports.map(r => [r.segment, r.stale])).toEqual([[1, false], [2, false], [3, false], [4, false]]);
  expect(result.segment_term_reports.every(r => r.report.rule_version === 'review-v2')).toBe(true);
  const markdown = (await downloadFrom(page, '导出 Markdown 报告')).text;
  expect(markdown).toContain('逐段术语检查（4 段）');
  // The precedent option applies to translation too, so it shows with the document translation capability.
  await openMenu(page, 'tools-menu');
  await expect(page.getByLabel(S.precedents)).toBeVisible();
  // Manual splitting stays available.
  await fillPair(page, source, target.replace(/\n\n/g, '\n'));
  await expect(page.locator('.segment-chip').filter({ hasText: S.segManual })).toHaveCount(1);
  await page.getByRole('button', { name: S.linesEverywhere, exact: true }).click();
  await expect(page.locator('.segment-chip').filter({ hasText: S.segManual })).toHaveCount(0);
});

test.describe('390px phone viewport', () => {
  test.use({ viewport: { width: 390, height: 844 } });

  test('the issue list is an in-flow collapsible panel that opens and closes without fixed-bottom obstruction or horizontal scroll', async ({ page }, testInfo) => {
    await openWorkbench(page, { respond: trioResponse() });
    await fillPair(page, TRIO.source, TRIO.target);
    await page.getByRole('button', { name: S.start, exact: true }).click();
    await expect(page.locator('.semantic-item')).toHaveCount(3);
    const list = page.locator('.semantic-list');
    const toggle = list.locator('.drawer-toggle');
    const noOverflow = () => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
    await expect(toggle).toHaveText('疑点列表 · 3');
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    // In-flow collapsible panel (never position: fixed covering the editors on 390x844).
    const position = await list.evaluate(el => getComputedStyle(el).position);
    expect(position).not.toBe('fixed');
    const box = await list.boundingBox();
    await expect(list.locator('.semantic-items')).toBeHidden();
    expect(await noOverflow()).toBe(true);
    const closed = await page.screenshot({ path: testInfo.outputPath('semantic-drawer-closed.png') });
    await testInfo.attach('semantic-drawer-closed', { body: closed, contentType: 'image/png' });

    await toggle.click();
    await expect(toggle).toHaveText(S.listClose);
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    await expect(list.locator('.semantic-items')).toBeVisible();
    const opened = await list.boundingBox();
    expect(opened.height).toBeGreaterThan(box.height);
    expect(await noOverflow()).toBe(true);
    const open = await page.screenshot({ path: testInfo.outputPath('semantic-drawer-open.png') });
    await testInfo.attach('semantic-drawer-open', { body: open, contentType: 'image/png' });

    await toggle.click();
    await expect(toggle).toHaveText('疑点列表 · 3');
    await expect(list.locator('.semantic-items')).toBeHidden();
    expect(await noOverflow()).toBe(true);
  });
});
