import { test, expect } from '@playwright/test';
import { msg } from '../../lib/messages.ts';
import { expectEditorValue, fillEditor, openMoreLookups, setEditorSelection } from '../helpers/editor.mjs';
import { BASE, fillPair, openManuscript, poolBody, switchTo } from '../helpers/semantic-routes.mjs';
import { dictionary, echo, FRESH_MATCHER_REVISION, hash } from '../fixtures/manuscript.mjs';

const M = msg('zh');
const REV = 'a'.repeat(64);
const KB_REV = 'b'.repeat(64);

const storageState = page => page.evaluate(async () => ({
  local: localStorage.length,
  session: sessionStorage.length,
  idb: typeof indexedDB?.databases === 'function' ? (await indexedDB.databases()).length : 0,
}));

function sseBody(events) {
  return events.map(([name, data]) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`).join('');
}

test('streaming translation shows progressive preview, preserves manual target edits, and does not fallback after partial stream error', async ({ page }) => {
  let syncCalls = 0;
  let streamCall = 0;

  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/pool') return route.fulfill({ json: poolBody() });
    if (path === '/api/capabilities') {
      return route.fulfill({
        json: {
          capabilities: ['translation-stream-v1', 'knowledge-inspect-v1', 'translation-context-v1'],
          request_id: 'caps-stream',
        },
      });
    }
    if (path === '/api/translations') {
      syncCalls += 1;
      return route.fulfill({
        json: { kind: 'llm', text: 'SYNC_FALLBACK', direction: 'en', dictionary_miss: false, request_id: 'sync-1' },
      });
    }
    if (path === '/api/translations/stream') {
      streamCall += 1;
      if (streamCall === 1) {
        // Delay slightly so the user can edit the target while streaming is in flight.
        await new Promise(resolve => setTimeout(resolve, 350));
        return route.fulfill({
          status: 200,
          headers: { 'content-type': 'text/event-stream; charset=utf-8', 'cache-control': 'no-store' },
          body: sseBody([
            ['start', { request_id: 'req-s1', protocol_version: 1, direction: 'en', total_segments: 2, segments: [{ index: 0, start: 0, end: 5 }, { index: 1, start: 5, end: 10 }] }],
            ['segment', { index: 0, start: 0, end: 5, text: 'Jinhsi arrives.\n\n', kind: 'llm', dictionary_miss: false, preview: true }],
            ['segment', { index: 1, start: 5, end: 10, text: 'Echo awakens.', kind: 'llm', dictionary_miss: false, preview: true }],
            ['complete', { kind: 'llm', text: 'Jinhsi arrives.\n\nEcho awakens.', direction: 'en', dictionary_miss: false, request_id: 'req-s1' }],
          ]),
        });
      }
      // Second call fails after first segment: must keep incomplete preview and NOT call /api/translations!
      return route.fulfill({
        status: 200,
        headers: { 'content-type': 'text/event-stream; charset=utf-8', 'cache-control': 'no-store' },
        body: sseBody([
          ['start', { request_id: 'req-s2', protocol_version: 1, direction: 'en', total_segments: 2, segments: [{ index: 0, start: 0, end: 5 }, { index: 1, start: 5, end: 10 }] }],
          ['segment', { index: 0, start: 0, end: 5, text: 'Partial segment one.', kind: 'llm', dictionary_miss: false, preview: true }],
          ['error', { request_id: 'req-s2', code: 'llm_unavailable', message: 'stream cut', completed_segments: 1, retryable: true }],
        ]),
      });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });

  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });

  // 1. Trigger streaming translation and immediately edit target manually -> manual edit MUST survive!
  await page.locator('#review-source').fill('今汐来了。\n\n声骸觉醒。');
  await page.locator('.manuscript-editor-pane form button[type="submit"]').click();
  await page.locator('#review-target').fill('Manual draft kept.');

  const readyBanner = page.getByTestId('stream-ready-banner');
  await expect(readyBanner).toBeVisible({ timeout: 10_000 });
  await expect(readyBanner).toContainText(M.streaming.readyTitle);
  await expect(page.locator('#review-target')).toHaveValue('Manual draft kept.');
  expect(syncCalls).toBe(0);

  // View preview inside banner, then Adopt and verify undo restores manual draft.
  await page.getByTestId('stream-ready-view').click();
  await expect(page.getByTestId('stream-ready-preview')).toContainText('Echo awakens.');
  await page.getByTestId('stream-ready-adopt').click();
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi arrives.\n\nEcho awakens.');
  await expect(readyBanner).toHaveCount(0);

  // 2. Partial failure after segment 1 retains incomplete preview and sends 0 sync fallback calls.
  await page.locator('#review-source').fill('今汐出发。\n\n夜归集结。');
  await page.locator('.manuscript-editor-pane form button[type="submit"]').click();
  const incompleteBanner = page.getByTestId('stream-incomplete-banner');
  await expect(incompleteBanner).toBeVisible({ timeout: 10_000 });
  await expect(incompleteBanner).toContainText(M.streaming.incompleteTitle);
  await expect(page.getByTestId('stream-incomplete-preview')).toContainText('Partial segment one.');
  expect(syncCalls).toBe(0);
  expect(await storageState(page)).toEqual({ local: 0, session: 0, idb: 0 });
});

for (const [label, viewport] of [
  ['desktop', { width: 1440, height: 900 }],
  ['mobile', { width: 390, height: 844 }],
]) {
  test(`clickable CM6 highlight & four-state ContextPopover with direction flip and dismiss (${label})`, async ({ page }) => {
    await page.setViewportSize(viewport);
    const inspectRequests = [];

    await page.route('**/api/**', async route => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/api/pool') return route.fulfill({ json: poolBody() });
      if (path === '/api/capabilities') {
        return route.fulfill({
          json: {
            capabilities: ['knowledge-inspect-v1', 'knowledge-retrieval-v1', 'translation-context-v1'],
            request_id: 'caps-inspect',
          },
        });
      }
      if (path === '/api/reviews') {
        const body = route.request().postDataJSON();
        return route.fulfill({
          json: {
            request_id: 'rev-hl-1',
            source_revision: hash(body.source),
            target_revision: hash(body.target),
            rule_version: 'review-v2',
            matcher_revision: FRESH_MATCHER_REVISION,
            dictionary,
            coverage: { evaluated: 1, not_evaluated: 0, rules: ['review.term_pair'] },
            findings: [{
              id: '0:2:声骸',
              rule_id: 'review.term_pair',
              verdict: 'confirmed_conflict',
              source_span: { start: 0, end: 2, text: '声骸' },
              target_span: { start: 0, end: 11, text: 'sound shell' },
              candidates: [{ ...echo, sources: [] }],
              candidates_truncated: false,
            }],
            truncated: false,
          },
        });
      }
      if (path === '/api/knowledge/inspect') {
        const body = route.request().postDataJSON();
        inspectRequests.push(body);
        if (body.surface === '声骸' || body.surface === 'Echo') {
          return route.fulfill({
            json: {
              request_id: 'ins-echo',
              surface: body.surface,
              provenance: 'official_confirmed',
              provenance_reason: 'Exact match in official terms dictionary.',
              knowledge_status: 'corpus_free',
              knowledge_revision: KB_REV,
              official: {
                zh: '声骸',
                en: 'Echo',
                ja: '音骸',
                ko: '에코',
                category: 'echo',
                dictionary: { revision: REV, schema_version: '3.7.0', source_commit: 'abc', source_game_version: '3.7.0' },
              },
              dossiers: [],
              senses: [],
              phrases: [],
              relations: [],
              examples: [],
              examples_available: false,
              truncated: true,
              truncated_reason: 'byte_limit',
            },
          });
        }
        return route.fulfill({
          json: {
            request_id: 'ins-cand',
            surface: body.surface,
            provenance: 'retrieval_candidate',
            provenance_reason: 'Matched in companion knowledge base without an exact official term entry.',
            knowledge_status: 'available',
            knowledge_revision: KB_REV,
            official: null,
            dossiers: [{
              card_id: 'card:night',
              entity_id: 'faction:midnight_rangers',
              entity_type: 'faction',
              field_role: 'faction',
              zh: '夜归',
              zh_hant: '夜歸',
              en: 'Midnight Rangers',
              pronoun: '',
              summary: 'Border defense corps of Jinzhou.',
              relations: [],
            }],
            senses: [],
            phrases: [],
            relations: [],
            examples: [{
              text_key: 'Ex_1',
              zh: '夜归守卫着边境。',
              en: 'The Midnight Rangers guard the border.',
              match_kind: 'linked',
              dialogue: null,
            }],
            examples_available: true,
            truncated: false,
            truncated_reason: null,
          },
        });
      }
      throw new Error(`Unexpected API request: ${path}`);
    });

    await page.goto(BASE + '/');
    await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });

    if (label === 'mobile') {
      await openMoreLookups(page);
      await expect(page.getByTestId('knowledge-lookup')).toBeVisible();
      for (const [language, name] of [['中文', '翻译全文'], ['English', 'Translate all']]) {
        await switchTo(page, language);
        await page.evaluate(() => window.scrollTo(0, 0));
        await expect(page.getByRole('button', { name, exact: true })).toBeInViewport({ ratio: 1 });
      }
      await switchTo(page, '中文');
    }

    // Quick mode zero-LLM single term detection chip -> open ContextPopover for retrieval candidate -> adopt as user_confirmed!
    await page.locator('#review-source').fill('夜归');
    await expect(page.getByTestId('quick-term-inspect-bar')).toBeVisible();
    await page.getByTestId('quick-term-inspect-open').click();

    const popover = page.getByTestId('context-popover');
    await expect(popover).toBeVisible();
    await expect(page.getByTestId('context-provenance-badge')).toHaveAttribute('data-provenance', 'retrieval_candidate');
    await expect(page.getByTestId('context-examples-section')).toContainText('Midnight Rangers');

    // Adopt retrieval candidate -> recorded strictly as user_confirmed (never official_confirmed)!
    await expect(page.getByTestId('context-dossiers-section')).toContainText('势力');
    await page.getByTestId('context-adopt-candidate').click();
    await expect(page.getByTestId('context-adopt-candidate')).toBeDisabled();
    await expect(page.getByTestId('context-provenance-badge')).toHaveAttribute('data-provenance', 'user_confirmed');
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    await expect(page.getByTestId('context-popover-close')).toBeVisible();
    await page.getByTestId('context-popover-close').click();
    await expect(popover).toHaveCount(0);

    // Switch to manuscript mode, run term check, click CM6 highlight directly!
    await openManuscript(page);
    await fillPair(page, '声骸。', 'sound shell.');
    await page.getByRole('button', { name: M.review.checkIdle, exact: true }).click();
    const hl = page.locator('#review-source .cm-wt-hl-term-conflict').first();
    await expect(hl).toBeVisible();
    await expect(page.locator('#inspector-panel-review')).toHaveJSProperty('scrollTop', 0);
    await hl.click();

    await expect(popover).toBeVisible();
    await expect(page.getByTestId('context-provenance-badge')).toHaveAttribute('data-provenance', 'official_confirmed');
    await expect(page.getByTestId('context-examples-unavailable')).toBeVisible();
    await expect(page.getByTestId('context-truncated')).toBeVisible();
    await expect(page.getByTestId('context-official-section')).toContainText('音骸');
    // Preview-before-apply replaces selected target occurrence cleanly and stays undoable.
    await page.getByTestId('context-apply-toggle').click();
    await page.getByTestId('context-apply-preview').locator('input[type="text"]').first().fill('sound shell');
    await expect(page.getByTestId('context-apply-confirm')).toBeEnabled();
    await expect(popover).toBeInViewport({ ratio: 1 });
    await page.getByTestId('context-apply-confirm').click();
    await expectEditorValue(page, '#review-target', 'Echo.');
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    await page.getByTestId('context-popover-close').click();
    await expect(popover).toHaveCount(0);

    // Inspect selection from target box in zh->en mode -> verify direction flipped to 'zh'!
    await fillEditor(page, '#review-target', 'Echo appears.');
    await setEditorSelection(page, '#review-target', 0, 4);
    await page.getByTestId('inspect-selection').click();
    await expect(popover).toBeVisible();
    await expect(page.getByTestId('context-inspect-direction')).toHaveAttribute('data-direction', 'zh');
    expect(inspectRequests.at(-1)).toMatchObject({ surface: 'Echo', direction: 'zh' });
    await page.keyboard.press('Escape');
    await expect(popover).toHaveCount(0);
    expect(await storageState(page)).toEqual({ local: 0, session: 0, idb: 0 });
  });
}
