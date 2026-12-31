import { test, expect } from '@playwright/test';
import { msg } from '../../lib/messages.ts';
import { confirmOrder, expectEditorValue, fillEditor, openMoreLookups, setEditorSelection } from '../helpers/editor.mjs';
import { BASE, fillPair, openManuscript, poolBody, switchTo } from '../helpers/semantic-routes.mjs';
import { dictionary, echo, FRESH_MATCHER_REVISION, hash } from '../fixtures/manuscript.mjs';
import { fulfillDocument } from '../helpers/document-fake.mjs';

const M = msg('zh');
const REV = 'a'.repeat(64);
const KB_REV = 'b'.repeat(64);

const storageState = page => page.evaluate(async () => ({
  local: localStorage.length,
  session: sessionStorage.length,
  idb: typeof indexedDB?.databases === 'function' ? (await indexedDB.databases()).length : 0,
}));

test('a translation edited while in flight is offered, never written over the edit', async ({ page }) => {
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/pool') return route.fulfill({ json: poolBody() });
    if (path === '/api/capabilities') {
      return route.fulfill({
        json: { capabilities: ['document-translation-v1', 'knowledge-inspect-v1', 'translation-context-v1'], request_id: 'caps-stream' },
      });
    }
    if (path === '/api/documents/translations') {
      // Delay slightly so the user can edit the target while the request is in flight.
      await new Promise(resolve => setTimeout(resolve, 350));
      return fulfillDocument(route, route.request().postDataJSON(), 'Jinhsi arrives.\n\nEcho awakens.', { requestId: 'req-s1' });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });

  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  await page.setViewportSize({ width: 320, height: 568 });
  const source = page.locator('#review-source');
  const submit = page.locator('.manuscript-editor-pane form button[type="submit"]');
  const top = await source.evaluate(el => el.getBoundingClientRect().top + scrollY);
  await source.fill('今汐来了。\n\n声骸觉醒。');
  await expect(submit).toBeInViewport({ ratio: 1 });
  expect(await source.evaluate(el => el.getBoundingClientRect().top + scrollY)).toBeCloseTo(top, 0);
  await submit.click();
  await expect(page.locator('#review-target')).toBeInViewport();
  await page.locator('#review-target').fill('Manual draft kept.');

  const readyBanner = page.getByTestId('stream-ready-banner');
  await expect(readyBanner).toBeVisible({ timeout: 10_000 });
  await expect(readyBanner).toContainText(M.streaming.readyTitle);
  await expect(page.getByRole('status').filter({ hasText: M.streaming.readyTitle })).toHaveText(M.streaming.readyTitle);
  await expect(page.locator('#review-target')).toHaveValue('Manual draft kept.');

  // View preview inside banner, then Adopt.
  await page.getByTestId('stream-ready-view').click();
  await expect(page.getByTestId('stream-ready-preview')).toContainText('Echo awakens.');
  await expect(page.getByRole('status').filter({ hasText: 'Echo awakens.' })).toHaveCount(0);
  await page.getByTestId('stream-ready-adopt').click();
  await expect(page.locator('#review-target')).toHaveValue('Jinhsi arrives.\n\nEcho awakens.');
  await expect(readyBanner).toHaveCount(0);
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
        const skill = body.surface === 'Resonance Circuit';
        if (skill || body.surface === '声骸' || body.surface === 'Echo') {
          return route.fulfill({
            json: {
              request_id: 'ins-echo',
              surface: body.surface,
              provenance: 'official_confirmed',
              provenance_reason: 'Exact match in official terms dictionary.',
              knowledge_status: 'corpus_free',
              knowledge_revision: KB_REV,
              official: {
                ...(skill
                  ? { zh: '共鸣环导', en: body.surface, ja: null, ko: null, category: 'skill' }
                  : { zh: '声骸', en: 'Echo', ja: '音骸', ko: '에코', category: 'echo' }),
                dictionary: { revision: REV, schema_version: '3.7.0', source_commit: 'abc', source_game_version: '3.7.0' },
              },
              dossiers: skill ? [
                ['同名技能', '另一对象', 'Other actor'], ['共鸣环导', '先锋者', 'Waybreaker'],
              ].map(([zh, owner, en], i) => ({
                card_id: 'skill:' + i, entity_id: 'skill:' + i, entity_type: 'combat_skill',
                field_role: 'combat_skill', zh, zh_hant: '', en: body.surface, pronoun: '', summary: '',
                relations: [{ relation_type: 'skill_of', target: 'role:' + i, label_zh: owner, label_en: en }],
              })) : [],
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
            senses: ['name', 'title'].map(field_role => ({
              surface: '夜归', en_norm: 'midnight rangers', field_role, key_family: 'Faction',
              occurrence_count: 1, is_multi_translation: false, is_multi_role: true,
            })),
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

    await page.locator('#review-source').fill('Midnight Rangers');
    expect(inspectRequests).toHaveLength(0);
    const inspect = page.getByTestId('inspect-selection');
    const close = page.getByTestId('context-popover-close');
    await inspect.press('Enter');
    await expect.poll(() => inspectRequests[0]?.surface).toBe('Midnight Rangers');
    await expect(close).toBeFocused();
    await page.keyboard.press('Enter');
    await expect(inspect).toBeFocused();

    await setEditorSelection(page, '#review-source', 0, 8);
    await page.keyboard.press('Alt+i');
    await expect(close).toBeFocused();
    await page.keyboard.press('Escape');
    await expect(page.locator('#review-source')).toBeFocused();
    await expect(page.locator('#review-source')).toHaveJSProperty('selectionEnd', 8);

    await page.locator('#review-source').fill('Resonance Circuit');
    await page.getByTestId('inspect-selection').click();
    const entry = page.getByTestId('context-official-section');
    await expect(entry).toContainText('先锋者 · Waybreaker');
    await expect(entry).not.toContainText('Other actor');
    await expect(entry).not.toContainText('日本語');
    if (label === 'desktop') {
      const source = page.locator('#review-source');
      await source.click({ position: { x: 12, y: 12 } });
      await expect(close).toHaveCount(0);
      await expect(source).toBeFocused();
    } else {
      await close.click();
    }

    // The same source spelling refers to two skills. Choose the second
    // occurrence and an alternate rendering without changing the first.
    await page.locator('#review-target').fill('前文的环导，后文的环导。');
    await setEditorSelection(page, '#review-target', 9, 11);
    await setEditorSelection(page, '#review-source', 0, 'Resonance Circuit'.length);
    await page.getByTestId('inspect-selection').click();
    await expect(entry).toContainText('共鸣环导');
    const requestsBeforeEdit = inspectRequests.length;
    await page.getByTestId('context-apply-toggle').click();
    const fields = page.getByTestId('context-apply-preview').getByRole('textbox');
    await expect(fields.first()).toHaveValue('环导');
    await expect(fields.last()).toHaveValue('');
    await expect(page.getByTestId('context-apply-confirm')).toBeDisabled();
    await page.getByRole('button', { name: /战斗技能.*同名技能/ }).click();
    await expect(fields.last()).toHaveValue('同名技能');
    await expect(page.getByTestId('context-apply-preview').locator('input:checked')).toHaveCount(1);
    await page.getByTestId('context-apply-confirm').click();
    await expect(page.locator('#review-target')).toHaveValue('前文的环导，后文的同名技能。');
    expect(inspectRequests).toHaveLength(requestsBeforeEdit);
    await page.getByTestId('context-popover-close').click();

    await page.locator('#review-target').fill('');
    await page.locator('#review-source').fill('夜归');
    await page.getByTestId('inspect-selection').click();

    const popover = page.getByTestId('context-popover');
    await expect(popover).toBeVisible();
    await expect(page.getByTestId('context-provenance-badge')).toHaveAttribute('data-provenance', 'retrieval_candidate');
    await expect(page.getByTestId('context-examples-section')).toContainText('Midnight Rangers');

    // Adopt retrieval candidate -> recorded strictly as user_confirmed (never official_confirmed)!
    await expect(page.getByTestId('context-dossiers-section')).toContainText('势力');
    const usage = page.getByTestId('context-senses-section');
    await expect(usage.locator('summary')).toHaveText('英文用法（忽略大小写） · midnight rangers');
    await usage.locator('summary').click();
    await expect(usage.getByRole('button')).toHaveCount(0);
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
    // The checked pair already identifies the exact target, even from a source mark.
    const preview = page.getByTestId('context-apply-preview');
    await expect(preview.locator('input[type="text"]').first()).toHaveValue('sound shell');
    const replacement = preview.locator('input[type="text"]').last();
    await expect(replacement).toHaveValue('Echo');
    await replacement.clear();
    await expect(page.getByTestId('context-apply-confirm')).toBeDisabled();
    await replacement.fill('Echo');
    await expect(page.getByTestId('context-apply-confirm')).toBeEnabled();
    await expect(popover).toBeInViewport({ ratio: 1 });
    await page.getByTestId('context-apply-confirm').click();
    await expectEditorValue(page, '#review-target', 'Echo.');
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    await page.getByTestId('context-popover-close').click();
    await expect(popover).toHaveCount(0);

    // Inspect selection from target box in zh->en mode -> verify direction flipped to 'zh'!
    const lines = Array.from({ length: 64 }, (_, i) => '🌙 ' + (i + 1) + '. Echo appears.');
    lines[42] = '🌙 43. Echo was only a sound.';
    const original = lines.join('\n\n');
    const from = original.indexOf('Echo was');
    await fillEditor(page, '#review-target', original);
    await expectEditorValue(page, '#review-target', original);
    await setEditorSelection(page, '#review-target', from, from + 4);
    await page.getByTestId('inspect-selection').click();
    await expect(popover).toBeVisible();
    await expect(page.getByTestId('context-inspect-direction')).toHaveAttribute('data-direction', 'zh');
    await expect(page.getByTestId('context-official-section')).toBeVisible();
    expect(inspectRequests.at(-1)).toMatchObject({ surface: 'Echo', direction: 'zh' });
    await page.getByTestId('context-apply-toggle').click();
    await replacement.fill('A reverberation');
    await expect(preview.locator('input:checked')).toHaveCount(1);
    await expect(preview.locator('ins')).toHaveCount(1);
    const current = preview.locator('[aria-current=true]');
    await expect(current).toContainText('was only a sound');
    await expect(current.locator('ins')).toBeInViewport();
    await expect(current.locator('.context-original')).toHaveCount(0);
    await page.getByTestId('context-apply-confirm').click();
    await expectEditorValue(page, '#review-target', original.replace('Echo was', 'A reverberation was'));
    await page.keyboard.press('Escape');
    await expect(popover).toHaveCount(0);
    await page.getByRole('button', { name: '撤销修订', exact: true }).click();
    await expectEditorValue(page, '#review-target', original);

    // Fourteen identical strings, only two of them about sound. Re-check
    // the dictionary without rebuilding the preview or losing a decision.
    await page.reload();
    await openManuscript(page, { review: false });
    const source = Array.from({ length: 14 }, (_, i) => i === 7 ? '山谷的回声' : i === 10 ? '🌙 洞里的回声' : '装备声骸');
    const targets = source.map(() => 'Echo');
    await fillPair(page, source.join('\n\n'), targets.join('\n\n'));
    await confirmOrder(page);
    const start = 'Echo\n\n'.length * 7;
    await setEditorSelection(page, '#review-target', start, start + 4);
    await page.getByTestId('inspect-selection').click();
    await expect(page.getByTestId('context-provenance-badge')).toHaveText('官方词条');
    await expect(page.getByTestId('context-occurrences-section')).toContainText('原文「声骸」12 处');
    const toggle = page.getByTestId('context-apply-toggle');
    await toggle.click();
    await replacement.fill('A reverberation');
    await expect(current).toContainText('山谷');
    await preview.locator('.context-apply-item').filter({ hasText: '洞里' }).getByRole('checkbox').check();
    const lookups = inspectRequests.length;
    await toggle.click();
    await expect(page.getByTestId('context-official-section')).toBeVisible();
    await toggle.click();
    await expect(replacement).toHaveValue('A reverberation');
    await expect(preview.locator('input:checked')).toHaveCount(2);
    await page.getByTestId('context-apply-confirm').click();
    await expectEditorValue(page, '#review-target', targets.map((t, i) => i === 7 || i === 10 ? 'A reverberation' : t).join('\n\n'));
    expect(inspectRequests).toHaveLength(lookups);
    expect(await storageState(page)).toEqual({ local: 0, session: 0, idb: 0 });
  });
}
