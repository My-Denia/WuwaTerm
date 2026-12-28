// Pasting a text over 2,000 characters: one press translates it, with progress and translation in the editor pane.
import { test, expect } from '@playwright/test';
import { BASE, DOCUMENT, S, SE, downloadFrom, installRoutes, longPair, openWorkbench, switchTo } from '../helpers/semantic-routes.mjs';
import { doneTexts } from '../helpers/document-fake.mjs';
import { expectEditorContains, expectEditorValue, fillEditor, openMoreLookups, openParts, readEditorSelection } from '../helpers/editor.mjs';

const CAPABILITIES = ['semantic-review-v1', 'translation-context-v1', 'knowledge-retrieval-v1', 'prompt-references-v1', DOCUMENT];
const SIZES = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];
const LANGUAGES = [{ code: 'zh', button: '中文', s: S }, { code: 'en', button: 'English', s: SE }];
/** Where the source box is scrolled to, and the toolbar rows a phone shows. */
const sourceScroll = page => page.locator('[data-editor-id="review-source"] .cm-scroller').evaluate(el => el.scrollTop);
const toolbarRows = page => page.locator('.editor-toolbar button:visible').evaluateAll(buttons => new Set(buttons.map(b => Math.round(b.getBoundingClientRect().top))).size);
const copyButton = (page, language) => page.getByRole('button', { name: language.code === 'zh' ? '复制译文' : 'Copy translation', exact: true });
/** The run counter once every segment is in: "2/2", never "1/2" or "12/22". */
const FINISHED = /(?<!\d)(\d+)\/\1(?!\d)/u;

/** What the user sees at that moment, optionally in dark mode too; CI uploads it with the browser results. */
async function shot(page, testInfo, name, { dark = false } = {}) {
  const capture = file => page.screenshot({ path: testInfo.outputPath(`${file}.png`), animations: 'disabled' });
  await capture(name);
  if (!dark) return;
  await page.emulateMedia({ colorScheme: 'dark' });
  await capture(`${name}-dark`);
  await page.emulateMedia({ colorScheme: 'light' });
}

async function openQuick(page, size, language, options = {}) {
  await page.setViewportSize(size);
  const rec = await installRoutes(page, { capabilities: CAPABILITIES, ...options });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await switchTo(page, language.button);
  await openMoreLookups(page);
  await expect(page.getByTestId('knowledge-lookup')).toBeVisible({ timeout: 15_000 });
  return rec;
}

async function paste(page, text) {
  await fillEditor(page, '#review-source', text);
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'manuscript');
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
      const tag = `${size.width}-${language.code}`;
      await shot(page, testInfo, `1-before-paste-${tag}`);
      await paste(page, longPair(3).source);
      // The action is on screen as soon as the text lands, before anything scrolls to it.
      await expect(startButton(page, language)).toBeInViewport({ ratio: 1 });
      await expect(startButton(page, language)).toBeEnabled();
      // The pasted article is shown from its beginning, not from where the caret was left.
      await expect.poll(() => sourceScroll(page)).toBe(0);
      if (size.width === 390) expect(await toolbarRows(page)).toBe(1);
      await shot(page, testInfo, `2-pasted-${tag}`);

      await startButton(page, language).focus();
      await page.keyboard.press('Enter');
      await expect.poll(() => rec.translations.length).toBe(2);
      await expect(page.getByTestId('translate-run')).toBeVisible();
      await expect(page.getByTestId('translate-run').getByRole('button', { name: language.s.pause, exact: true })).toBeFocused();
      await expectEditorContains(page, '#review-target', 'Translated 1.');
      // Progress and translation are on screen together.
      await expect(page.getByTestId('translate-run')).toBeInViewport();
      // The whole box, so that what is written or drafted at its top is read without scrolling.
      await expect(page.locator('[data-editor-id="review-target"]')).toBeInViewport({ ratio: 1 });
      await shot(page, testInfo, `3-translating-${tag}`, { dark: language.code === 'zh' });

      // The visible run reports the remaining two passages without building a hidden filter.
      await expect(page.locator('.translate-run .run-count')).toContainText('1/3');
      await expect(page.locator('#workspace-inspector')).toBeHidden();
      await expect(page.getByTestId('segment-filter-bar')).toHaveCount(0);
      // Segments not reached yet are not reported as unpaired, by the banner or by a segment card.
      await expect(page.locator('.mismatch-banner')).toHaveCount(0);
      await expect(page.locator('.segment-chip').filter({ hasText: language.s.segManual })).toHaveCount(0);
      await expect(copyButton(page, language)).toHaveCount(0);

      release();
      await finished(page);
      await expectEditorContains(page, '#review-target', `Translated ${rec.translations.length}.`);
      await expect(copyButton(page, language)).toBeInViewport({ ratio: 1 });
      await shot(page, testInfo, `4-done-${tag}`, { dark: language.code === 'zh' });
      expect(rec.translations.map(body => body.to)).toEqual(rec.translations.map(() => 'en'));
    });
  }
}

test('a paused translation has one way to continue and a scrolled source box is left where the user put it', async ({ page }, testInfo) => {
  const [zh] = LANGUAGES;
  let release;
  const hold = new Promise(resolve => { release = resolve; });
  const rec = await openQuick(page, SIZES[0], zh, { translateHold: { 2: hold } });
  await paste(page, longPair(3).source);
  await expect.poll(() => sourceScroll(page)).toBe(0);
  await page.locator('[data-editor-id="review-source"] .cm-scroller').evaluate(el => { el.scrollTop = 300; });
  const at = await sourceScroll(page);
  expect(at).toBeGreaterThan(0);
  await startButton(page, zh).click();
  await expect.poll(() => rec.translations.length).toBe(2);
  await page.getByRole('button', { name: zh.s.pause, exact: true }).click();
  await expect(page.getByRole('button', { name: zh.s.resumeTranslate, exact: true })).toHaveCount(1);
  await expect(page.locator('.mismatch-banner')).toHaveCount(0);
  expect(await sourceScroll(page)).toBe(at);
  await shot(page, testInfo, '6-paused-1440-zh');
  const show = page.getByTestId('review-toggle');
  await openParts(page);
  const pending = page.locator('[data-segment-filter="untranslated"]');
  await expect(pending).toBeVisible();
  await expect(pending).toHaveAttribute('data-segment-count', '2');
  await pending.click();
  const list = page.getByTestId('segment-filter-list');
  await expect(list).toBeVisible();
  const expand = page.getByTestId('segment-filter-bar').locator('[aria-expanded]');
  await expand.click();
  await expect(list).toBeHidden();
  await expand.click();
  await expect(list).toBeVisible();
  await expect(pending).toHaveAttribute('aria-pressed', 'true');
  await page.locator('[data-inspector-tab="terms"]').click();
  await openParts(page);
  await expect(pending).toHaveAttribute('aria-pressed', 'true');
  await show.click();
  await expect(page.getByTestId('segment-filter-bar')).toHaveCount(0);
  await openParts(page);
  await expect(pending).toHaveAttribute('aria-pressed', 'true');
  await show.click();
  release();
  await expect(page.locator('.run-phase')).toContainText('2/');
  await expect(page.getByRole('button', { name: zh.s.resumeTranslate, exact: true })).toHaveCount(1);
  await page.getByRole('button', { name: zh.s.resumeTranslate, exact: true }).click();
  await finished(page);
});

test('a translation that stops before its first segment offers only continue', async ({ page }) => {
  const [zh] = LANGUAGES;
  await openQuick(page, SIZES[0], zh, { translateFailures: { 1: { status: 503, body: { status: 'unavailable', reason: 'llm_unavailable' } } } });
  await paste(page, longPair(3).source);
  await startButton(page, zh).click();
  const status = page.locator('.run-phase');
  await expect(status).toContainText(zh.s.translateUnavailable);
  await expect(status).toContainText(zh.s.resumeTranslate);
  // The cause is said once.
  expect((await status.innerText()).split('不可用')).toHaveLength(2);
  await expect(page.getByRole('button', { name: zh.s.resumeTranslate, exact: true })).toHaveCount(1);
  await expect(startButton(page, zh)).toHaveCount(0);
  await page.getByRole('button', { name: zh.s.resumeTranslate, exact: true }).click();
  await finished(page);
});

test('a translation cut off by the network says so and what to do', async ({ page }) => {
  const [zh] = LANGUAGES;
  await openQuick(page, SIZES[0], zh);
  let offline = true;
  await page.route('**/api/documents/translations', route => (offline ? route.abort('internetdisconnected') : route.fallback()));
  await paste(page, longPair(3).source);
  await startButton(page, zh).click();
  await expect(page.locator('.run-phase')).toContainText('网络连接失败');
  await expect(page.locator('.run-phase')).toContainText('检查网络');
  offline = false;
  await page.getByRole('button', { name: zh.s.resumeTranslate, exact: true }).click();
  await finished(page);
});

test('an English article under the automatic direction goes to Chinese', async ({ page }) => {
  const [zh] = LANGUAGES;
  const rec = await openQuick(page, SIZES[0], zh);
  await paste(page, longPair(3).target);
  await startButton(page, zh).click();
  await finished(page);
  expect(rec.translations.length).toBeGreaterThan(1);
  expect(rec.translations.map(body => body.to)).toEqual(rec.translations.map(() => 'zh'));
});

test('a revised translation is replaced only after confirming, and undo brings it back', async ({ page }) => {
  const [zh] = LANGUAGES;
  const rec = await openQuick(page, SIZES[0], zh);
  const source = longPair(3).source;
  await paste(page, source);
  // One undo takes the pasted article back out, with the caret where it was before the paste.
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expectEditorValue(page, '#review-source', '');
  expect(await readEditorSelection(page, '#review-source')).toMatchObject({ start: 0, end: 0 });
  await paste(page, source);
  await startButton(page, zh).click();
  await finished(page);

  const revised = 'My own revision of the translation.';
  await fillEditor(page, '#review-target', revised);
  const longer = `${source}\n\n新增的一句合成内容。`;
  await fillEditor(page, '#review-source', longer);
  const update = page.getByRole('button', { name: '重译全文', exact: true });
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

test('a saved manuscript opened again goes on with only what was not translated', async ({ page, context }) => {
  const [zh] = LANGUAGES;
  const { source } = longPair(3);
  await openQuick(page, SIZES[0], zh, { translateFailures: { 2: { status: 503, body: { status: 'unavailable', reason: 'llm_unavailable' } } } });
  await paste(page, source);
  await startButton(page, zh).click();
  await expect(page.locator('.run-phase')).toContainText(zh.s.translateUnavailable);
  const saved = await downloadFrom(page, '保存稿件');

  // A new page has no run in memory: what still waits comes from the file.
  const again = await context.newPage();
  const rec = await openWorkbench(again, { capabilities: CAPABILITIES, translate: () => 'The rest.' });
  await again.getByLabel('选择稿件文件').setInputFiles({ name: saved.name, mimeType: 'application/json', buffer: Buffer.from(saved.text) });
  await expect(again.locator('.notice-state')).toContainText('稿件已打开');
  await again.getByRole('button', { name: zh.s.resumeTranslate, exact: true }).click();
  await finished(again);
  await expectEditorContains(again, '#review-target', 'Translated 1.');
  await expectEditorContains(again, '#review-target', 'The rest.');
  // Every request names the first paragraph as done and asks only for what follows it.
  for (const body of rec.translations) {
    expect(doneTexts(body)[0]).toContain(source.split('\n\n')[0]);
    expect(body.scope.every(range => range.start >= body.done[0].end)).toBe(true);
  }
});
