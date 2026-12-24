import { test, expect } from '@playwright/test';
import { expectEditorValue, fillEditor, readEditorValue, openReview } from '../helpers/editor.mjs';
import { fixture, freshApiReport } from '../fixtures/manuscript.mjs';
import { makeChoice, serializeWorkfile } from '../../lib/manuscript.js';
import { openManuscript, revealAction } from '../helpers/semantic-routes.mjs';
import { fulfillDocument, plan } from '../helpers/document-fake.mjs';

// Manuscript review on the one document workspace: replacing the document (an imported text or manuscript) asks while
// unsaved work would be lost, can be undone with its reports, choices and alignments, and never lets a late response of
// the replaced document win. Quick translation writes into the same document, so nothing is handed over between views.

const BASE = process.env.WUWATERM_BROWSER_URL ?? '';
const A = { source: '今汐。', target: 'Jinhsi.', direction: 'en' };
const B = { source: '声骸。', target: 'Echo.', direction: 'en' };

async function open(page, translatedText) {
  const reviews = [];
  const gate = { next: null };
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: ['document-translation-v1'], request_id: 'synthetic' } });
    if (path === '/api/pool') return route.fulfill({ json: {
      status: 'available', translation_enabled: true,
      terms: { used: 0, limit: 100, remaining: 100 },
      translations: { used: 0, limit: 100, remaining: 100 },
      characters: { used: 0, limit: 10000, remaining: 10000 },
      reviews: { used: 0, limit: 60, remaining: 60 },
      reset_at: '2099-01-01T00:00:00Z',
    } });
    if (path === '/api/documents/translations') {
      const body = route.request().postDataJSON();
      return fulfillDocument(route, body, translatedText ?? (plan(body).text === A.source ? A.target : B.target),
        { kind: 'exact', requestId: 'synthetic-translation' });
    }
    if (path === '/api/reviews') {
      const body = route.request().postDataJSON();
      reviews.push(body);
      const pending = gate.next; gate.next = null;
      if (pending) await pending;
      return route.fulfill({ json: freshApiReport(fixture(body.source, body.target, body.direction).report) });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/');
  // Proves hydration and effects ran before the workbench is edited.
  // Warm-up gate, not the behavior under test: in built mode the worker
  // cold-start can push the first pool read past the default 5s on shared
  // CI runners, so allow a generous wait here.
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  return { reviews, gate };
}

async function translate(page, draft = B) {
  await fillEditor(page, '#review-source', draft.source);
  await page.getByRole('button', { name: '翻译全文', exact: true }).click();
  await expectEditorValue(page, '#review-target', draft.target);
}

// Replace the document with a plain-text file: the text becomes the source and the translation is cleared.
async function importText(page, text) {
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'next.txt', mimeType: 'text/plain', buffer: Buffer.from(text) });
}
const textDialog = page => page.getByRole('dialog', { name: '用这个文件替换当前稿件？' });
// A downloaded manuscript is not a confirmed disk write, so replacing unsaved or only-downloaded work always asks first.
async function replaceWithText(page, text) {
  await importText(page, text);
  await textDialog(page).getByRole('button', { name: '导入并替换', exact: true }).click();
}

async function downloadText(page, button) {
  await revealAction(page, button);
  const waiting = page.waitForEvent('download');
  await page.getByRole('button', { name: button, exact: true }).click();
  const stream = await (await waiting).createReadStream();
  const parts = [];
  for await (const part of stream) parts.push(part);
  return Buffer.concat(parts).toString();
}

async function workfile(page, button = '保存稿件') {
  return JSON.parse(await downloadText(page, button));
}

test('a long quick translation moves to manuscript review in place, and can be saved, reopened and shortened without truncation', async ({ page }) => {
  const target = '文'.repeat(4200);
  const { reviews } = await open(page, target);
  await translate(page, { ...B, target });
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'manuscript');
  await expectEditorValue(page, '#review-source', B.source);
  // A long draft has no whole-text check: the panel offers the check by segment, and no result block before one ran.
  await openReview(page);
  await expect(page.getByRole('button', { name: '检查术语', exact: true })).toHaveCount(0);
  await expect(page.locator('.long-tools .long-terms button')).toBeVisible();
  await expect(page.locator('.term-track')).toHaveCount(0);
  const saved = await workfile(page);
  expect(saved.target).toBe(target);
  expect(reviews).toHaveLength(0);
  await fillEditor(page, '#review-target', 'temporary edit');
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'long-manuscript.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(saved)) });
  await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expectEditorValue(page, '#review-target', target);
  await fillEditor(page, '#review-target', B.target);
  await page.getByRole('button', { name: '检查译文', exact: true }).click();
  await expect(page.locator('.review-current')).toBeVisible();
  expect(reviews).toHaveLength(1);
});

async function prepare(page) {
  await openManuscript(page);
  await fillEditor(page, '#review-source', A.source);
  await fillEditor(page, '#review-target', A.target);
  await page.locator('.alignment-panel > summary').click();
  await page.getByRole('button', { name: '确认全文为一个对应段', exact: true }).click();
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect(page.locator('.review-current')).toBeVisible();
  await page.getByRole('button', { name: '全部 1', exact: true }).click();
  await page.getByRole('button', { name: '采用此官方词对', exact: true }).click();
  await expect(page.locator('.choice-records')).toContainText('今汐 / Jinhsi');
}

for (const language of ['zh', 'en']) {
  test(`first edits without a report do not announce a stale report (${language})`, async ({ page }) => {
    const { reviews } = await open(page);
    if (language === 'en') {
      await page.getByRole('button', { name: 'English', exact: true }).click();
      await expect(page.locator('html')).toHaveAttribute('lang', 'en');
    }
    await openManuscript(page);
    await expect(page.locator('.notice-state')).toHaveCount(0);
    await fillEditor(page, '#review-source', A.source);
    await expect(page.locator('.notice-state')).toHaveCount(0);
    await fillEditor(page, '#review-target', A.target);
    await expect(page.locator('.notice-state')).toHaveCount(0);
    await fillEditor(page, '#review-source', A.source + '声骸。');
    await expect(page.locator('.notice-state')).toHaveCount(0);
    expect(reviews).toHaveLength(0);
    await test.info().attach(`first-edit-${language}`, {
      body: await page.locator('.document-workspace').screenshot({ path: test.info().outputPath(`first-edit-${language}.png`) }), contentType: 'image/png',
    });
  });

  test(`edits after a report keep the stale notice (${language})`, async ({ page }) => {
    const { reviews } = await open(page);
    if (language === 'en') {
      await page.getByRole('button', { name: 'English', exact: true }).click();
      await expect(page.locator('html')).toHaveAttribute('lang', 'en');
    }
    await openManuscript(page);
    await fillEditor(page, '#review-source', A.source);
    await fillEditor(page, '#review-target', A.target);
    await page.getByRole('button', { name: language === 'en' ? 'Check terms' : '检查术语', exact: true }).click();
    await expect(page.locator('.review-current')).toBeVisible();
    const stale = language === 'en' ? 'Text edited; check again' : '文字已改，请重新检查';
    await fillEditor(page, '#review-source', A.source + '声骸。');
    await expect(page.locator('.notice-state')).toContainText(stale);
    await expect(page.locator('.review-current')).toHaveCount(0);
    // A second edit must still warn even though the report is already stale.
    await fillEditor(page, '#review-target', A.target + ' Echo.');
    await expect(page.locator('.notice-state')).toContainText(stale);
    expect(reviews).toHaveLength(1);
    await test.info().attach(`stale-report-${language}`, {
      body: await page.locator('.document-workspace').screenshot({ path: test.info().outputPath(`stale-report-${language}.png`) }), contentType: 'image/png',
    });
  });
}

test('editing confirmed alignments keeps their separate reset notice', async ({ page }) => {
  const { reviews } = await open(page);
  await openManuscript(page);
  await fillEditor(page, '#review-source', A.source);
  await fillEditor(page, '#review-target', A.target);
  await page.locator('.alignment-panel > summary').click();
  await page.getByRole('button', { name: '确认全文为一个对应段', exact: true }).click();
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  await fillEditor(page, '#review-target', A.target + ' Echo.');
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  // Edit transaction R4: clearing the translation keeps the alignment's source anchor, now untranslated.
  await fillEditor(page, '#review-target', '');
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  await expect(page.locator('.alignment-row')).toContainText('此段不评估');
  await expect(page.getByText('请重新确认分段对应')).toHaveCount(0);
  // R3: deleting the aligned source text invalidates the only alignment, with the separate reset notice.
  await fillEditor(page, '#review-source', '');
  await expect(page.locator('.notice-state')).toContainText('请重新确认分段对应');
  await expect(page.locator('.alignment-row')).toHaveCount(0);
  expect(reviews).toHaveLength(0);
});

test('a kept replacement leaves work alone; a replacement and its undo restore the associated work', async ({ page }) => {
  const { reviews } = await open(page);
  await prepare(page);
  await importText(page, B.source);
  const dialog = textDialog(page);
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('button', { name: '保留当前稿件' })).toBeFocused();
  await dialog.getByRole('button', { name: '保留当前稿件' }).click();
  await expectEditorValue(page, '#review-source', A.source);
  await expect(page.locator('.choice-records')).toContainText('今汐 / Jinhsi');
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  await expect(page.locator('.review-findings .term-result')).toHaveCount(1);
  const before = await workfile(page);

  await replaceWithText(page, B.source);
  await expect(dialog).toBeHidden();
  await expectEditorValue(page, '#review-source', B.source);
  await expect(page.locator('.choice-records')).toHaveCount(0);
  await expect(page.locator('.review-findings')).toHaveCount(0);
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  expect(await workfile(page)).toEqual(before);
  expect((await workfile(page, '导出当前结果')).report_is_current).toBe(false);
  await expect(page.locator('.review-current')).toHaveCount(0);
  await expect(page.locator('.choice-records')).toContainText('今汐 / Jinhsi');
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  await expect(page.locator('.review-findings .term-result')).toHaveCount(1);
  // An older undo entry survives the replacement as well.
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expect(page.locator('.choice-records')).toHaveCount(0);
  await expectEditorValue(page, '#review-source', A.source);
  expect(reviews).toHaveLength(1);
});

test('a kept replacement keeps a running check alive', async ({ page }) => {
  const { reviews, gate } = await open(page);
  await prepare(page);
  let release;
  gate.next = new Promise(resolve => { release = resolve; });
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect.poll(() => reviews.length).toBe(2);
  await importText(page, B.source);
  await textDialog(page).getByRole('button', { name: '保留当前稿件' }).click();
  await expect(page.getByRole('button', { name: '检查中…', exact: true })).toBeVisible();
  release();
  await expect(page.locator('.review-current')).toBeVisible();
  await expectEditorValue(page, '#review-source', A.source);
  await expect(page.locator('.choice-records')).toContainText('今汐 / Jinhsi');
  expect(reviews).toHaveLength(2);
});

for (const restoreBeforeResponse of [false, true]) test(`late old response cannot overwrite ${restoreBeforeResponse ? 'the restored draft' : 'the replacement'}`, async ({ page }) => {
  await page.addInitScript(() => {
    const original = window.fetch;
    window.fetch = (input, init) => {
      if (new URL(String(input), location.href).pathname === '/api/reviews') {
        window.oldReviewSignal = init.signal;
        return original(input, { ...init, signal: undefined });
      }
      return original(input, init);
    };
  });
  const { reviews, gate } = await open(page);
  await prepare(page);
  const before = await workfile(page);
  let release;
  gate.next = new Promise(resolve => { release = resolve; });
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect.poll(() => reviews.length).toBe(2);
  // Confirming the replacement aborts the running check.
  await replaceWithText(page, B.source);
  await expectEditorValue(page, '#review-source', B.source);
  expect(await page.evaluate(() => window.oldReviewSignal.aborted)).toBe(true);
  await expectEditorValue(page, '#review-source', B.source);
  if (restoreBeforeResponse) await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  const response = page.waitForResponse('**/api/reviews');
  release();
  await (await response).finished();
  if (!restoreBeforeResponse) {
    await expect(page.locator('.review-findings')).toHaveCount(0);
    await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  }
  expect(await workfile(page)).toEqual(before);
  expect((await workfile(page, '导出当前结果')).report_is_current).toBe(false);
  expect(reviews).toHaveLength(2);
});

test('confirmation snapshots a report that finished while the decision was open', async ({ page }) => {
  const { reviews, gate } = await open(page);
  await prepare(page);
  let release;
  gate.next = new Promise(resolve => { release = resolve; });
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect.poll(() => reviews.length).toBe(2);
  await importText(page, B.source);
  await expect(textDialog(page)).toBeVisible();
  release();
  // Inspect DOM directly because a modal makes the background inert.
  await expect(page.locator('.review-current')).toBeVisible();
  await textDialog(page).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expectEditorValue(page, '#review-source', B.source);
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  const restored = await workfile(page);
  expect(restored.history).toHaveLength(2);
  expect(restored.choices).toHaveLength(1);
  expect(restored.alignments).toHaveLength(1);
  expect((await workfile(page, '导出当前结果')).report_is_current).toBe(false);
  expect(reviews).toHaveLength(2);
});

test('the retired send-to-review event changes nothing', async ({ page }) => {
  const { reviews } = await open(page);
  await prepare(page);
  const before = await workfile(page, '导出当前结果');
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('wuwaterm-send-review', {
    detail: { source: 'new', target: 'New.', direction: 'en' },
  })));
  expect(await workfile(page, '导出当前结果')).toEqual(before);
  await expectEditorValue(page, '#review-source', A.source);
  await expect(page.getByRole('dialog')).toBeHidden();
  expect(reviews).toHaveLength(1);
});

test('undo preserves imported choice provenance instead of treating it as a new local confirmation', async ({ page }) => {
  const { reviews } = await open(page);
  const saved = fixture(A.source, A.target, A.direction);
  const choice = makeChoice({ ...saved, finding: saved.report.findings[0], candidate: null });
  const history = [{ ...A, alignments: null, report: saved.report, resolutions: [] }];
  const content = serializeWorkfile({ ...A, alignments: null, choices: [choice], history });
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'draft.json', mimeType: 'application/json', buffer: Buffer.from(content) });
  await expect(page.locator('.choice-records')).toContainText('待确认');
  const before = await workfile(page);
  // The work still matches the imported manuscript, so replacing it does not ask.
  await importText(page, B.source);
  await expectEditorValue(page, '#review-source', B.source);
  await expect(textDialog(page)).toHaveCount(0);
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  expect(await workfile(page)).toEqual(before);
  expect(reviews).toHaveLength(0);
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect(page.locator('.review-summary')).toContainText('规则 review-v2');
  await expect(page.locator('.choice-records')).toContainText('0 处适用 / 1 处待确认');
  expect(reviews).toHaveLength(1);
  expect(reviews[0].resolutions).toBeUndefined();
});

function savedManuscript(draft = B) {
  const saved = fixture(draft.source, draft.target, draft.direction);
  return serializeWorkfile({ ...draft, alignments: null, choices: [],
    history: [{ ...draft, alignments: null, report: saved.report, resolutions: [] }] });
}

async function importManuscript(page, content, { confirm = true } = {}) {
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'draft.json', mimeType: 'application/json', buffer: Buffer.from(content) });
  if (confirm) {
    await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
  }
}

for (const origin of ['checked', 'imported']) test(`import undo restores both ${origin} reports and the full manuscript without certifying it`, async ({ page }, info) => {
  const { reviews } = await open(page);
  await prepare(page);
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect(page.locator('.review-current')).toBeVisible();
  if (origin === 'imported') {
    await importManuscript(page, JSON.stringify(await workfile(page)));
    await expect(page.locator('.choice-records')).toContainText('待确认');
  }
  const before = await workfile(page);
  expect(before.history).toHaveLength(2);
  await importManuscript(page, savedManuscript(), { confirm: origin === 'checked' });
  await expectEditorValue(page, '#review-source', B.source);
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  const restored = await workfile(page);
  await info.attach('restored-manuscript', { body: JSON.stringify({ before, restored }), contentType: 'application/json' });
  expect(restored).toEqual(before);
  const result = await workfile(page, '导出当前结果');
  expect(result.report_is_current).toBe(false);
  expect(result.sentence_meaning_evaluated).toBe(false);
  expect(result.verified_stamp.valid).toBe(false);
  expect(result.report).toEqual(before.history.at(-1));
  const markdown = await downloadText(page, '导出 Markdown 报告');
  expect(markdown).toContain(A.source);
  expect(markdown).not.toContain(B.source);
  expect(markdown).toContain(origin === 'imported' ? '导入的旧报告' : '报告已过期');
  await expect(page.locator('.review-current')).toHaveCount(0);
  if (origin === 'imported') await expect(page.locator('.choice-records')).toContainText('待确认');
  // The earlier ordinary choice undo entry still exists beneath both imports.
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  if (origin === 'imported') await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  await expect(page.locator('.choice-records')).toHaveCount(0);
  expect(reviews).toHaveLength(2);
});

test('import undo clears imported reports when the previous manuscript had none', async ({ page }) => {
  const { reviews } = await open(page);
  await openManuscript(page);
  await fillEditor(page, '#review-source', A.source);
  await fillEditor(page, '#review-target', A.target);
  const before = await workfile(page);
  expect(before.history).toEqual([]);
  await importManuscript(page, savedManuscript());
  await expect(page.locator('.review-findings')).toBeVisible();
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  expect(await workfile(page)).toEqual(before);
  await expect(page.locator('.review-findings')).toHaveCount(0);
  expect((await workfile(page, '导出当前结果')).report).toBeNull();
  expect(reviews).toHaveLength(0);
});

test('import undo snapshots reports completed during the pending file read', async ({ page }) => {
  await page.addInitScript(() => {
    const original = File.prototype.arrayBuffer;
    File.prototype.arrayBuffer = function () {
      const read = () => original.call(this);
      window.importReadStarted = true;
      return new Promise(resolve => { window.finishImportRead = async () => resolve(await read()); });
    };
  });
  const { reviews, gate } = await open(page);
  await prepare(page);
  let release;
  gate.next = new Promise(resolve => { release = resolve; });
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect.poll(() => reviews.length).toBe(2);
  await importManuscript(page, savedManuscript(), { confirm: false });
  await expect.poll(() => page.evaluate(() => window.importReadStarted)).toBe(true);
  release();
  await expect(page.locator('.review-current')).toBeVisible();
  const acceptedTime = await workfile(page);
  expect(acceptedTime.history).toHaveLength(2);
  await page.evaluate(() => window.finishImportRead());
  await page.getByRole('dialog', { name: '用导入的稿件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expectEditorValue(page, '#review-source', B.source);
  await page.getByRole('button', { name: '撤销修订', exact: true }).click();
  expect(await workfile(page)).toEqual(acceptedTime);
  expect((await workfile(page, '导出当前结果')).report_is_current).toBe(false);
  expect(reviews).toHaveLength(2);
});

// The synthetic responder proves client request/local currency behavior only;
// it does not evaluate the engine's not_a_term verdict.
test('a narrow keyboard resume fetches fresh basis before explicitly reconfirming not_a_term and rechecking', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const { reviews } = await open(page);
  const saved = fixture(A.source, A.target, A.direction);
  const choice = makeChoice({ ...saved, finding: saved.report.findings[0], candidate: null });
  await importManuscript(page, serializeWorkfile({ ...A, alignments: null, choices: [choice], history: [{ ...A, alignments: null, report: saved.report, resolutions: [] }] }), { confirm: false });
  await expect(page.locator('.choice-records')).toContainText('0 处适用 / 1 处待确认');
  expect(reviews).toHaveLength(0);
  await revealAction(page, '仅获取新依据');
  const fresh = page.getByRole('button', { name: '仅获取新依据', exact: true });
  await fresh.focus();
  await page.keyboard.press('Enter');
  // Imported history already displays its rule; wait for the fresh check.
  await expect(page.locator('.review-current')).toBeVisible();
  expect(reviews).toHaveLength(1);
  expect(reviews[0].resolutions).toBeUndefined();
  await expect(page.locator('.choice-records')).toContainText('0 处适用 / 1 处待确认');
  await page.getByRole('button', { name: '全部 1', exact: true }).click();
  const confirm = page.getByRole('button', { name: '这里不是术语', exact: true });
  await confirm.focus();
  await page.keyboard.press('Enter');
  await expect(page.locator('.choice-records')).toContainText('1 处适用 / 0 处待确认');
  expect(reviews).toHaveLength(1);
  const check = page.getByRole('button', { name: '检查术语', exact: true });
  await check.focus();
  await page.keyboard.press('Enter');
  await expect.poll(() => reviews.length).toBe(2);
  await expect(page.locator('.review-current')).toBeVisible();
  expect(reviews[1].resolutions).toEqual([{ mention_id: '0:2:今汐', choice: 'not_a_term' }]);
  expect(reviews[1].resolution_context.matcher_revision).toMatch(/^[0-9a-f]{64}$/u);
  const result = await workfile(page, '导出当前结果');
  expect(result.sentence_meaning_evaluated).toBe(false);
  expect(result.verified_stamp.valid).toBe(false);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('plain-text import, in-review translation, alignment recovery, and choice-record confirmation', async ({ page }) => {
  const { reviews } = await open(page);
  // Quick mode imports through the same strict UTF-8 reader as manuscript review.
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'gbk.txt', mimeType: 'text/plain', buffer: Buffer.from([0xc4, 0xe3]) });
  await expectEditorValue(page, '#review-source', '');
  await expect(page.locator('.document-workspace .error-panel')).toContainText('文件无效；当前稿件未被替换。');

  // A text past the one-request limit opens in manuscript mode, where the translate button works segment by segment.
  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'long.txt', mimeType: 'text/plain', buffer: Buffer.from('今'.repeat(2005)) });
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'manuscript');
  await expectEditorValue(page, '#review-source', '今'.repeat(2005));
  await expect(page.getByRole('button', { name: '翻译全文', exact: true })).toBeEnabled();

  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'source.md', mimeType: 'text/markdown', buffer: Buffer.from(A.source) });
  await textDialog(page).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expectEditorValue(page, '#review-source', A.source);
  await page.getByRole('button', { name: '翻译全文', exact: true }).click();
  await expectEditorValue(page, '#review-target', A.target);

  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'gbk.txt', mimeType: 'text/plain', buffer: Buffer.from([0xc4, 0xe3]) });
  await expect(page.locator('.document-workspace .error-panel')).toContainText('文件无效；当前稿件未被替换。');
  await expectEditorValue(page, '#review-source', A.source);
  await expectEditorValue(page, '#review-target', A.target);

  await page.getByLabel('选择稿件文件').setInputFiles({ name: 'raw-source.txt', mimeType: 'text/plain', buffer: Buffer.from(B.source) });
  // The open manuscript holds unsaved work, so the text replaces it only after the user confirms.
  await page.getByRole('dialog', { name: '用这个文件替换当前稿件？' }).getByRole('button', { name: '导入并替换', exact: true }).click();
  await expectEditorValue(page, '#review-source', B.source);
  await expectEditorValue(page, '#review-target', '');
  await page.getByRole('button', { name: '翻译全文', exact: true }).click();
  await expectEditorValue(page, '#review-target', B.target);

  await openReview(page);
  await page.locator('.alignment-panel > summary').click();
  await page.getByRole('button', { name: '确认全文为一个对应段', exact: true }).click();
  await fillEditor(page, '#review-target', B.target + '!');
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  // Edit transaction R4: clearing the translation keeps the alignment's source anchor as untranslated, so no recovery prompt.
  await fillEditor(page, '#review-target', '');
  await expect(page.locator('.alignment-row')).toHaveCount(1);
  await expect(page.locator('.alignment-row')).toContainText('此段不评估');
  await expect(page.locator('.alignment-recovery')).toHaveCount(0);
  await fillEditor(page, '#review-target', B.target + '!');
  // R3: deleting the aligned source text leaves no alignment, which opens the recovery prompt.
  await fillEditor(page, '#review-source', '');
  await expect(page.locator('.alignment-recovery')).toBeVisible();
  await fillEditor(page, '#review-source', B.source);
  await page.getByRole('button', { name: '重新确认全文对应', exact: true }).click();
  await expect(page.locator('.alignment-recovery')).toHaveCount(0);
  await expect(page.locator('.alignment-row')).toHaveCount(1);

  const saved = fixture(A.source, A.target, A.direction);
  const choice = makeChoice({ ...saved, finding: saved.report.findings[0], candidate: null });
  await importManuscript(page, serializeWorkfile({ ...A, alignments: null, choices: [choice], history: [{ ...A, alignments: null, report: saved.report, resolutions: [] }] }));
  await revealAction(page, '仅获取新依据');
  await page.getByRole('button', { name: '仅获取新依据', exact: true }).click();
  await expect(page.locator('.review-current')).toBeVisible();
  await page.locator('.choice-records').getByRole('button', { name: '确认此历史选择', exact: true }).click();
  await expect(page.locator('.choice-records')).toContainText('1 处适用 / 0 处待确认');
  await page.getByRole('button', { name: '检查术语', exact: true }).click();
  await expect.poll(() => reviews.length).toBe(2);
  expect(reviews[1].resolutions).toEqual([{ mention_id: '0:2:今汐', choice: 'not_a_term' }]);
});

test('workfile import rejects valid JSON wrapper containing invalid or truncated UTF-8 bytes without U+FFFD replacement', async ({ page }) => {
  const { reviews } = await open(page);
  await openManuscript(page);
  const validJson = serializeWorkfile({ ...B, alignments: null, choices: [], history: [] });
  const [prefix, suffix] = validJson.split(B.source);
  for (const [index, [name, badBytes]] of [
    ['gbk-workfile.json', [0xc4, 0xe3]],
    ['truncated-utf8-workfile.json', [0xe4, 0xbb]],
  ].entries()) {
    const currentSource = `${A.source}${index}`;
    await fillEditor(page, '#review-source', currentSource);
    await fillEditor(page, '#review-target', A.target);
    await expect(page.locator('.document-workspace .error-panel')).toHaveCount(0);
    const buffer = Buffer.concat([Buffer.from(prefix, 'utf8'), Buffer.from(badBytes), Buffer.from(suffix, 'utf8')]);
    await page.getByLabel('选择稿件文件').setInputFiles({ name, mimeType: 'application/json', buffer });
    await expect(page.locator('.document-workspace .error-panel')).toHaveText('文件无效；当前稿件未被替换。');
    await expectEditorValue(page, '#review-source', currentSource);
    await expectEditorValue(page, '#review-target', A.target);
    expect(await readEditorValue(page, '#review-source')).not.toContain('\uFFFD');
    expect(await readEditorValue(page, '#review-target')).not.toContain('\uFFFD');
  }
  expect(reviews).toHaveLength(0);
});
