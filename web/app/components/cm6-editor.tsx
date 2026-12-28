'use client';

// Lazy-loaded CodeMirror 6 editor for manuscript mode.
// Keeps quick mode free of CM6 bundle weight, preserves raw Unicode scalar
// coordinates & CRLF bytes on untouched regions, keeps cross-line IME replacements
// as one undo step, renders verified inline highlight decorations, and uses native
// EditorSelection + EditorView.scrollIntoView (zero mirror DOM).
import { forwardRef, useCallback, useEffect, useImperativeHandle, useLayoutEffect, useRef } from 'react';
import {
  Annotation,
  ChangeSet,
  Compartment,
  EditorSelection,
  EditorState,
  StateEffect,
  StateField,
  type ChangeDesc,
  type Range,
} from '@codemirror/state';
import {
  Decoration,
  EditorView,
  drawSelection,
  highlightActiveLine,
  keymap,
  placeholder as cmPlaceholder,
  WidgetType,
  type DecorationSet,
} from '@codemirror/view';
import { defaultKeymap } from '@codemirror/commands';
import { flushCm6Observer } from '../../lib/cm6-observer-adapter';
import {
  applyDomChangesToRawWithRange, cutText, cutType,
  createCompositionTracker,
  createRawTextMapper,
  domUtf16ToScalar,
  normalizeLineBreaks,
  rawSpanFromDomRange,
  scalarToDomUtf16,
  type DomChange,
  type EditRangeHint,
  type TypedChanges,
} from '../../lib/editor-coords';
import { highlightSegments } from '../../lib/review-report.js';
import type { ScalarOffset, Span } from '../../lib/workbench-model';
import { changesOf } from '../../lib/draft-ownership';
import type { EditorEdit, EditorWrite, EditorHighlight, EditorHighlightClickInfo, EditorSurfaceHandle, ReadingPosition } from './editor-surface';

export type Cm6HandoffState = {
  focused: boolean;
  selection: { anchor: ScalarOffset; head: ScalarOffset } | null;
  scrollRatio: number | null;
};

export type Cm6EditorProps = {
  id: string;
  write?: EditorWrite;
  value: string;
  valueRevision?: number;
  placeholder?: string;
  disabled?: boolean;
  describedBy?: string;
  labelledBy?: string;
  hidden?: boolean;
  highlights?: readonly EditorHighlight[] | null;
  draft?: { at: number; text: string } | null;
  draftLabel?: string;
  /** Whether a translation is being written; each time it starts, the editor follows the draft again. */
  following?: boolean;
  /** Reads the latest handoff snapshot captured from the outgoing textarea immediately before CM6 mounts. */
  consumeInitialHandoff?: () => Cm6HandoffState | null;
  /** Called on focus/blur and right before CM6 unmounts so returning to textarea preserves live focus/selection/scroll. */
  onStateSnapshot?: (snapshot: Cm6HandoffState) => void;
  onScrollRatio?: (ratio: number) => void;
  onCursorChange?: (offset: ScalarOffset) => void;
  onHighlightClick?: (info: EditorHighlightClickInfo) => void;
  onEdit(value: string, edit: EditorEdit): void;
  onUndo?: () => void;
  onRedo?: () => void;
};

const externalSync = Annotation.define<boolean>();

// The history entry retains scalar lengths, not a copy of inserted or
// removed prose. Let CM map selection direction and invert the same edit.
function projectWrite(view: EditorView, write: EditorWrite, value: string, normalized: string) {
  const [before, after] = write.undo ? [value, write.base] : [write.base, value];
  const mapper = createRawTextMapper(before);
  const changes = [];
  for (const { start, oldEnd, inserted } of changesOf(write.edits, after) ?? []) {
    const range = mapper.locateDomSpan(start, oldEnd);
    if (!range) return;
    changes.push({ ...range, insert: normalizeLineBreaks(inserted) });
  }
  const base = write.undo ? view.state.toText(normalized) : view.state.doc;
  const forward = ChangeSet.of(changes, base.length);
  const edits = write.undo ? forward.invert(base) : forward;
  // A single undo step can include several deliveries. Only use a
  // transaction when it exactly describes this view's transition.
  if (edits.length !== view.state.doc.length) return;
  const tr = view.state.update({ changes: edits, annotations: externalSync.of(true) });
  if (tr.newDoc.toString() === normalized) return tr;
}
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

/**
 * Map existing highlight marks through a local CM6 transaction, immediately removing
 * any highlight whose range is touched (an insertion strictly inside `(from, to)` or
 * any deletion/replacement overlapping `[from, to)`). Never shortens or stretches a
 * touched highlight.
 */
function mapHighlightsThroughLocalChanges(decorations: DecorationSet, changes: ChangeDesc): DecorationSet {
  if (decorations === Decoration.none) return Decoration.none;
  const changedRanges: { fromA: number; toA: number }[] = [];
  changes.iterChangedRanges((fromA, toA) => {
    changedRanges.push({ fromA, toA });
  });
  if (changedRanges.length === 0) return decorations;

  const kept: Range<Decoration>[] = [];
  let changed = false;
  let cursor = 0;
  const iter = decorations.iter();
  while (iter.value !== null) {
    const from = iter.from;
    const to = iter.to;
    while (cursor < changedRanges.length && changedRanges[cursor].toA <= from) {
      cursor += 1;
    }
    let touched = false;
    for (let i = cursor; i < changedRanges.length; i += 1) {
      const r = changedRanges[i];
      if (r.fromA >= to) break;
      if (r.fromA === r.toA) {
        if (r.fromA > from && r.fromA < to) {
          touched = true;
          break;
        }
      } else if (r.fromA < to && r.toA > from) {
        touched = true;
        break;
      }
    }
    if (touched) {
      changed = true;
    } else {
      const newFrom = changes.mapPos(from, 1);
      const newTo = changes.mapPos(to, -1);
      if (newTo - newFrom === to - from && newFrom < newTo) {
        if (newFrom !== from || newTo !== to) changed = true;
        kept.push(iter.value.range(newFrom, newTo));
      } else {
        changed = true;
      }
    }
    iter.next();
  }
  if (!changed) return decorations;
  return kept.length === 0 ? Decoration.none : Decoration.set(kept, true);
}

function decorationSetsEqual(a: DecorationSet, b: DecorationSet): boolean {
  if (a === b) return true;
  const ia = a.iter();
  const ib = b.iter();
  while (ia.value !== null && ib.value !== null) {
    if (ia.from !== ib.from || ia.to !== ib.to) return false;
    const sa = ia.value.spec?.attributes as Record<string, string> | undefined;
    const sb = ib.value.spec?.attributes as Record<string, string> | undefined;
    if ((sa?.['data-hl-kind'] ?? '') !== (sb?.['data-hl-kind'] ?? '')) return false;
    if ((sa?.['data-hl-index'] ?? '') !== (sb?.['data-hl-index'] ?? '')) return false;
    if ((sa?.title ?? '') !== (sb?.title ?? '')) return false;
    ia.next();
    ib.next();
  }
  return ia.value === null && ib.value === null;
}

const highlightField = StateField.define<DecorationSet>({
  create() {
    return Decoration.none;
  },
  update(decorations, tr) {
    let next = decorations;
    if (tr.docChanged) {
      // External replacement (undo, redo, import, translation, clear) must never carry
      // highlights from the previous document; local edits map untouched marks and drop
      // touched marks immediately.
      next = tr.annotation(externalSync)
        ? Decoration.none
        : mapHighlightsThroughLocalChanges(decorations, tr.changes);
    }
    for (const effect of tr.effects) {
      if (effect.is(setHighlightsEffect)) next = effect.value;
    }
    return next;
  },
  provide: field => EditorView.decorations.from(field),
});

function buildDecorations(rawText: string, docLength: number, highlights?: readonly EditorHighlight[] | null): DecorationSet {
  if (!highlights || highlights.length === 0 || docLength === 0) return Decoration.none;
  const mapper = createRawTextMapper(rawText);
  const ranges: Range<Decoration>[] = [];
  for (let i = 0; i < highlights.length; i += 1) {
    const item = highlights[i]!;
    if (item.start >= item.end) continue;
    const located = mapper.locateDomSpan(item.start, item.end, item.expectedText);
    if (!located) continue;
    const clampedFrom = Math.max(0, Math.min(docLength, located.from));
    const clampedTo = Math.max(0, Math.min(docLength, located.to));
    if (clampedFrom >= clampedTo) continue;
    const isTermHighlight = item.kind === 'term-verified' || item.kind === 'term-conflict' || item.kind === 'term-review';
    const attrs: Record<string, string> = {
      'data-hl-kind': item.kind,
      'data-hl-index': String(i),
      ...(item.title ? { title: item.title } : {}),
    };
    ranges.push(
      Decoration.mark({
        class: isTermHighlight
          ? `cm-wt-hl cm-wt-hl-${item.kind} cm-wt-hl-clickable`
          : `cm-wt-hl cm-wt-hl-${item.kind}`,
        attributes: attrs,
      }).range(clampedFrom, clampedTo),
    );
  }
  if (ranges.length === 0) return Decoration.none;
  return Decoration.set(ranges, true);
}

// CodeMirror indexes rendered line heights, including wrapped paragraphs.
// Partial selections use their portion of the line. No mirrored DOM or
// off-screen measurement is needed.
function readingBounds(view: EditorView, raw: string, [a, b]: [number, number]) {
  const start = scalarToDomUtf16(raw, a);
  const end = scalarToDomUtf16(raw, b);
  if (start === null || end === null || start >= end || end > view.state.doc.length) return null;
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

export const Cm6Editor = forwardRef<Cm6EditorHandle, Cm6EditorProps>(function Cm6Editor(props, ref) {
  const containerRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  // Whether this box is following a draft: from the start of a translation until the reader scrolls or clicks in either box,
  // and again once the reader scrolls back to where it is being written.
  const leading = useRef(false);
  const followingRef = useRef(false);
  followingRef.current = Boolean(props.following);
  const editableComp = useRef(new Compartment());
  const readOnlyComp = useRef(new Compartment());
  const placeholderComp = useRef(new Compartment());
  const contentAttrsComp = useRef(new Compartment());

  const latestRaw = useRef(props.value);
  latestRaw.current = props.value;
  const latestPropsValueRef = useRef(props.value);
  latestPropsValueRef.current = props.value;
  const latestPropsRevisionRef = useRef(props.valueRevision);
  latestPropsRevisionRef.current = props.valueRevision;
  const lastViewRawRef = useRef<string | null>(null);
  const latestHighlights = useRef(props.highlights);
  latestHighlights.current = props.highlights;
  const onEditRef = useRef(props.onEdit);
  onEditRef.current = props.onEdit;
  const onScrollRatioRef = useRef(props.onScrollRatio);
  onScrollRatioRef.current = props.onScrollRatio;
  const onCursorChangeRef = useRef(props.onCursorChange);
  onCursorChangeRef.current = props.onCursorChange;
  const onHighlightClickRef = useRef(props.onHighlightClick);
  onHighlightClickRef.current = props.onHighlightClick;
  const onUndoRef = useRef(props.onUndo);
  onUndoRef.current = props.onUndo;
  const onRedoRef = useRef(props.onRedo);
  onRedoRef.current = props.onRedo;
  const consumeInitialHandoffRef = useRef(props.consumeInitialHandoff);
  consumeInitialHandoffRef.current = props.consumeInitialHandoff;
  const onStateSnapshotRef = useRef(props.onStateSnapshot);
  onStateSnapshotRef.current = props.onStateSnapshot;

  const composingActiveRef = useRef(false);
  const suppressScroll = useRef(false);
  const suppressRaf = useRef<number | null>(null);
  const pendingCaretRef = useRef<{ offset: ScalarOffset; expectedText?: string; baseText: string } | null>(null);

  const captureViewSnapshot = (view: EditorView | null): Cm6HandoffState | null => {
    if (!view) return null;
    const { anchor, head } = view.state.selection.main;
    const sAnchor = domUtf16ToScalar(latestRaw.current, anchor);
    const sHead = anchor === head ? sAnchor : domUtf16ToScalar(latestRaw.current, head);
    return {
      focused: view.hasFocus || document.activeElement === view.contentDOM,
      selection: sAnchor !== null && sHead !== null ? { anchor: sAnchor, head: sHead } : null,
      scrollRatio: readScrollRatio(view.scrollDOM),
    };
  };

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

    const initialDoc = normalizeLineBreaks(latestRaw.current);
    const contentAttrs = buildContentAttrs(props);

    const workbenchKeymap = keymap.of([
      {
        key: 'Mod-z',
        run: () => {
          if (!onUndoRef.current) return false;
          onUndoRef.current();
          return true;
        },
      },
      {
        key: 'Mod-Shift-z',
        run: () => {
          if (!onRedoRef.current) return false;
          onRedoRef.current();
          return true;
        },
      },
      {
        key: 'Mod-y',
        run: () => {
          if (!onRedoRef.current) return false;
          onRedoRef.current();
          return true;
        },
      },
      ...defaultKeymap,
    ]);

    let editContext: EventTarget | null = null;
    let transfer: string | undefined;
    // One composition is one change of the text it started from, however many steps the input method took.
    let composed: { base: string; changes: ChangeSet } | null = null;
    const typedBy = (base: string, changes: ChangeSet): TypedChanges | undefined => {
      const edits: DomChange[] = [];
      changes.iterChanges((fromA, toA, _fromB, _toB, inserted) => {
        edits.push({ fromA, toA, inserted: inserted.toString() });
      });
      const ranges = applyDomChangesToRawWithRange(base, edits)?.ranges;
      return ranges ? { base, ranges } : undefined;
    };
    const composition = createCompositionTracker({
      scheduleFallback(onFire) {
        let timerId: ReturnType<typeof setTimeout> | null = null;
        let rafId: number | null = requestAnimationFrame(() => {
          rafId = null;
          timerId = setTimeout(() => {
            timerId = null;
            onFire();
          }, 50);
        });
        return () => {
          if (rafId !== null) {
            cancelAnimationFrame(rafId);
            rafId = null;
          }
          if (timerId !== null) {
            clearTimeout(timerId);
            timerId = null;
          }
        };
      },
      flushPendingObserver() {
        return flushCm6Observer(viewRef.current);
      },
      onFinalize(syncFromView) {
        composingActiveRef.current = false;
        const activeView = viewRef.current;
        if (!activeView) return;
        if (syncFromView) {
          const docStr = activeView.state.doc.toString();
          if (normalizeLineBreaks(latestRaw.current) !== docStr) {
            latestRaw.current = docStr;
            lastViewRawRef.current = docStr;
          }
        }
        const typed = composed ? typedBy(composed.base, composed.changes) : undefined;
        composed = null;
        onEditRef.current(latestRaw.current, { composing: false, ...(typed ? { typed } : {}) });
        if (syncFromView) {
          const cb = onCursorChangeRef.current;
          if (cb) {
            const scalar = domUtf16ToScalar(latestRaw.current, activeView.state.selection.main.from);
            if (scalar !== null) cb(scalar);
          }
        }
      },
    });

    const state = EditorState.create({
      doc: initialDoc,
      extensions: [
        EditorView.lineWrapping,
        drawSelection(),
        highlightActiveLine(),
        editorTheme,
        highlightField,
        draftField,
        workbenchKeymap,
        editableComp.current.of(EditorView.editable.of(!props.disabled)),
        readOnlyComp.current.of(EditorState.readOnly.of(!!props.disabled)),
        placeholderComp.current.of(cmPlaceholder(props.placeholder ?? '')),
        contentAttrsComp.current.of(EditorView.contentAttributes.of(contentAttrs)),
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
            return false;
          },
          click(event, view) {
            const callback = onHighlightClickRef.current;
            if (!callback) return false;
            const target = event.target instanceof Element ? event.target.closest('.cm-wt-hl-clickable[data-hl-index]') : null;
            if (!target) return false;
            const idxRaw = target.getAttribute('data-hl-index');
            const idx = idxRaw !== null ? Number(idxRaw) : -1;
            const highlight = Number.isInteger(idx) && idx >= 0 ? latestHighlights.current?.[idx] : undefined;
            if (!highlight) return false;
            // Do not hijack drag-selections spanning across text.
            const sel = view.state.selection.main;
            if (!sel.empty) {
              const selectedSpan = rawSpanFromDomRange(latestRaw.current, sel.from, sel.to);
              if (selectedSpan && (selectedSpan.start < highlight.start || selectedSpan.end > highlight.end)) {
                return false;
              }
            }
            const rect = target.getBoundingClientRect();
            callback({
              highlight,
              anchorRect: {
                top: rect.top,
                left: rect.left,
                bottom: rect.bottom,
                right: rect.right,
                width: rect.width,
                height: rect.height,
              },
            });
            return false;
          },
        }),
        EditorView.updateListener.of(update => {
          const isExternal = update.transactions.some(tr => tr.annotation(externalSync));
          const isComposeEvent = update.transactions.some(tr => tr.isUserEvent('input.type.compose'));

          if (update.docChanged && isExternal) composed = null;
          if (update.docChanged && !isExternal) {
            // In Chromium EditContext mode, CM6 can close a missed compositionend
            // internally (`view.composing === false`) before a normal non-compose
            // `textupdate` (e.g. typing `!`). Close the prior IME step using the
            // PRE-CHANGE raw text (`latestRaw.current`, never `update.state.doc`)
            // so `!` is applied once as its own separate undo entry.
            if (editContext && composition.isComposing() && !composition.isPendingEnd() && !update.view.composing && !isComposeEvent) {
              composition.closeBeforeNewEdit();
            }
            const prevRaw = latestRaw.current;
            const wasComposing = composition.isComposing() || composition.isPendingEnd() || update.view.composing || isComposeEvent;
            const edits: DomChange[] = [];
            update.changes.iterChanges((fromA, toA, _fromB, _toB, inserted) => {
              edits.push({ fromA, toA, inserted: inserted.toString() });
            });
            const applied = applyDomChangesToRawWithRange(prevRaw, edits);
            const nextRaw = applied ? applied.text : update.state.doc.toString();
            latestRaw.current = nextRaw;
            lastViewRawRef.current = nextRaw;

            const isComposing = composition.onLocalDocChange(update.view.composing, isComposeEvent);
            composingActiveRef.current = isComposing;
            const range: EditRangeHint | undefined =
              applied
              && !isComposing
              && !wasComposing
              && typeof latestPropsRevisionRef.current === 'number'
              && prevRaw === latestPropsValueRef.current
                ? {
                    beforeRevision: latestPropsRevisionRef.current,
                    fromUtf16: applied.fromUtf16,
                    oldToUtf16: applied.oldToUtf16,
                    newToUtf16: applied.newToUtf16,
                  }
                : undefined;
            if (wasComposing || isComposing) {
              composed = composed
                ? { base: composed.base, changes: composed.changes.compose(update.changes) }
                : { base: prevRaw, changes: update.changes };
            }
            const typed = composed
              ? typedBy(composed.base, composed.changes)
              : applied?.ranges
                ? { base: prevRaw, ranges: applied.ranges, pasted: update.transactions.some(tr => tr.isUserEvent('input.paste')),
                  transfer: applied.ranges.length === 1
                  && update.transactions.some(tr => tr.isUserEvent('delete.cut') || tr.isUserEvent('input.paste')) ? transfer : undefined }
                : undefined;
            transfer = undefined;
            if (!isComposing) composed = null;
            const edit: EditorEdit = {
              composing: isComposing,
              ...(range ? { range } : {}),
              ...(typed ? { typed } : {}),
            };
            onEditRef.current(nextRaw, edits.length > 1 ? { ...edit, scattered: true } : edit);
          }

          if (!isExternal && (update.selectionSet || update.docChanged)) {
            const snap = captureViewSnapshot(update.view);
            if (snap) onStateSnapshotRef.current?.(snap);
            const cb = onCursorChangeRef.current;
            if (cb) {
              const scalar = snap?.selection
                ? (snap.selection.anchor <= snap.selection.head ? snap.selection.anchor : snap.selection.head)
                : domUtf16ToScalar(latestRaw.current, update.state.selection.main.from);
              if (scalar !== null) cb(scalar);
            }
          }
        }),
      ],
    });

    const view = new EditorView({ state, parent });
    viewRef.current = view;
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
    lastViewRawRef.current = latestRaw.current;
    Object.defineProperty(view.contentDOM, '__cm6View', { value: view, configurable: true });

    // Capture-phase compositionstart & beforeinput fire BEFORE CM6's bubble-phase
    // DOMObserver deletes a cross-line selection, keeping the entire IME replacement
    // inside a single controller composition transaction (one undo step).
    const onBeforeInputCapture = (event: InputEvent) => {
      if (event.isComposing || event.inputType === 'insertCompositionText' || event.inputType === 'deleteCompositionText') {
        composition.begin();
        composingActiveRef.current = true;
      } else {
        composition.onNonComposeEvent();
        composingActiveRef.current = composition.isComposing();
      }
    };
    const onKeyDownCapture = (event: KeyboardEvent) => {
      if (!event.isComposing && event.key !== 'Process') {
        composition.onNonComposeEvent();
        composingActiveRef.current = composition.isComposing();
      }
    };
    const onCompositionStartCapture = () => {
      composition.begin();
      composingActiveRef.current = true;
    };
    // Bubble-phase listener registered AFTER `new EditorView`: CM6 sets
    // `view.inputState.composing = -1` synchronously in its own `compositionend`
    // handler and defers DOMObserver flushing to a microtask (desktop) or next
    // animation frame (Android Chrome `flushSoon()`). Keep the composition open
    // until that final `docChanged`, a subsequent non-composition event, or the
    // cross-frame fallback timer fires.
    const onCompositionEndBubble = () => {
      composition.onCompositionEnd();
    };
    // With Chromium EditContext, compositionstart/compositionend fire on
    // `view.contentDOM.editContext` (not `contentDOM`), and `textupdate` commits
    // synchronously before `compositionend`, so close immediately so subsequent
    // non-IME input (e.g. `!`) starts its own undo step.
    const onEditContextCompositionEnd = () => {
      composition.finalizeNow();
      composingActiveRef.current = composition.isComposing();
    };
    const onFocus = () => {
      const snap = captureViewSnapshot(view);
      if (snap) onStateSnapshotRef.current?.(snap);
    };
    const onBlur = () => {
      composition.onNonComposeEvent();
      composingActiveRef.current = composition.isComposing();
      const snap = captureViewSnapshot(view);
      if (snap) onStateSnapshotRef.current?.(snap);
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
      if (!leading.current && followingRef.current && !suppressScroll.current) {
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
        const snap = captureViewSnapshot(view);
        if (snap) onStateSnapshotRef.current?.(snap);
        onScrollRatioRef.current?.(ratio);
      }
    };

    view.contentDOM.addEventListener('beforeinput', onBeforeInputCapture, true);
    view.contentDOM.addEventListener('keydown', onKeyDownCapture, true);
    view.contentDOM.addEventListener('compositionstart', onCompositionStartCapture, true);
    view.contentDOM.addEventListener('compositionend', onCompositionEndBubble, false);
    view.contentDOM.addEventListener('focus', onFocus);
    view.contentDOM.addEventListener('blur', onBlur);
    view.scrollDOM.addEventListener('scroll', onScroll, { passive: true });
    editContext = (view.contentDOM as HTMLElement & { editContext?: EventTarget | null }).editContext ?? null;
    if (editContext) {
      editContext.addEventListener('compositionstart', onCompositionStartCapture);
      editContext.addEventListener('compositionend', onEditContextCompositionEnd);
    }

    const initialHighlights = latestHighlights.current;
    if (initialHighlights !== null && initialHighlights !== undefined && initialHighlights.length > 0) {
      const initialDecos = buildDecorations(latestRaw.current, view.state.doc.length, initialHighlights);
      if (initialDecos !== Decoration.none) {
        view.dispatch({ effects: setHighlightsEffect.of(initialDecos), annotations: externalSync.of(true) });
      }
    }

    const handoff = consumeInitialHandoffRef.current?.() ?? null;
    if (handoff) {
      if (handoff.selection) {
        const anchor = scalarToDomUtf16(latestRaw.current, handoff.selection.anchor);
        const head = scalarToDomUtf16(latestRaw.current, handoff.selection.head);
        if (anchor !== null && head !== null) {
          const docLen = view.state.doc.length;
          view.dispatch({
            selection: EditorSelection.range(
              Math.max(0, Math.min(docLen, anchor)),
              Math.max(0, Math.min(docLen, head)),
            ),
            annotations: externalSync.of(true),
          });
        }
      }
      if (handoff.focused) {
        view.contentDOM.focus({ preventScroll: true });
      }
      if (handoff.scrollRatio !== null) {
        const targetRatio = handoff.scrollRatio;
        requestAnimationFrame(() => {
          if (viewRef.current !== view) return;
          const scroller = view.scrollDOM;
          const max = scroller.scrollHeight - scroller.clientHeight;
          if (max > 0) {
            suppressScrollBriefly();
            scroller.scrollTop = Math.round(Math.min(1, Math.max(0, targetRatio)) * max);
          }
        });
      }
    }

    return () => {
      composition.dispose();
      composingActiveRef.current = false;
      const exitSnap = captureViewSnapshot(view);
      if (exitSnap) onStateSnapshotRef.current?.(exitSnap);
      view.contentDOM.removeEventListener('beforeinput', onBeforeInputCapture, true);
      view.contentDOM.removeEventListener('keydown', onKeyDownCapture, true);
      view.contentDOM.removeEventListener('compositionstart', onCompositionStartCapture, true);
      view.contentDOM.removeEventListener('compositionend', onCompositionEndBubble, false);
      view.contentDOM.removeEventListener('focus', onFocus);
      view.contentDOM.removeEventListener('blur', onBlur);
      view.scrollDOM.removeEventListener('scroll', onScroll);
      for (const type of takeOverEvents) panes.removeEventListener(type, takeOver);
      if (editContext) {
        editContext.removeEventListener('compositionstart', onCompositionStartCapture);
        editContext.removeEventListener('compositionend', onEditContextCompositionEnd);
        editContext = null;
      }
      delete (view.contentDOM as unknown as { __cm6View?: unknown }).__cm6View;
      if (suppressRaf.current !== null) {
        cancelAnimationFrame(suppressRaf.current);
        suppressRaf.current = null;
      }
      view.destroy();
      viewRef.current = null;
      lastViewRawRef.current = null;
    };
  // Mount once per CM6 lifecycle; reactive props update via compartments/effects below.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.id]);

  // Sync external value changes (undo, redo, import, translation, TM apply, concordance insert)
  // without clobbering CRLF bytes or emitting cursor jumps.
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    const pending = pendingCaretRef.current;
    let pendingPos: number | null = null;
    if (pending) {
      if (pending.expectedText === undefined || props.value === pending.expectedText) {
        pendingCaretRef.current = null;
        const cmPos = scalarToDomUtf16(props.value, pending.offset);
        if (cmPos !== null) pendingPos = cmPos;
      } else if (props.value !== pending.baseText) {
        pendingCaretRef.current = null;
      }
    }
    if (props.value === lastViewRawRef.current) {
      if (pendingPos !== null) {
        const pos = Math.max(0, Math.min(view.state.doc.length, pendingPos));
        suppressScrollBriefly();
        view.contentDOM.focus({ preventScroll: true });
        view.dispatch({
          selection: EditorSelection.cursor(pos),
          effects: EditorView.scrollIntoView(pos),
          annotations: externalSync.of(true),
        });
      }
      return;
    }
    const normalized = normalizeLineBreaks(props.value);
    const prior = lastViewRawRef.current;
    lastViewRawRef.current = props.value;
    const write = props.write;
    if (pendingPos === null && write?.edits.length && write.base === prior) {
      const tr = projectWrite(view, write, props.value, normalized);
      if (tr) {
        view.dispatch(tr);
        return;
      }
    }
    const current = view.state.doc.toString();
    if (normalized === current) {
      if (pendingPos !== null) {
        const pos = Math.max(0, Math.min(current.length, pendingPos));
        suppressScrollBriefly();
        view.contentDOM.focus({ preventScroll: true });
        view.dispatch({
          selection: EditorSelection.cursor(pos),
          effects: [
            ...(view.state.field(highlightField) !== Decoration.none ? [setHighlightsEffect.of(Decoration.none)] : []),
            EditorView.scrollIntoView(pos),
          ],
          annotations: externalSync.of(true),
        });
      } else if (view.state.field(highlightField) !== Decoration.none) {
        view.dispatch({ effects: setHighlightsEffect.of(Decoration.none), annotations: externalSync.of(true) });
      }
      return;
    }
    if (pendingPos !== null) {
      const pos = Math.max(0, Math.min(normalized.length, pendingPos));
      suppressScrollBriefly();
      view.dispatch({
        changes: { from: 0, to: current.length, insert: normalized },
        selection: EditorSelection.cursor(pos),
        effects: EditorView.scrollIntoView(pos),
        annotations: externalSync.of(true),
      });
      view.contentDOM.focus({ preventScroll: true });
      return;
    }
    const prevSel = view.state.selection.main;
    const nextAnchor = Math.min(prevSel.anchor, normalized.length);
    const nextHead = Math.min(prevSel.head, normalized.length);
    view.dispatch({
      changes: { from: 0, to: current.length, insert: normalized },
      selection: EditorSelection.range(nextAnchor, nextHead),
      annotations: externalSync.of(true),
    });
  }, [props.value, props.write, suppressScrollBriefly]);

  // Sync verified inline highlights incrementally.
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    // `null` signals deferred highlight computation has not caught up to current text:
    // preserve locally mapped highlights (or empty highlights right after an external replace).
    if (props.highlights === null) return;
    // Never let stale highlights computed for an older text overwrite a newer editor document.
    if (props.value !== lastViewRawRef.current && normalizeLineBreaks(props.value) !== view.state.doc.toString()) {
      return;
    }
    const nextDecos = buildDecorations(props.value, view.state.doc.length, props.highlights);
    const currentDecos = view.state.field(highlightField);
    if (decorationSetsEqual(currentDecos, nextDecos)) return;
    view.dispatch({ effects: setHighlightsEffect.of(nextDecos), annotations: externalSync.of(true) });
  }, [props.value, props.highlights]);

  // Draw the draft after the value above is in the document, and keep it in view until the user scrolls or clicks in
  // the editor. The next translation follows again.
  const { draft, draftLabel = '', following } = props;
  useEffect(() => { if (following) leading.current = true; }, [following]);
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    const offset = draft ? scalarToDomUtf16(props.value, draft.at) : null;
    let decorations: DecorationSet = Decoration.none;
    if (draft && offset !== null) {
      const at = Math.min(offset, view.state.doc.length);
      // A block widget belongs above the line that starts here, else below the line that ends here.
      const side = view.state.doc.lineAt(at).from === at ? -1 : 1;
      decorations = Decoration.set(Decoration.widget({ widget: new DraftWidget(draft.text, draftLabel), block: true, side }).range(at));
      view.dispatch({ effects: setDraftEffect.of(decorations), annotations: externalSync.of(true) });
      if (leading.current) followDraft(view, at);
    } else if (view.state.field(draftField) !== Decoration.none) {
      // A box that gets shorter as the draft goes may be scrolled by the browser; that is not the reader either.
      suppressScrollBriefly();
      view.dispatch({ effects: setDraftEffect.of(decorations), annotations: externalSync.of(true) });
    }
  }, [draft, draftLabel, props.value, suppressScrollBriefly]);

  // Sync disabled / placeholder / aria-describedby / aria-labelledby compartments.
  const { disabled, placeholder, describedBy, labelledBy, id } = props;
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    view.dispatch({
      effects: [
        editableComp.current.reconfigure(EditorView.editable.of(!disabled)),
        readOnlyComp.current.reconfigure(EditorState.readOnly.of(!!disabled)),
        placeholderComp.current.reconfigure(cmPlaceholder(placeholder ?? '')),
        contentAttrsComp.current.reconfigure(
          EditorView.contentAttributes.of(buildContentAttrs({ id, describedBy, labelledBy })),
        ),
      ],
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
      const raw = latestRaw.current;
      if (!view) return false;
      const located = highlightSegments(raw, span);
      const cmStart = scalarToDomUtf16(raw, span.start);
      const cmEnd = scalarToDomUtf16(raw, span.end);
      if (!located || cmStart === null || cmEnd === null) return false;
      const docLen = view.state.doc.length;
      const from = Math.max(0, Math.min(docLen, cmStart));
      const to = Math.max(0, Math.min(docLen, cmEnd));
      suppressScrollBriefly();
      view.contentDOM.focus({ preventScroll: true });
      view.dispatch({
        selection: EditorSelection.range(from, to),
        effects: EditorView.scrollIntoView(EditorSelection.range(from, to), { y: 'center' }),
      });
      view.dom.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      return true;
    },
    selection() {
      const view = viewRef.current;
      if (!view) return null;
      const { from, to } = view.state.selection.main;
      return rawSpanFromDomRange(latestRaw.current, from, to);
    },
    setCaret(offset: ScalarOffset, expectedText?: string) {
      const view = viewRef.current;
      if (
        view
        && (expectedText === undefined || latestRaw.current === expectedText)
        && view.state.doc.toString() === normalizeLineBreaks(latestRaw.current)
      ) {
        pendingCaretRef.current = null;
        const cmPos = scalarToDomUtf16(latestRaw.current, offset);
        if (cmPos === null) return;
        const pos = Math.max(0, Math.min(view.state.doc.length, cmPos));
        suppressScrollBriefly();
        view.contentDOM.focus({ preventScroll: true });
        view.dispatch({
          selection: EditorSelection.cursor(pos),
          effects: EditorView.scrollIntoView(pos),
          annotations: externalSync.of(true),
        });
        return;
      }
      pendingCaretRef.current = { offset, expectedText, baseText: latestRaw.current };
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
    reading(doc, side) {
      const view = viewRef.current;
      const raw = latestRaw.current;
      if (!doc.info.linked || raw !== doc[side] || !view || view.composing || composingActiveRef.current) return;
      const top = view.scrollDOM.scrollTop;
      const y = Math.max(0, top - view.documentPadding.top);
      const block = view.lineBlockAtHeight(y);
      const pos = block.from + Math.floor(block.length * Math.min(1, Math.max(0, y - block.top) / Math.max(1, block.height)));
      const at = domUtf16ToScalar(raw, pos);
      if (at === null) return;
      const pair = doc.query<[[number, number], [number, number]] | null>({ op: 'reading', side, at });
      if (!pair) return;
      const bounds = readingBounds(view, raw, pair[0]);
      if (!bounds) return;
      const [a, b] = bounds;
      const fraction = Math.min(1, Math.max(0, (top - a) / Math.max(1, b - a)));
      return { text: side === 'source' ? doc.target : doc.source, range: pair[1], fraction };
    },
    setScrollRatio(ratio: number, reading?: ReadingPosition) {
      const view = viewRef.current;
      if (!view || composingActiveRef.current || view.composing) return;
      const scroller = view.scrollDOM;
      const max = scroller.scrollHeight - scroller.clientHeight;
      if (max <= 0) return;
      const bounds = reading && reading.text === latestRaw.current ? readingBounds(view, reading.text, reading.range) : null;
      const position = bounds && reading ? bounds[0] + (bounds[1] - bounds[0]) * reading.fraction : ratio * max;
      const nextTop = Math.round(Math.max(0, Math.min(max, position)));
      if (Math.abs(scroller.scrollTop - nextTop) < 1) return;
      suppressScrollBriefly();
      scroller.scrollTop = nextTop;
    },
  }), [suppressScrollBriefly]);

  return (
    <div
      ref={containerRef}
      className="cm6-editor-host"
      data-editor-engine="cm6"
      data-editor-id={props.id}
      hidden={!!props.hidden}
    />
  );
});
