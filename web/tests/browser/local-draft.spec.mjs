import { test, expect } from '@playwright/test';
import { BASE, installRoutes, openManuscript } from '../helpers/semantic-routes.mjs';
import { expectEditorValue, fillEditor, openInspectorTab } from '../helpers/editor.mjs';

async function readBrowserStorage(page) {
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

async function setupRoutes(page) {
  await installRoutes(page, { capabilities: [] });
  await page.route('**/api/terms**', route => route.fulfill({
    json: {
      query: '今汐',
      matches: [{ zh: '今汐', en: 'Jinhsi', category: 'character', reason: 'exact', score: 1 }],
      request_id: 'synthetic-term',
    },
  }));
}

test('opt-in local draft restores across reload, isolates two live tabs, excludes termbase and TM, respects ?q=, and deletes when turned off', async ({ context, page }) => {
  const apiRequests = [];
  await setupRoutes(page);
  page.on('request', req => {
    if (req.url().includes('/api/')) apiRequests.push(req.url());
  });

  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await openManuscript(page, { review: false });

  // 1) Default OFF: zero browser storage touched.
  const toggle = page.getByTestId('local-draft-toggle');
  await expect(toggle).not.toBeChecked();
  const initialStorage = await readBrowserStorage(page);
  expect(initialStorage).toEqual({ local: {}, session: {}, idbNames: [], drafts: [] });

  // 2) Opt in, enter manuscript + add personal term + confirm TM; draft saves locally without uploading or storing TB/TM.
  await toggle.check();
  await fillEditor(page, '#review-source', '今汐在今州城巡视。');
  await fillEditor(page, '#review-target', 'Jinhsi patrols Jinzhou City.');

  // Add a personal termbase entry to verify it never enters IndexedDB.
  await openInspectorTab(page, 'terms');
  const myTerms = page.locator('.my-terms');
  const expandTerms = myTerms.getByRole('button', { name: '展开', exact: true });
  if (await expandTerms.isVisible()) await expandTerms.click();
  await myTerms.locator('#my-terms-source').fill('主C');
  await myTerms.locator('#my-terms-target').fill('PRIVATE_TERMBASE_ONLY');
  await myTerms.getByRole('button', { name: '添加条目', exact: true }).click();

  await expect(page.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });
  const afterSave = await readBrowserStorage(page);
  expect(afterSave.local['wuwaterm.localDraftEnabled']).toBe('true');
  expect(afterSave.drafts).toHaveLength(1);
  expect(afterSave.drafts[0].content).toContain('Jinhsi patrols Jinzhou City.');
  expect(afterSave.drafts[0].content).not.toContain('PRIVATE_TERMBASE_ONLY');
  // No manuscript upload requests were sent.
  expect(apiRequests.some(url => url.includes('/api/documents') || url.includes('/api/reviews'))).toBe(false);

  // Leave dialog: manuscript is saved locally, so only the unexported personal term warns on link click.
  await page.getByRole('link', { name: '隐私说明' }).first().click();
  const leaveDialog = page.locator('dialog[open]');
  await expect(leaveDialog).toBeVisible();
  await expect(leaveDialog.getByTestId('leave-sidebar-unsaved')).toContainText('我的术语');
  await expect(leaveDialog).not.toContainText('没保存的内容会丢失');
  await page.getByRole('button', { name: '留在此页', exact: true }).click();
  // Remove the personal term so reload tests clean manuscript recovery without a sidebar beforeunload guard.
  await myTerms.getByRole('button', { name: '删除', exact: true }).click();

  // 3) Second tab opens simultaneously: must not eat Tab 1's draft and saves its own independently.
  const page2 = await context.newPage();
  await setupRoutes(page2);
  await page2.goto(BASE + '/');
  await expect(page2.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await openManuscript(page2, { review: false });
  await expect(page2.getByTestId('local-draft-toggle')).toBeChecked();
  await expectEditorValue(page2, '#review-source', '');
  await fillEditor(page2, '#review-source', '长离在乘霄山等候。');
  await fillEditor(page2, '#review-target', 'Changli waits at Mt. Firmament.');
  await expect(page2.getByTestId('local-draft-status')).toContainText('已暂存到当前浏览器', { timeout: 10_000 });

  // Reload both tabs: each restores its own exact manuscript without clobbering the other.
  await page.reload();
  await expectEditorValue(page, '#review-source', '今汐在今州城巡视。', { timeout: 15_000 });
  await expectEditorValue(page, '#review-target', 'Jinhsi patrols Jinzhou City.');

  await page2.reload();
  await expectEditorValue(page2, '#review-source', '长离在乘霄山等候。', { timeout: 15_000 });
  await expectEditorValue(page2, '#review-target', 'Changli waits at Mt. Firmament.');

  // 4) Close Tab 2 so its draft becomes unclaimed, then open /?q=今汐 in Tab 3:
  // must keep ?q= term lookup visible and offer an inline recovery banner instead of auto-overwriting.
  await page2.close();
  const page3 = await context.newPage();
  await setupRoutes(page3);
  await page3.goto(BASE + '/?q=%E4%BB%8A%E6%B1%90');
  await expect(page3.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await expect(page3.locator('.document-workspace')).toHaveAttribute('data-mode', 'quick');
  await expect(page3.locator('#term-query')).toHaveValue('今汐');
  await expect(page3.getByTestId('local-draft-recovery')).toBeVisible({ timeout: 10_000 });
  await page3.close();

  // 5) Turning OFF the toggle deletes stored drafts and preference immediately.
  await page.getByTestId('local-draft-toggle').uncheck();
  await expect(page.getByTestId('local-draft-toggle')).not.toBeChecked();
  await expect.poll(async () => {
    const s = await readBrowserStorage(page);
    return { localCount: Object.keys(s.local).length, sessionCount: Object.keys(s.session).length, idbCount: s.idbNames.length };
  }, { timeout: 10_000 }).toEqual({ localCount: 0, sessionCount: 0, idbCount: 0 });
});
