// What a person wrote stays theirs: unifying a name skips it, however the paragraph is cut up afterwards.
import { expect, test } from '@playwright/test';
import { expectEditorValue, fillEditor, openMenu, readEditorValue, setEditorSelection } from '../helpers/editor.mjs';
import { DOCUMENT, S, openWorkbench } from '../helpers/semantic-routes.mjs';

const TARGET = '#review-target';
const line = n => `Yanyang: Line ${n}. It goes on.`;
const said = n => `秧秧：第${n}句。她接着说。`;

/** Put the caret behind `text` and press Enter twice. */
async function cutAfter(page, selector, text) {
  const value = await readEditorValue(page, selector);
  await setEditorSelection(page, selector, value.indexOf(text) + text.length);
  await page.keyboard.press('Enter');
  await page.keyboard.press('Enter');
}

async function previewUnify(page) {
  await setEditorSelection(page, '#review-source', 0, 2);
  await openMenu(page, 'tools-menu');
  await page.getByTestId('lookup-selection').press('Enter');
  await expect(page.locator('#term-query')).toHaveValue('秧秧');
  await page.getByTestId('use-term-pair').press('Enter');
  await page.locator('#my-terms-source').fill('秧秧');
  await page.locator('#my-terms-target').fill('Yangyang');
  await page.getByRole('button', { name: '保存并预览全文' }).press('Enter');
  return page.getByTestId('term-preview');
}

test('a paragraph written over by hand keeps its name after it is cut in two', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWorkbench(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1', DOCUMENT],
    translate: () => [1, 2, 3, 4].map(line).join('\n\n'),
  });
  await page.route('**/api/terms/localized?*', route => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: {
      query: query.get('q'), source_lang: query.get('source_lang'), request_id: 'synthetic-lookup',
      matches: [{ zh: '秧秧的信', en: 'A Letter from Yangyang', ja: null, ko: null, category: 'item', match_kind: 'prefix' }],
    } });
  });
  await fillEditor(page, '#review-source', [1, 2, 3, 4].map(said).join('\n\n'));
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorValue(page, TARGET, [1, 2, 3, 4].map(line).join('\n\n'));

  const from = (await readEditorValue(page, TARGET)).indexOf(line(2));
  await setEditorSelection(page, TARGET, from, from + 'Yanyang: Line 2'.length);
  await page.keyboard.type('Yanyang: In my own words');
  await cutAfter(page, TARGET, 'In my own words.');
  await cutAfter(page, '#review-source', '第2句。');

  const preview = await previewUnify(page);
  await page.screenshot({ path: test.info().outputPath('preview.png') });
  console.log('preview:', (await preview.innerText()).replace(/\s+/gu, ' '));
  await preview.getByRole('button', { name: /应用所选/ }).press('Enter');
  await expect(page.getByTestId('term-applied')).toBeVisible();
  console.log('target:', JSON.stringify(await readEditorValue(page, TARGET)));
  const target = await readEditorValue(page, TARGET);
  expect(target).toContain('Yanyang: In my own words.');
  for (const n of [1, 3, 4]) expect(target).toContain(line(n).replace('Yanyang', 'Yangyang'));
});
