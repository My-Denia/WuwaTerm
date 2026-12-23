// Files of a new version can answer 404 for under a minute on some edge nodes. These run against the built artifact:
// the guard and the hashed file names exist only there.
import { test, expect } from '@playwright/test';
import { msg } from '../../lib/messages.ts';
import { BASE, installRoutes } from '../helpers/semantic-routes.mjs';

test.skip(process.env.WUWATERM_BROWSER_BUILT !== '1', 'needs the built artifact');

const words = msg('zh').errorPage;
const notice = page => page.locator('#wuwaterm-load-notice');

async function countDocuments(page) {
  const seen = { documents: 0 };
  page.on('request', request => { if (request.isNavigationRequest() && request.frame() === page.mainFrame()) seen.documents++; });
  await installRoutes(page, {});
  return seen;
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
  const seen = await countDocuments(page);
  // The first document finds none of them; the guard's own requests and the next document do.
  await page.route('**/_next/static/**', route => {
    const missing = seen.documents === 1 && route.request().resourceType() !== 'fetch' && entries.includes(new URL(route.request().url()).pathname);
    return missing ? route.fulfill({ status: 404, body: '' }) : route.continue();
  });
  await page.goto(BASE + '/');
  await expect(notice(page)).toContainText(words.loadRetrying);
  await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 15_000 });
  await expect(notice(page)).toHaveCount(0);
  expect(seen.documents).toBe(2);
});

test('a part of the app that stays missing reloads once, then says so with a button', async ({ page }) => {
  const seen = await countDocuments(page);
  let refused = 0;
  // The chunk that holds the workspace is imported after start-up. It stays missing for the page while the guard's probe
  // gets an answer, as when only the node serving the probe is up to date.
  await page.route('**/_next/static/**/*.js', async route => {
    if (route.request().resourceType() === 'fetch') return route.continue();
    const response = await route.fetch();
    if (!(await response.text()).includes('document-workspace')) return route.fulfill({ response });
    refused++;
    return route.fulfill({ status: 404, body: '' });
  });
  await page.goto(BASE + '/');
  await expect.poll(() => seen.documents, { timeout: 15_000 }).toBe(2);
  // Longer than the guard's probe interval: a loop would show here, and what is on screen afterwards is the second page.
  await page.waitForTimeout(5_000);
  expect(seen.documents).toBe(2);
  await expect(page.getByRole('heading', { name: words.title })).toBeVisible();
  await expect(page.getByRole('button', { name: words.reload, exact: true })).toBeVisible();
  expect(refused).toBeGreaterThan(0);
});

test('nothing reloads once the reader has typed', async ({ page }) => {
  const seen = await countDocuments(page);
  let back = false;
  await page.route('**/_next/static/**/*.css', route => (back ? route.continue() : route.fulfill({ status: 404, body: '' })));
  await page.goto(BASE + '/');
  await expect(notice(page)).toContainText(words.loadRetrying);
  await page.locator('#term-query').fill('今汐');
  back = true;
  await expect(notice(page)).toContainText(words.loadKeep, { timeout: 10_000 });
  await page.waitForTimeout(5_000);
  expect(seen.documents).toBe(1);
  await expect(page.locator('#term-query')).toHaveValue('今汐');
});
