// The cursor, review filter and reuse actions address the same native units.
// No paragraph-count fallback or separate index of inferred translations.
import { documentOf, setDocument } from './draft-ownership.ts';
import { remapForSplice, remapForTargetFill } from './manuscript.js';
import { offsets, reuse, strip, type Document, type Reuse } from './ownership.ts';
import { textParagraphs } from './segmentation.ts';
import { scalarOffset, type Draft, type ScalarOffset, type Span, type Splice } from './workbench-model.ts';

export type TmSegment = {
  index: number;
  start: ScalarOffset;
  end: ScalarOffset;
  coreStart: ScalarOffset;
  coreEnd: ScalarOffset;
  text: string;
};

export type TmActiveSegment = {
  index: number;
  total: number;
  sourceText: string;
  targetText: string;
  prevSource: string | null;
  nextSource: string | null;
  targetRange: { start: number; end: number } | null;
  hasAlignedTarget: boolean;
  targetOffsetUnaligned?: boolean;
  /** Why these two are no pair: the translation is another one's or stands elsewhere, or lines of the source wait for theirs. */
  doubt?: 'apart' | 'partial';
};

export type TmSegmentCursor =
  | { kind: 'index'; index: number }
  | { kind: 'offset'; side: 'source' | 'target'; offset: number };

export type TmApplySegmentResult = {
  target: string;
  alignments: Draft['alignments'];
  splice: Splice | null;
  applied: boolean;
  reason: 'replaced' | 'inserted' | 'unaligned_target' | 'multi_paragraph_suggestion';
};
export type TmSegmentAlignmentStatus = {
  status: 'ok' | 'alignment_ambiguous' | 'partly_translated' | 'target_cursor_unaligned';
};

export function segmentParagraphs(text: string): TmSegment[] {
  return textParagraphs(text).map((paragraph, index): TmSegment => ({ index, ...paragraph }));
}

export type MemorySlot = {
  id: string;
  receipt: string | null;
  previous: string | null;
  protected: boolean;
  confirmed: string | null;
  automatic: boolean;
  index: number;
  source: TmSegment;
  sourceText: string;
  targetText: string;
  sourceSpan: Span;
  targetSpan: Span | null;
  aligned: boolean;
  targetCoreStart: ScalarOffset | null;
  targetCoreEnd: ScalarOffset | null;
  partial: boolean;
  omitted: boolean;
};

type Coordinates = [number, number];
type NativeRow = Pick<MemorySlot, 'id' | 'receipt' | 'previous' | 'protected' | 'confirmed' | 'automatic'> & {
  source: Coordinates; target: Coordinates | null; origin: string; trusted: boolean; fillable: boolean;
};
/** Evidence follows the particular delivery, including across edits and moves. */
export function receiptAt(draft: Draft, start: number) {
  return documentOf(draft).query<{
    index: number; receipt: string; source: Coordinates; target: Coordinates;
  } | null>({ op: 'receipt', start });
}

const byDocument = new WeakMap<Document, { slots: MemorySlot[]; targets: MemorySlot[] }>();

function memoryView(draft: Draft) {
  const doc = documentOf(draft);
  const cached = byDocument.get(doc);
  if (cached) return cached;
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  const span = (at: typeof source, [a, b]: Coordinates) => ({
    start: scalarOffset(a), end: scalarOffset(b), text: at.text.slice(at.unit(a), at.unit(b)),
  });
  const slots = doc.query<NativeRow[]>({ op: 'memory' }).map((row, index): MemorySlot => {
    const s = span(source, row.source);
    const t = row.trusted && row.target ? span(target, row.target) : null;
    return {
      protected: row.protected, confirmed: row.confirmed, automatic: row.automatic,
      id: row.id, receipt: t ? row.receipt : null, previous: t ? row.previous : null,
      index, source: { ...s, index, coreStart: s.start, coreEnd: s.end },
      sourceSpan: s, targetSpan: t, sourceText: s.text, targetText: t?.text ?? '',
      aligned: row.trusted || row.fillable, targetCoreStart: t?.start ?? null, targetCoreEnd: t?.end ?? null,
      partial: !row.trusted && !!row.target, omitted: row.origin === 'omitted',
    };
  });
  const targets = slots.filter(s => s.targetSpan).sort((a, b) => a.targetSpan!.start - b.targetSpan!.start);
  const view = { slots, targets };
  byDocument.set(doc, view);
  return view;
}

export function memorySlots(draft: Draft) {
  return memoryView(draft).slots;
}

/** An unpaired target has no source cursor. Never borrow a nearby occurrence. */
export function resolveActiveSegment(draft: Draft, cursor: TmSegmentCursor | null): TmActiveSegment {
  if (!cursor) cursor = { kind: 'index', index: 0 };
  const { slots, targets } = memoryView(draft);
  let index = 0;
  if (cursor.kind === 'index') index = Math.max(0, Math.min(Math.trunc(cursor.index), slots.length - 1));
  else {
    const target = cursor.side === 'target';
    const items = target ? targets : slots;
    const key = target ? 'targetSpan' : 'sourceSpan';
    let lo = 0;
    let hi = items.length;
    while (lo < hi) {
      const mid = (lo + hi) >>> 1;
      if (items[mid]![key]!.start <= cursor.offset) lo = mid + 1;
      else hi = mid;
    }
    const row = items[Math.max(0, lo - 1)];
    if (target && draft.target.trim() && (!row || cursor.offset < row.targetSpan!.start || cursor.offset > row.targetSpan!.end)) {
      return { index: -1, total: slots.length, sourceText: '', targetText: '', prevSource: null, nextSource: null,
        targetRange: null, hasAlignedTarget: false, targetOffsetUnaligned: true };
    }
    index = row?.index ?? 0;
  }
  const slot = slots[index];
  return {
    index, total: slots.length, sourceText: slot?.sourceText ?? '', targetText: slot?.targetText ?? '',
    prevSource: slots[index - 1]?.sourceText ?? null, nextSource: slots[index + 1]?.sourceText ?? null,
    targetRange: slot?.targetSpan ?? null, hasAlignedTarget: !!slot?.targetSpan,
    ...(slot && !slot.aligned ? { doubt: slot.partial ? 'partial' : 'apart' } : {}),
  };
}

export function describeTmSegmentAlignment(active: TmActiveSegment): TmSegmentAlignmentStatus {
  return {
    status: active.targetOffsetUnaligned ? 'target_cursor_unaligned'
      : active.doubt === 'partial' ? 'partly_translated' : active.doubt ? 'alignment_ambiguous' : 'ok',
  };
}

/** Reuse and propagation share a transaction. Only structured and legacy
 * files need an additional coordinate projection for their external rows. */
export function adopt(draft: Draft, choices: readonly { slot: MemorySlot; text: string }[]) {
  const current = memorySlots(draft);
  if (!choices.length || choices.some(({ slot, text }) => !slot.aligned || !strip(text) || slot !== current[slot.index])) return null;
  const matches = choices.map(({ slot: { sourceSpan: s, targetSpan: t }, text }): Reuse =>
    [[s.start, s.end], t ? [t.start, t.end] : null, text]);
  const { document, writes } = reuse(documentOf(draft), matches);
  let { alignments, target } = draft;
  if (alignments?.length) {
    for (const { source: [a, b], at, over, prefix, suffix, written } of writes) {
      const prev = offsets(target);
      const size = offsets(written).length;
      target = target.slice(0, prev.unit(at)) + written + target.slice(prev.unit(over?.[1] ?? at));
      alignments = over
        ? remapForSplice(alignments, 'target', draft.source, target, at, over[1], size)
        : remapForTargetFill(alignments, draft.source, target, a, b, at, at + prefix.length, at + size - suffix.length, size);
    }
  }
  const next = { ...draft, target: document.target, alignments };
  setDocument(next, document);
  const one = writes.length === 1 ? writes[0] : null;
  const splice = one ? {
    start: scalarOffset(one.at), oldEnd: scalarOffset(one.over?.[1] ?? one.at),
    newEnd: scalarOffset(one.at + offsets(one.written).length),
  } : null;
  return { draft: next, splice };
}
