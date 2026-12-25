import { test, expect } from '@playwright/test';
import { BASE, installRoutes, openManuscript } from '../helpers/semantic-routes.mjs';
import { expectEditorValue, fillEditor, openInspectorTab } from '../helpers/editor.mjs';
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

test('1. click Restore after reload recovers full manuscript and replaces the old record', async ({ page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '今汐在今州城巡视。');
  await fillEditor(page, '#review-target', 'Jinhsi patrols Jinzhou City.');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  const before = await readStorage(page);
  expect(before.drafts).toHaveLength(1);
  const oldId = before.drafts[0].id;

  // Reload: saved locally, so reload proceeds cleanly and shows the recovery bar without auto-overwriting.
  await page.reload();
  await expect(page.getByTestId('local-draft-recovery')).toBeVisible({ timeout: 10_000 });
  await expect(page.getByTestId('local-draft-recovery')).toContainText('今汐在今州城巡视');

  // Click Restore: full content comes back and old record is deleted only after the new tab writes its own copy.
  await page.getByTestId('local-draft-restore-btn').click();
  await expectEditorValue(page, '#review-source', '今汐在今州城巡视。', { timeout: 15_000 });
  await expectEditorValue(page, '#review-target', 'Jinhsi patrols Jinzhou City.');
  await expect(page.getByTestId('local-draft-recovery')).toHaveCount(0);
  await expect.poll(async () => {
    const s = await readStorage(page);
    return { count: s.drafts.length, hasOld: s.drafts.some(r => r.id === oldId) };
  }, { timeout: 10_000 }).toEqual({ count: 1, hasOld: false });
});

test('2. turning off clears the table and stops another open tab from writing', async ({ context, page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '第一页内容。');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  const page2 = await context.newPage();
  await openTab(page2);
  await expect(page2.getByTestId('local-draft-toggle')).toBeChecked();
  await fillEditor(page2, '#review-source', '第二页内容。');
  await expect(page2.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  // Turn off in Tab 1: flag removed, table cleared, Tab 2 flips off via storage event and stops writing.
  await page.getByTestId('local-draft-toggle').uncheck();
  await expect(page2.getByTestId('local-draft-toggle')).not.toBeChecked({ timeout: 10_000 });
  await expect.poll(async () => (await readStorage(page)).drafts.length, { timeout: 10_000 }).toBe(0);
  expect((await readStorage(page)).local['wuwaterm.localDraftEnabled']).toBeUndefined();

  // Further edits in Tab 2 must not write back to IndexedDB.
  await fillEditor(page2, '#review-source', '关闭后在第二页继续编辑。');
  await page2.waitForTimeout(1100);
  expect((await readStorage(page2)).drafts).toHaveLength(0);
  await page2.close();
});

test('3. two tabs editing simultaneously never overwrite each other', async ({ context, page }) => {
  await openTab(page);
  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '第一章原文。');
  await fillEditor(page, '#review-target', 'Chapter 1 target.');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  const page2 = await context.newPage();
  await openTab(page2);
  // Tab 1 holds its Web Lock, so Tab 2 does not show Tab 1's active draft as abandoned.
  await expect(page2.getByTestId('local-draft-recovery')).toHaveCount(0);
  await fillEditor(page2, '#review-source', '第二章原文。');
  await fillEditor(page2, '#review-target', 'Chapter 2 target.');
  await expect(page2.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  // Edit Tab 1 again while Tab 2 is still open; both records coexist independently.
  await fillEditor(page, '#review-target', 'Chapter 1 revised.');
  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  await expect.poll(async () => {
    const texts = (await readStorage(page)).drafts.map(d => d.text);
    return texts.length === 2
      && texts.some(t => t.includes('Chapter 1 revised.'))
      && texts.some(t => t.includes('Chapter 2 target.'));
  }, { timeout: 10_000 }).toBe(true);
  await page2.close();
});

test('4. default off writes zero storage; when enabled, saved draft excludes personal termbase and TM', async ({ page }) => {
  const apiRequests = [];
  await openTab(page);
  page.on('request', req => { if (req.url().includes('/api/')) apiRequests.push(req.url()); });

  await expect(page.getByTestId('local-draft-toggle')).not.toBeChecked();
  expect(await readStorage(page)).toEqual({ local: {}, session: {}, idbNames: [], drafts: [] });

  await page.getByTestId('local-draft-toggle').check();
  await fillEditor(page, '#review-source', '今汐在今州城巡视。');
  await fillEditor(page, '#review-target', 'Jinhsi patrols Jinzhou City.');

  // Add a personal termbase entry.
  await openInspectorTab(page, 'terms');
  const myTerms = page.locator('.my-terms');
  const expandTerms = myTerms.getByRole('button', { name: '展开', exact: true });
  if (await expandTerms.isVisible()) await expandTerms.click();
  await myTerms.locator('#my-terms-source').fill('主C');
  await myTerms.locator('#my-terms-target').fill('PRIVATE_TERMBASE_ONLY');
  await myTerms.getByRole('button', { name: '添加条目', exact: true }).click();

  // Import a standalone translation memory entry.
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
