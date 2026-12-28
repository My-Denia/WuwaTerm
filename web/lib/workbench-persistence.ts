import { semanticExportItems, semanticIssuesResolved, semanticTextsWithinBudget } from './semantic-run.js';
import { exportSegments, isLong, segmentInputs } from './long-review.ts';
import { SEMANTIC_REVIEW_VERSION, verifySemanticReviewIdentity } from './semantic-review.js';
import { addSegmentResult, emptySemantic, historySnapshot, issueStatus, placeSemanticResult } from './semantic-state.js';
import { revisionOf } from './review-report.js';
import type { Decision, Direction, Draft, LongCtx, LongState, ScalarOffset, SegmentIndex, SemanticReport, SemanticState, SessionBasis } from './workbench-model';

const uid = () => (typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);
export const longExportRows = (long: LongState, ctx: LongCtx) => exportSegments(long, ctx);

// ---- manuscript and export helpers (used by the review workbench) ----

type HistorySnap = { source: string; target: string; direction: Direction; segments: { segment_index: SegmentIndex; source_start: ScalarOffset; source_end: ScalarOffset; target_start: ScalarOffset; target_end: ScalarOffset; report: SemanticReport }[] };
type WorkfileV2 = { source: string; target: string; direction: Direction; semantic_decisions?: Decision[]; semantic_texts?: { revision: string; text: string }[]; semantic_history?: HistorySnap[] };

/**
 * Semantic state from an imported v2 manuscript. Decisions and verified old
 * texts are kept as they are; the newest history snapshot, when it was taken
 * of exactly these texts, comes back as untrusted reference results.
 */
export async function semanticFromWorkfile(parsed: WorkfileV2, draft: Draft): Promise<SemanticState> {
  if (!parsed.semantic_decisions?.length && !parsed.semantic_history?.length && !parsed.semantic_texts?.length) {
    return emptySemantic() as SemanticState;
  }
  // The texts the manuscript was saved with come first (newest): a decision made on them needs them for the re-review
  // merge once the text is edited. The writer leaves out texts equal to the current ones, so an unchanged save is unchanged.
  const [savedSource, savedTarget] = await Promise.all([revisionOf(parsed.source), revisionOf(parsed.target)]);
  const texts: { revision: string; text: string }[] = [{ revision: savedSource, text: parsed.source }];
  if (savedTarget !== savedSource) texts.push({ revision: savedTarget, text: parsed.target });
  for (const entry of parsed.semantic_texts ?? []) {
    if (!texts.some(t => t.revision === entry.revision) && await revisionOf(entry.text) === entry.revision) texts.push({ revision: entry.revision, text: entry.text });
  }
  const semanticHistory = parsed.semantic_history ?? [];
  let state: SemanticState = { ...(emptySemantic() as SemanticState), decisions: [...(parsed.semantic_decisions ?? [])], texts, history: [...semanticHistory] };
  const last = semanticHistory.at(-1);
  if (!last || last.source !== parsed.source || last.target !== parsed.target || last.direction !== parsed.direction) return state;
  const doc = { source: last.source, target: last.target, sourceRevision: savedSource, targetRevision: savedTarget };
  const windows = new Map(segmentInputs(draft).items.map(item => [item.range.source_start, item]));
  for (const seg of last.segments) {
    // Some older files store the ordinal at request time. Exact live
    // ranges in the verified snapshot decide which passage can display it.
    const item = windows.get(seg.source_start);
    if (!item || item.range.source_end !== seg.source_end || item.range.target_start !== seg.target_start
      || item.range.target_end !== seg.target_end || seg.report.status !== 'complete'
      || !await verifySemanticReviewIdentity(seg.report, item.sourceCore, item.targetCore)) continue;
    const placement = placeSemanticResult({
      id: uid(), sentDoc: draft, current: draft, pair: item.pair, sentSource: item.sourceCore,
      sentTarget: item.targetCore, report: seg.report, imported: true, doc: seg.report.issues.length ? doc : null,
    });
    if (placement) state = addSegmentResult(state, placement.result, placement.placed) as SemanticState;
  }
  return state;
}

/** The v2 parts of a manuscript body; the body is returned unchanged when there is no semantic data (written as v1). */
export function semanticWorkfileParts<T extends { source: string; target: string; direction: 'en' | 'zh' }>(base: T, semantic: SemanticState, draft: Draft): T {
  const snapshot = historySnapshot(draft, semantic.results);
  const history = [...semantic.history] as HistorySnap[];
  const last = history.at(-1);
  const sameText = last && last.direction === base.direction && last.source === base.source && last.target === base.target;
  if (snapshot) {
    if (!sameText || JSON.stringify(last.segments) !== JSON.stringify(snapshot.segments)) history.push(snapshot);
  } else if (sameText && last.segments.length && semantic.results.length) {
    // Deleted then pasted identical text must not resurrect a now-invalid reference on the next open.
    history.push({ source: base.source, target: base.target, direction: base.direction, segments: [] });
  }
  if (history.length > 2) history.shift();
  if (!semantic.decisions.length && !history.length) return base;
  const payload = { ...base, semantic_decisions: semantic.decisions, semantic_texts: [] as { revision: string; text: string }[], semantic_history: history };
  try {
    const { texts } = semanticTextsWithinBudget({ payload, candidates: semantic.texts, currentTexts: { source: base.source, target: base.target } }) as { texts: { revision: string; text: string }[] };
    return { ...payload, semantic_texts: texts };
  } catch { return payload; }
}

/**
 * Export parts: the long manuscript's segment term reports and the semantic issue rows with their handling status;
 * never a sentence-meaning certification. A segment term report is the live response when it was obtained in this
 * session, else the report rebuilt from the saved record (SPEC "Compact term result": request_id null, no sources).
 */
export function semanticExport(draft: Draft, semantic: SemanticState, basis: SessionBasis, features: readonly string[] | null = []) {
  const segments = isLong(draft) ? longExportRows(semantic.long, { draft, basis, features }) : [];
  const terms = segments.length ? {
    segment_term_reports: segments.map(({ index, stale, source_start, source_end, target_start, target_end, report }) => ({ segment: index + 1, stale, source_start, source_end, target_start, target_end, report })),
  } : {};
  const markdownTerms = segments.length ? segments.map(({ index, state, stale, truncated, findings }) => ({ index, state, stale, truncated, findings })) : null;
  if (!semantic.placed.length && !semantic.decisions.length) return { result: terms, markdown: null, segmentTerms: markdownTerms };
  // Keyed by occurrence (the placed issue), not by issue id: two identical
  // segments report the same id for different places with different statuses.
  const statuses = new Map<string, string>();
  const items = semantic.placed.map(p => {
    const status = (issueStatus(semantic, p) as { status: string }).status;
    statuses.set(p.id, status);
    return semanticExportItems({ issues: [{ ...p.issue, stale: p.stale }], statuses: new Map([[p.issue.id, status]]) })[0];
  });
  const resolved = semanticIssuesResolved(statuses) as number;
  const readyPairs = segmentInputs(draft).items.map(item => item.pair).filter(p => p.status === 'ready');
  const reviewed = readyPairs.filter(p => semantic.results.some(r => r.region.source.start === p.source.core_start && r.region.target.start === p.target.core_start
    && r.region.source.end === p.source.core_end && r.region.target.end === p.target.core_end)).length;
  return {
    result: { ...terms, semantic_review: { review_version: SEMANTIC_REVIEW_VERSION, origin: 'model', items }, semantic_issues_resolved: resolved },
    markdown: { items, resolved, segments: { total: readyPairs.length, reviewed } },
    segmentTerms: markdownTerms,
  };
}
