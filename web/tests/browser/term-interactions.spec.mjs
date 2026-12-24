import { test, expect } from '@playwright/test';
import { openManuscript } from '../helpers/semantic-routes.mjs';
import { expectEditorValue, fillEditor, openInspectorTab, openReview } from '../helpers/editor.mjs';
import { fixture, freshApiReport } from '../fixtures/manuscript.mjs';
import { fulfillDocument } from '../helpers/document-fake.mjs';

const BASE = process.env.WUWATERM_BROWSER_URL ?? '';

const POOL = {
  status: 'available',
  translation_enabled: true,
  terms: { used: 0, limit: 100, remaining: 100 },
  translations: { used: 0, limit: 100, remaining: 100 },
  characters: { used: 0, limit: 10000, remaining: 10000 },
  reviews: { used: 0, limit: 60, remaining: 60 },
  reset_at: '2099-01-01T00:00:00Z',
};
const DEFAULT_MATCHES = [
  { zh: '今汐', en: 'Jinhsi', category: 'character', reason: 'exact', score: 100 },
  { zh: '今汐（白夜）', en: 'Jinhsi', category: 'character', reason: 'fuzzy', score: 85 },
];

async function open(page, query = '', matches = DEFAULT_MATCHES) {
  const requests = { terms: 0, reviews: 0 };
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: ['document-translation-v1'], request_id: 'synthetic' } });
    if (path === '/api/pool') return route.fulfill({ json: POOL });
    if (path === '/api/terms') {
      requests.terms += 1;
      return route.fulfill({ json: {
        request_id: 'terms-test-req',
        matches,
      } });
    }
    if (path === '/api/reviews') {
      requests.reviews += 1;
      const body = route.request().postDataJSON();
      return route.fulfill({ json: freshApiReport(fixture(body.source, body.target, body.direction).report) });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/' + (query ? `?q=${encodeURIComponent(query)}` : ''));
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  return requests;
}

test('term results keep the response order, with one card for rows that read the same', async ({ page }) => {
  const matches = [
    { zh: '声骸', en: 'Echo', category: 'item', reason: 'fuzzy', score: 40 },
    { zh: '今汐', en: 'Jinhsi', category: 'character', reason: 'exact', score: 100 },
    { zh: '声骸', en: 'Echo', category: 'echo', reason: 'fuzzy', score: 40 },
    { zh: '穗波', en: 'Baizhi', category: 'character', reason: 'fuzzy', score: 72 },
  ];
  const requests = await open(page, '', matches);
  await page.locator('#term-query').fill('候选');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  const rows = page.locator('.terms-results .term-result');
  await expect(rows.locator('.term-pair strong')).toHaveText(['声骸', '今汐', '穗波']);
  await expect(rows.locator('.term-pair span')).toHaveText(['Echo', 'Jinhsi', 'Baizhi']);
  await expect(rows.locator('dl > div:nth-child(1) dd')).toHaveText(['物品、声骸', 'character', 'character']);
  await expect(page.locator('.terms-results .result-summary')).toHaveText('找到 3 条匹配');
  // Category and match type only: the score is a ranking number, not how sure the answer is.
  await expect(rows.locator('dl > div')).toHaveCount(6);
  expect(requests.terms).toBe(1);
});

test('moving a no-match query asks before replacing unsaved work, stops the old translation and ignores a late result', async ({ page }) => {
  await page.addInitScript(() => {
    const originalFetch = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(String(input), location.href).pathname === '/api/documents/translations') {
        window.oldTranslationSignal = init.signal;
        return originalFetch(input, { ...init, signal: undefined });
      }
      return originalFetch(input, init);
    };
  });
  let release;
  const held = new Promise(resolve => { release = resolve; });
  await open(page, '', []);
  await page.route('**/api/documents/translations', async route => {
    await held;
    await fulfillDocument(route, route.request().postDataJSON(), 'Old result', { requestId: 'old-translation' });
  });
  try {
    await page.locator('#review-source').fill('旧输入');
    await page.getByRole('button', { name: '翻译全文', exact: true }).click();
    await expect(page.getByRole('button', { name: '翻译中…', exact: true })).toBeVisible();
    await page.locator('#term-query').fill('新查询');
    await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
    await page.getByRole('button', { name: '转到翻译', exact: true }).click();
    // The typed source is unsaved work in the shared document, so moving the query asks first.
    const dialog = page.getByRole('dialog', { name: '用查询词替换当前原文？' });
    await dialog.getByRole('button', { name: '替换原文', exact: true }).click();
    expect(await page.evaluate(() => window.oldTranslationSignal.aborted)).toBe(true);
    await expect(page.locator('#review-source')).toHaveValue('新查询');
    // The page may drop the late body unread, which ends the request as failed and leaves `response.finished()` unsettled.
    const settled = new Promise(resolve => {
      const done = request => { if (new URL(request.url()).pathname === '/api/documents/translations') resolve(); };
      page.on('requestfinished', done);
      page.on('requestfailed', done);
    });
    release();
    await settled;
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(page.locator('#review-source')).toHaveValue('新查询');
    await expect(page.locator('#review-target')).toHaveValue('');
    await expect(page.locator('.translation-result')).toHaveCount(0);
    // One undo brings the replaced source back.
    await page.getByRole('button', { name: '撤销修订', exact: true }).click();
    await expect(page.locator('#review-source')).toHaveValue('旧输入');
  } finally {
    release();
  }
});

test('term match actions: copy and insert into the source', async ({ page }) => {
  await open(page);
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  const first = page.locator('.terms-results .term-result').first();
  await expect(first).toContainText('今汐');
  await expect(first).toContainText('Jinhsi');

  // Term actions exist and meet >= 40px touch height
  const insertBtn = first.getByRole('button', { name: '填入翻译', exact: true });
  await expect(insertBtn).toBeVisible();
  await expect(first.getByRole('button', { name: '送去审校', exact: true })).toHaveCount(0);
  const chipBox = await insertBtn.boundingBox();
  expect(chipBox?.height).toBeGreaterThanOrEqual(40);

  // Insert appends to the source of the one document, as one undoable edit.
  await insertBtn.click();
  await expect(page.locator('#review-source')).toHaveValue('今汐');
  await expect(page.locator('#review-source')).toBeFocused();
  await insertBtn.click();
  await expect(page.locator('#review-source')).toHaveValue('今汐 今汐');
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expect(page.locator('#review-source')).toHaveValue('今汐');

  // Manuscript review moves term lookup into the right-hand Inspector tab and offers copying only.
  await openManuscript(page);
  await expect(page.locator('#term-lookup-body')).toBeHidden();
  await openInspectorTab(page, 'terms');
  await expect(first).toBeVisible();
  await expect(first.getByRole('button', { name: '填入翻译', exact: true })).toHaveCount(0);
  await expect(first.getByRole('button', { name: '复制中文', exact: true })).toBeVisible();
});

test('query clear button resets input and results on demand without form button override', async ({ page }) => {
  await open(page);
  await page.locator('#term-query').fill('今汐');
  const clearBtn = page.locator('.clear-input');
  await expect(clearBtn).toBeVisible();
  const box = await clearBtn.boundingBox();
  expect(box?.height).toBeGreaterThanOrEqual(40);
  expect(box?.width).toBeGreaterThanOrEqual(40);
  await clearBtn.click();
  await expect(page.locator('#term-query')).toHaveValue('');
  await expect(clearBtn).toBeHidden();
  await expect(page.locator('.terms-results')).toHaveCount(0);

  // Erasing query with backspace removes q from URL
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page).toHaveURL(/\/\?q=%E4%BB%8A%E6%B1%90/);
  await page.locator('#term-query').fill('');
  await expect(page).toHaveURL(/^http:\/\/[^/?]+(?:\/)?$/);
});

test('URL parameter ?q=... initializes and triggers term lookup on mount', async ({ page }) => {
  const requests = await open(page, '今汐');
  await expect(page.locator('#term-query')).toHaveValue('今汐');
  await expect(page.locator('.terms-results')).toBeVisible();
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');
  expect(requests.terms).toBe(1);

  // Refresh re-runs the URL-carried term lookup, matching the product note
  // ("a refresh re-runs the term lookup carried in the URL").
  await page.reload();
  await expect(page.locator('#term-query')).toHaveValue('今汐');
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');
  expect(requests.terms).toBe(2);
});

test('editing a submitted nonempty query drops q so return cannot rerun the stale lookup', async ({ page }) => {
  const requests = await open(page);
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page).toHaveURL(/\/\?q=%E4%BB%8A%E6%B1%90/);
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');

  // Editing to a different nonempty query marks the previous results stale without flashing
  // back to idle, while dropping q from the URL so navigation cannot resurrect it.
  await page.locator('#term-query').fill('声骸');
  await expect(page).toHaveURL(/^http:\/\/[^/?]+(?:\/?)$/);
  await expect(page.locator('.terms-results')).toHaveAttribute('data-stale', 'true');
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');

  // Internal links stop carrying the stale query
  await expect(page.locator('.runtime-drawer a[href^="/limits"]')).toHaveAttribute('href', '/limits');

  // Round trip through /limits restores neither the stale query nor its results
  await page.locator('.nav-links a[href*="/limits"]').click();
  await expect(page).toHaveURL(/\/limits$/);
  await page.locator('.document-top .back-link').click();
  await expect(page).toHaveURL(/^http:\/\/[^/?]+(?:\/?)$/);
  await expect(page.locator('#term-query')).toHaveValue('');
  await expect(page.locator('.terms-results')).toHaveCount(0);
  expect(requests.terms).toBe(1);
});

test('tweaking a term query keeps stale results through loading until new results arrive or input empties', async ({ page }) => {
  let release;
  let call = 0;
  await open(page);
  await page.route('**/api/terms*', async route => {
    call += 1;
    if (call === 1) {
      return route.fulfill({ json: { request_id: 'req-t1', matches: DEFAULT_MATCHES } });
    }
    await new Promise(resolve => { release = resolve; });
    return route.fulfill({
      json: {
        request_id: 'req-t2',
        matches: [{ zh: '声骸', en: 'Echo', category: 'item', reason: 'exact', score: 100 }],
      },
    });
  });

  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');
  await expect(page.locator('.terms-results')).not.toHaveAttribute('data-stale', 'true');

  // Tweaking the query keeps the prior results visible in a stale state.
  await page.locator('#term-query').fill('声骸');
  await expect(page.locator('.terms-results')).toHaveAttribute('data-stale', 'true');
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');

  // Submitting keeps the prior results visible (stale) while loading instead of flashing to empty.
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.locator('.terms-results')).toHaveAttribute('data-stale', 'true');
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');
  await expect.poll(() => typeof release === 'function').toBe(true);

  release();
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Echo');
  await expect(page.locator('.terms-results')).not.toHaveAttribute('data-stale', 'true');

  // Emptying the input clears back to idle.
  await page.locator('#term-query').fill('   ');
  await expect(page.locator('.terms-results')).toHaveCount(0);
});

test('clear draft in review workbench empties manuscript and undo restores it', async ({ page }) => {
  await open(page);
  await openManuscript(page);
  await fillEditor(page, '#review-source', '测试原文');
  await fillEditor(page, '#review-target', 'Test target');
  const clearBtn = page.getByRole('button', { name: '清空稿件', exact: true });
  await expect(clearBtn).toBeEnabled();
  await clearBtn.click();
  await expectEditorValue(page, '#review-source', '');
  await expectEditorValue(page, '#review-target', '');
  await expect(page.locator('.notice-state')).toContainText('已清空稿件');

  // Undo restores the cleared draft
  const undoBtn = page.getByRole('button', { name: '撤销修订', exact: true });
  await expect(undoBtn).toBeEnabled();
  await undoBtn.click();
  await expectEditorValue(page, '#review-source', '测试原文');
  await expectEditorValue(page, '#review-target', 'Test target');

  // Empty alignments array is also treated as clearable work
  await openReview(page);
  await page.locator('.alignment-panel > summary').click();
  await page.getByRole('button', { name: '清空对应', exact: true }).click();
  await fillEditor(page, '#review-source', '');
  await fillEditor(page, '#review-target', '');
  await expect(clearBtn).toBeEnabled();
  await clearBtn.click();
  await expect(page.locator('.notice-state')).toContainText('已清空稿件');

  // Whitespace-only manuscript is also treated as clearable work
  await fillEditor(page, '#review-source', '   \n  ');
  await expect(clearBtn).toBeEnabled();
  await clearBtn.click();
  await expectEditorValue(page, '#review-source', '');
});

test('section pills have at least 40px touch targets and allow direct navigation', async ({ page }) => {
  await open(page);
  const pills = page.locator('.section-pills .section-pill');
  await expect(pills).toHaveCount(2);
  for (let i = 0; i < 2; i += 1) {
    const box = await pills.nth(i).boundingBox();
    expect(box?.height).toBeGreaterThanOrEqual(40);
  }
  await expect(pills.nth(0)).toHaveAttribute('href', '#terms-title');
  await expect(pills.nth(1)).toHaveAttribute('href', '#workspace-title');
  await pills.nth(1).click();
  await expect(page).toHaveURL(/#workspace-title$/);
});

test('document return link preserves query parameter across navigation', async ({ page }) => {
  await open(page);
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');

  // The shared-pool explanation in the runtime drawer links to limits with ?q=
  await page.getByRole('button', { name: '详情', exact: true }).click();
  const drawer = page.getByRole('dialog', { name: '详情' });
  await expect(drawer.getByRole('link', { name: '了解额度' })).toHaveAttribute('href', '/limits?q=%E4%BB%8A%E6%B1%90');
  await drawer.getByRole('button', { name: '关闭', exact: true }).click();
  await expect(drawer).toBeHidden();

  // Navigate to limits via topbar link
  await page.locator('.nav-links a[href*="/limits"]').click();
  await expect(page).toHaveURL(/\/limits\?q=%E4%BB%8A%E6%B1%90/);

  // Limits footer link to privacy also carries ?q=
  const privacyFooterLink = page.locator('footer a[href*="/privacy"]');
  await expect(privacyFooterLink).toHaveAttribute('href', '/privacy?q=%E4%BB%8A%E6%B1%90');

  // Return via back link
  await page.locator('.document-top .back-link').click();
  await expect(page).toHaveURL(/\/\?q=%E4%BB%8A%E6%B1%90/);
  await expect(page.locator('#term-query')).toHaveValue('今汐');
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');

  // Guarded leave with active draft also preserves ?q=
  await page.locator('#review-source').fill('草稿');
  await page.locator('.nav-links a[href*="/privacy"]').click();
  const leaveDialog = page.getByRole('dialog', { name: '离开此页？' });
  await expect(leaveDialog).toBeVisible();
  await leaveDialog.getByRole('button', { name: '仍要离开', exact: true }).click();
  await expect(page).toHaveURL(/\/privacy\?q=%E4%BB%8A%E6%B1%90/);

  // Privacy document links to limits also carry ?q=
  const limitsLinks = page.locator('main a[href*="/limits"]');
  await expect(limitsLinks).not.toHaveCount(0);
  const count = await limitsLinks.count();
  for (let i = 0; i < count; i += 1) {
    await expect(limitsLinks.nth(i)).toHaveAttribute('href', '/limits?q=%E4%BB%8A%E6%B1%90');
  }

  await page.locator('.document-top .back-link').click();
  await expect(page).toHaveURL(/\/\?q=%E4%BB%8A%E6%B1%90/);
});

test('findings display excerpt labels and verdict badges', async ({ page }) => {
  await open(page);
  await openManuscript(page);
  await fillEditor(page, '#review-source', '今汐在。');
  await fillEditor(page, '#review-target', 'Jinhsi is here.');
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await page.getByRole('button', { name: '全部 1', exact: true }).click();
  await expect(page.locator('.review-findings .term-result')).toHaveCount(1);
  const finding = page.locator('.review-findings .term-result').first();
  await expect(finding.locator('.verdict-badge')).toBeVisible();
  await expect(finding.locator('.excerpt-tag').nth(0)).toHaveText('原文');
  await expect(finding.locator('.excerpt-tag').nth(1)).toHaveText('译文');
});
