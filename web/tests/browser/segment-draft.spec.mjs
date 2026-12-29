import { test, expect } from '@playwright/test';
import { msg } from '../../lib/messages.ts';
import { semanticMsg } from '../../lib/semantic-messages.ts';
import { expectEditorValue, fillEditor, readEditorSelection } from '../helpers/editor.mjs';
import { BASE, openManuscript, poolBody } from '../helpers/semantic-routes.mjs';
import { frame, plan } from '../helpers/document-fake.mjs';

const M = msg('zh');
// Three paragraphs that are sent one by one.
const SOURCE = [1, 2, 3].map(n => `第${n}段。${'夜归军的队伍正在集结，准备前往无光之森。'.repeat(55)}`).join('\n\n');
const TALL = 'Jinhsi stands on the walls of Jinzhou. '.repeat(20).trim();

/** Replaces the translation route with replies this test writes frame by frame, so that one can stop in the middle. */
async function openWithHeldStreams(page, source = SOURCE) {
  await page.addInitScript(() => {
    const real = window.fetch.bind(window);
    window.__streams = [];
    window.fetch = async (input, init) => {
      if (!String(input?.url ?? input).endsWith('/api/documents/translations')) return real(input, init);
      let controller;
      const body = new ReadableStream({ start(c) { controller = c; } });
      window.__streams.push({
        sent: JSON.parse(init.body),
        push: text => controller.enqueue(new TextEncoder().encode(text)),
        fail: () => controller.error(new TypeError('network error')),
      });
      return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
    };
  });
  await page.route('**/api/**', route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/pool') return route.fulfill({ json: poolBody() });
    if (path === '/api/capabilities') return route.fulfill({ json: { capabilities: ['document-translation-v1'], request_id: 'caps' } });
    return route.fulfill({ status: 404, json: { status: 'unavailable', reason: 'not_found' } });
  });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  await openManuscript(page, { review: false });
  await fillEditor(page, '#review-source', source);
}

/** The n-th request the page sent, from 1, answered as far as the unit it translates. */
async function heldStream(page, n) {
  await page.waitForFunction(count => window.__streams.length >= count, n);
  const call = (method, ...args) => page.evaluate(([i, m, a]) => window.__streams[i][m](...a), [n - 1, method, args]);
  const push = (event, data) => call('push', frame(event, data));
  const { all, pending, unit, direction } = plan(await page.evaluate(i => window.__streams[i].sent, n - 1));
  const request_id = `req-${n}`;
  await push('start', { request_id, direction, units: all.length, remaining: pending.length });
  await push('unit', unit);
  return {
    draft: text => push('draft', { start: unit.start, text }),
    drop: () => call('fail'),
    // The page stops reading at `complete` and cancels the stream itself.
    finish: async text => {
      await push('segment', { ...unit, text, kind: 'llm', dictionary_miss: false });
      await push('complete', pending.length > 1
        ? { status: 'partial', reason: 'unit_limit', usage: { model_calls: 1 } }
        : { status: 'done', usage: { model_calls: 1 } });
    },
  };
}

const twoFrames = page => page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));

for (const width of [390, 1440]) for (const repeated of [false, true])
test(`compare ${repeated ? 'a repeated line' : 'an unchanged reply'} and retry just that passage at ${width}px`, async ({ page }) => {
  const s = semanticMsg('zh');
  const tail = '🌙 The last guard closed the gates after we had all come home.';
  const first = repeated ? 'First.\n' + tail : 'First.';
  const [before, second, after] = SOURCE.split('\n\n');
  const middle = repeated ? second : Array.from({ length: 42 }, (_, i) => `第${i + 1}步，沿着标记穿过山谷，和同伴一起找到传送点再回来。`).join('\n');
  const source = ['🌿' + before, middle, after].join('\n\n');
  await page.setViewportSize({ width, height: 844 });
  await openWithHeldStreams(page, source);
  const click = name => page.getByRole('button', { name, exact: true }).click();
  await click(s.translateLong);
  const alert = page.getByTestId('delivery-check');
  await (await heldStream(page, 1)).finish(first);
  await (await heldStream(page, 2)).finish(repeated ? '🌿 Another night.\n' + tail + '\nThe gates reopened.' : middle);
  const last = await heldStream(page, 3);
  await expect(alert).toHaveCount(0);
  await last.finish('Last.');
  await expect(alert).toContainText((repeated ? s.repeated : s.unchanged).replace('{n}', '2'));
  await expect(page.getByText(s.notices.translateRunDone, { exact: true })).toHaveCount(0);
  await expect(page.getByTestId('translate-run')).toHaveCount(0);
  await click(s.compareUnchanged);
  for (const side of ['source', 'target']) {
    const selection = repeated && side === 'target' ? tail : middle;
    await expect.poll(async () => (await readEditorSelection(page, '#review-' + side)).text).toBe(selection);
  }
  await click(repeated ? s.keepRepeated : s.keepUnchanged);
  await expect(alert).toHaveCount(0);
  await click(M.review.undo);
  await expect(alert).toBeVisible();
  expect(await page.evaluate(() => window.__streams.length)).toBe(3);
  await click(s.segRetranslate);
  const retry = await heldStream(page, 4);
  const start = Array.from('🌿' + before + '\n\n').length;
  expect(await page.evaluate(() => window.__streams[3].sent.scope)).toEqual([{ start, end: start + middle.length }]);
  await retry.finish('Middle.');
  await expectEditorValue(page, '#review-target', first + '\n\nMiddle.\n\nLast.');
  await expect(alert).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test('on a phone the draft stays in view until the reader takes over, and following never moves the source', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openWithHeldStreams(page);
  await page.getByRole('button', { name: semanticMsg('zh').translateLong, exact: true }).click();
  const draft = page.getByTestId('segment-draft');
  const scroller = page.locator('[data-editor-id="review-target"] .cm-scroller');
  const endOfDraftShows = () => scroller.evaluate(el => {
    const box = el.querySelector('.segment-draft')?.getBoundingClientRect();
    const frame = el.getBoundingClientRect();
    return !!box && box.bottom > frame.top && box.bottom <= frame.bottom + 1;
  });
  const longer = 'The Shorekeeper hands the record to the Rover. '.repeat(6);
  const resume = () => page.getByRole('button', { name: semanticMsg('zh').resumeTranslate, exact: true }).click();

  const first = await heldStream(page, 1);
  await first.draft('The Midnight Rangers');
  await expect(draft).toContainText(M.streaming.previewTag);
  await expect(draft).toBeInViewport();
  const source = page.locator('[data-editor-id="review-source"] .cm-scroller');
  const tops = () => Promise.all([source, scroller].map(box => box.evaluate(el => el.scrollTop)));
  const [sourceTop] = await tops();
  await first.finish(TALL);

  // The first segment fills the box: the second draft is below it, and comes into view by itself.
  const second = await heldStream(page, 2);
  await second.draft('The Shorekeeper');
  await expect(draft).toContainText('The Shorekeeper');
  await expect.poll(endOfDraftShows).toBe(true);
  await expect(draft).toBeInViewport();
  await expectEditorValue(page, '#review-target', `${TALL}\n\n`);
  // Following moves the translation box alone, not the source beside it.
  await twoFrames(page);
  expect((await tops())[0]).toBe(sourceTop);

  // The reader scrolls away: a longer draft does not pull the box back.
  await scroller.hover();
  const scrolledAway = async () => {
    await page.mouse.wheel(0, -5_000);
    await expect.poll(() => scroller.evaluate(el => el.scrollTop)).toBe(0);
  };
  await scrolledAway();
  await second.draft(longer);
  await expect(draft).toContainText('Rover');
  await twoFrames(page);
  expect(await scroller.evaluate(el => el.scrollTop)).toBe(0);

  // Back down to where it is being written: the box follows again as the draft grows.
  const top = () => scroller.evaluate(el => el.scrollTop);
  const grow = async times => {
    await second.draft(longer.repeat(times));
    await expect.poll(async () => (await draft.textContent()).length).toBeGreaterThan(longer.length * times);
    await twoFrames(page);
  };
  await page.mouse.wheel(0, 5_000);
  await expect.poll(endOfDraftShows).toBe(true);
  await grow(2);
  await expect.poll(endOfDraftShows).toBe(true);

  // A nudge up that leaves the end of the draft on screen takes over, and does not count as coming back.
  await scroller.hover();
  const followed = await top();
  await page.mouse.wheel(0, -15);
  await expect.poll(top).toBeLessThan(followed);
  await twoFrames(page);
  expect(await endOfDraftShows()).toBe(true);
  const nudged = await top();
  await grow(3);
  expect(await top()).toBe(nudged);
  expect(await endOfDraftShows()).toBe(false);

  // Scrolled away again, then paused: neither the pause nor a longer draft pulls the box back.
  await scrolledAway();
  await page.getByRole('button', { name: semanticMsg('zh').pause, exact: true }).click();
  await grow(4);
  expect(await top()).toBe(0);

  await second.drop();
  await expect(draft).toHaveCount(0);
  await expectEditorValue(page, '#review-target', `${TALL}\n\n`);

  // Continuing follows again. Scrolling the source, which takes the translation box with it, ends that as well.
  await resume();
  const third = await heldStream(page, 3);
  await third.draft('The Shorekeeper');
  await expect.poll(endOfDraftShows).toBe(true);
  const [before] = await tops();
  await source.hover();
  await page.mouse.wheel(0, 200);
  await expect.poll(async () => (await tops())[0]).toBeGreaterThan(before);
  await twoFrames(page);
  const held = await tops();
  await third.draft(longer);
  await expect(draft).toContainText('Rover');
  await twoFrames(page);
  expect(await tops()).toEqual(held);
  await third.drop();

  // A segment written while following leaves the source where it was, the last one too. Each draft is as long as the
  // text that replaces it: that write is the one that used to carry the source box to its end.
  await resume();
  const fourth = await heldStream(page, 4);
  await fourth.draft(TALL);
  await expect.poll(endOfDraftShows).toBe(true);
  await twoFrames(page);
  const [kept] = await tops();
  await fourth.finish(TALL);
  await expectEditorValue(page, '#review-target', `${TALL}\n\n${TALL}\n\n`);
  await twoFrames(page);
  expect((await tops())[0]).toBe(kept);
  const fifth = await heldStream(page, 5);
  await fifth.draft(TALL);
  await expect.poll(endOfDraftShows).toBe(true);
  await fifth.finish(TALL);
  await expectEditorValue(page, '#review-target', `${TALL}\n\n${TALL}\n\n${TALL}`);
  await twoFrames(page);
  expect((await tops())[0]).toBe(kept);
});

test('a partial retranslation never replaces the previous text, even after a disconnect and resume', async ({ page }) => {
  const previous = 'Old first paragraph.\n\nOld second paragraph.\n\nOld third paragraph.';
  await openWithHeldStreams(page);
  await fillEditor(page, '#review-target', previous);
  // The source is revised after that translation, so it is offered again.
  const revised = `${SOURCE}完。`;
  await fillEditor(page, '#review-source', revised);
  const retranslate = async () => {
    await page.getByRole('button', { name: M.review.translateUpdate, exact: true }).click();
    await page.getByRole('button', { name: M.review.retranslateConfirm, exact: true }).click();
  };
  const draft = page.getByTestId('segment-draft');
  const resume = page.getByRole('button', { name: semanticMsg('zh').resumeTranslate, exact: true });

  await retranslate();
  const first = await heldStream(page, 1);
  await first.draft('The Midnight Rangers');
  await expect(draft).toBeInViewport();
  await expectEditorValue(page, '#review-target', previous);
  await page.getByRole('button', { name: M.review.undo, exact: true }).click();
  await expect(draft).toHaveCount(0);
  await expectEditorValue(page, '#review-target', previous);
  await expectEditorValue(page, '#review-source', revised);

  await retranslate();
  await (await heldStream(page, 2)).finish('New first paragraph.');
  const third = await heldStream(page, 3);
  await third.draft('The Shorekeeper');
  await third.drop();
  await expect(resume).toBeVisible();
  await expectEditorValue(page, '#review-target', previous);
  await resume.click();
  await (await heldStream(page, 4)).finish('New second paragraph.');
  const last = await heldStream(page, 5);
  await expectEditorValue(page, '#review-target', previous);
  await last.finish('New third paragraph.');
  await expectEditorValue(page, '#review-target', 'New first paragraph.\n\nNew second paragraph.\n\nNew third paragraph.');
  await page.getByRole('button', { name: M.review.undo, exact: true }).click();
  await expectEditorValue(page, '#review-target', previous);
  await expect(resume).toHaveCount(0);
});
