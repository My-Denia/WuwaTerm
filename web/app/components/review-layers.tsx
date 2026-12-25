'use client';

// Layer 1 (deterministic structure checks) and targeted review layers. Layer 2 is the semantic
// track in semantic-workbench.tsx. Nothing here is saved: results live in the controller's session state only (no browser storage).
import { memo, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import type {
  ConsistencyIssue,
  ConsistencyPropagationRequest,
  ConsistencyScanResult,
} from '../../lib/consistency-lqa';
import { createRawTextMapper, isBmpText, type RawTextMapper } from '../../lib/editor-coords';
import {
  canApplyRepairPreview,
  focusedTermOrder,
  hasTargetedRepairCapability,
  hasTargetedReviewCapability,
  isLong,
  prioritizeTargetedSegments,
  sessionReviewFeatures,
  targetedReviewPlan,
  termPlan,
  type RepairPreviewResult,
} from '../../lib/long-review';
import { compactScalarContext } from '../../lib/review-navigation.js';
import { highlightSegments } from '../../lib/review-report.js';
import { CAPABILITY_SEMANTIC_REVIEW } from '../../lib/semantic-review.js';
import { semanticSegmentViews } from '../../lib/semantic-state.js';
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
import type { PairView, Span } from '../../lib/workbench-model';
import type { SegmentStatusRow } from '../../lib/workbench-segment-filter';

/** Segments with findings listed at most; the rest are counted. */
const SEGMENTS_SHOWN = 60;
const EMPTY_STRUCTURE_PLAN: ReturnType<typeof structurePlan> = { items: [], batches: [], skipped: [] };
const EMPTY_STRUCTURE_VIEWS: StructureView[] = [];
const EMPTY_TARGETED_PLAN: ReturnType<typeof targetedReviewPlan> = { items: [], batches: [], skipped: [] };
const EMPTY_TARGETED_SUMMARY: ReturnType<typeof prioritizeTargetedSegments> = { flagged: [], checked: 0, unchecked: 0 };
const EMPTY_SEGMENT_INDICES: ReturnType<typeof focusedTermOrder> = [];
const EMPTY_PAIR_VIEWS: PairView[] = [];

function createScalarSlicer(text: string): (start: number, end: number) => string {
  if (isBmpText(text)) return (start, end) => (start >= end ? '' : text.slice(start, end));
  let mapper: RawTextMapper | null = null;
  return (start, end) => {
    if (start >= end) return '';
    mapper ??= createRawTextMapper(text);
    const from = mapper.scalarToRawUtf16(start);
    const to = mapper.scalarToRawUtf16(end);
    return from !== null && to !== null ? text.slice(from, to) : '';
  };
}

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
  const deferred = useDeferredValue(layerInput);
  const compute = active && enabled;
  const plan = useMemo(
    () => (compute ? structurePlan(deferred.draft) : EMPTY_STRUCTURE_PLAN),
    [compute, deferred.draft],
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
  const ruleText = (rule: string) => l.rules[rule] ?? rule;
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
            <span className="rule-badge" data-rule={finding.rule_id}>{ruleText(finding.rule_id)}</span>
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
  const deferred = useDeferredValue(layerInput);
  const compute = active && enabled;
  const plan = useMemo(
    () => (compute ? targetedReviewPlan(deferred.draft) : EMPTY_TARGETED_PLAN),
    [compute, deferred.draft],
  );
  const summary = useMemo(
    () => (compute ? prioritizeTargetedSegments(deferred.draft, deferred.targetedReview) : EMPTY_TARGETED_SUMMARY),
    [compute, deferred.draft, deferred.targetedReview],
  );
  const long = useMemo(() => (compute ? isLong(deferred.draft) : false), [compute, deferred.draft]);
  const focusedTermIndices = useMemo(() => {
    if (!compute || !long || !summary.flagged.length) return EMPTY_SEGMENT_INDICES;
    const tPlan = termPlan(deferred.semantic.long, { draft: deferred.draft, basis: deferred.basis, features: deferred.reviewFeatures });
    return focusedTermOrder(tPlan.order, summary.flagged);
  }, [compute, long, summary.flagged, deferred.semantic.long, deferred.draft, deferred.basis, deferred.reviewFeatures]);
  const focusedSemanticViews = useMemo(() => {
    if (!compute || !semanticOn || !summary.flagged.length) return EMPTY_PAIR_VIEWS;
    const { items } = semanticSegmentViews(deferred.draft, deferred.semantic, deferred.basis, deferred.reviewFeatures) as { items: PairView[] };
    const byIndex = new Map<number, PairView>(items.filter(v => v.pair.status === 'ready').map(v => [v.pair.index, v]));
    return summary.flagged.flatMap(flag => {
      const view = byIndex.get(flag.index);
      return view ? [view] : [];
    });
  }, [compute, semanticOn, summary.flagged, deferred.draft, deferred.semantic, deferred.basis, deferred.reviewFeatures]);
  if (!enabled) return null;

  const running = targetedReview.phase === 'running';
  const expanded = userExpanded ?? (running || summary.flagged.length > 0 || targetedReview.phase === 'failed');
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
  const sliceSource = createScalarSlicer(deferred.draft.source);

  function startFocusedTermRun() {
    const live = doc.getSnapshot();
    const liveFeatures = sessionReviewFeatures(live.capabilities);
    const liveSummary = prioritizeTargetedSegments(live.draft, live.targetedReview);
    if (!liveSummary.flagged.length) return;
    const livePlan = termPlan(live.semantic.long, { draft: live.draft, basis: live.basis, features: liveFeatures });
    const indices = focusedTermOrder(livePlan.order, liveSummary.flagged);
    if (indices.length) doc.startTermRun(indices);
  }

  function startFocusedSemanticRun() {
    const live = doc.getSnapshot();
    const liveFeatures = sessionReviewFeatures(live.capabilities);
    const liveSummary = prioritizeTargetedSegments(live.draft, live.targetedReview);
    if (!liveSummary.flagged.length) return;
    const { items } = semanticSegmentViews(live.draft, live.semantic, live.basis, liveFeatures) as { items: PairView[] };
    const byIndex = new Map<number, PairView>(items.filter(v => v.pair.status === 'ready').map(v => [v.pair.index, v]));
    const views = liveSummary.flagged.flatMap(flag => {
      const view = byIndex.get(flag.index);
      return view ? [view] : [];
    });
    if (views.length) doc.startSemanticRun(views, lang);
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
    {expanded && <>
      <p className="track-note">{l.trNote}</p>
      {plan.items.length === 0 ? <p className="track-note">{l.trNone}</p> : <>
        {usesSharedQuota() && <p className="run-estimate">{fill(l.trCost, { n: plan.batches.length })}</p>}
        <div className="actions">
          <button type="button" className="secondary-button" disabled={running || reviewsClosed || plan.batches.length === 0} onClick={() => void doc.runTargetedReview()}>
            {running ? l.trRunning : fill(summary.checked ? l.trRerun : l.trRun, { n: plan.items.length - plan.skipped.length })}
          </button>
          {long && focusedTermIndices.length > 0 && (
            <button type="button" className="secondary-button" disabled={runActive || reviewsClosed} onClick={startFocusedTermRun}>
              {fill(l.trFocusTerm, { n: focusedTermIndices.length })}
            </button>
          )}
          {semanticOn && focusedSemanticViews.length > 0 && (
            <button type="button" className="secondary-button" disabled={runActive || translationClosed} onClick={startFocusedSemanticRun}>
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
        const span: Span = {
          start: flag.sourceStart,
          end: flag.sourceEnd,
          text: sliceSource(flag.sourceStart, flag.sourceEnd),
        };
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
            <button type="button" className="text-button" onClick={() => locate('source', span)}>{m.review.jumpSource}</button>
            {long && <button type="button" className="text-button" onClick={() => { if (doc.getSnapshot().draft === deferred.draft) doc.selectLongSegment(flag.index); }}>{l.trSelectSegment}</button>}
          </div>
        </article>;
      })}
      {summary.flagged.length > shown.length && <p className="track-note">{fill(sm.longTermsMore, { n: summary.flagged.length - shown.length })}</p>}
    </>}
  </section>;
});

/**
 * Constrained repair preview (`targeted-repair-v1`): calls `/api/reviews/repair-preview`, displays `safe_to_apply`,
 * verdict, `term_effect`, and `new_layer1_issues`, and applies to the in-memory edit buffer only on explicit confirmation.
 */
export function RepairPreviewBox({ doc, snapshot, lang, pool, segmentIndex, targetSpan, replacement, onApplied }: {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  pool: PoolView;
  segmentIndex: number;
  targetSpan: Span;
  replacement: string;
  onApplied?: () => void;
}) {
  const targetKey = `${segmentIndex}:${targetSpan.start}:${targetSpan.end}:${targetSpan.text}:${replacement}`;
  const [loadingKey, setLoadingKey] = useState<string | null>(null);
  const [preview, setPreview] = useState<RepairPreviewResult | null>(null);
  const [error, setError] = useState<{ key: string; reason: string; requestId?: string } | null>(null);
  const reqGenRef = useRef(0);
  useEffect(() => {
    reqGenRef.current += 1;
    return () => { reqGenRef.current += 1; };
  }, [targetKey]);
  const enabled = hasTargetedRepairCapability(snapshot.capabilities);
  if (!enabled) return null;

  const loading = loadingKey === targetKey;
  const activeError = error?.key === targetKey ? error : null;
  const l = semanticMsg(lang).layers;
  const sm = semanticMsg(lang);
  const m = msg(lang);
  const reviewsClosed = pool.kind === 'success' && pool.data.reviews.remaining === 0;
  const currentCore = doc.segmentTargetCore(segmentIndex);
  const currentMatches = preview !== null
    && preview.segmentIndex === segmentIndex
    && preview.replacement === replacement
    && preview.targetSpan.start === targetSpan.start
    && preview.targetSpan.end === targetSpan.end
    && preview.targetSpan.text === targetSpan.text
    && currentCore !== null
    && currentCore === preview.targetCoreBefore;
  const activePreview = currentMatches ? preview : null;
  const stalePreview = preview !== null && !currentMatches && preview.segmentIndex === segmentIndex && preview.replacement === replacement;
  const canConfirm = activePreview !== null && canApplyRepairPreview(activePreview, currentCore);

  async function runPreview() {
    const gen = ++reqGenRef.current;
    const key = targetKey;
    setLoadingKey(key);
    setError(null);
    const out = await doc.previewTargetedRepair({ segmentIndex, targetSpan, replacement });
    if (reqGenRef.current !== gen) return;
    setLoadingKey(null);
    if (!out.ok) {
      setPreview(null);
      setError({ key, reason: out.reason, ...(out.requestId ? { requestId: out.requestId } : {}) });
      return;
    }
    setPreview(out.preview);
  }

  function confirmApply() {
    if (!activePreview) return;
    const outcome = doc.applyPreviewedRepair(activePreview);
    if (outcome.applied) {
      setPreview(null);
      setError(null);
      onApplied?.();
    }
  }

  const errorText = activeError
    ? ((m.rMsg as Record<string, string>)[activeError.reason] ?? (m.tMsg as Record<string, string>)[activeError.reason] ?? m.rMsg.fallback)
    : '';
  const errorDetails = activeError
    ? failureDetails(lang, { kind: 'review', reason: activeError.reason, requestId: activeError.requestId })
    : [];
  const termEffectText = activePreview
    ? (activePreview.termEffect === 'none'
      ? l.rpTermNone
      : (sm.termEffects[activePreview.termEffect] || activePreview.termEffect))
    : '';

  return <div className="repair-preview" data-repair-preview="true">
    <div className="finding-actions">
      <button type="button" className="text-button" disabled={loading || reviewsClosed || !replacement.trim()} onClick={() => void runPreview()}>
        {loading ? l.rpRunning : l.rpButton}
      </button>
      {activePreview && (
        <button type="button" className="text-button" onClick={() => { setPreview(null); setError(null); }}>{l.rpClose}</button>
      )}
    </div>
    {activeError && <p className="review-stale" role="status">{fill(l.rpFailed, { reason: errorText })}{errorDetails.length ? ` ${errorDetails.join(' ')}` : ''}</p>}
    {stalePreview && <p className="track-note" role="status">{l.rpStale}</p>}
    {activePreview && (
      <div
        className="repair-preview-card"
        role="status"
        aria-live="polite"
        data-safe={activePreview.safeToApply ? 'true' : 'false'}
        data-verdict={activePreview.verdict}
        data-term-effect={activePreview.termEffect}
      >
        <p className={activePreview.safeToApply ? 'review-current' : 'review-stale'}>
          <strong>{activePreview.safeToApply ? l.rpSafe : l.rpBlocked}</strong>
        </p>
        <p className="review-excerpt"><del>{activePreview.targetSpan.text}</del> → <ins>{activePreview.replacement}</ins></p>
        <p className="track-note">{l.rpTermLabel}{termEffectText}</p>
        <p className="track-note">
          {l.rpLayer1Label}
          {activePreview.newLayer1Issues.length === 0
            ? l.rpLayer1None
            : activePreview.newLayer1Issues.map(rule => l.rules[rule] ?? rule).join(lang === 'en' ? ', ' : '、')}
        </p>
        {activePreview.resolvedRules.length > 0 && (
          <p className="track-note">
            {l.rpResolvedLabel}
            {activePreview.resolvedRules.map(rule => l.rules[rule] ?? rule).join(lang === 'en' ? ', ' : '、')}
          </p>
        )}
        {activePreview.attributionCleared && <p className="track-note">{l.rpAttributionCleared}</p>}
        <p className="track-note">{l.rpNoPersistNote}</p>
        <div className="actions">
          <button type="button" className="primary-button" disabled={!canConfirm} onClick={confirmApply}>
            {l.rpConfirmApply}
          </button>
        </div>
      </div>
    )}
  </div>;
}

const CONSISTENCY_SHOWN = 40;
const CONSISTENCY_JUMPS_SHOWN = 6;

/**
 * Pure client-side 0-LLM cross-segment consistency LQA panel with single-step undoable
 * selective propagation. Stays completely silent (`null`) when there are no conflicts.
 */
export const ConsistencyLqaLayer = memo(function ConsistencyLqaLayer({
  lang,
  locate,
  scan,
  scanError = false,
  onPreview,
  active = true,
}: {
  lang: UiLanguage;
  locate: (side: 'source' | 'target', span: Span) => void;
  scan: ConsistencyScanResult;
  scanError?: boolean;
  onPreview: (request: ConsistencyPropagationRequest) => void;
  active?: boolean;
}) {
  if (!active || (!scan.issues.length && !scanError && !scan.truncated)) return null;
  const c = msg(lang).consistency;
  const shown = scan.issues.slice(0, CONSISTENCY_SHOWN);

  const formatSegmentList = (indices: readonly number[]) =>
    indices.map(index => String(index + 1)).join(c.segmentJoiner);

  const jumpToSegment = (sourceSpan: Span | null, targetSpan: Span | null) => {
    if (targetSpan) locate('target', targetSpan);
    else if (sourceSpan) locate('source', sourceSpan);
  };

  const renderIssue = (issue: ConsistencyIssue) => {
    if (issue.kind === 'source_rendering_inconsistency') {
      const variantsText = issue.variants
        .map(v => fill(c.variantSummary, {
          target: v.display,
          segments: formatSegmentList(v.segmentIndices),
          count: v.count,
        }))
        .join(c.variantJoiner);

      return <article className="structure-segment consistency-item" key={issue.id} data-consistency-kind="inconsistency">
        <p className="result-summary">
          <span className="rule-badge">{c.sourceInconsistencyBadge}</span>{' '}
          {fill(c.inconsistencySummary, { source: issue.source, n: issue.variants.length, variants: variantsText })}
        </p>
        <div className="consistency-variants">
          {issue.variants.map(variant => {
            const visibleOccs = variant.occurrences.slice(0, CONSISTENCY_JUMPS_SHOWN);
            const extraOccs = variant.occurrences.length - visibleOccs.length;
            return <div className="consistency-variant-row" key={variant.key}>
              <div className="consistency-jumps">
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => onPreview({ kind: issue.kind, source: issue.source, chosenTarget: variant.display })}
                >
                  {fill(c.unifyTo, { target: variant.display })}
                </button>
                {visibleOccs.map(occ => (
                  <button
                    type="button"
                    className="text-button"
                    key={occ.segmentIndex}
                    onClick={() => jumpToSegment(occ.sourceSpan, occ.targetSpan)}
                  >
                    {fill(c.jumpSegment, { n: occ.segmentIndex + 1 })}
                  </button>
                ))}
                {extraOccs > 0 && <span className="track-note">{fill(c.jumpMore, { n: extraOccs })}</span>}
              </div>
            </div>;
          })}
        </div>
      </article>;
    }

    const visibleSegs = issue.segments.slice(0, CONSISTENCY_JUMPS_SHOWN);
    const extraSegs = issue.segments.length - visibleSegs.length;
    return <article className="structure-segment consistency-item" key={issue.id} data-consistency-kind="termbase_drift">
      <p className="result-summary">
        <span className="rule-badge">{c.termbaseDriftBadge}</span>{' '}
        {fill(c.termbaseDriftSummary, {
          source: issue.source,
          target: issue.expectedTarget,
          segments: formatSegmentList(issue.segmentIndices),
        })}
      </p>
      <div className="consistency-jumps">
        <button
          type="button"
          className="secondary-button"
          onClick={() => onPreview(issue)}
        >
          {fill(c.applyTermbase, { target: issue.expectedTarget })}
        </button>
        {visibleSegs.map(seg => (
          <button
            type="button"
            className="text-button"
            key={seg.segmentIndex}
            onClick={() => jumpToSegment(seg.sourceSpan, seg.targetSpan)}
          >
            {fill(c.jumpSegment, { n: seg.segmentIndex + 1 })}
          </button>
        ))}
        {extraSegs > 0 && <span className="track-note">{fill(c.jumpMore, { n: extraSegs })}</span>}
      </div>
    </article>;
  };

  // An empty section here would still put a divider above the first real one.
  if (!scan.issues.length && !scan.truncated && !scanError) return null;
  return <section className="layer-panel layer-consistency" aria-labelledby={scan.issues.length > 0 ? 'consistency-lqa-title' : undefined} data-layer="consistency">
    {scan.issues.length > 0 && <div className="track-head">
      <h3 id="consistency-lqa-title">{fill(c.title, { n: scan.issues.length })}</h3>
      <p className="track-note">{c.note}</p>
    </div>}
    {scan.truncated && (
      <p className="track-note" role="status" data-consistency-truncated="true">
        {c.scanTruncated}
      </p>
    )}
    {scanError && (
      <p className="track-note" role="alert">
        {c.scanFailed}
      </p>
    )}
    {shown.map(renderIssue)}
    {scan.issues.length > shown.length && (
      <p className="track-note">{fill(c.moreIssues, { shown: shown.length, total: scan.issues.length })}</p>
    )}
  </section>;
});
