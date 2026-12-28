// What a person wrote stays theirs: unifying a name skips it, however the paragraph is cut up afterwards.
import { expect, test } from '@playwright/test';
import { lane, openPairs, expectEditorValue, fillEditor, openInspectorTab, openMenu, readEditorValue, setEditorSelection } from '../helpers/editor.mjs';
import { msg } from '../../lib/messages.ts';
import { plan } from '../helpers/document-fake.mjs';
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

/** Make the name the same everywhere: add it to the terms, look at the preview, apply. */
async function unify(page) {
  await setEditorSelection(page, '#review-source', 0, 2);
  await openMenu(page, 'tools-menu');
  await page.getByTestId('lookup-selection').press('Enter');
  await expect(page.locator('#term-query')).toHaveValue('秧秧');
  await page.getByTestId('use-term-pair').press('Enter');
  await page.locator('#my-terms-source').fill('秧秧');
  await page.locator('#my-terms-target').fill('Yangyang');
  await page.getByRole('button', { name: '保存并预览全文' }).press('Enter');
  const apply = page.getByTestId('term-preview').getByRole('button', { name: /应用所选/ });
  await expect(apply).toBeEnabled();
  await apply.press('Enter');
  await expect(page.getByTestId('term-applied')).toBeVisible();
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

/** Four paragraphs, each opening with the same misspelt name, just translated. `more` is added to each paragraph. */
async function openTranslated(page, more = '') {
  await page.setViewportSize({ width: 1440, height: 900 });
  await openWorkbench(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1', DOCUMENT],
    translate: (body, n) => more && n === 3 ? 'Revised line 3.' : plan(body).text.split('\n\n').map(text => line(text[4])).join('\n\n'),
  });
  await page.route('**/api/terms/localized?*', route => {
    const query = new URL(route.request().url()).searchParams;
    return route.fulfill({ json: {
      query: query.get('q'), source_lang: query.get('source_lang'), request_id: 'synthetic-lookup',
      matches: [{ zh: '秧秧的信', en: 'A Letter from Yangyang', ja: null, ko: null, category: 'item', match_kind: 'prefix' }],
    } });
  });
  // Asked when a translation is confirmed, for the version the memory keeps with it.
  await page.route('**/api/meta', route => route.fulfill({ status: 503, json: { status: 'unavailable', reason: 'not_configured' } }));
  await fillEditor(page, '#review-source', [1, 2, 3, 4].map(n => said(n) + more).join('\n\n'));
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorValue(page, TARGET, [1, 2, 3, 4].map(line).join('\n\n'));
  // Each delivery has its own identity. Inspect and explicitly divide it before
  // correcting or approving one of its paragraphs.
  await openPairs(page);
  const source = lane(page, 'source');
  if (more) {
    await expect(source).toHaveCount(2);
    await source.nth(1).click();
    await page.getByRole('button', { name: '按段拆成 2 对', exact: true }).click();
    await source.first().click();
  }
  await page.getByRole('button', { name: more ? '按段拆成 2 对' : '按段拆成 4 对', exact: true }).click();
  await expect(source).toHaveCount(4);
  await page.locator('button[aria-controls="pair-list"]').click();
}

test('a paragraph written over by hand keeps its name after it is cut in two', async ({ page }) => {
  await openTranslated(page);

  const from = (await readEditorValue(page, TARGET)).indexOf(line(2));
  await setEditorSelection(page, TARGET, from, from + 'Yanyang: Line 2'.length);
  await page.keyboard.type('Yanyang: In my own words');
  await cutAfter(page, TARGET, 'In my own words.');
  await cutAfter(page, '#review-source', '第2句。');

  await unify(page);
  const target = await readEditorValue(page, TARGET);
  expect(target).toContain('Yanyang: In my own words.');
  for (const n of [1, 3, 4]) expect(target).toContain(line(n).replace('Yanyang', 'Yangyang'));
});

test('a paragraph confirmed in the memory panel keeps its name, and the quick page asks before translating over it', async ({ page }) => {
  await openTranslated(page);
  const { memory, review, segmentFilter, translation, workspace } = msg('zh');
  await setEditorSelection(page, '#review-source', 1, 1);
  await openInspectorTab(page, 'memory');
  // Whether equal paragraphs get the same translation is another matter.
  await page.locator('.my-memory').getByRole('checkbox', { name: segmentFilter.autoPropagateToggle }).uncheck();
  await page.locator('.my-memory').getByRole('button', { name: memory.confirmSegmentButton, exact: true }).click();
  await expect(page.locator('.my-memory .my-terms-feedback')).toHaveText(memory.notices.confirmedAdded);
  await unify(page);
  const kept = [line(1), ...[2, 3, 4].map(n => line(n).replace('Yanyang', 'Yangyang'))].join('\n\n');
  await expectEditorValue(page, TARGET, kept);

  await page.getByRole('button', { name: workspace.modeQuick, exact: true }).click();
  await page.getByRole('button', { name: translation.submitIdle, exact: true }).click();
  // One confirmed unit and three manually accepted corrections are all protected.
  await expect(page.locator('#import-replace-description')).toHaveText(review.retranslateOwnBody.replace('{n}', '4'));
  await page.getByRole('button', { name: review.dialogKeep, exact: true }).click();
  await expectEditorValue(page, TARGET, kept);
  await page.getByRole('button', { name: translation.submitIdle, exact: true }).click();
  await page.getByRole('button', { name: review.retranslateConfirm, exact: true }).click();
  await expectEditorValue(page, TARGET, [1, 2, 3, 4].map(line).join('\n\n'));
});

test('paragraphs confirmed in the segment list keep their name, and their part is not translated again unasked', async ({ page }) => {
  // Over 2,000 characters, in two parts of two paragraphs.
  await openTranslated(page, '她走了很远。'.repeat(100));
  const { review, segmentFilter, workspace } = msg('zh');
  await openParts(page);
  const list = page.getByTestId('segment-filter-bar');
  await list.getByRole('button', { name: workspace.lookupShow, exact: true }).click();
  await list.getByRole('button', { name: segmentFilter.confirmOneAria.replace('{n}', '3'), exact: true }).click();
  await expect(list.locator('[data-segment-index="2"]')).toHaveAttribute('data-confirmed', 'true');
  await list.getByTestId('segment-filter-search').fill('第1句');
  await list.getByTestId('batch-confirm-clean-btn').click();
  await expect(list.getByTestId('segment-filter-feedback')).toHaveText(segmentFilter.batchConfirmed.replace('{n}', '1'));
  await unify(page);
  const now = names => names.map((name, i) => line(i + 1).replace('Yanyang', name)).join('\n\n');
  await expectEditorValue(page, TARGET, now(['Yanyang', 'Yangyang', 'Yanyang', 'Yangyang']));

  // A review window can contain multiple units. Select the third occurrence,
  // not the whole window, and check that the other three stay intact.
  await openPairs(page);
  await lane(page, 'source').nth(2).click();
  const again = page.getByRole('button', { name: S.segRetranslate + ' ↔ 3', exact: true });
  await again.click();
  await expect(page.locator('#import-replace-description')).toHaveText(review.retranslateOwnBody.replace('{n}', '1'));
  await page.getByRole('button', { name: review.dialogKeep, exact: true }).click();
  await expectEditorValue(page, TARGET, now(['Yanyang', 'Yangyang', 'Yanyang', 'Yangyang']));
  await again.click();
  await page.getByRole('button', { name: review.retranslateConfirm, exact: true }).click();
  await expectEditorValue(page, TARGET, now(['Yanyang', 'Yangyang', 'Yanyang', 'Yangyang']).replace(line(3), 'Revised line 3.'));
});
