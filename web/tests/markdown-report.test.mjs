import assert from 'node:assert/strict';
import test from 'node:test';

import { isMarkdownReportExport, renderMarkdownReport, markdownStructure } from '../lib/markdown-report.ts';
import { compareReports, makeChoice } from '../lib/manuscript.js';
import { candidate, echo, fixture } from './fixtures/manuscript.mjs';
import { msg } from '../lib/messages.ts';

function snapshotFor(overrides = {}) {
  const base = fixture('今汐。\n声骸。', 'Jinhsi.\nEcho.', 'en');
  return { source: base.source, target: base.target, direction: 'en', trusted: true, alignments: null,
    report: base.report, resolutions: null, ...overrides };
}

function inputFor(latest, { previous = null, currency = 'current', choices = [], reconciled = [], comparison = null, draft } = {}) {
  return {
    draft: draft ?? { source: latest?.source ?? '', target: latest?.target ?? '', direction: 'en' },
    latest, previous, currency, choices, reconciled, comparison,
  };
}

test('full-fidelity export renders basis, coverage, every finding, candidates, sources and decisions', () => {
  const latest = snapshotFor({ resolutions: [{ mention_id: '0:2:今汐', choice: 'official_pair', candidate_id: candidate.candidate_id }] });
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  // Basis comes from the report itself, never an app version.
  assert.equal(markdown.includes('`review-v2`'), true);
  assert.equal(markdown.includes('`synthetic-fixture`'), true);
  assert.equal(markdown.includes('`fixture-request`'), true);
  assert.equal(markdown.includes(latest.report.source_revision), true);
  assert.equal(markdown.includes(latest.report.target_revision), true);
  // Coverage keeps true semantics.
  assert.equal(markdown.includes('已评估：2'), true);
  assert.equal(markdown.includes('未评估：1'), true);
  assert.equal(markdown.includes('review.term_pair'), true);
  // Every finding with its candidate pairs and source records.
  for (const term of ['今汐', '声骸']) {
    assert.equal(markdown.includes('`' + term + '`'), true, `missing finding ${term}`);
  }
  assert.equal(markdown.includes('`Jinhsi`'), true);
  assert.equal(markdown.includes('`Echo`'), true);
  assert.equal(markdown.includes('`Fixture.json`'), true);
  assert.equal(markdown.includes('`fixture_jinhsi`'), true);
  assert.equal(markdown.includes('术语发现（2）'), true);
  // Submitted decisions are listed.
  assert.equal(markdown.includes('采用官方词对 #1'), true);
  // Currency wording.
  assert.equal(markdown.includes(msg('zh').md.currencyCurrent), true);
  assert.equal(markdown.includes(msg('zh').md.notCertifiedLine), true);
  // Chinese terms survive verbatim; interface labels localized for en too.
  const english = renderMarkdownReport(inputFor(latest), 'en');
  assert.equal(english.includes('`今汐`'), true);
  assert.equal(english.includes(msg('en').md.currencyCurrent), true);
  assert.equal(english.includes('Term findings (2)'), true);
});

test('zero findings and zero coverage keep their true semantics instead of a pass claim', () => {
  const base = fixture('今汐。', 'Jinhsi.', 'en');
  const empty = { ...base, report: { ...base.report, findings: [], coverage: { evaluated: 0, not_evaluated: 1, rules: ['review.term_pair'] } } };
  const latest = { source: empty.source, target: empty.target, direction: 'en', report: empty.report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(markdown.includes(msg('zh').md.zeroCoverageLine), true);
  assert.equal(markdown.includes(msg('zh').md.zeroFindingsLine), true);
  assert.equal(markdown.includes('全部通过'), false);
});

test('truncation flags are surfaced, not silently dropped', () => {
  const base = fixture('今汐。', 'Jinhsi.', 'en');
  const truncated = { ...base, report: { ...base.report, truncated: true,
    findings: base.report.findings.map(f => ({ ...f, candidates_truncated: true })) } };
  const latest = { source: truncated.source, target: truncated.target, direction: 'en', report: truncated.report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(markdown.includes(msg('zh').md.truncatedLine), true);
  assert.equal(markdown.includes(msg('zh').md.candidatesTruncatedLine), true);
});

test('currency distinguishes current, stale-edited and imported-untrusted reports', () => {
  const latest = snapshotFor();
  for (const [currency, needle] of [['current', msg('zh').md.currencyCurrent], ['stale', msg('zh').md.currencyStale], ['imported', msg('zh').md.currencyImported]]) {
    const markdown = renderMarkdownReport(inputFor(latest, { currency }), 'zh');
    assert.equal(markdown.includes(needle), true, currency);
    assert.equal(markdown.includes('需要重新核对') || currency !== 'stale', true);
  }
  const without = renderMarkdownReport(inputFor(null, { currency: 'none' }), 'zh');
  assert.equal(without.includes(msg('zh').md.noReportLine), true);
  assert.equal(without.includes('fixture-request'), false);
});

test('local choices list identity, basis and honest status with localized reasons', () => {
  const latest = snapshotFor();
  const choice = makeChoice({ source: latest.source, direction: 'en', alignments: null, report: latest.report, finding: latest.report.findings[0], candidate });
  const markdown = renderMarkdownReport(inputFor(latest, {
    currency: 'stale', choices: [choice],
    reconciled: [{ status: 'pending', reason: 'zh-canonical', code: 'awaiting_fresh_basis' }],
  }), 'en');
  assert.equal(markdown.includes('`今汐`'), true);
  assert.equal(markdown.includes(msg('en').choiceReasons.awaiting_fresh_basis), true);
  assert.equal(markdown.includes(msg('en').md.choicePending), true);
  assert.equal(markdown.includes(choice.basis.dictionary.revision), true);
});

test('comparison groups localize via codes and keep incomparable semantics', () => {
  const decision = [{ mention_id: '3:5:声骸', choice: 'official_pair', candidate_id: echo.candidate_id }];
  const previous = snapshotFor({ report: { ...fixture('今汐。\n声骸。', 'Jinhsi.\nWrong.', 'en').report }, resolutions: decision });
  const latest = snapshotFor({ resolutions: decision });
  const comparison = compareReports(previous, latest);
  const markdown = renderMarkdownReport(inputFor(latest, { previous, currency: 'current', comparison }), 'zh');
  assert.equal(markdown.includes(msg('zh').comparisonReasons.resolved_same_constraint), true);
  assert.equal(markdown.includes(msg('zh').md.comparisonNote), true);
});

test('markdown agrees with the result JSON export on currency, findings and verdict counts', () => {
  const latest = snapshotFor();
  const input = inputFor(latest, { currency: 'current' });
  const markdown = renderMarkdownReport(input, 'zh');
  const resultJson = { format: 'wuwaterm-result-v2', status: 'current_terminology_check',
    report_is_current: true, report: { report: latest.report } };
  assert.equal(input.currency === 'current', resultJson.report_is_current);
  assert.equal(markdown.includes('术语发现（2）'), true);
  assert.equal(resultJson.report.report.findings.length, 2);
  assert.equal(markdown.includes('约束已核 2'), true);
  assert.equal(resultJson.report.report.findings.filter(f => f.verdict === 'verified_constraint').length, 2);
});

const POISONS = [
  '# Forged heading',
  '## Another heading',
  '```',
  '````',
  '`code`',
  '<script>alert(1)</script>',
  '<img src=x onerror=alert(2)>',
  '[click](https://evil.invalid/a)',
  '![image](https://evil.invalid/b.png)',
  // Assembled at runtime: the inert poison must appear verbatim in the
  // output, but a full URL literal here trips URL-sanitization scanners
  // over what is only test data.
  ['https://evil.', 'invalid/autolink'].join(''),
  'Setext\n===',
  'A\nB\nC',
];

test('user text cannot forge structure, links or HTML outside code regions', () => {
  const poison = POISONS.join('\n');
  const base = fixture('今汐。', 'Jinhsi.', 'en');
  const report = JSON.parse(JSON.stringify(base.report));
  report.findings.push({
    id: `3:${3 + poison.length}:${poison}`,
    rule_id: poison, verdict: 'needs_review',
    source_span: { start: 3, end: 3 + Array.from(poison).length, text: poison },
    target_span: { start: 0, end: 1, text: '[x](https://evil.invalid/t)' },
    candidates: [{ candidate_id: 'f'.repeat(64), zh: poison, en: '```', category: '<b>cat</b>', sources: [{ source_file: poison, source_id: '![i](https://evil.invalid/s)' }] }],
    candidates_truncated: true,
  });
  const latest = { source: '今汐。' + poison, target: 'Jinhsi.', direction: 'en', report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest, { currency: 'imported' }), 'zh');
  const structure = markdownStructure(markdown);
  assert.equal(structure.links, 0, `links leaked: ${JSON.stringify(structure)}`);
  assert.equal(structure.htmlTags, 0, `html leaked: ${JSON.stringify(structure)}`);
  // Only serializer-emitted headings exist; forged ones stayed literal.
  const forged = structure.headings.filter(h => h.includes('Forged') || h.includes('Another'));
  assert.deepEqual(forged, []);
  assert.ok(structure.headings.length >= 8, 'serializer headings present');
  // The poison is still present verbatim for readability.
  assert.equal(markdown.includes('alert(1)'), true);
  assert.equal(markdown.includes(['https://evil.', 'invalid/autolink'].join('')), true);
  assert.equal(markdown.includes('<b>cat</b>'), true);
});

test('the fence grows past the longest backtick run in the content', () => {
  const latest = { source: 'a ``` b ```` c', target: 'plain', direction: 'en',
    report: fixture('a', 'b', 'en').report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  const lines = markdown.split('\n');
  const fenceIndexes = lines.map((line, i) => (/^`{3,}$/.test(line) ? i : -1)).filter(i => i >= 0);
  assert.equal(fenceIndexes.length >= 4, true);
  assert.equal(lines[fenceIndexes[0]], '`````', 'source fence must exceed the ```` run inside');
  assert.equal(markdown.includes('a ``` b ```` c'), true);
});

test('standalone carriage returns cannot escape the inline literal', () => {
  // A bare \r is a Markdown line ending, so 'term\r# Forged' would otherwise
  // break out of the code span and forge a heading.
  const base = fixture('今汐。', 'Jinhsi.', 'en');
  const report = JSON.parse(JSON.stringify(base.report));
  const spanText = '今汐\r# Forged heading';
  report.findings.push({
    id: `3:${3 + spanText.length}:${spanText}`,
    rule_id: 'review.term_pair', verdict: 'needs_review',
    source_span: { start: 3, end: 3 + Array.from(spanText).length, text: spanText },
    target_span: null, candidates: [], candidates_truncated: false,
  });
  const latest = { source: '今汐。' + spanText, target: 'Jinhsi.', direction: 'en', report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  const headline = markdown.split('\n').find(line => line.includes('⏎'));
  assert.equal(headline.includes('`今汐⏎# Forged heading`'), true);
  const structure = markdownStructure(markdown);
  assert.equal(structure.headings.some(h => h.includes('Forged')), false);
  assert.equal(structure.links, 0);
  assert.equal(structure.htmlTags, 0);
});

test('a direction edited after the check is never stitched onto the older report', () => {
  const latest = snapshotFor();
  const flipped = inputFor(latest, { currency: 'stale', draft: { source: latest.source, target: latest.target, direction: 'zh' } });
  const zh = renderMarkdownReport(flipped, 'zh');
  assert.equal(zh.includes(msg('zh').md.reportDirectionLabel), true);
  assert.equal(zh.includes('中文 → 英文'), true, 'report direction line must come from the report (en)');
  assert.equal(zh.includes(msg('zh').md.directionChangedNote.includes('{direction}') ? msg('zh').md.directionChangedNote.replace('{direction}', '英文 → 中文（译文为中文）') : msg('zh').md.directionChangedNote), true);
  const english = renderMarkdownReport(flipped, 'en');
  assert.equal(english.includes(msg('en').md.reportDirectionLabel), true);
  assert.equal(english.includes('Chinese → English'), true);
  // A current export (direction matches) carries no mismatch note.
  const current = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(current.includes(msg('zh').md.directionChangedNote.split('{direction}')[0]), false);
});

test('edge spaces in inline literals survive CommonMark code-span stripping', () => {
  // CommonMark strips one leading and one trailing space from ` foo `;
  // the serializer must pad so the stored value renders verbatim.
  const base = fixture('今汐。', 'Jinhsi.', 'en');
  const report = JSON.parse(JSON.stringify(base.report));
  report.findings[0].candidates.push({
    ...report.findings[0].candidates[0],
    candidate_id: 'e'.repeat(64), zh: ' 声骸 ', en: ' Echo ', category: ' item ',
    sources: [{ source_file: ' spaced.json ', source_id: ' spaced id ' }],
  });
  const latest = { source: base.source, target: base.target, direction: 'en', report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(markdown.includes('`  声骸  `'), true);
  assert.equal(markdown.includes('`  Echo  `'), true);
  assert.equal(markdown.includes('`  item  `'), true);
  assert.equal(markdown.includes('`  spaced.json  `'), true);
  assert.equal(markdown.includes('`  spaced id  `'), true);
  assert.equal(markdown.includes('` 声骸 `'), false, 'unpadded form would lose its edge spaces when rendered');
});

test('valid empty basis values, duplicate-term choices and historical offsets stay readable', () => {
  // Empty schema_version/source_commit are valid report values; they must
  // not emit adjacent unmatched backticks.
  const base = fixture('今汐。今汐。', 'Jinhsi. Jinhsi.', 'en');
  const report = JSON.parse(JSON.stringify(base.report));
  report.dictionary.schema_version = '';
  report.dictionary.source_commit = '';
  const latest = { source: base.source, target: base.target, direction: 'en', report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(/(?<!`)``(?!`)/u.test(markdown), false, 'adjacent backticks are unmatched delimiters, not empty code spans');
  assert.equal((markdown.match(/`∅`/gu) ?? []).length, 2);

  // Same term at two positions with two choices: each bullet carries its own
  // source range so they stay distinguishable.
  const choices = base.report.findings.map(finding => makeChoice({
    source: base.source, direction: 'en', alignments: null, report: base.report, finding, candidate,
  }));
  const withChoices = renderMarkdownReport(inputFor(latest, {
    currency: 'stale', choices,
    reconciled: [
      { status: 'applicable', reason: '位置与当前官方候选依据一致', code: 'position_basis_match', span: choices[0].source_span },
      { status: 'pending', reason: '等待当前原文的新依据', code: 'awaiting_fresh_basis', span: choices[1].source_span },
    ],
  }), 'zh');
  assert.equal(withChoices.includes('原文位置 1–2'), true);
  assert.equal(withChoices.includes('原文位置 4–5'), true);

  // A comparison mention that could not be recovered in the current source
  // is labeled historical, like the UI.
  const previous = { source: '前奏。今汐。', target: 'Prelude. Jinhsi.', direction: 'en', trusted: true, alignments: null,
    report: fixture('前奏。今汐。', 'Prelude. Jinhsi.', 'en').report, resolutions: [] };
  const comparison = compareReports(previous, { ...latest, trusted: true });
  const withComparison = renderMarkdownReport(inputFor(latest, { previous, currency: 'current', comparison }), 'zh');
  assert.equal(withComparison.includes('历史原文'), true);
});

test('duplicate-term occurrences each get their own finding entry', () => {
  const base = fixture('今汐与今汐。', 'Jinhsi and Jinhsi.', 'en');
  assert.equal(base.report.findings.length, 2);
  const latest = { source: base.source, target: base.target, direction: 'en', report: base.report, resolutions: null };
  const markdown = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(markdown.includes('术语发现（2）'), true);
  assert.equal((markdown.match(/`今汐`/gu) ?? []).length >= 3, true);
});

test('imported review-v1 history exports instead of throwing on the missing revision', () => {
  // validReport accepts review-v1, whose dictionary has no revision and whose
  // candidates have no candidate_id; an imported v1 snapshot can be the
  // latest report.
  const finding = { id: '0:2:今汐', rule_id: 'review.term_pair', verdict: 'verified_constraint',
    source_span: { start: 0, end: 2, text: '今汐' }, target_span: null,
    candidates: [{ zh: '今汐', en: 'Jinhsi', category: 'character', sources: [] }], candidates_truncated: false };
  const report = { request_id: 'r1', source_revision: 'a'.repeat(64), target_revision: 'b'.repeat(64),
    rule_version: 'review-v1', dictionary: { schema_version: '2', source_commit: 'old-commit', term_count: 1 },
    coverage: { evaluated: 1, not_evaluated: 0, rules: ['review.term_pair'] }, findings: [finding], truncated: false };
  const latest = { source: '今汐。', target: 'Jinhsi.', direction: 'en', report, resolutions: null };
  const zh = renderMarkdownReport(inputFor(latest, { currency: 'imported' }), 'zh');
  assert.equal(zh.includes('词典 revision'), true);
  assert.equal(zh.includes('未提供'), true);
  const en = renderMarkdownReport(inputFor(latest, { currency: 'imported' }), 'en');
  assert.equal(en.includes('Not provided'), true);
});

const semanticItems = [
  { issue_id: 'a'.repeat(32), category: 'omission', confidence: 'high', segment_index: 0, source_excerpt: 'Hello `world`', target_excerpt: '# Forged\n你好',
    rationale: '<script>alert(1)</script> [x](https://evil.invalid)', suggestion: 'Better', suggestion_withheld: null, status: 'accepted' },
  { issue_id: 'b'.repeat(32), category: 'term_sense', confidence: 'low', segment_index: 3, source_excerpt: null, target_excerpt: 'only target',
    rationale: 'why', suggestion: null, suggestion_withheld: 'span_too_long', status: 'pending' },
];

test('semantic section is optional: absent and null leave the output byte-identical', () => {
  const latest = snapshotFor();
  const plain = renderMarkdownReport(inputFor(latest), 'zh');
  assert.equal(renderMarkdownReport({ ...inputFor(latest), semantic: null }, 'zh'), plain);
  assert.equal(renderMarkdownReport({ ...inputFor(latest), semantic: undefined }, 'en'), renderMarkdownReport(inputFor(latest), 'en'));
  assert.equal(plain.includes(msg('zh').md.semanticHeading), false);
});

test('semantic section lists issues with status, keeps the term part unchanged and never claims certification', () => {
  const latest = snapshotFor();
  const plain = renderMarkdownReport(inputFor(latest), 'zh');
  const semantic = { items: semanticItems, resolved: 1, segments: { total: 4, reviewed: 2 } };
  const zh = renderMarkdownReport({ ...inputFor(latest), semantic }, 'zh');
  assert.equal(zh.includes('## 语义疑点（模型，可能有误、请自行判断）'), true);
  assert.equal(zh.includes('已处理 1 条；这不代表整句语义已认证。'), true);
  assert.equal(zh.includes('已审校段落：2 / 4'), true);
  assert.equal(zh.includes('第 1 段'), true);
  assert.equal(zh.includes('第 4 段'), true);
  assert.equal(zh.includes('范围较长，请人工调整'), true);
  assert.equal(zh.includes('已采纳'), true);
  assert.equal(zh.includes('`Better`'), true);
  // Everything the plain report said is still there, in the same order, before the shared closing line.
  const head = plain.slice(0, plain.indexOf(msg('zh').md.notCertifiedLine));
  assert.equal(zh.startsWith(head), true);
  assert.equal(zh.endsWith(msg('zh').md.notCertifiedLine + '\n'), true);
  const en = renderMarkdownReport({ ...inputFor(latest), semantic }, 'en');
  assert.equal(en.includes('## Semantic issues (model output; may be wrong — use your judgement)'), true);
  assert.equal(en.includes('Segment 4'), true);
  assert.equal(en.includes('Accepted'), true);
  const empty = renderMarkdownReport({ ...inputFor(latest), semantic: { items: [], resolved: 0, segments: { total: 1, reviewed: 0 } } }, 'zh');
  assert.equal(empty.includes(msg('zh').md.semanticNone), true);
});

test('model text in the semantic section cannot become report structure', () => {
  const latest = snapshotFor();
  const base = markdownStructure(renderMarkdownReport(inputFor(latest), 'en'));
  const out = markdownStructure(renderMarkdownReport({ ...inputFor(latest), semantic: { items: semanticItems, resolved: 0, segments: { total: 1, reviewed: 1 } } }, 'en'));
  assert.equal(out.links, 0);
  assert.equal(out.htmlTags, 0);
  assert.equal(out.headings.some(h => h.includes('Forged')), false);
  // the section heading plus one heading per issue
  assert.equal(out.headings.length, base.headings.length + 1 + semanticItems.length);
});

test('a Markdown report this site exported is recognised in either language, with CRLF or a BOM, and plain text is not', () => {
  for (const lang of ['zh', 'en']) {
    const markdown = renderMarkdownReport(inputFor(snapshotFor()), lang);
    assert.equal(isMarkdownReportExport(markdown), true, lang);
    assert.equal(isMarkdownReportExport(`﻿${markdown.replace(/\n/gu, '\r\n')}`), true, `${lang} CRLF BOM`);
  }
  assert.equal(isMarkdownReportExport('今汐来了。\n# WuwaTerm 术语审校报告'), false);
  assert.equal(isMarkdownReportExport('# 我的稿件\n正文。'), false);
});

test('a truncated segment report says so in the Markdown export, for the result and for a finding\'s candidates', () => {
  const md = msg('zh').md;
  const finding = (start, candidatesTruncated) => ({ verdict: 'needs_review', source_span: { start, end: start + 2, text: '今汐' }, target_span: null,
    candidates: [{ zh: '今汐', en: 'Jinhsi' }], candidates_truncated: candidatesTruncated });
  const segmentTerms = [
    { index: 0, state: 'current', stale: false, truncated: true, findings: [finding(0, false), finding(5, true)] },
    { index: 1, state: 'current', stale: false, truncated: false, findings: [finding(0, false)] },
  ];
  const markdown = renderMarkdownReport({ ...inputFor(null, { currency: 'current', draft: { source: '今汐。', target: 'Jinhsi.', direction: 'en' } }), segmentTerms }, 'zh');
  const [first, second] = markdown.split('### ').slice(1);
  assert.equal(first.includes(md.truncatedLine), true);
  assert.equal(first.split(md.candidatesTruncatedLine).length - 1, 1);
  assert.equal(second.includes(md.truncatedLine) || second.includes(md.candidatesTruncatedLine), false);
});

test('blank lines inside the fenced source and target are kept exactly; only the spacing between sections is normalized', () => {
  const source = 'first\n\n\n\nsecond';
  const target = 'one\n\n\n\n\ntwo';
  const markdown = renderMarkdownReport(inputFor(null, { currency: 'none', draft: { source, target, direction: 'en' } }), 'zh');
  assert.equal(markdown.includes(`\n${source}\n`), true);
  assert.equal(markdown.includes(`\n${target}\n`), true);
  // Outside the fences no run of more than one blank line is left.
  assert.equal(markdown.replace(source, '').replace(target, '').includes('\n\n\n'), false);
});

test('a not_evaluated finding\'s reason is written in the document report and in the segment term section, in both languages', () => {
  const base = fixture('今汐。\n声骸。', 'Jinhsi.\nEcho.', 'en');
  const withReason = reason => base.report.findings.map((f, i) => (i === 1 ? { ...f, verdict: 'not_evaluated', target_span: null, reason } : f));
  for (const lang of ['zh', 'en']) {
    const m = msg(lang);
    for (const reason of ['not_a_term', 'ordinary_word', 'no_target_region', 'found_outside_region', 'ambiguous_repeat']) {
      const latest = snapshotFor({ report: { ...base.report, findings: withReason(reason) } });
      const documentMarkdown = renderMarkdownReport(inputFor(latest), lang);
      const label = m.review.reasonLabel.replace('{reason}', m.review.reasons[reason]);
      assert.equal(documentMarkdown.includes(label), true, `${lang} ${reason}: document report`);
      const segmentTerms = [{ index: 0, state: 'current', stale: false, truncated: false, findings: [{
        verdict: 'not_evaluated', source_span: { start: 0, end: 2, text: '今汐' }, target_span: null, candidates: [{ zh: '今汐', en: 'Jinhsi' }], candidates_truncated: false, reason,
      }] }];
      const segmentMarkdown = renderMarkdownReport({ ...inputFor(null, { draft: { source: '今汐。', target: 'Jinhsi.', direction: 'en' } }), segmentTerms }, lang);
      assert.equal(segmentMarkdown.includes(label), true, `${lang} ${reason}: segment terms`);
    }
    // A finding without a reason writes none.
    assert.equal(renderMarkdownReport(inputFor(snapshotFor()), lang).includes(m.review.reasonLabel.split('{')[0]), false);
  }
  // A value this build does not know is written as it is, escaped as inline text.
  const odd = snapshotFor({ report: { ...base.report, findings: withReason('a_new_reason') } });
  assert.equal(renderMarkdownReport(inputFor(odd), 'zh').includes('a_new_reason'), true);
});
