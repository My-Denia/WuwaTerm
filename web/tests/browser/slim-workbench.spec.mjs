// The manuscript workbench shows one thing to do at each step; the review panel stays closed until it is asked for.
import { test, expect } from '@playwright/test';
import { serializeWorkfile } from '../../lib/manuscript.js';
import { fill } from '../../lib/messages.ts';
import { BASE, S, SE, downloadFrom, installRoutes, longPair, openManuscript, plan, switchTo } from '../helpers/semantic-routes.mjs';
import { expectEditorContains, expectEditorValue, fillEditor, lane, openPairs, readEditorSelection } from '../helpers/editor.mjs';

const SIZES = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];

/** What the user sees in that state, light and dark; CI uploads it with the browser results. */
async function shot(page, testInfo, name) {
  for (const scheme of ['light', 'dark']) {
    await page.emulateMedia({ colorScheme: scheme });
    await page.screenshot({ path: testInfo.outputPath(`${name}-${scheme}.png`), animations: 'disabled' });
  }
  await page.emulateMedia({ colorScheme: 'light' });
}

async function open(page, size, options = {}) {
  await page.setViewportSize(size);
  const rec = await installRoutes(page, options);
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
  await expect.poll(() => rec.capabilityCalls, { timeout: 15_000 }).toBeGreaterThan(0);
  return rec;
}

const panel = page => page.locator('#workspace-inspector');
const toggle = page => page.getByTestId('review-toggle');

for (const size of SIZES) {
  test(`quick mode continues around a paired duplicate at ${size.width}px`, async ({ page }) => {
    const rec = await open(page, size);
    await openManuscript(page, { review: false });
    await fillEditor(page, '#review-source', '甲说。\n\n乙答。\n\n甲说。');
    await fillEditor(page, '#review-target', 'My own final line.');
    await openPairs(page);
    await lane(page, 'source').nth(2).click();
    await lane(page, 'target').first().click();
    await page.getByRole('button', { name: '配成一组', exact: true }).click();
    await expect(lane(page, 'source').nth(2)).toContainText('已对应 ↔ 1');
    await page.locator('.mode-switch button').first().click();
    await page.locator('.quick-run').getByRole('button', { name: S.resumeTranslate, exact: true }).click();
    await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'manuscript');
    await expectEditorContains(page, '#review-target', 'Translated 1.');
    await expectEditorContains(page, '#review-target', 'My own final line.');
    await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toHaveCount(0);
    expect(rec.translations.map(body => plan(body).text).join('\n\n')).toBe('甲说。\n\n乙答。');
  });

  test(`each step offers its own next action at ${size.width}px`, async ({ page }, testInfo) => {
    let release;
    const hold = new Promise(resolve => { release = resolve; });
    const rec = await open(page, size, { translateHold: { 2: hold } });
    const tag = `${size.width}`;

    // Nothing pasted: quick translation has no tool row, an empty manuscript offers import alone.
    await expect(page.locator('.editor-toolbar')).toHaveCount(0);
    await expect(page.getByTestId('tools-menu')).toHaveCount(0);
    await expect(page.getByTestId('inspect-selection')).toHaveCount(0);
    await expect(page.locator('.quick-run button')).toHaveText(['翻译全文']);
    await shot(page, testInfo, `1-empty-quick-${tag}`);
    await openManuscript(page, { review: false });
    await expect(panel(page)).toBeHidden();
    await expect(toggle(page)).toHaveCount(0);
    await expect(page.locator('.draft-actions button')).toHaveText(['导入稿件']);
    await shot(page, testInfo, `1-empty-manuscript-${tag}`);

    // Pasted: translate is the next step; nothing to check yet.
    await fillEditor(page, '#review-source', longPair(3).source);
    const start = page.getByRole('button', { name: S.translateLong, exact: true });
    await expect(start).toBeEnabled();
    await expect(page.locator('.editor-toolbar').getByRole('button', { name: '查证选区', exact: true })).toBeVisible();
    await expect(toggle(page)).toHaveCount(0);
    await expect(panel(page)).toBeHidden();
    await shot(page, testInfo, `2-pasted-${tag}`);

    // Translating: the run's own controls, the panel still closed.
    await start.click();
    await expect.poll(() => rec.translations.length).toBe(2);
    await expect(page.getByRole('button', { name: S.pause, exact: true })).toBeVisible();
    await expectEditorContains(page, '#review-target', 'Translated 1.');
    await expect(toggle(page)).toHaveCount(0);
    await expect(panel(page)).toBeHidden();
    await shot(page, testInfo, `3-translating-${tag}`);
    // Paused, the check is offered again at once, even with a segment still on its way.
    await page.getByRole('button', { name: S.pause, exact: true }).click();
    await expect(toggle(page)).toHaveText('检查译文');
    release();
    await page.getByRole('button', { name: S.resumeTranslate, exact: true }).click();

    // Translated: copy or check, side by side; checking is offered, not opened.
    const copy = page.getByRole('button', { name: '复制译文', exact: true });
    await expect(copy).toBeVisible({ timeout: 30_000 });
    await expect(toggle(page)).toHaveText('检查译文');
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'false');
    await expect(panel(page)).toBeHidden();
    if (size.width === 1440) {
      // Side by side, the short translation's box is as tall as the long source's.
      const [a, b] = await page.locator('.editor-panes .cm-scroller').evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().height));
      expect(Math.abs(a - b)).toBeLessThanOrEqual(1);
    }
    await copy.scrollIntoViewIfNeeded();
    await shot(page, testInfo, `4-translated-${tag}`);

    // Checking: opening asks the server for nothing; closing leaves focus on the button.
    await toggle(page).click();
    await expect(panel(page)).toBeVisible();
    await expect(toggle(page)).toHaveAttribute('aria-expanded', 'true');
    expect(rec.reviews).toHaveLength(0);
    await expect(page.getByText(S.notices.translateRunDone, { exact: true })).toHaveCount(0);
    if (size.width === 390) {
      const tab = page.locator('#inspector-tab-review');
      await expect(tab).toBeFocused();
      await expect(tab).toBeInViewport({ ratio: 1 });
      await page.keyboard.press('ArrowRight');
      await expect(page.locator('#inspector-tab-terms')).toBeFocused();
      await page.keyboard.press('ArrowLeft');
      await expect(tab).toBeFocused();
    }
    await shot(page, testInfo, `5-checking-${tag}`);
    if (size.width === 390) {
      await page.getByRole('button', { name: '返回译文', exact: true }).click();
      await expect(toggle(page)).toBeFocused();
    }
    await toggle(page).click();
    await expect(panel(page)).toBeHidden();
    await expect(toggle(page)).toBeFocused();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);

    if (size.width === 1440) {
      await switchTo(page, 'English');
      await expect(page.getByRole('button', { name: 'Check translation', exact: true })).toBeVisible();
      await page.getByRole('button', { name: 'Check translation', exact: true }).click();
      // A long draft that was never checked shows the check button and no empty result block.
      await expect(page.locator('.long-tools .long-terms button')).toBeVisible();
      await expect(page.getByRole('heading', { name: SE.termTrackTitle })).toHaveCount(0);
      await page.screenshot({ path: testInfo.outputPath('5-checking-1440-english.png'), animations: 'disabled' });
    }
  });
}

for (const size of SIZES) {
  test(`check the last name and last occurrence in context at ${size.width}px`, async ({ page }, testInfo) => {
    // Once this tab opens, a deployment can replace the binary on the server.
    let downloads = 0;
    await page.context().route('**/wasm/**', route =>
      ++downloads === 1 ? route.continue() : route.abort('failed'));
    const rec = await open(page, size);
    await openManuscript(page, { review: false });
    const names = Array.from({ length: 48 }, (_, i) => '故人' + String.fromCharCode(0x4e01 + i));
    const source = names.flatMap(name => Array.from({ length: 9 }, (_, i) => name + '：来吧🌙' + i)).join('\n\n');
    const target = names.flatMap(() => Array.from({ length: 9 }, (_, i) => (i ? 'Traveller' : 'Rover') + ': Here 🌙' + i)).join('\n\n');
    await fillEditor(page, '#review-source', source);
    await fillEditor(page, '#review-target', target);
    await openPairs(page);
    await page.getByRole('button', { name: S.confirmOrder, exact: true }).click();
    await toggle(page).click();
    const check = panel(page).locator('[data-layer="consistency"]');
    const word = check.getByRole('combobox');
    await expect(word.locator('option')).toHaveCount(48);
    await word.selectOption(names.at(-1));
    const position = check.getByRole('spinbutton');
    await expect(position).toHaveAttribute('max', '8');
    await position.fill('8');
    await expect(check.locator('.consistency-context')).toContainText('Here 🌙8');
    await expect(check.getByRole('button')).toHaveCount(4);
    if (size.width === 390) await switchTo(page, 'English');
    await expect(word).toHaveValue(names.at(-1));
    await expect(position).toHaveValue('8');
    await check.screenshot({ path: testInfo.outputPath(`names-${size.width}.png`), animations: 'disabled' });
    await check.getByRole('button', { name: /432/u }).click();
    await expect.poll(async () => (await readEditorSelection(page, '#review-source')).start).toBe(source.lastIndexOf(names.at(-1)));
    await expect.poll(async () => (await readEditorSelection(page, '#review-target')).start).toBe(target.lastIndexOf('Traveller'));
    await expectEditorValue(page, '#review-target', target);
    expect(downloads).toBe(1);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    expect(rec.translations).toHaveLength(0);
    expect(rec.reviews).toHaveLength(0);
  });

  test(`follow the actual partner through long lines, crossed pairs and undo at ${size.width}px`, async ({ page }, testInfo) => {
    const rec = await open(page, size);
    await openManuscript(page, { review: false });
    const source = '今汐抵达今州。\n\n漂泊者停下脚步。\n\n今汐抵达今州。';
    const target = 'Jinhsi reached Jinzhou. '.repeat(8) + 'It was raining.\n\nThe Rover stopped.\n\nJinhsi reached Jinzhou.';
    const file = serializeWorkfile({ source, target, direction: 'en', alignments: null, choices: [], history: [] });
    await page.getByLabel('选择稿件文件').setInputFiles({ name: 'story.json', mimeType: 'application/json', buffer: Buffer.from(file) });
    await openPairs(page);
    const left = lane(page, 'source');
    const right = lane(page, 'target');
    const act = name => page.getByRole('button', { name, exact: true }).click();
    await expect(left).toHaveCount(3);
    await expect(right.first()).not.toContainText('raining');
    await page.locator('.pair-tools').screenshot({ path: testInfo.outputPath(`compare-${size.width}.png`), animations: 'disabled' });
    await act('下一处待核对（3）');
    await expect(left.first()).toHaveAttribute('aria-pressed', 'true');
    await expect(right.first()).toHaveAttribute('aria-current', 'true');
    await expect(right.first()).toContainText('raining');
    const positions = await page.locator('.pair-lanes li').evaluateAll(rows => rows.map(row => row.getBoundingClientRect().top));
    expect(positions.slice(0, 3)).toEqual(positions.slice(3));
    await act('确认这一对');
    await expect(left.first()).toContainText('已对应 ↔ 1');
    await act('下一处待核对（2）');
    await expect(left.nth(1)).toHaveAttribute('aria-pressed', 'true');
    await right.last().click();
    await act('配成一组');
    await expect(left.nth(1)).toContainText('已对应 ↔ 3');
    await left.nth(1).click();
    await expect(right.last()).toHaveAttribute('aria-current', 'true');
    await page.locator('.pair-tools').screenshot({ path: testInfo.outputPath(`crossed-${size.width}.png`), animations: 'disabled' });
    await act('定位到正文');
    await expect.poll(async () => (await readEditorSelection(page, '#review-target')).start).toBe(target.lastIndexOf('Jinhsi'));
    await act('撤销修订');
    await expect(left.nth(1)).toContainText('待确认 ↔ 2');
    await expectEditorValue(page, '#review-source', source);
    await expectEditorValue(page, '#review-target', target);
    expect(rec.translations).toHaveLength(0);
  });

  test(`pair repeated passages across splits, undo and reopen at ${size.width}px`, async ({ page }) => {
    const rec = await open(page, size);
    await openManuscript(page, { review: false });
    const a = '甲🙂\n\n甲🙂\n\n乙\n\n丙';
    const b = 'Same\n\nSame\n\nThird';
    await fillEditor(page, '#review-source', a);
    await fillEditor(page, '#review-target', b);
    await openPairs(page);
    const sources = lane(page, 'source');
    const targets = lane(page, 'target');
    const act = name => page.getByRole('button', { name, exact: true }).click();

    // Two source occurrences to one target. Undo and redo keep the unselected occurrence separate.
    await sources.first().click();
    await sources.nth(1).click();
    await targets.first().click();
    await act('配成一组');
    await expect(sources).toHaveCount(3);
    await act('撤销修订');
    await expect(sources).toHaveCount(4);
    await act('重做修订');
    await expect(sources.first()).toContainText('已对应 ↔ 1');
    await sources.first().click();
    await act('解除对应');
    await expect(sources).toHaveCount(4);
    await expect(targets).toHaveCount(3);

    // Skip only the second copy, then bind two identical translations to the first.
    await sources.nth(1).click();
    await act('跳过选段');
    await sources.first().click();
    await targets.first().click();
    await targets.nth(1).click();
    await act('配成一组');
    await expect(targets).toHaveCount(2);
    await sources.nth(2).click();
    await targets.last().click();
    await act('配成一组');
    await sources.last().click();
    await act('留待翻译');

    const states = ['已对应 ↔ 1', '已跳过', '已对应 ↔ 2', '待翻译'];
    await expect(sources).toContainText(states);
    await expectEditorValue(page, '#review-source', a);
    await expectEditorValue(page, '#review-target', b);
    expect(rec.translations).toEqual([]);
    const saved = await downloadFrom(page, '保存稿件');
    await page.reload();
    await expect(page.locator('.pool-strip')).toContainText('/60');
    await openManuscript(page, { review: false });
    await page.getByLabel('选择稿件文件').setInputFiles({ name: saved.name, mimeType: 'application/json', buffer: Buffer.from(saved.text) });
    await openPairs(page);
    await expect(sources).toContainText(states);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await act(S.resumeTranslate);
    await expectEditorValue(page, '#review-target', b + '\n\nTranslated 1.');
    expect(rec.translations.map(body => plan(body).text.trim())).toEqual(['丙']);
  });
}

test('jump through repeated passages, extend a selection and follow a distant partner on a phone', async ({ page }) => {
  const rec = await open(page, SIZES[1]);
  await openManuscript(page, { review: false });
  const a = Array(217).fill('原文🙂').join('\n\n');
  const b = Array(217).fill('Translation.').join('\n\n');
  await fillEditor(page, '#review-source', a);
  await fillEditor(page, '#review-target', b);
  await openPairs(page);
  const root = page.locator('#pair-list');
  const act = name => root.getByRole('button', { name, exact: true }).click();
  const left = lane(page, 'source');
  const right = lane(page, 'target');
  const jump = page.getByRole('combobox', { name: '跳转到段落', exact: true });
  await expect(root).toContainText('全部 217 组');
  await expect(left).toHaveCount(100);
  await left.last().click();
  await page.keyboard.press('Shift+ArrowDown');
  await expect(left.first()).toBeFocused();
  await expect(left.first()).toHaveAttribute('aria-pressed', 'true');
  await expect(right.first()).toContainText('101 ·');
  await act('原文 100–101');
  await expect(left.last()).toBeFocused();
  await right.last().click();
  await act('配成一组');
  await expect(page.getByRole('combobox', { name: '原文 · 跳转到段落' })).toBeVisible();
  await expect(left.last()).toContainText('已对应 ↔ 100');
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();

  await jump.selectOption({ label: '201–217' });
  await act('下一处待核对（217）');
  await expect(left.first()).toContainText('201 ·');
  await expect(right.first()).toHaveAttribute('aria-current', 'true');
  await left.first().click();
  await jump.selectOption({ label: '1–100' });
  await left.nth(2).click();
  await right.first().press('End');
  await expect(right.last()).toBeFocused();
  await expect(right.last()).toContainText('217 ·');
  await right.last().click();
  await act('配成一组');
  await expect(right.last()).toContainText('已对应 ↔ 3');
  await right.last().click();
  await expect(left.nth(2)).toHaveAttribute('aria-current', 'true');
  await expect(left.nth(2)).toContainText('已对应 ↔ 217');
  await act('定位到正文');
  await expect.poll(async () => (await readEditorSelection(page, '#review-target')).start).toBe(b.lastIndexOf('Translation.'));
  await expectEditorValue(page, '#review-source', a);
  await expectEditorValue(page, '#review-target', b);
  expect(await page.evaluate(() => document.body.scrollWidth <= window.innerWidth)).toBe(true);
  expect(rec.translations).toHaveLength(0);
  expect(rec.reviews).toHaveLength(0);
});

test('continue a long manuscript at the changed pair without erasing a manual translation', async ({ page }, testInfo) => {
  const rec = await open(page, SIZES[1]);
  await openManuscript(page, { review: false });
  const text = Array.from({ length: 112 }, (_, i) => '漂泊者和今汐穿过隧道，正准备返回今州。' + i).join('\n\n');
  const kept = Array.from({ length: 112 }, (_, i) => 'They were heading back to Jinzhou. ' + i).join('\n\n');
  await fillEditor(page, '#review-source', text);
  await fillEditor(page, '#review-target', kept);
  await openPairs(page);
  await page.getByRole('button', { name: S.confirmOrder, exact: true }).click();
  await page.locator('#review-source').evaluate(el => {
    const view = el.__cm6View ?? el.cmView.view;
    const from = view.state.doc.toString().lastIndexOf('今汐');
    view.dispatch({ changes: { from, to: from + 2, insert: '长离' } });
  });
  const run = page.locator('.long-run');
  await expect(run).toContainText('之前的译文已保留');
  await expect(run.getByText(/删掉/u)).toHaveCount(0);
  await openPairs(page);
  const changed = lane(page, 'source').last();
  await expect(changed).toContainText('112 · 原文已改');
  await expect(changed).toHaveAttribute('aria-pressed', 'false');
  await changed.click();
  await expect(lane(page, 'target').last()).toHaveAttribute('aria-current', 'true');
  await shot(page, testInfo, 'kept-after-revision');
  await run.getByRole('button', { name: '确认这一对', exact: true }).click();
  await expect(run).not.toContainText('之前的译文已保留');
  await expect(lane(page, 'source').last()).toContainText('112 · 已对应');
  await expectEditorValue(page, '#review-target', kept);
  expect(rec.translations).toHaveLength(0);
  expect(rec.reviews).toHaveLength(0);
});

test('a part that has to be split by hand is counted on the closed panel and is the first thing it shows', async ({ page }, testInfo) => {
  const rec = await open(page, SIZES[0]);
  await openManuscript(page, { review: false });
  await fillEditor(page, '#review-source', longPair(3).source);
  // Typing or pasting one paragraph gives no information about which of
  // three sources it belongs to. No translation is offered on that basis.
  await page.locator('#review-target').click();
  await page.keyboard.type('One.');
  const pairing = page.locator('button[aria-controls="pair-list"]');
  await expect(pairing).toContainText('待确认');
  await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toHaveCount(0);
  await fillEditor(page, '#review-target', 'All of it in one paragraph.');
  await expect(pairing).toContainText('待确认');
  await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toHaveCount(0);
  await expect(toggle(page)).toBeVisible();
  expect(rec.translations).toHaveLength(0);
  // One paragraph more than the source: not a translation that could be carried on.
  await fillEditor(page, '#review-target', 'One.\n\nTwo.\n\nThree.\n\nFour.');
  await expect(toggle(page)).toHaveText('检查译文 · 1');
  await expect(panel(page)).toBeHidden();
  // Just pasted: counted, but not yet called a mismatch.
  const notice = page.locator('.manual-split-notice');
  await expect(notice).toHaveCount(0);
  await toggle(page).click();
  const banner = page.locator('.mismatch-banner');
  await expect(banner).toBeInViewport();
  const [bannerBox, checksBox] = [await banner.boundingBox(), await page.locator('.long-tools').boundingBox()];
  expect(bannerBox.y).toBeLessThan(checksBox.y);
  expect(rec.reviews).toHaveLength(0);
  await shot(page, testInfo, '5-split-needed-1440');
  // Asked once, the reason and the next step stay next to the texts after the panel is closed.
  await toggle(page).click();
  await expect(notice).toContainText('对不上');
  await shot(page, testInfo, '5-split-notice-1440');
  await notice.getByRole('button', { name: S.mismatchOpen, exact: true }).click();
  await expect(panel(page)).toBeVisible();
  await expect(notice).toHaveCount(0);
});

test('missing paragraphs that are not the last ones are chosen, and only they are translated', async ({ page }) => {
  const rec = await open(page, SIZES[0]);
  await openManuscript(page, { review: false });
  const { source } = longPair(3);
  await fillEditor(page, '#review-source', source);
  await fillEditor(page, '#review-target', 'Kept.');
  await openPairs(page);
  await lane(page, 'source').nth(2).click();
  await lane(page, 'target').first().click();
  await page.getByRole('button', { name: '配成一组', exact: true }).click();
  await expect(lane(page, 'source').nth(2)).toContainText('已对应 ↔ 1');
  expect(rec.translations).toHaveLength(0);
  await page.getByRole('button', { name: S.resumeTranslate, exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Translated 1.\n\nTranslated 2.\n\nKept.');
  expect(rec.translations.map(body => plan(body).text)).toEqual(source.split('\n\n').slice(0, 2));
});

test('a reopened half translation goes on from the next paragraph, and only when asked', async ({ page }) => {
  const rec = await open(page, SIZES[0]);
  await openManuscript(page, { review: false });
  const { source } = longPair(3);
  // A file with no alignment history cannot assert that the one translation
  // is the first. Confirm once and leave the rest pending.
  const saved = serializeWorkfile({ source, target: 'Kept.', direction: 'en', alignments: null, choices: [], history: [] });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'half.json', mimeType: 'application/json', buffer: Buffer.from(saved) });
  await expectEditorContains(page, '#review-target', 'Kept.');
  const next = page.getByRole('button', { name: S.resumeTranslate, exact: true });
  await expect(next).toHaveCount(0);
  await openPairs(page);
  await lane(page, 'source').first().click();
  await lane(page, 'target').first().click();
  await page.getByRole('button', { name: '配成一组', exact: true }).click();
  await expect(next).toHaveClass(/primary-button/);
  expect(rec.translations).toHaveLength(0);
  await next.click();
  await expectEditorValue(page, '#review-target', 'Kept.\n\nTranslated 1.\n\nTranslated 2.');
  expect(rec.translations.map(body => plan(body).text)).toEqual(source.split('\n\n').slice(1));
  // The break between two of its paragraphs deleted by hand with all words kept: nothing is left to translate and a pure
  // line join raises no mismatch notice; there is no continue offer and the model is asked nothing.
  await page.locator('#review-target').evaluate(el => {
    const view = el.__cm6View ?? el.cmView?.view;
    const at = view.state.doc.toString().indexOf('\n\nTranslated 2.');
    view.dispatch({ changes: { from: at, to: at + 2, insert: ' ' } });
  });
  await expectEditorValue(page, '#review-target', 'Kept.\n\nTranslated 1. Translated 2.');
  await expect(page.getByText(fill(S.translateNotices.mismatch, { lines: '3–5' }))).toHaveCount(0);
  await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toHaveCount(0);
  await expect(page.getByTestId('ask-missing')).toHaveCount(0);
  await expect(page.locator('.run-phase')).toHaveCount(0);
  expect(rec.translations).toHaveLength(2);
  // The exact splice is inside the last unit. It retains its partner despite being on the same visual line.
  await page.locator('#review-target').evaluate(el => {
    const view = el.__cm6View ?? el.cmView?.view;
    const at = view.state.doc.toString().indexOf('Translated 2.');
    view.dispatch({ changes: { from: at, to: at + 'Translated 2.'.length, insert: 'Edited 2.' } });
  });
  await expectEditorValue(page, '#review-target', 'Kept.\n\nTranslated 1. Edited 2.');
  await openPairs(page);
  await expect(lane(page, 'source')).toContainText(['已对应 ↔ 1', '已对应 ↔ 2', '已对应 ↔ 3']);
  await expect(lane(page, 'target').last()).toContainText('Edited 2.');
  await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toHaveCount(0);
  expect(rec.translations).toHaveLength(2);
});

test('a run whose reply adds a blank line still pairs via ownership, while pasting without ownership shows paragraph counts', async ({ page }) => {
  // One reply carries an extra paragraph: ownership knows which source paragraph it came from, so 0 mismatch warnings appear.
  await open(page, SIZES[0], { translate: (_, n) => (n === 1 ? 'Extra.\n\nParagraph.' : `Translated ${n}.`) });
  await openManuscript(page, { review: false });
  const { source } = longPair(3);
  await fillEditor(page, '#review-source', source);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Extra.\n\nParagraph.\n\nTranslated 2.\n\nTranslated 3.', { timeout: 30_000 });
  await expect(page.locator('.manual-split-notice')).toHaveCount(0);
  await toggle(page).click();
  await expect(page.locator('.mismatch-banner')).toHaveCount(0);

  // Pasting the same mismatched paragraph counts into a fresh manuscript (no ownership record) still warns with paragraph counts.
  await open(page, SIZES[0]);
  await openManuscript(page, { review: false });
  await fillEditor(page, '#review-source', source);
  await fillEditor(page, '#review-target', 'Extra.\n\nParagraph.\n\nTranslated 2.\n\nTranslated 3.');
  await toggle(page).click();
  await expect(page.locator('.mismatch-banner .mismatch-title')).toContainText('原文 3 段、译文 4 段');
  await toggle(page).click();
  await expect(page.locator('.manual-split-notice')).toContainText('原文 3 段、译文 4 段');
});
