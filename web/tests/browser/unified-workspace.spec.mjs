import { lane, openPairs } from '../helpers/editor.mjs';
import { test, expect } from '@playwright/test';
import { serializeWorkfile } from '../../lib/manuscript.js';
import { msg } from '../../lib/messages.ts';
import { fixture, freshApiReport } from '../fixtures/manuscript.mjs';
import { expectEditorValue, fillEditor, openReview } from '../helpers/editor.mjs';
import { S, fillPair, openWorkbench, rng, semanticResponse } from '../helpers/semantic-routes.mjs';
import { fulfillDocument } from '../helpers/document-fake.mjs';

// One document workspace: quick translation and manuscript review are two layouts of one controller. A long text, an
// imported manuscript or an explicit switch moves to manuscript mode in place, with no handoff dialog and nothing lost;
// the page reads the pool and capabilities once; redo and IME composition reach the real editors; nothing is stored.
const BASE = process.env.WUWATERM_BROWSER_URL ?? '';
const m = msg('zh');
const w = m.workspace;
const POOL = {
  status: 'available', translation_enabled: true,
  terms: { used: 0, limit: 100, remaining: 100 },
  translations: { used: 0, limit: 100, remaining: 100 },
  characters: { used: 0, limit: 10000, remaining: 10000 },
  reviews: { used: 0, limit: 60, remaining: 60 },
  reset_at: '2099-01-01T00:00:00Z',
};

async function open(page) {
  const calls = [];
  const translations = [];
  const runs = [];
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    calls.push(path);
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: ['translation-context-v1', 'document-translation-v1'], request_id: 'synthetic' } });
    if (path === '/api/pool') return route.fulfill({ json: POOL });
    if (path === '/api/documents/translations') {
      const body = route.request().postDataJSON();
      runs.push(route.request().headers()['x-wuwaterm-translation-run']);
      translations.push(body);
      return fulfillDocument(route, body, 'Jinhsi.', { kind: 'exact', requestId: 'synthetic-translation' });
    }
    if (path === '/api/reviews') {
      const body = route.request().postDataJSON();
      return route.fulfill({ json: freshApiReport(fixture(body.source, body.target, body.direction).report) });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  return { calls, translations, runs };
}

const mode = page => page.locator('.document-workspace');
const storage = page => page.evaluate(async () => ({
  local: localStorage.length,
  session: sessionStorage.length,
  idb: typeof indexedDB?.databases === 'function' ? (await indexedDB.databases()).length : 0,
}));

test('a page load reads the pool once and capabilities once, reads no dictionary info, and stores nothing', async ({ page }) => {
  const { calls } = await open(page);
  await expect.poll(() => calls.filter(p => p === '/api/capabilities').length).toBe(1);
  // Give any late duplicate a chance to show up before counting.
  await page.waitForTimeout(500);
  expect(calls.filter(p => p === '/api/pool')).toHaveLength(1);
  expect(calls.filter(p => p === '/api/capabilities')).toHaveLength(1);
  expect(calls.filter(p => p === '/api/meta')).toHaveLength(0);
  await expect(mode(page)).toHaveAttribute('data-mode', 'quick');
  expect(await storage(page)).toEqual({ local: 0, session: 0, idb: 0 });
});

test('quick translation fills the shared document, and passing 2,000 characters moves to manuscript in place with focus, caret and history', async ({ page }) => {
  const { translations } = await open(page);
  const source = page.locator('#review-source');
  await source.fill('今汐。');
  await page.getByRole('button', { name: m.translation.submitIdle, exact: true }).click();
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi.');
  expect(translations.map(body => [body.source, body.to])).toEqual([['今汐。', undefined]]);
  await expect(page.locator('.translation-result')).toContainText(m.translation.kindExact);

  // Typing on past the limit: the same editor keeps focus and caret, and the switch asks nothing.
  await source.focus();
  await page.evaluate(() => { const box = document.getElementById('review-source'); box.setSelectionRange(box.value.length, box.value.length); });
  const added = '甲'.repeat(2000);
  await page.keyboard.insertText(added);
  await expect(mode(page)).toHaveAttribute('data-mode', 'manuscript');
  await expect(page.locator('.notice-state')).toHaveText(m.notices.switchedToManuscript);
  await expect(page.getByRole('dialog')).toHaveCount(0);
  await expectEditorValue(page, '#review-source', '今汐。' + added);
  await expectEditorValue(page, '#review-target', 'Jinhsi.');
  const caret = await page.evaluate(() => {
    const el = document.activeElement;
    const view = el?.__cm6View ?? el?.cmView?.view;
    if (view) return { id: el.id, at: view.state.selection.main.from, length: view.state.doc.length };
    return { id: el?.id, at: el?.selectionStart, length: el?.value?.length };
  });
  expect(caret).toEqual({ id: 'review-source', at: 2003, length: 2003 });
  await expect(page.getByRole('button', { name: w.modeQuick, exact: true })).toBeDisabled();

  // Undo still holds the quick translation step: one undo drops the long insert, the next the translation.
  await page.getByRole('button', { name: m.review.undo, exact: true }).click();
  await expectEditorValue(page, '#review-source', '今汐。');
  await expectEditorValue(page, '#review-target', 'Jinhsi.');
  await expect(mode(page)).toHaveAttribute('data-mode', 'manuscript');
  await page.getByRole('button', { name: m.review.undo, exact: true }).click();
  await expectEditorValue(page, '#review-target', '');
  expect(await storage(page)).toEqual({ local: 0, session: 0, idb: 0 });
});

test('one quick answer stays put until a deliberate retranslation, new input or new direction', async ({ page }) => {
  const { runs } = await open(page);
  const source = page.locator('#review-source');
  const submit = page.locator('.quick-run button[type="submit"]');
  await source.fill('今汐。');
  await source.press('Control+Enter');
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi.');
  await expect(submit).toHaveCount(0);
  await source.press('Meta+Enter');
  await source.evaluate(el => el.form.requestSubmit());
  await expect(page.locator('.translation-result')).toContainText(m.translation.kindExact);
  expect(runs).toHaveLength(1);

  await page.getByTestId('tools-menu').locator('summary').click();
  await page.getByRole('button', { name: m.review.translateUpdate, exact: true }).click();
  await expect.poll(() => runs.length).toBe(2);
  await expect(page.locator('.translation-result')).toBeVisible();
  expect(runs[0]).toBeTruthy();
  expect(runs[1]).not.toBe(runs[0]);
  await page.getByLabel(m.translation.directionAria).selectOption('zh');
  await expect(submit).toBeEnabled();
  expect(runs).toHaveLength(2);
});

test('send another quick message independently and undo the clear without losing a correction', async ({ page }) => {
  const { runs } = await open(page);
  const source = page.locator('#review-source');
  const target = page.locator('#review-target');
  const direction = page.getByLabel(m.translation.directionAria);
  await direction.selectOption('en');
  await source.fill('今汐。');
  await expect(page.locator('.more-lookups')).toHaveJSProperty('open', false);
  await source.press('Enter');
  await expect(source).toHaveValue('今汐。\n');
  await source.press('Backspace');
  for (const flags of [{ isComposing: true }, { repeat: true }]) {
    await source.dispatchEvent('keydown', { key: 'Enter', ctrlKey: true, ...flags });
  }
  await expect(source).toHaveValue('今汐。');
  expect(runs).toEqual([]);
  await source.press('Control+Enter');
  await expect(target).toHaveValue('Jinhsi.');
  await target.fill('Jinhsi! 🌙');
  await page.getByRole('button', { name: m.translation.clearQuick }).click();
  await expect(source).toBeFocused();
  await expect(source).toHaveValue('');
  await expect(target).toHaveValue('');
  await expect(direction).toHaveValue('en');
  await page.getByRole('button', { name: m.review.undo, exact: true }).click();
  await expect(source).toHaveValue('今汐。');
  await expect(target).toHaveValue('Jinhsi! 🌙');
  await page.getByRole('button', { name: w.redo, exact: true }).click();
  await expect(target).toHaveValue('');
  expect(runs).toHaveLength(1);
  await source.fill('今汐。');
  await source.press('Meta+Enter');
  await expect(target).toHaveValue('Jinhsi.');
  expect(runs).toHaveLength(2);
  expect(runs[0]).toBeTruthy();
  expect(runs[1]).toBeTruthy();
  expect(runs[1]).not.toBe(runs[0]);
});

test('continuing over a changed source is the main button only while the translation is still machine text', async ({ page }) => {
  await open(page);
  await page.locator('#review-source').fill('今汐。');
  await page.getByRole('button', { name: m.translation.submitIdle, exact: true }).click();
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi.');
  await page.getByRole('button', { name: w.modeManuscript, exact: true }).click();
  await fillEditor(page, '#review-source', '今汐。今汐。');
  const update = page.getByRole('button', { name: m.review.translateUpdate, exact: true });
  const resume = page.getByRole('button', { name: S.resumeTranslate, exact: true });
  await expect(resume).toHaveClass(/primary-button/);
  await expect(update).toHaveClass(/secondary-button/);
  await fillEditor(page, '#review-target', 'My own wording.');
  await fillEditor(page, '#review-source', '今汐。今汐。今汐。');
  await expect(resume).toHaveCount(0);
  await expect(update).toHaveClass(/secondary-button/);
});

test('opening manuscript review keeps the quick translation and its direction, and a check runs on the same document', async ({ page }) => {
  await open(page);
  await page.getByLabel(m.translation.directionAria).selectOption('en');
  await page.locator('#review-source').fill('今汐。');
  await page.getByRole('button', { name: m.translation.submitIdle, exact: true }).click();
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi.');
  await page.getByRole('button', { name: w.modeManuscript, exact: true }).click();
  await expect(mode(page)).toHaveAttribute('data-mode', 'manuscript');
  await expectEditorValue(page, '#review-source', '今汐。');
  await expect(page.getByLabel(m.review.directionAria)).toHaveValue('en');
  // The texts came from this page's translation, so the check is asked for inside the review panel.
  await openReview(page);
  await page.getByRole('button', { name: m.review.checkIdle, exact: true }).click();
  await expect(page.locator('.review-current')).toHaveText(m.review.summaryCurrent);
  // Back to quick: still the same document.
  await page.getByRole('button', { name: w.modeQuick, exact: true }).click();
  await expect(mode(page)).toHaveAttribute('data-mode', 'quick');
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi.');
});

test('importing a manuscript from quick mode opens it in manuscript mode without a handoff dialog', async ({ page }) => {
  await open(page);
  const file = serializeWorkfile({ source: '今汐。', target: 'Jinhsi.', direction: 'en', alignments: null, choices: [], history: [] });
  await page.getByLabel(m.review.importFileAria).setInputFiles({ name: 'draft.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await expect(mode(page)).toHaveAttribute('data-mode', 'manuscript');
  await expectEditorValue(page, '#review-source', '今汐。');
  await expectEditorValue(page, '#review-target', 'Jinhsi.');
  await expect(page.locator('.notice-state')).toHaveText(m.notices.imported);
  await expect(page.getByRole('dialog')).toHaveCount(0);
});

test('redo brings back an edit that took alignments out, and undo restores them again', async ({ page }) => {
  await open(page);
  const SOURCE = '甲一。\n\n甲二。\n\n甲三。';
  const TARGET = 'One.\n\nTwo.\n\nThree.';
  const alignments = [
    { source: { start: 0, end: 3, text: '甲一。' }, target: { start: 0, end: 4, text: 'One.' } },
    { source: { start: 5, end: 8, text: '甲二。' }, target: { start: 6, end: 10, text: 'Two.' } },
    { source: { start: 10, end: 13, text: '甲三。' }, target: { start: 12, end: 18, text: 'Three.' } },
  ];
  const file = serializeWorkfile({ source: SOURCE, target: TARGET, direction: 'en', alignments, choices: [], history: [] });
  await page.getByLabel(m.review.importFileAria).setInputFiles({ name: 'aligned.json', mimeType: 'application/json', buffer: Buffer.from(file) });
  await openReview(page);
  await openPairs(page);
  const linked = lane(page, 'source').filter({ hasText: m.review.paired });
  const redo = page.getByRole('button', { name: w.redo, exact: true });
  const undo = page.getByRole('button', { name: m.review.undo, exact: true });
  await expect(linked).toHaveCount(3);
  await expect(redo).toBeDisabled();
  // Deleting '。\n\n甲' joins the first two paragraphs: only the two entries it crosses leave the list.
  await page.locator('#review-source').evaluate(el => el.__cm6View.dispatch({ changes: { from: 2, to: 6 } }));
  await expect(lane(page, 'source').first()).toContainText(m.review.uncertain);
  await expect(linked).toHaveCount(1);
  await undo.click();
  await expect(linked).toHaveCount(3);
  await expect(redo).toBeEnabled();
  await redo.click();
  await expectEditorValue(page, '#review-source', '甲一二。\n\n甲三。');
  await expect(page.locator('.notice-state')).toHaveText(m.notices.redoLocal);
  await expect(linked).toHaveCount(1);
  await expect(redo).toBeDisabled();
  await undo.click();
  await expectEditorValue(page, '#review-source', SOURCE);
  await expect(linked).toHaveCount(3);
  // A new edit makes the undone step unreachable.
  await fillEditor(page, '#review-target', TARGET + ' ');
  await expect(redo).toBeDisabled();
});

test('an IME composition in the editor is one undo step', async ({ page, browserName }) => {
  test.skip(browserName !== 'chromium', 'Input.imeSetComposition is a Chromium DevTools command');
  await open(page);
  const source = page.locator('#review-source');
  await source.fill('Alpha');
  await source.focus();
  await page.evaluate(() => { const box = document.getElementById('review-source'); box.setSelectionRange(5, 5); });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Input.imeSetComposition', { text: 'n', selectionStart: 1, selectionEnd: 1 });
  await cdp.send('Input.imeSetComposition', { text: 'ni', selectionStart: 2, selectionEnd: 2 });
  await cdp.send('Input.imeSetComposition', { text: '你', selectionStart: 1, selectionEnd: 1 });
  await cdp.send('Input.insertText', { text: '你' });
  await expect(source).toHaveValue('Alpha你');
  await page.getByRole('button', { name: m.review.undo, exact: true }).click();
  await expect(source).toHaveValue('Alpha');
  await page.getByRole('button', { name: w.redo, exact: true }).click();
  await expect(source).toHaveValue('Alpha你');
});

test('the runtime drawer holds the pool explanation and reads dictionary info only on request', async ({ page }) => {
  const { calls } = await open(page);
  await page.route('**/api/meta', route => { calls.push('/api/meta'); return route.fulfill({ json: {
    schema_version: '3.6', source_commit: 'abc123', game_version: '2.4', resource_version: null, changelist: null, term_count: 12, request_id: 'meta-1',
  } }); });
  await page.getByRole('button', { name: w.details, exact: true }).click();
  const drawer = page.getByRole('dialog', { name: w.drawerTitle });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText(m.pool.noticeTitle);
  expect(calls.filter(p => p === '/api/meta')).toHaveLength(0);
  await drawer.getByRole('button', { name: m.provenance.open, exact: true }).click();
  await expect(drawer).toContainText('2.4');
  await drawer.getByRole('button', { name: w.drawerClose, exact: true }).click();
  await expect(drawer).toBeHidden();
  await expect(page.locator('.runtime-status')).toContainText('2.4');
  expect(calls.filter(p => p === '/api/meta')).toHaveLength(1);
});

test('CM6 incremental highlights keep untouched marks with zero redundant dispatches, drop touched marks immediately, and rebuild across undo/import/mode switch', async ({ page }) => {
  const source = '今汐与声骸一起巡查。';
  const target = 'Jinhsi and Echo patrol together.';
  const rec = await openWorkbench(page, {
    capabilities: ['semantic-review-v1'],
    respond: req => semanticResponse(req, [
      {
        category: 'meaning_shift',
        source: rng(req.source, '今汐'),
        target: rng(req.target, 'Jinhsi'),
        confidence: 'high',
        rationale: 'Highlight 1.',
      },
      {
        category: 'omission',
        source: rng(req.source, '声骸'),
        target: rng(req.target, 'Echo'),
        confidence: 'high',
        rationale: 'Highlight 2.',
      },
    ]),
  });

  await fillPair(page, source, target);
  await expect(page.locator('#review-source[data-editor-surface="cm6"]')).toBeVisible();
  await page.getByRole('button', { name: S.start, exact: true }).click();
  await expect.poll(() => rec.semantic.length).toBe(1);

  const readHighlights = () => page.evaluate(() => {
    const el = document.querySelector('#review-source');
    return Array.from(el.querySelectorAll('.cm-wt-hl')).map(node => node.textContent);
  });

  await expect.poll(readHighlights).toEqual(['今汐', '声骸']);
  const legend = page.locator('.editor-toolbar .highlight-legend');
  await expect(legend.getByRole('note')).toBeHidden();
  await legend.locator('summary').click();
  await expect(legend.getByRole('note')).toContainText(w.highlightLegendTerm);
  await legend.locator('summary').click();
  await expect(page.locator('.local-draft-bar .manuscript-save-state')).toBeVisible();

  // Spy on CM6 dispatches to count pure highlight-sync dispatches (effects without doc changes).
  await page.evaluate(() => {
    const el = document.querySelector('#review-source');
    const view = el.__cm6View;
    window.__hlDispatchCount = 0;
    const origDispatch = view.dispatch.bind(view);
    view.dispatch = (...args) => {
      const first = args[0];
      const hasChanges = Boolean(first && typeof first === 'object' && 'changes' in first && first.changes);
      const hasEffects = Boolean(first && typeof first === 'object' && 'effects' in first && first.effects);
      if (!hasChanges && hasEffects) window.__hlDispatchCount += 1;
      return origDispatch(...args);
    };
  });

  // 1) Continuous typing before and after highlighted spans: untouched highlights stay intact with 0 highlight dispatches.
  for (const edit of [
    { from: 0, to: 0, insert: '甲' },
    { from: 1, to: 1, insert: '乙' },
    { from: -1, to: -1, insert: '！' },
    { from: -1, to: -1, insert: '？' },
  ]) {
    const immediate = await page.evaluate(async spec => {
      const el = document.querySelector('#review-source');
      const view = el.__cm6View;
      const pos = spec.from < 0 ? view.state.doc.length : spec.from;
      view.dispatch({ changes: { from: pos, to: pos, insert: spec.insert } });
      const syncMarks = Array.from(el.querySelectorAll('.cm-wt-hl')).map(n => n.textContent);
      await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
      const settledMarks = Array.from(el.querySelectorAll('.cm-wt-hl')).map(n => n.textContent);
      return { syncMarks, settledMarks, hlDispatches: window.__hlDispatchCount };
    }, edit);
    expect(immediate.syncMarks).toEqual(['今汐', '声骸']);
    expect(immediate.settledMarks).toEqual(['今汐', '声骸']);
    expect(immediate.hlDispatches).toBe(0);
  }
  await expect(page.locator('.highlight-legend')).toBeVisible();

  // 2) Insert strictly inside '声骸' -> drops '声骸' immediately (never stretched), keeps '今汐'.
  const afterInsideInsert = await page.evaluate(async () => {
    const el = document.querySelector('#review-source');
    const view = el.__cm6View;
    const docText = view.state.doc.toString();
    const pos = docText.indexOf('声骸') + 1;
    view.dispatch({ changes: { from: pos, to: pos, insert: 'x' } });
    const syncMarks = Array.from(el.querySelectorAll('.cm-wt-hl')).map(n => n.textContent);
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const settledMarks = Array.from(el.querySelectorAll('.cm-wt-hl')).map(n => n.textContent);
    return { syncMarks, settledMarks };
  });
  expect(afterInsideInsert.syncMarks).toEqual(['今汐']);
  expect(afterInsideInsert.settledMarks).toEqual(['今汐']);

  // 3) Delete a character inside '今汐' -> drops '今汐' immediately (never shortened to '今'), transitions cleanly to [].
  const afterInsideDelete = await page.evaluate(async () => {
    const el = document.querySelector('#review-source');
    const view = el.__cm6View;
    const docText = view.state.doc.toString();
    const pos = docText.indexOf('今汐');
    view.dispatch({ changes: { from: pos + 1, to: pos + 2, insert: '' } });
    const syncMarks = Array.from(el.querySelectorAll('.cm-wt-hl')).map(n => n.textContent);
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const settledMarks = Array.from(el.querySelectorAll('.cm-wt-hl')).map(n => n.textContent);
    return { syncMarks, settledMarks };
  });
  expect(afterInsideDelete.syncMarks).toEqual([]);
  expect(afterInsideDelete.settledMarks).toEqual([]);

  // Edits at two distant carets have separate undo steps. Only restore the word just repaired.
  const undo = page.getByRole('button', { name: m.review.undo, exact: true });
  await undo.click();
  await expect.poll(readHighlights).toEqual(['今汐']);
  await undo.click();
  await expect.poll(readHighlights).toEqual(['今汐', '声骸']);

  // 5) Mode switch (manuscript -> quick -> manuscript) restores highlights cleanly on remount.
  await page.getByRole('button', { name: w.modeQuick, exact: true }).click();
  await expect(mode(page)).toHaveAttribute('data-mode', 'quick');
  await page.getByRole('button', { name: w.modeManuscript, exact: true }).click();
  await expect(page.locator('#review-source[data-editor-surface="cm6"]')).toBeVisible();
  await expect.poll(readHighlights).toEqual(['今汐', '声骸']);

  // 6) External replacement via import clears old document highlights (never carries them onto the new document).
  const replacementFile = serializeWorkfile({
    source: '另一段完全不同的文本。',
    target: 'Another completely different text.',
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
  });
  await page.getByLabel(m.review.importFileAria).setInputFiles({
    name: 'fresh.json',
    mimeType: 'application/json',
    buffer: Buffer.from(replacementFile),
  });
  await page.getByRole('dialog').getByRole('button', { name: m.review.importReplaceConfirm, exact: true }).click();
  await expectEditorValue(page, '#review-source', '另一段完全不同的文本。');
  await expect.poll(readHighlights).toEqual([]);
  await expect(page.locator('.highlight-legend')).toHaveCount(0);
});

test('CM6 manuscript mode exposes valid DOMObserver fields and folds desktop IME composition into one undo step', async ({ page, browserName }) => {
  test.skip(browserName !== 'chromium', 'Input.imeSetComposition is a Chromium DevTools command');
  await open(page);
  await page.locator('.mode-switch button').nth(1).click();
  await expect(page.locator('#review-source[data-editor-surface="cm6"]')).toBeVisible();
  await fillEditor(page, '#review-source', 'Alpha');

  const observerShape = await page.evaluate(() => {
    const view = document.querySelector('#review-source')?.__cm6View;
    const obs = view?.observer;
    return {
      hasObserver: Boolean(obs && typeof obs === 'object'),
      hasFlush: typeof obs?.flush === 'function',
      delayedFlushType: typeof obs?.delayedFlush,
      delayedFlushValue: obs?.delayedFlush,
      delayedAndroidKeyIsNullOrObj: obs?.delayedAndroidKey === null || typeof obs?.delayedAndroidKey === 'object',
    };
  });
  expect(observerShape).toEqual({
    hasObserver: true,
    hasFlush: true,
    delayedFlushType: 'number',
    delayedFlushValue: -1,
    delayedAndroidKeyIsNullOrObj: true,
  });

  await page.evaluate(() => {
    const el = document.querySelector('#review-source');
    const view = el.__cm6View;
    view.contentDOM.focus();
    const end = view.state.doc.length;
    view.dispatch({ selection: { anchor: end, head: end } });
  });
  const cdp = await page.context().newCDPSession(page);
  await cdp.send('Input.imeSetComposition', { text: 'n', selectionStart: 1, selectionEnd: 1 });
  await cdp.send('Input.imeSetComposition', { text: 'ni', selectionStart: 2, selectionEnd: 2 });
  await cdp.send('Input.imeSetComposition', { text: '你', selectionStart: 1, selectionEnd: 1 });
  await cdp.send('Input.insertText', { text: '你' });
  await expectEditorValue(page, '#review-source', 'Alpha你');

  await page.getByRole('button', { name: m.review.undo, exact: true }).click();
  await expectEditorValue(page, '#review-source', 'Alpha');
  await page.getByRole('button', { name: w.redo, exact: true }).click();
  await expectEditorValue(page, '#review-source', 'Alpha你');
});
