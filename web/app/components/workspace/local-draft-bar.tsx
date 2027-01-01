'use client';

import { formatDraftTimestamp, type LocalDraftSummary } from '../../../lib/local-draft';
import { fill, msg } from '../../../lib/messages';
import type { UiLanguage } from '../../../lib/ui-language';
import type { LocalDraftControls, LocalDraftStatus, RecoveryError } from './use-local-draft';

const VISIBLE_RECOVERY_LIMIT = 3;

function RecoveryList({
  items,
  lang,
  localDraft,
}: {
  items: readonly LocalDraftSummary[];
  lang: UiLanguage;
  localDraft: LocalDraftControls;
}) {
  const ld = msg(lang).localDraft;
  return (
    <ul className="local-draft-recovery-list">
      {items.map(item => {
        const meta = [formatDraftTimestamp(item.savedAt, lang), item.snippet]
          .filter(Boolean)
          .join(' · ');
        return (
          <li key={item.id} className="local-draft-recovery-item">
            <span className="local-draft-recovery-meta">{meta}</span>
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
        );
      })}
    </ul>
  );
}

export function LocalDraftBar({
  lang,
  quick = false,
  saveStateText,
  localDraft,
}: {
  lang: UiLanguage;
  quick?: boolean;
  saveStateText?: string;
  localDraft: LocalDraftControls;
}) {
  const ld = msg(lang).localDraft;
  const { supported, enabled, status, recoveryError, savedAt, recoverable } = localDraft;

  const errorLines: Partial<Record<LocalDraftStatus | RecoveryError, string>> = {
    quota: ld.errorQuota,
    too_large: ld.errorTooLarge,
    failed: ld.errorFailed,
    not_serializable: ld.errorNotSerializable,
    delete_failed: ld.errorDeleteFailed,
    restore_failed: ld.errorRestoreFailed,
    restore_missing: ld.errorRestoreMissing,
  };
  const errorLine = [errorLines[status], recoveryError && errorLines[recoveryError]].filter(Boolean).join(' ');

  if (quick && recoverable.length === 0 && !errorLine) return null;

  let statusLine = '';
  if (!supported) statusLine = ld.unsupported;
  else if (status === 'off') statusLine = ld.offHint;
  else if (status === 'idle') statusLine = ld.idleHint;
  else if (status === 'saving') statusLine = ld.saving;
  else if (status === 'saved' && savedAt !== null) {
    statusLine = fill(ld.savedAt, { time: formatDraftTimestamp(savedAt, lang) });
  } else if (status === 'cleared') statusLine = ld.cleared;

  const showClear = enabled && (savedAt !== null || recoverable.length > 0 || Boolean(errorLine));
  const primary = recoverable.slice(0, VISIBLE_RECOVERY_LIMIT);
  const folded = recoverable.slice(VISIBLE_RECOVERY_LIMIT);

  return (
    <div className="local-draft-area" data-testid="local-draft-area">
      {!quick && (
        <div className="local-draft-bar">
          <span className="manuscript-save-state" role="status">{saveStateText}</span>
          <label className="inline-check local-draft-toggle">
            <input
              type="checkbox"
              data-testid="local-draft-toggle"
              disabled={!supported}
              checked={enabled}
              onChange={event => localDraft.toggleEnabled(event.target.checked)}
            />
            <span>{ld.toggleLabel}</span>
          </label>
          {statusLine && (
            <span className="local-draft-status" title={statusLine} role="status" data-testid="local-draft-status">
              {statusLine}
            </span>
          )}
          {showClear && (
            <button
              type="button"
              className="text-button local-draft-clear"
              data-testid="local-draft-clear"
              onClick={localDraft.clearStoredDraft}
            >
              {ld.clearButton}
            </button>
          )}
        </div>
      )}
      {errorLine && (
        <p className="local-draft-error" role="alert" data-testid="local-draft-error">
          {errorLine}
          {enabled && !quick && (status === 'quota' || status === 'failed') && (
            <button type="button" className="text-button" onClick={localDraft.retrySave}>{ld.retry}</button>
          )}
        </p>
      )}
      {recoverable.length > 0 && (
        <div
          className="local-draft-recovery"
          role="region"
          aria-label={ld.recoveryAria}
          data-testid="local-draft-recovery"
        >
          <p className="local-draft-recovery-title">{ld.recoveryTitle}</p>
          <RecoveryList items={primary} lang={lang} localDraft={localDraft} />
          {folded.length > 0 && (
            <details className="local-draft-more">
              <summary>{fill(ld.recoveryMore, { n: folded.length })}</summary>
              <RecoveryList items={folded} lang={lang} localDraft={localDraft} />
            </details>
          )}
        </div>
      )}
    </div>
  );
}
