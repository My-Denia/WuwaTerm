import { test, expect } from '@playwright/test';
import { openMoreLookups } from '../helpers/editor.mjs';

const BASE = process.env.WUWATERM_BROWSER_URL ?? '';

const POOL = {
  status: 'available',
  translation_enabled: true,
  terms: { used: 0, limit: 100, remaining: 100 },
  translations: { used: 0, limit: 100, remaining: 100 },
  characters: { used: 0, limit: 10000, remaining: 10000 },
  reviews: { used: 0, limit: 60, remaining: 60 },
  reset_at: '2099-01-01T00:00:00Z',
};

async function openWithCapabilities(page, { capabilities = ['localized-terms-v1'], localizedReply } = {}) {
  const traffic = { terms: [], localized: [] };
  await page.route('**/api/**', async route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    if (path === '/api/capabilities') {
      return route.fulfill({ json: { capabilities, request_id: 'synthetic-caps' } });
    }
    if (path === '/api/pool') return route.fulfill({ json: POOL });
    if (path === '/api/terms') {
      traffic.terms.push(url.searchParams.get('q'));
      return route.fulfill({
        json: {
          query: url.searchParams.get('q') ?? '',
          matches: [{ zh: '今汐', en: 'Jinhsi', category: 'resonator', reason: 'exact', score: 100 }],
          request_id: 'req-bilingual',
        },
      });
    }
    if (path === '/api/terms/localized') {
      const q = url.searchParams.get('q') ?? '';
      const sourceLang = url.searchParams.get('source_lang') ?? '';
      const match = url.searchParams.get('match');
      traffic.localized.push(match ? { q, sourceLang, match } : { q, sourceLang });
      if (localizedReply) return localizedReply(route, { q, sourceLang, match });
      return route.fulfill({
        json: {
          query: q,
          source_lang: sourceLang,
          matches: [
            { zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator' },
            { zh: '今汐（衍生）', en: 'Jinhsi Derived', ja: '今汐', ko: null, category: 'item' },
          ],
          request_id: 'req-localized-1',
        },
      });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  return traffic;
}

test('without localized-terms-v1 capability, quick lookup keeps bilingual UI unchanged', async ({ page }) => {
  await openWithCapabilities(page, { capabilities: [] });
  await expect(page.getByTestId('term-lookup-mode')).toHaveCount(0);
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');
});

test('localized-terms-v1 enables explicit 4-language lookup with null dash display and non-empty copy chips', async ({ page }) => {
  const traffic = await openWithCapabilities(page);
  await expect(page.getByTestId('term-lookup-mode')).toBeVisible();
  await expect(page.getByTestId('term-mode-bilingual')).toHaveAttribute('aria-pressed', 'true');

  // Switch to 4-lang mode and choose Japanese explicitly (no idle fetch on mode/language switch).
  await page.getByTestId('term-mode-localized').click();
  await expect(page.getByTestId('term-localized-lang')).toBeVisible();
  await page.getByTestId('term-lang-ja').click();
  expect(traffic.terms).toEqual([]);
  expect(traffic.localized).toEqual([]);

  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();

  const cards = page.getByTestId('localized-term-result');
  await expect(cards).toHaveCount(2);
  expect(traffic.terms).toEqual([]);
  expect(traffic.localized).toEqual([{ q: '今汐', sourceLang: 'ja' }]);

  // First card: all four languages present, four copy buttons.
  const first = cards.nth(0);
  await expect(first.locator('[data-lang="zh"] dd')).toHaveText('今汐');
  await expect(first.locator('[data-lang="en"] dd')).toHaveText('Jinhsi');
  await expect(first.locator('[data-lang="ja"] dd')).toHaveText('今汐');
  await expect(first.locator('[data-lang="ko"] dd')).toHaveText('금희');
  await expect(first.getByRole('button', { name: '复制中文', exact: true })).toBeVisible();
  await expect(first.getByRole('button', { name: '复制英文', exact: true })).toBeVisible();
  await expect(first.getByRole('button', { name: '复制日文', exact: true })).toBeVisible();
  await expect(first.getByRole('button', { name: '复制韩文', exact: true })).toBeVisible();

  // Second card: queried ja is present while non-queried ko is null, showing "—" and omitting Copy Korean.
  const second = cards.nth(1);
  await expect(second.locator('[data-lang="ja"] dd')).toHaveText('今汐');
  await expect(second.locator('[data-lang="ko"] dd')).toHaveText('—');
  await expect(second.getByRole('button', { name: '复制中文', exact: true })).toBeVisible();
  await expect(second.getByRole('button', { name: '复制英文', exact: true })).toBeVisible();
  await expect(second.getByRole('button', { name: '复制日文', exact: true })).toBeVisible();
  await expect(second.getByRole('button', { name: '复制韩文', exact: true })).toHaveCount(0);
});

test('copy feedback resets on new query and surfaces a visible notice when clipboard write fails', async ({ page }) => {
  await page.addInitScript(() => {
    window.__clipboardMode = 'ok';
    window.__copiedTexts = [];
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async (text) => {
          if (window.__clipboardMode === 'fail') throw new Error('denied');
          window.__copiedTexts.push(text);
        },
      },
    });
  });

  await openWithCapabilities(page, {
    localizedReply: (route, { q, sourceLang }) => route.fulfill({
      json: {
        query: q,
        source_lang: sourceLang,
        matches: q === '今汐'
          ? [{ zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator' }]
          : [{ zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item' }],
        request_id: `req-${q}`,
      },
    }),
  });

  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-ja').click();
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  const card = page.getByTestId('localized-term-result').first();
  await expect(card.locator('[data-lang="ja"] dd')).toHaveText('今汐');

  // Copy Japanese surface, then immediately submit a new query within the 2s feedback window.
  await card.getByRole('button', { name: '复制日文', exact: true }).click();
  await expect(card.getByRole('button', { name: '已复制', exact: true })).toHaveCount(1);

  await page.locator('#term-query').fill('音骸');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(card.locator('[data-lang="ja"] dd')).toHaveText('音骸');
  // Immediate (non-retrying) assertion: prior "Copied" state must clear the instant the new result renders.
  expect(await card.getByRole('button', { name: '已复制', exact: true }).count()).toBe(0);
  await expect(card.getByRole('button', { name: '复制日文', exact: true })).toBeVisible();

  // Clipboard failure shows a visible manual-copy notice instead of silently doing nothing.
  await page.evaluate(() => { window.__clipboardMode = 'fail'; });
  await card.getByRole('button', { name: '复制日文', exact: true }).click();
  await expect(page.getByTestId('copy-failed-notice')).toContainText('剪贴板');
});

test('503 localized_terms_unavailable degrades cleanly and never falls back to bilingual /api/terms', async ({ page }) => {
  const traffic = await openWithCapabilities(page, {
    localizedReply: route => route.fulfill({
      status: 503,
      json: { status: 'unavailable', reason: 'localized_terms_unavailable', request_id: 'req-503-loc' },
    }),
  });
  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-ko').click();
  await page.locator('#term-query').fill('금희');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();

  await expect(page.locator('.term-lookup .error-panel')).toContainText('四语官方词表');
  await expect(page.locator('.term-lookup .request-id code')).toHaveText('req-503-loc');
  await expect(page.getByTestId('localized-conclusion')).toHaveCount(0);
  await expect(page.getByTestId('localized-review-later')).toHaveCount(0);
  await expect(page.getByTestId('localized-add-my-term')).toHaveCount(0);
  expect(traffic.terms).toEqual([]);
  expect(traffic.localized).toEqual([{ q: '금희', sourceLang: 'ko' }]);
});

test('localized-terms-candidates-v1 sends match=candidates, displays natural tier badges without internal codes, and copies surfaces', async ({ page }) => {
  await page.addInitScript(() => {
    window.__copiedTexts = [];
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async (text) => { window.__copiedTexts.push(text); } },
    });
  });

  const traffic = await openWithCapabilities(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'],
    localizedReply: (route, { q, sourceLang }) => route.fulfill({
      json: {
        query: q,
        source_lang: sourceLang,
        matches: [
          { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'item', match_kind: 'exact' },
          { zh: '声骸共鸣', en: 'Echo Resonance', ja: '音骸共鳴', ko: null, category: 'mechanic', match_kind: 'prefix' },
          { zh: '共鸣音骸', en: 'Resonating Echo', ja: '共鳴音骸', ko: '공명 에코', category: 'item', match_kind: 'contains' },
        ],
        request_id: 'req-cand-tiers',
      },
    }),
  });

  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-ja').click();
  await page.locator('#term-query').fill('音骸');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();

  expect(traffic.localized).toEqual([{ q: '音骸', sourceLang: 'ja', match: 'candidates' }]);
  await expect(page.getByTestId('localized-conclusion')).toContainText('1 条精确官方词条');
  await expect(page.getByTestId('localized-conclusion')).toContainText('2 条相近候选');

  const badges = page.getByTestId('localized-match-kind');
  await expect(badges).toHaveCount(3);
  await expect(badges.nth(0)).toHaveText('精确');
  await expect(badges.nth(1)).toHaveText('前缀');
  await expect(badges.nth(2)).toHaveText('包含');

  // Visible text must never leak internal wire codes.
  const resultsText = await page.getByTestId('localized-terms-results').innerText();
  expect(resultsText).not.toMatch(/match_kind|prefix|contains/i);

  // Copy works on candidate cards.
  await page.getByTestId('localized-term-result').nth(1).getByRole('button', { name: '复制日文', exact: true }).click();
  await expect.poll(() => page.evaluate(() => window.__copiedTexts)).toEqual(['音骸共鳴']);
});

test('non-exact candidates and 0-match misses show conclusion first and support active session-only pending review list', async ({ page }) => {
  await page.addInitScript(() => {
    window.__copiedTexts = [];
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async (text) => { window.__copiedTexts.push(text); } },
    });
  });

  let replyExactOnRetry = false;
  const traffic = await openWithCapabilities(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'],
    localizedReply: (route, { q, sourceLang }) => {
      if (q === '共鳴' && !replyExactOnRetry) {
        return route.fulfill({
          json: {
            query: q,
            source_lang: sourceLang,
            matches: [
              { zh: '共鸣解放', en: 'Resonance Liberation', ja: '共鳴解放', ko: '공명 해방', category: 'skill', match_kind: 'prefix' },
              { zh: '声骸共鸣', en: 'Echo Resonance', ja: '音骸共鳴', ko: '에코 공명', category: 'core_term', match_kind: 'contains' },
            ],
            request_id: 'req-cand-only',
          },
        });
      }
      if (q === '共鳴' && replyExactOnRetry) {
        return route.fulfill({
          json: {
            query: q,
            source_lang: sourceLang,
            matches: [
              { zh: '共鸣', en: 'Resonance', ja: '共鳴', ko: '공명', category: 'core_term', match_kind: 'exact' },
            ],
            request_id: 'req-cand-retry-hit',
          },
        });
      }
      return route.fulfill({
        json: {
          query: q,
          source_lang: sourceLang,
          matches: [],
          request_id: 'req-cand-empty',
        },
      });
    },
  });

  // Seed a fresh bilingual result first so we can verify retrying from pending review clears stale bilingual results.
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.locator('.terms-results .term-result').first()).toContainText('Jinhsi');

  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-ja').click();
  await page.locator('#term-query').fill('共鳴');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();

  // Candidates-only outcome: conclusion first, no automatic collection.
  await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'candidates_only');
  await expect(page.getByTestId('localized-conclusion')).toContainText('未精确命中');
  await expect(page.getByTestId('localized-review-queue')).toHaveCount(0);

  // User explicitly clicks "稍后查看": added once (deduped), session-only notice shown, no localStorage write.
  await page.getByTestId('localized-review-later').click();
  await expect(page.getByTestId('localized-review-later')).toBeDisabled();
  await expect(page.getByTestId('localized-review-later')).toHaveText('已加入稍后查看');
  await expect(page.getByTestId('localized-review-queue')).toBeVisible();
  await expect(page.getByTestId('localized-review-session-note')).toContainText('刷新后清空');
  await expect(page.getByTestId('localized-review-item')).toHaveCount(1);
  expect(await page.evaluate(() => window.localStorage.length)).toBe(0);

  // Copy, re-query, and verify switching back to bilingual mode does not show stale "今汐" results under "共鳴".
  const reviewItem = page.getByTestId('localized-review-item').first();
  await reviewItem.getByTestId('localized-review-copy').click();
  await expect.poll(() => page.evaluate(() => window.__copiedTexts)).toEqual(['共鳴']);

  replyExactOnRetry = true;
  await reviewItem.getByTestId('localized-review-retry').click();
  await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'exact');
  expect(traffic.localized.length).toBe(2);

  await page.getByTestId('term-mode-bilingual').click();
  await expect(page.locator('#term-query')).toHaveValue('共鳴');
  await expect(page.locator('.terms-results .term-result')).toHaveCount(0);
  // Idle again: no results block and no empty or loading line.
  await expect(page.locator('.term-lookup').locator('.terms-results, .lookup-empty')).toHaveCount(0);

  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('localized-review-item').first().getByTestId('localized-review-remove').click();
  await expect(page.getByTestId('localized-review-queue')).toHaveCount(0);
});

test('zh/en misses prefill My terms with right direction and refuse silent truncation above 120 chars; ja/ko stay isolated', async ({ page }) => {
  await openWithCapabilities(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'],
    localizedReply: (route, { q, sourceLang }) => route.fulfill({
      json: {
        query: q,
        source_lang: sourceLang,
        matches: [],
        request_id: `req-miss-${sourceLang}`,
      },
    }),
  });

  await page.getByTestId('term-mode-localized').click();

  // 1. Japanese miss & pending item must NEVER offer "添加个人术语".
  await page.getByTestId('term-lang-ja').click();
  await page.locator('#term-query').fill('未収録の日本語用語');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'empty');
  await expect(page.getByTestId('localized-add-my-term')).toHaveCount(0);
  await page.getByTestId('localized-review-later').click();
  await expect(page.getByTestId('localized-review-item').first().getByTestId('localized-review-add-term')).toHaveCount(0);

  // 2. Korean miss & pending item must NEVER offer "添加个人术语".
  await page.getByTestId('term-lang-ko').click();
  await page.locator('#term-query').fill('미등록한국어용어');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.getByTestId('localized-add-my-term')).toHaveCount(0);
  await page.getByTestId('localized-review-later').click();
  await expect(page.locator('[data-testid="localized-review-item"][data-lang="ko"]').getByTestId('localized-review-add-term')).toHaveCount(0);

  // 3. Chinese miss offers "添加个人术语" -> opens My terms, prefills source & direction 'en', waits for user target.
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill('黑海岸新词');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.getByTestId('localized-add-my-term')).toBeVisible();
  await page.getByTestId('localized-add-my-term').click();
  await expect(page.locator('#my-terms-source')).toHaveValue('黑海岸新词');
  await expect(page.locator('#my-terms-target')).toHaveValue('');
  await expect(page.locator('#my-terms-direction')).toHaveValue('en');
  await expect(page.getByTestId('my-terms-counts')).toContainText('0 条');

  // User fills target and saves.
  await page.locator('#my-terms-target').fill('Black Shores New Term');
  await page.locator('.my-terms-form').getByRole('button', { name: '添加条目', exact: true }).click();
  await expect(page.getByTestId('my-terms-counts')).toContainText('1 条');

  // 4. English miss maps to direction 'zh', and unsaved target/note are protected when another prefill is requested.
  await page.getByTestId('term-lang-en').click();
  await page.locator('#term-query').fill('Custom Lore Term');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await page.getByTestId('localized-add-my-term').click();
  await expect(page.locator('#my-terms-source')).toHaveValue('Custom Lore Term');
  await expect(page.locator('#my-terms-direction')).toHaveValue('zh');
  await page.locator('#my-terms-target').fill('自定设定词');
  await page.locator('#my-terms-note').fill('保留中的备注');

  // 5. >120-character zh query asks before overwriting unsaved draft; keeping preserves draft, replacing prefills in full without truncation.
  const longQuery = '长'.repeat(130);
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill(longQuery);
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await page.getByTestId('localized-add-my-term').click();
  await expect(page.getByTestId('my-terms-seed-confirm')).toBeVisible();
  await expect(page.locator('.my-terms .my-terms-feedback')).toHaveCount(0);
  await expect(page.locator('#my-terms-source')).toHaveValue('Custom Lore Term');
  await expect(page.locator('#my-terms-target')).toHaveValue('自定设定词');
  await expect(page.locator('#my-terms-note')).toHaveValue('保留中的备注');

  // Keeping current draft dismisses confirmation and preserves every field.
  await page.getByTestId('my-terms-seed-keep').click();
  await expect(page.getByTestId('my-terms-seed-confirm')).toHaveCount(0);
  await expect(page.locator('#my-terms-source')).toHaveValue('Custom Lore Term');
  await expect(page.locator('#my-terms-target')).toHaveValue('自定设定词');
  await expect(page.locator('#my-terms-note')).toHaveValue('保留中的备注');

  // Requesting again and confirming replacement applies the full 130-char query and surfaces the >120-char alert.
  await page.getByTestId('localized-add-my-term').click();
  await expect(page.getByTestId('my-terms-seed-confirm')).toBeVisible();
  await page.getByTestId('my-terms-seed-replace').click();
  await expect(page.getByTestId('my-terms-seed-confirm')).toHaveCount(0);
  await expect(page.locator('#my-terms-source')).toHaveValue(longQuery);
  await expect(page.locator('.my-terms .my-terms-error')).toContainText('130');
  await expect(page.locator('.my-terms .my-terms-error')).toContainText('120');

  await page.locator('#my-terms-target').fill('Long Term');
  await page.locator('.my-terms-form').getByRole('button', { name: '添加条目', exact: true }).click();
  await expect(page.locator('.my-terms .my-terms-error')).toContainText('120');
  await expect(page.getByTestId('my-terms-counts')).toContainText('1 条');

  // After manual shortening, save succeeds.
  await page.locator('#my-terms-source').fill('精简后的长词');
  await page.locator('.my-terms-form').getByRole('button', { name: '添加条目', exact: true }).click();
  await expect(page.getByTestId('my-terms-counts')).toContainText('2 条');

  // 6. Active editing of an existing entry is also protected against silent overwrite.
  await page.locator('.my-terms-list li').first().getByRole('button', { name: /编辑/ }).click();
  await expect(page.locator('#my-terms-form-title')).toContainText('编辑条目');
  await page.locator('#my-terms-note').fill('正在修订的备注');
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill('待保护编辑词');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await page.getByTestId('localized-add-my-term').click();
  await expect(page.getByTestId('my-terms-seed-confirm')).toContainText('正在编辑条目');
  await page.getByTestId('my-terms-seed-keep').click();
  await expect(page.locator('#my-terms-form-title')).toContainText('编辑条目');
  await expect(page.locator('#my-terms-note')).toHaveValue('正在修订的备注');
});

test('stale out-of-order miss response never overwrites a newer exact result', async ({ page }) => {
  // Wrap fetch for the slow first request so we can deliver a real late 200 miss Response after request #2 settles
  // and wait for an explicit completion signal (no arbitrary timeout sleeps, no swallowed route errors).
  await page.addInitScript(() => {
    const origFetch = window.fetch.bind(window);
    let resolveStart;
    let releaseSlow;
    let resolveJsonRead;
    window.__slowStarted = new Promise(resolve => { resolveStart = resolve; });
    window.__slowJsonConsumed = new Promise(resolve => { resolveJsonRead = resolve; });
    window.__slowReleased = false;
    window.__releaseSlowResponse = () => {
      window.__slowReleased = true;
      releaseSlow();
    };
    window.fetch = (input, init) => {
      const rawUrl = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      const parsed = new URL(rawUrl, window.location.origin);
      if (parsed.pathname === '/api/terms/localized' && parsed.searchParams.get('q') === '慢请求词') {
        resolveStart();
        return new Promise((resolve) => {
          releaseSlow = () => {
            const body = { query: '慢请求词', source_lang: 'zh', matches: [], request_id: 'req-slow-miss' };
            const response = new Response(JSON.stringify(body), {
              status: 200,
              headers: { 'content-type': 'application/json' },
            });
            const origJson = response.json.bind(response);
            response.json = async () => {
              const parsedBody = await origJson();
              resolveJsonRead(true);
              return parsedBody;
            };
            resolve(response);
          };
        });
      }
      return origFetch(input, init);
    };
  });

  await openWithCapabilities(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'],
    localizedReply: (route, { q, sourceLang }) => route.fulfill({
      json: {
        query: q,
        source_lang: sourceLang,
        matches: [{ zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator', match_kind: 'exact' }],
        request_id: 'req-fast-exact',
      },
    }),
  });

  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill('慢请求词');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await page.evaluate(() => window.__slowStarted);
  await expect(page.locator('.term-lookup [role="status"]')).toContainText('正在查询');

  // Supersede the slow in-flight request with a fast exact query.
  await page.getByTestId('term-lang-en').click();
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'exact');
  await expect(page.getByTestId('localized-term-result').first().locator('[data-lang="zh"] dd')).toHaveText('今汐');

  // Release the late 200 miss response and wait for its .json() + post-settlement paint frame.
  const consumed = await page.evaluate(async () => {
    window.__releaseSlowResponse();
    const ok = await window.__slowJsonConsumed;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    return ok;
  });
  expect(consumed).toBe(true);
  await expect(page.getByTestId('localized-conclusion')).toHaveAttribute('data-outcome', 'exact');
  await expect(page.getByTestId('localized-term-result').first().locator('[data-lang="zh"] dd')).toHaveText('今汐');
  await expect(page.getByTestId('localized-review-later')).toHaveCount(0);
});

test('non-exact prefix/contains candidates never pollute the official-term collision index in My terms', async ({ page }) => {
  await openWithCapabilities(page, {
    capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'],
    localizedReply: (route, { q, sourceLang }) => route.fulfill({
      json: {
        query: q,
        source_lang: sourceLang,
        matches: [
          { zh: '今汐', en: 'Jinhsi', ja: '今汐', ko: '금희', category: 'resonator', match_kind: 'exact' },
          { zh: '今汐·岁主共鸣者', en: 'Jinhsi Sentinel Resonator', ja: '今汐・歳主共鳴者', ko: null, category: 'character', match_kind: 'prefix' },
          { zh: '共鸣音骸', en: 'Resonating Echo', ja: '共鳴音骸', ko: '공명 에코', category: 'item', match_kind: 'contains' },
        ],
        request_id: 'req-collision-isolation',
      },
    }),
  });

  await page.getByTestId('term-mode-localized').click();
  await page.getByTestId('term-lang-zh').click();
  await page.locator('#term-query').fill('今汐');
  await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
  await expect(page.getByTestId('localized-term-result')).toHaveCount(3);

  // Open My terms and check official-term collision badge.
  await openMoreLookups(page);
  await page.locator('.my-terms .lookup-heading button').click();
  await page.locator('#my-terms-direction').selectOption('en');

  // Exact match enters the official collision index.
  await page.locator('#my-terms-source').fill('今汐');
  await expect(page.locator('.my-terms [data-official-collision="true"]')).toBeVisible();

  // Prefix and contains candidates must NOT trigger an official collision.
  await page.locator('#my-terms-source').fill('今汐·岁主共鸣者');
  await expect(page.locator('.my-terms [data-official-collision="true"]')).toHaveCount(0);

  await page.locator('#my-terms-source').fill('共鸣音骸');
  await expect(page.locator('.my-terms [data-official-collision="true"]')).toHaveCount(0);
});

for (const viewport of [{ width: 1440, height: 900, label: '1440px' }, { width: 390, height: 844, label: '390px' }]) {
  test(`localized 4-lang cards, conclusion banner, and review queue have no horizontal overflow at ${viewport.label}`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await openWithCapabilities(page, {
      capabilities: ['localized-terms-v1', 'localized-terms-candidates-v1'],
      localizedReply: (route, { q, sourceLang }) => route.fulfill({
        json: {
          query: q,
          source_lang: sourceLang,
          matches: [{
            zh: '超长官方术语名称示例（共鸣解放形态）',
            en: 'SupercalifragilisticOfficialResonatorLiberationTermName',
            ja: 'とても長い公式日本語ゲーム用語テスト文字列',
            ko: '매우긴공식한국어게임용어테스트문자열입니다',
            category: 'resonator',
            match_kind: 'prefix',
          }],
          request_id: 'req-layout',
        },
      }),
    });
    await page.getByTestId('term-mode-localized').click();
    await page.getByTestId('term-lang-ja').click();
    await page.locator('#term-query').fill('とても長い未一致クエリテスト文字列');
    await page.locator('.term-lookup').getByRole('button', { name: '查术语', exact: true }).click();
    await expect(page.getByTestId('localized-term-result')).toHaveCount(1);
    await page.getByTestId('localized-review-later').click();
    await expect(page.getByTestId('localized-review-queue')).toBeVisible();

    const geometry = await page.evaluate(() => {
      const box = document.querySelector('.term-lookup').getBoundingClientRect();
      const root = document.documentElement;
      return { scrollWidth: root.scrollWidth, clientWidth: root.clientWidth, left: box.left, right: box.right };
    });
    expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth);
    expect(geometry.left).toBeGreaterThanOrEqual(0);
    expect(geometry.right).toBeLessThanOrEqual(geometry.clientWidth);
  });
}
