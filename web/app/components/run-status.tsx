'use client';

// One run's progress bar, status line and pause / continue / retry buttons. The translation run shows them beside the
// translate button; term and semantic runs show them with the segment list.
import type { ReactNode, Ref } from 'react';
import { runDisplayState, runProgress } from '../../lib/semantic-run.js';
import { semanticMsg } from '../../lib/semantic-messages';
import type { UiLanguage } from '../../lib/ui-language';
import { isRunActive, type WorkbenchController } from '../../lib/workbench-controller';
import type { RunState } from '../../lib/workbench-model';
import { runStatusLine } from './workspace/workspace-status';

type Progress = { done: number; failed: number; skipped: number; total: number };
type DisplayState = 'idle' | 'running' | 'retrying' | 'waiting' | 'paused' | 'failed' | 'done';

export function RunProgress({ lang, run, now, needsRecheck = 0 }: { lang: UiLanguage; run: RunState; now: number; needsRecheck?: number }) {
  const progress = runProgress(run) as Progress;
  const runState = runDisplayState(run) as DisplayState;
  const line = runStatusLine(lang, run, now, needsRecheck);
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
