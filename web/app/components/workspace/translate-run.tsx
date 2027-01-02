'use client';

// By the translate button in manuscript mode: what a long source will do, continuing a partial translation, and the
// running translation's progress. It subscribes by itself so the run clock does not re-render the editors.
import { memo, useCallback, useEffect, useRef, type ReactNode } from 'react';
import { hasTargetContent, projection } from '../../../lib/draft-ownership.ts';
import { fill, msg } from '../../../lib/messages';
import { type Notice, type NoticeKind } from '../../../lib/ownership.ts';
import { runProgress } from '../../../lib/semantic-run.js';
import { semanticMsg } from '../../../lib/semantic-messages';
import type { UiLanguage } from '../../../lib/ui-language';
import { shallowEqual, useSettledSlice, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { isRunActive, type WorkbenchController, type WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { selectTranslateRun } from '../../../lib/workbench-selector';
import { RunActions, RunProgress } from '../run-status';

// The kernel already reports source line ranges. In particular an orphan
// target has no source location to blame. Pairing lists it on the right.
function noticeLines(notices: readonly Notice[], texts: Record<Exclude<NoticeKind, 'counted'>, string>, separator: string) {
  const found = new Map<keyof typeof texts, Set<string>>();
  for (const { kind, first, last } of notices) {
    if (kind === 'counted') continue; // the pairing control shows the proposed count
    const lines = found.get(kind) ?? new Set<string>();
    found.set(kind, lines);
    if (kind !== 'mismatch') lines.add(first === last ? String(first) : `${first}–${last}`);
  }
  return [...found].map(([kind, lines]) => fill(texts[kind], { lines: [...lines].join(separator) }));
}

const EMPTY_NOTICES: readonly string[] = [];
type OverviewView = { notices: readonly string[]; resumeHintKind: 'default' | 'both' | 'replace' };
const sameOverview = (a: OverviewView, b: OverviewView) =>
  a.resumeHintKind === b.resumeHintKind && a.notices.length === b.notices.length && a.notices.every((line, i) => line === b.notices[i]);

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
  const slice = useWorkbenchSelector(
    doc,
    useCallback((s: WorkbenchSnapshot) => selectTranslateRun(doc, s), [doc]),
    shallowEqual,
  );
  const {
    hasSource, hasTarget, sourceOver2000, long, resumable, translated,
    canResumeRun: resumeRun, runMatches, quickReply, run, now, pairTranslating, tmPreparing,
  } = slice;
  const s = semanticMsg(lang);
  const blankLong = hasSource && !hasTarget && sourceOver2000;
  const runActive = isRunActive(run, pairTranslating);
  const translating = run.kind === 'translate';
  const resumeText = !resumeRun && !runActive && resumable ? 'known' : null;
  const continueButton = (resumeRun || resumeText === 'known') && <button
    type="button" className="primary-button" disabled={!resumeRun && (tmPreparing || translationClosed)}
    onClick={() => doc.continueTranslation()}>{s.resumeTranslate}</button>;

  // One explanation at a time: the run's report gives way once the boxes no longer match it, and it never says the
  // translation is complete beside the offer to go on with what still waits.
  const showRun = translating && (runActive || (runMatches && (run.phase !== 'done' || translated)));
  // Edits can take the progress report away while the run can still go on: its way to continue must not go with it.
  const offer = (resumeText === 'known' || !!resumeRun) && !showRun;

  const overviewView = useSettledSlice<OverviewView>(doc, live => {
    const needNotices = !isRunActive(live.run, live.pairTranslating) && hasTargetContent(live.draft);
    if (!needNotices && !offer) return { notices: EMPTY_NOTICES, resumeHintKind: 'default' };
    const ov = projection(live.draft).overview;
    return {
      notices: needNotices ? noticeLines(ov.notices as readonly Notice[], s.translateNotices, s.lineSeparator) : EMPTY_NOTICES,
      resumeHintKind: offer && ov.replace ? (ov.insert ? 'both' : 'replace') : 'default',
    };
  }, {
    deps: [offer, lang],
    isEqual: sameOverview,
    immediate: (prev, next) => prev.run !== next.run || prev.resetSignal !== next.resetSignal || prev.pairTranslating !== next.pairTranslating,
    shouldDebounce: (prev, next) => prev.draft !== next.draft,
  });

  const resumeHint = overviewView.resumeHintKind === 'both'
    ? s.translateResumeAndChangedHint
    : overviewView.resumeHintKind === 'replace'
      ? s.translateRetranslateChangedHint
      : s.translateResumeHint;
  const notices = overviewView.notices;

  // Once nothing is left to translate, the whole result can be taken from where the progress was.
  const copyable = hasTarget && !runActive && !resumeRun && resumeText !== 'known' && (translating || long || quickReply !== undefined);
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
    {translate && !offer && <div className="actions">{translate}</div>}
    {mismatch}
    {blankLong && !runActive && !resumeRun && <div className="long-translate"><p>{s.translateLongHint}</p></div>}
    {offer && <div className="long-translate">
      <p>{resumeHint}</p>
      <div className="actions">{translate}{continueButton}{children}</div>
    </div>}
    {showRun && <div className="translate-run" data-testid="translate-run">
      <RunProgress lang={lang} run={run} now={now} />
      <p className="run-count">{fill(s.translateProgress, runProgress(run) as { done: number; total: number })}</p>
      <RunActions doc={doc} lang={lang} run={run} pauseRef={pauseRef} continueButton={(continueButton || copyControls || children) && <>{continueButton || copyControls}{children}</>} />
    </div>}
    {!showRun && !resumeText && (copyControls || children) && <div className="actions run-copy">{copyControls}{children}</div>}
    {notices.length > 0 && <div className="long-translate">{notices.map(line => <p key={line}>{line}</p>)}</div>}
  </>;
});
