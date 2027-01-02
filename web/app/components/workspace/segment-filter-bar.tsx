'use client';

import { memo, useMemo, useState } from 'react';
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

type FeedbackState = { kind: 'notice' | 'error'; text: string } | null;

export type FilterUiState = {
  resetSignal: number;
  filter: SegmentFilterKind;
  query: string;
  expanded: boolean;
  listOpen: boolean;
  feedback: FeedbackState;
};

type Props = {
  lang: UiLanguage;
  rows: readonly SegmentStatusRow[];
  snapshotStamp: SegmentRowSnapshotStamp;
  stale: boolean;
  activeSegmentIndex: number;
  resetSignal: number;
  tmBusy: boolean;
  tmStorageUnavailable: boolean;
  savedUi?: FilterUiState | null;
  onUiChange?: (updater: (prev: FilterUiState | null) => FilterUiState) => void;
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

function initialUiState(resetSignal: number): FilterUiState {
  return {
    resetSignal,
    filter: 'all',
    query: '',
    expanded: false,
    listOpen: false,
    feedback: null,
  };
}

export const SegmentFilterBar = memo(function SegmentFilterBar({
  lang,
  rows,
  snapshotStamp,
  stale,
  activeSegmentIndex,
  resetSignal,
  tmBusy,
  tmStorageUnavailable,
  savedUi,
  onUiChange,
  onJumpTo,
  onSelectSegment,
  onConfirmSegment,
  onBatchConfirm,
}: Props) {
  const m = msg(lang);
  const f = m.segmentFilter;
  const w = m.workspace;
  const [localUi, setLocalUi] = useState<FilterUiState>(() => initialUiState(resetSignal));
  const raw = onUiChange ? (savedUi ?? initialUiState(resetSignal)) : localUi;
  const current = raw.resetSignal === resetSignal ? raw : initialUiState(resetSignal);
  const { filter, query, expanded, listOpen: showList, feedback } = current;
  const updateUi = (patch: Partial<Omit<FilterUiState, 'resetSignal'>>) => {
    const apply = (prev: FilterUiState | null): FilterUiState => ({
      ...(prev && prev.resetSignal === resetSignal ? prev : initialUiState(resetSignal)),
      ...patch,
    });
    if (onUiChange) onUiChange(apply);
    else setLocalUi(apply);
  };

  const counts = useMemo(() => countSegmentStatuses(rows), [rows]);
  const filteredRows = useMemo(() => showList ? filterSegmentRows(rows, filter, query) : [], [showList, rows, filter, query]);
  const eligibleRows = useMemo(() => selectBatchConfirmEligible(filteredRows), [filteredRows]);

  if (rows.length <= 1) return null;

  const shownRows = expanded ? filteredRows : filteredRows.slice(0, VISIBLE_ROW_CAP);
  const hasMore = filteredRows.length > VISIBLE_ROW_CAP;
  const actionsDisabled = tmBusy || tmStorageUnavailable || stale;

  async function handleBatchConfirm() {
    if (eligibleRows.length === 0 || actionsDisabled) return;
    const result = await onBatchConfirm(eligibleRows, snapshotStamp);
    if (result.stoppedError === 'stale_snapshot') {
      updateUi({ feedback: { kind: 'error', text: f.staleSnapshot } });
      return;
    }
    if (result.stoppedError === 'storage_error') {
      updateUi({ feedback: { kind: 'error', text: f.batchConfirmFailed } });
      return;
    }
    if (result.confirmedCount === 0 && (result.stoppedError === 'list_full' || result.stoppedError === 'list_too_large')) {
      updateUi({ feedback: { kind: 'error', text: f.batchConfirmLimit } });
      return;
    }
    if (result.confirmedCount > 0 && result.stoppedError) {
      updateUi({ feedback: { kind: 'error', text: fill(f.batchConfirmedCap, { n: result.confirmedCount }) } });
      return;
    }
    if (result.confirmedCount > 0) {
      updateUi({ feedback: { kind: 'notice', text: fill(f.batchConfirmed, { n: result.confirmedCount }) } });
    }
  }

  async function handleConfirmOne(row: SegmentStatusRow) {
    if (actionsDisabled) return;
    const outcome = await onConfirmSegment(row, snapshotStamp);
    if (!outcome.ok) {
      if (outcome.error === 'stale_snapshot') {
        updateUi({ feedback: { kind: 'error', text: f.staleSnapshot } });
      } else if (outcome.error === 'storage_unavailable' || outcome.error === 'storage_error') {
        updateUi({ feedback: { kind: 'error', text: f.batchConfirmFailed } });
      } else if (outcome.error === 'list_full' || outcome.error === 'list_too_large') {
        updateUi({ feedback: { kind: 'error', text: f.batchConfirmLimit } });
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
        <button
          type="button"
          className="text-button layer-toggle-btn"
          aria-expanded={showList}
          onClick={() => updateUi({ listOpen: !showList })}
        >
          {showList ? w.lookupHide : w.lookupShow}
        </button>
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
              updateUi({ filter: kind, expanded: false, listOpen: true });
            }}
          >
            <span>{f.filters[kind]}</span>
            <span className="segment-filter-badge">{counts[kind]}</span>
          </button>
        ))}
      </div>

      {showList && <>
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
                updateUi({ query: event.target.value, expanded: false, listOpen: true });
              }}
            />
            {query && (
              <button
                type="button"
                className="text-button segment-filter-clear"
                aria-label={f.searchClear}
                onClick={() => updateUi({ query: '' })}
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

        {feedback && (
          <p
            className={feedback.kind === 'error' ? 'my-terms-feedback my-terms-error' : 'my-terms-feedback'}
            data-testid="segment-filter-feedback"
            role={feedback.kind === 'error' ? 'alert' : 'status'}
          >
            {feedback.text}
          </p>
        )}

        {filteredRows.length === 0 ? (
          <p className="track-note segment-filter-empty" data-testid="segment-filter-empty">{f.empty}</p>
        ) : (
          <>
            <ol className="segment-filter-list" role="list" data-testid="segment-filter-list">
              {shownRows.map(row => {
                const isCurrent = row.index === activeSegmentIndex;
                const canConfirmOne = row.confirmable && !row.tmConfirmed;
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
                      disabled={stale}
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
                onClick={() => updateUi({ expanded: !expanded })}
              >
                {expanded
                  ? f.collapseList
                  : fill(f.showMore, { shown: VISIBLE_ROW_CAP, total: filteredRows.length })}
              </button>
            )}
          </>
        )}
      </>}
    </section>
  );
});
