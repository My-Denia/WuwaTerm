'use client';

// By the translate button in manuscript mode: what a long source will do, continuing a partial translation, and the
// running translation's progress. It subscribes by itself so the run clock does not re-render the editors.
import { memo, useDeferredValue, useEffect, useMemo, useRef, type ReactNode } from 'react';
import { holdsPairs, pairingKnown, planOf } from '../../../lib/draft-ownership.ts';
import { scalarLength } from '../../../lib/editor-coords';
import { isLong } from '../../../lib/long-review.ts';
import { fill, msg } from '../../../lib/messages';
import type { Notice, NoticeKind } from '../../../lib/ownership.ts';
import { paragraphRanges } from '../../../lib/segmentation.ts';
import { runProgress } from '../../../lib/semantic-run.js';
import { semanticMsg } from '../../../lib/semantic-messages';
import type { UiLanguage } from '../../../lib/ui-language';
import { shallowEqual, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { isRunActive, type WorkbenchController, type WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { RunActions, RunProgress } from '../run-status';

// What an edit leaves untranslated or stale. These are said however the texts were paired: without the line, nothing
// else on the page tells the user that part will not be translated. Beside pairs already held, so it is with 'manual'
// and 'ambiguous': translation left over was taken for a part, or nobody can tell which part it belongs to.
const LEFT_BY_EDITS: ReadonlySet<NoticeKind> = new Set(['blocked', 'mixed', 'rewrite']);
const LEFT_BESIDE_PAIRS: ReadonlySet<NoticeKind> = new Set(['manual', 'ambiguous']);

/** One line per kind of notice, naming the source lines it is about. */
function noticeLines(notices: readonly Notice[], texts: Record<NoticeKind, string>, separator: string): string[] {
  const found = new Map<NoticeKind, Set<string>>();
  for (const { kind, first, last } of notices) {
    const lines = found.get(kind) ?? new Set<string>();
    found.set(kind, lines.add(first === last ? `${first}` : `${first}–${last}`));
  }
  return [...found].map(([kind, lines]) => fill(texts[kind], { lines: [...lines].join(separator) }));
}

const selectTranslateRun = (s: WorkbenchSnapshot) => ({
  draft: s.draft,
  run: s.run,
  now: s.now,
  pairTranslating: s.pairTranslating,
  tmPreparing: s.tmPreparing,
  lastTranslation: s.lastTranslation,
  handNotices: s.handNotices,
  // Whether the previous translation can still be restored depends on the latest undo step.
  undoTop: s.history.at(-1)?.serial,
});

export const TranslateRun = memo(function TranslateRun({ doc, lang, translationClosed, copied, onCopy, translate, mismatch, children }: {
  doc: WorkbenchController;
  lang: UiLanguage;
  translationClosed: boolean;
  copied: 'done' | 'failed' | null;
  onCopy: () => void;
  /** The translate button of a long source: in the button row of the block that explains the state, else before it. */
  translate?: ReactNode;
  /** Why two texts do not pair, unless the block that offers to go on from the next paragraph already says so. */
  mismatch?: ReactNode;
  /** The way into the review, beside copying the result. */
  children?: ReactNode;
}) {
  const { draft, run, now, pairTranslating, tmPreparing, lastTranslation, handNotices } = useWorkbenchSelector(doc, selectTranslateRun, shallowEqual);
  const s = semanticMsg(lang);
  // The run is part of the input: what it finished or left off decides how the boxes can be continued.
  const input = useMemo(() => ({ draft, lastTranslation, run }), [draft, lastTranslation, run]);
  const deferred = useDeferredValue(input);
  const blankLong = useMemo(
    () => !!deferred.draft.source.trim() && !deferred.draft.target.trim() && scalarLength(deferred.draft.source) > 2000,
    [deferred.draft],
  );
  const runActive = isRunActive(run, pairTranslating);
  const resumable = useMemo(
    () => (runActive ? null : doc.resumableTranslate(deferred.draft, deferred.lastTranslation)),
    [deferred, doc, runActive],
  );
  // What was not translated, or left to the user, by line. Except for what edits leave behind, only where this page or
  // the file says which part translates which: two texts that merely differ are the mismatch notice's business.
  const notices = useMemo(() => {
    // What the press took as done shows from the start of the run: an edit of the source during it ends the line numbers.
    const hand = handNotices?.source === deferred.draft.source ? handNotices.notices : [];
    const found = runActive ? [] : planOf(deferred.draft).notices;
    const current = pairingKnown(deferred.draft) ? found
      : found.filter(notice => LEFT_BY_EDITS.has(notice.kind)
        || (LEFT_BESIDE_PAIRS.has(notice.kind) && holdsPairs(deferred.draft)));
    return deferred.draft.target.trim() ? [...hand, ...current] : [];
  }, [deferred.draft, handNotices, runActive]);
  const translating = run.kind === 'translate';
  // One way to go on at a time: the run still in memory, or else a new one from what the boxes hold.
  const resumeRun = doc.canResumeTranslateRun();
  // Just after the run's last segment the deferred texts are still the partial ones.
  const settled = !translating || run.phase !== 'done' || deferred === input;
  const resumeText = !resumeRun && !runActive && settled ? resumable : null;
  const continueButton = (resumeRun || resumeText === 'known') && <button
    type="button" className="primary-button" disabled={!resumeRun && (tmPreparing || translationClosed)}
    onClick={() => { if (resumeRun) doc.resumeRun(); else void doc.startTranslateRun(); }}>{s.resumeTranslate}</button>;
  // A retranslation interrupted after it wrote over the previous translation: the way back, beside going on.
  const restoreButton = resumeRun && doc.canRestorePreviousTranslation() && <button
    type="button" className="secondary-button" data-testid="restore-translation-btn" onClick={() => doc.undo()}>{s.restorePrevious}</button>;
  // Only the paragraph counts point to unfinished text: the user says whether that is so.
  const guess = useMemo(() => {
    if (resumeText !== 'guess') return null;
    const paragraphs = paragraphRanges(Array.from(deferred.draft.source));
    // Where the run would start, which single line breaks in the translation can put further on than the counts say.
    const first = planOf(deferred.draft).pending[0]!.start;
    return {
      source: paragraphs.length,
      target: paragraphRanges(Array.from(deferred.draft.target)).length,
      from: paragraphs.filter(([start]) => start <= first).length,
    };
  }, [resumeText, deferred.draft]);

  // One explanation at a time: the run's report gives way once the boxes no longer match it, and it never says the
  // translation is complete beside the offer to go on with what still waits.
  const showRun = translating && !guess && (runActive || (doc.translateRunMatches() && !(run.phase === 'done' && resumeText === 'known')));
  // Edits can take the progress report away while the run can still go on: its way to continue must not go with it.
  const offer = (resumeText === 'known' || !!resumeRun) && !showRun;
  const inBlock = !!guess || offer;

  // Once nothing is left to translate, the whole result can be taken from where the progress was.
  const copyable = !!draft.target.trim() && !runActive && !resumeRun && resumeText !== 'known' && (translating || isLong(draft) || lastTranslation?.text === draft.target);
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
    // On a phone the translation box starts below the fold: bring it up to fill next to the progress. The whole box, not
    // the text in it, which is one line until a segment or its draft arrives.
    document.querySelector('[data-editor-id="review-target"]')?.scrollIntoView({ block: 'nearest' });
  }, [sending]);

  return <>
    {translate && !inBlock && <div className="actions">{translate}</div>}
    {guess ? <div className="long-translate">
      <p>{fill(s.translateGuessHint, guess)}</p>
      <div className="actions">{translate}<button type="button" className="secondary-button" disabled={tmPreparing || translationClosed}
        onClick={() => void doc.startTranslateRun()}>{fill(s.translateFrom, { n: guess.from })}</button>{copyControls}{children}</div>
    </div> : mismatch}
    {blankLong && !runActive && !resumeRun && <div className="long-translate"><p>{s.translateLongHint}</p></div>}
    {notices.length > 0 && <div className="long-translate">
      {noticeLines(notices, s.translateNotices, s.lineSeparator).map(line => <p key={line}>{line}</p>)}
    </div>}
    {offer && <div className="long-translate">
      <p>{s.translateResumeHint}</p>
      <div className="actions">{translate}{continueButton}{children}</div>
    </div>}
    {showRun && <div className="translate-run" data-testid="translate-run">
      <RunProgress lang={lang} run={run} now={now} />
      <p className="run-count">{fill(s.translateProgress, runProgress(run) as { done: number; total: number })}</p>
      <RunActions doc={doc} lang={lang} run={run} pauseRef={pauseRef} continueButton={(continueButton || copyControls || children) && <>{continueButton || copyControls}{restoreButton}{children}</>} />
    </div>}
    {!showRun && !resumeText && (copyControls || children) && <div className="actions run-copy">{copyControls}{children}</div>}
  </>;
});
