'use client';

// By the translate button in manuscript mode: what a long source will do, continuing a partial translation, and the
// running translation's progress. It subscribes by itself so the run clock does not re-render the editors.
import { memo, useDeferredValue, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { documentOf, isTranslated, noticesToSay, planOf } from '../../../lib/draft-ownership.ts';
import { scalarLength } from '../../../lib/editor-coords';
import { isLong } from '../../../lib/long-review.ts';
import { fill, msg } from '../../../lib/messages';
import { proposedPairs, numbered, offsets, type Notice, type NoticeKind, type Rule, type Short } from '../../../lib/ownership.ts';
import { runProgress } from '../../../lib/semantic-run.js';
import { semanticMsg } from '../../../lib/semantic-messages';
import type { UiLanguage } from '../../../lib/ui-language';
import { shallowEqual, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { isRunActive, type WorkbenchController, type WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { scalarOffset, type Span } from '../../../lib/workbench-model';
import { EMPTY_DRAFT } from '../../../lib/workbench-store';
import { RunActions, RunProgress } from '../run-status';

/** One line per kind of notice, naming the source lines it is about. */
function noticeLines(source: string, notices: readonly Notice[], texts: Record<NoticeKind, string>, separator: string): string[] {
  const text = source.split(/\r\n|\r|\n/);
  const found = new Map<NoticeKind, Notice[]>();
  for (const notice of [...notices].sort((a, b) => a.first - b.first)) {
    const stretches = found.get(notice.kind) ?? [];
    found.set(notice.kind, stretches);
    const above = stretches.at(-1);
    if (above && text.slice(above.last, notice.first - 1).every(line => !line.trim())) above.last = Math.max(above.last, notice.last);
    else stretches.push({ ...notice });
  }
  return [...found].map(([kind, stretches]) => fill(texts[kind], {
    lines: stretches.map(({ first, last }) => (first === last ? `${first}` : `${first}–${last}`)).join(separator),
  }));
}

/**
 * Fewer paragraphs of translation than of source: what is most often missing, the last ones, goes on in one press; anything
 * else is said under it. Nothing is sent before one of the two is pressed.
 */
function AskMissing({ source, short, lang, disabled, onAnswer, children }: {
  source: string;
  short: Short;
  lang: UiLanguage;
  disabled: boolean;
  onAnswer: (missing: NonNullable<Rule['missing']>) => void;
  children?: ReactNode;
}) {
  const s = semanticMsg(lang);
  const [open, setOpen] = useState(false);
  const [start, setStart] = useState(0);
  const [count, setCount] = useState(1);
  const { unit: kind, numbers } = useMemo(() => numbered(source, short), [source, short]);
  const { paragraphs, translated } = short;
  const lacks = paragraphs.length - translated;
  const unit = s.translateUnits[kind];
  const at = useMemo(() => offsets(source), [source]);
  const controls: Record<string, ReactNode> = {
    start: <select key="start" aria-label={fill(s.translateMissingStart, { unit })} value={start} onChange={e => setStart(Number(e.target.value))}>
      {paragraphs.slice(0, translated).map(([a, b], i) => <option key={a} value={i}>
        {numbers[i]} {source.slice(at.unit(a), at.unit(Math.min(b, a + 16)))}
      </option>)}
    </select>,
    count: lacks > 1
      ? <select key="count" aria-label={fill(s.translateMissingCount, { unit })} value={count} onChange={e => setCount(Number(e.target.value))}>
          {Array.from({ length: lacks }, (_, i) => <option key={i} value={i + 1}>{i + 1}</option>)}
        </select>
      : '1',
    unit,
  };
  return <div className="long-translate" data-testid="ask-missing">
    <p>{fill(s.translateShort, { from: numbers[0]!, to: numbers.at(-1)!, unit, target: translated })}</p>
    <div className="actions">
      <button type="button" className="primary-button" disabled={disabled} onClick={() => onAnswer({ start: paragraphs[translated]![0], count: lacks })}>
        {fill(s.translateFrom, { n: numbers[translated]!, unit })}
      </button>
      <button type="button" className="text-button" aria-expanded={open} onClick={() => setOpen(!open)}>{fill(s.translateNotLast[lacks > 1 ? 1 : 0]!, { unit })}</button>
      {children}
    </div>
    {open && <div className="ask-missing">
      <p>{s.translateMissing.split(/\{(\w+)\}/u).map((part, i) => (i % 2 ? controls[part] : part))}</p>
      <button type="button" className="secondary-button" disabled={disabled} onClick={() => onAnswer({ start: paragraphs[start]![0], count })}>{s.resumeTranslate}</button>
      <p>{fill(s.translateMissingWhole, { source: paragraphs.length, unit })}</p>
    </div>}
  </div>;
}

/** Characters on one side. Up to here, reading what is left to translate was measured at 45 ms or less: nothing to put off. */
const LARGE = 100_000;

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

export const TranslateRun = memo(function TranslateRun({ doc, lang, onJumpTo, translationClosed, copied, onCopy, translate, mismatch, children }: {
  onJumpTo: (side: 'source' | 'target', span: Span) => void;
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
  // Reading a large manuscript takes a while, so the page is shown first, also when it opens with one.
  const large = draft.source.length > LARGE || draft.target.length > LARGE;
  const deferred = useDeferredValue(input, large ? { ...input, draft: EMPTY_DRAFT } : undefined);
  const blankLong = useMemo(
    () => !!deferred.draft.source.trim() && !deferred.draft.target.trim() && scalarLength(deferred.draft.source) > 2000,
    [deferred.draft],
  );
  const runActive = isRunActive(run, pairTranslating);
  const resumable = useMemo(
    () => (runActive ? null : doc.resumableTranslate(deferred.draft, deferred.lastTranslation)),
    [deferred, doc, runActive],
  );
  // What was not translated, or left to the user, by line.
  const notices = useMemo(() => {
    // What the press took as done shows from the start of the run: an edit of the source during it ends the line numbers.
    const hand = handNotices?.source === deferred.draft.source ? handNotices.notices : [];
    // Fewer paragraphs than the source is asked about, not told.
    const current = runActive ? [] : noticesToSay(deferred.draft).filter(({ kind }) => kind !== 'short');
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
  const [comparing, setComparing] = useState(false);
  const pairs = useMemo(() => !runActive && settled && deferred.draft.alignments === null
    ? proposedPairs(documentOf(deferred.draft)) : [], [runActive, settled, deferred.draft]);
  const ask = resumeText === 'ask' ? planOf(deferred.draft).short[0] : undefined;

  // One explanation at a time: the run's report gives way once the boxes no longer match it, and it never says the
  // translation is complete beside the offer to go on with what still waits.
  const showRun = translating && !ask && (runActive || (doc.translateRunMatches() && !(run.phase === 'done' && !isTranslated(deferred.draft))));
  // Edits can take the progress report away while the run can still go on: its way to continue must not go with it.
  const offer = (resumeText === 'known' || !!resumeRun) && !showRun;
  const resumeHint = useMemo(() => {
    if (!offer) return s.translateResumeHint;
    const { pending } = planOf(deferred.draft);
    const hasReplace = pending.some(slot => !!slot.replace);
    if (!hasReplace) return s.translateResumeHint;
    return pending.every(slot => !!slot.replace) ? s.translateRetranslateChangedHint : s.translateResumeAndChangedHint;
  }, [offer, deferred.draft, s]);
  const inBlock = !!ask || offer;

  // Once nothing is left to translate, the whole result can be taken from where the progress was.
  const copyable = !!deferred.draft.target.trim() && !runActive && !resumeRun && resumeText !== 'known' && (translating || isLong(draft) || lastTranslation?.text === draft.target);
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
    {pairs.length > 0 && deferred.draft === draft && !ask && <div className="long-translate pair-check">
      <p>{fill(s.checkOrder, { count: pairs.length })}</p>
      <details onToggle={event => setComparing(event.currentTarget.open)}>
        <summary>{s.compareOrder}</summary>
        {comparing && <ol>{pairs.map((pair, i) => <li key={i}>
          <button type="button" onClick={() => {
            if (doc.getSnapshot().draft !== draft) return;
            for (const side of ['source', 'target'] as const) {
              const [a, b] = pair[side];
              const at = offsets(draft[side]);
              onJumpTo(side, { start: scalarOffset(at.point(a)), end: scalarOffset(at.point(b)), text: draft[side].slice(a, b) });
            }
          }}>
            <span>{draft.source.slice(...pair.source)}</span>
            <span>{draft.target.slice(...pair.target)}</span>
          </button>
        </li>)}</ol>}
      </details>
      <button type="button" className="text-button" disabled={tmPreparing} onClick={() => doc.confirmOrder(draft)}>{s.confirmOrder}</button>
    </div>}
    {ask ? <AskMissing key={`${ask.translated}:${ask.paragraphs.join(';')}`} source={deferred.draft.source} short={ask} lang={lang}
      disabled={tmPreparing || translationClosed} onAnswer={missing => void doc.startTranslateRun(missing)}>{translate}{copyControls}{children}</AskMissing> : mismatch}
    {blankLong && !runActive && !resumeRun && <div className="long-translate"><p>{s.translateLongHint}</p></div>}
    {notices.length > 0 && <div className="long-translate">
      {noticeLines(deferred.draft.source, notices, s.translateNotices, s.lineSeparator).map(line => <p key={line}>{line}</p>)}
    </div>}
    {offer && <div className="long-translate">
      <p>{resumeHint}</p>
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
