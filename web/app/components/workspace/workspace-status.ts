import { failureDetails, llmFailureDetailMessage, msg } from '../../../lib/messages.ts';
import { semanticMsg } from '../../../lib/semantic-messages.ts';
import type { UiLanguage } from '../../../lib/ui-language';
import type { ErrorState, NoticeState } from '../../../lib/workbench-model';

export function formatWorkspaceStatus(options: {
  lang: UiLanguage;
  saveView: string;
  manuscriptSavedLocally?: boolean;
  notice: NoticeState;
  contextTrimmed?: boolean;
  error: ErrorState | null;
  sourceLength: number;
}) {
  const { lang, saveView, manuscriptSavedLocally = false, notice, contextTrimmed = false, error, sourceLength } = options;
  const m = msg(lang);
  const sm = semanticMsg(lang);

  const saveStateText = manuscriptSavedLocally && (saveView === 'page-only' || saveView === 'diverged')
    ? m.review.saveStateBrowserDraft
    : ({
        empty: m.review.saveStateEmpty,
        'page-only': m.review.saveStatePageOnly,
        'matches-import': m.review.saveStateMatchesImport,
        'matches-download': m.review.saveStateMatchesDownload,
        diverged: m.review.saveStateDiverged,
        'not-serializable': m.review.saveStateNotSerializable,
      }[saveView] ?? '');

  const translationNotice = (value: string) => {
    const hashAt = value.indexOf('#');
    const head = hashAt < 0 ? value : value.slice(0, hashAt);
    const requestId = hashAt < 0 ? null : value.slice(hashAt + 1);
    const detailAt = head.indexOf('@');
    const reason = detailAt < 0 ? head : head.slice(0, detailAt);
    const detail = detailAt < 0 ? null : head.slice(detailAt + 1);
    const headline = (reason === 'llm_unavailable' ? llmFailureDetailMessage(lang, detail) : null)
      ?? (m.tMsg as Record<string, string>)[reason] ?? (m.errors as Record<string, string>)[reason] ?? m.rMsg.fallback;
    return [headline, ...failureDetails(lang, { kind: 'translation', reason, detail, requestId })].join(' ');
  };

  const noticeText = !notice ? ''
    : notice.startsWith('sem:') ? (sm.notices[notice.slice(4)] ?? '')
    : notice.startsWith('t:') ? translationNotice(notice.slice(2))
    : notice.split('+').map(key => (m.notices as Record<string, string>)[key] ?? '').join(' ');
  const statusText = [noticeText, contextTrimmed ? m.notices.contextTrimmed : ''].filter(Boolean).join(' ');

  const errorTextValue = !error ? ''
    : error.saveConflict ? m.review.saveConflictBody
    : error.reason !== undefined && error.reason !== null ? (
      (error.reason === 'llm_unavailable' ? llmFailureDetailMessage(lang, error.detail) : null)
      ?? (m.rMsg as Record<string, string>)[error.reason] ?? (m.tMsg as Record<string, string>)[error.reason] ?? m.rMsg.fallback
    )
    : error.code && (m.errors as Record<string, string>)[error.code] ? (m.errors as Record<string, string>)[error.code]!
    : error.text ?? '';

  const errorDetails = error?.kind ? failureDetails(lang, {
    kind: error.kind,
    reason: error.reason,
    detail: error.detail,
    requestId: error.requestId,
    retryAfter: error.retryAfter,
    waitedSeconds: error.waitedSeconds,
    textLength: sourceLength,
  }) : [];

  return { saveStateText, noticeText: statusText, errorTextValue, errorDetails };
}
