// An editor history step retains the exact native snapshot for that draft.
// Neither undo nor a cross-tab restore replays text matching.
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

// Null: not worked out yet; the draft is read from its own texts when something needs it.
const documents = new WeakMap<DraftLike, Document | null>();
export function documentOf(draft: DraftLike): Document {
  let doc = documents.get(draft);
  if (!doc) {
    doc = Document.reopen(draft.source, draft.target, draft.alignments);
    documents.set(draft, doc);
  }
  return doc;
}

/** Whether `draft` already has an ownership Document attached in this realm (false for a structuredClone in a worker). */
export const hasDocument = (draft: DraftLike): boolean => !!documents.get(draft);

export function setDocument(draft: DraftLike, doc: Document): void {
  documents.set(draft, doc);
}

/** A manuscript put in place of another is read from its own texts, unless this page has had that state before. */
export function startDocument(draft: DraftLike): void {
  if (!documents.has(draft)) documents.set(draft, null);
}

export const planOf = (draft: Draft) => plan(documentOf(draft));
/** A delivered passage may still merit a check. Never retry or withhold a write on that basis. */
export function isTranslated(draft: Draft): boolean {
  const { pending, unchanged } = documentOf(draft).info;
  return !pending && !unchanged;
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

export function followDraft(before: Draft, after: Draft, known?: () => DraftChanges): DraftEditSplices | undefined {
  if (documents.has(after)) return;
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
  setDocument(after, edit(documentOf(before), edits, after));
  return accepted;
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
  return documentOf(draft).query({
    op: 'review_keys',
    ranges: parts.map(({ sourceSpan: s, targetSpan: t }) => [[s.start, s.end], t ? [t.start, t.end] : [0, 0]]),
  });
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

/** v1-v7 compatibility projection. Never drives an edit, resume or structured export. */
export function alignmentsForCopy(draft: Draft): Draft['alignments'] {
  return documentOf(draft).query({ op: 'legacy' });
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

const states = new WeakMap<object, TranslationState>();

/** The `translation_state` a manuscript file keeps of the draft (contracts/manuscript-v8). */
export function translationStateFor(draft: Draft): TranslationState {
  const doc = documentOf(draft);
  let state = states.get(doc.revision);
  if (!state) states.set(doc.revision, state = encodeState(doc, false));
  return state;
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
