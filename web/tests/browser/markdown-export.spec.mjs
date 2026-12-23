import { test, expect } from '@playwright/test';
import { openManuscript, revealAction } from '../helpers/semantic-routes.mjs';
import { fillEditor } from '../helpers/editor.mjs';
import { fixture, candidate, freshApiReport } from '../fixtures/manuscript.mjs';
import { makeChoice, serializeWorkfile } from '../../lib/manuscript.js';

const BASE = process.env.WUWATERM_BROWSER_URL ?? '';
const SOURCE = '今汐。\n声骸。';
const TARGET_PARTIAL = 'Jinhsi.\nTwo.';

async function open(page) {
  const reviews = [];
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: [], request_id: 'synthetic' } });
    if (path === '/api/pool') return route.fulfill({ json: {
      status: 'available', translation_enabled: true,
      terms: { used: 0, limit: 100, remaining: 100 },
      translations: { used: 0, limit: 100, remaining: 100 },
      characters: { used: 0, limit: 10000, remaining: 10000 },
      reviews: { used: 0, limit: 60, remaining: 60 },
      reset_at: '2099-01-01T00:00:00Z',
    } });
    if (path === '/api/reviews') {
      const body = route.request().postDataJSON();
      reviews.push(body);
      return route.fulfill({ json: freshApiReport(fixture(body.source, body.target, body.direction).report) });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/');
  // Warm-up gate, not the behavior under test: in built mode the worker
  // cold-start can push the first pool read past the default 5s on shared
  // CI runners, so allow a generous wait here.
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  await openManuscript(page);
  return { reviews };
}

async function download(page, button, language) {
  if (language) {
    const toggle = page.locator(`.lang-toggle button:text-is("${language}")`);
    await expect(async () => {
      await toggle.click();
      await expect(toggle).toHaveAttribute('aria-pressed', 'true');
    }).toPass({ timeout: 10_000 });
  }
  await revealAction(page, button);
  const waiting = page.waitForEvent('download');
  await page.getByRole('button', { name: button, exact: true }).click();
  const stream = await (await waiting).createReadStream();
  const parts = [];
  for await (const part of stream) parts.push(part);
  return { name: (await waiting).suggestedFilename(), text: Buffer.concat(parts).toString() };
}

async function prepare(page, target = TARGET_PARTIAL) {
  await fillEditor(page, '#review-source', SOURCE);
  await fillEditor(page, '#review-target', target);
  await page.getByRole('button', { name: '核对术语', exact: true }).click();
  await expect(page.locator('.review-summary')).toContainText('规则 review-v2');
}

test('markdown export is a request-free local snapshot consistent with the result JSON', async ({ page }) => {
  const { reviews } = await open(page);
  await prepare(page);
  const apiRequests = [];
  page.on('request', request => { if (request.url().includes('/api/')) apiRequests.push(request.url()); });

  const markdown = await download(page, '导出 Markdown 报告');
  expect(markdown.name).toBe('wuwaterm-report.md');
  expect(markdown.text).toContain('当前报告');
  expect(markdown.text).toContain('术语发现（2）');
  expect(markdown.text).toContain('`今汐`');
  expect(markdown.text).toContain('`Jinhsi`');
  expect(markdown.text).toContain('`Fixture.json`');
  expect(markdown.text).toContain('未认证整句语义'.replace('未认证整句语义', '不构成任何认证'));

  const result = await download(page, '导出当前结果');
  const json = JSON.parse(result.text);
  expect(json.report_is_current).toBe(true);
  expect(json.report.report.request_id).toBe('fixture-request');
  expect(markdown.text).toContain('`fixture-request`');
  expect(json.report.report.findings.length).toBe(2);
  expect(markdown.text).toContain('术语发现（2）');

  const english = await download(page, 'Export Markdown report', 'English');
  expect(english.text).toContain('Current report');
  expect(english.text).toContain('Term findings (2)');
  expect(english.text).toContain('`今汐`');
  expect(apiRequests).toHaveLength(0);
  expect(reviews).toHaveLength(1);
});

test('a UI filter never clips the exported report', async ({ page }) => {
  await open(page);
  await prepare(page);
  await page.getByRole('button', { name: /已核 \d/u }).click();
  await expect(page.locator('.review-findings .term-result')).toHaveCount(1);
  const markdown = await download(page, '导出 Markdown 报告');
  expect(markdown.text).toContain('术语发现（2）');
  expect(markdown.text).toContain('`声骸`');
});

test('edited manuscripts export with stale wording, imported history with untrusted wording', async ({ page }) => {
  const { reviews } = await open(page);
  await prepare(page);
  await fillEditor(page, '#review-target', TARGET_PARTIAL + ' Edit.');
  const stale = await download(page, '导出 Markdown 报告');
  expect(stale.text).toContain('需要重新核对');

  const saved = fixture(SOURCE, TARGET_PARTIAL, 'en');
  const choice = makeChoice({ source: saved.source, direction: saved.direction, alignments: null, report: saved.report, finding: saved.report.findings[0], candidate });
  const history = [{ source: saved.source, target: saved.target, direction: saved.direction, alignments: null, report: saved.report, resolutions: [] }];
  const content = serializeWorkfile({ source: saved.source, target: saved.target, direction: saved.direction, alignments: null, choices: [choice], history });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'draft.json', mimeType: 'application/json', buffer: Buffer.from(content) });
  await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expect(page.locator('.review-summary')).toContainText('历史报告');
  const imported = await download(page, '导出 Markdown 报告');
  expect(imported.text).toContain('导入的历史报告');
  expect(imported.text).toContain('本地保留的局部选择（1）');
  expect(reviews).toHaveLength(1);
});
