'use client';

// Layer 1 (deterministic structure checks) and targeted review layers. Layer 2 is the semantic
// track in semantic-workbench.tsx. Nothing here is saved: results live in the controller's session state only (no browser storage).
import { memo, useDeferredValue, useEffect, useMemo, useState } from 'react';
import { directionOf } from '../../lib/direction.js';
import { findOfficialTermCollision } from '../../lib/consistency-lqa';
import type {
  OfficialTermIndex,
  RenderingVariantOccurrence,
  ConsistencyIssue,
  ConsistencyPropagationRequest,
  ConsistencyScanResult,
} from '../../lib/consistency-lqa';
import {
  resolveReviewWindow,
  focusedTermOrder,
  hasTargetedRepairCapability,
  hasTargetedReviewCapability,
  isLong,
  prioritizeTargetedSegments,
  sessionReviewFeatures,
  targetedReviewPlan,
  termPlan,
} from '../../lib/long-review';
import { compactScalarContext } from '../../lib/review-navigation.js';
import { highlightSegments } from '../../lib/review-report.js';
import { CAPABILITY_SEMANTIC_REVIEW } from '../../lib/semantic-review.js';
import { checkedThisSession, semanticSegmentViews } from '../../lib/semantic-state.js';
import { CAPABILITY_STRUCTURE_CHECK } from '../../lib/structure-check.js';
import { structurePlan, structureSummary, structureViews, type StructureView } from '../../lib/structure-layer';
import {
  SRT_QA_PRESETS,
  type SrtCueMetric,
  type SrtQaFinding,
  type SrtQaPreset,
} from '../../lib/structured-formats';
import { segmentParagraphs } from '../../lib/tm-segment';
import { fill, failureDetails, msg } from '../../lib/messages';
import { semanticMsg } from '../../lib/semantic-messages';
import { usesSharedQuota } from '../../lib/ui-runtime';
import type { PoolView } from '../../lib/runtime-store';
import type { UiLanguage } from '../../lib/ui-language';
import { currentSubtitleQaView, isRunActive, type WorkbenchController, type WorkbenchSnapshot } from '../../lib/workbench-controller';
import type { Draft, PairView, Span } from '../../lib/workbench-model';
import type { SegmentStatusRow } from '../../lib/workbench-segment-filter';

/** Segments with findings listed at most; the rest are counted. */
const SEGMENTS_SHOWN = 60;
const EMPTY_STRUCTURE_PLAN: ReturnType<typeof structurePlan> = { items: [], batches: [], skipped: [] };
const EMPTY_STRUCTURE_VIEWS: StructureView[] = [];
const EMPTY_TARGETED_SUMMARY: ReturnType<typeof prioritizeTargetedSegments> = { flagged: [], checked: 0, unchecked: 0, results: {} };
const EMPTY_SEGMENT_INDICES: ReturnType<typeof focusedTermOrder> = [];
const EMPTY_PAIR_VIEWS: PairView[] = [];

function Context({ text, span }: { text: string; span: Span }) {
  const compact = highlightSegments(text, span) ? compactScalarContext(text, span) : null;
  if (!compact) return <span className="review-excerpt">{span.text}</span>;
  return <span className="review-excerpt">{compact.clippedBefore ? '…' : null}{compact.before}<mark>{compact.hit}</mark>{compact.after}{compact.clippedAfter ? '…' : null}</span>;
}

const SUBTITLE_QA_SHOWN = 80;

function formatSrtTimecode(ms: number): string {
  const safe = Math.max(0, Math.round(ms));
  const hours = Math.floor(safe / 3_600_000);
  const minutes = Math.floor((safe % 3_600_000) / 60_000);
  const seconds = Math.floor((safe % 60_000) / 1_000);
  const millis = safe % 1_000;
  const pad2 = (n: number) => String(n).padStart(2, '0');
  const pad3 = (n: number) => String(n).padStart(3, '0');
  return `${pad2(hours)}:${pad2(minutes)}:${pad2(seconds)},${pad3(millis)}`;
}

function peakCpsOf(metrics: readonly SrtCueMetric[]): number | null {
  let peak: number | null = null;
  for (const metric of metrics) {
    if (metric.cps !== null && Number.isFinite(metric.cps)) {
      peak = peak === null ? metric.cps : Math.max(peak, metric.cps);
    }
  }
  return peak;
}

function formatNumberTrimmed(value: number, decimals = 1): string {
  const fixed = value.toFixed(decimals);
  return fixed.endsWith('.0') ? fixed.slice(0, -2) : fixed;
}

function formatSubtitleQaFindingMessage(finding: SrtQaFinding, lang: UiLanguage): string {
  const sq = msg(lang).subtitleQa;
  const m = sq.messages;
  const obs = finding.observed ?? 0;
  const thr = finding.threshold ?? 0;
  switch (finding.code) {
    case 'invalid_duration':
      return m.invalid_duration;
    case 'timing_overlap': {
      const overlap = obs >= 1000
        ? fill(sq.overlapSec, { n: (obs / 1000).toFixed(2) })
        : fill(sq.overlapMs, { n: Math.round(obs) });
      const prevMatch = finding.detail?.match(/^prev_cue:(\d+)$/u);
      if (prevMatch) {
        return fill(m.timing_overlap_prev, { prev: Number(prevMatch[1]) + 1, overlap });
      }
      return fill(m.timing_overlap, { overlap });
    }
    case 'duration_too_short':
      return fill(m.duration_too_short, { obs: (obs / 1000).toFixed(2), thr: (thr / 1000).toFixed(2) });
    case 'duration_too_long':
      return fill(m.duration_too_long, { obs: (obs / 1000).toFixed(2), thr: (thr / 1000).toFixed(2) });
    case 'cps_exceeded':
      return fill(m.cps_exceeded, { obs: obs.toFixed(1), thr: formatNumberTrimmed(thr, 1) });
    case 'line_too_long':
      return fill(m.line_too_long, { obs: Math.round(obs), thr: Math.round(thr) });
    case 'too_many_lines':
      return fill(m.too_many_lines, { obs: Math.round(obs), thr: Math.round(thr) });
    case 'blank_line_in_target':
      return m.blank_line_in_target;
    case 'empty_target':
      return m.empty_target;
    case 'tag_mismatch': {
      const detail = finding.detail ?? '';
      if (detail.startsWith('missing:')) return fill(m.tag_mismatch_missing, { token: detail.slice(8) });
      if (detail.startsWith('unexpected:')) return fill(m.tag_mismatch_unexpected, { token: detail.slice(11) });
      if (detail.startsWith('unbalanced:')) return fill(m.tag_mismatch_unbalanced, { token: detail.slice(11) });
      return m.tag_mismatch;
    }
    case 'placeholder_mismatch': {
      const detail = finding.detail ?? '';
      if (detail.startsWith('missing:')) return fill(m.placeholder_mismatch_missing, { token: detail.slice(8) });
      if (detail.startsWith('unexpected:')) return fill(m.placeholder_mismatch_unexpected, { token: detail.slice(11) });
      if (detail.startsWith('unbalanced:')) return fill(m.placeholder_mismatch_unbalanced, { token: detail.slice(11) });
      return m.placeholder_mismatch;
    }
    case 'untranslated_cue':
      return m.untranslated_cue;
  }
}

/**
 * Deterministic SubRip QA (`subtitle-qa-v1`) panel. Renders only when an SRT
 * document is open (`return null` otherwise). Conclusion-first layout with a
 * single-line green pass summary when zero findings exist, never exposing
 * internal rule codes.
 */
export const SubtitleQaLayer = memo(function SubtitleQaLayer({
  doc,
  snapshot,
  lang,
  locate,
  segmentStatusRows,
}: {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  locate: (side: 'source' | 'target', span: Span) => void;
  segmentStatusRows: readonly SegmentStatusRow[];
}) {
  const [errorsOnlyState, setErrorsOnlyState] = useState<{ resetSignal: number; enabled: boolean }>({
    resetSignal: snapshot.resetSignal,
    enabled: false,
  });

  const view = currentSubtitleQaView(snapshot);
  if (view.status === 'hidden') return null;

  const { preset } = view;
  const errorsOnly = errorsOnlyState.resetSignal === snapshot.resetSignal ? errorsOnlyState.enabled : false;
  const setErrorsOnly = (enabled: boolean) => setErrorsOnlyState({ resetSignal: snapshot.resetSignal, enabled });

  const m = msg(lang);
  const sq = m.subtitleQa;
  const data = view.status === 'ready' ? view.data : null;
  const errorCode = view.status === 'error' ? view.errorCode : null;
  const isError = view.status === 'error';
  const loading = view.status === 'loading';

  const peakCps = data ? peakCpsOf(data.cue_metrics) : null;
  const peakText = peakCps !== null ? peakCps.toFixed(1) : null;
  const totalFindings = data?.findings.length ?? 0;
  const visibleFindings = data
    ? (errorsOnly ? data.findings.filter(f => f.severity === 'error') : data.findings)
    : [];
  const shownFindings = visibleFindings.slice(0, SUBTITLE_QA_SHOWN);

  const jumpToSlot = (slotStart: number | null) => {
    if (slotStart === null || view.status !== 'ready') return;
    const row = segmentStatusRows[slotStart];
    if (row) {
      if (row.targetSpan && row.targetText.trim().length > 0) {
        locate('target', row.targetSpan);
      } else {
        locate('source', row.sourceSpan);
      }
      return;
    }
    const targetSeg = segmentParagraphs(snapshot.draft.target)[slotStart];
    if (targetSeg && targetSeg.text.trim().length > 0) {
      locate('target', { start: targetSeg.coreStart, end: targetSeg.coreEnd, text: targetSeg.text });
      return;
    }
    const sourceSeg = segmentParagraphs(snapshot.draft.source)[slotStart];
    if (sourceSeg) {
      locate('source', { start: sourceSeg.coreStart, end: sourceSeg.coreEnd, text: sourceSeg.text });
    }
  };

  let conclusionText = '';
  if (data) {
    const { cue_count: total, translated_count: translated, error_count: errors, warning_count: warnings } = data.summary;
    if (totalFindings === 0) {
      if (translated === 0) {
        conclusionText = fill(sq.passUntranslated, { total });
      } else if (peakText !== null) {
        conclusionText = translated < total
          ? fill(sq.passPartialWithPeak, { total, translated, peak: peakText })
          : fill(sq.passWithPeak, { total, peak: peakText });
      } else {
        conclusionText = fill(sq.passNoPeak, { total });
      }
    } else if (errors > 0 && warnings > 0) {
      conclusionText = peakText !== null
        ? fill(sq.summaryBoth, { errors, warnings, total, peak: peakText })
        : fill(sq.summaryBothNoPeak, { errors, warnings, total });
    } else if (errors > 0) {
      conclusionText = fill(sq.summaryErrorsOnly, { errors, total });
    } else {
      conclusionText = peakText !== null
        ? fill(sq.summaryWarningsOnly, { warnings, total, peak: peakText })
        : fill(sq.summaryWarningsNoPeak, { warnings, total });
    }
  }

  const errorText = errorCode
    ? ((m.errors as Record<string, string>)[errorCode] ?? m.errors.structured_kernel_unavailable)
    : '';

  return <section
    className="layer-panel layer-subtitle-qa"
    aria-labelledby="subtitle-qa-title"
    data-layer="subtitle-qa"
    data-phase={view.status}
    data-preset={preset}
    data-testid="subtitle-qa-panel"
  >
    <div className="subtitle-qa-head">
      <h3 id="subtitle-qa-title">{sq.title}</h3>
      <div className="subtitle-qa-controls">
        <select
          className="subtitle-qa-preset-select"
          aria-label={sq.presetAria}
          data-testid="subtitle-qa-preset"
          value={preset}
          onChange={e => doc.setSubtitleQaPreset(e.target.value as SrtQaPreset)}
        >
          {SRT_QA_PRESETS.map(key => (
            <option key={key} value={key}>{sq.presets[key]}</option>
          ))}
        </select>
        {totalFindings > 0 && (
          <label className="inline-check subtitle-qa-errors-only">
            <input
              type="checkbox"
              data-testid="subtitle-qa-errors-only"
              checked={errorsOnly}
              onChange={e => setErrorsOnly(e.target.checked)}
            />
            <span>{sq.errorsOnly}</span>
          </label>
        )}
      </div>
    </div>

    {loading && <p className="track-note" role="status" data-testid="subtitle-qa-loading">{sq.checking}</p>}
    {isError && <p className="review-stale" role="alert" data-testid="subtitle-qa-error">{errorText}</p>}

    {data && totalFindings === 0 && (
      <p
        className={data.summary.translated_count > 0 ? 'subtitle-qa-pass' : 'track-note'}
        role="status"
        aria-live="polite"
        data-testid="subtitle-qa-pass"
      >
        {conclusionText}
      </p>
    )}

    {data && totalFindings > 0 && <>
      <p
        className={data.summary.error_count > 0 ? 'subtitle-qa-summary subtitle-qa-summary-error' : 'subtitle-qa-summary'}
        role="status"
        aria-live="polite"
        data-testid="subtitle-qa-summary"
      >
        {conclusionText}
      </p>
      {shownFindings.length === 0 ? (
        <p className="track-note" role="status">{fill(sq.noErrorsHiddenWarnings, { warnings: data.summary.warning_count })}</p>
      ) : (
        <ul className="subtitle-qa-list" data-testid="subtitle-qa-findings">
          {shownFindings.map((finding, idx) => {
            const cueNumber = finding.cue_index + 1;
            const timecode = `${formatSrtTimecode(finding.start_ms)}–${formatSrtTimecode(finding.end_ms)}`;
            const conclusion = formatSubtitleQaFindingMessage(finding, lang);
            const severityLabel = finding.severity === 'error' ? sq.severityError : sq.severityWarning;
            const content = <>
              <span className="subtitle-qa-item-meta">
                <span className="subtitle-qa-badge" data-severity={finding.severity}>{severityLabel}</span>
                <span className="subtitle-qa-cue">#{cueNumber}</span>
                <span className="subtitle-qa-sep" aria-hidden="true">·</span>
                <span className="subtitle-qa-time">{timecode}</span>
              </span>
              <span className="subtitle-qa-message">{conclusion}</span>
            </>;
            return <li key={`${finding.cue_index}-${idx}`} className="subtitle-qa-row" data-severity={finding.severity}>
              {finding.slot_start !== null ? (
                <button
                  type="button"
                  className="subtitle-qa-item"
                  data-severity={finding.severity}
                  data-cue-index={finding.cue_index}
                  data-slot-start={finding.slot_start}
                  aria-label={`${fill(sq.jumpAria, { cue: cueNumber })}: ${conclusion}`}
                  onClick={() => jumpToSlot(finding.slot_start)}
                >
                  {content}
                </button>
              ) : (
                <div className="subtitle-qa-item subtitle-qa-item-static" data-severity={finding.severity} data-cue-index={finding.cue_index}>
                  {content}
                  <span className="subtitle-qa-notext">{sq.noTextCue}</span>
                </div>
              )}
            </li>;
          })}
        </ul>
      )}
      {visibleFindings.length > shownFindings.length && (
        <p className="track-note">{fill(sq.moreFindings, { shown: shownFindings.length, total: visibleFindings.length })}</p>
      )}
    </>}
  </section>;
});

export const StructureLayer = memo(function StructureLayer({ doc, snapshot, lang, locate, active = true }: {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  locate: (side: 'source' | 'target', span: Span) => void;
  active?: boolean;
}) {
  const { draft, structure, capabilities } = snapshot;
  const l = semanticMsg(lang).layers;
  const m = msg(lang);
  const [collapsed, setCollapsed] = useState(false);
  const enabled = Boolean(capabilities?.includes(CAPABILITY_STRUCTURE_CHECK));
  const layerInput = useMemo(() => ({ draft, structure }), [draft, structure]);
  const lagging = useDeferredValue(layerInput);
  const deferred = lagging.draft === draft ? lagging : layerInput;
  const compute = active && enabled;
  const plan = useMemo(
    () => (compute && !collapsed ? structurePlan(deferred.draft) : EMPTY_STRUCTURE_PLAN),
    [compute, collapsed, deferred.draft],
  );
  const views = useMemo(
    () => (compute ? structureViews(deferred.draft, deferred.structure) : EMPTY_STRUCTURE_VIEWS),
    [compute, deferred.draft, deferred.structure],
  );
  const summary = useMemo(() => structureSummary(views), [views]);
  const hardCuts = useMemo(() => views.filter(v => v.result !== null && v.hardCut).length, [views]);
  const flagged = useMemo(
    () => views.filter(v => v.result && (v.result.findings.length > 0 || v.result.omitted > 0)),
    [views],
  );
  if (!enabled) return null;
  const running = structure.phase === 'running';
  const issueTotal = summary.findings + summary.omitted;
  const shown = flagged.slice(0, SEGMENTS_SHOWN);
  const reason = structure.error ? ((m.rMsg as Record<string, string>)[structure.error.reason] ?? (m.tMsg as Record<string, string>)[structure.error.reason] ?? m.rMsg.fallback) : '';
  const details = structure.error ? failureDetails(lang, { kind: 'review', reason: structure.error.reason, requestId: structure.error.requestId }) : [];
  const ruleText = (rule: string, split: boolean) =>
    split && (rule === 'number_missing' || rule === 'number_unexpected') ? l.l1CheckNumber : l.rules[rule] ?? rule;
  const renderView = (view: StructureView) => {
    const result = view.result!;
    const layout = result.layout;
    const layoutOff = layout.source_paragraphs !== layout.target_paragraphs || layout.source_lines !== layout.target_lines;
    return <article className="structure-segment" key={view.index} data-segment={view.index} data-findings={result.findings.length}>
      <p className="result-summary"><strong>{fill(semanticMsg(lang).segmentLabel, { n: view.index + 1 })}</strong>
        {layoutOff ? <span className="structure-layout"> · {fill(l.l1Layout, { sp: layout.source_paragraphs, tp: layout.target_paragraphs, sl: layout.source_lines, tl: layout.target_lines })}</span> : null}</p>
      <ul className="structure-findings">
        {result.findings.map((finding, i) => {
          const span = finding.source_span ?? finding.target_span;
          const side: 'source' | 'target' = finding.source_span ? 'source' : 'target';
          return <li key={i} className="structure-finding" data-rule={finding.rule_id}>
            <span className="rule-badge" data-rule={finding.rule_id}>{ruleText(finding.rule_id, view.hardCut)}</span>
            {span ? <>
              <span className="excerpt-tag">{side === 'source' ? l.l1SourceLabel : l.l1TargetLabel}</span>
              <Context text={side === 'source' ? deferred.draft.source : deferred.draft.target} span={span} />
              <button type="button" className="text-button" onClick={() => locate(side, span)}>{side === 'source' ? m.review.jumpSource : m.review.jumpTarget}</button>
            </> : null}
          </li>;
        })}
      </ul>
      {result.omitted > 0 && <p className="track-note">{fill(l.l1Omitted, { n: result.omitted })}</p>}
    </article>;
  };
  return <section className="layer-panel layer-structure" aria-labelledby="layer1-title" data-layer="1" data-phase={structure.phase}>
    <div className="track-head layer-card-head">
      <div className="layer-card-title-row">
        <h3 id="layer1-title">{l.l1Title}</h3>
        {summary.checked > 0 && <span className="layer-count-pill" data-has-issues={issueTotal > 0 ? 'true' : 'false'}>{issueTotal}</span>}
      </div>
      <button type="button" className="text-button layer-toggle-btn" aria-expanded={!collapsed} onClick={() => setCollapsed(prev => !prev)}>
        {collapsed ? l.expand : l.collapse}
      </button>
    </div>
    {!collapsed && <>
      <p className="track-note">{l.l1Note}</p>
      {plan.items.length === 0 ? <p className="track-note">{l.l1None}</p> : <>
        <div className="actions">
          <button type="button" className="secondary-button" disabled={running || plan.batches.length === 0} onClick={() => void doc.runStructureChecks()}>
            {running ? l.l1Running : fill(summary.checked ? l.l1Rerun : l.l1Run, { n: plan.items.length - plan.skipped.length })}
          </button>
        </div>
      </>}
      <div className="structure-status" role="status" aria-live="polite">
        {structure.phase === 'failed' && <p className="review-stale">{fill(l.l1Failed, { reason })}{details.length ? ` ${details.join(' ')}` : ''}</p>}
        {summary.checked > 0 && (summary.findings === 0 && summary.omitted === 0
          ? hardCuts > 0
            ? <p className="review-stale">{fill(l.l1CleanHardCut, { checked: summary.checked, hardCuts })}</p>
            : <p className="review-current">{fill(l.l1Clean, { checked: summary.checked })}</p>
          : <p>{fill(l.l1Summary, { checked: summary.checked, segments: summary.withFindings, n: issueTotal })}{hardCuts > 0 ? ` ${fill(l.l1HardCutNote, { n: hardCuts })}` : ''}</p>)}
        {summary.checked > 0 && summary.unchecked > 0 && <p className="track-note">{fill(l.l1Unchecked, { n: summary.unchecked })}</p>}
        {plan.skipped.length > 0 && <p className="track-note">{fill(l.l1Skipped, { n: plan.skipped.length })}</p>}
      </div>
      {shown.map(renderView)}
      {flagged.length > shown.length && <p className="track-note">{fill(semanticMsg(lang).longTermsMore, { n: flagged.length - shown.length })}</p>}
    </>}
  </section>;
});

/** Targeted review prioritization (`targeted-review-v1`): deterministic focus list for multi-segment review. Session-only. */
export const TargetedReviewLayer = memo(function TargetedReviewLayer({ doc, snapshot, lang, pool, locate, active = true }: {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  pool: PoolView;
  locate: (side: 'source' | 'target', span: Span) => void;
  active?: boolean;
}) {
  const { draft, targetedReview, capabilities, semantic, basis, run, pairTranslating } = snapshot;
  const l = semanticMsg(lang).layers;
  const sm = semanticMsg(lang);
  const m = msg(lang);
  const [userExpanded, setUserExpanded] = useState<boolean | null>(null);
  const enabled = hasTargetedReviewCapability(capabilities);
  const semanticOn = Boolean(capabilities?.includes(CAPABILITY_SEMANTIC_REVIEW));
  const reviewFeatures = useMemo(() => sessionReviewFeatures(capabilities), [capabilities]);
  const layerInput = useMemo(() => ({
    draft, targetedReview, semantic, basis, reviewFeatures,
  }), [draft, targetedReview, semantic, basis, reviewFeatures]);
  const lagging = useDeferredValue(layerInput);
  const deferred = lagging.draft === draft ? lagging : layerInput;
  const compute = active && enabled;
  const summary = useMemo(
    () => (compute && deferred.targetedReview.draft ? prioritizeTargetedSegments(deferred.draft, deferred.targetedReview) : EMPTY_TARGETED_SUMMARY),
    [compute, deferred.draft, deferred.targetedReview],
  );
  const running = targetedReview.phase === 'running';
  const expanded = userExpanded ?? (running || summary.flagged.length > 0 || targetedReview.phase === 'failed');
  const plan = useMemo(
    () => (compute && expanded ? targetedReviewPlan(deferred.draft, summary) : null),
    [compute, expanded, deferred.draft, summary],
  );
  const long = compute && expanded && isLong(deferred.draft);
  const focusedTermIndices = useMemo(() => {
    if (!compute || !long || !summary.flagged.length) return EMPTY_SEGMENT_INDICES;
    const tPlan = termPlan(deferred.semantic.long, { draft: deferred.draft, basis: deferred.basis, features: deferred.reviewFeatures });
    return focusedTermOrder(tPlan.order, summary.flagged);
  }, [compute, long, summary.flagged, deferred.semantic.long, deferred.draft, deferred.basis, deferred.reviewFeatures]);
  const focusedSemanticViews = useMemo(() => {
    if (!compute || !expanded || !semanticOn || !summary.flagged.length) return EMPTY_PAIR_VIEWS;
    const { items } = semanticSegmentViews(deferred.draft, deferred.semantic, deferred.basis, deferred.reviewFeatures) as { items: PairView[] };
    return summary.flagged.flatMap(flag => {
      const view = items[flag.index];
      return view?.pair.status === 'ready' && !checkedThisSession(view.result) ? [view] : [];
    });
  }, [compute, expanded, semanticOn, summary.flagged, deferred.draft, deferred.semantic, deferred.basis, deferred.reviewFeatures]);
  if (!enabled) return null;

  const runActive = isRunActive(run, pairTranslating);
  const poolData = pool.kind === 'success' ? pool.data : null;
  const reviewsClosed = poolData !== null && poolData.reviews.remaining === 0;
  const translationClosed = poolData !== null && (!poolData.translation_enabled || poolData.translations.remaining === 0 || poolData.characters.remaining === 0);
  const shown = summary.flagged.slice(0, SEGMENTS_SHOWN);
  const reason = targetedReview.error
    ? ((m.rMsg as Record<string, string>)[targetedReview.error.reason]
      ?? (m.tMsg as Record<string, string>)[targetedReview.error.reason]
      ?? m.rMsg.fallback)
    : '';
  const details = targetedReview.error
    ? failureDetails(lang, { kind: 'review', reason: targetedReview.error.reason, requestId: targetedReview.error.requestId })
    : [];
  function isCurrent() {
    const now = doc.getSnapshot();
    return now.draft === deferred.draft && now.targetedReview === deferred.targetedReview
      && now.semantic === deferred.semantic && now.basis === deferred.basis && now.capabilities === capabilities;
  }

  return <section className="layer-panel layer-targeted" aria-labelledby="targeted-review-title" data-layer="targeted" data-phase={targetedReview.phase}>
    <div className="track-head layer-card-head">
      <div className="layer-card-title-row">
        <h3 id="targeted-review-title">{l.trTitle}</h3>
        {summary.checked > 0 && <span className="layer-count-pill" data-has-issues={summary.flagged.length > 0 ? 'true' : 'false'}>{summary.flagged.length}</span>}
      </div>
      <button type="button" className="text-button layer-toggle-btn" aria-expanded={expanded} onClick={() => setUserExpanded(!expanded)}>
        {expanded ? l.collapse : l.expand}
      </button>
    </div>
    {plan && <>
      <p className="track-note">{l.trNote}</p>
      {plan.items.length === 0 ? <p className="track-note">{l.trNone}</p> : <>
        {usesSharedQuota() && <p className="run-estimate">{fill(l.trCost, { n: plan.batches.length })}</p>}
        <div className="actions">
          <button type="button" className="secondary-button" disabled={running || reviewsClosed || plan.batches.length === 0} onClick={() => { if (isCurrent()) void doc.runTargetedReview(plan); }}>
            {running ? l.trRunning : fill(summary.checked && !summary.unchecked ? l.trRerun : l.trRun, { n: plan.items.length - plan.skipped.length })}
          </button>
          {long && focusedTermIndices.length > 0 && (
            <button type="button" className="secondary-button" disabled={runActive || reviewsClosed} onClick={() => { if (isCurrent()) doc.startTermRun(focusedTermIndices); }}>
              {fill(l.trFocusTerm, { n: focusedTermIndices.length })}
            </button>
          )}
          {semanticOn && focusedSemanticViews.length > 0 && (
            <button type="button" className="secondary-button" disabled={runActive || translationClosed} onClick={() => { if (isCurrent()) doc.startSemanticRun(focusedSemanticViews, lang); }}>
              {fill(l.trFocusSemantic, { n: focusedSemanticViews.length })}
            </button>
          )}
        </div>
      </>}
      <div className="targeted-status" role="status" aria-live="polite">
        {targetedReview.phase === 'failed' && <p className="review-stale">{fill(l.trFailed, { reason })}{details.length ? ` ${details.join(' ')}` : ''}</p>}
        {summary.checked > 0 && (summary.flagged.length === 0
          ? <p className="review-current">{fill(l.trClean, { checked: summary.checked })}</p>
          : <p>{fill(l.trSummary, { checked: summary.checked, n: summary.flagged.length })}</p>)}
        {summary.checked > 0 && summary.unchecked > 0 && <p className="track-note">{fill(l.trUnchecked, { n: summary.unchecked })}</p>}
        {plan.skipped.length > 0 && <p className="track-note">{fill(l.trSkipped, { n: plan.skipped.length })}</p>}
      </div>
      {shown.map(flag => {
        const span = flag.source;
        return <article className="structure-segment targeted-segment" key={flag.index} data-segment={flag.index} data-priority={flag.priority}>
          <p className="result-summary">
            <strong>{fill(sm.segmentLabel, { n: flag.index + 1 })}</strong>
            {' · '}
            <span className="rule-badge" data-priority={flag.priority}>{fill(l.trPriority, { p: flag.priority })}</span>
            {' '}
            {flag.reasons.map(code => (
              <span key={code} className="rule-badge" data-reason={code}>{l.trReasons[code] ?? code}</span>
            ))}
          </p>
          <div className="finding-actions">
            <button type="button" className="text-button" onClick={() => { if (isCurrent()) locate('source', span); }}>{m.review.jumpSource}</button>
            {long && <button type="button" className="text-button" onClick={() => { if (doc.getSnapshot().draft === deferred.draft) doc.selectLongSegment(flag.index); }}>{l.trSelectSegment}</button>}
          </div>
        </article>;
      })}
      {summary.flagged.length > shown.length && <p className="track-note">{fill(sm.longTermsMore, { n: summary.flagged.length - shown.length })}</p>}
    </>}
  </section>;
});

/** A preview is evidence for the existing choice. It never writes a
 * segment itself or bypasses the user's normal decision and undo path. */
export function RepairAction({ doc, snapshot, lang, pool, segmentIndex, targetSpan, replacement, disabled, title, label, onApply }: {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  pool: PoolView;
  segmentIndex: number | null;
  targetSpan: Span | null;
  replacement: string;
  disabled?: boolean;
  title?: string;
  label: string;
  onApply: () => void;
}) {
  const [check, setCheck] = useState<{
    draft: WorkbenchSnapshot['draft']; index: number; span: Span; replacement: string;
    abort: AbortController;
    answer?: Awaited<ReturnType<WorkbenchController['previewTargetedRepair']>>;
  } | null>(null);
  const enabled = !disabled && segmentIndex !== null && !!targetSpan && !!replacement.trim()
    && hasTargetedRepairCapability(snapshot.capabilities);
  const current = enabled && check && check.replacement === replacement && check.span.start === targetSpan.start
    && check.span.end === targetSpan.end && check.span.text === targetSpan.text
    && resolveReviewWindow(check.draft, check.index, snapshot.draft) === segmentIndex ? check : null;
  const pending = current && !current.answer ? current.abort : null;
  useEffect(() => () => pending?.abort(), [pending]);
  const preview = current?.answer?.ok ? current.answer.preview : null;
  const error = current?.answer && !current.answer.ok ? current.answer : null;
  const sm = semanticMsg(lang);
  const l = sm.layers;
  const m = msg(lang);
  const reviewsClosed = pool.kind === 'success' && pool.data.reviews.remaining === 0;

  async function runPreview() {
    if (!enabled || !targetSpan || segmentIndex === null || doc.getSnapshot().draft !== snapshot.draft) return;
    const attempt = { draft: snapshot.draft, index: segmentIndex, span: targetSpan, replacement, abort: new AbortController() };
    setCheck(attempt);
    const answer = await doc.previewTargetedRepair({ segmentIndex, targetSpan, replacement }, attempt.abort.signal);
    setCheck(last => last === attempt ? { ...attempt, answer } : last);
  }

  const rules = (ids: string[]) => ids.map(rule => l.rules[rule] ?? rule).join(lang === 'en' ? ', ' : '、');
  return <>
    <button type="button" className={title ? 'text-button' : 'primary-button'} title={title}
      disabled={disabled || !!pending || preview?.safe_to_apply === false}
      onClick={() => { if (doc.getSnapshot().draft === snapshot.draft) onApply(); }}>{label}</button>
    {enabled && !preview && <button type="button" className="text-button" disabled={!!pending || reviewsClosed}
      onClick={() => void runPreview()}>{pending ? l.rpRunning : l.rpButton}</button>}
    {error && <p className="review-stale" role="status">
      {fill(l.rpFailed, { reason: (m.rMsg as Record<string, string>)[error.reason] ?? (m.tMsg as Record<string, string>)[error.reason] ?? m.rMsg.fallback })}
      {' '}{failureDetails(lang, { kind: 'review', reason: error.reason, requestId: error.requestId }).join(' ')}
    </p>}
    {preview && <div className="repair-preview-card" role="status" data-safe={preview.safe_to_apply}>
      <p className={preview.safe_to_apply ? 'review-current' : 'review-stale'}>
        {preview.safe_to_apply ? l.rpSafe : l.rpBlocked}
      </p>
      {preview.term_effect !== 'none' && <p>{sm.termEffects[preview.term_effect]}</p>}
      {!!preview.structure_delta.introduced_rules.length && <p>{l.rpLayer1Label}{rules(preview.structure_delta.introduced_rules)}</p>}
      {!!preview.structure_delta.resolved_rules.length && <p>{l.rpResolvedLabel}{rules(preview.structure_delta.resolved_rules)}</p>}
      {preview.attribution_cleared && <p>{l.rpAttributionCleared}</p>}
    </div>}
  </>;
}

type ReviewLocation = (side: 'source' | 'target', span: Span) => void;

/** Small groups have direct jumps. A long list or several hits inside one
 * segment need an occurrence number, not a repeated list of segment labels. */
function Places({ lang, name, places, locate, draft }: {
  lang: UiLanguage;
  name: string;
  places: readonly RenderingVariantOccurrence[];
  locate: ReviewLocation;
  draft: Draft;
}) {
  const c = msg(lang).consistency;
  const [position, setPosition] = useState('1');
  function jump({ sourceSpan, targetSpan }: RenderingVariantOccurrence) {
    if (sourceSpan) locate('source', sourceSpan);
    if (targetSpan) locate('target', targetSpan);
  }
  const label = (p: RenderingVariantOccurrence) => fill(c.jumpSegment, { n: p.segmentIndex + 1 });
  if (places.length <= 3 && new Set(places.map(p => p.segmentIndex)).size === places.length) {
    return <>{places.map(p => <button type="button" className="text-button" key={p.segmentIndex}
      onClick={() => jump(p)}>{label(p)}</button>)}</>;
  }
  const current = places[Number(position) - 1];
  return <>
    <input type="number" inputMode="numeric" min={1} max={places.length}
      aria-label={fill(c.occurrence, { name })} value={position}
      onChange={event => setPosition(event.target.value)}
      onKeyDown={event => { if (event.key === 'Enter' && current) { event.preventDefault(); jump(current); } }} />
    <span className="track-note">/ {places.length}</span>
    <button type="button" className="text-button" disabled={!current}
      onClick={() => current && jump(current)}>{current ? label(current) : c.locate}</button>
    {current && <div className="consistency-context">
      {(['source', 'target'] as const).map(side => {
        const span = side === 'source' ? current.sourceSpan : current.targetSpan;
        const context = span && span.text.length <= 120 && compactScalarContext(draft[side], span, 36);
        return context ? <div className="review-excerpt" key={side}>
          {context.before.split(/[\n\r]/u).at(-1)}<mark>{context.hit}</mark>{context.after.split(/[\n\r]/u)[0]}
        </div> : null;
      })}
    </div>}
  </>;
}

export const ConsistencyLqaLayer = memo(function ConsistencyLqaLayer({
  lang, locate, scan, draft, official, scanError = false, onPreview, active,
}: {
  lang: UiLanguage;
  locate: ReviewLocation;
  scan: ConsistencyScanResult;
  draft: Draft;
  official: OfficialTermIndex;
  scanError?: boolean;
  onPreview: (request: ConsistencyPropagationRequest) => void;
  active: boolean;
}) {
  const [selected, select] = useState({ source: '', index: 0 });
  const groups = useMemo(() => {
    const byName = new Map<string, ConsistencyIssue[]>();
    if (active) for (const issue of scan.issues) {
      const same = byName.get(issue.source);
      if (same) same.push(issue);
      else byName.set(issue.source, [issue]);
    }
    return byName;
  }, [active, scan.issues]);
  if (!active || (!groups.size && !scanError && !scan.truncated)) return null;
  const c = msg(lang).consistency;
  const names = [...groups.keys()];
  const source = groups.has(selected.source) ? selected.source : names[Math.min(selected.index, names.length - 1)];
  const term = source && findOfficialTermCollision({ source, direction: directionOf(draft) }, official);
  const places = { lang, locate, draft };
  return <section className="layer-panel layer-consistency" aria-labelledby="consistency-lqa-title" data-layer="consistency">
    <div className="track-head">
      <h3 id="consistency-lqa-title">{fill(c.title, { n: scan.issues.length })}</h3>
      {source && <p className="track-note">{c.note}</p>}
    </div>
    {scan.truncated && <p className="track-note" role="status" data-consistency-truncated="true">{c.scanTruncated}</p>}
    {scanError && <p className="track-note" role="alert">{c.scanFailed}</p>}
    {names.length > 1 && <select aria-label={c.pick} value={source}
      onChange={({ target }) => select({ source: target.value, index: target.selectedIndex })}>
      {names.map(name => <option key={name} value={name}>{name}</option>)}
    </select>}
    {term && <p className="track-note">{term.zh && term.en && <strong>{fill(c.candidate, { zh: term.zh, en: term.en })} </strong>}{c.compare}</p>}
    {source && groups.get(source)?.map(issue => {
      const variants = issue.kind === 'source_rendering_inconsistency';
      const choices = variants
        ? issue.variants.map(v => ({
            key: v.key, target: v.display, places: v.occurrences,
            request: { kind: issue.kind, source, chosenTarget: v.display },
          }))
        : [{ key: issue.id, target: issue.expectedTarget, places: issue.segments, request: issue }];
      return <article key={issue.id} className="structure-segment consistency-item"
        data-consistency-kind={variants ? 'inconsistency' : 'termbase_drift'}>
        <p className="result-summary">{variants
          ? fill(c.inconsistencySummary, { source, n: choices.length })
          : fill(c.termbaseDriftSummary, { source, target: issue.expectedTarget })}</p>
        {choices.map(choice => <div key={choice.key} className="consistency-jumps">
          {term || scan.truncated || scanError
            ? <strong>{choice.target}</strong>
            : <button type="button" className="secondary-button" onClick={() => onPreview(choice.request)}>
                {fill(c.unifyTo, { target: choice.target })}
              </button>}
          <Places {...places} name={choice.target} places={choice.places} />
        </div>)}
      </article>;
    })}
  </section>;
});
