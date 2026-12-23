'use client';

// By the translate button in manuscript mode: what a long source will do, continuing a partial translation, and the
// running translation's progress. It subscribes by itself so the run clock does not re-render the editors.
import { memo, useDeferredValue, useEffect, useMemo, useRef, type ReactNode } from 'react';
import { scalarLength } from '../../../lib/editor-coords';
import { isLong } from '../../../lib/long-review.ts';
import { fill, msg } from '../../../lib/messages';
import { runProgress } from '../../../lib/semantic-run.js';
import { semanticMsg } from '../../../lib/semantic-messages';
import type { UiLanguage } from '../../../lib/ui-language';
import { shallowEqual, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { isRunActive, type WorkbenchController, type WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { RunActions, RunProgress } from '../run-status';

const selectTranslateRun = (s: WorkbenchSnapshot) => ({
  draft: s.draft,
  semantic: s.semantic,
  basis: s.basis,
  run: s.run,
  now: s.now,
  pairTranslating: s.pairTranslating,
  tmPreparing: s.tmPreparing,
  lastTranslation: s.lastTranslation,
});

export const TranslateRun = memo(function TranslateRun({ doc, lang, translationClosed, copied, onCopy, children }: {
  doc: WorkbenchController;
  lang: UiLanguage;
  translationClosed: boolean;
  copied: 'done' | 'failed' | null;
  onCopy: () => void;
  /** The way into the review, beside copying the result. */
  children?: ReactNode;
}) {
  const { draft, semantic, basis, run, now, pairTranslating, tmPreparing, lastTranslation } = useWorkbenchSelector(doc, selectTranslateRun, shallowEqual);
  const s = semanticMsg(lang);
  const input = useMemo(() => ({ draft, semantic, basis, lastTranslation }), [draft, semantic, basis, lastTranslation]);
  const deferred = useDeferredValue(input);
  const blankLong = useMemo(
    () => !!deferred.draft.source.trim() && !deferred.draft.target.trim() && scalarLength(deferred.draft.source) > 2000,
    [deferred.draft],
  );
  const resumableText = useMemo(
    () => doc.hasResumableTranslate(deferred.draft, deferred.semantic, deferred.basis, deferred.lastTranslation),
    [deferred, doc],
  );
  const runActive = isRunActive(run, pairTranslating);
  const translating = run.kind === 'translate';
  // One way to go on at a time: the run still in memory, or else a new one from what the boxes hold.
  const resumeRun = doc.canResumeTranslateRun();
  // Just after the run's last segment the deferred texts are still the partial ones.
  const settled = !translating || run.phase !== 'done' || deferred === input;
  const resumeText = !resumeRun && !runActive && settled && resumableText;
  const continueButton = (resumeRun || resumeText) && <button
    type="button" className="primary-button" disabled={!resumeRun && (tmPreparing || translationClosed)}
    onClick={() => { if (resumeRun) doc.resumeRun(); else void doc.startTranslateRun(); }}>{s.resumeTranslate}</button>;

  // Once nothing is left to translate, the whole result can be taken from where the progress was.
  const copyable = !!draft.target.trim() && !runActive && !resumeRun && !resumeText && (translating || isLong(draft) || lastTranslation?.text === draft.target);
  const m = msg(lang);
  const copyControls = copyable && <>
    <button type="button" className="secondary-button" onClick={onCopy}>{copied === 'done' ? m.translation.copied : m.translation.copy}</button>
    {copied === 'failed' && <p role="status">{m.translation.copyFailed}</p>}
  </>;
  // The button that started the run is disabled or gone by now; keep keyboard users on the run's own control.
  const pauseRef = useRef<HTMLButtonElement>(null);
  const sending = translating && (run.phase === 'running' || run.phase === 'waiting');
  useEffect(() => {
    if (!sending) return;
    const focused = document.activeElement as HTMLButtonElement | null;
    if (!focused || focused === document.body || focused.disabled) pauseRef.current?.focus({ preventScroll: true });
    // On a phone the translation box starts below the fold: bring it up to fill next to the progress.
    document.getElementById('review-target')?.scrollIntoView({ block: 'nearest' });
  }, [sending]);

  return <>
    {blankLong && !runActive && !resumeRun && <div className="long-translate"><p>{s.translateLongHint}</p></div>}
    {resumeText && !translating && <div className="long-translate">
      <p>{s.translateResumeHint}</p>
      <div className="actions">{continueButton}{children}</div>
    </div>}
    {translating && <div className="translate-run" data-testid="translate-run">
      <RunProgress lang={lang} run={run} now={now} />
      <p className="run-count">{fill(s.translateProgress, runProgress(run) as { done: number; total: number })}</p>
      <RunActions doc={doc} lang={lang} run={run} pauseRef={pauseRef} continueButton={(continueButton || copyControls || children) && <>{continueButton || copyControls}{children}</>} />
    </div>}
    {!translating && !resumeText && (copyControls || children) && <div className="actions run-copy">{copyControls}{children}</div>}
  </>;
});
