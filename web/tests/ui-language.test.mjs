import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { runStatusLine } from '../app/components/workspace/workspace-status.ts';
import { limitsMsg } from '../app/limits/messages.ts';
import { privacyMsg } from '../app/privacy/messages.ts';
import { failureDetails, fill, llmFailureDetailMessage, msg, summaryHeadline, summarySentence } from '../lib/messages.ts';
import { semanticMsg } from '../lib/semantic-messages.ts';
import { installLocalCore } from '../lib/ui-runtime.ts';
import { htmlLang, numberLocale, ogLocale, uiLanguageOrZh } from '../lib/ui-language.ts';
import { summarizeReview, summarizeReviewParts } from '../lib/review-report.js';
import { compareReports, parseWorkfile } from '../lib/manuscript.js';

const CJK = /[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/u;
// English copy may legitimately show Chinese only where a Chinese term itself
// is the content: the zh button label and the zh-term lookup example.
// Unit suffixes and the neutral semantic term-effect label are legitimately empty in English.
const EN_CJK_ALLOWLIST = new Set(['language.zh', 'terms.placeholder']);
const EN_EMPTY_ALLOWLIST = new Set(['pool.termsUnit', 'pool.charactersUnit', 'termEffects.none']);

function shape(value) {
  if (Array.isArray(value)) return value.map(shape);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, shape(value[key])]));
  }
  return typeof value;
}

function leaves(value, prefix = '', out = []) {
  if (Array.isArray(value)) value.forEach((item, i) => leaves(item, `${prefix}[${i}]`, out));
  else if (value && typeof value === 'object') {
    for (const [key, item] of Object.entries(value)) leaves(item, prefix ? `${prefix}.${key}` : key, out);
  } else out.push([prefix, value]);
  return out;
}

test('zh and en catalogs share the exact same key structure across workbench and route modules', () => {
  assert.deepEqual(shape(msg('en')), shape(msg('zh')));
  assert.deepEqual(shape(semanticMsg('en')), shape(semanticMsg('zh')));
  for (const selfHosted of [false, true]) {
    assert.deepEqual(shape(privacyMsg('en', selfHosted)), shape(privacyMsg('zh', selfHosted)));
    assert.deepEqual(shape(limitsMsg('en', selfHosted)), shape(limitsMsg('zh', selfHosted)));
  }
});

test('every en leaf is nonempty and free of untranslated CJK outside the term allowlist', () => {
  for (const [label, catalog] of [
    ['messages', msg('en')],
    ['semantic', semanticMsg('en')],
    ['privacy', privacyMsg('en', false)],
    ['privacy-selfhost', privacyMsg('en', true)],
    ['limits', limitsMsg('en', false)],
    ['limits-selfhost', limitsMsg('en', true)],
  ]) {
    for (const [path, value] of leaves(catalog)) {
      assert.equal(typeof value, 'string', `${label} en ${path} must be a string`);
      if (!EN_EMPTY_ALLOWLIST.has(path)) {
        assert.equal(value.length > 0, true, `${label} en ${path} must not be empty`);
      }
      if (!EN_CJK_ALLOWLIST.has(path) && !path.startsWith('productNotes[')) {
        assert.equal(CJK.test(value), false, `${label} en ${path} leaks CJK copy: ${value}`);
      }
    }
  }
});

test('unknown languages fall back to zh and helpers map consistently', () => {
  assert.equal(msg('fr'), msg('zh'));
  assert.equal(uiLanguageOrZh('en'), 'en');
  assert.equal(uiLanguageOrZh('fr'), 'zh');
  assert.equal(uiLanguageOrZh(undefined), 'zh');
  assert.equal(ogLocale('zh'), 'zh_CN');
  assert.equal(ogLocale('en'), 'en_US');
  assert.equal(htmlLang('zh'), 'zh-CN');
  assert.equal(htmlLang('en'), 'en');
  assert.equal(numberLocale('zh'), 'zh-CN');
  assert.equal(numberLocale('en'), 'en-US');
});

test('fill() interpolates params and leaves unknown tokens visible', () => {
  assert.equal(fill('a {n} b', { n: 3 }), 'a 3 b');
  assert.equal(fill('a {x} {y}', { x: 's' }), 'a s {y}');
});

function reportFixture(overrides = {}) {
  return {
    request_id: 'r1',
    source_revision: 'a'.repeat(64),
    target_revision: 'b'.repeat(64),
    rule_version: 'review-v2',
    dictionary: { schema_version: '2', source_commit: 'c0ffee', term_count: 5, revision: 'd'.repeat(64) },
    coverage: { evaluated: 2, not_evaluated: 1, rules: ['review.term_pair'] },
    findings: [
      { id: '0:2:今汐', rule_id: 'review.term_pair', verdict: 'verified_constraint', source_span: { start: 0, end: 2, text: '今汐' }, target_span: null, candidates: [], candidates_truncated: false },
      { id: '3:5:声骸', rule_id: 'review.term_pair', verdict: 'needs_review', source_span: { start: 3, end: 5, text: '声骸' }, target_span: null, candidates: [], candidates_truncated: false },
    ],
    truncated: false,
    ...overrides,
  };
}

test('the localized zh summary sentence is identical to summarizeReview output', () => {
  const reports = [
    reportFixture(),
    reportFixture({ findings: [], coverage: { evaluated: 0, not_evaluated: 0, rules: [] } }),
    reportFixture({ truncated: true }),
    reportFixture({ findings: reportFixture().findings.map((f) => ({ ...f, verdict: 'confirmed_conflict' })) }),
  ];
  for (const report of reports) {
    const canonical = summarizeReview(report);
    const parts = summarizeReviewParts(report);
    assert.equal(summarySentence(parts, 'zh'), canonical.detail);
    assert.equal(summaryHeadline(parts, 'zh'), canonical.headline);
  }
  assert.equal(summarizeReviewParts(null), null);
  assert.equal(summarySentence(summarizeReviewParts(reportFixture()), 'en').includes('terms passed 1'), true);
});

test('reconcile/compare/error codes are all covered by both catalogs', () => {
  const zhReasons = msg('zh').choiceReasons;
  const enReasons = msg('en').choiceReasons;
  const zhComparison = msg('zh').comparisonReasons;
  const enComparison = msg('en').comparisonReasons;
  const zhErrors = msg('zh').errors;
  const enErrors = msg('en').errors;

  const snapshot = (trusted) => ({
    source: '今汐与声骸', target: 'Jinhsi and Echo', direction: 'en', alignments: null,
    report: reportFixture(), trusted, resolutions: null,
  });
  const before = snapshot(true);
  const after = { ...snapshot(true), report: reportFixture({ dictionary: { schema_version: '9', source_commit: 'zz', term_count: 6, revision: 'e'.repeat(64) } }) };
  const codes = new Set();
  for (const group of Object.values(compareReports(before, after))) for (const item of group) codes.add(item.code);
  for (const code of codes) {
    assert.equal(typeof zhComparison[code], 'string', `comparison code ${code} missing zh`);
    assert.equal(typeof enComparison[code], 'string', `comparison code ${code} missing en`);
  }
  // compareReports(null, ...) returns the empty result shape.
  for (const code of ['imported_history_unverified', 'decision_changed_or_unknown', 'scope_position_incomparable', 'resolved_same_constraint', 'still_needs_review', 'new_finding']) {
    assert.equal(typeof zhComparison[code], 'string');
    assert.equal(typeof enComparison[code], 'string');
  }

  const errorCodes = new Set();
  for (const content of ['', '{', '[]', JSON.stringify({ format: 'other' }), 'x'.repeat(1_048_577)]) {
    try { parseWorkfile(content); } catch (cause) { errorCodes.add(cause.code); }
  }
  // Every code a manuscript parser can report (manuscript-v3 SPEC "Error codes"), including the four v3 ones.
  for (const code of JSON.parse(readFileSync(new URL('../contracts/manuscript-v3/cases.json', import.meta.url), 'utf8')).codes) errorCodes.add(code);
  for (const code of errorCodes) {
    assert.equal(typeof zhErrors[code], 'string', `error code ${code} missing zh`);
    assert.equal(typeof enErrors[code], 'string', `error code ${code} missing en`);
  }
  // Keep the legacy and current limits visible when an import is declined.
  assert.equal(zhErrors.workfile_too_large, '稿件文件超过大小上限（v1/v2 为 1 MiB，v3 至 v8 为 44 MiB）；当前稿件未被替换。请把稿件拆成较小的几份。');
  assert.match(enErrors.workfile_too_large, /the current manuscript was not replaced/u);
  assert.equal(zhErrors.workfile_too_many_entries, '稿件文件条目过多；选择历史过多时请先移除部分记录。');
  for (const code of ['direction_changed', 'source_block_changed', 'scope_changed', 'awaiting_fresh_basis', 'basis_changed', 'finding_missing_or_truncated', 'imported_not_a_term', 'user_not_a_term', 'candidate_gone', 'candidate_partial_visible', 'position_basis_match', 'duplicate_position']) {
    assert.equal(typeof zhReasons[code], 'string', `choice code ${code} missing zh`);
    assert.equal(typeof enReasons[code], 'string', `choice code ${code} missing en`);
  }
});

test('failure lines: a long wait is stated, a short text is not told to split, and a run is told to continue', () => {
  for (const lang of ['zh', 'en']) {
    const f = msg(lang).failure;
    // Core reports a model that never answered as unavailable, with no timeout flag: the page states the wait it measured.
    assert.deepEqual(failureDetails(lang, { kind: 'translation', reason: 'llm_unavailable', waitedSeconds: 47, textLength: 12 }),
      [f.causeUnavailable, fill(f.waitedTranslation, { n: 47 }), f.adviceReview]);
    assert.deepEqual(failureDetails(lang, { kind: 'translation', reason: 'llm_unavailable', waitedSeconds: 3, textLength: 201 }),
      [f.causeUnavailable, f.adviceTranslation]);
    // A term check calls no model: no wait line, the plain retry advice.
    assert.deepEqual(failureDetails(lang, { kind: 'review', reason: 'llm_unavailable', waitedSeconds: 60 }), [f.causeUnavailable, f.adviceReview]);
  }
});

test('llm failure detail messages are hidden on the public site and shown in self-hosted/local runtimes', () => {
  const prev = process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
  try {
    delete process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
    installLocalCore(undefined);
    assert.equal(llmFailureDetailMessage('zh', 'auth_failed'), null);
    assert.equal(llmFailureDetailMessage('en', 'model_not_found'), null);

    process.env.NEXT_PUBLIC_WUWATERM_SELFHOST = '1';
    assert.match(llmFailureDetailMessage('zh', 'auth_failed') ?? '', /鉴权失败/u);
    assert.match(llmFailureDetailMessage('zh', 'insufficient_balance') ?? '', /402/u);
    assert.match(llmFailureDetailMessage('zh', 'model_not_found') ?? '', /404/u);
    assert.match(llmFailureDetailMessage('zh', 'invalid_parameters') ?? '', /400/u);
    assert.match(llmFailureDetailMessage('zh', 'timeout') ?? '', /WUWATERM_API_LLM_TIMEOUT_SECONDS/u);
    assert.match(llmFailureDetailMessage('zh', 'truncated_output') ?? '', /截断/u);
    assert.match(llmFailureDetailMessage('zh', 'invalid_response') ?? '', /\/v1/u);
    assert.equal(llmFailureDetailMessage('zh', 'unknown_code'), null);

    // AI review run status uses the specific detail in self-hosted mode and keeps the generic message on the public site.
    const stoppedSemantic = {
      kind: 'semantic',
      phase: 'stopped',
      items: [{ index: 0, status: 'failed' }],
      waitUntil: null,
      stopCode: 'llm_unavailable',
      stopDetail: 'insufficient_balance',
      stopRequestId: 'req-abc',
    };
    const stoppedTranslate = { ...stoppedSemantic, kind: 'translate' };
    const selfSemantic = runStatusLine('zh', stoppedSemantic, 0) ?? '';
    assert.match(selfSemantic, /余额不足/u);
    assert.match(selfSemantic, /402/u);
    assert.match(selfSemantic, /req-abc/u);
    assert.doesNotMatch(selfSemantic, /此服务不支持 AI 检查|上游服务暂不可用/u);
    assert.match(runStatusLine('zh', stoppedTranslate, 0) ?? '', /余额不足/u);

    delete process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
    installLocalCore(undefined);
    const pubSemantic = runStatusLine('zh', stoppedSemantic, 0) ?? '';
    assert.equal(pubSemantic, '已停止：此服务不支持 AI 检查。 原因：上游服务暂不可用。 可以稍后重试。 请求编号：req-abc');
    assert.doesNotMatch(pubSemantic, /余额不足|402/u);
    const pubTranslate = runStatusLine('zh', stoppedTranslate, 0) ?? '';
    assert.equal(pubTranslate, '翻译服务暂时不可用。已译好的段落都保留，稍后点继续翻译。 请求编号：req-abc');
    assert.doesNotMatch(pubTranslate, /余额不足|402/u);

    // Unknown or raw detail strings (e.g. secrets or URLs) are never rendered even in self-hosted mode.
    process.env.NEXT_PUBLIC_WUWATERM_SELFHOST = '1';
    const rawDetail = runStatusLine('zh', { ...stoppedSemantic, stopDetail: 'sk-secret https://internal.example/v1' }, 0) ?? '';
    assert.doesNotMatch(rawDetail, /sk-secret|internal\.example/u);
  } finally {
    if (prev === undefined) delete process.env.NEXT_PUBLIC_WUWATERM_SELFHOST;
    else process.env.NEXT_PUBLIC_WUWATERM_SELFHOST = prev;
  }
});
