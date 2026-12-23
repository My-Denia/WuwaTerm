// Pasting a text over 2,000 characters: one press translates it, with progress and translation in the editor pane.
import { test, expect } from '@playwright/test';
import { BASE, S, SE, installRoutes, longPair, switchTo } from '../helpers/semantic-routes.mjs';
import { expectEditorContains, expectEditorValue, fillEditor } from '../helpers/editor.mjs';

const CAPABILITIES = ['semantic-review-v1', 'translation-context-v1', 'knowledge-retrieval-v1', 'prompt-references-v1'];
const SIZES = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];
const LANGUAGES = [{ code: 'zh', button: '中文', s: S }, { code: 'en', button: 'English', s: SE }];
/** The run counter once every segment is in: "2/2", never "1/2" or "12/22". */
const FINISHED = /(?<!\d)(\d+)\/\1(?!\d)/u;

/** Written under the test's own output directory, which CI uploads with the browser results. */
const shot = (page, testInfo, name) => page.screenshot({ path: testInfo.outputPath(`${name}.png`), fullPage: true });

async function openQuick(page, size, language, options = {}) {
  await page.setViewportSize(size);
  const rec = await installRoutes(page, { capabilities: CAPABILITIES, ...options });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await switchTo(page, language.button);
  await expect(page.getByTestId('retrieval-mode-select')).toBeVisible({ timeout: 15_000 });
  return rec;
}

async function paste(page, text) {
  await fillEditor(page, '#review-source', text);
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'manuscript');
  await expect(page.locator('.review-quota')).toContainText('/ 60');
  await expect(page.locator('#review-target')).toHaveAttribute('data-editor-surface', 'cm6', { timeout: 15_000 });
}

const startButton = (page, language) => page.getByRole('button', { name: language.s.translateLong, exact: true });
const finished = page => expect(page.locator('.translate-run .run-count')).toHaveText(FINISHED, { timeout: 30_000 });

for (const size of SIZES) {
  for (const language of LANGUAGES) {
    test(`a long paste at ${size.width}px (${language.code}) translates from the keyboard in one press`, async ({ page }, testInfo) => {
      let release;
      const hold = new Promise(resolve => { release = resolve; });
      const rec = await openQuick(page, size, language, { translateHold: { 2: hold } });
      await paste(page, longPair(3).source);
      await shot(page, testInfo, `long-paste-${size.width}-${language.code}`);
      // At desktop size the action is on screen as soon as the text lands, before anything scrolls to it.
      if (size.width > 1000) await expect(startButton(page, language)).toBeInViewport({ ratio: 1 });
      await page.screenshot({ path: testInfo.outputPath(`long-paste-viewport-${size.width}-${language.code}.png`) });

      await startButton(page, language).focus();
      await page.keyboard.press('Enter');
      await expect.poll(() => rec.translations.length).toBe(2);
      await expect(page.getByTestId('translate-run')).toBeVisible();
      await expect(page.getByTestId('translate-run').getByRole('button', { name: language.s.pause, exact: true })).toBeFocused();
      await expectEditorContains(page, '#review-target', 'Translated 1.');
      // Progress and translation are on screen together.
      await expect(page.getByTestId('translate-run')).toBeInViewport();
      await expect(page.locator('#review-target')).toBeInViewport();
      await page.screenshot({ path: testInfo.outputPath(`long-translating-viewport-${size.width}-${language.code}.png`) });
      await shot(page, testInfo, `long-translating-${size.width}-${language.code}`);

      release();
      await finished(page);
      await expectEditorContains(page, '#review-target', `Translated ${rec.translations.length}.`);
      expect(rec.translations.map(body => body.to)).toEqual(rec.translations.map(() => 'en'));
    });
  }
}

test('an English article under the automatic direction goes to Chinese and keeps the background setting', async ({ page }) => {
  const [zh] = LANGUAGES;
  const rec = await openQuick(page, SIZES[0], zh);
  await page.getByTestId('retrieval-mode-select').selectOption('lexical');
  await paste(page, longPair(3).target);
  await startButton(page, zh).click();
  await finished(page);
  expect(rec.translations.length).toBeGreaterThan(1);
  expect(rec.translations.map(body => [body.to, body.context.retrieval_mode]))
    .toEqual(rec.translations.map(() => ['zh', 'lexical']));
});

test('a revised translation is replaced only after confirming, and undo brings it back', async ({ page }) => {
  const [zh] = LANGUAGES;
  const rec = await openQuick(page, SIZES[0], zh);
  const source = longPair(3).source;
  await paste(page, source);
  await startButton(page, zh).click();
  await finished(page);

  const revised = 'My own revision of the translation.';
  await fillEditor(page, '#review-target', revised);
  const longer = `${source}\n\n新增的一句合成内容。`;
  await fillEditor(page, '#review-source', longer);
  const update = page.getByRole('button', { name: '按原文更新译文', exact: true });
  const dialog = page.getByRole('dialog', { name: '用新译文替换现有译文？' });
  const sent = rec.translations.length;

  await update.click();
  await dialog.getByRole('button', { name: '保留当前稿件' }).click();
  await expect(dialog).toBeHidden();
  await expectEditorValue(page, '#review-target', revised);
  await expectEditorValue(page, '#review-source', longer);
  expect(rec.translations.length).toBe(sent);

  await update.click();
  await dialog.getByRole('button', { name: '替换并翻译' }).click();
  // The first run's finished counter is still up until the new run sends.
  await expect.poll(() => rec.translations.length).toBeGreaterThan(sent);
  await finished(page);
  await expectEditorContains(page, '#review-target', `Translated ${rec.translations.length}.`);
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expectEditorValue(page, '#review-target', revised);
});
