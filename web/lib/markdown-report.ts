import { categoryLabel, labelJoiner } from './dictionary-labels.ts';
import { fill, msg, summaryHeadline, summarySentence } from './messages.ts';
import type { UiLanguage } from './ui-language';
import { compactScalarContext } from './review-navigation.js';
import { summarizeReviewParts } from './review-report.js';

// Every user-derived string (source, translation, terms, categories, source
// records, excerpts, basis strings) is rendered inside a code span or a code
// fence, so it can never become report structure, active HTML or a link.
// Fences grow longer than the longest backtick run inside the content, so a
// user cannot close a block. Structural lines are emitted only by this file.

export type MarkdownSpan = { start: number; end: number; text: string };
export type MarkdownCandidate = { candidate_id: string; zh: string; en: string; category: string; sources: { source_file: string; source_id: string }[] };
export type MarkdownFinding = { id: string; rule_id: string; verdict: string; source_span: MarkdownSpan; target_span: MarkdownSpan | null; candidates: MarkdownCandidate[]; candidates_truncated: boolean; reason?: string };
export type MarkdownReport = {
  request_id: string; source_revision: string; target_revision: string; rule_version: string;
  dictionary: { schema_version: string | null; source_commit: string | null; term_count: number; revision?: string };
  coverage: { evaluated: number; not_evaluated: number; rules: string[] };
  findings: MarkdownFinding[]; truncated: boolean;
};
export type MarkdownSnapshot = { source: string; target: string; direction: 'en' | 'zh'; report: MarkdownReport; resolutions: { mention_id: string; choice: string; candidate_id?: string }[] | null };
export type MarkdownChoice = { source: string; direction: string; source_span: MarkdownSpan; choice: string; candidate: { candidate_id: string; zh: string; en: string; category: string } | null; basis: { rule_version: string; dictionary: { revision: string; source_commit: string | null } } };
export type MarkdownReconciled = { status: string; reason: string; code?: string; span?: MarkdownSpan | null };
export type MarkdownComparisonItem = { label: string; reason: string; code?: string; mention: { text: string; start: number; historical: boolean } };
export type MarkdownComparison = { new: MarkdownComparisonItem[]; resolved: MarkdownComparisonItem[]; pending: MarkdownComparisonItem[]; incomparable: MarkdownComparisonItem[] };
export type MarkdownSemanticItem = {
  issue_id: string; category: string; confidence: string; segment_index: number | null;
  source_excerpt: string | null; target_excerpt: string | null; rationale: string;
  suggestion: string | null; suggestion_withheld: string | null; status: string;
};
export type MarkdownSemantic = { items: MarkdownSemanticItem[]; resolved: number; segments: { total: number; reviewed: number } };
// `state` (long-mode term review, manuscript v3): current, saved (restored, not yet confirmed with the live basis) or
// stale (re-check pending); without it, `stale` alone decides the label.
// `truncated` (the segment result left findings out) and `candidates_truncated` (a finding left candidates out) are rendered
// with the same lines as the document report's.
export type MarkdownSegmentTerms = { index: number; state?: 'pending' | 'saved' | 'current' | 'stale'; stale: boolean; truncated?: boolean; findings: { verdict: string; source_span: MarkdownSpan; target_span: MarkdownSpan | null; candidates: { zh: string; en: string }[]; candidates_truncated?: boolean; reason?: string }[] };
export type MarkdownCurrency = 'current' | 'stale' | 'imported' | 'none';

export type MarkdownReportInput = {
  draft: { source: string; target: string; direction: 'en' | 'zh' };
  latest: MarkdownSnapshot | null;
  previous: MarkdownSnapshot | null;
  currency: MarkdownCurrency;
  choices: MarkdownChoice[];
  reconciled: MarkdownReconciled[];
  comparison: MarkdownComparison | null;
  semantic?: MarkdownSemantic | null;
  segmentTerms?: MarkdownSegmentTerms[] | null;
};

function backtickRun(text: string): number {
  let max = 0;
  for (const match of text.matchAll(/`+/gu)) max = Math.max(max, match[0].length);
  return max;
}

/** Inline literal: single-line user text inside a code span that no content can break out of. */
function inline(text: string): string {
  // Markdown normalizes LF, CRLF and a standalone CR to line breaks before
  // inline parsing, so every line-ending form must be flattened first.
  const flat = text.replace(/\r\n|\r|\n/gu, '⏎');
  // Two adjacent backticks are unmatched delimiters in CommonMark, not an
  // empty code span; a valid report may carry empty strings (schema_version,
  // source_commit), so render emptiness with the same visible marker class
  // as flattened newlines.
  if (flat === '') return '`∅`';
  const run = backtickRun(flat);
  // CommonMark strips one leading and one trailing space from code-span
  // content that has both but is not all spaces; pad such values so the
  // stored text survives verbatim.
  const allSpace = flat.trim() === '';
  const edgeSpace = !allSpace && (flat.startsWith(' ') || flat.endsWith(' '));
  if (run === 0 && !edgeSpace) return '`' + flat + '`';
  const delimiter = '`'.repeat(run + 1);
  return delimiter + ' ' + flat + ' ' + delimiter;
}

/** Block literal: user text (possibly multi-line) inside an unclosable fence. */
function block(text: string): string[] {
  const fence = '`'.repeat(Math.max(3, backtickRun(text) + 1));
  return [fence, text, fence];
}

function bullets(lines: string[]): string[] {
  return lines.filter(Boolean).map(line => '- ' + line);
}

/** Localized "label (n)" suffix: fullwidth for zh, ASCII for en. */
function counted(label: string, count: number, lang: UiLanguage): string {
  return lang === 'zh' ? `${label}（${count}）` : `${label} (${count})`;
}

/** Localized label-value separators. */
function colon(lang: UiLanguage): string {
  return lang === 'zh' ? '：' : ': ';
}
function semicolon(lang: UiLanguage): string {
  return lang === 'zh' ? '；' : '; ';
}

// Report titles this site has used before: an old export is still a report, not a manuscript.
const RETIRED_TITLES = ['WuwaTerm 术语审校报告', 'WuwaTerm terminology review report'];

/**
 * Whether a text file is a Markdown report this site exported (its first line is the report title in either language). A report
 * export is not a manuscript and not a backup (Finding 2026-10-06), so it is never imported as source text.
 */
export function isMarkdownReportExport(text: string): boolean {
  const first = text.replace(/^\uFEFF/u, '').split(/\r?\n/u, 1)[0] ?? '';
  return [msg('zh').md.title, msg('en').md.title, ...RETIRED_TITLES].some(title => first === '# ' + title);
}

export function renderMarkdownReport(input: MarkdownReportInput, lang: UiLanguage): string {
  const m = msg(lang);
  const md = m.md;
  // A not_evaluated finding's reason, in words; a value this build does not know is written as it is.
  const reasonText = (reason: string) => fill(m.review.reasonLabel, { reason: (m.review.reasons as Record<string, string>)[reason] ?? inline(reason) });
  const out: string[] = [];
  const heading = (depth: number, text: string) => out.push('#'.repeat(depth) + ' ' + text, '');
  const paragraph = (text: string) => out.push(text, '');

  out.push('# ' + md.title, '');

  const report = input.latest?.report ?? null;
  const parts = summarizeReviewParts(report);

  heading(2, md.currencyHeading);
  paragraph(input.currency === 'current' ? md.currencyCurrent : input.currency === 'stale' ? md.currencyStale
    : input.currency === 'imported' ? md.currencyImported : md.noReportLine);

  // The direction line comes from the report itself whenever one exists;
  // a draft whose direction was edited after the check must not be stitched
  // onto the older report, so a mismatch is stated explicitly.
  if (input.latest) {
    paragraph(md.reportDirectionLabel + colon(lang) + (input.latest.direction === 'en' ? md.directionToEn : md.directionToZh));
    if (input.draft.direction !== input.latest.direction) {
      paragraph(fill(md.directionChangedNote, { direction: input.draft.direction === 'en' ? md.directionToEn : md.directionToZh }));
    }
  } else {
    paragraph(md.directionLabel + colon(lang) + (input.draft.direction === 'en' ? md.directionToEn : md.directionToZh));
  }

  heading(2, md.sourceHeading);
  out.push(...block(input.draft.source), '');
  heading(2, md.targetHeading);
  out.push(...block(input.draft.target), '');

  if (report && input.latest && parts) {
    heading(2, md.summaryHeading);
    paragraph(summaryHeadline(parts, lang) + colon(lang) + summarySentence(parts, lang));

    heading(2, md.basisHeading);
    out.push(...bullets([
      md.ruleLabel + colon(lang) + inline(report.rule_version),
      // Imported review-v1 reports have no dictionary revision; keep the
      // export working and mark it as not provided.
      md.revisionLabel + colon(lang) + inline(report.dictionary.revision ?? md.notProvided),
      md.commitLabel + colon(lang) + inline(report.dictionary.source_commit ?? md.notProvided),
      md.schemaLabel + colon(lang) + inline(report.dictionary.schema_version ?? md.notProvided),
      md.termCountLabel + colon(lang) + report.dictionary.term_count,
      md.requestIdLabel + colon(lang) + inline(report.request_id),
      md.sourceRevisionLabel + colon(lang) + inline(report.source_revision),
      md.targetRevisionLabel + colon(lang) + inline(report.target_revision),
    ]), '');

    heading(2, md.coverageHeading);
    out.push(...bullets([
      md.evaluatedLabel + colon(lang) + report.coverage.evaluated,
      md.notEvaluatedLabel + colon(lang) + report.coverage.not_evaluated,
      md.rulesLabel + colon(lang) + (report.coverage.rules.length ? report.coverage.rules.map(rule => inline(rule)).join(' · ') : md.notProvided),
    ]), '');
    if (parts.zeroCoverage) paragraph(md.zeroCoverageLine);
    if (report.truncated) paragraph(md.truncatedLine);

    heading(2, counted(md.findingsHeading, report.findings.length, lang));
    if (report.findings.length === 0) paragraph(md.zeroFindingsLine);
    report.findings.forEach((finding, index) => {
      const verdict = (msg(lang).review.verdicts as Record<string, string>)[finding.verdict] ?? finding.verdict;
      out.push('### ' + (index + 1) + '. ' + verdict + ' · ' + inline(finding.source_span.text), '');
      out.push(...bullets([
        fill(md.spanLabel, { start: finding.source_span.start + 1, end: finding.source_span.end })
          + ' · ' + md.ruleLabelShort + colon(lang) + inline(finding.rule_id),
        finding.target_span
          ? fill(md.targetSpanLabel, { start: finding.target_span.start + 1, end: finding.target_span.end }) + colon(lang) + inline(finding.target_span.text)
          : md.noTargetSpan,
      ]), '');
      const context = compactScalarContext(input.latest!.source, finding.source_span);
      if (context) {
        out.push(md.excerptLabel + colon(lang), ...block((context.clippedBefore ? '…' : '') + context.before + context.hit + context.after + (context.clippedAfter ? '…' : '')), '');
      } else {
        paragraph(md.excerptLabel + colon(lang) + md.excerptMissing);
      }
      paragraph(counted(md.candidatesHeading, finding.candidates.length, lang));
      if (!finding.candidates.length) paragraph(md.noCandidates);
      for (const candidate of finding.candidates) {
        out.push('- ' + inline(candidate.zh) + ' / ' + inline(candidate.en) + ' · ' + m.terms.category + labelJoiner(lang) + inline(categoryLabel(lang, candidate.category)));
        out.push('  - ' + md.sourceRecordsLabel + colon(lang) + (candidate.sources.length
          ? candidate.sources.map(item => inline(item.source_file) + ' · ' + inline(item.source_id)).join(semicolon(lang))
          : md.notProvided));
      }
      if (finding.candidates_truncated) paragraph(md.candidatesTruncatedLine);
      if (finding.reason) paragraph(reasonText(finding.reason));
      out.push('');
    });

    heading(2, md.decisionsHeading);
    const resolutions = input.latest.resolutions ?? [];
    if (!resolutions.length) paragraph(md.noDecisions);
    else out.push(...bullets(resolutions.map(resolution => {
      const findingIndex = report.findings.findIndex(finding => finding.id === resolution.mention_id);
      const where = findingIndex >= 0 ? ' #' + (findingIndex + 1) : '';
      return (resolution.choice === 'not_a_term' ? md.decisionNotTerm : md.decisionOfficial) + where
        + (resolution.choice === 'official_pair' && resolution.candidate_id ? ' · ' + inline(resolution.candidate_id) : '');
    })), '');
  }

  heading(2, counted(md.choicesHeading, input.choices.length, lang));
  if (!input.choices.length) paragraph(md.noChoices);
  else out.push(...bullets(input.choices.map((choice, index) => {
    const status = input.reconciled[index]?.status === 'applicable' ? md.choiceApplicable : md.choicePending;
    const reason = input.reconciled[index]
      ? ((msg(lang).choiceReasons as Record<string, string>)[input.reconciled[index].code ?? ''] ?? input.reconciled[index].reason)
      : '';
    const pair = choice.candidate
      ? inline(choice.candidate.zh) + ' / ' + inline(choice.candidate.en)
      : msg(lang).review.notTerm;
    // The same term text can carry several per-occurrence choices; identify
    // each by its source range, preferring the reconciled current span.
    const span = input.reconciled[index]?.span ?? choice.source_span;
    const occurrence = fill(md.spanLabel, { start: span.start + 1, end: span.end });
    return inline(choice.source_span.text) + ' · ' + occurrence + ' · ' + pair + ' · ' + status + (reason ? ' · ' + reason : '');
  })), '');
  if (input.choices.length) {
    out.push(...bullets(input.choices.map(choice => fill(md.basisLine, {
      rule: inline(choice.basis.rule_version),
      rev: inline(choice.basis.dictionary.revision),
      commit: inline(choice.basis.dictionary.source_commit ?? md.notProvided),
    }))), '');
  }

  heading(2, md.comparisonHeading);
  if (!input.latest) paragraph(md.comparisonNone);
  else if (!input.previous) paragraph(md.comparisonSingle);
  else if (input.comparison) {
    const groups: [keyof MarkdownComparison, string][] = [
      ['new', msg(lang).review.comparisonNew],
      ['resolved', msg(lang).review.comparisonResolved],
      ['pending', msg(lang).review.comparisonPending],
      ['incomparable', msg(lang).review.comparisonIncomparable],
    ];
    for (const [key, label] of groups) {
      const items = input.comparison[key];
      if (!items.length) continue;
      heading(3, counted(label, items.length, lang));
      out.push(...bullets(items.map(item => {
        // A historical offset points into the OLD report's source, not the
        // current manuscript; label it exactly like the UI does.
        const template = item.mention.historical ? msg(lang).review.comparisonMentionHistorical : msg(lang).review.comparisonMention;
        const [before, after] = template.split('{text}');
        return before + inline(item.mention.text) + fill(after, { n: item.mention.start + 1 }) + colon(lang)
          + ((msg(lang).comparisonReasons as Record<string, string>)[item.code ?? ''] ?? item.reason);
      })), '');
    }
  }

  if (input.segmentTerms && input.segmentTerms.length) {
    heading(2, fill(md.segmentTermsHeading, { n: input.segmentTerms.length }));
    paragraph(md.segmentTermsNote);
    for (const segment of input.segmentTerms) {
      const mark = segment.state === 'saved' ? md.segmentTermsSaved : segment.stale ? md.segmentTermsStale : '';
      out.push('### ' + fill(md.segmentTermsLabel, { n: segment.index + 1 }) + (mark ? ' · ' + mark : ''), '');
      if (segment.truncated) paragraph(md.truncatedLine);
      if (!segment.findings.length) { paragraph(md.segmentTermsNone); continue; }
      out.push(...bullets(segment.findings.map(finding => ((msg(lang).review.verdicts as Record<string, string>)[finding.verdict] ?? finding.verdict)
        + ' · ' + inline(finding.source_span.text) + ' · ' + fill(md.spanLabel, { start: finding.source_span.start + 1, end: finding.source_span.end })
        + (finding.target_span ? ' · ' + fill(md.targetSpanLabel, { start: finding.target_span.start + 1, end: finding.target_span.end }) + colon(lang) + inline(finding.target_span.text) : ' · ' + md.noTargetSpan)
        + (finding.candidates.length ? ' · ' + finding.candidates.map(c => inline(c.zh) + ' / ' + inline(c.en)).join(semicolon(lang)) : '')
        + (finding.candidates_truncated ? ' · ' + md.candidatesTruncatedLine : '')
        + (finding.reason ? ' · ' + reasonText(finding.reason) : ''))), '');
    }
  }
  if (input.semantic) {
    const semantic = input.semantic;
    heading(2, md.semanticHeading);
    paragraph(fill(md.semanticCoverage, { reviewed: semantic.segments.reviewed, total: semantic.segments.total }));
    paragraph(fill(md.semanticResolved, { n: semantic.resolved }));
    if (!semantic.items.length) paragraph(md.semanticNone);
    semantic.items.forEach((item, index) => {
      const where = item.segment_index === null ? '' : fill(md.semanticSegment, { n: item.segment_index + 1 }) + ' · ';
      out.push('### ' + (index + 1) + '. ' + where + (md.semanticCategories[item.category] ?? inline(item.category)), '');
      out.push(...bullets([
        md.semanticConfidenceLabel + colon(lang) + (md.semanticConfidences[item.confidence] ?? inline(item.confidence)),
        item.source_excerpt === null ? '' : md.semanticSourceLabel + colon(lang) + inline(item.source_excerpt),
        item.target_excerpt === null ? '' : md.semanticTargetLabel + colon(lang) + inline(item.target_excerpt),
        md.semanticRationaleLabel + colon(lang) + inline(item.rationale),
        md.semanticSuggestionLabel + colon(lang) + (item.suggestion !== null ? inline(item.suggestion)
          : item.suggestion_withheld !== null ? md.semanticWithheld : md.semanticNoSuggestion),
        md.semanticStatusLabel + colon(lang) + (md.semanticStatuses[item.status] ?? inline(item.status)),
      ]), '');
    });
  }

  // Only the structural spacing is normalized: runs of empty entries between sections become one blank line. A fenced block's
  // text is a single entry and keeps its blank lines exactly, so the report stays a snapshot of the manuscript.
  const lines: string[] = [];
  for (const entry of out) if (!(entry === '' && lines.at(-1) === '')) lines.push(entry);
  return lines.join('\n').trimEnd() + '\n';
}

/**
 * Structural probe for tests: counts markdown structure that appears OUTSIDE
 * code regions. The serializer emits every heading itself and never emits a
 * link or a raw HTML tag, so any surplus here means user text escaped.
 */
export function markdownStructure(markdown: string): { headings: string[]; links: number; htmlTags: number } {
  const headings: string[] = [];
  let links = 0;
  let htmlTags = 0;
  let fenceLength = 0;
  for (const line of markdown.split('\n')) {
    const fence = /^(`{3,})\s*$/u.exec(line);
    if (fence) {
      if (fenceLength === 0) fenceLength = fence[1].length;
      else if (fence[1].length >= fenceLength) fenceLength = 0;
      continue;
    }
    if (fenceLength > 0) continue;
    const outsideCode = line.replace(/`{2,} .*? `{2,}/gu, '').replace(/`[^`]*`/gu, '');
    const heading = /^#{1,6} (.*)$/u.exec(outsideCode);
    if (heading) headings.push(heading[1]);
    links += (outsideCode.match(/\]\(/gu) ?? []).length;
    htmlTags += (outsideCode.match(/<[a-zA-Z!/]/gu) ?? []).length;
  }
  return { headings, links, htmlTags };
}
