// The cursor, review filter and reuse actions address the same native units.
// No paragraph-count fallback or separate index of inferred translations.
import { normMatch } from './content-intent.ts';
import { hasSourceText, hasTargetText, projection, readSlice, readText, sessionDraft } from './draft-ownership.ts';
import { offsets, groupWrites, strip, type ManuscriptStep, type HistoryGroup, type Reuse } from './ownership.ts';
import { WHITESPACE, textSpans } from './segmentation.ts';
import { WuwaTermKernelError } from './wasm/index.mjs';
import { scalarLength } from './text-offsets.js';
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

// Every spec whitespace code point is BMP (<= U+3000), so trimming paragraph
// bounds returned by the Rust kernel steps one UTF-16 code unit and one scalar.
const SPEC_WS_TABLE = new Uint8Array(0x3001);
for (const code of WHITESPACE) SPEC_WS_TABLE[code] = 1;
const isSpecWs = (code: number): boolean => code <= 0x3000 && SPEC_WS_TABLE[code] === 1;

export function segmentParagraphs(text: string): TmSegment[] {
  if (!text) return [];
  const ranges = textSpans(text).paragraphs;
  if (!ranges.length) return [];
  const at = offsets(text);
  return ranges.map(([start, end], index): TmSegment => {
    let u16Start = at.unit(start);
    const u16End = at.unit(end);
    let coreStart = start;
    while (u16Start < u16End && isSpecWs(text.charCodeAt(u16Start))) {
      u16Start += 1;
      coreStart += 1;
    }
    if (u16Start === u16End) {
      return {
        index,
        start: scalarOffset(start),
        end: scalarOffset(end),
        coreStart: scalarOffset(start),
        coreEnd: scalarOffset(start),
        text: '',
      };
    }
    let u16CoreEnd = u16End;
    let coreEnd = end;
    while (u16CoreEnd > u16Start && isSpecWs(text.charCodeAt(u16CoreEnd - 1))) {
      u16CoreEnd -= 1;
      coreEnd -= 1;
    }
    return {
      index,
      start: scalarOffset(start),
      end: scalarOffset(end),
      coreStart: scalarOffset(coreStart),
      coreEnd: scalarOffset(coreEnd),
      text: text.slice(u16Start, u16CoreEnd),
    };
  });
}

export type MemorySlot = {
  id: string;
  receipt: string | null;
  previous: string | null;
  protected: boolean;
  confirmed: string | null;
  automatic: boolean;
  index: number;
  readonly revision: object;
  sourceText: string;
  targetText: string;
  sourceSpan: Span;
  targetSpan: Span | null;
  aligned: boolean;
  partial: boolean;
  omitted: boolean;
};

type Coordinates = [number, number];
type NativeRow = Pick<MemorySlot, 'id' | 'receipt' | 'previous' | 'protected' | 'confirmed' | 'automatic'> & {
  source: Coordinates; target: Coordinates | null; origin: string; trusted: boolean; fillable: boolean;
};
/** Evidence follows the particular delivery, including across edits and moves. */
export function receiptAt(draft: Draft, start: number) {
  return projection(draft).query<{
    index: number; receipt: string; source: Coordinates; target: Coordinates;
  } | null>({ op: 'receipt', start });
}

// A visible segment table can serve several consumers. Only its immutable
// revision is needed to validate an edit, even after the table is collected.
const byDocument = new WeakMap<object, WeakRef<MemorySlot[]>>();

/** Follow the live deliveries, never the wording or original row number. */
export function* liveReferences(
  draft: Draft,
  whole: PromptReferenceRecord | null,
  parts: Readonly<Record<string, PromptReferenceRecord>>,
) {
  if (!whole?.receipt && !Object.keys(parts).length) return;
  const doc = projection(draft);
  if (!doc.info.linked) return;
  const receipts = byDocument.get(doc.info)?.deref()?.map(row => row.receipt)
    ?? doc.query<string[]>({ op: 'receipts' });
  if (whole?.receipt && receipts.includes(whole.receipt)) yield whole;
  for (const key of receipts) {
    const record = key && parts[key];
    if (record) yield record;
  }
}

const spanIn = (draft: Draft, side: 'source' | 'target', [start, end]: Coordinates): Span => ({
  start: scalarOffset(start), end: scalarOffset(end), text: readSlice(draft, side, start, end),
});

/** Reuse an open segment list, but never build the memory table just to
 * check a translation. Index numbers still name the original units. */
export function reviewPairs(draft: Draft) {
  const doc = projection(draft);
  if (!doc.info.linked) return [];
  const rows = byDocument.get(doc.info)?.deref();
  if (rows) return rows;
  const links = doc.query<[number, Coordinates, Coordinates, boolean][]>({ op: 'review_links' });
  return links.map(([index, s, t, locked]) => ({
    index, sourceSpan: spanIn(draft, 'source', s), targetSpan: spanIn(draft, 'target', t), protected: locked,
  }));
}

export function memorySlots(draft: Draft): MemorySlot[] {
  if (!hasSourceText(draft)) return [];
  const doc = projection(draft);
  const cached = byDocument.get(doc.info)?.deref();
  if (cached) return cached;
  const slots = doc.query<NativeRow[]>({ op: 'memory' }).map((row, index): MemorySlot => {
    const s = spanIn(draft, 'source', row.source);
    const t = row.trusted && row.target ? spanIn(draft, 'target', row.target) : null;
    return {
      protected: row.protected, confirmed: row.confirmed, automatic: row.automatic,
      id: row.id, receipt: row.receipt, previous: row.previous,
      index, revision: doc.info,
      sourceSpan: s, targetSpan: t, sourceText: s.text, targetText: t?.text ?? '',
      aligned: row.trusted || row.fillable,
      partial: !row.trusted && !!row.target, omitted: row.origin === 'omitted',
    };
  });
  byDocument.set(doc.info, new WeakRef(slots));
  return slots;
}

type Focus = { index: number; row: NativeRow; prev: Coordinates | null; next: Coordinates | null };

/** A selection can be inside a delivery even when the review splits it into
 * several rows. Never borrow a neighbouring receipt or infer a pair from text. */
export function selectionReferences(
  draft: Draft, side: 'source' | 'target', selected: Span | null, surface: string, direction: 'en' | 'zh',
  whole: PromptReferenceRecord | null, parts: Readonly<Record<string, PromptReferenceRecord>>,
) {
  const doc = projection(draft);
  if (!doc.info.linked || (!selected && (side !== 'source' || readText(draft, 'source').trim() !== surface))) return null;
  const pos = selected?.start ?? 0;
  const focus = doc.query<Focus | { loose: Coordinates } | null>({ op: 'focus', side, at: pos });
  if (!focus || 'loose' in focus) return null;
  const row = focus.row;
  if (!row.trusted || !row.receipt || !row.target) return null;
  const record = parts[row.receipt] ?? (whole?.receipt === row.receipt ? whole : null);
  if (!record?.references?.items.length) return null;
  const source = spanIn(draft, 'source', row.source);
  const target = spanIn(draft, 'target', row.target);
  if (source.text !== strip(record.sourceText) || target.text !== strip(record.targetText)) return null;
  const range = side === 'source' ? source : target;
  if (selected) {
    if (pos < range.start || selected.end > range.end ||
      readSlice(draft, side, pos, selected.end).trim() !== surface) return null;
  } else if (source.text !== surface) return null;

  const { calls, items } = record.references;
  const key = normMatch(surface);
  const related = items.filter(item => {
    const term = side === 'target' ? item[direction] : item[direction === 'en' ? 'zh' : 'en'];
    return (normMatch(term) === key || (side === 'source' && normMatch(item.source) === key))
      && item.call_indexes.some(i => calls[i]?.outcome === 'response_received');
  });
  if (!related.length) return null;
  // A term present in this translation is only a search cue. The reader
  // chooses the occurrence, even when there's just one in the entire draft.
  const words = new Set(related.map(item => item[direction]));
  const query = side === 'source' && words.size === 1 && target.text.includes(related[0]![direction])
    ? related[0]![direction] : '';
  return { items: related, query, target };
}

export function resolveActiveSegment(draft: Draft, cursor: TmSegmentCursor | null): TmActiveSegment {
  const doc = hasSourceText(draft) ? projection(draft) : null;
  const total = doc?.info.count ?? 0;
  const at = cursor?.kind === 'offset' ? cursor.offset : Math.max(0, Math.trunc(cursor?.index ?? 0));
  const side = cursor?.kind === 'offset' ? cursor.side : undefined;
  const result = doc?.query<Focus | { loose: Coordinates } | null>({ op: 'focus', side, at });
  if (!result || 'loose' in result) {
    const loose = side === 'target' && hasTargetText(draft);
    return { index: loose ? -1 : 0, total, sourceText: '', targetText: '', prevSource: null, nextSource: null,
      targetRange: null, hasAlignedTarget: false, ...(loose ? { targetOffsetUnaligned: true } : {}) };
  }
  const { index, row, prev, next } = result;
  const sliceOf = (s: 'source' | 'target', [a, b]: Coordinates) => readSlice(draft, s, a, b);
  const t = row.trusted ? row.target : null;
  return {
    index, total, sourceText: sliceOf('source', row.source), targetText: t ? sliceOf('target', t) : '',
    prevSource: prev && sliceOf('source', prev), nextSource: next && sliceOf('source', next),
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
export function adopt(draft: Draft, choices: readonly { slot: MemorySlot; text: string }[], group?: HistoryGroup) {
  const current = projection(draft);
  if (!choices.length || choices.some(({ slot, text }) => !slot.aligned || !strip(text) || slot.revision !== current.info)) return null;
  const matches = choices.map(({ slot: { sourceSpan: s, targetSpan: t }, text }): Reuse =>
    [[s.start, s.end], t ? [t.start, t.end] : null, text]);
  try {
    groupWrites(current.session, group);
    const step = current.query<ManuscriptStep>({ op: 'reuse', matches });
    const next = sessionDraft(current.session, step, draft.direction, null, current.restoredProtection);
    const splices = step.splices.reverse().map(({ start, end, text }) => ({
      start: scalarOffset(start), oldEnd: scalarOffset(end), newEnd: scalarOffset(start + scalarLength(text)),
    }));
    return { draft: next, splices };
  } catch (error) {
    if (error instanceof WuwaTermKernelError) return null;
    throw error;
  }
}
