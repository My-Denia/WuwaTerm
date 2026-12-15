'use client';

import { useMemo, useState } from 'react';
import { fill, msg } from '../../../lib/messages';
import type { UiLanguage } from '../../../lib/ui-language';
import type { Span } from '../../../lib/workbench-model';
import {
  SEGMENT_FILTER_KINDS,
  countSegmentStatuses,
  filterSegmentRows,
  selectBatchConfirmEligible,
  type SegmentFilterKind,
  type SegmentRowSnapshotStamp,
  type SegmentStatusRow,
} from '../../../lib/workbench-segment-filter';

const VISIBLE_ROW_CAP = 80;

type FeedbackState = { kind: 'notice' | 'error'; text: string; resetSignal: number } | null;

type Props = {
  lang: UiLanguage;
  rows: readonly SegmentStatusRow[];
  snapshotStamp: SegmentRowSnapshotStamp;
  stale: boolean;
  activeSegmentIndex: number;
  resetSignal: number;
  autoPropagateOnConfirm: boolean;
  onAutoPropagateOnConfirmChange: (enabled: boolean) => void;
  tmBusy: boolean;
  tmStorageUnavailable: boolean;
  onJumpTo: (side: 'source' | 'target', span: Span) => void;
  onSelectSegment: (index: number) => void;
  onConfirmSegment: (
    row: SegmentStatusRow,
    stamp: SegmentRowSnapshotStamp,
  ) => Promise<{ ok: true; status: 'added' | 'updated' } | { ok: false; error: string }>;
  onBatchConfirm: (
    rows: readonly SegmentStatusRow[],
    stamp: SegmentRowSnapshotStamp,
  ) => Promise<{
    confirmedCount: number;
    stoppedError: 'list_full' | 'list_too_large' | 'storage_error' | 'stale_snapshot' | null;
  }>;
};

function previewLine(text: string): string {
  return text.replace(/\s+/gu, ' ').trim();
}

export function SegmentFilterBar({
  lang,
  rows,
  snapshotStamp,
  stale,
  activeSegmentIndex,
  resetSignal,
  autoPropagateOnConfirm,
  onAutoPropagateOnConfirmChange,
  tmBusy,
  tmStorageUnavailable,
  onJumpTo,
  onSelectSegment,
  onConfirmSegment,
  onBatchConfirm,
}: Props) {
  const m = msg(lang);
  const f = m.segmentFilter;
  const [filter, setFilter] = useState<SegmentFilterKind>('all');
  const [query, setQuery] = useState('');
  const [expanded, setExpanded] = useState(false);
  const [feedback, setFeedback] = useState<FeedbackState>(null);
  const [resetSeen, setResetSeen] = useState(resetSignal);

  if (resetSeen !== resetSignal) {
    setResetSeen(resetSignal);
    setFilter('all');
    setQuery('');
    setExpanded(false);
    setFeedback(null);
  }

  const counts = useMemo(() => countSegmentStatuses(rows), [rows]);
  const filteredRows = useMemo(() => filterSegmentRows(rows, filter, query), [rows, filter, query]);
  const eligibleRows = useMemo(() => selectBatchConfirmEligible(filteredRows), [filteredRows]);

  if (rows.length <= 1) return null;

  const shownRows = expanded ? filteredRows : filteredRows.slice(0, VISIBLE_ROW_CAP);
  const hasMore = filteredRows.length > VISIBLE_ROW_CAP;
  const visibleFeedback = feedback && feedback.resetSignal === resetSignal ? feedback : null;
  const actionsDisabled = tmBusy || tmStorageUnavailable || stale;

  async function handleBatchConfirm() {
    if (eligibleRows.length === 0 || actionsDisabled) return;
    const result = await onBatchConfirm(eligibleRows, snapshotStamp);
    if (result.stoppedError === 'stale_snapshot') {
      setFeedback({ kind: 'error', text: f.staleSnapshot, resetSignal });
      return;
    }
    if (result.stoppedError === 'storage_error') {
      setFeedback({ kind: 'error', text: f.batchConfirmFailed, resetSignal });
      return;
    }
    if (result.confirmedCount === 0 && (result.stoppedError === 'list_full' || result.stoppedError === 'list_too_large')) {
      setFeedback({ kind: 'error', text: f.batchConfirmLimit, resetSignal });
      return;
    }
    if (result.confirmedCount > 0 && result.stoppedError) {
      setFeedback({
        kind: 'error',
        text: fill(f.batchConfirmedCap, { n: result.confirmedCount }),
        resetSignal,
      });
      return;
    }
    if (result.confirmedCount > 0) {
      setFeedback({
        kind: 'notice',
        text: fill(f.batchConfirmed, { n: result.confirmedCount }),
        resetSignal,
      });
    }
  }

  async function handleConfirmOne(row: SegmentStatusRow) {
    if (actionsDisabled) return;
    const outcome = await onConfirmSegment(row, snapshotStamp);
    if (!outcome.ok) {
      if (outcome.error === 'stale_snapshot') {
        setFeedback({ kind: 'error', text: f.staleSnapshot, resetSignal });
      } else if (outcome.error === 'storage_unavailable' || outcome.error === 'storage_error') {
        setFeedback({ kind: 'error', text: f.batchConfirmFailed, resetSignal });
      } else if (outcome.error === 'list_full' || outcome.error === 'list_too_large') {
        setFeedback({ kind: 'error', text: f.batchConfirmLimit, resetSignal });
      }
    }
  }

  return (
    <section
      className="segment-filter-bar"
      aria-label={f.aria}
      data-testid="segment-filter-bar"
    >
      <div className="segment-filter-head">
        <h3>{f.title}</h3>
        <label className="inline-check segment-filter-propagate" title={f.autoPropagateHint}>
          <input
            type="checkbox"
            data-testid="auto-propagate-toggle"
            checked={autoPropagateOnConfirm}
            onChange={event => onAutoPropagateOnConfirmChange(event.target.checked)}
          />
          <span>{f.autoPropagateToggle}</span>
        </label>
      </div>

      <div className="segment-filter-chips" role="group" aria-label={f.filtersAria}>
        {SEGMENT_FILTER_KINDS.map(kind => (
          <button
            key={kind}
            type="button"
            className="concordance-chip segment-filter-chip"
            aria-pressed={filter === kind}
            aria-label={fill(f.filterAria, { label: f.filters[kind], n: counts[kind] })}
            data-segment-filter={kind}
            data-segment-count={counts[kind]}
            onClick={() => {
              setFilter(kind);
              setExpanded(false);
            }}
          >
            <span>{f.filters[kind]}</span>
            <span className="segment-filter-badge">{counts[kind]}</span>
          </button>
        ))}
      </div>

      <div className="segment-filter-controls">
        <div className="segment-filter-search-wrap">
          <input
            type="search"
            className="segment-filter-search"
            data-testid="segment-filter-search"
            aria-label={f.searchLabel}
            placeholder={f.searchPlaceholder}
            value={query}
            onChange={event => {
              setQuery(event.target.value);
              setExpanded(false);
            }}
          />
          {query && (
            <button
              type="button"
              className="text-button segment-filter-clear"
              aria-label={f.searchClear}
              onClick={() => setQuery('')}
            >
              ×
            </button>
          )}
        </div>
        {eligibleRows.length > 0 && (
          <button
            type="button"
            className="secondary-button segment-batch-confirm-btn"
            data-testid="batch-confirm-clean-btn"
            disabled={actionsDisabled}
            onClick={() => void handleBatchConfirm()}
          >
            {tmBusy ? f.batchConfirming : fill(f.batchConfirmButton, { n: eligibleRows.length })}
          </button>
        )}
      </div>

      {visibleFeedback && (
        <p
          className={visibleFeedback.kind === 'error' ? 'my-terms-feedback my-terms-error' : 'my-terms-feedback'}
          data-testid="segment-filter-feedback"
          role={visibleFeedback.kind === 'error' ? 'alert' : 'status'}
        >
          {visibleFeedback.text}
        </p>
      )}

      {filteredRows.length === 0 ? (
        <p className="track-note segment-filter-empty" data-testid="segment-filter-empty">{f.empty}</p>
      ) : (
        <>
          <ol className="segment-filter-list" role="list" data-testid="segment-filter-list">
            {shownRows.map(row => {
              const isCurrent = row.index === activeSegmentIndex;
              const canConfirmOne = row.aligned && row.targetText.trim().length > 0 && !row.tmConfirmed;
              return (
                <li
                  key={row.index}
                  className="segment-filter-row"
                  data-segment-index={row.index}
                  data-current={isCurrent ? 'true' : undefined}
                  data-confirmed={row.tmConfirmed ? 'true' : undefined}
                  data-has-issue={row.hasIssue ? 'true' : undefined}
                >
                  <button
                    type="button"
                    className="segment-filter-jump"
                    onClick={() => {
                      onSelectSegment(row.index);
                      onJumpTo('source', row.sourceSpan);
                    }}
                  >
                    <span className="segment-filter-num">{fill(f.segmentJump, { n: row.index + 1 })}</span>
                    <span className="segment-filter-preview">
                      <span className="segment-filter-src">{previewLine(row.sourceText)}</span>
                      <span className="segment-filter-tgt">
                        {row.targetText.trim()
                          ? previewLine(row.targetText)
                          : (row.aligned ? f.untranslatedPlaceholder : f.unalignedNote)}
                      </span>
                    </span>
                  </button>
                  <div className="segment-filter-meta">
                    {row.untranslated && <span className="segment-state-pill" data-kind="untranslated">{f.badgeUntranslated}</span>}
                    {row.hasL1Issue && <span className="segment-state-pill" data-kind="issue">{fill(f.badgeL1, { n: row.l1Count })}</span>}
                    {row.hasTermIssue && <span className="segment-state-pill" data-kind="issue">{fill(f.badgeTerm, { n: row.termCount })}</span>}
                    {row.hasConsistencyIssue && <span className="segment-state-pill" data-kind="issue">{fill(f.badgeConsistency, { n: row.consistencyCount })}</span>}
                    {row.dirty && <span className="segment-state-pill" data-kind="dirty">{f.badgeDirty}</span>}
                    {row.tmConfirmed && <span className="segment-state-pill" data-kind="confirmed">{f.badgeConfirmed}</span>}
                    {canConfirmOne && (
                      <button
                        type="button"
                        className="text-button segment-confirm-one-btn"
                        disabled={actionsDisabled}
                        aria-label={fill(f.confirmOneAria, { n: row.index + 1 })}
                        onClick={() => void handleConfirmOne(row)}
                      >
                        {f.confirmOne}
                      </button>
                    )}
                  </div>
                </li>
              );
            })}
          </ol>
          {hasMore && (
            <button
              type="button"
              className="text-button segment-filter-more"
              onClick={() => setExpanded(prev => !prev)}
            >
              {expanded
                ? f.collapseList
                : fill(f.showMore, { shown: VISIBLE_ROW_CAP, total: filteredRows.length })}
            </button>
          )}
        </>
      )}
    </section>
  );
}
