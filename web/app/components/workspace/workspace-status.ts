import { failureCause, failureDetails, fill, llmFailureDetailMessage, msg } from '../../../lib/messages.ts';
import { classifyFailure, isQuotaPause, runDisplayState, runProgress } from '../../../lib/semantic-run.js';
import { semanticMsg } from '../../../lib/semantic-messages.ts';
import type { UiLanguage } from '../../../lib/ui-language';
import type { ErrorState, NoticeState, RunState } from '../../../lib/workbench-model';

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
    : error.saveConflict && error.code === 'workfile_duplicate_choices' ? m.review.saveConflictBody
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

type RunProgressCounts = { done: number; failed: number; skipped: number; total: number };
type RunDisplayState = 'idle' | 'running' | 'retrying' | 'waiting' | 'paused' | 'failed' | 'done';

export function runStatusLine(lang: UiLanguage, run: RunState, now: number, needsRecheck = 0): string | null {
  const m = msg(lang);
  const s = semanticMsg(lang);
  const runState = runDisplayState(run) as RunDisplayState;
  if (runState === 'idle') return null;
  const progress = runProgress(run) as RunProgressCounts;
  const sendingItem = run.items.find(i => i.status === 'sending') ?? null;
  // A translation run's own sentences already say what happened and what to do; only the request id follows them.
  const stopDetails = () => (run.kind === 'translate'
    ? (run.stopRequestId ? [fill(m.failure.requestId, { id: run.stopRequestId })] : [])
    : failureDetails(lang, { kind: 'review', reason: run.stopCode, detail: run.stopDetail, requestId: run.stopRequestId }));
  /** What happened to a translation run, in one sentence. */
  const translateCause = (code: string) => {
    const cause = failureCause(code);
    if (cause === 'timeout') return s.translateTimedOut;
    if (cause === 'unavailable') return s.translateUnavailable;
    if (code === 'upstream_rate_limited') return s.translateBusy;
    if (code === 'networkFailed') return s.translateNetworkFailed;
    return (m.tMsg as Record<string, string>)[code] ?? (m.rMsg as Record<string, string>)[code] ?? (m.errors as Record<string, string>)[code] ?? s.stopGeneric;
  };
  const stopText = (code: string | null) => {
    if (!code) return s.stopGeneric;
    if (code === 'translateDirectionChanged') return s.notices.translateDirectionChanged;
    if (code === 'translateTargetChanged') return s.notices.translateTargetChanged;
    if (code === 'translateSourceChanged') return s.notices.translateSourceChanged;
    if (code === 'upstream_rate_limited' && run.stopRetryAfter) {
      return fill(s.translationRateLimit, { n: run.stopRetryAfter, button: s.resumeTranslate });
    }
    const specific = code === 'llm_unavailable' ? llmFailureDetailMessage(lang, run.stopDetail) : null;
    if (specific) return specific;
    if (run.kind === 'translate') return translateCause(code);
    if (['llm_unavailable', 'semantic_review_unavailable', 'site_not_configured'].includes(code)) return run.kind === 'semantic' ? s.stopUnavailable : (m.rMsg as Record<string, string>)[code] ?? s.stopGeneric;
    if (['upstream_rate_limited', 'rate_limited'].includes(code)) return `${(m.tMsg as Record<string, string>)[code] ?? s.stopGeneric} ${s.chargedNoResend}`;
    if ((classifyFailure({ reason: code }) as { action: string }).action === 'stop') return (m.tMsg as Record<string, string>)[code] ?? (m.rMsg as Record<string, string>)[code] ?? s.stopGeneric;
    return code === 'upstream_timeout' ? `${s.stopRepeated} ${s.phaseTimeout}` : s.stopRepeated;
  };
  const done = progress.done; const total = progress.total;
  const i = run.progress ? Math.min(Math.max(1, total), done + 1) : (sendingItem?.index ?? 0) + 1;
  if (runState === 'running') return fill(run.kind === 'term' ? s.phaseTermRunning : run.kind === 'translate' ? s.phaseTranslateRunning : s.phaseRunning, { i });
  if (runState === 'retrying') {
    const waited = sendingItem?.waited;
    return waited ? fill(s.phaseRetryingAfterWait, { i, a: sendingItem?.attempt ?? 2, w: waited }) : fill(s.phaseRetrying, { i, a: sendingItem?.attempt ?? 2 });
  }
  if (runState === 'waiting') return fill(s.phaseWaiting, { s: run.waitUntil ? Math.max(0, Math.ceil((run.waitUntil - now) / 1000)) : 0 });
  if (runState === 'paused') {
    if (run.stopCode && isQuotaPause(run.stopCode)) {
      const template = run.kind === 'term' ? s.phaseTermQuota : run.kind === 'translate' ? s.phaseTranslateQuota : s.phaseQuota;
      return fill(template, { done, total });
    }
    if (sendingItem) return fill(s.phasePausedInFlight, { done, total, i });
    if (run.stopCode) {
      const failedItem = run.items.find(item => item.status === 'queued' && (item.attempt ?? 0) > 0);
      const at = run.progress ? i : (failedItem?.index ?? 0) + 1;
      return [fill(s.phasePausedFailed, { done, total, i: at, reason: stopText(run.stopCode) }), ...stopDetails()].join(' ');
    }
    return fill(s.phasePaused, { done, total });
  }
  if (runState === 'failed') {
    if (run.phase !== 'stopped') return fill(s.phaseDoneFailed, { n: progress.failed });
    const details = stopDetails();
    if (run.kind !== 'translate') return [fill(s.phaseStopped, { reason: stopText(run.stopCode) }), ...details].join(' ');
    // A changed translation box and a timed rate limit are whole messages of their own, and so is the network line;
    // every other cause gets the one sentence that says what to do.
    const line = run.stopCode === 'networkFailed' ? s.translateNetworkStop
      : run.stopCode === 'translateDirectionChanged' || run.stopCode === 'translateTargetChanged' || run.stopCode === 'translateSourceChanged' || (run.stopCode === 'upstream_rate_limited' && !!run.stopRetryAfter) ? stopText(run.stopCode)
      : fill(s.translateStopped, { cause: stopText(run.stopCode) });
    return [line, ...details].join(' ');
  }
  if (run.kind === 'term') return needsRecheck > 0 ? fill(s.phaseTermDoneRecheck, { n: needsRecheck }) : s.phaseTermDone;
  return run.kind === 'translate' ? s.phaseTranslateDone : s.phaseDone;
}
