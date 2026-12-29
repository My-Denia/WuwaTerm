// Browser E2E tests for Web PR WC (MY-18): Knowledge lookup UI, prompt_references panel,
// automatic retrieval mode, plain-text & zero-storage invariants, keyboard/a11y, and 390px mobile layout.
// All /api requests are fulfilled with local synthetic fixtures; nothing hits a live service or model.
import { test, expect } from '@playwright/test';
import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { msg } from '../../lib/messages.ts';
import { semanticMsg } from '../../lib/semantic-messages.ts';
import { confirmOrder, expectEditorValue, fillEditor, openMenu, setEditorSelection } from '../helpers/editor.mjs';
import { BASE, openManuscript, poolBody, switchTo } from '../helpers/semantic-routes.mjs';
import { fulfillDocument } from '../helpers/document-fake.mjs';

/** The record switch lives in the manuscript's More menu; quick translation follows what it was left at. */
async function recordPromptReferences(page, on) {
  await openManuscript(page, { review: false });
  await openMenu(page, 'tools-menu');
  await page.getByTestId('prompt-references-include-toggle').setChecked(on);
  await page.locator('.mode-switch button').first().click();
  await expect(page.locator('.document-workspace')).toHaveAttribute('data-mode', 'quick');
}

const M_ZH = msg('zh');
const M_EN = msg('en');
const S_ZH = semanticMsg('zh');
const S_EN = semanticMsg('en');
const SCREENSHOT_DIR = process.env.WUWATERM_WC_SCREENSHOT_DIR || '';

const KB_REV = 'a'.repeat(64);
const KB_REV_2 = 'b'.repeat(64);
const TERMS_REV = 'c'.repeat(64);
const ALL_CAPS = [
  'translation-context-v1',
  'knowledge-retrieval-v1',
  'prompt-references-v1',
  'structure-check-v1',
  'document-translation-v1',
];

async function snap(page, filename) {
  if (!SCREENSHOT_DIR) return;
  mkdirSync(SCREENSHOT_DIR, { recursive: true });
  await page.screenshot({ path: join(SCREENSHOT_DIR, filename), fullPage: false });
}

async function assertNoHorizontalOverflow(page) {
  const metrics = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    innerWidth: window.innerWidth,
  }));
  expect(metrics.scrollWidth).toBeLessThanOrEqual(metrics.innerWidth);
}

const LONG_GLOSS = '<b>raw</b> 瑝珑边境驻防军团，负责巡逻今州北境、处理残象潮汐与防线补给，历史沿革横跨多个版本事件与主线任务线，'
  + '包含多处前哨据点、指挥体系说明以及角色关联背景，需展开查看完整条目说明。**markdown** [link](https://example.test)';

function richKnowledgeResponse() {
  return {
    request_id: 'req-kb-rich-1',
    knowledge_revision: KB_REV,
    mode_used: 'lexical',
    source_provenance: {
      source_profile: 'arikatsu',
      source_commit: '9218d612abcd',
      source_game_version: '3.7.0',
      source_resource_version: '3.7.8',
      source_changelist: '8975829',
      terms_db_revision: TERMS_REV,
    },
    hits: [{
      entity_id: 'faction:midnight_rangers',
      source_surface: '夜归',
      zh: '夜归',
      en: 'Midnight Rangers',
      entity_type: 'faction',
      trust_tier: 'official_authoritative',
      retrieval_channel: 'lexical_alias',
      score: 0.9876,
      context_gloss: LONG_GLOSS,
      lock_eligible: false,
      source_file: 'BinData/faction_long_directory_path/faction.json',
      source_id: '2',
      match_reason: {
        primary_channel: 'lexical_alias',
        channels: ['lexical_alias', 'fts5_trigram'],
        evidence_kind: 'surface',
        matched_spans: [{ start: 0, end: 2 }],
        graph_boosted: true,
        anchor_entity_ids: ['region:huanglong'],
      },
      contexts: [{
        context_kind: 'lore',
        source_file: 'BinData/faction.json',
        text_key: 'Faction_2_Desc',
        zh_text: '<img src=x onerror="window.__wcXss=1">**夜归**驻守瑝珑边境，负责抵御残象。',
        en_text: '<script>window.__wcXss=2</script>[Midnight Rangers](https://example.test) guard the Huanglong border.',
        truncated: true,
      }],
      relations: [{
        relation_type: 'located_in',
        direction: 'outgoing',
        related_entity_id: 'region:huanglong',
        related_zh: '瑝珑',
        related_en: 'Huanglong',
        source_file: 'BinData/faction.json',
        evidence_key: 'Faction_2_Region',
      }],
    }],
    abstained: false,
    decision_reason: 'matched',
  };
}

// Core MY-558: a refusal that names its reason instead of returning hits.
function abstainKnowledgeResponse() {
  return {
    request_id: 'req-kb-abstain',
    knowledge_revision: KB_REV,
    mode_used: 'lexical',
    source_provenance: richKnowledgeResponse().source_provenance,
    hits: [],
    abstained: true,
    decision_reason: 'below_evidence_threshold',
  };
}

function richPromptReferences() {
  return {
    calls: [
      { index: 0, attempt_kind: 'initial', outcome: 'failed', knowledge_revision: KB_REV },
      { index: 1, attempt_kind: 'timeout_fallback', outcome: 'response_received', knowledge_revision: KB_REV_2 },
    ],
    items: [
      {
        kind: 'locked_term',
        source: '今汐',
        zh: '今汐',
        en: 'Jinhsi',
        category: null,
        entity_id: null,
        entity_type: null,
        trust_tier: null,
        retrieval_channel: null,
        gloss: null,
        call_indexes: [0, 1],
      },
      {
        kind: 'dictionary_reference',
        source: '声骸',
        zh: '声骸',
        en: 'Echo',
        category: 'echo',
        entity_id: null,
        entity_type: null,
        trust_tier: null,
        retrieval_channel: null,
        gloss: null,
        call_indexes: [1],
      },
      {
        kind: 'domain_knowledge',
        source: '夜归',
        zh: '夜归',
        en: 'Midnight Rangers',
        category: null,
        entity_id: 'faction:midnight_rangers',
        entity_type: 'faction',
        trust_tier: 'official_authoritative',
        retrieval_channel: 'lexical_alias',
        gloss: '<b>plain</b> Huanglong military defense corps.',
        call_indexes: [0, 1],
      },
    ],
    knowledge_revisions: [KB_REV, KB_REV_2],
    truncated: true,
  };
}

async function setupRoutes(page, {
  capabilities = ALL_CAPS,
  onKnowledge,
  onTranslate,
} = {}) {
  const rec = { knowledge: [], translations: [] };
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/pool') return route.fulfill({ json: poolBody() });
    if (path === '/api/capabilities') {
      return route.fulfill({ json: { capabilities, request_id: 'cap-wc' } });
    }
    if (path === '/api/knowledge/query') {
      const body = route.request().postDataJSON();
      rec.knowledge.push(body);
      if (onKnowledge) return onKnowledge(route, body, rec.knowledge.length);
      return route.fulfill({ json: richKnowledgeResponse() });
    }
    if (path === '/api/documents/translations') {
      const body = route.request().postDataJSON();
      rec.translations.push(body);
      if (onTranslate) return onTranslate(route, body, rec.translations.length);
      return fulfillDocument(route, body, 'Jinhsi commands the Midnight Rangers with her Echo.', {
        requestId: `req-tr-${rec.translations.length}`,
        ...(body.include_prompt_references ? { extra: { prompt_references: richPromptReferences() } } : {}),
      });
    }
    if (path === '/api/structure-checks') {
      const body = route.request().postDataJSON();
      return route.fulfill({
        json: {
          request_id: 'req-struct',
          check_version: 'structure-check-v1',
          checks: ['empty_target'],
          segments: body.segments.map((segment, index) => ({
            index,
            segment_id: segment.segment_id ?? null,
            findings: [],
            omitted_findings: 0,
            layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
          })),
        },
      });
    }
    throw new Error(`Unexpected API request: ${path}`);
  });
  return rec;
}

test('inspect a delivered name and correct just the selected occurrence while lookup is offline', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const rec = await setupRoutes(page, {
    capabilities: [...ALL_CAPS, 'knowledge-inspect-v1'],
    onTranslate: (route, body) => fulfillDocument(route, body, 'Jinhsi met Jinhsi.',
      { extra: { prompt_references: richPromptReferences() } }),
  });
  await page.route('**/api/knowledge/inspect', route => route.fulfill({ status: 503, json: {} }));
  await page.goto(BASE + '/');
  await expect(page.locator('.pool-strip')).toContainText('100', { timeout: 30_000 });
  await page.locator('#review-source').fill('今汐遇见今汐。');
  await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
  await expectEditorValue(page, '#review-target', 'Jinhsi met Jinhsi.');
  for (const [id, start, end] of [['source', 4, 6], ['target', 11, 17]]) {
    await setEditorSelection(page, '#review-' + id, start, end);
    await page.getByTestId('inspect-selection').click();
    await expect(page.getByTestId('context-supplied')).toContainText('Jinhsi');
    await expect(page.getByTestId('context-supplied')).not.toContainText('Midnight Rangers');
    await expect(page.getByTestId('context-popover-error')).toBeVisible();
    await page.getByTestId('context-apply-toggle').click();
    const pane = page.getByTestId('context-apply-preview');
    await expect(pane.locator('input[type=text]').first()).toHaveValue('Jinhsi');
    await expect(pane.locator('input:checked')).toHaveCount(id === 'source' ? 0 : 1);
    if (id === 'source') await page.getByTestId('context-popover-close').click();
  }
  await page.getByTestId('context-apply-preview').locator('input[type=text]').last().fill('a double');
  await page.getByTestId('context-apply-confirm').click();
  await expectEditorValue(page, '#review-target', 'Jinhsi met a double.');
  await expectEditorValue(page, '#review-source', '今汐遇见今汐。');
  await assertNoHorizontalOverflow(page);
  expect(rec.translations).toHaveLength(1);
});

test.describe('WC desktop (1440x900)', () => {
  test.use({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });

  test('hides knowledge lookup and prompt references when capabilities are absent, and asks for no references', async ({ page }) => {
    await setupRoutes(page, { capabilities: [] });
    await page.goto(BASE + '/');
    await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
    await expect(page.getByTestId('knowledge-lookup')).toHaveCount(0);
    await expect(page.getByTestId('prompt-references-include-toggle')).toHaveCount(0);

    // With knowledge retrieval but without prompt-references-v1 a translation asks for no references.
    await page.unrouteAll({ behavior: 'ignoreErrors' });
    const rec = await setupRoutes(page, { capabilities: ['knowledge-retrieval-v1', 'document-translation-v1'] });
    await page.goto(BASE + '/');
    await page.locator('.more-lookups > summary').click();
    await expect(page.getByTestId('knowledge-lookup')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('prompt-references-include-toggle')).toHaveCount(0);

    await page.locator('#review-source').fill('今汐与夜归。');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await expect.poll(() => rec.translations.length).toBe(1);
    expect(rec.translations[0].source).toBe('今汐与夜归。');
    expect(rec.translations[0]).not.toHaveProperty('include_prompt_references');
  });

  test('knowledge lookup: explicit submit only, plain text, no score, collapsible long evidence/relations, 503 + retry, shared across quick & manuscript', async ({ page }) => {
    let callIdx = 0;
    const rec = await setupRoutes(page, {
      onKnowledge: (route) => {
        callIdx += 1;
        if (callIdx === 1) {
          return route.fulfill({
            json: {
              request_id: 'req-kb-empty',
              knowledge_revision: KB_REV,
              mode_used: 'lexical',
              source_provenance: {
                source_profile: 'arikatsu',
                source_commit: '9218d612abcd',
                source_game_version: '3.7.0',
                source_resource_version: '3.7.8',
                source_changelist: '8975829',
                terms_db_revision: TERMS_REV,
              },
              hits: [],
              abstained: true,
              decision_reason: 'no_candidates',
            },
          });
        }
        if (callIdx === 2) {
          return route.fulfill({ json: richKnowledgeResponse() });
        }
        if (callIdx === 3) {
          return route.fulfill({
            status: 503,
            json: { status: 'unavailable', reason: 'knowledge_unavailable', request_id: 'req-kb-503' },
          });
        }
        if (callIdx === 5) {
          return route.fulfill({ json: abstainKnowledgeResponse() });
        }
        return route.fulfill({ json: richKnowledgeResponse() });
      },
    });

    await page.goto(BASE + '/');
    await page.locator('.more-lookups > summary').click();
    const panel = page.getByTestId('knowledge-lookup');
    await expect(panel).toBeVisible({ timeout: 30_000 });
    await panel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-01-knowledge-empty.png');

    // Typing MUST NOT trigger any request (no search-as-you-type).
    const input = page.getByTestId('knowledge-query-input');
    await input.fill('不存在的实体');
    await page.waitForTimeout(300);
    expect(rec.knowledge).toHaveLength(0);

    // Explicit submit via Enter -> empty result.
    await input.press('Enter');
    await expect(page.getByTestId('knowledge-results')).toContainText(M_ZH.knowledge.abstainReasons.no_candidates);
    expect(rec.knowledge).toEqual([{ query: '不存在的实体' }]);
    await panel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-02-knowledge-no-hits.png');

    // Submit rich query -> long gloss, contexts, relations collapsed by default; plain text; no score.
    await input.fill('夜归');
    await page.getByTestId('knowledge-submit').click();
    await expect(page.getByTestId('knowledge-hit')).toHaveCount(1);

    const hitCard = page.getByTestId('knowledge-hit');
    await expect(hitCard).toContainText('夜归');
    await expect(hitCard.getByRole('button', { name: M_ZH.knowledge.copyPair })).toBeVisible();
    await expect(hitCard).toContainText('Midnight Rangers');
    await expect(hitCard).not.toContainText('0.9876');
    await expect(hitCard).not.toContainText('98.76%');
    await expect(hitCard).not.toContainText('置信度');

    const glossToggle = page.getByTestId('knowledge-gloss').locator('summary');
    const ctxToggle = page.getByTestId('knowledge-contexts').locator('summary');
    const relToggle = page.getByTestId('knowledge-relations').locator('summary');
    await expect(glossToggle.locator('..')).toHaveJSProperty('open', false);
    await expect(ctxToggle.locator('..')).toHaveJSProperty('open', false);
    await expect(relToggle.locator('..')).toHaveJSProperty('open', false);

    await panel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-03-knowledge-collapsed.png');

    // Expand gloss, contexts, and relations; check strict plain text (zero HTML/XSS/Markdown links).
    await glossToggle.click();
    await ctxToggle.click();
    await relToggle.click();
    await expect(glossToggle.locator('..')).toHaveJSProperty('open', true);
    await expect(ctxToggle.locator('..')).toHaveJSProperty('open', true);
    await expect(relToggle.locator('..')).toHaveJSProperty('open', true);
    await expect(page.getByTestId('knowledge-contexts')).toContainText('<img src=x onerror="window.__wcXss=1">');
    await expect(page.getByTestId('knowledge-contexts')).toContainText(M_ZH.knowledge.contextsTruncated);
    await expect(page.getByTestId('knowledge-relations')).toContainText('瑝珑 (Huanglong)');
    await expect(page.getByTestId('knowledge-provenance')).toContainText('3.7.0');
    expect(await page.evaluate(() => (window).__wcXss)).toBeUndefined();
    expect(await panel.locator('img, script, b, a').count()).toBe(0);

    await panel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-04-knowledge-expanded.png');

    // SharedTools: switching to manuscript mode and opening Terms tab keeps the lookup result!
    await openManuscript(page);
    await page.locator('[data-inspector-tab="terms"]').click();
    await expect(page.getByTestId('knowledge-lookup')).toBeVisible();
    await expect(page.getByTestId('knowledge-hit')).toContainText('Midnight Rangers');

    // 503 knowledge_unavailable -> explicit notice + retry button succeeds on next call.
    await page.getByTestId('knowledge-submit').click();
    await expect(page.getByTestId('knowledge-error')).toBeVisible();
    await expect(page.getByTestId('knowledge-error')).toContainText('知识库暂不可用');
    await page.getByTestId('knowledge-error').scrollIntoViewIfNeeded();
    await snap(page, 'desktop-05-knowledge-503-error.png');

    await page.getByTestId('knowledge-retry').click();
    await expect(page.getByTestId('knowledge-hit')).toContainText('Midnight Rangers');
    expect(rec.knowledge).toHaveLength(4);
    expect(rec.knowledge.every(body => !('mode' in body))).toBe(true);

    // Core MY-558 abstain: the panel names the reason instead of "no entries matched".
    await page.getByTestId('knowledge-submit').click();
    await expect(page.getByTestId('knowledge-hit')).toHaveCount(0);
    await expect(page.getByTestId('knowledge-results'))
      .toContainText(M_ZH.knowledge.abstainReasons.below_evidence_threshold);
    await expect(page.getByTestId('knowledge-results')).not.toContainText(M_ZH.knowledge.noneFound);
    expect(rec.knowledge).toHaveLength(5);
    await panel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-06-knowledge-abstain.png');
  });

  test('Echo skill excerpts remain readable without offering a name pair', async ({ page }) => {
    const data = richKnowledgeResponse();
    Object.assign(data.hits[0], {
      entity_id: 'echo_skill:123', entity_type: 'echo_skill', trust_tier: 'official_derived',
      zh: '造成伤害', en: 'Deals damage', source_surface: '声骸',
    });
    await setupRoutes(page, { onKnowledge: route => route.fulfill({ json: data }) });
    await page.goto(BASE + '/');
    await page.locator('.more-lookups > summary').click();
    await page.getByTestId('knowledge-query-input').fill('声骸');
    await page.getByTestId('knowledge-submit').click();
    const card = page.getByTestId('knowledge-hit');
    await expect(card).toContainText(M_ZH.knowledge.descriptionExcerpt);
    await expect(card).toContainText('Deals damage');
    await expect(card.getByRole('button', { name: M_ZH.knowledge.copyPair })).toHaveCount(0);
    await expect(card.locator('.term-pair')).toHaveCount(0);
  });

  test('prompt references: collapsed by default, 3 separated statements, 3 groups, truncated, stale on edit, failure preserves, no-model-called, zero storage', async ({ page }) => {
    let translateCall = 0;
    const rec = await setupRoutes(page, {
      onTranslate: (route, body) => {
        translateCall += 1;
        if (translateCall === 1) {
          return fulfillDocument(route, body, 'Jinhsi commands the Midnight Rangers with her Echo.',
            { requestId: 'req-tr-llm-1', extra: { prompt_references: richPromptReferences() } });
        }
        if (translateCall === 2) {
          return route.fulfill({
            status: 503,
            json: { status: 'unavailable', reason: 'llm_unavailable', request_id: 'req-tr-fail-2' },
          });
        }
        return fulfillDocument(route, body, 'Jinhsi', { kind: 'exact', requestId: 'req-tr-exact-3',
          extra: { prompt_references: { calls: [], items: [], knowledge_revisions: [], truncated: false } } });
      },
    });

    await page.goto(BASE + '/');
    await page.locator('.more-lookups > summary').click();
    await expect(page.getByTestId('knowledge-lookup')).toBeVisible({ timeout: 30_000 });

    await page.locator('#review-source').fill('今汐率领夜归与声骸。');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await expectEditorValue(page, '#review-target', 'Jinhsi commands the Midnight Rangers with her Echo.');

    expect([rec.translations[0].source, rec.translations[0].include_prompt_references]).toEqual(['今汐率领夜归与声骸。', true]);

    // Collapsed by default.
    const refsPanel = page.getByTestId('prompt-references-panel');
    const toggle = page.getByTestId('prompt-references-toggle');
    await expect(refsPanel).toBeVisible();
    await expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await expect(page.getByTestId('prompt-references-body')).toBeHidden();
    await refsPanel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-06-prompt-refs-collapsed.png');

    // Expand and verify 3 separated statements, 3 groups, truncated, multi-call neutral note, plain text, no score/confidence.
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-expanded', 'true');
    await expect(page.getByTestId('prompt-references-related-boundary')).toContainText('相关知识（查询结果）');
    await expect(page.getByTestId('prompt-references-included')).toContainText('本次提示词包含的内容');
    await expect(page.getByTestId('prompt-references-adoption-boundary')).toContainText('系统未判断译文是否采用了这些内容');
    await expect(page.getByTestId('prompt-references-truncated')).toContainText('截断');
    await expect(page.getByTestId('prompt-references-multi-call')).toContainText('按次列出');
    await expect(page.getByTestId('prompt-references-group-locked_term')).toContainText('今汐');
    await expect(page.getByTestId('prompt-references-group-dictionary_reference')).toContainText('声骸');
    await expect(page.getByTestId('prompt-references-group-domain_knowledge')).toContainText('<b>plain</b>');
    await expect(refsPanel).not.toContainText('置信度');
    await expect(refsPanel).not.toContainText('%');
    expect(await refsPanel.locator('b, script, img').count()).toBe(0);

    await refsPanel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-07-prompt-refs-expanded.png');
    await page.getByTestId('prompt-references-adoption-boundary').scrollIntoViewIfNeeded();
    await snap(page, 'desktop-07b-prompt-refs-expanded-lower.png');

    // Editing target marks the record stale.
    await page.locator('#review-target').fill('Jinhsi commands the Midnight Rangers with her Echo! (edited)');
    await expect(refsPanel).toHaveAttribute('data-stale', 'true');
    await expect(page.getByTestId('prompt-references-stale-badge')).toContainText('旧结果');

    // The edited translation is replaced only after a yes, and a failed translation MUST NOT overwrite or clear the existing record!
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await page.getByRole('button', { name: M_ZH.review.retranslateConfirm, exact: true }).click();
    await expect(page.locator('.error-panel')).toBeVisible();
    await expect(refsPanel).toBeVisible();
    await expect(page.getByTestId('prompt-references-group-locked_term')).toContainText('今汐');

    // Exact dictionary match -> "本次没有调用模型" (and English wording check).
    await page.locator('#review-source').fill('今汐');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await page.getByRole('button', { name: M_ZH.review.retranslateConfirm, exact: true }).click();
    await expectEditorValue(page, '#review-target', 'Jinhsi');
    await expect(refsPanel).toHaveAttribute('data-stale', 'false');
    await expect(page.getByTestId('prompt-references-no-model')).toContainText('本次没有调用模型');
    await refsPanel.scrollIntoViewIfNeeded();
    await snap(page, 'desktop-08-prompt-refs-no-model.png');

    // Switch to English and confirm all 3 separated boundaries + no-model text in English.
    await switchTo(page, 'English');
    await expect(page.getByTestId('prompt-references-related-boundary')).toContainText(M_EN.promptRefs.relatedKnowledgeHeading);
    await expect(page.getByTestId('prompt-references-included')).toContainText(M_EN.promptRefs.promptIncludedHeading);
    await expect(page.getByTestId('prompt-references-adoption-boundary')).toContainText(M_EN.promptRefs.adoptionBoundaryHeading);
    await expect(page.getByTestId('prompt-references-no-model')).toContainText(M_EN.promptRefs.noModelCalledTitle);

    // Zero persistent storage boundary.
    const storageSizes = await page.evaluate(() => ({
      local: window.localStorage.length,
      session: window.sessionStorage.length,
    }));
    expect(storageSizes).toEqual({ local: 0, session: 0 });
  });

  test('unchecking includePromptReferences on an llm translation never misreports no-model-called', async ({ page }) => {
    let callCount = 0;
    const rec = await setupRoutes(page, {
      onTranslate: (route, body) => {
        callCount += 1;
        return fulfillDocument(route, body, `Model output ${callCount}.`, {
          requestId: `req-llm-toggle-${callCount}`,
          ...(body.include_prompt_references ? { extra: { prompt_references: richPromptReferences() } } : {}),
        });
      },
    });

    await page.goto(BASE + '/');
    // Quick translation shows no switch of its own.
    await page.locator('.more-lookups > summary').click();
    await expect(page.getByTestId('knowledge-lookup')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId('prompt-references-include-toggle')).toHaveCount(0);

    // 1. Uncheck before first LLM translation: panel must NOT appear or claim no model called.
    await recordPromptReferences(page, false);
    await page.locator('#review-source').fill('夜归驻守今州北境。');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await expectEditorValue(page, '#review-target', 'Model output 1.');
    expect(rec.translations[0]).not.toHaveProperty('include_prompt_references');
    await expect(page.getByTestId('prompt-references-panel')).toHaveCount(0);

    // 2. Re-check to capture a recorded LLM translation, then uncheck and run another LLM translation:
    //    the earlier record becomes stale rather than being overwritten with "本次没有调用模型".
    await recordPromptReferences(page, true);
    await page.locator('#review-source').fill('今汐率领夜归。');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await expectEditorValue(page, '#review-target', 'Model output 2.');
    await expect(page.getByTestId('prompt-references-panel')).toBeVisible();

    await recordPromptReferences(page, false);
    await page.locator('#review-source').fill('今汐率领夜归巡逻。');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await expectEditorValue(page, '#review-target', 'Model output 3.');
    expect(rec.translations[2]).not.toHaveProperty('include_prompt_references');
    await expect(page.getByTestId('prompt-references-panel')).toHaveAttribute('data-stale', 'true');
    await expect(page.getByTestId('prompt-references-panel')).not.toContainText('未调用模型');
    await page.getByTestId('prompt-references-toggle').click();
    await expect(page.getByTestId('prompt-references-no-model')).toHaveCount(0);
  });

  test('tmReceipt hides no-model banner during translation and uses neutral wording when dictionary retranslated > 0', async ({ page }) => {
    const dictRev = 'd9f5e4ae' + '1'.repeat(56);
    let releaseTranslate = () => {};
    const translateGate = new Promise(resolve => { releaseTranslate = resolve; });
    const tmMsg = M_ZH.memory;
    const s1 = '首段：今汐共鸣效率提高 10%。';
    const s2 = '今汐';

    await page.route('**/api/**', async route => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/api/pool') return route.fulfill({ json: poolBody() });
      if (path === '/api/capabilities') {
        return route.fulfill({
          json: {
            capabilities: [...ALL_CAPS, 'dictionary-identity-v1'],
            request_id: 'cap-tm-receipt',
          },
        });
      }
      if (path === '/api/dictionary') {
        return route.fulfill({
          json: {
            revision: dictRev,
            schema_version: '2',
            source_commit: '9ddee819',
            game_version: '3.7.0',
            term_count: 12097,
            request_id: 'dict-tm-receipt',
          },
        });
      }
      if (path === '/api/structure-checks') {
        const body = route.request().postDataJSON();
        return route.fulfill({
          json: {
            request_id: 'sc-tm-receipt',
            check_version: 'structure-check-v1',
            checks: ['empty_target', 'numbers', 'placeholders', 'paragraphs'],
            segments: body.segments.map((seg, index) => ({
              index,
              segment_id: seg.segment_id ?? null,
              findings: [],
              omitted_findings: 0,
              layout: { source_paragraphs: 1, target_paragraphs: 1, source_lines: 1, target_lines: 1 },
            })),
          },
        });
      }
      if (path === '/api/documents/translations') {
        await translateGate;
        const body = route.request().postDataJSON();
        return fulfillDocument(route, body, 'Jinhsi', { kind: 'exact', requestId: 'req-tm-dict-exact',
          ...(body.include_prompt_references
            ? { extra: { prompt_references: { calls: [], items: [], knowledge_revisions: [], truncated: false } } }
            : {}) });
      }
      throw new Error(`Unexpected API request: ${path}`);
    });

    await page.goto(BASE + '/');
    await expect(page.locator('.pool-strip')).toContainText('/60', { timeout: 30_000 });
    await openManuscript(page);
    await fillEditor(page, '#review-source', `${s1}\n\n${s2}`);
    await fillEditor(page, '#review-target', 'First: Jinhsi Energy Regen +10%.\n\nJinhsi');
    await confirmOrder(page);
    await setEditorSelection(page, '#review-source', 0, 0);

    // Confirm ONLY segment 1 into verified TM.
    await page.locator('[data-inspector-tab="memory"]').click();
    const memPanel = page.locator('.my-memory');
    await expect(memPanel.getByTestId('my-memory-dictionary-status')).toHaveAttribute('data-dict-state', 'verified');
    await memPanel.getByRole('button', { name: tmMsg.confirmSegmentButton, exact: true }).click();
    await expect(memPanel.getByTestId('my-memory-counts')).toContainText(tmMsg.entryCount.replace('{n}', '1'));

    // Clear target and start incremental TM translation: seg 1 reuses from TM, seg 2 is held in flight.
    await fillEditor(page, '#review-target', '');
    await page.locator('[data-inspector-tab="review"]').click();
    await page.getByRole('button', { name: S_ZH.translateLong, exact: true }).click();

    const receipt = page.getByTestId('tm-run-receipt');
    await expect(receipt).toBeVisible();
    await expect(receipt).toHaveAttribute('data-model-calls', '0');
    // Until Core reports usage, must NOT show any no-model-called conclusion!
    await expect(page.getByTestId('tm-receipt-no-model')).toHaveCount(0);

    // Release seg 2 as a server dictionary hit (exact): modelCalls === 0, retranslated === 1.
    releaseTranslate();
    await expect(receipt).toHaveAttribute('data-retranslated', '1');
    await expect(receipt).toHaveAttribute('data-model-calls', '0');
    // Must show neutral "本次没有调用模型。" without claiming all segments reused from local TM.
    await expect(page.getByTestId('tm-receipt-no-model')).toHaveText(S_ZH.tmReceipt.noModelCalledGeneral);
    await expect(page.getByTestId('tm-receipt-no-model')).not.toContainText('全部复用');

    await switchTo(page, 'English');
    await expect(page.getByTestId('tm-receipt-no-model')).toHaveText(S_EN.tmReceipt.noModelCalledGeneral);
    await expect(page.getByTestId('tm-receipt-no-model')).not.toContainText('All reused from memory');

    // Now confirm seg 2 as well, clear target, and re-run: all 2 reused from TM (retranslated === 0).
    await switchTo(page, '中文');
    await page.locator('[data-inspector-tab="memory"]').click();
    await memPanel.getByRole('button', { name: tmMsg.segmentNext, exact: true }).click();
    await memPanel.getByRole('button', { name: tmMsg.confirmSegmentButton, exact: true }).click();
    await expect(memPanel.getByTestId('my-memory-counts')).toContainText(tmMsg.entryCount.replace('{n}', '2'));

    await fillEditor(page, '#review-target', '');
    await page.locator('[data-inspector-tab="review"]').click();
    await page.getByRole('button', { name: S_ZH.translateLong, exact: true }).click();
    await expect(receipt).toHaveAttribute('data-reused', '2');
    await expect(receipt).toHaveAttribute('data-retranslated', '0');
    await expect(page.getByTestId('tm-receipt-no-model')).toHaveText(S_ZH.tmReceipt.noModelCalled);
  });
});

test.describe('WC mobile (390x844)', () => {
  test.use({ viewport: { width: 390, height: 844 }, deviceScaleFactor: 1 });

  test('390px phone viewport has zero horizontal overflow across quick mode, knowledge lookup, 503 error, prompt refs, and manuscript terms tab', async ({ page }) => {
    let kbCalls = 0;
    await setupRoutes(page, {
      onKnowledge: (route) => {
        kbCalls += 1;
        if (kbCalls === 2) {
          return route.fulfill({
            status: 503,
            json: { status: 'unavailable', reason: 'knowledge_unavailable', request_id: 'req-mob-503' },
          });
        }
        if (kbCalls === 3) {
          return route.fulfill({ json: abstainKnowledgeResponse() });
        }
        return route.fulfill({ json: richKnowledgeResponse() });
      },
    });

    await page.goto(BASE + '/');
    await page.locator('.more-lookups > summary').click();
    await expect(page.getByTestId('knowledge-lookup')).toBeVisible({ timeout: 30_000 });
    await assertNoHorizontalOverflow(page);
    await snap(page, 'mobile-01-quick-top.png');

    // Run knowledge lookup and expand gloss, evidence, relations -> check 390px overflow.
    await page.getByTestId('knowledge-query-input').fill('夜归');
    await page.getByTestId('knowledge-submit').click();
    await expect(page.getByTestId('knowledge-hit')).toHaveCount(1);
    await page.getByTestId('knowledge-gloss').locator('summary').click();
    await page.getByTestId('knowledge-contexts').locator('summary').click();
    await page.getByTestId('knowledge-relations').locator('summary').click();
    await assertNoHorizontalOverflow(page);
    await page.getByTestId('knowledge-lookup').scrollIntoViewIfNeeded();
    await snap(page, 'mobile-02-knowledge-expanded.png');

    // Trigger 503 error -> check 390px overflow.
    await page.getByTestId('knowledge-submit').click();
    await expect(page.getByTestId('knowledge-error')).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await page.getByTestId('knowledge-error').scrollIntoViewIfNeeded();
    await snap(page, 'mobile-03-knowledge-503.png');

    // Translate and expand prompt references -> check 390px overflow.
    await page.locator('#review-source').fill('今汐率领夜归与声骸。');
    await page.getByRole('button', { name: M_ZH.translation.submitIdle, exact: true }).click();
    await expect(page.getByTestId('prompt-references-panel')).toBeVisible();
    await page.getByTestId('prompt-references-toggle').click();
    await assertNoHorizontalOverflow(page);
    await page.getByTestId('prompt-references-panel').scrollIntoViewIfNeeded();
    await snap(page, 'mobile-04-prompt-refs-expanded.png');
    await page.getByTestId('prompt-references-adoption-boundary').scrollIntoViewIfNeeded();
    await snap(page, 'mobile-04b-prompt-refs-expanded-lower.png');

    // Switch to manuscript mode -> open terms tab -> check 390px overflow.
    await openManuscript(page);
    await page.locator('[data-inspector-tab="terms"]').click();
    await expect(page.getByTestId('knowledge-lookup')).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await page.getByTestId('knowledge-lookup').scrollIntoViewIfNeeded();
    await snap(page, 'mobile-05-manuscript-terms.png');

    // Core MY-558 abstain at 390px: the reason replaces "no entries matched" and the line wraps
    // instead of pushing the page sideways.
    await page.getByTestId('knowledge-submit').click();
    await expect(page.getByTestId('knowledge-hit')).toHaveCount(0);
    await expect(page.getByTestId('knowledge-results'))
      .toContainText(M_ZH.knowledge.abstainReasons.below_evidence_threshold);
    await assertNoHorizontalOverflow(page);
    await page.getByTestId('knowledge-results').scrollIntoViewIfNeeded();
    await snap(page, 'mobile-06-knowledge-abstain.png');

    // Also verify single-segment manuscript translation fills target & records prompt references cleanly.
    await fillEditor(page, '#review-source', '今汐与声骸。');
    await fillEditor(page, '#review-target', '');
    await page.getByRole('button', { name: S_ZH.translateLong, exact: true }).click();
    await expect(page.getByTestId('prompt-references-panel')).toBeVisible();
    await assertNoHorizontalOverflow(page);
  });
});
