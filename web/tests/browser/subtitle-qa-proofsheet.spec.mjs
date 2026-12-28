// Subtitle QA (`subtitle-qa-v1`) and bilingual proofsheet export (`proofsheet-export-v1`)
// end-to-end browser coverage against the real 0.4.0 WASM text kernel inside the Web Worker.
// Every /api route is a local fake; zero live quota or external requests.
import { test, expect } from '@playwright/test';
import { msg } from '../../lib/messages.ts';
import { confirmOrder, fillEditor, openReview, readEditorSelection } from '../helpers/editor.mjs';
import { downloadFrom, openMoreActions, openWorkbench } from '../helpers/semantic-routes.mjs';

const M = msg('zh');
const CAPS = ['structure-check-v1'];
const INTERNAL_CODES = [
  'invalid_duration',
  'timing_overlap',
  'duration_too_short',
  'duration_too_long',
  'cps_exceeded',
  'line_too_long',
  'too_many_lines',
  'blank_line_in_target',
  'empty_target',
  'tag_mismatch',
  'placeholder_mismatch',
  'untranslated_cue',
];

async function uploadStructuredFile(page, name, text, mimeType) {
  await page.locator('input[type="file"][accept*=".srt"]').setInputFiles({
    name,
    mimeType,
    buffer: Buffer.from(text, 'utf8'),
  });
  // Importing a new document closes the review panel.
  await expect(page.getByTestId('structured-format-bar')).toBeVisible();
  await openReview(page);
}

test('non-SRT hides Subtitle QA panel while CSV exports a BOM + formula-neutralized 5-column proofsheet', async ({ page }) => {
  await openWorkbench(page, { capabilities: CAPS });

  // Plain text manuscript: no Subtitle QA panel, no structured format bar.
  await expect(page.getByTestId('subtitle-qa-panel')).toHaveCount(0);

  // Import CSV with formula-like cells (=SUM(1,1), - 对话).
  const csvRaw = 'id,source,target\r\n1,"=SUM(1,1)","=SUM(1,1)"\r\n2,"今汐","- 对话内容"\r\n';
  await uploadStructuredFile(page, 'dialogue.csv', csvRaw, 'text/csv');
  await expect(page.getByTestId('structured-format-bar')).toBeVisible();
  await expect(page.getByTestId('subtitle-qa-panel')).toHaveCount(0);

  await openMoreActions(page);
  const exportBtn = page.getByTestId('export-proofsheet-csv');
  await expect(exportBtn).toBeVisible();
  const downloaded = await downloadFrom(page, M.structured.exportProofsheetCsv);
  expect(downloaded.name).toBe('dialogue-proofsheet.csv');
  expect(downloaded.text.startsWith('\uFEFF序号,原文,译文,状态,校对备注\r\n')).toBe(true);
  expect(downloaded.text).toContain("'=SUM(1,1)");
  expect(downloaded.text).toContain("'- 对话内容");
});

test('SRT QA renders natural findings without internal codes, recomputes on preset change, jumps to cue, collapses on 0 findings, and exports proofsheet', async ({ page }) => {
  await openWorkbench(page, { capabilities: CAPS });

  const srtWithIssues = [
    '1',
    '00:00:01,000 --> 00:00:02,000',
    '今汐在今州城外迎战残象潮。',
    '',
    '2',
    '00:00:01,500 --> 00:00:03,500',
    '=SUM(1,1)',
    '',
    '3',
    '00:00:04,000 --> 00:00:06,500',
    '- 明白，立刻出发。',
    '',
  ].join('\n');

  await uploadStructuredFile(page, 'trailer-ep01.srt', srtWithIssues, 'application/x-subrip');
  await expect(page.getByTestId('structured-format-bar')).toBeVisible();

  // Fill translations: cue 1 exceeds CJK standard CPS (22 chars / 1s = 22 CPS > 15);
  // cue 2 has timing overlap error + formula payload; cue 3 starts with "- ".
  const targetWithIssues = [
    '今汐在今州城外独自迎战大批无音区残象潮并发动技能',
    '=SUM(1,1)',
    '- 明白，立刻前往今州城支援。',
  ].join('\n\n');
  await fillEditor(page, '#review-target', targetWithIssues);
  await confirmOrder(page);

  const panel = page.getByTestId('subtitle-qa-panel');
  await expect(panel).toBeVisible();

  // Switch preset explicitly to CJK standard to test CJK CPS + line length + timing overlap.
  const presetSelect = page.getByTestId('subtitle-qa-preset');
  await presetSelect.selectOption('cjk_standard');

  const summary = page.getByTestId('subtitle-qa-summary');
  await expect(summary).toBeVisible();
  await expect(summary).toContainText('1 处错误');
  await expect(summary).toContainText('共 3 条字幕');

  const findingsList = page.getByTestId('subtitle-qa-findings');
  await expect(findingsList).toBeVisible();
  await expect(findingsList).toContainText('#1');
  await expect(findingsList).toContainText('#2');
  await expect(findingsList).toContainText('00:00:01,500–00:00:03,500');
  await expect(findingsList).toContainText('重叠');
  await expect(findingsList).toContainText('语速偏快');

  // Strict privacy/UX invariant: no internal rule codes leak into the UI.
  const panelText = await panel.innerText();
  for (const code of INTERNAL_CODES) {
    expect(panelText).not.toContain(code);
  }

  // The review tab badge includes Subtitle QA findings.
  await expect(page.locator('#inspector-tab-review .inspector-badge')).toBeVisible();

  // Filter to errors only -> only timing overlap remains.
  const errorsOnly = page.getByTestId('subtitle-qa-errors-only');
  await errorsOnly.check();
  const errorRows = findingsList.locator('.subtitle-qa-item');
  await expect(errorRows).toHaveCount(1);
  await expect(errorRows.first()).toContainText('#2');
  await expect(errorRows.first()).toContainText('重叠');

  // Clicking the finding jumps the active segment to cue #2 (segment 2 / 3).
  await errorRows.first().click();
  await expect.poll(async () => (await readEditorSelection(page, '#review-target')).text).toBe('=SUM(1,1)');

  // Uncheck errors-only and switch preset to cjk_strict -> recomputes with stricter threshold (12 CPS).
  await errorsOnly.uncheck();
  await presetSelect.selectOption('cjk_strict');
  await expect(panel).toHaveAttribute('data-preset', 'cjk_strict');
  await expect(findingsList).toContainText('上限 12');

  await openMoreActions(page);
  // Export proofsheet CSV from SRT: carries UTF-8 BOM, 12 ZH headers, qa_flags, and formula neutralization.
  const proofsheet = await downloadFrom(page, M.structured.exportProofsheetCsv);
  expect(proofsheet.name).toBe('trailer-ep01-proofsheet.csv');
  expect(proofsheet.text.startsWith('\uFEFF序号,开始,结束,时长(秒),原文,译文,状态,CPS,最长行字符数,行数,QA 标记,校对备注\r\n')).toBe(true);
  expect(proofsheet.text).toContain("'=SUM(1,1)");
  expect(proofsheet.text).toContain("'- 明白，立刻前往今州城支援。");
  expect(proofsheet.text).toContain('timing_overlap');
  expect(proofsheet.text).toContain('cps_exceeded');

  // Import a clean SRT with 0 findings -> collapses to one-line green pass summary with cue count & peak CPS.
  const cleanSrt = [
    '1',
    '00:00:01,000 --> 00:00:04,000',
    'Jinhsi arrives.',
    '',
    '2',
    '00:00:05,000 --> 00:00:08,000',
    'Resonance begins.',
    '',
  ].join('\n');
  await uploadStructuredFile(page, 'clean-ep02.srt', cleanSrt, 'application/x-subrip');
  const confirmDialog = page.getByRole('dialog');
  await expect(confirmDialog).toBeVisible();
  await confirmDialog.getByRole('button', { name: '导入并替换', exact: true }).click();
  await expect(confirmDialog).toBeHidden();
  await expect(page.getByTestId('structured-format-bar')).toContainText('clean-ep02.srt');
  await openReview(page);
  await fillEditor(page, '#review-target', '今汐抵达今州。\n\n共鸣已开启。');
  await confirmOrder(page);
  await presetSelect.selectOption('cjk_standard');

  const passBar = page.getByTestId('subtitle-qa-pass');
  await expect(passBar).toBeVisible();
  await expect(passBar).toContainText('全部通过');
  await expect(passBar).toContainText('共 2 条字幕');
  await expect(passBar).toContainText('峰值 CPS');
  await expect(page.getByTestId('subtitle-qa-findings')).toHaveCount(0);
});
