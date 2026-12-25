'use client';

import { fill, msg } from '../../../lib/messages';
import { numberLocale, type UiLanguage } from '../../../lib/ui-language';
import type { LocalDraftControls } from './use-local-draft';

function formatDraftTime(timestamp: number, lang: UiLanguage): string {
  try {
    return new Date(timestamp).toLocaleTimeString(numberLocale(lang), {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hour12: false,
    });
  } catch {
    return '';
  }
}

export function LocalDraftBar({ lang, localDraft }: { lang: UiLanguage; localDraft: LocalDraftControls }) {
  const ld = msg(lang).localDraft;
  const { enabled, status, recoverable } = localDraft;

  const statusLine = status.kind === 'off'
    ? ld.offHint
    : status.kind === 'idle'
      ? ld.idleHint
      : status.kind === 'saving'
        ? ld.saving
        : status.kind === 'saved'
          ? fill(ld.savedAt, { time: formatDraftTime(status.updatedAt, lang) })
          : status.kind === 'cleared'
            ? ld.cleared
            : '';

  const errorLine = status.kind === 'error'
    ? ({
        quota: ld.errorQuota,
        unavailable: ld.errorUnavailable,
        too_large: ld.errorTooLarge,
        unserializable: ld.errorUnserializable,
        corrupted: ld.errorCorrupted,
      }[status.reason])
    : '';

  const showClear = enabled && (
    status.kind === 'saved'
    || recoverable.length > 0
    || (status.kind === 'error' && (status.reason === 'corrupted' || status.reason === 'quota'))
  );

  return (
    <div className="local-draft-area" data-testid="local-draft-area">
      <div className="local-draft-bar">
        <label className="inline-check local-draft-toggle">
          <input
            type="checkbox"
            data-testid="local-draft-toggle"
            checked={enabled}
            onChange={e => localDraft.toggleEnabled(e.target.checked)}
          />
          <span>{ld.toggleLabel}</span>
        </label>
        {statusLine && (
          <span className="local-draft-status" role="status" data-testid="local-draft-status">
            {statusLine}
          </span>
        )}
        {showClear && (
          <button
            type="button"
            className="text-button local-draft-clear"
            data-testid="local-draft-clear"
            onClick={() => localDraft.clearStoredDraft()}
          >
            {ld.clearButton}
          </button>
        )}
      </div>
      {errorLine && (
        <p className="local-draft-error" role="alert" data-testid="local-draft-error">
          {errorLine}
        </p>
      )}
      {recoverable.length > 0 && (
        <div className="local-draft-recovery" role="region" aria-label={ld.recoveryAria} data-testid="local-draft-recovery">
          <p className="local-draft-recovery-title">
            {recoverable.length === 1 ? ld.recoverySingle : fill(ld.recoveryMultiple, { n: recoverable.length })}
          </p>
          <ul className="local-draft-recovery-list">
            {recoverable.map(item => (
              <li key={item.id} className="local-draft-recovery-item">
                <span className="local-draft-recovery-meta">
                  {formatDraftTime(item.updatedAt, lang)}
                  {item.preview ? ` · ${item.preview}` : ''}
                </span>
                <span className="local-draft-recovery-actions">
                  <button
                    type="button"
                    className="secondary-button"
                    data-testid="local-draft-restore-btn"
                    onClick={() => localDraft.restoreDraft(item)}
                  >
                    {ld.restoreButton}
                  </button>
                  <button
                    type="button"
                    className="text-button"
                    data-testid="local-draft-delete-item-btn"
                    onClick={() => localDraft.deleteRecoverableDraft(item.id)}
                  >
                    {ld.deleteItemButton}
                  </button>
                </span>
              </li>
            ))}
          </ul>
          <button
            type="button"
            className="text-button"
            data-testid="local-draft-dismiss-btn"
            onClick={() => localDraft.dismissRecoverable()}
          >
            {ld.dismissButton}
          </button>
        </div>
      )}
    </div>
  );
}
