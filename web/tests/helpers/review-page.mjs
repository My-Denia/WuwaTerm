import { expect } from '@playwright/test';
import { fixture, freshApiReport } from '../fixtures/manuscript.mjs';
import { BASE, DOCUMENT, poolBody } from './semantic-routes.mjs';
import { fulfillDocument, plan } from './document-fake.mjs';

export function reviewPool(reviews) {
  return {
    ...poolBody({ reviews }),
    translations: { used: 0, limit: 30, remaining: 30 },
    characters: { used: 0, limit: 12000, remaining: 12000 },
  };
}

// Only the routes used by the scenario are allowed, including during reload.
export async function openReviewPage(page, { translate, pool, allowReview = true } = {}) {
  const reviews = [];
  const translations = [];
  const gate = { next: null };
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/capabilities') {
      return route.fulfill({ json: { capabilities: translate ? [DOCUMENT] : [], request_id: 'synthetic' } });
    }
    if (path === '/api/pool') return route.fulfill({ json: pool ? pool() : {
      ...poolBody(), characters: { used: 0, limit: 10000, remaining: 10000 },
    } });
    if (translate && path === '/api/documents/translations') {
      const body = route.request().postDataJSON();
      translations.push(body);
      return fulfillDocument(route, body, translate(plan(body).text), { kind: 'exact', requestId: 'synthetic-translation' });
    }
    if (allowReview && path === '/api/reviews') {
      const body = route.request().postDataJSON();
      reviews.push(body);
      const pending = gate.next;
      gate.next = null;
      if (pending) await pending;
      return route.fulfill({ json: freshApiReport(fixture(body.source, body.target, body.direction).report) });
    }
    throw new Error('Unexpected API request: ' + path);
  });
  await page.goto(BASE + '/');
  if (!pool) await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  return { reviews, translations, gate };
}
