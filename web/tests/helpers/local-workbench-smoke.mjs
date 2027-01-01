// Exercise the emitted static site in Chromium without a backend, network access or model calls.
import assert from 'node:assert/strict';
import { chromium, expect } from '@playwright/test';
import { confirmOrder, openMoreLookups } from './editor.mjs';

const browser = await chromium.launch();
try {
  const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
  const origin = 'https://workbench.invalid';
  const calls = [];
  const unexpected = [];
  let generation = 0;
  let updating = false;
  let statusFailures = 0;
  let cancelled = false;
  const cancelReply = Promise.withResolvers();
  let expired = false;
  let holdClearRefresh = false;
  const clearRefreshStarted = Promise.withResolvers();
  const clearRefreshReply = Promise.withResolvers();
  let llm = { configured: true, model: 'demo-first', base_url: 'https://llm.invalid/v1', api_key_configured: true };
  const dictionary = () => ({
    source_game_version: '3.' + generation, schema_version: '1', source_commit: null, term_count: 1,
  });
  await page.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (url.origin !== origin || request.headers().authorization) {
      unexpected.push(path);
      return route.abort();
    }
    if (path === '/' || path.startsWith('/assets/') || path.startsWith('/wasm/')) {
      return route.fulfill({ path: 'dist-local' + (path === '/' ? '/index.html' : path) });
    }
    const reply = (data, status = 200) => route.fulfill({ status, json: { ...data, request_id: 'fixture' } });
    calls.push(path);
    switch (path) {
      case '/v1/local/data/status':
        assert.equal(request.method(), 'GET');
        if (expired) return reply({}, 401);
        if (holdClearRefresh) {
          holdClearRefresh = false;
          clearRefreshStarted.resolve();
          await clearRefreshReply.promise;
        }
        if (updating && statusFailures < 2) {
          statusFailures++;
          return reply({}, 503);
        }
        return reply({
          generation, terms_ready: !!generation, knowledge_ready: !!generation, updating, llm,
          state: updating ? 'downloading' : cancelled ? 'cancelled' : generation ? 'ready' : 'unready',
          progress: updating ? { completed_files: 1, total_files: 3 } : null, source_game_version: null,
        });
      case '/v1/local/data/update':
        assert.equal(request.method(), 'POST');
        assert.deepEqual(request.postDataJSON(), {});
        cancelled = false;
        updating = true;
        return reply({ status: 'accepted' }, 202);
      case '/v1/local/data/cancel':
        await cancelReply.promise;
        return reply({ cancelled: true });
      case '/v1/local/llm-config':
        assert.deepEqual(request.postDataJSON(), { base_url: '', model: '', provider_preset: '', api_key: '' });
        llm = { configured: false, model: '', base_url: '', api_key_configured: false };
        generation++;
        holdClearRefresh = true;
        return reply(llm);
      case '/v1/capabilities':
        return reply({ api_version: 'v1', capabilities: [
          'dictionary-identity-v1', 'translation-context-v1', 'user-memory-context-v1', 'knowledge-retrieval-v1',
        ] });
      case '/v1/meta':
        return reply({ ...dictionary(), api_version: 'v1', service_version: '1', source_profile: null,
          llm_configured: false, source_resource_version: null, source_changelist: null });
      case '/v1/dictionary':
        return reply({ ...dictionary(), revision: 'a'.repeat(64) });
      case '/v1/terms':
        return reply({ query: url.searchParams.get('q'), matches: [{ zh: '漂泊者', en: 'Rover', category: 'role', score: 100, reason: 'exact' }] });
      default:
        unexpected.push(path);
        return route.abort();
    }
  });

  await page.clock.install();
  await page.goto(origin + '/?q=Rover');
  const init = page.getByRole('button', { name: '初始化词典' });
  await expect(init).toBeVisible();
  await expect(page.locator('.local-workbench-toggle')).toHaveCount(0);
  assert.ok(calls.every(path => path === '/v1/local/data/status'));
  const reads = calls.length;
  await page.evaluate(() => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
  });
  await page.clock.fastForward(3_600_000);
  assert.equal(calls.length, reads);
  await page.evaluate(() => {
    delete document.hidden;
    document.dispatchEvent(new Event('visibilitychange'));
    window.dispatchEvent(new Event('focus'));
  });
  await expect.poll(() => calls.length).toBe(reads + 1);
  await init.click();
  await expect(page.getByText(/将自动重试/)).toBeVisible();
  // Allow both automatic retries (2s + 5s) and CI scheduling overhead.
  await expect(page.getByText(/1 \/ 3/)).toBeVisible({ timeout: 15000 });
  assert.equal(statusFailures, 2);
  assert.equal(calls.filter(path => path === '/v1/local/data/update').length, 1);
  const cancel = page.getByRole('button', { name: '取消更新' });
  await cancel.click();
  await expect(page.getByText(/正在请求取消/)).toBeVisible();
  cancelReply.resolve();
  await expect(page.getByText(/正在取消更新/)).toBeVisible();
  await page.locator('.local-core summary').click();
  await expect(page.getByRole('button', { name: '保存', exact: true })).toBeEnabled();
  await page.locator('.local-core summary').click();
  await expect(cancel).toBeDisabled();
  cancelled = true;
  updating = false;
  await expect(page.getByText(/已取消/)).toBeVisible();
  await page.getByRole('button', { name: '重试', exact: true }).click();
  await expect(page.getByText(/1 \/ 3/)).toBeVisible();
  // The update can still finish before the worker observes the cancellation.
  await cancel.click();
  await expect(page.getByText(/正在取消更新/)).toBeVisible();
  updating = false;
  generation++;
  await expect(page.locator('.local-row [role=status]')).toHaveText('词典已就绪');
  await expect(page.getByText('漂泊者', { exact: true })).toBeVisible();
  await expect(page.locator('.runtime-status')).toContainText('3.1');
  const source = page.locator('#review-source');
  await source.fill('保留这份稿件');
  await page.evaluate(() => window.scrollTo(0, 0));
  await expect(page.getByRole('button', { name: '翻译全文', exact: true })).toBeInViewport({ ratio: 1 });
  await page.locator('.local-core summary').click();
  const modelInput = page.locator('.local-core input[name="model"]');
  await expect(modelInput).toHaveValue('demo-first');
  await page.getByRole('button', { name: '清空设置' }).click();
  await clearRefreshStarted.promise;
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
  const clearedNotice = page.locator('.local-core [role=status]').filter({ hasText: '模型设置已清空。' });
  const readyBeforeRefresh = await clearedNotice.isVisible() && await modelInput.isEnabled();
  if (readyBeforeRefresh) {
    await modelInput.fill('demo-second');
  }
  clearRefreshReply.resolve();
  await expect(clearedNotice).toBeVisible();
  await expect(modelInput).toBeEnabled();
  if (!readyBeforeRefresh) {
    await expect(modelInput).toHaveValue('');
    await modelInput.fill('demo-second');
  }
  await expect(page.locator('.local-core summary')).toContainText('未配置');
  await expect(page.locator('.runtime-status')).toContainText('3.2');
  await expect.poll(() => calls.filter(path => path === '/v1/dictionary').length).toBe(2);
  assert.equal(calls.filter(path => path === '/v1/capabilities').length, 2);
  await expect(clearedNotice).toHaveCount(0, { timeout: 6000 });
  await expect(modelInput).toHaveValue('demo-second');
  await expect(source).toHaveValue('保留这份稿件');
  await page.locator('.local-core summary').click();
  await source.fill('第一段。\n\n第二段。');
  await page.locator('#review-target').fill('First paragraph.\n\nSecond paragraph.');
  await source.press('Control+Home');
  await openMoreLookups(page);
  const memory = page.getByRole('region', { name: /我的翻译记忆/ });
  await memory.getByRole('button', { name: '展开' }).click();
  // Two external texts need explicit alignment before they may enter memory.
  const confirm = memory.getByRole('button', { name: '确认当前段存入记忆' });
  await expect(confirm).toBeDisabled();
  await memory.getByRole('button', { name: '查看或调整对应' }).click();
  await confirmOrder(page);
  await expect(confirm).toBeEnabled();
  await expect(memory.getByText('第一段。', { exact: true })).toBeVisible();
  await expect(memory.getByText('First paragraph.', { exact: true })).toBeVisible();
  await memory.getByRole('button', { name: '下一段' }).click();
  await expect(memory.getByText('第二段。', { exact: true })).toBeVisible();
  await expect(memory.getByText('Second paragraph.', { exact: true })).toBeVisible();
  await confirm.click();
  const saved = memory.locator('.my-memory-list .term-pair');
  await expect(saved.getByText('第二段。', { exact: true })).toBeVisible();
  await expect(saved.getByText('Second paragraph.', { exact: true })).toBeVisible();
  expired = true;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page.getByText(/回到终端/)).toBeVisible();
  await expect(source).toHaveValue('第一段。\n\n第二段。');
  assert.deepEqual(unexpected, []);

  // Second phase: optional workbench metadata and allowlisted failure guidance.
  const page2 = await browser.newPage();
  const copied = [];
  await page2.addInitScript(() => {
    window.__copied = [];
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async text => { window.__copied.push(text); },
      },
    });
  });
  let statusMode = 'connection-error';
  await page2.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (url.origin !== origin || request.headers().authorization) {
      unexpected.push(path);
      return route.abort();
    }
    if (path === '/' || path.startsWith('/assets/') || path.startsWith('/wasm/')) {
      return route.fulfill({ path: 'dist-local' + (path === '/' ? '/index.html' : path) });
    }
    const reply = (data, status = 200) => route.fulfill({ status, json: { ...data, request_id: 'fixture' } });
    if (path === '/v1/local/data/status') {
      if (statusMode === 'disconnected') return reply({}, 503);
      if (statusMode === 'expired') return reply({}, 401);
      if (statusMode === 'override-posix') {
        return reply({
          generation: 1, terms_ready: false, knowledge_ready: false, updating: false, llm,
          state: 'error', progress: null, source_game_version: null,
          error: 'RAW_ERROR_MUST_NEVER_RENDER',
          error_reason: 'unlisted_future_reason',
          workbench: { version: null, source: '--web-dir', platform: 'posix' },
        });
      }
      if (statusMode === 'unknown-platform') {
        return reply({
          generation: 2, terms_ready: false, knowledge_ready: false, updating: false, llm,
          state: 'unready', progress: null, source_game_version: null,
          workbench: { version: '0.18.1', source: 'installed', platform: 'unknown-os' },
        });
      }
      return reply({
        generation: 0, terms_ready: false, knowledge_ready: false, updating: false, llm,
        state: 'error', progress: null, source_game_version: null,
        error: 'RAW_ERROR_MUST_NEVER_RENDER',
        error_reason: 'connection',
        workbench: { version: '0.18.1', source: 'built-in', platform: 'windows' },
      });
    }
    unexpected.push(path);
    return route.abort();
  });

  await page2.goto(origin + '/');
  const guidance = page2.locator('.local-error-guidance');
  await expect(guidance).toBeVisible();
  await expect(guidance).toContainText('无法连接下载源');
  await expect(page2.locator('body')).not.toContainText('RAW_ERROR_MUST_NEVER_RENDER');

  const toggle = page2.locator('.local-workbench-toggle');
  await expect(toggle).toContainText('0.18.1');
  await expect(toggle).toContainText('内置');
  // Existing `.local-core summary` strict-mode locator still resolves uniquely.
  await page2.locator('.local-core summary').click();
  await page2.locator('.local-core summary').click();

  await toggle.click();
  const panel = page2.locator('#local-workbench-panel');
  await expect(panel).toBeVisible();
  await expect(panel).toContainText('.\\wuwaterm-core.exe web update');
  await expect(panel.locator('.local-copy-button')).toHaveCount(3);
  await panel.getByRole('button', { name: '复制更新界面命令' }).click();
  copied.push(...await page2.evaluate(() => window.__copied.splice(0)));
  assert.deepEqual(copied, ['.\\wuwaterm-core.exe web update']);

  // On-demand installed status/restore are copyable; select <version> stays non-copyable reference only.
  await panel.locator('.local-more-toggle').click();
  const more = page2.locator('#local-workbench-more');
  await expect(more).toBeVisible();
  await expect(more.locator('.local-copy-button')).toHaveCount(2);
  await expect(more).toContainText('.\\wuwaterm-core.exe web select <version>');
  await expect(more.locator('.local-command-ref button')).toHaveCount(0);

  statusMode = 'override-posix';
  await page2.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(toggle).toContainText('--web-dir');
  await expect(panel).toContainText('./wuwaterm-core web update');
  await expect(panel.locator('.local-workbench-override')).toBeVisible();
  await expect(guidance).toContainText('未应用本次更新');
  await expect(page2.locator('body')).not.toContainText('RAW_ERROR_MUST_NEVER_RENDER');

  statusMode = 'disconnected';
  await page2.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page2.getByText(/将自动重试/)).toBeVisible();
  await expect(panel).toBeVisible();
  await more.getByRole('button', { name: '复制恢复内置命令' }).click();
  copied.push(...await page2.evaluate(() => window.__copied.splice(0)));
  assert.deepEqual(copied, ['.\\wuwaterm-core.exe web update', './wuwaterm-core web restore']);

  statusMode = 'unknown-platform';
  await page2.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(toggle).toContainText('已安装');
  await expect(panel.locator('.local-copy-button')).toHaveCount(0);

  statusMode = 'override-posix';
  await page2.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(panel.locator('.local-copy-button')).toHaveCount(5);

  statusMode = 'expired';
  await page2.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page2.getByText(/回到终端/)).toBeVisible();
  await expect(panel).toBeVisible();
  await panel.getByRole('button', { name: '复制检查更新命令' }).click();
  copied.push(...await page2.evaluate(() => window.__copied.splice(0)));
  assert.deepEqual(copied, [
    '.\\wuwaterm-core.exe web update',
    './wuwaterm-core web restore',
    './wuwaterm-core web check',
  ]);
  assert.deepEqual(unexpected, []);
} finally {
  await browser.close();
}
