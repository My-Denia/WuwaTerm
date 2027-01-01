import { openReviewPage, reviewPool } from '../helpers/review-page.mjs';
import { openPairs, lane, fillEditor } from '../helpers/editor.mjs';
import { test, expect } from '@playwright/test';
import { BASE, fillPair, switchTo, openManuscript, revealAction } from '../helpers/semantic-routes.mjs';

const SOURCE = '今汐。';
const TARGET = 'Jinhsi.';

const ZH_FULL = '今日还剩 60 / 60 次检查（全站共用）。';
const ZH_EMPTY = '今日还剩 0 / 60 次检查（全站共用）。';
const EN_FULL = '60 / 60 shared checks left today.';
const EN_EMPTY = '0 / 60 shared checks left today.';

// The full allowance rows live in the runtime drawer; the status line shows the same snapshot in short form.
async function cellStrongText(page, label) {
  const cells = page.locator('.drawer-pool > div');
  const count = await cells.count();
  for (let i = 0; i < count; i += 1) {
    const cell = cells.nth(i);
    const labelText = await cell.locator('dt').first().textContent();
    if (labelText === label) return cell.locator('dd').first().evaluate(node => node.textContent);
  }
  return null;
}

async function exactText(locator) {
  return locator.evaluate(node => node.textContent);
}

test('first-run shows a full shared review allowance in Chinese and English', async ({ page }) => {
  await openReviewPage(page, { pool: () => reviewPool(60), allowReview: false });
  await expect.poll(async () => cellStrongText(page, '今日检查'), { timeout: 30_000 }).toBe('60 / 60 次');
  expect(await cellStrongText(page, '今日术语查询')).toBe('100 / 100 次');
  await openManuscript(page);
  await fillPair(page, SOURCE, TARGET);
  await expect.poll(async () => exactText(page.locator('.review-quota p').first())).toBe(ZH_FULL);
  await expect(page.locator('body')).toContainText('UTC 00:00（北京时间 08:00）重置。');
  await expect(page.getByRole('button', { name: '检查术语', exact: true })).toBeEnabled();

  await switchTo(page, 'English');
  expect(await cellStrongText(page, 'Checks today')).toBe('60 / 60');
  expect(await exactText(page.locator('.review-quota p').first())).toBe(EN_FULL);
  await expect(page.locator('body')).toContainText('Resets at 00:00 UTC (08:00 Beijing).');
  await expect(page.getByRole('button', { name: 'Check terms', exact: true })).toBeEnabled();
});

test('a full review quota disables the two admission buttons and leaves local actions usable', async ({ page }) => {
  const { reviews } = await openReviewPage(page, { pool: () => reviewPool(0) });
  await expect.poll(async () => cellStrongText(page, '今日检查'), { timeout: 30_000 }).toBe('0 / 60 次');
  await openManuscript(page);
  await fillPair(page, SOURCE, TARGET);
  await expect.poll(async () => exactText(page.locator('.review-quota p').first())).toBe(ZH_EMPTY);
  await expect(page.locator('.review-quota')).toContainText('今日检查额度已用完');
  const check = page.getByRole('button', { name: '检查术语', exact: true });
  await revealAction(page, '仅获取新依据');
  const fresh = page.getByRole('button', { name: '仅获取新依据', exact: true });
  await expect(check).toBeDisabled();
  await expect(fresh).toBeDisabled();
  const leaked = page.waitForRequest(request => new URL(request.url()).pathname === '/api/reviews', { timeout: 1_000 }).then(() => true, () => false);
  await check.click({ force: true });
  await fresh.click({ force: true });
  expect(await leaked).toBe(false);
  expect(reviews).toHaveLength(0);

  for (const name of ['保存稿件', '导入稿件', '导出译文', '导出当前结果', '导出 Markdown 报告']) {
    await revealAction(page, name);
    await expect(page.getByRole('button', { name, exact: true })).toBeEnabled();
  }
  await fillEditor(page, '#review-source', '今汐在。');
  await expect(page.getByRole('button', { name: '撤销修订', exact: true })).toBeEnabled();
  await openPairs(page);
  await lane(page, 'source').first().click();
  await expect(page.getByRole('button', { name: '跳过选段', exact: true })).toBeEnabled();

  await switchTo(page, 'English');
  expect(await cellStrongText(page, 'Checks today')).toBe('0 / 60');
  expect(await exactText(page.locator('.review-quota p').first())).toBe(EN_EMPTY);
  await expect(page.getByRole('button', { name: 'Check terms', exact: true })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Fetch fresh basis only', exact: true })).toBeDisabled();
});

test('adopt and not-term stay available after a check once the snapshot reaches zero', async ({ page }) => {
  let remaining = 60;
  await openReviewPage(page, { pool: () => reviewPool(remaining) });
  await expect.poll(async () => cellStrongText(page, '今日检查'), { timeout: 30_000 }).toBe('60 / 60 次');
  await openManuscript(page);
  await fillPair(page, SOURCE, TARGET);
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await page.getByRole('button', { name: /^全部 \d+$/ }).click();
  await expect(page.getByRole('button', { name: '采用此官方词对', exact: true }).first()).toBeEnabled();
  remaining = 0;
  await page.getByRole('button', { name: '刷新', exact: true }).click();
  await expect.poll(async () => cellStrongText(page, '今日检查')).toBe('0 / 60 次');
  await expect.poll(async () => exactText(page.locator('.review-quota p').first())).toBe(ZH_EMPTY);
  await expect(page.getByRole('button', { name: '采用此官方词对', exact: true }).first()).toBeEnabled();
  await expect(page.getByRole('button', { name: '这里不是术语', exact: true }).first()).toBeEnabled();
});

test('a 200 pool response without reviews is an incomplete snapshot and does not disable review', async ({ page }) => {
  const incomplete = reviewPool(60);
  delete incomplete.reviews;
  incomplete.translations = { used: 0, limit: 60, remaining: 60 };
  await openReviewPage(page, { pool: () => incomplete, allowReview: false });
  await expect(page.locator('.pool-strip')).toContainText('额度状态暂不可用', { timeout: 30_000 });
  await openManuscript(page);
  await expect(page.locator('.review-quota')).toContainText('额度状态暂不可用');
  await expect(page.locator('.drawer-pool')).toHaveCount(0);
  const body = await page.locator('body').evaluate(node => node.textContent ?? '');
  expect(body.includes('60 / 60')).toBe(false);
  await fillPair(page, SOURCE, TARGET);
  await expect(page.getByRole('button', { name: '检查术语', exact: true })).toBeEnabled();
});

test('limits explains the independent review quota and does not read the live pool', async ({ page }) => {
  let poolCalls = 0;
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: [], request_id: 'synthetic' } });
    if (path === '/api/pool') poolCalls += 1;
    return route.fulfill({ status: 200, json: {} });
  });
  await page.goto(BASE + '/limits');
  await expect(page.locator('body')).toContainText('检查另有独立的每日次数', { timeout: 30_000 });
  await expect(page.locator('body')).toContainText('首页共享额度显示的是剩余快照');
  await expect(page.locator('body')).toContainText('检查用尽不会关闭术语查询或翻译');
  expect(poolCalls).toBe(0);
  await switchTo(page, 'English');
  await expect(page.locator('body')).toContainText('Checks have their own daily count');
  await expect(page.locator('body')).toContainText('The home page shows that remaining amount as a snapshot');
  await expect(page.locator('body')).toContainText('Using up checks does not close term lookup');
  expect(poolCalls).toBe(0);
});
