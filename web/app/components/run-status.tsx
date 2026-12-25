'use client';

// One run's progress bar, status line and pause / continue / retry buttons. The translation run shows them beside the
// translate button; term and semantic runs show them with the segment list.
import type { ReactNode, Ref } from 'react';
import { failureCause, failureDetails, fill, llmFailureDetailMessage, msg } from '../../lib/messages';
import { classifyFailure, isQuotaPause, runDisplayState, runProgress } from '../../lib/semantic-run.js';
import { semanticMsg } from '../../lib/semantic-messages';
import type { UiLanguage } from '../../lib/ui-language';
import { isRunActive, type WorkbenchController } from '../../lib/workbench-controller';
import type { RunState } from '../../lib/workbench-model';

type Progress = { done: number; failed: number; skipped: number; total: number };
type DisplayState = 'idle' | 'running' | 'retrying' | 'waiting' | 'paused' | 'failed' | 'done';

function statusLine(lang: UiLanguage, run: RunState, now: number, needsRecheck: number): string | null {
  const m = msg(lang);
  const s = semanticMsg(lang);
  const runState = runDisplayState(run) as DisplayState;
  if (runState === 'idle') return null;
  const progress = runProgress(run) as Progress;
  const sendingItem = run.items.find(i => i.status === 'sending') ?? null;
  // A translation run's own sentences already say what happened and what to do; only the request id follows them.
  const stopDetails = () => (run.kind === 'translate'
    ? (run.stopRequestId ? [fill(m.failure.requestId, { id: run.stopRequestId })] : [])
    : failureDetails(lang, { kind: 'review', reason: run.stopCode, requestId: run.stopRequestId }));
  /** What happened to a translation run, in one sentence. */
  const translateCause = (code: string) => {
    if (code === 'llm_unavailable') {
      const specific = llmFailureDetailMessage(lang, run.stopDetail);
      if (specific) return specific;
    }
    const cause = failureCause(code);
    if (cause === 'timeout') return s.translateTimedOut;
    if (cause === 'unavailable') return s.translateUnavailable;
    if (code === 'upstream_rate_limited') return s.translateBusy;
    if (code === 'networkFailed') return s.translateNetworkFailed;
    return (m.tMsg as Record<string, string>)[code] ?? (m.rMsg as Record<string, string>)[code] ?? (m.errors as Record<string, string>)[code] ?? s.stopGeneric;
  };
  const stopText = (code: string | null) => {
    if (!code) return s.stopGeneric;
    if (code === 'translateTargetChanged') return s.notices.translateTargetChanged;
    if (code === 'translateSourceChanged') return s.notices.translateSourceChanged;
    if (code === 'upstream_rate_limited' && run.stopRetryAfter) {
      return fill(s.translationRateLimit, { n: run.stopRetryAfter, button: s.resumeTranslate });
    }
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
      : run.stopCode === 'translateTargetChanged' || run.stopCode === 'translateSourceChanged' || (run.stopCode === 'upstream_rate_limited' && !!run.stopRetryAfter) ? stopText(run.stopCode)
      : fill(s.translateStopped, { cause: stopText(run.stopCode) });
    return [line, ...details].join(' ');
  }
  if (run.kind === 'term') return needsRecheck > 0 ? fill(s.phaseTermDoneRecheck, { n: needsRecheck }) : s.phaseTermDone;
  return run.kind === 'translate' ? s.phaseTranslateDone : s.phaseDone;
}

export function RunProgress({ lang, run, now, needsRecheck = 0 }: { lang: UiLanguage; run: RunState; now: number; needsRecheck?: number }) {
  const progress = runProgress(run) as Progress;
  const runState = runDisplayState(run) as DisplayState;
  const line = statusLine(lang, run, now, needsRecheck);
  return <>
    {runState !== 'idle' && <progress max={Math.max(1, progress.total)} value={progress.done} aria-label={line ?? ''} />}
    {line && <p className="run-phase" role="status" aria-live="polite" data-run-state={runState} data-run-kind={run.kind ?? undefined}>{line}</p>}
  </>;
}

export function RunActions({ doc, lang, run, pauseRef, continueButton }: {
  doc: WorkbenchController; lang: UiLanguage; run: RunState; pauseRef?: Ref<HTMLButtonElement>;
  /** A translation run brings its own: it can also go on from the text once the run in memory cannot. */
  continueButton?: ReactNode;
}) {
  const s = semanticMsg(lang);
  const progress = runProgress(run) as Progress;
  const pause = (run.phase === 'running' || run.phase === 'waiting') && <button ref={pauseRef} type="button" className="secondary-button" onClick={() => doc.pauseRun()}>{s.pause}</button>;
  // Also while the request sent before a pause is still out: continuing then sends nothing until it answers.
  const resume = run.kind === 'translate' ? continueButton : (run.phase === 'paused' || run.phase === 'stopped') && run.items.some(i => i.status === 'queued' || i.status === 'sending')
    && <button type="button" className="secondary-button" onClick={() => doc.resumeRun()}>{s.resume}</button>;
  const retry = progress.failed > 0 && !isRunActive(run) && <button type="button" className="secondary-button" onClick={() => doc.retryFailedRunItems()}>{s.retryFailed}</button>;
  // An empty row would still push what follows it down.
  return pause || resume || retry ? <div className="actions">{pause}{resume}{retry}</div> : null;
}
