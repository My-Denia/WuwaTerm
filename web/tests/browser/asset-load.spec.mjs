// Files of a new version can answer 404 for under a minute on some edge nodes. These run against the built artifact:
// the guard and the hashed file names exist only there.
import { test, expect } from '@playwright/test';
import { loadGuardScript } from '../../lib/load-guard.ts';
import { msg } from '../../lib/messages.ts';
import { expectEditorContains, fillEditor } from '../helpers/editor.mjs';
import { BASE, installRoutes, longPair, openManuscript, S } from '../helpers/semantic-routes.mjs';

test.skip(process.env.WUWATERM_BROWSER_BUILT !== '1', 'needs the built artifact');

const words = msg('zh').errorPage;
const notice = page => page.locator('#wuwaterm-load-notice');
const missing = { status: 404, body: '' };
// The editor also fetches a static resource, independently of the load guard.
const isProbe = request => request.resourceType() === 'fetch' && /\.(?:js|css)$/u.test(new URL(request.url()).pathname);

// Counts documents and the guard's probes, and runs its 3 s interval in half a second.
async function open(page, options = {}) {
  const seen = { documents: 0, probes: 0 };
  page.on('request', request => {
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) seen.documents++;
    else if (isProbe(request) && request.url().includes('/_next/static/')) seen.probes++;
  });
  await page.addInitScript(() => {
    const later = window.setTimeout;
    window.setTimeout = (run, ms, ...rest) => later(run, ms === 3000 ? 500 : ms, ...rest);
  });
  await installRoutes(page, options);
  return seen;
}

// Nothing more is asked for and the document is not replaced, over three of the shortened intervals.
async function expectQuiet(page, seen) {
  const before = { ...seen };
  await page.waitForTimeout(1_500);
  expect(seen).toEqual(before);
}

test('entry scripts that are missing once come back with one reload', async ({ page, request }) => {
  const html = await (await request.get(BASE + '/')).text();
  const entries = [...html.matchAll(/<script[^>]+src="(\/_next\/static\/[^"]+)"/gu)].map(match => match[1]);
  expect(entries.length).toBeGreaterThan(0);
  // The guard has to be listening before anything it could miss, whatever order the files happen to fail in.
  const guard = html.indexOf('wuwaterm-load-notice');
  expect(guard).toBeGreaterThan(0);
  expect(guard).toBeLessThan(html.indexOf('<link rel="stylesheet"'));
  expect(guard).toBeLessThan(html.indexOf(entries[0]));
  const seen = await open(page);
  const asked = new Map();
  // The first document finds none of them; the guard's own requests and the next document do.
  await page.route('**/_next/static/**', route => {
    const path = new URL(route.request().url()).pathname;
    const probe = isProbe(route.request());
    if (probe && entries.includes(path)) asked.set(path, (asked.get(path) ?? 0) + 1);
    return seen.documents === 1 && !probe && entries.includes(path) ? route.fulfill(missing) : route.continue();
  });
  await page.goto(BASE + '/');
  await expect(notice(page)).toContainText(words.loadRetrying);
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 15_000 });
  await expect(notice(page)).toHaveCount(0);
  expect(seen.documents).toBe(2);
  // Every missing file had to answer twice: one good answer was not reliable on the night this happened.
  expect(asked.size).toBeGreaterThan(0);
  expect(Math.min(...asked.values())).toBeGreaterThanOrEqual(2);
  // A page with the guard and nothing else: it names no file of the build, so there is nothing to ask about.
  const guardOnly = `<!doctype html><html lang="zh-CN"><head><script>${loadGuardScript({ zh: words, en: msg('en').errorPage })}</script></head><body></body></html>`;
  await page.route(url => url.search === '?bare', route => route.fulfill({ contentType: 'text/html; charset=utf-8', body: guardOnly }));
  await page.goto(BASE + '/?bare');
  const before = { ...seen };
  // An extension's own failed import, in the same words, is not a failure of this site.
  await page.evaluate(() => ['content.js', '_next/static/content.js'].forEach(path => dispatchEvent(new ErrorEvent('error', {
    message: `TypeError: Failed to fetch dynamically imported module: chrome-extension://abcdefgh/${path}`,
    filename: 'chrome-extension://abcdefgh/content.js',
  }))));
  await expect(notice(page)).toHaveCount(0);
  // Safari names no address. With nothing to ask about there is no reload, only the message at the deadline.
  await page.evaluate(() => dispatchEvent(new ErrorEvent('error', { message: 'TypeError: Importing a module script failed.' })));
  await expectQuiet(page, seen);
  expect(seen).toEqual(before);
  await expect(notice(page)).toContainText(words.loadRetrying);
  await page.evaluate(() => { const now = Date.now; Date.now = () => now() + 60_000; });
  await expect(notice(page)).toContainText(words.title);
});

// The words are shared with the framework's error pages, so without that file those cannot render either.
for (const [part, marker] of [['the workbench', 'document-workspace'], ['a file the error page needs too', 'loadRetrying']]) {
  test(`${part} stays missing: one reload, then a button`, async ({ page }) => {
    const seen = await open(page);
    // Imported after start-up. It stays missing for the page while the guard's probe gets an answer, as when only the
    // node serving the probe is up to date.
    await page.route('**/_next/static/**/*.js', async route => {
      if (isProbe(route.request())) return route.continue();
      const response = await route.fetch();
      return (await response.text()).includes(marker) ? route.fulfill(missing) : route.fulfill({ response });
    });
    await page.goto(BASE + '/');
    await expect.poll(() => seen.documents, { timeout: 15_000 }).toBe(2);
    // The second document's final state, then quiet.
    await page.waitForFunction(() => performance.getEntriesByType('navigation')[0]?.type === 'reload');
    await expect(page.getByText(words.title)).toBeVisible();
    await expect(page.getByRole('button', { name: words.reload, exact: true })).toBeVisible();
    await expectQuiet(page, seen);
  });
}

test('text typed before the app starts is not reloaded away', async ({ page }) => {
  const seen = await open(page);
  let back = false;
  await page.route('**/_next/static/**/*.js', route => (back && isProbe(route.request()) ? route.continue() : route.fulfill(missing)));
  await page.goto(BASE + '/');
  await expect(notice(page)).toContainText(words.loadRetrying);
  await page.locator('#term-query').fill('今汐');
  back = true;
  await expect(notice(page)).toContainText(words.loadKeep);
  await expectQuiet(page, seen);
  await expect(page.locator('#term-query')).toHaveValue('今汐');
});

test('a file that fails during a long translation never reloads the page', async ({ page }) => {
  let release;
  const seen = await open(page, { translateHold: { 2: new Promise(resolve => { release = resolve; }) } });
  await page.route('**/_next/static/css/gone.css', route => route.fulfill(isProbe(route.request()) ? { body: '' } : missing));
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 15_000 });
  await openManuscript(page, { review: false });
  await fillEditor(page, '#review-source', longPair(3).source);
  // Nothing in this flow is a typing event, so only the app having started tells the guard there is work to lose.
  await page.getByRole('button', { name: S.translateLong, exact: true }).click();
  await expectEditorContains(page, '#review-target', 'Translated 1.');
  await page.evaluate(() => document.head.append(Object.assign(document.createElement('link'), { rel: 'stylesheet', href: '/_next/static/css/gone.css' })));
  await expect(notice(page)).toContainText(words.loadKeep);
  await expectQuiet(page, seen);
  expect(seen).toEqual({ documents: 1, probes: 0 });
  release();
  await expectEditorContains(page, '#review-target', 'Translated 3.');
  // The button is the reader's choice, and the workbench still asks before leaving.
  let asked = '';
  page.once('dialog', dialog => { asked = dialog.type(); void dialog.dismiss(); });
  await notice(page).getByRole('button', { name: words.reload }).click();
  await expect.poll(() => asked).toBe('beforeunload');
});

// The server renders the boxes, so a slow connection shows them well before the scripts that listen to them.
test('words typed before the scripts arrive stay, and the page can act on them', async ({ page }) => {
  const rec = await installRoutes(page);
  let release;
  const held = new Promise(resolve => { release = resolve; });
  await page.route('**/_next/static/**/*.js', async route => { await held; await route.continue(); });
  await page.goto(BASE + '/?q=link', { waitUntil: 'commit' });
  await page.locator('#term-query').fill('今汐');
  await page.locator('#review-source').fill('早打的原文');
  release();
  // The pool answer draws the page again, which is when a box the app never heard from is written over.
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 15_000 });
  await expect(page.locator('#review-source')).toHaveValue('早打的原文');
  await expect(page.locator('#term-query')).toHaveValue('今汐');
  await page.getByRole('button', { name: '翻译全文', exact: true }).click();
  await expect.poll(() => rec.translations.map(body => body.source)).toEqual(['早打的原文']);
});

test('retrying the editor download keeps text typed into the page and sends nothing on its own', async ({ page }) => {
  const rec = await installRoutes(page);
  await page.route('**/wasm/**', route => route.abort('failed'), { times: 1 });
  await page.goto(BASE + '/');
  const retry = page.getByRole('button', { name: '重新打开', exact: true });
  await expect(retry).toBeVisible();
  await page.locator('#review-source').fill('重试前的原文');
  await page.locator('#term-query').fill('乘霄山');
  await retry.click();
  await expect(page.locator('.pool-strip')).toContainText('/60');
  await expect(page.locator('#review-source')).toHaveValue('重试前的原文');
  await expect(page.locator('#term-query')).toHaveValue('乘霄山');
  expect(rec.translations).toHaveLength(0);
  await page.getByRole('button', { name: '翻译全文', exact: true }).click();
  await expect.poll(() => rec.translations.map(body => body.source)).toEqual(['重试前的原文']);
});
