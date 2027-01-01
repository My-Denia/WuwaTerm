import { test, expect } from '@playwright/test';
import { BASE, installRoutes, openManuscript } from '../helpers/semantic-routes.mjs';
import { expectEditorValue, fillEditor, openInspectorTab } from '../helpers/editor.mjs';
import { canonicalDigest } from '../../lib/manuscript.js';
import { LOCAL_DRAFT_DEBOUNCE_MS } from '../../lib/local-draft.ts';
import { msg } from '../../lib/messages.ts';
import { TM_FORMAT, TM_SCHEMA_VERSION, serializeTranslationMemory } from '../../lib/translation-memory.ts';

const META = {
  api_version: 'v1', service_version: '0.16.0',
  dictionary: { schema_version: '2', source_commit: 'a'.repeat(40), term_count: 100, revision: 'r'.repeat(64) },
  game_version: '3.0', request_id: 'synthetic-meta',
};

async function readStorage(page) {
  return page.evaluate(async () => {
    const idb = typeof indexedDB?.databases === 'function' ? await indexedDB.databases() : [];
    const drafts = [];
    if (idb.some(db => db.name === 'wuwaterm-local-draft')) {
      const db = await new Promise((resolve, reject) => {
        const req = indexedDB.open('wuwaterm-local-draft', 1);
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => reject(req.error);
      });
      if (db.objectStoreNames.contains('drafts')) {
        const rows = await new Promise((resolve, reject) => {
          const tx = db.transaction('drafts', 'readonly');
          const req = tx.objectStore('drafts').getAll();
          req.onsuccess = () => resolve(req.result);
          req.onerror = () => reject(req.error);
        });
        drafts.push(...rows);
      }
      db.close();
    }
    return {
      local: Object.fromEntries(Object.entries(localStorage)),
      session: Object.fromEntries(Object.entries(sessionStorage)),
      idbNames: idb.map(db => db.name),
      drafts,
    };
  });
}

async function openTab(page) {
  await installRoutes(page, { capabilities: [] });
  await page.route('**/api/meta', route => route.fulfill({ json: META }));
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await openManuscript(page, { review: false });
}

test('1. enabling with existing content saves immediately, and restoring drafts keeps replaced drafts on disk (H)', async ({ context, page }) => {
  await openTab(page);
  // Enter manuscript content BEFORE turning the toggle on (catches lock deadlock on enable-with-content).
  await fillEditor(page, '#review-source', '稿件甲：今汐在今州城巡视。');
  await fillEditor(page, '#review-target', 'Draft A: Jinhsi patrols Jinzhou City.');
  await page.waitForTimeout(300);

  await page.getByTestId('local-draft-toggle').check();
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 2_000 });
  await expect(page.locator('.manuscript-save-state')).toContainText('还没存成文件；已暂存在这个浏览器里。');
  const before = await readStorage(page);
  expect(before.drafts).toHaveLength(1);
  const originalId = before.drafts[0].id;

  // Create two more drafts (乙, 丙) in separate tabs and close them so all three sit in IndexedDB.
  for (const [src, tgt] of [['稿件乙：长离在虹镇查看线索。', 'Draft B'], ['稿件丙：漂泊者前往黑海岸。', 'Draft C']]) {
    const extra = await context.newPage();
    await openTab(extra);
    await fillEditor(extra, '#review-source', src);
    await fillEditor(extra, '#review-target', tgt);
    await expect(extra.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
    await extra.close();
  }

  // Reload lands on quick mode where only the recovery bar is shown (toggle is manuscript-only).
  await page.reload();
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'quick');
  await expect(page.getByTestId('local-draft-toggle')).toHaveCount(0);
  await expect(page.getByTestId('local-draft-recovery')).toBeVisible({ timeout: 10_000 });
  await expect(page.locator('.local-draft-recovery-item')).toHaveCount(3);

  // Restore 甲 -> 乙 -> 丙 in turn (confirming replacement); all three drafts must stay on disk.
  await page.locator('.local-draft-recovery-item', { hasText: '稿件甲' }).getByTestId('local-draft-restore-btn').click();
  await expectEditorValue(page, '#review-source', '稿件甲：今汐在今州城巡视。', { timeout: 15_000 });
  await expectEditorValue(page, '#review-target', 'Draft A: Jinhsi patrols Jinzhou City.');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  // Undoing a blank-page restore must leave the restored draft on disk.
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expectEditorValue(page, '#review-source', '', { timeout: 10_000 });
  await expect.poll(async () => (await readStorage(page)).drafts.length, { timeout: 10_000 }).toBe(3);

  await page.locator('.local-draft-recovery-item', { hasText: '稿件甲' }).getByTestId('local-draft-restore-btn').click();
  await expectEditorValue(page, '#review-source', '稿件甲：今汐在今州城巡视。', { timeout: 15_000 });

  const confirmReplace = async (label, expectedSrc) => {
    await page.locator('.local-draft-recovery-item', { hasText: label }).getByTestId('local-draft-restore-btn').click();
    await page.locator('dialog[open]').getByRole('button', { name: msg('zh').review.importReplaceConfirm, exact: true }).click();
    await expectEditorValue(page, '#review-source', expectedSrc, { timeout: 15_000 });
  };
  await confirmReplace('稿件乙', '稿件乙：长离在虹镇查看线索。');
  await confirmReplace('稿件丙', '稿件丙：漂泊者前往黑海岸。');

  const afterH = await readStorage(page);
  expect(afterH.drafts).toHaveLength(3);
  expect(afterH.drafts.some(d => d.id === originalId && d.text.includes('稿件甲'))).toBe(true);
  expect(afterH.drafts.some(d => d.text.includes('稿件乙'))).toBe(true);
  expect(afterH.drafts.some(d => d.text.includes('稿件丙'))).toBe(true);
});

test('starting another quick message keeps a previously saved manuscript recoverable', async ({ page }) => {
  await openTab(page);
  await fillEditor(page, '#review-source', '今汐。');
  await fillEditor(page, '#review-target', 'Jinhsi.');
  await page.getByTestId('local-draft-toggle').check();
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  const { drafts } = await readStorage(page);
  expect(drafts).toHaveLength(1);
  await page.getByRole('button', { name: msg('zh').workspace.modeQuick, exact: true }).click();
  await page.getByRole('button', { name: msg('zh').translation.clearQuick }).click();
  await expect(page.locator('#review-source')).toHaveValue('');
  await expect(page.getByTestId('local-draft-recovery')).toBeVisible();
  expect((await readStorage(page)).drafts).toEqual(drafts);
  await page.getByTestId('local-draft-restore-btn').click();
  await expectEditorValue(page, '#review-target', 'Jinhsi.');
});

test('undoing an edit before disk confirmation keeps the restored version on disk', async ({ page }) => {
  await openTab(page);
  await fillEditor(page, '#review-source', '稿件甲：今汐在今州城巡视。');
  await fillEditor(page, '#review-target', 'First revision.');
  await page.getByTestId('local-draft-toggle').check();
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');

  await page.evaluate(() => {
    const proto = IDBTransaction.prototype;
    const done = Object.getOwnPropertyDescriptor(proto, 'oncomplete');
    Object.defineProperty(proto, 'oncomplete', {
      ...done,
      set(fn) {
        if (this.mode === 'readwrite' && this.objectStoreNames.contains('drafts')) {
          Object.defineProperty(proto, 'oncomplete', done);
          done.set.call(this, event => { window.finishCommit = () => fn.call(this, event); });
        } else done.set.call(this, fn);
      },
    });
  });
  await fillEditor(page, '#review-target', 'Edits that will be undone.');
  await page.waitForFunction(() => typeof window.finishCommit === 'function');
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expectEditorValue(page, '#review-target', 'First revision.');
  // Force the same flush as switching tabs, even before the idle timer.
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await expect(page.getByTestId('local-draft-status')).not.toContainText('已暂存到当前浏览器');
  await page.evaluate(() => {
    delete document.visibilityState;
    window.finishCommit();
  });
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  await expect.poll(async () => (await readStorage(page)).drafts.map(d => JSON.parse(d.text).target))
    .toEqual(['First revision.']);
});

test('2. continuous typing flushes to disk within the 5s max-wait without pausing', async ({ page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await page.locator('#review-source').click();

  let savedDuringTyping = false;
  for (let i = 0; i < 28; i += 1) {
    await page.keyboard.type('字');
    await page.waitForTimeout(260);
    if (i >= 22 && !savedDuringTyping) {
      const s = await readStorage(page);
      if (s.drafts.length === 1 && s.drafts[0].text.includes('字字字字字')) {
        savedDuringTyping = true;
      }
    }
  }
  expect(savedDuringTyping).toBe(true);
});

test('3. switching tab flushes through the same state path, and clearing the manuscript empties disk', async ({ page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '切走标签页之前刚打的字');
  await page.waitForTimeout(250);

  // Simulate switching away and back before the debounce fires.
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await expect.poll(async () => (await readStorage(page)).drafts.length, { timeout: 5_000 }).toBe(1);
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');

  // Clearing the manuscript must delete that record from IndexedDB and clear the saved status.
  await page.getByRole('button', { name: '清空稿件', exact: true }).click();
  await expect.poll(async () => (await readStorage(page)).drafts.length, { timeout: 5_000 }).toBe(0);
  await expect(page.getByTestId('local-draft-status')).not.toContainText('已暂存到当前浏览器');
});

test('clearing the last edit before serialization keeps it off disk through a tab switch', async ({ page }) => {
  const start = Date.now();
  await page.clock.install({ time: start });
  await openTab(page);
  await fillEditor(page, '#review-source', '旧稿');
  await page.getByTestId('local-draft-toggle').check();
  const clear = page.getByTestId('local-draft-clear');
  await expect(clear).toBeVisible();

  await page.clock.pauseAt(start + 60_000);
  await fillEditor(page, '#review-source', '只留在页面 🌙');
  await page.clock.runFor(32);
  await clear.dispatchEvent('click');
  const status = page.getByTestId('local-draft-status');
  await expect(status).toContainText('已清除本机草稿');
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.runFor(5500);
  await expect(status).toContainText('已清除本机草稿');
  expect((await readStorage(page)).drafts).toHaveLength(0);
  await expectEditorValue(page, '#review-source', '只留在页面 🌙');

  await page.evaluate(() => {
    delete document.visibilityState;
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await page.clock.resume();
  await fillEditor(page, '#review-source', '下一次修订');
  await expect.poll(async () => (await readStorage(page)).drafts.map(d => JSON.parse(d.text).source)).toEqual(['下一次修订']);
});

test('4. turning off clears the table and stops another open tab from writing', async ({ context, page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '第一页内容。');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  const page2 = await context.newPage();
  await openTab(page2);
  await expect(page2.getByTestId('local-draft-toggle')).toBeChecked();
  await fillEditor(page2, '#review-source', '第二页内容。');
  await expect(page2.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  await page.getByTestId('local-draft-toggle').uncheck();
  await expect(page2.getByTestId('local-draft-toggle')).not.toBeChecked({ timeout: 10_000 });
  await expect.poll(async () => (await readStorage(page)).drafts.length, { timeout: 10_000 }).toBe(0);
  expect((await readStorage(page)).local['wuwaterm.localDraftEnabled']).toBeUndefined();

  await fillEditor(page2, '#review-source', '关闭后在第二页继续编辑。');
  await page2.waitForTimeout(1100);
  expect((await readStorage(page2)).drafts).toHaveLength(0);
  await page2.close();
});

test('5. two tabs never overwrite or delete each other’s live draft even from a stale recovery list (J)', async ({ context, page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '第一章原文。');
  await fillEditor(page, '#review-target', 'Chapter 1 target.');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  const page2 = await context.newPage();
  await openTab(page2);
  await expect(page2.getByTestId('local-draft-recovery')).toHaveCount(0);
  await fillEditor(page2, '#review-source', '第二章原文。');
  await fillEditor(page2, '#review-target', 'Chapter 2 target.');
  await expect(page2.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  await fillEditor(page, '#review-target', 'Chapter 1 revised.');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  await expect.poll(async () => {
    const texts = (await readStorage(page)).drafts.map(d => d.text);
    return texts.length === 2
      && texts.some(t => t.includes('Chapter 1 revised.'))
      && texts.some(t => t.includes('Chapter 2 target.'));
  }, { timeout: 10_000 }).toBe(true);
  await page2.close();

  // Scenario J: close page1’s draft so two fresh tabs both list it; tab A restores and edits it;
  // tab B tries both item Delete and Clear local draft from its stale list — tab A’s live draft must survive.
  await page.reload();
  await openManuscript(page, { review: false });
  const tabB = await context.newPage();
  await openTab(tabB);
  await expect(page.locator('.local-draft-recovery-item', { hasText: '第一章原文' })).toBeVisible({ timeout: 10_000 });
  await expect(tabB.locator('.local-draft-recovery-item', { hasText: '第一章原文' })).toBeVisible({ timeout: 10_000 });

  await page.locator('.local-draft-recovery-item', { hasText: '第一章原文' }).getByTestId('local-draft-restore-btn').click();
  await expectEditorValue(page, '#review-source', '第一章原文。', { timeout: 15_000 });
  await fillEditor(page, '#review-target', 'Chapter 1 edited live.');
  await expect.poll(async () => (await readStorage(page)).drafts.some(d => d.text.includes('Chapter 1 edited live.')), { timeout: 10_000 }).toBe(true);

  // Stale item Delete on tabB must skip the locked live draft and refresh tabB’s list.
  await tabB.locator('.local-draft-recovery-item', { hasText: '第一章原文' }).getByTestId('local-draft-delete-item-btn').click();
  await expect(tabB.locator('.local-draft-recovery-item', { hasText: '第一章原文' })).toHaveCount(0, { timeout: 10_000 });
  expect((await readStorage(page)).drafts.some(d => d.text.includes('Chapter 1 edited live.'))).toBe(true);

  // Confirm dialog open while the other tab deletes that draft: confirming must not show saved without writing it back.
  await page.locator('.local-draft-recovery-item', { hasText: '第二章原文' }).getByTestId('local-draft-restore-btn').click();
  await expect(page.locator('dialog[open]')).toBeVisible();
  await tabB.locator('.local-draft-recovery-item', { hasText: '第二章原文' }).getByTestId('local-draft-delete-item-btn').click();
  await expect.poll(async () => (await readStorage(page)).drafts.some(d => d.text.includes('第二章原文')), { timeout: 10_000 }).toBe(false);
  await page.locator('dialog[open]').getByRole('button', { name: msg('zh').review.importReplaceConfirm, exact: true }).click();
  await expectEditorValue(page, '#review-source', '第二章原文。', { timeout: 15_000 });
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  await expect.poll(async () => (await readStorage(page)).drafts.some(d => d.text.includes('第二章原文')), { timeout: 10_000 }).toBe(true);

  // Another tab writes a new draft and closes (unlisted on tabB); tabB’s Clear local draft clears all unheld rows on disk.
  await fillEditor(tabB, '#review-source', '第二页临时草稿。');
  await expect(tabB.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  const tabC = await context.newPage();
  await openTab(tabC);
  await fillEditor(tabC, '#review-source', '第三章新建草稿。');
  await expect(tabC.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  await tabC.close();

  await tabB.getByTestId('local-draft-clear').click();
  await expect(tabB.getByTestId('local-draft-status')).toContainText('已清除本机草稿', { timeout: 10_000 });
  await expect.poll(async () => {
    const texts = (await readStorage(page)).drafts.map(d => d.text);
    return texts.length === 1 && texts[0].includes('第二章原文');
  }, { timeout: 10_000 }).toBe(true);
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  await tabB.close();
});

test('a confirmed restore keeps a revision saved by another tab while the dialog was open', async ({ context, page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '同一篇稿件。');
  await fillEditor(page, '#review-target', 'First draft.');
  const targets = async tab => (await readStorage(tab)).drafts.map(row => JSON.parse(row.text).target).sort();
  await expect.poll(() => targets(page)).toEqual(['First draft.']);
  await page.reload();
  await openManuscript(page, { review: false });

  const other = await context.newPage();
  await openTab(other);
  await fillEditor(other, '#review-source', '先保留我手上的稿子。');
  await fillEditor(other, '#review-target', 'Other manuscript.');
  await expect.poll(() => targets(page)).toEqual(['First draft.', 'Other manuscript.']);
  const restore = tab => tab.locator('.local-draft-recovery-item', { hasText: '同一篇稿件' })
    .getByTestId('local-draft-restore-btn').click();
  await restore(other);
  await expect(other.locator('dialog[open]')).toBeVisible();

  await restore(page);
  await expectEditorValue(page, '#review-target', 'First draft.');
  await fillEditor(page, '#review-target', 'New revision.');
  await expect.poll(() => targets(page)).toEqual(['New revision.', 'Other manuscript.']);
  await page.close();

  await other.locator('dialog[open]').getByRole('button', { name: msg('zh').review.importReplaceConfirm, exact: true }).click();
  await expectEditorValue(other, '#review-target', 'First draft.');
  await expect.poll(() => targets(other)).toEqual(['First draft.', 'New revision.', 'Other manuscript.']);
  await other.close();
});

test('6. default off writes zero storage; when enabled, saved draft excludes personal termbase and TM', async ({ page }) => {
  const apiRequests = [];
  await openTab(page);
  page.on('request', req => { if (req.url().includes('/api/')) apiRequests.push(req.url()); });

  await expect(page.getByTestId('local-draft-toggle')).not.toBeChecked();
  expect(await readStorage(page)).toEqual({ local: {}, session: {}, idbNames: [], drafts: [] });

  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '今汐在今州城巡视。');
  await fillEditor(page, '#review-target', 'Jinhsi patrols Jinzhou City.');

  await openInspectorTab(page, 'terms');
  const myTerms = page.locator('.my-terms');
  const expandTerms = myTerms.getByRole('button', { name: '展开', exact: true });
  if (await expandTerms.isVisible()) await expandTerms.click();
  await myTerms.locator('#my-terms-source').fill('主C');
  await myTerms.locator('#my-terms-target').fill('PRIVATE_TERMBASE_ONLY');
  await myTerms.getByRole('button', { name: '添加条目', exact: true }).click();

  await openInspectorTab(page, 'memory');
  const myMemory = page.locator('.my-memory');
  const expandMem = myMemory.getByRole('button', { name: '展开', exact: true });
  if (await expandMem.isVisible()) await expandMem.click();
  const tmPayload = Buffer.from(serializeTranslationMemory({
    format: TM_FORMAT,
    schema_version: TM_SCHEMA_VERSION,
    exported_at: '2026-12-25T00:00:00Z',
    entries: [{
      direction: 'en', source_text: '私人记忆原文', target_text: 'PRIVATE_TM_MEMORY_ONLY',
      prev_source_hash: null, next_source_hash: null, origin: 'imported_confirmed',
      terms_db_revision: 'r14', game_version: '3.0', note: 'PRIVATE_TM_NOTE',
      use_count: 1, created_at: '2026-12-25T00:00:00Z', updated_at: '2026-12-25T00:00:00Z',
    }],
  }), 'utf8');
  await page.getByLabel(msg('zh').memory.importAria).setInputFiles({ name: 'tm.json', mimeType: 'application/json', buffer: tmPayload });
  await expect(myMemory.getByTestId('my-memory-counts')).toContainText('1');

  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  const stored = await readStorage(page);
  expect(stored.session).toEqual({});
  expect(stored.drafts).toHaveLength(1);
  expect(stored.drafts[0].text).toContain('Jinhsi patrols Jinzhou City.');
  expect(stored.drafts[0].text).not.toContain('PRIVATE_TERMBASE_ONLY');
  expect(stored.drafts[0].text).not.toContain('PRIVATE_TM_MEMORY_ONLY');
  expect(stored.drafts[0].text).not.toContain('PRIVATE_TM_NOTE');
  expect(apiRequests.some(url => url.includes('/api/documents') || url.includes('/api/reviews'))).toBe(false);
});

test('a failed draft write keeps the last copy, guards leaving and waits for explicit retry', async ({ page }) => {
  await openTab(page);
  await fillEditor(page, '#review-source', '已保存');
  await page.getByTestId('local-draft-toggle').check();
  const saved = page.getByTestId('local-draft-status');
  await expect(saved).toContainText('已暂存到当前浏览器');
  const before = await readStorage(page);
  await page.evaluate(() => {
    const put = IDBObjectStore.prototype.put;
    window.attempts = 0;
    window.retry = () => { IDBObjectStore.prototype.put = put; };
    IDBObjectStore.prototype.put = function (...args) {
      if (this.name !== 'drafts') return put.apply(this, args);
      window.attempts++;
      throw new DOMException('full', 'QuotaExceededError');
    };
  });
  await fillEditor(page, '#review-source', '下一次修订');
  await expect(page.getByTestId('local-draft-error')).toContainText('浏览器空间已满');
  expect(await page.evaluate(async () => {
    const event = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(event);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    delete document.visibilityState;
    await new Promise(resolve => requestAnimationFrame(resolve));
    return event.defaultPrevented;
  })).toBe(true);
  expect((await readStorage(page)).drafts).toEqual(before.drafts);
  expect(await page.evaluate(() => window.attempts)).toBe(1);
  await page.evaluate(() => window.retry());
  await page.getByRole('button', { name: '重试暂存' }).click();
  await expect(saved).toContainText('已暂存到当前浏览器');
  expect((await readStorage(page)).drafts.map(row => row.snippet)).toEqual(['下一次修订']);
});

test('deleting an unreadable recovery draft retries the same quota-blocked edit', async ({ page }) => {
  await openTab(page);
  await fillEditor(page, '#review-source', '旧稿');
  await page.getByTestId('local-draft-toggle').check();
  const saved = page.getByTestId('local-draft-status');
  await expect(saved).toContainText('已暂存到当前浏览器');
  await page.reload();
  await openManuscript(page, { review: false });
  await expect(page.getByTestId('local-draft-recovery')).toContainText('旧稿');

  await page.evaluate(() => {
    const store = IDBObjectStore.prototype;
    const { put, get, delete: remove } = store;
    window.writeCount = 0;
    store.put = function (...args) {
      if (this.name === 'drafts' && ++window.writeCount === 1) throw new DOMException('full', 'QuotaExceededError');
      return put.apply(this, args);
    };
    store.get = function (...args) {
      if (this.name === 'drafts') throw new DOMException('unreadable', 'UnknownError');
      return get.apply(this, args);
    };
    store.delete = function (...args) {
      if (this.name !== 'drafts') return remove.apply(this, args);
      store.delete = remove;
      throw new DOMException('busy', 'UnknownError');
    };
  });
  await fillEditor(page, '#review-source', '未改动的修订');
  const error = page.getByTestId('local-draft-error');
  const retry = page.getByRole('button', { name: '重试暂存' });
  await expect(error).toContainText('浏览器空间已满');
  await page.getByTestId('local-draft-restore-btn').click();
  await expect(error).toContainText('这份草稿打不开');
  await expect(retry).toBeVisible();
  const remove = page.getByTestId('local-draft-delete-item-btn');
  await remove.click();
  await expect(error).toContainText('没删掉');
  await expect(retry).toBeVisible();
  expect(await page.evaluate(() => window.writeCount)).toBe(1);
  await remove.click();
  await expect(saved).toContainText('已暂存到当前浏览器');
  await expect(error).toHaveCount(0);
  expect(await page.evaluate(() => window.writeCount)).toBe(2);
  expect((await readStorage(page)).drafts.map(row => JSON.parse(row.text).source)).toEqual(['未改动的修订']);
});

test('over-cap Worker replies protect the previous draft and expire after undo', async ({ page }) => {
  await openTab(page);
  await fillEditor(page, '#review-source', '原文');
  await fillEditor(page, '#review-target', 'First revision.');
  await page.getByTestId('local-draft-toggle').check();
  const status = page.getByTestId('local-draft-status');
  await expect(status).toContainText('已暂存到当前浏览器');
  const { drafts } = await readStorage(page);
  const guarded = () => page.evaluate(() => !window.dispatchEvent(new Event('beforeunload', { cancelable: true })));
  expect(await guarded()).toBe(false);

  // The serializer unit test exercises the real byte limit. Here control
  // the order of its replies without mounting 44 MiB in the browser.
  await page.evaluate(() => {
    const post = Worker.prototype.postMessage;
    Worker.prototype.postMessage = function (request, ...args) {
      if (!request?.includeCanonical) return post.call(this, request, ...args);
      window.finishSave = (digest = 'a'.repeat(64)) => {
        delete window.finishSave;
        this.dispatchEvent(new MessageEvent('message', {
          data: { id: request.id, canonical: null, digest, capExceeded: true },
        }));
      };
    };
  });
  const flush = () => page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    delete document.visibilityState;
  });
  const pending = async (word = 'Oversize ') => {
    await fillEditor(page, '#review-target', word.repeat(500));
    await page.waitForFunction(() => typeof window.finishSave === 'function');
    // Join the guard's pending computation with a forced persistence flush.
    await flush();
  };
  await pending();
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expectEditorValue(page, '#review-target', 'First revision.');
  await expect(status).toContainText('已暂存到当前浏览器');
  await page.evaluate(async () => {
    window.finishSave();
    await new Promise(resolve => requestAnimationFrame(resolve));
  });
  await expect(status).toContainText('已暂存到当前浏览器');
  // Hold the saved marker constant so a digest mismatch cannot mask a missing cap guard.
  await pending('Boundary ');
  await page.evaluate(digest => window.finishSave(digest), canonicalDigest(drafts[0].text));
  await expect(page.locator('.manuscript-save-state')).toContainText('已暂存在这个浏览器里');
  expect(await guarded()).toBe(true);

  await pending();
  await page.evaluate(() => window.finishSave());
  await expect(page.getByTestId('local-draft-error')).toContainText('44 MiB');
  expect((await readStorage(page)).drafts).toEqual(drafts);
  expect(await guarded()).toBe(true);
  // The cap is terminal for this revision. Even a flush must not ask for its bytes again.
  await flush();
  expect(await page.evaluate(() => typeof window.finishSave)).toBe('undefined');
});

test('a stale recovery choice forks immediately while another tab owns the original', async ({ page, context }) => {
  await openTab(page);
  await fillEditor(page, '#review-source', '共同底稿。');
  await page.getByTestId('local-draft-toggle').check();
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  const [original] = (await readStorage(page)).drafts;
  await page.reload();
  const other = await context.newPage();
  await openTab(other);
  const restore = tab => tab.getByTestId('local-draft-restore-btn');
  await expect(restore(other)).toBeVisible();
  await restore(page).click();
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  await restore(other).click();
  await expectEditorValue(other, '#review-source', '共同底稿。');
  await fillEditor(other, '#review-source', '独立修订。');
  await expect.poll(async () => {
    const { drafts } = await readStorage(page);
    return drafts.some(d => d.id !== original.id && d.text.includes('独立修订。'));
  }).toBe(true);
  expect((await readStorage(page)).drafts.find(d => d.id === original.id)?.text).toBe(original.text);
  await other.close();
});

test('a remote opt-out before write acknowledgement cannot report a successful save', async ({ page, context }) => {
  // Suppress the other tab's storage notification before the UI subscribes.
  await page.addInitScript(() => {
    window.addEventListener('storage', event => event.stopImmediatePropagation());
  });
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  const other = await context.newPage();
  await openTab(other);
  await page.evaluate(() => {
    const put = IDBObjectStore.prototype.put;
    IDBObjectStore.prototype.put = function (...args) {
      const request = put.apply(this, args);
      if (this.name === 'drafts') {
        IDBObjectStore.prototype.put = put;
        this.transaction.addEventListener('complete', event => {
          event.stopImmediatePropagation();
          window.acknowledgeDraft = () => this.transaction.oncomplete(event);
        }, { once: true });
      }
      return request;
    };
  });
  const source = '尚未确认写入。';
  await fillEditor(page, '#review-source', source);
  await page.waitForFunction(() => typeof window.acknowledgeDraft === 'function');
  await expect(page.getByTestId('local-draft-status')).toContainText('正在暂存');
  await expect(other.getByTestId('local-draft-toggle')).toBeChecked();
  await other.getByTestId('local-draft-toggle').uncheck();
  await page.evaluate(() => window.acknowledgeDraft());
  await expect(page.getByTestId('local-draft-status')).not.toContainText('正在暂存');
  expect(await page.getByTestId('local-draft-toggle').isChecked()).toBe(false);
  await expect(page.getByTestId('local-draft-status')).not.toContainText('已暂存到当前浏览器');
  expect((await readStorage(page)).drafts).toEqual([]);
  await other.close();

  // Re-enable without editing. A saved indicator must mean the same text survives a reload.
  await page.getByTestId('local-draft-toggle').check();
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  await page.reload();
  await page.getByTestId('local-draft-restore-btn').click();
  await expectEditorValue(page, '#review-source', source);
});

test('a late serialization after effect cleanup cannot evict the newer saved result', async ({ page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await page.evaluate(() => {
    const post = Worker.prototype.postMessage;
    window.serializations = 0;
    Worker.prototype.postMessage = function (request, ...args) {
      if (request?.includeCanonical && ++window.serializations === 1) {
        window.finishOld = () => this.dispatchEvent(new MessageEvent('message', {
          data: { id: request.id, canonical: null, digest: 'a'.repeat(64), capExceeded: true },
        }));
        return;
      }
      return post.call(this, request, ...args);
    };
  });
  await fillEditor(page, '#review-source', '旧稿'.repeat(2200));
  await page.waitForFunction(() => typeof window.finishOld === 'function');
  await fillEditor(page, '#review-source', '新稿'.repeat(2200));
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器');
  const saved = await readStorage(page);
  expect(saved.drafts[0].text).toContain('新稿');
  // Allow the idle effect to settle before delivering the stale reply.
  await page.waitForTimeout(LOCAL_DRAFT_DEBOUNCE_MS + 50);
  expect(await page.evaluate(() => window.serializations)).toBe(2);
  const counts = await page.evaluate(async () => {
    const before = window.serializations;
    window.finishOld();
    const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
    await frame();
    await frame();
    // A visibility flush reuses the current bytes without another Worker call.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
    delete document.visibilityState;
    await frame();
    return [before, window.serializations];
  });
  expect(counts[1]).toBe(counts[0]);
  expect((await readStorage(page)).drafts).toEqual(saved.drafts);
});
