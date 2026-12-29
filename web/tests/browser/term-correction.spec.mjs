import { expect, test } from '@playwright/test';
import { expectEditorValue, fillEditor, openMenu, setEditorSelection, openInspectorTab } from '../helpers/editor.mjs';
import { openWorkbench } from '../helpers/semantic-routes.mjs';
import { serializeWorkfile } from '../../lib/manuscript.js';
import { textSha256 } from '../../lib/workbench-protection.ts';

function importedLinks(source, target) {
  const spans = text => Array.from(text.matchAll(/[^\n]+/gu), match => ({
    start: match.index, end: match.index + match[0].length, text: match[0],
  }));
  const translations = spans(target);
  return spans(source).map((s, i) => ({ source: s, target: translations[i] }));
}

for (const [name, width, height] of [['desktop', 1440, 900], ['mobile', 390, 844]]) {
  test(`selection to term preview, selective apply and undo · ${name}`, async ({ page }) => {
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
    await page.setViewportSize({ width, height });
    const rec = await openWorkbench(page, { capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'] });
    await page.route('**/api/terms/localized?*', route => {
      const url = new URL(route.request().url());
      const query = url.searchParams.get('q');
      return route.fulfill({ json: {
        query, source_lang: url.searchParams.get('source_lang'), request_id: 'synthetic-lookup',
        matches: [{ zh: '秧秧的信', en: 'A Letter from Yangyang', ja: null, ko: null, category: 'item', match_kind: 'prefix' }],
      } });
    });
    const source = Array.from({ length: 14 }, (_, i) => `秧秧：第${i + 1}句。`).join('\n\n');
    const target = [...Array.from({ length: 13 }, (_, i) => `Yanyang: Line ${i + 1}.`), 'No speaker here.'].join('\n\n');
    const file = serializeWorkfile({ source, target, direction: 'en', alignments: importedLinks(source, target), choices: [], history: [] });
    await page.getByLabel('选择稿件文件').setInputFiles({ name: 'linked.json', mimeType: 'application/json', buffer: Buffer.from(file) });
    await expectEditorValue(page, '#review-target', target);
    const capture = async (stage, locator) => {
      await locator.evaluate(el => el.scrollIntoView({ block: 'center' }));
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width);
      if (process.env.TERM_LOOP_SHOTS) {
        await page.screenshot({ path: `${process.env.TERM_LOOP_SHOTS}/${name}-${stage}.png`, fullPage: false });
      }
    };
    await setEditorSelection(page, '#review-source', 0, 2);
    await openMenu(page, 'tools-menu');
    await page.getByTestId('lookup-selection').press('Enter');
    await expect(page.locator('#term-query')).toHaveValue('秧秧');
    const choose = page.getByTestId('use-term-pair');
    await expect(choose).toBeVisible();
    await capture('lookup', page.getByTestId('localized-terms-results'));
    await choose.press('Enter');
    await expect(page.locator('#my-terms-source')).toHaveValue('秧秧的信');
    await expect(page.locator('#my-terms-target')).toHaveValue('A Letter from Yangyang');
    await page.locator('#my-terms-source').fill('秧秧');
    await page.locator('#my-terms-target').fill('Yangyang');
    await page.getByRole('button', { name: '保存并预览全文' }).press('Enter');
    const preview = page.getByTestId('term-preview');
    await expect(preview.getByRole('checkbox')).toHaveCount(12);
    await expect(preview).toContainText('未定位到旧译 × 1');
    await expect(preview).toContainText('秧秧：第1句。');
    await preview.getByRole('button', { name: '取消全选' }).click();
    await expect(preview.getByRole('button', { name: '应用所选（0）' })).toBeDisabled();
    await preview.getByRole('spinbutton', { name: '预览页码' }).fill('2');
    await expect(preview.getByRole('checkbox')).toHaveCount(1);
    await expect(preview).toContainText('秧秧：第13句。');
    await preview.getByRole('checkbox').check();
    await preview.getByRole('button', { name: '上一页' }).click();
    await expect(preview.getByRole('button', { name: '应用所选（1）' })).toBeEnabled();
    await capture('preview', preview);
    await page.locator('#review-target').evaluate(el => {
      const view = el.__cm6View;
      view.dispatch({ changes: { from: view.state.doc.length, insert: '!' } });
    });
    await expect(preview.getByRole('button', { name: /应用所选/ })).toBeDisabled();
    await page.getByRole('button', { name: '撤销修订', exact: true }).click();
    await expectEditorValue(page, '#review-target', target);
    await preview.getByRole('button', { name: '重新检查' }).click();
    await expect(preview.getByRole('checkbox')).toHaveCount(12);
    await preview.getByRole('checkbox').first().press('Space');
    await preview.getByRole('button', { name: '应用所选（12）' }).press('Enter');
    const done = page.getByTestId('term-applied');
    await expect(done).toContainText('剩余');
    await expect(done).toContainText('重查全文');
    await expectEditorValue(page, '#review-target', target.replaceAll('Yanyang', 'Yangyang').replace('Yangyang', 'Yanyang'));
    expect(rec.reviews).toHaveLength(0);
    await capture('applied', done);
    await done.getByRole('button', { name: '重查全文' }).press('Enter');
    await expect.poll(() => rec.reviews.length).toBe(1);
    await done.getByRole('button', { name: '撤回本批改动' }).press('Enter');
    await expectEditorValue(page, '#review-target', target);
    await openInspectorTab(page, 'terms');
    await expect(page.locator('[aria-labelledby="my-terms-title"]')).toContainText('Yangyang');
    await page.route('**/api/terms/localized?*', route => route.fulfill({ json: {
      query: '秧秧', source_lang: 'zh', request_id: 'synthetic-exact',
      matches: [{ zh: '秧秧', en: 'Yangyang', ja: null, ko: null, category: 'resonator', match_kind: 'exact' }],
    } }));
    await page.locator('#term-query').press('Enter');
    await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'exact');
    await choose.click();
    await page.locator('.term-lookup .clear-input').click();
    await page.getByRole('button', { name: '保存并预览全文' }).click();
    const collision = preview.locator('[data-skip-reason="official_collision"]');
    await expect(collision).toContainText('官方同源词');
    await expect(collision).not.toContainText('official_collision');
    await expect(preview.getByRole('button', { name: /应用所选/ })).toBeDisabled();
    await expectEditorValue(page, '#review-target', target);
    expect(errors).toEqual([]);
  });
}

test('official collision preview distinguishes a protected hit from no hit', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWorkbench(page, { capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'] });
  await page.route('**/api/terms/localized?*', route => route.fulfill({ json: {
    query: '秧秧', source_lang: 'zh', request_id: 'synthetic-exact',
    matches: [{ zh: '秧秧', en: 'Yangyang', ja: null, ko: null, category: 'resonator', match_kind: 'exact' }],
  } }));
  await fillEditor(page, '#review-source', '初始。');
  await fillEditor(page, '#review-target', 'Initial.');
  // The only paragraph containing 秧秧 is protected, so the collision preview must show 0 official
  // hits plus 1 protected hit instead of looking exactly like a document with no hits at all.
  const source = '秧秧：第1句。\n\n无关段落。';
  const target = 'Yanyang: Line 1.\n\nUnrelated.';
  const workfile = serializeWorkfile({
    source, target, direction: 'en', alignments: importedLinks(source, target), choices: [], history: [],
    semantic_decisions: [], semantic_texts: [], semantic_history: [],
    segments: [], segment_choice_history: [], progress: { current: null, completed: [] },
    review_features: [], format_envelope: null,
    paragraph_protection: [{ target_index: 0, target_hash: textSha256(target.split('\n\n')[0]), origin: 'manual', source_hash: null, direction: null }],
  });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'protected.json', mimeType: 'application/json', buffer: Buffer.from(workfile) });
  const dialog = page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' });
  await expect(dialog).toBeVisible();
  await dialog.getByRole('button', { name: '导入并替换', exact: true }).click();
  await expect(dialog).toBeHidden();
  await expectEditorValue(page, '#review-source', source);
  await openInspectorTab(page, 'terms');
  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill('秧秧');
  await page.locator('#term-query').press('Enter');
  await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'exact');
  await page.getByTestId('use-term-pair').click();
  await page.getByRole('button', { name: '保存并预览全文' }).click();
  const preview = page.getByTestId('term-preview');
  const collision = preview.locator('[data-skip-reason="official_collision"]');
  await expect(collision).toContainText('官方同源词 × 0');
  await expect(collision).toContainText('已保护 × 1');
  await expect(collision).toContainText('官方词「秧秧 → Yangyang」');
  await expect(preview.getByRole('button', { name: /应用所选/ })).toBeDisabled();
});
