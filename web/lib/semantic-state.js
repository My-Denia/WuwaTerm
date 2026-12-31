// Workbench state for semantic review results and decisions (W2).
// Pure and browser-safe. Two coordinate systems are kept apart on purpose:
// - `issue` spans are whole-document coordinates of the texts the segment was
//   sent from (`result.doc`); decisions are recorded in them (manuscript v2).
// - `live` spans follow the current texts through edits; they are what the UI
//   highlights, locates and replaces. An edit that touches a live span makes the
//   issue stale instead of guessing where it went.
import { placeSegmentIssues, reviewEdits, sliceEquals } from './semantic-run.js';
import { bisectRight } from './ownership.ts';
import { changesOf, documentOf, followDraft, hasDocument } from './draft-ownership.ts';
import { reconcileSemanticDecisions } from './semantic-decisions.js';
import { MAX_SEMANTIC_DECISIONS } from './manuscript.js';
import { captureChoiceBases, emptyLong, applyReviewEdit, recordView, resolveReviewWindow, segmentInputs } from './long-review.ts';
import { directionOf } from './direction.js';

export const DECIDED = Object.freeze(['accepted', 'adjusted', 'ignored']);

// `long` is the long-manuscript term review state (lib/long-review.ts): segment records, choices,
// choice history and progress. It is user work, saved in manuscript v3 and carried by undo.
export function emptySemantic() {
  return { results: [], placed: [], decisions: [], texts: [], outcomes: [], history: [], long: emptyLong() };
}

function range(span) { return span === null || span === undefined ? null : [span.start, span.end]; }

/** Same key as the manuscript's duplicate check: one decision per occurrence. */
export function occurrenceKey(d) {
  return JSON.stringify([d.category, d.source_revision, d.target_revision, range(d.source_span), range(d.target_span)]);
}

/** The occurrence key an issue would get when decided now. */
export function placedOccurrence(result, issue) {
  return occurrenceKey({
    category: issue.category,
    source_revision: result.doc.sourceRevision,
    target_revision: result.doc.targetRevision,
    source_span: issue.source_span,
    target_span: issue.target_span,
  });
}

function overlaps(a, b) { return a.start < b.end && b.start < a.end; }

/** Use the current windows for both display and persistence. A matching
 * string at a different occurrence must never receive this check. */
export function currentResults(draft, results) {
  const live = new Map();
  if (!results.length) return live;
  const direction = directionOf(draft);
  const byStart = new Map();
  for (const r of results) {
    if (!r.invalid && r.direction === direction) byStart.set(r.region.source.start, r);
  }
  for (const item of segmentInputs(draft).items) {
    const { pair, range } = item;
    const r = byStart.get(range.source_start);
    if (pair.status === 'ready' && r && r.region.source.end === range.source_end
      && r.region.target.start === range.target_start && r.region.target.end === range.target_end
      && r.sentSource === item.sourceCore && r.sentTarget === item.targetCore) live.set(pair.index, r);
  }
  return live;
}

/** Saved reports are useful for reading, never evidence of a check in this session. */
export function checkedThisSession(result) {
  return !!result && !result.imported;
}

export function historySnapshot(draft, results) {
  const segments = [];
  for (const [segment_index, r] of currentResults(draft, results)) {
    const { source, target } = r.region;
    segments.push({
      segment_index, source_start: source.start, source_end: source.end,
      target_start: target.start, target_end: target.end, report: r.report,
    });
    if (segments.length === 64) break;
  }
  return segments.length ? { source: draft.source, target: draft.target, direction: directionOf(draft), segments } : null;
}

/**
 * Derive the same segment identities and review state for display and request scheduling. `features` is the session's review
 * feature set (null while unknown); the term state of a record depends on it (manuscript-v5 SPEC "Review features").
 * @param {any} draft @param {any} state @param {any} basis @param {readonly string[] | null} [features]
 */
export function semanticSegmentViews(draft, state, basis, features = []) {
  const inputs = segmentInputs(draft);
  const context = { draft, basis, features };
  const current = currentResults(draft, state.results);
  const hasResults = state.results.length > 0;
  const results = state.results;
  // Whether any result region overlaps a query region, by side: sorted starts with a prefix maximum of ends, so a query is one
  // binary search instead of a scan of every result for every segment.
  const overlapIndex = side => {
    const sorted = hasResults ? [...results].sort((a, b) => a.region[side].start - b.region[side].start || a.region[side].end - b.region[side].end) : [];
    const starts = sorted.map(row => row.region[side].start);
    const prefixMaxEnd = sorted.map(row => row.region[side].end);
    for (let i = 1; i < prefixMaxEnd.length; i++) prefixMaxEnd[i] = Math.max(prefixMaxEnd[i - 1], prefixMaxEnd[i]);
    return region => {
      const at = bisectRight(starts, region.end - 1) - 1;
      return at >= 0 && prefixMaxEnd[at] > region.start;
    };
  };
  const sourceOverlaps = overlapIndex('source');
  const targetOverlaps = overlapIndex('target');
  const items = inputs.items.map((item, index) => {
    const { pair } = item;
    const sourceRegion = { start: pair.source.core_start, end: pair.source.core_end };
    const targetRegion = { start: pair.target.core_start, end: pair.target.core_end };
    const result = current.get(index) ?? null;
    const edited = !result && (sourceOverlaps(sourceRegion) || targetOverlaps(targetRegion));
    return {
      pair, get sCore() { return item.sourceCore; }, get tCore() { return item.targetCore; },
      result, edited, record: inputs.long ? recordView(state.long, index, context) : null,
      ...(item.manualReason ? { manualReason: item.manualReason } : {}),
    };
  });
  return { long: inputs.long, pairs: items.map(item => item.pair), items };
}

/** Place a returned segment on the current draft, preserving unrelated edits. */
export function placeSemanticResult({ id, sentDoc, current, pair, sentSource, sentTarget, report, doc, imported = false }) {
  const index = resolveReviewWindow(sentDoc, pair.index, current);
  if (index === null) return null;
  const { range } = segmentInputs(current).items[index];
  const region = {
    source: { start: range.source_start, end: range.source_end },
    target: { start: range.target_start, end: range.target_end },
  };
  const result = { id, direction: directionOf(sentDoc), sentSource, sentTarget, report, imported, doc, region };
  const follow = (span, side) => {
    if (!span) return null;
    const delta = region[side].start - pair[side].core_start;
    return { ...span, start: span.start + delta, end: span.end + delta };
  };
  const placed = placeSegmentIssues({ report, pair }).map(issue => {
    const live = {
      source_span: follow(issue.source_span, 'source'),
      target_span: follow(issue.target_span, 'target'),
      suggestion_span: follow(issue.suggestion?.target_span, 'target'),
    };
    return { id: `${id}:${issue.id}`, resultId: id, issue, occurrence: placedOccurrence(result, issue), live, stale: false };
  });
  return { result, placed };
}

/**
 * Follow one edit (the drafts before and after it) with every live span and
 * region. Nothing is guessed: a span the edit touched becomes stale. The long
 * state is reconciled on every edit, including a direction or alignment change
 * that leaves both texts as they were (lib/long-review.ts applyReviewEdit).
 * @param {any} state
 * @param {any} before
 * @param {any} after
 * @param {import('./workbench-model.ts').DraftEditSplices} [splices]
 * @param {import('./ownership.ts').PairAction} [pairing]
 * @param {Map<number, any>} [checked]
 */
export function mapSemanticEdit(state, before, after, splices, pairing, checked) {
  // Drafts are full {source, target, direction, alignments} objects in the workbench; pass the same objects so
  // the per-draft caches of lib/long-review.ts hold. A partial draft (texts only) leaves the long state alone.
  const full = d => d.direction !== undefined && d.alignments !== undefined;
  if (splices && full(before) && full(after) && !hasDocument(after)) {
    if (state.long) captureChoiceBases(before, state.long);
    followDraft(before, after, () => ({
      source: changesOf(splices.source, after.source), target: changesOf(splices.target, after.target),
    }));
  }
  const long = state.long && (state.long.records.length || state.long.history.length) && full(before) && full(after)
    ? applyReviewEdit(state.long, before, after, splices) : state.long;
  if (!state.results.length && !state.placed.length) return long === state.long ? state : { ...state, long };
  const s = reviewEdits(before.source, after.source, splices?.source);
  const t = reviewEdits(before.target, after.target, splices?.target);
  if (!s.length && !t.length) {
    // Pairing can replace the checked passage without changing a single
    // character. Keep the decisions as history, not as permission to write.
    if (state.results.length && full(before) && full(after)
      && (pairing || directionOf(before) !== directionOf(after) || (!splices && before.alignments !== after.alignments))) {
      // Confirming the proposed order does not change the inputs of an
      // AI check on the very same two ranges. Term requests do use links.
      const retained = pairing === 'confirm'
        ? new Set([...currentResults(after, state.results).values()].map(r => r.id))
        : new Set([...(checked ?? currentResults(before, state.results))]
          .filter(([index]) => resolveReviewWindow(before, index, after) !== null).map(([, r]) => r.id));
      if (retained.size !== state.results.length) return {
        ...state, long,
        results: state.results.map(r => retained.has(r.id) ? r : { ...r, invalid: true }),
        placed: state.placed.map(p => retained.has(p.resultId) ? p : { ...p, stale: true }),
      };
    }
    return long === state.long ? state : { ...state, long };
  }
  const project = (side, edits, keys) => {
    if (!edits.length) return null;
    const spans = state.results.map(r => r.region[side]);
    for (const p of state.placed) for (const key of keys) if (p.live[key]) spans.push(p.live[key]);
    const moved = documentOf(after).query({ op: 'review_positions', edits, ranges: spans.map(span => [span.start, span.end]) });
    return new Map(spans.map((span, i) => [span, moved[i]]));
  };
  const source = project('source', s, ['source_span']);
  const target = project('target', t, ['target_span', 'suggestion_span']);
  const results = state.results.map(r => {
    const a = source?.get(r.region.source);
    const b = target?.get(r.region.target);
    return {
      ...r, invalid: Boolean(r.invalid || a?.[2] || b?.[2]),
      region: {
        source: a ? { start: a[0], end: a[1] } : r.region.source,
        target: b ? { start: b[0], end: b[1] } : r.region.target,
      },
    };
  });
  const follow = (span, positions, text) => {
    if (!positions || !span) return span;
    const [start, end, touched] = positions.get(span);
    const next = { ...span, start, end };
    return !touched && sliceEquals(text, next) ? next : null;
  };
  const placed = state.placed.map(p => {
    const live = {
      source_span: follow(p.live.source_span, source, after.source),
      target_span: follow(p.live.target_span, target, after.target),
      suggestion_span: follow(p.live.suggestion_span, target, after.target),
    };
    const lost = (p.live.source_span !== null && live.source_span === null)
      || (p.live.target_span !== null && live.target_span === null)
      || (p.live.suggestion_span !== null && live.suggestion_span === null);
    return { ...p, live, stale: p.stale || lost };
  });
  return { ...state, results, placed, long };
}

/** Whether the long state holds user work: a result, a choice or a history choice. */
export function longHoldsWork(long) {
  return !!long && (long.history.length > 0 || long.records.some(r => r.result !== null || r.choices.length > 0));
}

/**
 * Add one segment result. Results whose live regions overlap the new one on
 * either side are replaced (the segment was reviewed again), together with
 * their issues. `placed` are the new issues, live spans already current.
 */
export function addSegmentResult(state, result, placed, texts = []) {
  const replaced = new Set(state.results
    .filter(r => overlaps(r.region.source, result.region.source) || overlaps(r.region.target, result.region.target))
    .map(r => r.id));
  const known = new Set(state.texts.map(x => x.revision));
  const fresh = texts.filter(x => !known.has(x.revision) && known.add(x.revision));
  return {
    ...state,
    results: [...state.results.filter(r => !replaced.has(r.id)), result],
    placed: [...state.placed.filter(p => !replaced.has(p.resultId)), ...placed],
    // Newest first: the save budget keeps the newest texts.
    texts: [...fresh.reverse(), ...state.texts],
    outcomes: state.outcomes.filter(o => !replaced.has(o.resultId)),
  };
}

export function decisionFor(state, placed) {
  return state.decisions.find(d => occurrenceKey(d) === placed.occurrence) ?? null;
}

/**
 * Replace the decision at the same occurrence, else append; null when the cap is reached.
 * @param {object} state
 * @param {object} decision
 * @param {string | null} [placedId] the issue the user decided on; its merge outcome is cleared
 */
export function upsertDecision(state, decision, placedId = null) {
  const key = occurrenceKey(decision);
  const index = state.decisions.findIndex(d => occurrenceKey(d) === key);
  if (index < 0 && state.decisions.length >= MAX_SEMANTIC_DECISIONS) return null;
  const decisions = index < 0 ? [...state.decisions, decision] : state.decisions.map((d, i) => (i === index ? decision : d));
  return { ...state, decisions, outcomes: placedId === null ? state.outcomes : state.outcomes.filter(o => o.placedId !== placedId) };
}

export function removeDecision(state, key) {
  return { ...state, decisions: state.decisions.filter(d => occurrenceKey(d) !== key) };
}

/**
 * Status shown for one issue. Own decisions win; then the re-review merge
 * outcome for an older decision; then stale; else pending.
 */
export function issueStatus(state, placed) {
  const own = decisionFor(state, placed);
  if (own) return { status: own.decision, decision: own, reference: null };
  const outcome = state.outcomes.find(o => o.placedId === placed.id);
  // A carried `ignored` decision from an earlier review applies to this occurrence.
  if (outcome?.status === 'carried') return { status: 'ignored', decision: outcome.decision, reference: null };
  if (outcome?.status === 'previously_applied') return { status: 'previously_applied', decision: null, reference: outcome.decision };
  if (outcome?.status === 'needs_reconfirmation') return { status: 'needs_reconfirmation', decision: null, reference: outcome.decision };
  if (placed.stale) return { status: 'stale', decision: null, reference: null };
  return { status: 'pending', decision: null, reference: null };
}

export function isHandled(status) { return DECIDED.includes(status); }

/**
 * Re-review merge (lib/semantic-decisions.js) for decisions that do not sit on
 * an issue of this session. Outcomes are display state only: decisions are kept
 * as recorded (with the old texts they need), so importing a manuscript does not
 * by itself change what would be saved.
 */
export async function reconcileState(state, { source, target }) {
  const own = new Set(state.placed.map(p => p.occurrence));
  const open = state.decisions.filter(d => !own.has(occurrenceKey(d)));
  if (open.length === 0) return { ...state, outcomes: [] };
  const issues = state.placed.filter(p => !p.stale).map(p => ({
    id: p.id, fingerprint: p.issue.fingerprint, category: p.issue.category,
    source_span: p.live.source_span, target_span: p.live.target_span,
  }));
  const { results } = await reconcileSemanticDecisions({ decisions: open, texts: state.texts, source, target, issues });
  const outcomes = [];
  for (const r of results) {
    const placed = r.issue_id ? state.placed.find(p => p.id === r.issue_id) : null;
    if (placed && (r.status === 'carried' || r.status === 'previously_applied' || r.status === 'needs_reconfirmation')) {
      outcomes.push({ placedId: placed.id, resultId: placed.resultId, status: r.status, code: r.code, decision: r.decision });
    } else if (r.status === 'needs_reconfirmation') {
      // Candidates exist but none sits where the decision recovers: show it on each.
      for (const p of state.placed.filter(x => x.issue.fingerprint === r.decision.fingerprint && x.issue.category === r.decision.category)) {
        outcomes.push({ placedId: p.id, resultId: p.resultId, status: r.status, code: r.code, decision: r.decision });
      }
    }
  }
  return { ...state, outcomes };
}

/** Counts for the overview; `statusOf` is issueStatus bound to the state. */
export function semanticCounts(state) {
  const counts = { total: 0, pending: 0, handled: 0, reconfirm: 0, stale: 0 };
  for (const p of state.placed) {
    const { status } = issueStatus(state, p);
    counts.total += 1;
    if (isHandled(status)) counts.handled += 1;
    else if (status === 'needs_reconfirmation' || status === 'previously_applied') counts.reconfirm += 1;
    else if (status === 'stale') counts.stale += 1;
    else counts.pending += 1;
  }
  return counts;
}
