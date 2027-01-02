import { lane, openPairs } from '../helpers/editor.mjs';
import { test, expect } from '@playwright/test';
import { expectEditorValue, fillEditor, readEditorSelection, openMoreLookups } from '../helpers/editor.mjs';
import { openManuscript, revealAction } from '../helpers/semantic-routes.mjs';
import { makeChoice, serializeWorkfile } from '../../lib/manuscript.js';
import { candidate, fixture, freshApiReport } from '../fixtures/manuscript.mjs';

const BASE = process.env.WUWATERM_BROWSER_URL ?? '';
const POOL = {
  status: 'available', translation_enabled: true,
  terms: { used: 0, limit: 100, remaining: 100 },
  translations: { used: 0, limit: 100, remaining: 100 },
  characters: { used: 0, limit: 10000, remaining: 10000 },
  reviews: { used: 0, limit: 60, remaining: 60 },
  reset_at: '2099-01-01T00:00:00Z',
};

function manuscriptFile() {
  const draft = fixture('今汐。', 'Jinhsi.', 'en');
  const choice = makeChoice({
    source: draft.source, direction: draft.direction, alignments: null,
    report: draft.report, finding: draft.report.findings[0], candidate,
  });
  const history = [{
    source: draft.source, target: draft.target, direction: draft.direction,
    alignments: null, report: draft.report, resolutions: [],
  }];
  return Buffer.from(serializeWorkfile({
    source: draft.source, target: draft.target, direction: draft.direction,
    alignments: null, choices: [choice], history,
  }));
}

async function open(page, reviews) {
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: [], request_id: 'synthetic' } });
    if (path === '/api/pool') return route.fulfill({ json: POOL });
    if (path === '/api/reviews' && reviews) return reviews(route);
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/');
  await openManuscript(page);
  await expect(page.locator('.review-quota')).toContainText('60', { timeout: 30_000 });
}

const state = page => page.locator('.manuscript-save-state');
const leaveDialog = page => page.getByRole('dialog', { name: '离开此页？' });

async function download(page, name) {
  await revealAction(page, name);
  const waiting = page.waitForEvent('download');
  await page.getByRole('button', { name, exact: true }).click();
  return waiting;
}

test('blank workbench opens privacy without a leave dialog', async ({ page }) => {
  await open(page);
  await expect(state(page)).toContainText('还没有需要保存的内容');
  await Promise.all([
    page.waitForURL(/\/privacy$/),
    page.getByRole('link', { name: '隐私说明' }).first().click(),
  ]);
  await expect(leaveDialog(page)).toHaveCount(0);
});

test('typed work stays when leaving is cancelled and goes when leaving is confirmed', async ({ page }) => {
  await open(page);
  await fillEditor(page, '#review-source', '只在此页。');
  await expect(state(page)).toContainText('内容只在此页');
  await expect(state(page)).not.toContainText('已保存本地稿件文件');
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  await expect(leaveDialog(page)).toHaveCount(0);
  await expect(page).toHaveURL(/\/$/);
  await expectEditorValue(page, '#review-source', '只在此页。');
  await page.getByRole('button', { name: 'English', exact: true }).click();
  await expect(state(page)).toContainText('only on this page');
  await expectEditorValue(page, '#review-source', '只在此页。');
  await page.getByRole('button', { name: '中文', exact: true }).click();
  await fillEditor(page, '#review-target', 'Jinhsi.');
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  const saving = page.waitForEvent('download');
  await page.getByRole('button', { name: '保存稿件并留下', exact: true }).click();
  await saving;
  await expect(page).toHaveURL(/\/$/);
  await expect(leaveDialog(page)).toBeVisible();
  await expect(state(page)).toContainText('请确认文件已保存');
  await expectEditorValue(page, '#review-source', '只在此页。');
  await Promise.all([
    page.waitForURL(/\/privacy$/),
    page.getByRole('button', { name: '仍要离开', exact: true }).click(),
  ]);
});

test('a manuscript download is not a confirmed disk write and still asks before leaving', async ({ page }) => {
  await open(page);
  await fillEditor(page, '#review-source', '今汐。');
  await fillEditor(page, '#review-target', 'Jinhsi.');
  await download(page, '保存稿件');
  await expect(state(page)).toContainText('请确认文件已保存');
  await expect(page.locator('.notice-state')).toContainText('请确认文件已保存');
  await expect(page.locator('.notice-state')).not.toContainText('已保存本地稿件文件');
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  await expectEditorValue(page, '#review-source', '今汐。');
  await expectEditorValue(page, '#review-target', 'Jinhsi.');
});

test('txt, result and markdown exports do not become the recoverable manuscript', async ({ page }) => {
  await open(page);
  await fillEditor(page, '#review-source', '今汐。');
  await fillEditor(page, '#review-target', 'Jinhsi.');
  for (const name of ['导出译文', '导出当前结果', '导出 Markdown 报告']) {
    await download(page, name);
    await expect(state(page)).toContainText('内容只在此页');
    await expect(page.locator('.notice-state')).toContainText('不能导入');
  }
});

test('import match follows the choice and returns after undo', async ({ page }) => {
  await open(page);
  await page.getByLabel('选择稿件文件').setInputFiles({
    name: 'manuscript.json', mimeType: 'application/json', buffer: manuscriptFile(),
  });
  await expect(state(page)).toContainText('和导入的稿件一致');
  await Promise.all([
    page.waitForURL(/\/limits$/),
    page.locator('footer').getByRole('link', { name: '共享额度', exact: true }).click(),
  ]);
  await page.goto(BASE + '/');
  await openManuscript(page);
  await expect(page.locator('.review-quota')).toContainText('60');
  await page.getByLabel('选择稿件文件').setInputFiles({
    name: 'manuscript.json', mimeType: 'application/json', buffer: manuscriptFile(),
  });
  await expect(state(page)).toContainText('和导入的稿件一致');
  await page.getByRole('button', { name: '移除选择', exact: true }).click();
  await expect(state(page)).toContainText('有改动还没保存');
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  await expectEditorValue(page, '#review-source', '今汐。');
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expect(state(page)).toContainText('和导入的稿件一致');
  await expect(page.locator('.choice-records')).toContainText('今汐');
  await Promise.all([
    page.waitForURL(/\/limits$/),
    page.locator('footer').getByRole('link', { name: '共享额度', exact: true }).click(),
  ]);
});

test('undo restores an imported manuscript after a source edit', async ({ page }) => {
  await open(page);
  await page.getByLabel('选择稿件文件').setInputFiles({
    name: 'manuscript.json', mimeType: 'application/json', buffer: manuscriptFile(),
  });
  await fillEditor(page, '#review-source', '今汐。啊');
  await expect(state(page)).toContainText('有改动还没保存');
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expectEditorValue(page, '#review-source', '今汐。');
  await expect(state(page)).toContainText('和导入的稿件一致');
  await Promise.all([
    page.waitForURL(/\/limits$/),
    page.locator('footer').getByRole('link', { name: '共享额度', exact: true }).click(),
  ]);
});

test('reload asks before discarding typed work and staying keeps it', async ({ page }) => {
  await open(page);
  await fillEditor(page, '#review-source', '刷新前的原文。');
  await page.locator('#review-source').click();
  const dialog = page.waitForEvent('dialog');
  // Dismissing the browser prompt cancels the reload, so this navigation does not settle.
  const reloading = page.reload({ timeout: 5_000 }).catch(error => error);
  const prompt = await dialog;
  expect(prompt.type()).toBe('beforeunload');
  await prompt.dismiss();
  await reloading;
  await expectEditorValue(page, '#review-source', '刷新前的原文。');
});

for (const direction of ['Back', 'Forward']) {
  test(`browser ${direction} asks before discarding the manuscript, choices and report`, async ({ page }) => {
    await open(page, route => {
      const body = route.request().postDataJSON();
      return route.fulfill({ json: freshApiReport(fixture(body.source, body.target, body.direction).report) });
    });
    await page.getByRole('link', { name: '隐私说明' }).first().click();
    await page.getByRole('link', { name: /返回 WuwaTerm/ }).click();
    await openManuscript(page);
    await expect(page.locator('.review-quota')).toContainText('60', { timeout: 30_000 });
    if (direction === 'Forward') {
      await page.locator('footer').getByRole('link', { name: '共享额度', exact: true }).click();
      await page.goBack();
      await openManuscript(page);
      await expect(page.locator('.review-quota')).toContainText('60', { timeout: 30_000 });
    }
    await fillEditor(page, '#review-source', '今汐。');
    await fillEditor(page, '#review-target', 'Jinhsi.');
    await page.getByRole('button', { name: '检查术语', exact: true }).click();
    await expect(page.locator('.review-current')).toBeVisible();
    await page.getByRole('button', { name: '全部 1', exact: true }).click();
    await page.getByRole('button', { name: '采用此官方词对', exact: true }).click();
    const before = await download(page, '保存稿件');
    const parts = [];
    for await (const part of await before.createReadStream()) parts.push(part);
    const original = JSON.parse(Buffer.concat(parts).toString());
    const historyLength = await page.evaluate(() => history.length);
    for (const accept of [false, false, true]) {
      const waiting = page.waitForEvent('dialog', { timeout: 5_000 });
      const navigating = page.evaluate(direction => {
        if (direction === 'Back') history.back(); else history.forward();
      }, direction).catch(error => {
        if (!accept || !error.message.includes('Execution context was destroyed')) throw error;
      });
      const prompt = await waiting;
      expect(prompt.type()).toBe('beforeunload');
      if (accept) await prompt.accept(); else await prompt.dismiss();
      await navigating;
      if (!accept) {
        await expect(page).toHaveURL(/\/$/);
        await expectEditorValue(page, '#review-source', original.source);
        await expectEditorValue(page, '#review-target', original.target);
        await expect(page.locator('.choice-records')).toContainText('今汐 / Jinhsi');
        await expect(page.locator('.review-summary')).toBeVisible();
        expect(await page.evaluate(() => history.length)).toBe(historyLength);
      }
    }
    await expect(page).toHaveURL(direction === 'Back' ? /\/privacy$/ : /\/limits$/);
    await page.getByRole('link', { name: /返回 WuwaTerm/ }).click();
    await expectEditorValue(page, '#review-source', '');
    await expectEditorValue(page, '#review-target', '');
  });
}

test('a running check is named in the leave dialog and is not released', async ({ page }) => {
  let reviews = 0;
  let released = false;
  await open(page, async () => {
    reviews += 1;
    await new Promise(() => {});
    released = true;
  });
  await fillEditor(page, '#review-source', '今汐。');
  await fillEditor(page, '#review-target', 'Jinhsi.');
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect.poll(() => reviews).toBe(1);
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toContainText('离开后结果会丢失');
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  await expectEditorValue(page, '#review-source', '今汐。');
  await expectEditorValue(page, '#review-target', 'Jinhsi.');
  expect(released).toBe(false);
});

test.describe('mobile leave dialog', () => {
  test.use({ viewport: { width: 390, height: 844 } });
  test('staying keeps the draft inside a 390px viewport', async ({ page }) => {
    await open(page);
    await fillEditor(page, '#review-source', '窄屏原文。');
    await page.getByRole('link', { name: '隐私说明' }).first().click();
    const dialog = leaveDialog(page);
    await expect(dialog).toBeVisible();
    const box = await dialog.boundingBox();
    expect(box?.width ?? 0).toBeLessThanOrEqual(390);
    expect(box?.x ?? -1).toBeGreaterThanOrEqual(0);
    await page.getByRole('button', { name: '留在此页', exact: true }).click();
    await expectEditorValue(page, '#review-source', '窄屏原文。');
    await expect(state(page)).toContainText('内容只在此页');
  });
});

test('the in-page home link does not open the leave dialog', async ({ page }) => {
  await open(page);
  await fillEditor(page, '#review-source', '只在此页。');
  await page.getByRole('link', { name: 'WuwaTerm 首页' }).click();
  await expect(leaveDialog(page)).toHaveCount(0);
  await expectEditorValue(page, '#review-source', '只在此页。');
});

test('Ctrl/Meta click on a navigation link does not open the leave dialog', async ({ page, context }) => {
  await open(page);
  await fillEditor(page, '#review-source', '只在此页。');
  const modifier = process.platform === 'darwin' ? 'Meta' : 'Control';
  const popup = context.waitForEvent('page');
  await page.getByRole('link', { name: '隐私说明' }).first().click({ modifiers: [modifier] });
  const newTab = await popup;
  await expect(newTab).toHaveURL(/\/privacy$/);
  await newTab.close();
  await expect(leaveDialog(page)).toHaveCount(0);
  await expectEditorValue(page, '#review-source', '只在此页。');
});

test('unexported personal termbase, public TM, and review-later queue guard leaving with zero browser storage', async ({ page }) => {
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') {
      return route.fulfill({ json: { capabilities: ['localized-terms-v1'], request_id: 'synthetic' } });
    }
    if (path === '/api/pool') return route.fulfill({ json: POOL });
    if (path === '/api/terms/localized') {
      const url = new URL(route.request().url());
      return route.fulfill({
        json: { query: url.searchParams.get('q'), source_lang: url.searchParams.get('source_lang'), matches: [], request_id: 'req-loc' },
      });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });

  // 1) Adding a personal term triggers the leave dialog; exporting clears its dirty flag.
  const myTerms = page.locator('.my-terms');
  await openMoreLookups(page);
  await myTerms.getByRole('button', { name: '展开', exact: true }).click();
  await myTerms.locator('#my-terms-source').fill('共鸣回路');
  await myTerms.locator('#my-terms-target').fill('Forte Circuit');
  await myTerms.getByRole('button', { name: '添加条目', exact: true }).click();
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  await expect(leaveDialog(page).getByTestId('leave-sidebar-unsaved')).toContainText('我的术语');
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  const dlTermbase = page.waitForEvent('download');
  await myTerms.getByRole('button', { name: '导出术语', exact: true }).click();
  await dlTermbase;

  // 2) Adding an item to the four-language review-later queue also triggers the leave guard.
  await page.getByTestId('term-mode-localized').click();
  await page.locator('#term-query').fill('未收录词条');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await page.getByTestId('localized-review-later').click();
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  await expect(leaveDialog(page)).toBeVisible();
  await expect(leaveDialog(page).getByTestId('leave-sidebar-unsaved')).toContainText('稍后查看列表');
  await page.getByRole('button', { name: '留在此页', exact: true }).click();

  // Verify ADR 0023: zero browser storage written.
  const stored = await page.evaluate(async () => ({
    local: localStorage.length,
    session: sessionStorage.length,
    idb: typeof indexedDB?.databases === 'function' ? (await indexedDB.databases()).length : 0,
  }));
  expect(stored).toEqual({ local: 0, session: 0, idb: 0 });
});

test('compare imported pairs and locate the second identical translation before confirming', async ({ page }) => {
  await open(page);
  const text = serializeWorkfile({ source: '甲😀\n\n乙', target: 'Same\n\nSame', direction: 'en', alignments: null, choices: [], history: [] });
  await page.getByLabel('选择稿件文件').setInputFiles({
    name: 'pairs.json', mimeType: 'application/json', buffer: Buffer.from(text),
  });
  await openPairs(page);
  await lane(page, 'source').nth(1).click();
  await lane(page, 'target').nth(1).click();
  await page.getByRole('button', { name: '定位到正文' }).click();
  await expect.poll(async () => (await readEditorSelection(page, '#review-source')).text).toBe('乙');
  await expect.poll(async () => (await readEditorSelection(page, '#review-target')).start).toBe(6);
  await page.getByRole('button', { name: '确认按顺序对应' }).click();
  await expect(page.locator('.pair-check')).toHaveCount(0);
  await expectEditorValue(page, '#review-target', 'Same\n\nSame');
});
