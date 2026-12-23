// Pasting a text over 2,000 characters: what the page looks like right after, at desktop and phone width.
import { test, expect } from '@playwright/test';
import { BASE, installRoutes, longPair, switchTo } from '../helpers/semantic-routes.mjs';
import { fillEditor } from '../helpers/editor.mjs';

const CAPABILITIES = ['semantic-review-v1', 'translation-context-v1', 'knowledge-retrieval-v1', 'prompt-references-v1'];
const SIZES = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];
const LANGUAGES = [{ code: 'zh', button: '中文' }, { code: 'en', button: 'English' }];

/** Written under the test's own output directory, which CI uploads with the browser results. */
const shot = (page, testInfo, name) => page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true });

async function pasteLong(page, size, language) {
  await page.setViewportSize(size);
  const rec = await installRoutes(page, { capabilities: CAPABILITIES });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await switchTo(page, language.button);
  await fillEditor(page, '#review-source', longPair(3).source);
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'manuscript');
  await expect(page.locator('.review-quota')).toContainText('/ 60');
  return rec;
}

for (const size of SIZES) {
  for (const language of LANGUAGES) {
    test(`a long paste at ${size.width}px (${language.code})`, async ({ page }, testInfo) => {
      await pasteLong(page, size, language);
      await shot(page, testInfo, `long-paste-${size.width}-${language.code}`);
    });
  }
}
