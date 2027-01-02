'use client';

// Lazy-loaded CodeMirror 6 editor for manuscript mode.
// Keeps quick mode free of CM6 bundle weight, preserves Unicode scalar
// coordinates over the LF-only editor buffer, keeps cross-line IME replacements
// as one undo step, renders verified inline highlight decorations, and uses native
// EditorSelection + EditorView.scrollIntoView (zero mirror DOM).
import { forwardRef, memo, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef } from 'react';
import {
  Annotation,
  ChangeSet,
  Compartment,
  EditorSelection,
  EditorState,
  StateEffect,
  StateField,
  type Range,
} from '@codemirror/state';
import {
  Decoration,
  EditorView,
  ViewPlugin, type ViewUpdate,
  drawSelection,
  highlightActiveLine,
  keymap,
  placeholder as cmPlaceholder,
  WidgetType,
  type DecorationSet,
} from '@codemirror/view';
import { defaultKeymap } from '@codemirror/commands';
import { projection, summary } from '../../lib/draft-ownership';
import type { ManuscriptSessionHandle } from '../../lib/ownership';
import { scalarOffset } from '../../lib/workbench-model';
import { cutText, cutType, type RawChange } from '../../lib/text-offsets.js';
import type { LineEnding, ScalarOffset, Span } from '../../lib/workbench-model';
import type { EditorSurfaceProps, EditorHighlight, EditorSurfaceHandle, ReadingPosition } from './editor-surface';
import { resolveCm6Highlights, resolveCm6Span, scalarToUtf16InSession } from './workspace/workspace-highlights';

export type Cm6HandoffState = {
  focused: boolean;
  selection: { anchor: ScalarOffset; head: ScalarOffset } | null;
  scrollRatio: number | null;
};

type Cm6EditorProps = Omit<EditorSurfaceProps, 'value' | 'onEdit'> & {
  hidden?: boolean;
  /** Reads the latest handoff snapshot captured from the outgoing textarea immediately before CM6 mounts. */
  consumeInitialHandoff?: () => Cm6HandoffState | null;
  /** Called on focus/blur and right before CM6 unmounts so returning to textarea preserves live focus/selection/scroll. */
  onStateSnapshot?: (snapshot: Cm6HandoffState) => void;
};

const externalSync = Annotation.define<boolean>();

const setHighlightsEffect = StateEffect.define<DecorationSet>();
const setDraftEffect = StateEffect.define<DecorationSet>();

/** A draft is drawn between the lines and is not in the document, so no edit, undo, copy or export reaches it. */
class DraftWidget extends WidgetType {
  constructor(readonly text: string, readonly label: string) {
    super();
  }

  eq(other: DraftWidget) {
    return other.text === this.text && other.label === this.label;
  }

  toDOM() {
    const box = document.createElement('div');
    box.className = 'stream-skeleton-row segment-draft';
    box.setAttribute('aria-hidden', 'true');
    box.dataset.testid = 'segment-draft';
    box.appendChild(document.createElement('span')).className = 'streaming-preview-tag';
    box.appendChild(document.createTextNode(''));
    this.updateDOM(box);
    return box;
  }

  updateDOM(box: HTMLElement) {
    box.firstChild!.textContent = this.label;
    box.lastChild!.textContent = this.text;
    return true;
  }
}

/** Scrolls the editor, never the page, so that the end of the draft is on screen. */
function followDraft(view: EditorView, at: number) {
  view.requestMeasure({
    key: followDraft,
    read: () => {
      const frame = view.scrollDOM.getBoundingClientRect();
      // Not drawn yet when it is far from what is on screen: its line says where to go.
      const box = view.contentDOM.querySelector('.segment-draft')?.getBoundingClientRect()
        ?? { top: view.documentTop + view.lineBlockAt(at).top, bottom: view.documentTop + view.lineBlockAt(at).bottom };
      if (box.bottom > frame.bottom) return box.bottom - frame.bottom;
      return box.bottom <= frame.top ? box.top - frame.top : 0;
    },
    write: by => { view.scrollDOM.scrollTop += by; },
  });
}

const draftField = StateField.define<DecorationSet>({
  create: () => Decoration.none,
  update(value, transaction) {
    for (const effect of transaction.effects) if (effect.is(setDraftEffect)) return effect.value;
    return value.map(transaction.changes);
  },
  provide: field => EditorView.decorations.from(field),
});

const highlightField = StateField.define<DecorationSet>({
  create: () => Decoration.none,
  update(decorations, tr) {
    for (const effect of tr.effects) if (effect.is(setHighlightsEffect)) return effect.value;
    if (!tr.docChanged || !decorations.size) return decorations;
    // Non-inclusive marks move through boundary insertions. Drop touched marks
    // before mapping so a partial replacement never stretches a verified word.
    tr.changes.iterChangedRanges((a, b) => {
      decorations = decorations.update({
        filterFrom: a, filterTo: b, filter: (from, to) => b <= from || a >= to,
      });
    });
    return decorations.map(tr.changes);
  },
});

// RangeSet.eq in the pinned state release compares point decorations only.
// These are marks, including off-screen words and their click attributes.
function sameMarks(left: DecorationSet, right: DecorationSet) {
  if (left === right) return true;
  if (left.size !== right.size) return false;
  const a = left.iter(), b = right.iter();
  for (; a.value && b.value; a.next(), b.next()) {
    if (a.from !== b.from || a.to !== b.to || !a.value.eq(b.value)) return false;
  }
  return true;
}

function visibleMarks(view: EditorView) {
  const marks = view.state.field(highlightField);
  if (!marks.size) return Decoration.none;
  const ranges: Range<Decoration>[] = [];
  let end = -1;
  for (const { from, to } of view.visibleRanges) {
    marks.between(from, to, (a, b, mark) => { if (a >= end && b > from && a < to) ranges.push(mark.range(a, b)); });
    end = to;
  }
  return Decoration.set(ranges, true);
}

const markedText = ViewPlugin.fromClass(class {
  decorations: DecorationSet;
  constructor(view: EditorView) { this.decorations = visibleMarks(view); }
  update(update: ViewUpdate) {
    if (update.viewportChanged || update.startState.field(highlightField) !== update.state.field(highlightField)) {
      this.decorations = visibleMarks(update.view);
    }
  }
}, { decorations: plugin => plugin.decorations });

function buildDecorations(cmDoc: EditorState['doc'], session: ManuscriptSessionHandle, side: 'source' | 'target', highlights?: readonly EditorHighlight[] | null): DecorationSet {
  const resolved = resolveCm6Highlights(cmDoc, session, side, highlights);
  if (!resolved.length) return Decoration.none;
  return Decoration.set(resolved.map(({ from, to, index, item }) => {
    const clickable = item.kind === 'term-verified' || item.kind === 'term-conflict' || item.kind === 'term-review';
    return Decoration.mark({
      class: clickable ? `cm-wt-hl cm-wt-hl-${item.kind} cm-wt-hl-clickable` : `cm-wt-hl cm-wt-hl-${item.kind}`,
      attributes: { 'data-hl-kind': item.kind, 'data-hl-index': String(index), ...(item.title ? { title: item.title } : {}) },
    }).range(from, to);
  }), true);
}

// CodeMirror indexes rendered line heights, including wrapped paragraphs.
// Partial selections use their portion of the line. No mirrored DOM or
// off-screen measurement is needed.
function readingBounds(view: EditorView, session: ManuscriptSessionHandle, side: 'source' | 'target', [a, b]: [number, number]) {
  if (!Number.isInteger(a) || !Number.isInteger(b) || a < 0 || a >= b || b > session.textLen(side)) return null;
  const [start, end] = session.mapCoords(side, 'scalar_to_utf16', [a, b]);
  if (start >= end || end > view.state.doc.length) return null;
  const y = (pos: number, last: boolean) => {
    const line = view.lineBlockAt(last ? pos - 1 : pos);
    return view.documentPadding.top + line.top + line.height * (pos - line.from) / Math.max(1, line.length);
  };
  return [y(start, false), y(end, true)];
}

function readScrollRatio(element: HTMLElement | null): number | null {
  if (!element) return null;
  const max = element.scrollHeight - element.clientHeight;
  if (max <= 0) return null;
  return Math.min(1, Math.max(0, element.scrollTop / max));
}

function buildContentAttrs(props: Pick<Cm6EditorProps, 'id' | 'describedBy' | 'labelledBy'>): Record<string, string> {
  return {
    id: props.id,
    'aria-multiline': 'true',
    'data-editor-surface': 'cm6',
    ...(props.labelledBy ? { 'aria-labelledby': props.labelledBy } : {}),
    ...(props.describedBy ? { 'aria-describedby': props.describedBy } : {}),
  };
}

function configuration(props: Cm6EditorProps) {
  return [
    EditorView.editable.of(!props.disabled),
    EditorState.readOnly.of(!!props.disabled),
    cmPlaceholder(props.placeholder ?? ''),
    EditorView.contentAttributes.of(buildContentAttrs(props)),
  ];
}

const editorTheme = EditorView.theme({
  '&': {
    backgroundColor: 'var(--field-bg)',
    color: 'var(--text)',
    border: '1px solid var(--field-line)',
    borderRadius: '10px',
    fontSize: '14px',
    fontFamily: 'inherit',
    transition: 'border-color .15s ease, box-shadow .15s ease',
  },
  '&.cm-focused': {
    outline: 'none',
    borderColor: 'var(--accent)',
    boxShadow: '0 0 0 2px color-mix(in srgb, var(--accent) 26%, transparent)',
  },
  '.cm-scroller': {
    fontFamily: 'inherit',
    lineHeight: '1.75',
    overflowY: 'auto',
    overflowX: 'hidden',
    minHeight: 'clamp(220px, 38vh, 460px)',
    maxHeight: 'clamp(340px, 56vh, 640px)',
  },
  '.cm-content': {
    padding: '13px 14px',
    caretColor: 'var(--accent)',
    minHeight: '100%',
  },
  '.cm-line': {
    padding: '0',
  },
  '.cm-placeholder': {
    color: 'var(--placeholder)',
  },
  '.cm-activeLine': {
    backgroundColor: 'color-mix(in srgb, var(--accent) 5%, transparent)',
  },
  '.cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection': {
    backgroundColor: 'color-mix(in srgb, var(--accent) 28%, transparent)',
  },
  '.cm-cursor, .cm-dropCursor': {
    borderLeftColor: 'var(--accent)',
    borderLeftWidth: '2px',
  },
});

export type Cm6EditorHandle = EditorSurfaceHandle & {
  snapshotState(): Cm6HandoffState | null;
  /** Put the caret and the view at the beginning, without taking focus. */
  showStart(): void;
};

export const Cm6Editor = memo(forwardRef<Cm6EditorHandle, Cm6EditorProps>(function Cm6Editor(props, ref) {
  const containerRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  // Whether this box is following a draft: from the start of a translation until the reader scrolls or clicks in either box,
  // and again once the reader scrolls back to where it is being written.
  const leading = useRef(false);
  const latest = useRef(props);
  latest.current = props;
  const config = useRef(new Compartment());
  const reset = useRef(props.resetSignal);
  const createEditorState = useRef<() => EditorState>(null);
  const { doc, side } = props;
  const point = useCallback((pos: number) => scalarOffset(projection(doc.getSnapshot().draft).session.utf16ToScalar(side, pos)), [doc, side]);
  const selected = useCallback((from: number, to: number) => {
    if (from === to || composingActiveRef.current) return null;
    const start = point(from), end = point(to);
    return { start, end, text: projection(doc.getSnapshot().draft).session.readSlice(side, start, end) };
  }, [doc, side, point]);
  const composingActiveRef = useRef(false);
  const suppressScroll = useRef(false);
  const suppressRaf = useRef<number | null>(null);
  const pendingCaretRef = useRef<{ offset: ScalarOffset; expectedText?: string; baseRev: number } | null>(null);

  const captureViewSnapshot = useCallback((view: EditorView | null): Cm6HandoffState | null => {
    if (!view || composingActiveRef.current) return null;
    const { anchor, head } = view.state.selection.main;
    const sAnchor = point(anchor);
    const sHead = anchor === head ? sAnchor : point(head);
    return {
      focused: view.hasFocus || document.activeElement === view.contentDOM,
      selection: sAnchor !== null && sHead !== null ? { anchor: sAnchor, head: sHead } : null,
      scrollRatio: readScrollRatio(view.scrollDOM),
    };
  }, [point]);

  const suppressScrollBriefly = useCallback(() => {
    suppressScroll.current = true;
    if (suppressRaf.current !== null) cancelAnimationFrame(suppressRaf.current);
    suppressRaf.current = requestAnimationFrame(() => {
      suppressRaf.current = requestAnimationFrame(() => {
        suppressScroll.current = false;
        suppressRaf.current = null;
      });
    });
  }, []);

  // Use useLayoutEffect so mount/unmount snapshot handoff executes synchronously
  // in the exact DOM commit phase with outgoing/incoming <textarea>.
  useLayoutEffect(() => {
    const parent = containerRef.current;
    if (!parent) return;

    const command = (name: 'onUndo' | 'onRedo') => () => {
      const run = latest.current[name];
      run?.();
      return !!run;
    };
    let transfer: string | undefined;
    let pastedEol: LineEnding | undefined;
    // CM deletes a multi-line selection during compositionstart, before it
    // marks the first transaction as input.type.compose.
    let pending: ChangeSet | undefined;
    let submitting = false;
    const submit = (changes: ChangeSet, pasted = false, cut = false, ime = false) => {
      const ranges: RawChange[] = [];
      const session = ime ? projection(doc.getSnapshot().draft).session : null;
      changes.iterChanges((from, to, _a, _b, inserted) => {
        const insert = inserted.toString();
        if (ime && session && to - from === insert.length
          && (from === to || session.readSlice(side, session.utf16ToScalar(side, from), session.utf16ToScalar(side, to)) === insert)) return;
        ranges.push({ from, to, insert });
      });
      if (!ranges.length) return;
      submitting = true;
      try {
        doc.editText(side, { ranges, pasted, transfer: ranges.length === 1 && (pasted || cut) ? transfer : undefined },
          { eol: pasted ? pastedEol : undefined, coalesce: !ime });
      } finally {
        submitting = false;
        transfer = pastedEol = undefined;
      }
      if (ranges.length === 1 && changes.newLength > 2000 && ranges[0].insert.length > changes.newLength / 2
        && ranges[0].to - ranges[0].from >= changes.length / 2) {
        requestAnimationFrame(() => requestAnimationFrame(() => {
          if (viewRef.current !== view || composingActiveRef.current) return;
          view.dispatch({ selection: EditorSelection.cursor(0) });
          view.scrollDOM.scrollTop = 0;
        }));
      }
    };
    const snapshot = () => {
      const snap = captureViewSnapshot(view);
      if (snap) latest.current.onStateSnapshot?.(snap);
      return snap?.selection;
    };
    const reportCursor = () => {
      const selection = snapshot();
      if (selection) latest.current.onCursorChange?.(Math.min(selection.anchor, selection.head));
    };
    const finish = () => {
      composingActiveRef.current = false;
      const changes = pending;
      pending = undefined;
      doc.setComposition(side, false);
      if (!changes) return;
      submit(changes, false, false, true);
      reportCursor();
    };
    let generation = 0;
    const start = () => {
      finish();
      generation++;
      doc.setComposition(side, true);
      composingActiveRef.current = true;
    };
    const end = () => {
      const token = generation;
      // CM flushes the last Android DOM mutation on the next frame.
      requestAnimationFrame(() => {
        if (viewRef.current === view && generation === token) finish();
      });
    };

    createEditorState.current = () => {
      pending = undefined;
      generation++;
      transfer = pastedEol = undefined;
      return EditorState.create({
        doc: doc.getSnapshot().draft[side],
        extensions: [
          EditorView.lineWrapping,
          drawSelection(),
          highlightActiveLine(),
          editorTheme,
          highlightField, markedText,
          draftField,
          keymap.of([
            { key: 'Mod-z', run: command('onUndo') },
            { key: 'Mod-Shift-z', run: command('onRedo') },
            { key: 'Mod-y', run: command('onRedo') },
            ...defaultKeymap,
          ]),
          config.current.of(configuration(latest.current)),
          EditorView.domEventHandlers({
            cut(event, view) {
              const { selection, readOnly } = view.state;
              if (!event.clipboardData || readOnly || selection.ranges.length !== 1 || selection.main.empty) return false;
              const { from, to } = selection.main;
              transfer = cutText(event.clipboardData, view.state.sliceDoc(from, to));
              view.dispatch({ changes: { from, to }, userEvent: 'delete.cut', scrollIntoView: true });
              return true;
            },
            paste(event) {
              transfer = event.clipboardData?.getData(cutType);
              pastedEol = event.clipboardData?.getData('text/plain')?.includes('\r\n') ? '\r\n' : undefined;
              return false;
            },
            click(event, view) {
              const callback = latest.current.onHighlightClick;
              if (!callback) return false;
              const target = event.target instanceof Element ? event.target.closest('.cm-wt-hl-clickable[data-hl-index]') : null;
              if (!target) return false;
              const index = target.getAttribute('data-hl-index')!;
              const original = latest.current.highlights?.[Number(index)];
              if (!original) return false;
              let mapped: Span | null = null;
              const pos = view.posAtDOM(target);
              view.state.field(highlightField).between(pos, pos, (a, b, mark) => {
                if (mark.spec.attributes['data-hl-index'] === index) mapped = selected(a, b);
              });
              const highlight = mapped ? { ...original, ...(mapped as Span) } : null;
              if (!highlight) return false;
              // Do not hijack drag-selections spanning across text.
              const sel = view.state.selection.main;
              if (!sel.empty) {
                const selectedSpan = selected(sel.from, sel.to);
                if (selectedSpan && (selectedSpan.start < highlight.start || selectedSpan.end > highlight.end)) {
                  return false;
                }
              }
              callback({ highlight, anchorRect: target.getBoundingClientRect() });
              return false;
            },
          }),
          EditorView.updateListener.of(update => {
            if (update.transactions.some(tr => tr.annotation(externalSync))) return;
            if (update.docChanged) {
              const event = (name: string) => update.transactions.some(tr => tr.isUserEvent(name));
              if (composingActiveRef.current || update.view.composing || event('input.type.compose')) {
                pending = pending ? pending.compose(update.changes) : update.changes;
                if (!composingActiveRef.current) {
                  doc.setComposition(side, true);
                  composingActiveRef.current = true;
                  if (!update.view.compositionStarted) end();
                }
                return;
              }
              submit(update.changes, event('input.paste'), event('delete.cut'));
            }
            if (!composingActiveRef.current && (update.selectionSet || update.docChanged)) reportCursor();
          }),
        ],
      });
    };

    const view = new EditorView({ state: createEditorState.current(), parent });
    viewRef.current = view;
    // Subscribe synchronously: React can skip intermediate deliveries in a batch.
    const unsubscribe = doc.subscribeSelector(
      s => ({ draft: s.draft, rev: side === 'source' ? s.sourceRevision : s.targetRevision, reset: s.resetSignal }),
      (nextSlice, beforeSlice) => {
        if (submitting || nextSlice.reset !== reset.current || nextSlice.rev === beforeSlice.rev) return;
        const next = nextSlice.draft;
        const before = beforeSlice.draft;
        const receipt = summary(next);
        const prev = summary(before);
        const sameSession = prev && receipt && receipt.session === prev.session;
        const native = sameSession && receipt !== prev && receipt.utf16?.filter(e => e.side === side);
        const u16Key = side === 'source' ? 'source_utf16' : 'target_utf16';
        const length = prev ? prev.stats[u16Key] : before[side].length;
        const nextLength = receipt ? receipt.stats[u16Key] : next[side].length;
        let changes: ChangeSet | undefined;
        if (native && native.length) {
          changes = ChangeSet.empty(length);
          for (const { from_u16: from, to_u16: to, text: insert } of native) {
            if (!(0 <= from && from <= to && to <= changes.newLength)) { changes = undefined; break; }
            changes = changes.compose(ChangeSet.of({ from, to, insert }, changes.newLength));
          }
        }
        if (changes?.newLength !== nextLength) changes = ChangeSet.of({ from: 0, to: length, insert: next[side] }, length);
        if (pending) {
          const mapped = pending.map(changes);
          changes = changes.map(pending, true);
          pending = mapped;
        }
        view.dispatch({ changes, annotations: externalSync.of(true) });
      },
      (a, b) => a.draft === b.draft || (a.rev === b.rev && a.reset === b.reset),
    );
    // Scrolling or clicking in either box says where the reader wants to look, so the draft is not followed past that.
    const panes = view.dom.closest('.editor-panes') ?? view.dom;
    const takeOverEvents = ['wheel', 'touchmove', 'pointerdown', 'keydown'];
    // Whether the place being written was on screen at the reader's last scroll.
    let writeShown = true;
    const takeOver = (event: Event) => {
      if (!(event.target as Element).closest('.cm-editor')) return;
      if (leading.current) writeShown = true;
      leading.current = false;
    };
    for (const type of takeOverEvents) panes.addEventListener(type, takeOver, { passive: true });
    Object.defineProperty(view.contentDOM, '__cm6Marks', { get: () => view.state.field(highlightField), configurable: true });
    Object.defineProperty(view.contentDOM, '__cm6View', { value: view, configurable: true });

    const onBlur = () => {
      if (composingActiveRef.current) finish();
      snapshot();
    };
    let lastTop = view.scrollDOM.scrollTop;
    const writeEndShown = () => {
      const scroller = view.scrollDOM;
      const draftBox = view.contentDOM.querySelector('.segment-draft')?.getBoundingClientRect();
      if (draftBox) {
        const frame = scroller.getBoundingClientRect();
        return draftBox.bottom > frame.top && draftBox.bottom <= frame.bottom + 1;
      }
      // Between two units, a translation being appended is written at the end of the box.
      return scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1;
    };
    const onScroll = () => {
      const top = view.scrollDOM.scrollTop;
      const down = top > lastTop;
      lastTop = top;
      if (!leading.current && latest.current.following && !suppressScroll.current) {
        // Scrolling down to it, or back to it from either side. A nudge that keeps it on screen does not count.
        const shown = writeEndShown();
        if (shown && (down || !writeShown)) leading.current = true;
        writeShown = shown;
      }
      // While the box follows the draft, its scrolling is not the reader's: the other box stays where it is, also when
      // the last segment's scroll arrives after the translation has ended.
      if (leading.current || suppressScroll.current || composingActiveRef.current || view.composing) return;
      const ratio = readScrollRatio(view.scrollDOM);
      if (ratio !== null) {
        snapshot();
        latest.current.onScrollRatio?.(ratio);
      }
    };

    view.contentDOM.addEventListener('compositionstart', start, true);
    view.contentDOM.addEventListener('compositionend', end);
    view.contentDOM.addEventListener('focus', snapshot);
    view.contentDOM.addEventListener('blur', onBlur);
    view.scrollDOM.addEventListener('scroll', onScroll, { passive: true });

    const handoff = latest.current.consumeInitialHandoff?.() ?? null;
    if (handoff?.selection) {
      const session = projection(doc.getSnapshot().draft).session;
      const anchor = scalarToUtf16InSession(session, side, handoff.selection.anchor);
      const head = scalarToUtf16InSession(session, side, handoff.selection.head);
      if (anchor !== null && head !== null) {
        view.dispatch({ selection: EditorSelection.range(anchor, head), annotations: externalSync.of(true) });
      }
    }
    if (handoff?.focused) view.contentDOM.focus({ preventScroll: true });
    const ratio = handoff?.scrollRatio;
    if (ratio != null) requestAnimationFrame(() => {
      if (viewRef.current !== view || reset.current !== props.resetSignal) return;
      const scroller = view.scrollDOM;
      suppressScrollBriefly();
      scroller.scrollTop = Math.round(ratio * (scroller.scrollHeight - scroller.clientHeight));
    });

    return () => {
      unsubscribe();
      doc.setComposition(side, false);
      snapshot();
      view.contentDOM.removeEventListener('compositionstart', start, true);
      view.contentDOM.removeEventListener('compositionend', end);
      view.contentDOM.removeEventListener('focus', snapshot);
      view.contentDOM.removeEventListener('blur', onBlur);
      view.scrollDOM.removeEventListener('scroll', onScroll);
      for (const type of takeOverEvents) panes.removeEventListener(type, takeOver);
      Reflect.deleteProperty(view.contentDOM, '__cm6Marks');
      delete (view.contentDOM as unknown as { __cm6View?: unknown }).__cm6View;
      if (suppressRaf.current !== null) {
        cancelAnimationFrame(suppressRaf.current);
        suppressRaf.current = null;
      }
      view.destroy();
      viewRef.current = null;
    };
  // Mount once per CM6 lifecycle; reactive props update via compartments/effects below.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.id]);

  useLayoutEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    if (reset.current !== props.resetSignal) {
      reset.current = props.resetSignal;
      doc.setComposition(side, false);
      composingActiveRef.current = false;
      pendingCaretRef.current = null;
      // Blink's native undo stack retains edited lines after setState.
      // Removing the editing host releases its entries when changing files.
      const focused = view.hasFocus;
      const state = createEditorState.current!();
      view.dom.remove();
      try {
        view.setState(state);
      } finally {
        containerRef.current!.appendChild(view.dom);
      }
      if (focused) view.contentDOM.focus({ preventScroll: true });
      suppressScrollBriefly();
      view.scrollDOM.scrollTop = 0;
      return;
    }
    const pending = pendingCaretRef.current;
    if (!pending) return;
    const snap = doc.getSnapshot();
    const rev = side === 'source' ? snap.sourceRevision : snap.targetRevision;
    const matchesExpected = pending.expectedText === undefined
      || (pending.expectedText.length === view.state.doc.length && pending.expectedText === view.state.doc.toString());
    const pos = matchesExpected ? scalarToUtf16InSession(projection(snap.draft).session, side, pending.offset) : null;
    if (pos !== null || rev !== pending.baseRev) pendingCaretRef.current = null;
    if (pos === null) return;
    suppressScrollBriefly();
    view.dispatch({ selection: EditorSelection.cursor(pos), effects: EditorView.scrollIntoView(pos), annotations: externalSync.of(true) });
    view.contentDOM.focus({ preventScroll: true });
  });

  useLayoutEffect(() => {
    const view = viewRef.current;
    if (!view || props.highlights === null) return;
    const marks = buildDecorations(view.state.doc, projection(doc.getSnapshot().draft).session, side, props.highlights);
    if (sameMarks(marks, view.state.field(highlightField))) return;
    view.dispatch({ effects: setHighlightsEffect.of(marks), annotations: externalSync.of(true) });
  }, [props.resetSignal, props.highlights, doc, side]);

  // Draw the draft after the value above is in the document, and keep it in view until the user scrolls or clicks in
  // the editor. The next translation follows again.
  const { draft, draftLabel = '', following } = props;
  useEffect(() => { if (following) leading.current = true; }, [following]);
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    const offset = draft ? scalarToUtf16InSession(projection(doc.getSnapshot().draft).session, side, draft.at) : null;
    let decorations: DecorationSet = Decoration.none;
    if (draft && offset !== null) {
      const at = Math.min(offset, view.state.doc.length);
      // A block widget belongs above the line that starts here, else below the line that ends here.
      const widgetSide = view.state.doc.lineAt(at).from === at ? -1 : 1;
      decorations = Decoration.set(Decoration.widget({ widget: new DraftWidget(draft.text, draftLabel), block: true, side: widgetSide }).range(at));
      view.dispatch({ effects: setDraftEffect.of(decorations), annotations: externalSync.of(true) });
      if (leading.current) followDraft(view, at);
    } else if (view.state.field(draftField) !== Decoration.none) {
      // A box that gets shorter as the draft goes may be scrolled by the browser; that is not the reader either.
      suppressScrollBriefly();
      view.dispatch({ effects: setDraftEffect.of(decorations), annotations: externalSync.of(true) });
    }
  }, [draft, draftLabel, props.resetSignal, doc, side, suppressScrollBriefly]);

  const { disabled, placeholder, describedBy, labelledBy, id } = props;
  useEffect(() => {
    viewRef.current?.dispatch({
      effects: config.current.reconfigure(configuration(latest.current)),
      annotations: externalSync.of(true),
    });
  }, [disabled, placeholder, describedBy, labelledBy, id]);

  useImperativeHandle(ref, () => ({
    focus() {
      viewRef.current?.contentDOM.focus();
    },
    snapshotState() {
      return captureViewSnapshot(viewRef.current);
    },
    reveal(span: Span) {
      const view = viewRef.current;
      if (!view) return false;
      const range = resolveCm6Span(view.state.doc, projection(doc.getSnapshot().draft).session, side, span);
      if (!range) return false;
      const selection = EditorSelection.range(range[0], range[1]);
      suppressScrollBriefly();
      view.contentDOM.focus({ preventScroll: true });
      view.dispatch({ selection, effects: EditorView.scrollIntoView(selection, { y: 'center' }) });
      view.dom.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      return true;
    },
    selection() {
      const view = viewRef.current;
      if (!view) return null;
      const { from, to } = view.state.selection.main;
      return selected(from, to);
    },
    setCaret(offset: ScalarOffset, expectedText?: string) {
      const view = viewRef.current;
      const snap = doc.getSnapshot();
      const matchesExpected = expectedText === undefined
        || (view !== null && expectedText.length === view.state.doc.length && expectedText === view.state.doc.toString());
      if (!view || !matchesExpected) {
        pendingCaretRef.current = { offset, expectedText, baseRev: side === 'source' ? snap.sourceRevision : snap.targetRevision };
        return;
      }
      pendingCaretRef.current = null;
      const pos = scalarToUtf16InSession(projection(snap.draft).session, side, offset);
      if (pos === null) return;
      suppressScrollBriefly();
      view.contentDOM.focus({ preventScroll: true });
      view.dispatch({
        selection: EditorSelection.cursor(pos), effects: EditorView.scrollIntoView(pos), annotations: externalSync.of(true),
      });
    },
    showStart() {
      const view = viewRef.current;
      if (!view || composingActiveRef.current || view.composing) return;
      // Not marked external, so the new caret is reported like one the user placed.
      view.dispatch({ selection: EditorSelection.cursor(0) });
      suppressScrollBriefly();
      view.scrollDOM.scrollTop = 0;
    },
    scrollRatio() {
      return readScrollRatio(viewRef.current?.scrollDOM ?? null);
    },
    reading(manuscript, readingSide) {
      const view = viewRef.current;
      const live = summary(doc.getSnapshot().draft);
      if (!manuscript.info.linked || live?.info !== manuscript.info || !view || view.composing || composingActiveRef.current) return;
      if (view.state.doc.length !== live.stats[readingSide === 'source' ? 'source_utf16' : 'target_utf16']) return;
      const top = view.scrollDOM.scrollTop;
      const y = Math.max(0, top - view.documentPadding.top);
      const block = view.lineBlockAtHeight(y);
      let pos = block.from + Math.floor(block.length * Math.min(1, Math.max(0, y - block.top) / Math.max(1, block.height)));
      if (pos > 0 && pos < view.state.doc.length) {
        const pair = view.state.doc.sliceString(pos - 1, pos + 1);
        if (pair.charCodeAt(0) >= 0xd800 && pair.charCodeAt(0) <= 0xdbff
          && pair.charCodeAt(1) >= 0xdc00 && pair.charCodeAt(1) <= 0xdfff) pos -= 1;
      }
      const at = manuscript.session.utf16ToScalar(readingSide, pos);
      const pair = manuscript.session.reading(readingSide, at);
      if (!pair) return;
      const bounds = readingBounds(view, manuscript.session, readingSide, pair[0]);
      if (!bounds) return;
      const [a, b] = bounds;
      const fraction = Math.min(1, Math.max(0, (top - a) / Math.max(1, b - a)));
      return { info: manuscript.info, session: manuscript.session, range: pair[1], fraction };
    },
    setScrollRatio(ratio: number, reading?: ReadingPosition) {
      const view = viewRef.current;
      if (!view || composingActiveRef.current || view.composing) return;
      const scroller = view.scrollDOM;
      const max = scroller.scrollHeight - scroller.clientHeight;
      if (max <= 0) return;
      const bounds = reading && summary(doc.getSnapshot().draft)?.info === reading.info
        ? readingBounds(view, reading.session, side, reading.range) : null;
      const position = bounds && reading ? bounds[0] + (bounds[1] - bounds[0]) * reading.fraction : ratio * max;
      const nextTop = Math.round(Math.max(0, Math.min(max, position)));
      if (Math.abs(scroller.scrollTop - nextTop) < 1) return;
      suppressScrollBriefly();
      scroller.scrollTop = nextTop;
    },
  }), [suppressScrollBriefly, doc, side, selected, captureViewSnapshot]);

  return (
    <div
      ref={containerRef}
      className="cm6-editor-host"
      data-editor-engine="cm6"
      data-editor-id={props.id}
      hidden={!!props.hidden}
    />
  );
}));
