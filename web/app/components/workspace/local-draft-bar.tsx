'use client';

import { draftSnippet, formatDraftTimestamp, type LocalDraftRecord } from '../../../lib/local-draft';
import { fill, msg } from '../../../lib/messages';
import type { UiLanguage } from '../../../lib/ui-language';
import type { LocalDraftControls } from './use-local-draft';

function draftMeta(item: LocalDraftRecord, lang: UiLanguage): string {
  return [formatDraftTimestamp(item.savedAt, lang), draftSnippet(item.text)]
    .filter(Boolean)
    .join(' · ');
}

export function LocalDraftBar({
  lang,
  localDraft,
}: {
  lang: UiLanguage;
  localDraft: LocalDraftControls;
}) {
  const ld = msg(lang).localDraft;
  const { supported, enabled, status, savedAt, recoverable } = localDraft;

  let statusLine = '';
  if (!supported) statusLine = ld.unsupported;
  else if (status === 'off') statusLine = ld.offHint;
  else if (status === 'idle') statusLine = ld.idleHint;
  else if (status === 'saving') statusLine = ld.saving;
  else if (status === 'saved' && savedAt !== null) {
    statusLine = fill(ld.savedAt, { time: formatDraftTimestamp(savedAt, lang) });
  } else if (status === 'cleared') statusLine = ld.cleared;

  const errorLine = status === 'quota'
    ? ld.errorQuota
    : status === 'failed'
      ? ld.errorFailed
      : '';
  const showClear = enabled && (
    status === 'saved'
    || recoverable.length > 0
    || status === 'quota'
    || status === 'failed'
  );

  return (
    <div className="local-draft-area" data-testid="local-draft-area">
      <div className="local-draft-bar">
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
          <span className="local-draft-status" role="status" data-testid="local-draft-status">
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
      {errorLine && (
        <p className="local-draft-error" role="alert" data-testid="local-draft-error">
          {errorLine}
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
          <ul className="local-draft-recovery-list">
            {recoverable.map(item => (
              <li key={item.id} className="local-draft-recovery-item">
                <span className="local-draft-recovery-meta">{draftMeta(item, lang)}</span>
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
        </div>
      )}
    </div>
  );
}
