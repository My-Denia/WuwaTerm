// Exercise the emitted static site in Chromium without a backend, network access or model calls.
import assert from 'node:assert/strict';
import { chromium, expect } from '@playwright/test';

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
  const llm = { configured: false, model: '', base_url: '', api_key_configured: false };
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
        generation++;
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

  await page.goto(origin + '/?q=Rover');
  const init = page.getByRole('button', { name: '初始化词库' });
  await expect(init).toBeVisible();
  assert.ok(calls.every(path => path === '/v1/local/data/status'));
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
  await expect(page.locator('.local-row [role=status]')).toHaveText('词库已就绪');
  await expect(page.getByText('漂泊者', { exact: true })).toBeVisible();
  await expect(page.locator('.runtime-status')).toContainText('3.1');
  const source = page.locator('#review-source');
  await source.fill('保留这份稿件');
  await page.evaluate(() => window.scrollTo(0, 0));
  await expect(page.getByRole('button', { name: '翻译整句', exact: true })).toBeInViewport({ ratio: 1 });
  await page.locator('.local-core summary').click();
  await page.getByRole('button', { name: '清空设置' }).click();
  await expect(page.locator('.runtime-status')).toContainText('3.2');
  await expect.poll(() => calls.filter(path => path === '/v1/dictionary').length).toBe(2);
  assert.equal(calls.filter(path => path === '/v1/capabilities').length, 2);
  await expect(source).toHaveValue('保留这份稿件');
  await page.locator('.local-core summary').click();
  await source.fill('第一段。\n\n第二段。');
  await page.locator('#review-target').fill('First paragraph.\n\nSecond paragraph.');
  await source.press('Control+Home');
  const memory = page.getByRole('region', { name: /我的翻译记忆/ });
  await memory.getByRole('button', { name: '展开' }).click();
  await expect(memory.getByText('第一段。', { exact: true })).toBeVisible();
  await expect(memory.getByText('First paragraph.', { exact: true })).toBeVisible();
  await memory.getByRole('button', { name: '下一段' }).click();
  await expect(memory.getByText('第二段。', { exact: true })).toBeVisible();
  await expect(memory.getByText('Second paragraph.', { exact: true })).toBeVisible();
  await memory.getByRole('button', { name: '确认当前段存入记忆' }).click();
  const saved = memory.locator('.my-memory-list .term-pair');
  await expect(saved.getByText('第二段。', { exact: true })).toBeVisible();
  await expect(saved.getByText('Second paragraph.', { exact: true })).toBeVisible();
  expired = true;
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect(page.getByText(/回到终端/)).toBeVisible();
  await expect(source).toHaveValue('第一段。\n\n第二段。');
  assert.deepEqual(unexpected, []);
} finally {
  await browser.close();
}
