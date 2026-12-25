// What a person wrote stays theirs: unifying a name skips it, however the paragraph is cut up afterwards.
import { expect, test } from '@playwright/test';
import { expectEditorValue, fillEditor, openInspectorTab, openMenu, readEditorValue, setEditorSelection } from '../helpers/editor.mjs';
import { msg } from '../../lib/messages.ts';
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

/** The review's list of parts, which folds up again when another tab was open. */
async function openParts(page) {
  await openInspectorTab(page, 'review');
  const parts = page.locator('.segment-panel > details');
  await expect(async () => {
    if (await parts.getAttribute('open') === null) await parts.locator('summary').first().click();
    await expect(page.getByTestId('segment-filter-bar')).toBeVisible({ timeout: 500 });
  }).toPass();
}

/** Four paragraphs, each opening with the same misspelt name, just translated. */
async function openTranslated(page) {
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
}

test('a paragraph written over by hand keeps its name after it is cut in two', async ({ page }) => {
  await openTranslated(page);

  const from = (await readEditorValue(page, TARGET)).indexOf(line(2));
  await setEditorSelection(page, TARGET, from, from + 'Yanyang: Line 2'.length);
  await page.keyboard.type('Yanyang: In my own words');
  await cutAfter(page, TARGET, 'In my own words.');
  await cutAfter(page, '#review-source', '第2句。');

  const preview = await previewUnify(page);
  await preview.getByRole('button', { name: /应用所选/ }).press('Enter');
  await expect(page.getByTestId('term-applied')).toBeVisible();
  const target = await readEditorValue(page, TARGET);
  expect(target).toContain('Yanyang: In my own words.');
  for (const n of [1, 3, 4]) expect(target).toContain(line(n).replace('Yanyang', 'Yangyang'));
});

test('a paragraph confirmed in the memory panel or in the segment list keeps its name, and is not translated again unasked', async ({ page }) => {
  await openTranslated(page);
  // Read when the memory opens, for the version its entries are kept with.
  await page.route('**/api/meta', route => route.fulfill({ status: 503, json: { status: 'unavailable', reason: 'not_configured' } }));
  const { memory, review, segmentFilter, translation, workspace } = msg('zh');
  await setEditorSelection(page, '#review-source', 1, 1);
  await openInspectorTab(page, 'memory');
  // Whether equal paragraphs get the same translation is another matter.
  await page.locator('.my-memory').getByRole('checkbox', { name: segmentFilter.autoPropagateToggle }).uncheck();
  await page.locator('.my-memory').getByRole('button', { name: memory.confirmSegmentButton, exact: true }).click();
  await expect(page.locator('.my-memory .my-terms-feedback')).toHaveText(memory.notices.confirmedAdded);

  await openParts(page);
  const list = page.getByTestId('segment-filter-bar');
  await list.getByRole('button', { name: workspace.lookupShow, exact: true }).click();
  await list.getByRole('button', { name: segmentFilter.confirmOneAria.replace('{n}', '3'), exact: true }).click();
  await expect(list.locator('[data-segment-index="2"]')).toHaveAttribute('data-confirmed', 'true');
  await list.getByTestId('segment-filter-search').fill('第4句');
  await list.getByTestId('batch-confirm-clean-btn').click();
  await expect(list.getByTestId('segment-filter-feedback')).toHaveText(segmentFilter.batchConfirmed.replace('{n}', '1'));

  const preview = await previewUnify(page);
  await preview.getByRole('button', { name: /应用所选/ }).press('Enter');
  await expect(page.getByTestId('term-applied')).toBeVisible();
  const kept = [line(1), line(2).replace('Yanyang', 'Yangyang'), line(3), line(4)].join('\n\n');
  await expectEditorValue(page, TARGET, kept);

  // The review takes all four as one part: translating it again asks first, as three of them were confirmed.
  await openParts(page);
  const again = page.getByRole('button', { name: S.segRetranslate, exact: true });
  await again.click();
  await expect(page.locator('#import-replace-description')).toHaveText(review.retranslateOwnBody.replace('{n}', '3'));
  await page.getByRole('button', { name: review.dialogKeep, exact: true }).click();
  await expectEditorValue(page, TARGET, kept);
  // And so does translating the whole text, from the quick page too.
  await page.getByRole('button', { name: workspace.modeQuick, exact: true }).click();
  await page.getByRole('button', { name: translation.submitIdle, exact: true }).click();
  await expect(page.locator('#import-replace-description')).toHaveText(review.retranslateOwnBody.replace('{n}', '3'));
  await page.getByRole('button', { name: review.dialogKeep, exact: true }).click();
  await expectEditorValue(page, TARGET, kept);
  await page.getByRole('button', { name: workspace.modeManuscript, exact: true }).click();
  await openParts(page);
  await again.click();
  await page.getByRole('button', { name: review.retranslateConfirm, exact: true }).click();
  await expectEditorValue(page, TARGET, [1, 2, 3, 4].map(line).join('\n\n'));
});
