import { test, expect } from '@playwright/test';
import { expectEditorContains, expectEditorNotValue, expectEditorValue, fillEditor, openReview, setEditorSelection } from '../helpers/editor.mjs';
import { serializeWorkfile } from '../../lib/manuscript.js';
import { fixture as savedFixture } from '../fixtures/manuscript.mjs';
import { DOCUMENT, S, failure, fill, openWorkbench, fillPair, longPair, plan, zhParagraph, enParagraph } from '../helpers/semantic-routes.mjs';

const chips = page => page.locator('.segment-chip');
const manualChip = page => chips(page).filter({ hasText: S.segManual });
const undo = page => page.getByRole('button', { name: '撤销修订', exact: true });
const zhSentence = (tag, n) => `${tag}${'甲'.repeat(n)}。`;
const enSentence = (tag, n) => `${tag} ${'b'.repeat(n)}.`;
// The source text each request asked to have translated, in order.
const asked = rec => rec.translations.map(body => plan(body).text);

for (const failed of [false, true]) {
  test(`an old single-pair ${failed ? 'failure' : 'translation'} cannot change a newly opened manuscript with the same text`, async ({ page }) => {
    let release;
    const held = new Promise(resolve => { release = resolve; });
    const options = { translateHold: { 1: held } };
    if (failed) options.translateFailures = { 1: { status: 502, body: { reason: 'upstream_network_error' } } };
    const rec = await openWorkbench(page, options);
    const source = '她看见三只鸟。';
    const pending = page.waitForRequest(req => new URL(req.url()).pathname === '/api/documents/translations');
    await fillEditor(page, '#review-source', source);
    await page.getByRole('button', { name: S.segTranslate, exact: true }).click();
    await expect.poll(() => rec.translations.length).toBe(1);
    const file = serializeWorkfile({ source, target: '', direction: 'en', alignments: null, choices: [], history: [] });
    await page.getByLabel('选择稿件文件').setInputFiles({ name: 'same-text.json', mimeType: 'application/json', buffer: Buffer.from(file) });
    await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
    await expect(page.locator('.notice-state')).toContainText('稿件已打开');
    const request = await pending;
    release();
    await request.response(); // A cancelled stream may have no response.
    await page.waitForTimeout(150);
    await expectEditorValue(page, '#review-target', '');
    await expect(page.locator('.notice-state')).toContainText('稿件已打开');
  });
}

test('a delayed retranslation of the second copy leaves the edited first copy alone', async ({ page }) => {
  const hold = Promise.withResolvers();
  const rec = await openWorkbench(page, {
    translateHold: { 3: hold.promise },
    translate: (_, n) => n === 3 ? 'Later reply.' : 'Jinhsi came.',
  });
  const text = zhParagraph(1);
  await fillEditor(page, '#review-source', `${text}\n\n${text}`);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Jinhsi came.\n\nJinhsi came.');
  await chips(page).nth(1).getByRole('button', { name: S.segRetranslate, exact: true }).click();
  await expect.poll(() => rec.translations.length).toBe(3);
  await setEditorSelection(page, '#review-target', 0, 6);
  await page.keyboard.insertText('A visitor 🌙');
  await expectEditorValue(page, '#review-target', 'A visitor 🌙 came.\n\nJinhsi came.');
  hold.resolve();
  await expectEditorValue(page, '#review-target', 'A visitor 🌙 came.\n\nLater reply.');
  await undo(page).click();
  await expectEditorValue(page, '#review-target', 'A visitor 🌙 came.\n\nJinhsi came.');
  expect(asked(rec)).toEqual([text, text, text]);
});

test('only the lost occurrence can pass the replacement dialog when the daily pool is empty', async ({ page }) => {
  const pool = { translations: 1 };
  const rec = await openWorkbench(page, { pool, translateFailures: { 1: failure(502, 'upstream_network_error') } });
  const runs = [];
  page.on('request', request => {
    if (request.url().endsWith('/api/documents/translations')) runs.push(request.headers()['x-wuwaterm-translation-run']);
  });
  const text = zhParagraph(1);
  const target = 'Jinhsi came.';
  const file = serializeWorkfile({
    source: [text, text].join('\n\n'), target: [target, target].join('\n\n'), direction: 'en', choices: [], history: [],
    alignments: [0, 1].map(i => {
      const span = s => ({ start: i * (s.length + 2), end: i * (s.length + 2) + s.length, text: s });
      return { source: span(text), target: span(target) };
    }),
  });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'saved.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expectEditorValue(page, '#review-target', [target, target].join('\n\n'));
  await openReview(page);
  const retranslate = i => chips(page).nth(i).getByRole('button', { name: S.segRetranslate, exact: true });
  const confirm = page.getByRole('dialog').getByRole('button', { name: '替换并翻译', exact: true });
  await retranslate(1).click();
  pool.translations = 0;
  await confirm.click();
  await expect.poll(() => rec.translations.length).toBe(1);
  await expect(retranslate(0)).toBeDisabled();
  await expect(retranslate(1)).toBeEnabled();
  await retranslate(1).click();
  await confirm.click();
  await expectEditorValue(page, '#review-target', target + '\n\nTranslated 2.');
  expect(runs[0]).toBeTruthy();
  expect(runs).toEqual([runs[0], runs[0]]);
  expect(runs[0]).toMatch(/^\d+\.r-/u);
  await expect(retranslate(1)).toBeDisabled();
});

test('single line breaks on one side need a manual split, and one click turns every line into a paragraph', async ({ page }) => {
  await openWorkbench(page);
  const paragraphs = [1, 2, 3].map(i => zhParagraph(i));
  const lines = [1, 2, 3].map(i => enParagraph(i));
  await fillPair(page, paragraphs.join('\n\n'), lines.join('\n'));
  await expect(chips(page)).toHaveCount(1);
  await expect(manualChip(page)).toHaveCount(1);
  const hint = chips(page).first().locator('.segment-hint');
  await expect(hint).toContainText('原文 3 段');
  await expect(hint).toContainText('译文 1 段');
  await page.getByRole('button', { name: S.linesEverywhere, exact: true }).click();
  await expectEditorValue(page, '#review-target', lines.join('\n\n'));
  await expect(page.locator('.notice-state')).toHaveText(S.notices.lines);
  await expect(chips(page)).toHaveCount(3);
  await expect(manualChip(page)).toHaveCount(0);
  await expect(chips(page).first()).toContainText(S.segPending);
  await undo(page).click();
  await expectEditorValue(page, '#review-target', lines.join('\n'));
  await expect(manualChip(page)).toHaveCount(1);
});

test('a translation with one paragraph too many is repaired in the split helper by merging', async ({ page }) => {
  await openWorkbench(page);
  const source = [zhParagraph(1), zhParagraph(2, 100), zhParagraph(3)].join('\n\n');
  const half = k => enParagraph(2, 17).replace(/Paragraph 2/g, `Paragraph 2${k}`);
  const target = [enParagraph(1), half('a'), half('b'), enParagraph(3)].join('\n\n');
  await fillPair(page, source, target);
  await expect(manualChip(page)).toHaveCount(1);
  await expect(chips(page).first().locator('.segment-hint')).toContainText('原文 3 段');
  await expect(chips(page).first().locator('.segment-hint')).toContainText('译文 4 段');
  await chips(page).first().getByRole('button', { name: S.manualOpen, exact: true }).click();
  const helper = page.getByRole('region', { name: S.splitTitle });
  await expect(helper).toContainText(fill(S.splitCount, { n: 3 }));
  await expect(helper).toContainText(fill(S.splitCount, { n: 4 }));
  await helper.getByRole('button', { name: fill(S.splitMergeAria, { side: S.splitTarget, n: 2 }), exact: true }).click();
  await expect(page.locator('.notice-state')).toHaveText(S.notices.merged);
  await expectEditorValue(page, '#review-target', [enParagraph(1), `${half('a')} ${half('b')}`, enParagraph(3)].join('\n\n'));
  await expect(manualChip(page)).toHaveCount(0);
  await expect(chips(page).filter({ hasText: S.segPending }).first()).toBeVisible();
});

test('a long paragraph with different sentence counts is cut on both sides together', async ({ page }) => {
  await openWorkbench(page);
  const middleSource = [zhSentence('甲一', 700), zhSentence('乙二', 700), zhSentence('丙三', 700)].join('');
  const middleTarget = [enSentence('Alpha', 500), enSentence('Beta', 500), enSentence('Gamma', 500), enSentence('Delta', 500)].join(' ');
  const source = [zhParagraph(1), middleSource, zhParagraph(3)].join('\n\n');
  const target = [enParagraph(1), middleTarget, enParagraph(3)].join('\n\n');
  await fillPair(page, source, target);
  await expect(manualChip(page)).toHaveCount(1);
  await manualChip(page).getByRole('button', { name: S.manualOpen, exact: true }).click();
  const helper = page.getByRole('region', { name: S.splitTitle });
  await helper.getByRole('button', { name: fill(S.splitInsertAria, { side: S.splitSource, n: 1, i: 1 }), exact: true }).click();
  await expect(helper.locator('.split-pending')).toContainText('已选：');
  // Nothing was inserted yet: one-sided blank lines would unpair the whole text.
  await expectEditorValue(page, '#review-source', source);
  await helper.getByRole('button', { name: fill(S.splitInsertAria, { side: S.splitTarget, n: 1, i: 1 }), exact: true }).click();
  await expect(page.locator('.notice-state')).toHaveText(S.notices.split);
  await expectEditorNotValue(page, '#review-source', source);
  await expectEditorNotValue(page, '#review-target', target);
  await expect(manualChip(page)).toHaveCount(0);
  await undo(page).click();
  await expectEditorValue(page, '#review-source', source);
  await expectEditorValue(page, '#review-target', target);
  await expect(manualChip(page)).toHaveCount(1);
});

test('a long source without a translation is translated segment by segment, each request carrying what is already translated', async ({ page }) => {
  const { source } = longPair(3);
  const rec = await openWorkbench(page);
  await fillEditor(page, '#review-source', source);
  await expect(page.locator('.long-translate')).toContainText(S.translateLongHint);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Translated 1.\n\nTranslated 2.\n\nTranslated 3.', { timeout: 30_000 });
  // Review was already open. The run announces completion without asking to open it again.
  const run = page.getByTestId('translate-run');
  await expect(run.locator('.run-phase[role="status"]')).toHaveText(S.phaseTranslateDone);
  await expect(run.locator('progress')).toHaveJSProperty('value', 3);
  await expect(page.getByText(S.notices.translateRunDone, { exact: true })).toHaveCount(0);
  expect(asked(rec)).toEqual([1, 2, 3].map(i => zhParagraph(i)));
  rec.translations.forEach((body, i) => {
    expect(body.source).toBe(source);
    expect(body.to).toBe('en');
    expect((body.done ?? []).map(part => part.target)).toEqual([1, 2, 3].slice(0, i).map(n => `Translated ${n}.`));
  });
});

test('a failed segment stops the segment translation in order and continuing resends it first', async ({ page }) => {
  const { source } = longPair(3);
  const rec = await openWorkbench(page, { translateFailures: { 2: { status: 502, body: { status: 'unavailable', reason: 'upstream_network_error' } } },
    translate: body => `T:${Array.from(plan(body).text).slice(0, 3).join('')}` });
  await fillEditor(page, '#review-source', source);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expect(page.locator('.run-phase')).toContainText(S.translateUnavailable, { timeout: 30_000 });
  // Only the first segment is in the translation: nothing after the failed one was appended.
  await expectEditorValue(page, '#review-target', `T:${Array.from(zhParagraph(1)).slice(0, 3).join('')}\n\n`);
  expect(rec.translations).toHaveLength(2);
  await page.getByRole('button', { name: S.resumeTranslate, exact: true }).click();
  const expected = [1, 2, 3].map(i => `T:${Array.from(zhParagraph(i)).slice(0, 3).join('')}`).join('\n\n');
  await expectEditorValue(page, '#review-target', expected, { timeout: 30_000 });
  expect(asked(rec)).toEqual([zhParagraph(1), zhParagraph(2), zhParagraph(2), zhParagraph(3)]);
});

// Pausing while the last open segment is in flight left nothing queued: the line said the run could continue but no button
// did, every retranslate button was disabled, and when the request failed the pause turned into a service stop.
test('pausing with the last segment in flight offers continue at once, a failure of that request keeps the pause, and continuing resends it', async ({ page }) => {
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const rec = await openWorkbench(page, { translateHold: { 3: held },
    translateFailures: { 3: failure(503, 'llm_unavailable', { request_id: 'synthetic-held' }) }, translate: (body, n) => `T${n}.` });
  const status = page.locator('.run-phase');
  await fillEditor(page, '#review-source', longPair(3).source);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expect.poll(() => rec.translations.length, { timeout: 30_000 }).toBe(3);
  await page.getByRole('button', { name: S.pause, exact: true }).click();
  await expect(status).toHaveAttribute('data-run-state', 'paused');
  await expect(status).toHaveText(fill(S.phasePausedInFlight, { done: 2, total: 3, i: 3 }));
  await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toBeVisible();
  release();
  await expect(status).toContainText(fill(S.phasePausedFailed, { done: 2, total: 3, i: 3, reason: '§' }).split('§')[0]);
  await expect(status).toHaveAttribute('data-run-state', 'paused');
  await expect(status).toContainText('synthetic-held');
  // Stopped with a segment missing: still one way to go on, and no pairing warning about the segments not reached yet.
  await expect(page.getByRole('button', { name: S.resumeTranslate, exact: true })).toHaveCount(1);
  await expect(page.locator('.mismatch-banner')).toHaveCount(0);
  await page.getByRole('button', { name: S.resumeTranslate, exact: true }).click();
  await expect(status).toHaveAttribute('data-run-state', 'done', { timeout: 30_000 });
  await expectEditorValue(page, '#review-target', 'T1.\n\nT2.\n\nT4.');
  expect(asked(rec)).toEqual([1, 2, 3, 3].map(i => zhParagraph(i)));
});

test('continuing while the paused request is still out sends nothing until it answers', async ({ page }) => {
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const rec = await openWorkbench(page, { translateHold: { 2: held }, translate: (body, n) => `T${n}.` });
  await fillEditor(page, '#review-source', longPair(3).source);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expect.poll(() => rec.translations.length, { timeout: 30_000 }).toBe(2);
  await page.getByRole('button', { name: S.pause, exact: true }).click();
  await page.getByRole('button', { name: S.resumeTranslate, exact: true }).click();
  await expect(page.locator('.run-phase')).toHaveAttribute('data-run-state', 'running');
  await page.waitForTimeout(300);
  expect(rec.translations).toHaveLength(2);
  release();
  await expect(page.locator('.run-phase')).toHaveAttribute('data-run-state', 'done', { timeout: 30_000 });
  expect(asked(rec)).toEqual([1, 2, 3].map(i => zhParagraph(i)));
});

test('changing the direction during segment translation stops it and drops the reply for the old direction', async ({ page }) => {
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const rec = await openWorkbench(page, { translateHold: { 1: held } });
  await fillEditor(page, '#review-source', longPair(3).source);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expect.poll(() => rec.translations.length).toBe(1);
  await page.locator('select[aria-label="译文语言"]').selectOption('zh');
  release();
  await expect(page.locator('.notice-state')).toContainText(S.notices.translateDirectionChanged);
  await page.waitForTimeout(1_000);
  expect(rec.translations.map(body => body.to)).toEqual(['en']);
  await expectEditorValue(page, '#review-target', '');
});

// Twelve short paragraphs: the source stays under 2,000 characters, the translation goes over 1,800, so review pairs paragraphs.
test('a short source is translated in one request and its paragraphs pair in review', async ({ page }) => {
  const ids = Array.from({ length: 12 }, (_, k) => k + 1);
  const source = ids.map(i => `第${i}段第一句${'甲'.repeat(50)}。第${i}段第二句${'乙'.repeat(50)}。`).join('\n\n');
  const target = ids.map(i => `Paragraph ${i} says ${'word '.repeat(40)}in one sentence.`).join('\n\n');
  const rec = await openWorkbench(page, { translate: () => target });
  await fillEditor(page, '#review-source', source);
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorValue(page, '#review-target', target);
  expect(asked(rec)).toEqual([source]);
  await expect(chips(page)).toHaveCount(2);
  await expect(manualChip(page)).toHaveCount(0);
});

test('translating one newly typed pair writes it into the translation', async ({ page }) => {
  const rec = await openWorkbench(page);
  const source = '她看见三只鸟。';
  await fillEditor(page, '#review-source', source);
  await page.getByRole('button', { name: S.segTranslate, exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Translated 1.', { timeout: 30_000 });
  expect(asked(rec)).toEqual([source]);
  expect(rec.translations[0].to).toBe('en');
});

test('an in-flight pair translation survives the first term-basis check and remains undoable', async ({ page }) => {
  let releaseTranslation;
  let releaseReview;
  const translationHeld = new Promise(resolve => { releaseTranslation = resolve; });
  const reviewHeld = new Promise(resolve => { releaseReview = resolve; });
  const rec = await openWorkbench(page, { capabilities: [DOCUMENT], translateHold: { 1: translationHeld }, reviewHold: { 1: reviewHeld } });
  const first = `今汐在第一段。${zhParagraph(1, 75)}`;
  const second = zhParagraph(2, 85);
  const source = `${first}\n\n${second}`;
  const target = 'Jinhsi appears in the first paragraph.';
  const file = serializeWorkfile({
    source, target, direction: 'en', choices: [], history: [],
    alignments: [
      { source: { start: 0, end: first.length, text: first }, target: { start: 0, end: target.length, text: target } },
      { source: { start: first.length + 2, end: source.length, text: second }, target: null },
    ],
  });
  try {
    await page.getByLabel('选择稿件文件').setInputFiles({ name: 'partially-translated.json', mimeType: 'application/json', buffer: Buffer.from(file) });
    await expectEditorValue(page, '#review-source', source);
    await expect(page.locator('#workspace-inspector')).toBeHidden();
    await expect(chips(page)).toHaveCount(0);
    await openReview(page);
    await expect(chips(page)).toHaveCount(2);
    await expect(chips(page).nth(1)).toContainText(S.segUntranslated);
    await chips(page).nth(1).getByRole('button', { name: S.segTranslate, exact: true }).click();
    await expect.poll(() => rec.translations.length).toBe(1);
    await page.locator('.long-tools .long-terms button').click();
    await expect.poll(() => rec.reviews.length).toBe(1);
    releaseReview();
    await expect(page.locator('.run-phase')).toHaveAttribute('data-run-state', 'done');
    await expect(chips(page).first()).toHaveAttribute('data-term-state', 'current');
    releaseTranslation();
    await expectEditorValue(page, '#review-target', `${target}\n\nTranslated 1.`);
    await expect(page.locator('.notice-state')).toHaveText(S.notices.translated);
    await expect(page.locator('.alignment-recovery')).toHaveCount(0);
    await expect(chips(page)).toHaveCount(2);
    await expect(chips(page).nth(1)).not.toContainText(S.segUntranslated);
    await undo(page).click();
    await expectEditorValue(page, '#review-target', target);
    await expect(chips(page).first()).toHaveAttribute('data-term-state', 'current');
    expect(rec.reviews).toHaveLength(1);
    expect(rec.translations).toHaveLength(1);
  } finally {
    releaseReview();
    releaseTranslation();
  }
});

test('the second pair translation still carries the previous pair and its translation', async ({ page }) => {
  const rec = await openWorkbench(page);
  // An imported aligned manuscript: the first pair is translated, the second has no target text.
  const source = '甲一。\n\n甲二。';
  const target = 'Alpha one.';
  const file = serializeWorkfile({
    source, target, direction: 'en',
    alignments: [
      { source: { start: 0, end: 3, text: '甲一。' }, target: { start: 0, end: 10, text: target } },
      { source: { start: 5, end: 8, text: '甲二。' }, target: null },
    ],
    choices: [],
    history: [{ source, target, direction: 'en', alignments: null, report: savedFixture(source, target).report, resolutions: [] }],
  });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'manuscript.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expectEditorValue(page, '#review-source', source);
  await openReview(page);
  await page.locator('.segment-chip').nth(1).getByRole('button', { name: S.segTranslate, exact: true }).click();
  await expectEditorContains(page, '#review-target', 'Translated 1.', { timeout: 30_000 });
  expect(rec.translations).toHaveLength(1);
  const [sent] = rec.translations;
  expect([sent.source, sent.to, plan(sent).text]).toEqual([source, 'en', '甲二。']);
  expect(sent.done.map(part => [source.slice(part.start, part.end), part.target])).toEqual([['甲一。', target]]);
});

test('translating one untranslated pair preserves alignments so remaining untranslated segments stay ready for the next translation', async ({ page }) => {
  const rec = await openWorkbench(page);
  // A partly translated manuscript reopened: the first paragraph is aligned, the other two are marked as having no translation.
  const source = '甲一。\n\n甲二。\n\n甲三。';
  const target = 'Alpha one.';
  const file = serializeWorkfile({
    source, target, direction: 'en', choices: [], history: [],
    alignments: [
      { source: { start: 0, end: 3, text: '甲一。' }, target: { start: 0, end: 10, text: target } },
      { source: { start: 5, end: 8, text: '甲二。' }, target: null },
      { source: { start: 10, end: 13, text: '甲三。' }, target: null },
    ],
  });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'manuscript.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expectEditorValue(page, '#review-source', source);
  await openReview(page);
  const untranslated = chips(page).filter({ hasText: S.segUntranslated });
  await expect(untranslated).toHaveCount(2);
  await untranslated.first().getByRole('button', { name: S.segTranslate, exact: true }).click();
  await expectEditorContains(page, '#review-target', 'Translated 1.', { timeout: 30_000 });
  await expect(page.locator('.alignment-recovery')).toHaveCount(0);
  await expect(untranslated).toHaveCount(1);
  expect(rec.translations).toHaveLength(1);
});

test('reopened partial manuscript batch-resumes, ready segment retranslate preserves alignments with undo, and zero browser storage is written', async ({ page }) => {
  const rec = await openWorkbench(page);
  // Each paragraph > 950 scalars so ready pairs stay distinct under segmentation's 1800-scalar merge cap.
  const p1 = `甲一。${'文'.repeat(980)}`;
  const p2 = `甲二。${'文'.repeat(980)}`;
  const p3 = `甲三。${'文'.repeat(980)}`;
  const source = `${p1}\n\n${p2}\n\n${p3}`;
  const target = `Alpha one.${'x'.repeat(980)}`;
  const s1End = Array.from(p1).length;
  const s2Start = s1End + 2;
  const s2End = s2Start + Array.from(p2).length;
  const s3Start = s2End + 2;
  const s3End = s3Start + Array.from(p3).length;
  const file = serializeWorkfile({
    source, target, direction: 'en', choices: [], history: [],
    alignments: [
      { source: { start: 0, end: s1End, text: p1 }, target: { start: 0, end: Array.from(target).length, text: target } },
      { source: { start: s2Start, end: s2End, text: p2 }, target: null },
      { source: { start: s3Start, end: s3End, text: p3 }, target: null },
    ],
  });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'resume-partial.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expectEditorValue(page, '#review-source', source);
  await openReview(page);
  await page.getByRole('button', { name: S.resumeTranslate, exact: true }).click();
  await expectEditorValue(page, '#review-target', `${target}\n\nTranslated 1.\n\nTranslated 2.`, { timeout: 30_000 });
  await expect(page.locator('.alignment-recovery')).toHaveCount(0);
  await expect(chips(page)).toHaveCount(3);
  expect(asked(rec)).toEqual([p2, p3]);

  // Single-segment retranslate of ready pair 0 keeps shifted alignments for pairs 1 and 2, and Undo restores target & alignments.
  await chips(page).nth(0).getByRole('button', { name: S.segRetranslate, exact: true }).click();
  // A reopened result has no live automatic-write right. Protect it until explicitly replaced.
  await page.getByRole('dialog').getByRole('button', { name: '替换并翻译', exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Translated 3.\n\nTranslated 1.\n\nTranslated 2.', { timeout: 30_000 });
  await expect(page.locator('.notice-state')).toHaveText(S.notices.retranslated);
  await undo(page).click();
  await expectEditorValue(page, '#review-target', `${target}\n\nTranslated 1.\n\nTranslated 2.`);

  const storage = await page.evaluate(async () => ({
    local: localStorage.length,
    session: sessionStorage.length,
    idb: typeof indexedDB?.databases === 'function' ? (await indexedDB.databases()).length : 0,
    caches: typeof caches?.keys === 'function' ? (await caches.keys()).length : 0,
  }));
  expect(storage).toEqual({ local: 0, session: 0, idb: 0, caches: 0 });
});

test('forced cuts, untranslated segments and an extra translation paragraph each carry their own hint', async ({ page }) => {
  await openWorkbench(page);
  // One 2,500-character sentence per side with commas to cut at, no sentence end inside it.
  await fillPair(page, `${'甲'.repeat(49)}，`.repeat(50), `${'b'.repeat(49)},`.repeat(50));
  await expect(chips(page).first()).toContainText(S.segHardCut);
  await expect(chips(page).first().locator('.segment-hint')).toContainText(S.hardCutHint);
  await fillPair(page, '', '');
  await fillPair(page, '她看见三只鸟。', '');
  await expect(chips(page).first()).toContainText(S.segUntranslated);
  await expect(chips(page).first().locator('.segment-hint')).toHaveText(S.untranslatedHint);
  await fillPair(page, '', 'She saw two birds.');
  await expect(chips(page).first()).toContainText(S.segUnpaired);
  await expect(chips(page).first().locator('.segment-hint')).toHaveText(S.unpairedHint);
});
