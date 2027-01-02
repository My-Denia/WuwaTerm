import { lane, openPairs } from '../helpers/editor.mjs';
import { test, expect } from '@playwright/test';
import { serializeWorkfile } from '../../lib/manuscript.js';
import { msg } from '../../lib/messages.ts';
import { downloadFrom, openWorkbench } from '../helpers/semantic-routes.mjs';
import { expectEditorValue, fillEditor, openReview } from '../helpers/editor.mjs';

// Edit transactions in the review workbench (contracts/workbench-state/edit-transactions.json): an edit that crosses one
// alignment boundary takes only the crossed entries out, says so, and one undo brings them back; a deleted translation keeps
// its source anchor; a saved manuscript holds only the kept alignments; nothing reaches browser storage.
const m = msg('zh');
const SOURCE = '甲一。\n\n甲二。\n\n甲三。';
const TARGET = 'One.\n\nTwo.\n\nThree.';
const ALIGNMENTS = [
  { source: { start: 0, end: 3, text: '甲一。' }, target: { start: 0, end: 4, text: 'One.' } },
  { source: { start: 5, end: 8, text: '甲二。' }, target: { start: 6, end: 10, text: 'Two.' } },
  { source: { start: 10, end: 13, text: '甲三。' }, target: { start: 12, end: 18, text: 'Three.' } },
];
const rows = page => lane(page, 'source');
const paired = page => rows(page).filter({ hasText: '已对应' });
const undo = page => page.getByRole('button', { name: m.review.undo, exact: true });

async function openAligned(page) {
  await openWorkbench(page);
  const file = serializeWorkfile({ source: SOURCE, target: TARGET, direction: 'en', alignments: ALIGNMENTS, choices: [], history: [] });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'aligned.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expectEditorValue(page, '#review-source', SOURCE);
  await openReview(page);
  await openPairs(page);
  await expect(paired(page)).toHaveCount(3);
}

test('an edit across one alignment boundary keeps the untouched alignment, and one undo restores the crossed ones', async ({ page }) => {
  await openAligned(page);
  // Deleting '。\n\n甲' joins the first two paragraphs: it crosses the end of 甲一。 and the start of 甲二。 only.
  await page.locator('#review-source').evaluate(el => el.__cm6View.dispatch({ changes: { from: 2, to: 6 } }));
  await expect(paired(page)).toHaveCount(1);
  await expect(paired(page).first()).toContainText('甲三。');
  await expect(lane(page, 'target').last()).toContainText('Three.');
  await expect(rows(page).filter({ hasText: '待确认' })).toHaveCount(2);

  // The saved manuscript holds the one kept alignment, shifted to the new text.
  const saved = JSON.parse((await downloadFrom(page, m.review.save)).text);
  expect(saved.source).toBe('甲一二。\n\n甲三。');
  expect(saved.translation_state.units.filter(u => u.t && u.record.before === undefined).map(({ s, t }) => [s, t]))
    .toEqual([[[6, 9], [12, 18]]]);
  expect(Array.from(saved.target).slice(12, 18).join('')).toBe('Three.');

  await undo(page).click();
  await expectEditorValue(page, '#review-source', SOURCE);
  await expect(paired(page)).toHaveCount(3);
  await expect(rows(page)).toHaveCount(3);
  await expect(page.locator('.notice-state')).toHaveText(m.notices.undoLocal);

  // A deleted translation keeps its source anchor as an untranslated alignment; the others stay.
  await page.locator('#review-target').evaluate(el => el.__cm6View.dispatch({ changes: { from: 6, to: 10 } }));
  await expect(rows(page)).toHaveCount(3);
  await expect(rows(page).nth(1)).toContainText('甲二。');
  await expect(rows(page).nth(1)).toContainText(m.review.waiting);
  await expect(rows(page).nth(2)).toContainText('已对应 ↔ 2');
  await expect(lane(page, 'target').nth(1)).toContainText('Three.');

  // Crossing every entry detaches every translation but keeps the exact words.
  await fillEditor(page, '#review-source', '甲');
  await expect(paired(page)).toHaveCount(0);
  await expectEditorValue(page, '#review-target', 'One.\n\n\n\nThree.');

  const storage = await page.evaluate(async () => ({
    local: localStorage.length,
    session: sessionStorage.length,
    idb: typeof indexedDB?.databases === 'function' ? (await indexedDB.databases()).length : 0,
  }));
  expect(storage).toEqual({ local: 0, session: 0, idb: 0 });
});

test('CM6 local incremental edits (including multi-change and CRLF) remap alignments identically to the contract', async ({ page }) => {
  await openWorkbench(page);
  const crlfSource = '甲一。\r\n\r\n甲二。\r\n\r\n甲三。';
  const crlfTarget = 'One.\r\n\r\nTwo.\r\n\r\nThree.';
  const crlfAlignments = [
    { source: { start: 0, end: 3, text: '甲一。' }, target: { start: 0, end: 4, text: 'One.' } },
    { source: { start: 7, end: 10, text: '甲二。' }, target: { start: 8, end: 12, text: 'Two.' } },
    { source: { start: 14, end: 17, text: '甲三。' }, target: { start: 16, end: 22, text: 'Three.' } },
  ];
  const file = serializeWorkfile({
    source: crlfSource,
    target: crlfTarget,
    direction: 'en',
    alignments: crlfAlignments,
    choices: [],
    history: [],
  });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'aligned-crlf.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expect(page.locator('#review-source[data-editor-surface="cm6"]')).toBeVisible();
  await openReview(page);
  await openPairs(page);
  await expect(paired(page)).toHaveCount(3);

  // Local CM6 single edit and multi-change edit inside paragraph 1:
  // A changed unit retains its translation but is excluded from trusted legacy links.
  await page.evaluate(() => {
    const view = document.querySelector('#review-source').__cm6View;
    view.dispatch({ changes: { from: 1, to: 1, insert: '甲' } });
  });
  await expect(rows(page).first()).toContainText('原文已改');
  await expect(paired(page)).toHaveCount(2);
  await page.evaluate(() => {
    const view = document.querySelector('#review-source').__cm6View;
    view.dispatch({ changes: [{ from: 1, to: 1, insert: '乙' }, { from: 3, to: 3, insert: '丙' }] });
  });
  await expect(rows(page).first()).toContainText('原文已改');
  await expect(paired(page)).toHaveCount(2);

  const saved = JSON.parse((await downloadFrom(page, m.review.save)).text);
  expect(saved.source).toBe('甲乙甲一丙。\n\n甲二。\n\n甲三。');
  expect((await downloadFrom(page, m.review.exportTxt)).text).toBe(crlfTarget);
  const { units } = saved.translation_state;
  expect(units[0].record.before).toBe('');
  expect(units[0].t).toEqual([0, 4]);
  expect(units.map(({ s: [a, b] }) => Array.from(saved.source).slice(a, b).join('').trim())).toEqual(['甲乙甲一丙。', '甲二。', '甲三。']);
});

test('composition commits once and a cancelled candidate leaves no undo step', async ({ page }) => {
  await openWorkbench(page);
  const source = page.locator('#review-source');
  await fillEditor(page, '#review-source', '🌊甲');
  await source.focus();
  const compose = async text => source.evaluate(async (el, text) => {
    const view = el.__cm6View;
    el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
    view.dispatch({ changes: { from: 2, to: 3, insert: 'yi' } });
    view.dispatch({ changes: { from: 2, to: 4, insert: text } });
    el.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: text }));
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }, text);
  await compose('乙');
  await expectEditorValue(page, '#review-source', '🌊乙');
  await compose('乙');
  await undo(page).click();
  await expectEditorValue(page, '#review-source', '🌊甲');
  expect(JSON.parse((await downloadFrom(page, m.review.save)).text).source).toBe('🌊甲');
});
