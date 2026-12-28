import { test, expect } from '@playwright/test';
import { msg } from '../../lib/messages.ts';
import { revisionOf } from '../../lib/review-report.js';
import { FULL, S, fill, openWorkbench, fillPair, downloadFrom, TRIO, trioResponse, zhParagraph, enParagraph, failure } from '../helpers/semantic-routes.mjs';
import { expectEditorValue } from '../helpers/editor.mjs';

const card = page => page.locator('.semantic-card');
const act = (page, name) => card(page).getByRole('button', { name, exact: true });
const filter = (page, name, n) => page.getByRole('button', { name: `${name} ${n}`, exact: true });
const buffer = text => ({ name: 'manuscript.json', mimeType: 'application/json', buffer: Buffer.from(text) });

/** Reviews TRIO, ignores the first issue, accepts the second (unless `accept` is false) and leaves the rest pending. */
async function handleTrio(page, { accept = true, ...options } = {}) {
  const rec = await openWorkbench(page, { respond: trioResponse(), ...options });
  await fillPair(page, TRIO.source, TRIO.target);
  await page.getByRole('button', { name: S.start, exact: true }).click();
  await expect(page.locator('.semantic-item')).toHaveCount(3);
  await act(page, S.ignore).click();
  if (!accept) {
    await expect(filter(page, S.statusHandled, 1)).toBeVisible();
    return rec;
  }
  await act(page, S.accept).click();
  await expectEditorValue(page, '#review-target', 'She saw two birds. He did not come. We leave today.');
  await expect(filter(page, S.statusHandled, 2)).toBeVisible();
  return rec;
}

test('checking a change uses the same acceptance, decision and undo path as direct editing', async ({ page }) => {
  const rec = await openWorkbench(page, { respond: trioResponse(), capabilities: [...FULL, 'targeted-repair-v1'] });
  let calls = 0;
  await page.route('**/api/reviews/repair-preview', async route => {
    const { target, edit, repair_version, segment_id } = route.request().postDataJSON();
    const { start, end } = edit.target_span;
    const after = target.slice(0, start) + edit.replacement + target.slice(end);
    const blocked = ++calls === 1;
    await route.fulfill({ json: {
      request_id: 'check', repair_version, segment_id, repaired_target: after,
      target_revision_before: await revisionOf(target), target_revision_after: await revisionOf(after),
      term_effect: blocked ? 'alters_official_match' : 'none',
      structure_delta: { resolved_rules: [], introduced_rules: [] },
      attribution_cleared: false, safe_to_apply: !blocked,
    } });
  });
  await fillPair(page, TRIO.source, TRIO.target);
  await page.getByRole('button', { name: S.start, exact: true }).click();
  await expect(act(page, S.accept)).toBeEnabled();
  expect(calls).toBe(0);
  await act(page, S.layers.rpButton).click();
  await expect(card(page).getByText(S.layers.rpBlocked)).toBeVisible();
  await expect(act(page, S.accept)).toBeDisabled();
  await act(page, S.adjust).click();
  await expect(act(page, S.adjustApply)).toBeDisabled();
  await act(page, S.adjustCancel).click();
  await card(page).getByRole('radio', { name: S.alternative, exact: true }).check();
  await act(page, S.layers.rpButton).click();
  await expect(card(page).getByText(S.layers.rpSafe)).toBeVisible();
  await expectEditorValue(page, '#review-target', TRIO.target);
  await act(page, S.accept).click();
  await expectEditorValue(page, '#review-target', TRIO.target.replace('two', 'several'));
  const file = JSON.parse((await downloadFrom(page, '保存稿件')).text);
  expect(file.semantic_decisions.map(d => [d.decision, d.applied_text])).toEqual([['accepted', 'several']]);
  await page.locator('.semantic-last').getByRole('button', { name: S.undoDecision, exact: true }).click();
  await expectEditorValue(page, '#review-target', TRIO.target);
  expect(calls).toBe(2);
  expect(rec.semantic).toHaveLength(1);
});

test('the Markdown report lists semantic issues under a heading that says they may be wrong', async ({ page }) => {
  await handleTrio(page);
  const markdown = (await downloadFrom(page, '导出 Markdown 报告')).text;
  const md = msg('zh').md;
  expect(markdown).toContain(`## ${md.semanticHeading}`);
  expect(markdown).toContain('可能有误');
  expect(markdown).toContain('已处理 2 条');
  // The checked passage was changed by accepting the second suggestion.
  // Keep all decisions, but the corrected text has not itself been checked.
  expect(markdown).toContain('AI 检查段落：0 / 1');
  expect(markdown).toContain(md.semanticStatuses.ignored);
  expect(markdown).toContain(md.semanticStatuses.accepted);
  expect(markdown).toContain(md.semanticStatuses.pending);
  expect(markdown).toContain('理由');
});

test('the result export counts handled issues and never claims sentence meaning was evaluated', async ({ page }) => {
  await handleTrio(page);
  const result = JSON.parse((await downloadFrom(page, '导出当前结果')).text);
  expect(result.sentence_meaning_evaluated).toBe(false);
  expect(result.semantic_issues_resolved).toBe(2);
  expect(result.semantic_review.review_version).toBe('semantic-review-v1');
  expect(result.semantic_review.origin).toBe('model');
  expect(result.semantic_review.items).toHaveLength(3);
  expect(result.semantic_review.items.map(item => item.status).sort()).toEqual(['accepted', 'ignored', 'pending']);
});

test('a saved manuscript with an ignored issue comes back as history with the ignore kept, and saves back byte for byte', async ({ page }) => {
  const rec = await handleTrio(page, { accept: false });
  const saved = (await downloadFrom(page, '保存稿件')).text;
  const file = JSON.parse(saved);
  expect(file.format).toBe('wuwaterm-manuscript-v8');
  expect(file.semantic_decisions.map(d => d.decision)).toEqual(['ignored']);
  expect(file.semantic_history).toHaveLength(1);

  await page.getByRole('button', { name: '清空稿件', exact: true }).click();
  await expectEditorValue(page, '#review-source', '');
  await expect(page.locator('.semantic-item')).toHaveCount(0);

  await page.getByLabel('选择稿件文件').setInputFiles(buffer(saved));
  await expect(page.locator('.notice-state')).toContainText('稿件已打开，内容没有上传');
  await expectEditorValue(page, '#review-target', TRIO.target);
  await filter(page, S.statusAll, 3).click();
  await expect(page.locator('.semantic-item')).toHaveCount(3);
  await expect(card(page)).toContainText(S.importedBadge);
  await expect(page.locator('.semantic-item .semantic-state')).toHaveText([S.statuses.ignored, S.statuses.pending, S.statuses.pending]);
  expect((await downloadFrom(page, '保存稿件')).text).toBe(saved);
  expect(rec.semantic).toHaveLength(1);
  expect((await downloadFrom(page, '导出 Markdown 报告')).text).toContain('AI 检查段落：0 / 1');
  await page.getByRole('button', { name: S.recheck, exact: true }).click();
  await expect(card(page)).not.toContainText(S.importedBadge);
  expect(rec.semantic).toHaveLength(2);
  expect((await downloadFrom(page, '导出 Markdown 报告')).text).toContain('AI 检查段落：1 / 1');
});

test('a manuscript with an applied suggestion keeps its decisions through clear and import and saves back byte for byte', async ({ page }) => {
  await handleTrio(page);
  const saved = (await downloadFrom(page, '保存稿件')).text;
  const file = JSON.parse(saved);
  expect(file.format).toBe('wuwaterm-manuscript-v8');
  expect(file.semantic_decisions.map(d => d.decision).sort()).toEqual(['accepted', 'ignored']);
  await page.getByRole('button', { name: '清空稿件', exact: true }).click();
  await page.getByLabel('选择稿件文件').setInputFiles(buffer(saved));
  await expect(page.locator('.notice-state')).toContainText('稿件已打开，内容没有上传');
  await expectEditorValue(page, '#review-target', 'She saw two birds. He did not come. We leave today.');
  expect((await downloadFrom(page, '保存稿件')).text).toBe(saved);
});

test('a page without semantic review keeps the decisions of an imported v2 manuscript when it saves again', async ({ page, context }) => {
  await handleTrio(page);
  const saved = (await downloadFrom(page, '保存稿件')).text;
  const plain = await context.newPage();
  await openWorkbench(plain, { capabilities: ['translation-context-v1'] });
  await expect(plain.locator('.semantic-track')).toHaveCount(0);
  await plain.getByLabel('选择稿件文件').setInputFiles(buffer(saved));
  await expect(plain.locator('.notice-state')).toContainText('稿件已打开，内容没有上传');
  await expect(plain.locator('.semantic-track')).toHaveCount(0);
  const resaved = JSON.parse((await downloadFrom(plain, '保存稿件')).text);
  const original = JSON.parse(saved);
  expect(resaved.format).toBe('wuwaterm-manuscript-v8');
  expect(resaved.semantic_decisions).toEqual(original.semantic_decisions);
  expect(resaved.semantic_texts).toEqual(original.semantic_texts);
  expect(resaved.semantic_history).toEqual(original.semantic_history);
});

test('two identical segments export their issues by place, each with its own status', async ({ page }) => {
  await openWorkbench(page);
  const source = [zhParagraph(1), zhParagraph(1), zhParagraph(3)].join('\n\n');
  const target = [enParagraph(1), enParagraph(1), enParagraph(3)].join('\n\n');
  await fillPair(page, source, target);
  await page.getByRole('button', { name: S.start, exact: true }).click();
  await expect(page.locator('.segment-progress')).toContainText('已查 3/3 段', { timeout: 30_000 });
  // The first issue of segment 1 is ignored; the identical issue in segment 2 stays open.
  await page.locator('.semantic-card').getByRole('button', { name: S.ignore, exact: true }).click();
  const result = JSON.parse((await downloadFrom(page, '导出当前结果')).text);
  const items = result.semantic_review.items;
  expect(items).toHaveLength(6);
  const twins = items.filter(item => item.issue_id === items[0].issue_id);
  expect(twins.map(item => [item.segment_index, item.status])).toEqual([[0, 'ignored'], [1, 'pending']]);
  expect(result.semantic_issues_resolved).toBe(1);
});

test('a partial term run exports the manuscript segment numbers, not positions in the result list', async ({ page }) => {
  await openWorkbench(page, { capabilities: ['translation-context-v1'], reviewFailures: { 2: failure(502, 'upstream_network_error') } });
  const source = [1, 2, 3].map(i => zhParagraph(i)).join('\n\n');
  const target = [1, 2, 3].map(i => enParagraph(i)).join('\n\n');
  await fillPair(page, source, target);
  await page.getByRole('button', { name: fill(S.runTerm, { n: 3 }), exact: true }).click();
  await expect(page.locator('.segment-progress')).toContainText('术语已查 2/3 段', { timeout: 30_000 });
  const result = JSON.parse((await downloadFrom(page, '导出当前结果')).text);
  expect(result.segment_term_reports.map(r => r.segment)).toEqual([1, 3]);
  const markdown = (await downloadFrom(page, '导出 Markdown 报告')).text;
  expect(markdown).toContain('### 第 1 段');
  expect(markdown).toContain('### 第 3 段');
  expect(markdown).not.toContain('### 第 2 段');
});
