import { scalarLength, type TypedChanges } from './editor-coords.ts';
import {
  Document, edit, offsets, plan, strip, translation_of,
  type Notice, type Splice, type SeedUnit,
} from './ownership.ts';
import { decodeState, encodeState, type TranslationState } from './ownership-state.ts';
import { diffSplice } from './semantic-run.js';
import { scalarOffset, type Draft, type PairView, type TranslationPart, type DraftEditSplices, type Splice as RangeEdit } from './workbench-model.ts';

type DraftLike = Pick<Draft, 'source' | 'target' | 'alignments'>;

type Side = 'source' | 'target';
type Range = { start: number; end: number };
export type TextChange = {
  start: number; oldEnd: number; inserted: string; transfer?: string; pasted?: boolean; inferred?: boolean;
};
/** Where an edit wrote, for the callers that know. A side left out is read from the two texts. */
export type DraftChanges = { source?: readonly TextChange[]; target?: readonly TextChange[] };

// A non-enumerable cursor stays local to this realm. Draft spreads must
// neither inherit it nor include the native editor in a worker message.
const cursor = Symbol('manuscript');
type Saved = { json: string; protection?: object[] };
type LocalDraft = DraftLike & { [cursor]?: Document | Saved | null };
export function documentOf(draft: LocalDraft): Document {
  const saved = draft[cursor];
  if (saved instanceof Document && saved.owner.handle) return saved;
  const file = saved instanceof Document ? null : saved;
  const opened = file ? Document.open(draft.source, draft.target, { state: JSON.parse(file.json) })
    : Document.reopen(draft.source, draft.target, draft.alignments);
  try {
    const doc = file?.protection?.length
      ? opened.change({ op: 'restore_protection', entries: file.protection, version: 3 }) : opened;
    setDocument(draft, doc);
    return doc;
  } catch (error) {
    opened.free();
    throw error;
  }
}

export const hasDocument = (draft: LocalDraft): boolean => draft[cursor] instanceof Document && !!draft[cursor].owner.handle;

export function sameSession(a: LocalDraft, b: LocalDraft) {
  return a[cursor] instanceof Document && b[cursor] instanceof Document && a[cursor].owner === b[cursor].owner;
}

export function setDocument(draft: LocalDraft, doc: Document): void {
  Object.defineProperty(draft, cursor, { configurable: true, value: doc });
}

export function startDocument(draft: LocalDraft): void {
  if (!(cursor in draft)) Object.defineProperty(draft, cursor, { configurable: true, value: null });
}

export function releaseDocument(draft: LocalDraft): void {
  const doc = draft[cursor];
  if (doc instanceof Document) doc.free();
  delete draft[cursor];
}

// A stream or a grouped edit can outlive the native 50-step journal.
// Checkpoints follow the immutable revision (including a dispatch mark),
// and fall out of reach with the bounded editor history.
const checkpoints = new WeakMap<object, Saved>();

function save(doc: Document): Saved {
  let saved = checkpoints.get(doc.revision);
  if (!saved) {
    doc.restore();
    saved = {
      json: doc.session.saveStateJson(true),
      protection: doc.restoredProtection ? doc.session.protection(null, false, true) as object[] : undefined,
    };
    checkpoints.set(doc.revision, saved);
  }
  return saved;
}

export function checkpointGroup(draft: LocalDraft) {
  save(documentOf(draft));
}

type History = readonly { draft: LocalDraft }[];

// Preserve older UI entries only when another native change could evict
// them. Ordinary typing drops the oldest UI entry at the same time.
export function protectHistory(draft: LocalDraft, history: History, limit: number, grouping: boolean) {
  const current = draft[cursor];
  if (!(current instanceof Document) || current.depth < limit) return;
  const first = !grouping && history.length === limit ? 1 : 0;
  for (let i = first; i < history.length; i++) {
    const doc = history[i]!.draft[cursor];
    if (!(doc instanceof Document) || doc.owner !== current.owner) continue;
    if (current.depth - doc.depth < limit) break;
    if (checkpoints.has(doc.revision)) continue;
    try { save(doc); } finally { current.restore(); }
  }
}

export function restoreDocument(draft: LocalDraft) {
  const doc = documentOf(draft);
  try {
    doc.restore();
  } catch (error) {
    const saved = checkpoints.get(doc.revision);
    if (!saved || !(error instanceof Error) || !/unknown undo step|nothing to undo|nothing to redo/.test(error.message)) throw error;
    Object.defineProperty(draft, cursor, { configurable: true, value: saved });
    documentOf(draft);
  }
}

// Serialize the remaining reachable positions before relinquishing a file.
export function closeFile(draft: LocalDraft, history: History): void {
  const current = draft[cursor];
  if (!(current instanceof Document) || !current.owner.handle) return;
  try {
    for (const entry of [{ draft }, ...history.slice().reverse()]) {
      const doc = entry.draft[cursor];
      if (!(doc instanceof Document) || doc.owner !== current.owner) continue;
      Object.defineProperty(entry.draft, cursor, { configurable: true, value: save(doc) });
    }
  } finally {
    current.free();
  }
}

export const planOf = (draft: Draft) => plan(documentOf(draft));
/** A delivered passage may still merit a check. Never retry or withhold a write on that basis. */
export function isTranslated(draft: Draft): boolean {
  const doc = documentOf(draft);
  return !doc.info.pending && !doc.deliveryCheck;
}

/** The editor's own change ranges (ascending, UTF-16 offsets of `base`). */
export function changesFromEditor({ base, ranges, transfer, pasted }: TypedChanges): TextChange[] {
  const at = offsets(base);
  return ranges.map(({ from, to, insert }) => ({ start: at.point(from), oldEnd: at.point(to), inserted: insert, transfer: transfer || undefined, pasted }));
}

/** The change a splice of a writer made, read from the text it produced. */
export function changeOf(splice: { start: number; oldEnd: number; newEnd: number }, after: string): TextChange {
  const at = offsets(after);
  return { start: splice.start, oldEnd: splice.oldEnd, inserted: after.slice(at.unit(splice.start), at.unit(splice.newEnd)) };
}

// CodeMirror changes are simultaneous in the previous text. Send the
// descending ranges as one native operation without materializing each draft.
function splices(side: Side, changes: readonly TextChange[]): Splice[] {
  return Array.from(changes, ({ start, oldEnd, inserted, transfer, pasted, inferred }) =>
    ({ side, start, end: oldEnd, text: inserted, transfer, pasted, inferred })).reverse();
}

export function edited(doc: Document, side: Side, changes: readonly TextChange[]) {
  return edit(doc, splices(side, changes));
}

function exact(before: string, after: string, changes: readonly TextChange[]) {
  const from = offsets(before);
  let a = 0;
  let b = 0;
  for (const { start, oldEnd, inserted } of changes) {
    const x = from.unit(start);
    if (x < a || oldEnd < start || oldEnd > from.length || !after.startsWith(before.slice(a, x), b)) return false;
    b += x - a;
    if (!after.startsWith(inserted, b)) return false;
    b += inserted.length;
    a = from.unit(oldEnd);
  }
  return after.length - b === before.length - a && after.startsWith(before.slice(a), b);
}

export function prepareEdit(before: Draft, after: Draft, known?: () => DraftChanges) {
  const changes = known?.();
  const edits: Splice[] = [];
  const accepted: { source?: RangeEdit[]; target?: RangeEdit[] } = {};
  for (const side of ['source', 'target'] as const) {
    const [a, b] = [before[side], after[side]];
    const supplied = changes?.[side];
    if (a === b && !supplied?.some(change => change.pasted && change.oldEnd > change.start)) continue;
    if (supplied && exact(a, b, supplied)) {
      edits.push(...splices(side, supplied));
      accepted[side] = supplied.map(({ start, oldEnd, inserted }) => ({
        start: scalarOffset(start), oldEnd: scalarOffset(oldEnd), newEnd: scalarOffset(start + scalarLength(inserted)),
      }));
    } else {
      const splice = diffSplice(a, b);
      if (splice) {
        edits.push(...splices(side, [{ ...changeOf(splice, b), inferred: true }]));
        accepted[side] = [splice];
      }
    }
  }
  return { accepted, apply(coalesce = false) {
    setDocument(after, edit(documentOf(before), edits, after, coalesce));
  } };
}

export function followDraft(before: Draft, after: Draft, known?: () => DraftChanges): DraftEditSplices | undefined {
  if (cursor in after) return;
  const transaction = prepareEdit(before, after, known);
  transaction.apply();
  return transaction.accepted;
}

/** Read disjoint replacements from the result using their original offsets. */
export function changesOf(splices: readonly RangeEdit[] | undefined, after: string): TextChange[] | undefined {
  if (!splices) return undefined;
  const at = offsets(after);
  let delta = 0;
  return splices.map(({ start, oldEnd, newEnd }) => {
    const inserted = after.slice(at.unit(start + delta), at.unit(newEnd + delta));
    delta += newEnd - oldEnd;
    return { start, oldEnd, inserted };
  });
}

export function editedByHand(draft: Draft, source?: Range, target?: Range): boolean {
  const span = (r?: Range) => r && [r.start, r.end];
  return documentOf(draft).query({ op: 'edited', source: span(source), target: span(target) });
}

/** Review chips and the pairing list both address the actual source range. */
export function translationPart(item: PairView | TranslationPart): TranslationPart | null {
  if (!('pair' in item)) return item;
  const { index, source, target, status, hard_cut } = item.pair;
  if (status !== 'untranslated' && (status !== 'ready' || hard_cut)) return null;
  return {
    index,
    sourceSpan: { start: source.core_start, end: source.core_end, text: item.sCore },
    targetSpan: status === 'ready' ? { start: target.core_start, end: target.core_end } : null,
  };
}

/** Same document, occurrences, original wording and relative links, even after a shift or a save. */
export function translationKeys(draft: Draft, parts: readonly TranslationPart[]): (string | null)[] {
  return documentOf(draft).session.reviewKeysForRanges(parts.map(({ sourceSpan: s, targetSpan: t }) =>
    [[s.start, s.end], t ? [t.start, t.end] : [0, 0]]));
}

/** A translation that replaced the whole box: the translation of `units`. */
export function noteReplaced(before: Draft, draft: Draft, units: readonly SeedUnit[]): void {
  // A reply with nothing to pair leaves the box to be read from its texts.
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  const paired = units.every(unit => strip(draft.source.slice(source.unit(unit.start), source.unit(unit.end)))
    && strip(draft.target.slice(target.unit(unit.left), target.unit(unit.right))));
  const doc = documentOf(before).change({
    op: 'replace_target', target: draft.target, units: paired ? units : [],
  }, draft, null);
  setDocument(draft, doc);
}

export const pairingKnown = (draft: Draft) => documentOf(draft).info.linked;

export function canTranslatePart(draft: Draft, { sourceSpan: s, targetSpan: t }: TranslationPart) {
  const at = offsets(draft.source);
  if (s.end > at.length || draft.source.slice(at.unit(s.start), at.unit(s.end)) !== s.text) return false;
  const target = translation_of(documentOf(draft), s.start, s.end);
  return t ? target?.[0] === t.start && target[1] === t.end : target?.length === 0;
}

export function sameOwnershipForPairing(before: Draft, after: Draft) {
  return before === after || documentOf(before).revision === documentOf(after).revision;
}

export const noticesToSay = (draft: Draft): readonly Notice[] => documentOf(draft).overview.notices;

/** Serialize the selected step only when requested. */
export function translationStateFor(draft: Draft): TranslationState {
  return encodeState(documentOf(draft), false);
}

/**
 * Hold what an opened manuscript says of who translated what. False when its state does not fit the texts: the draft is
 * then read from them like a file without one.
 */
export function readTranslationState(draft: Draft, value: unknown): boolean {
  const read = decodeState(value, draft.source, draft.target);
  if (!read) return false;
  setDocument(draft, read);
  return true;
}
