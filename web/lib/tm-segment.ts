// The cursor, review filter and reuse actions address the same native units.
// No paragraph-count fallback or separate index of inferred translations.
import { documentOf, setDocument } from './draft-ownership.ts';
import { offsets, reuse, strip, type Reuse } from './ownership.ts';
import { textParagraphs } from './segmentation.ts';
import { WuwaTermKernelError } from './wasm/index.mjs';
import { scalarOffset, type Draft, type PromptReferenceRecord, type ScalarOffset, type Span } from './workbench-model.ts';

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
  receipt?: string | null;
  previous?: string | null;
  /** Why these two are no pair: the translation is another one's or stands elsewhere, or lines of the source wait for theirs. */
  doubt?: 'apart' | 'partial';
};

export type TmSegmentCursor =
  | { kind: 'index'; index: number }
  | { kind: 'offset'; side: 'source' | 'target'; offset: number };

export type TmSegmentAlignmentStatus = {
  status: 'ok' | 'updating' | 'alignment_ambiguous' | 'partly_translated' | 'target_cursor_unaligned';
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

const byDocument = new WeakMap<object, MemorySlot[]>();

/** Follow the live deliveries, never the wording or original row number. */
export function* liveReferences(
  draft: Draft,
  whole: PromptReferenceRecord | null,
  parts: Readonly<Record<string, PromptReferenceRecord>>,
) {
  if (!whole?.receipt && !Object.keys(parts).length) return;
  const doc = documentOf(draft);
  if (!doc.info.linked) return;
  const receipts = byDocument.get(doc.revision)?.map(row => row.receipt)
    ?? doc.query<string[]>({ op: 'receipts' });
  if (whole?.receipt && receipts.includes(whole.receipt)) yield whole;
  for (const key of receipts) {
    const record = key && parts[key];
    if (record) yield record;
  }
}

function span(at: ReturnType<typeof offsets>, [a, b]: Coordinates): Span {
  return { start: scalarOffset(a), end: scalarOffset(b), text: at.text.slice(at.unit(a), at.unit(b)) };
}

/** Reuse an open segment list, but never build the memory table just to
 * check a translation. Index numbers still name the original units. */
export function reviewPairs(draft: Draft) {
  const doc = documentOf(draft);
  if (!doc.info.linked) return [];
  const rows = byDocument.get(doc.revision);
  if (rows) return rows;
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  const links = doc.query<[number, Coordinates, Coordinates, boolean][]>({ op: 'review_links' });
  return links.map(([index, s, t, locked]) => ({
    index, sourceSpan: span(source, s), targetSpan: span(target, t), protected: locked,
  }));
}

export function memorySlots(draft: Draft): MemorySlot[] {
  if (!draft.source) return [];
  const doc = documentOf(draft);
  const cached = byDocument.get(doc.revision);
  if (cached) return cached;
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  const slots = doc.query<NativeRow[]>({ op: 'memory' }).map((row, index): MemorySlot => {
    const s = span(source, row.source);
    const t = row.trusted && row.target ? span(target, row.target) : null;
    return {
      protected: row.protected, confirmed: row.confirmed, automatic: row.automatic,
      id: row.id, receipt: row.receipt, previous: row.previous,
      index, source: { ...s, index, coreStart: s.start, coreEnd: s.end },
      sourceSpan: s, targetSpan: t, sourceText: s.text, targetText: t?.text ?? '',
      aligned: row.trusted || row.fillable, targetCoreStart: t?.start ?? null, targetCoreEnd: t?.end ?? null,
      partial: !row.trusted && !!row.target, omitted: row.origin === 'omitted',
    };
  });
  byDocument.set(doc.revision, slots);
  return slots;
}

type Focus = { index: number; row: NativeRow; prev: Coordinates | null; next: Coordinates | null };

export function resolveActiveSegment(draft: Draft, cursor: TmSegmentCursor | null): TmActiveSegment {
  const doc = draft.source ? documentOf(draft) : null;
  const total = doc?.info.count ?? 0;
  const at = cursor?.kind === 'offset' ? cursor.offset : Math.max(0, Math.trunc(cursor?.index ?? 0));
  const side = cursor?.kind === 'offset' ? cursor.side : undefined;
  const result = doc?.query<Focus | { loose: Coordinates } | null>({ op: 'focus', side, at });
  if (!result || 'loose' in result) {
    const loose = side === 'target' && !!draft.target;
    return { index: loose ? -1 : 0, total, sourceText: '', targetText: '', prevSource: null, nextSource: null,
      targetRange: null, hasAlignedTarget: false, ...(loose ? { targetOffsetUnaligned: true } : {}) };
  }
  const { index, row, prev, next } = result;
  const spanText = (text: string, [a, b]: Coordinates) => {
    const pos = offsets(text);
    return text.slice(pos.unit(a), pos.unit(b));
  };
  const t = row.trusted ? row.target : null;
  return {
    index, total, sourceText: spanText(draft.source, row.source), targetText: t ? spanText(draft.target, t) : '',
    prevSource: prev && spanText(draft.source, prev), nextSource: next && spanText(draft.source, next),
    targetRange: t ? { start: t[0], end: t[1] } : null, hasAlignedTarget: !!t,
    receipt: row.receipt, previous: row.previous,
    ...(!row.trusted && !row.fillable ? { doubt: row.target ? 'partial' : 'apart' } : {}),
  };
}

export function describeTmSegmentAlignment(active: TmActiveSegment): TmSegmentAlignmentStatus {
  return {
    status: active.targetOffsetUnaligned ? 'target_cursor_unaligned'
      : active.doubt === 'partial' ? 'partly_translated' : active.doubt ? 'alignment_ambiguous' : 'ok',
  };
}

/** Apply the choices to their original occurrences as one native edit. */
export function adopt(draft: Draft, choices: readonly { slot: MemorySlot; text: string }[]) {
  const current = memorySlots(draft);
  if (!choices.length || choices.some(({ slot, text }) => !slot.aligned || !strip(text) || slot !== current[slot.index])) return null;
  const matches = choices.map(({ slot: { sourceSpan: s, targetSpan: t }, text }): Reuse =>
    [[s.start, s.end], t ? [t.start, t.end] : null, text]);
  try {
    const { document, splices } = reuse(documentOf(draft), matches);
    const next = { ...draft, target: document.target, alignments: null };
    setDocument(next, document);
    return { draft: next, splices };
  } catch (error) {
    if (error instanceof WuwaTermKernelError) return null;
    throw error;
  }
}
