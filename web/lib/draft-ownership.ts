// An editor history step retains the exact native snapshot for that draft.
// Neither undo nor a cross-tab restore replays text matching.
import type { TypedChanges } from './editor-coords.ts';
import {
  Document, edit, offsets, plan, realign, replace_pair, stand, strip,
  type DoneRow, type Notice, type Plan, type Ref, type Rule, type Splice, type SeedUnit,
} from './ownership.ts';
import { decodeState, encodeState, type TranslationState } from './ownership-state.ts';
import { textParagraphs, type KnownRow } from './segmentation.ts';
import { diffSplice } from './semantic-run.js';
import type { Draft } from './workbench-model.ts';

type DraftLike = Pick<Draft, 'source' | 'target' | 'alignments'>;

type Side = 'source' | 'target';
type Range = { start: number; end: number };
export type TextChange = {
  start: number; oldEnd: number; inserted: string; hand?: boolean;
};
/** Where an edit wrote, for the callers that know. A side left out is read from the two texts. */
export type DraftChanges = { source?: readonly TextChange[]; target?: readonly TextChange[] };

// Null: not worked out yet; the draft is read from its own texts when something needs it.
const documents = new WeakMap<DraftLike, Document | null>();
let revisionSeq = 0;
const revisions = new WeakMap<DraftLike, number>();
const touch = (draft: DraftLike): void => void revisions.set(draft, ++revisionSeq);

/** Monotonic per-draft ownership revision; bumped whenever a draft's ownership document changes. */
export const ownershipRevision = (draft: DraftLike): number => revisions.get(draft) ?? 0;

export function documentOf(draft: DraftLike): Document {
  let doc = documents.get(draft);
  if (!doc) {
    doc = stand(Document.reopen(draft.source, draft.target, draft.alignments), () => null);
    documents.set(draft, doc);
  }
  return doc;
}

/** Whether `draft` already has an ownership Document attached in this realm (false for a structuredClone in a worker). */
export const hasDocument = (draft: DraftLike): boolean => !!documents.get(draft);

export function setDocument(draft: DraftLike, doc: Document): void {
  documents.set(draft, doc);
  touch(draft);
}

/** A manuscript put in place of another is read from its own texts, unless this page has had that state before. */
export function startDocument(draft: DraftLike): void {
  if (!documents.has(draft)) {
    documents.set(draft, null);
    touch(draft);
  }
}

export const planOf = (draft: Draft) => plan(documentOf(draft));
/** Whether a notice is about translation of a person's just paired: planned again, the document no longer says it. */
export const isTaken = ({ kind }: Notice): boolean => kind === 'manual' || kind === 'counted';

/** Whether nothing of the source is left to translate or to ask about. */
export const isTranslated = (draft: Draft): boolean => {
  const { pending, unresolved } = planOf(draft);
  return !pending.length && !unresolved.length;
};

/**
 * The same texts with what the person said of the paragraphs a translation lacks, and what was paired for it. A state of its
 * own: undone, it is asked again.
 */
export function answered(draft: Draft, missing: NonNullable<Rule['missing']>): { draft: Draft; notices: Notice[] } {
  const next = { ...draft };
  const { document, notices } = plan(documentOf(draft), { missing });
  setDocument(next, document);
  return { draft: next, notices: notices.filter(isTaken) };
}

/** The editor's own change ranges (ascending, UTF-16 offsets of `base`). */
export function changesFromEditor({ base, ranges, hand }: TypedChanges): TextChange[] {
  const at = offsets(base);
  return ranges.map(({ from, to, insert }) => ({ start: at.point(from), oldEnd: at.point(to), inserted: insert, hand }));
}

/** The change a splice of a writer made, read from the text it produced. */
export function changeOf(splice: { start: number; oldEnd: number; newEnd: number }, after: string): TextChange {
  const at = offsets(after);
  return { start: splice.start, oldEnd: splice.oldEnd, inserted: after.slice(at.unit(splice.start), at.unit(splice.newEnd)) };
}

// CodeMirror changes are simultaneous in the previous text. Send the
// descending ranges as one native operation without materializing each draft.
function splices(side: Side, changes: readonly TextChange[]): Splice[] {
  return Array.from(changes, ({ start, oldEnd, inserted, hand }) =>
    ({ side, start, end: oldEnd, text: inserted, hand })).reverse();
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

export function followDraft(before: Draft, after: Draft, known?: () => DraftChanges): void {
  if (documents.has(after)) return;
  const changes = known?.();
  const edits: Splice[] = [];
  for (const side of ['source', 'target'] as const) {
    const [a, b] = [before[side], after[side]];
    if (a === b) continue;
    const supplied = changes?.[side];
    if (supplied && exact(a, b, supplied)) edits.push(...splices(side, supplied));
    else {
      const splice = diffSplice(a, b);
      if (splice) edits.push(...splices(side, [changeOf(splice, b)]));
    }
  }
  setDocument(after, edit(documentOf(before), edits, after));
}

export function alignDraft(before: Draft, after: Draft) {
  const fresh = after.alignments?.filter(row => !before.alignments?.includes(row)) ?? [];
  setDocument(after, realign(documentOf(before), fresh));
}

export function unalignDraft(before: Draft, after: Draft) {
  const dropped = before.alignments?.filter(row => !after.alignments?.includes(row)) ?? [];
  setDocument(after, realign(documentOf(before), dropped, 'release'));
}

export function editedByHand(draft: Draft, source?: Range, target?: Range): boolean {
  const span = (r?: Range) => r && [r.start, r.end];
  return documentOf(draft).query({ op: 'edited', source: span(source), target: span(target) });
}

export function writePair(
  doc: Document, change: TextChange, source: Range, at: Range, refs: readonly Ref[] = [], human = false,
) {
  return replace_pair(doc, source.start, source.end, change.start, change.oldEnd, change.inserted, refs, human, [at.start, at.end]);
}

type PairRanges = { source: Range; target: Range };
export function segmentRows(draft: Draft, segments: readonly (PairRanges & { text: string })[]): DoneRow[] {
  return documentOf(draft).query({ op: 'segments', pairs: segments.map(({ source, target }) => ({ source, target })) });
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

/** The user took `text` from memory for the source range `range`; `splice` is where it went into the translation. */
export function noteChosen(
  before: Draft, after: Draft, splice: { start: number; oldEnd: number; newEnd: number }, range: Range, text: string,
): void {
  const value = strip(text);
  const at = offsets(after.target);
  // The splice also holds the line breaks put around the text.
  const found = value ? after.target.indexOf(value, at.unit(splice.start)) : -1;
  if (found < 0) return;
  setDocument(after, writePair(documentOf(before), changeOf(splice, after.target), range,
    { start: at.point(found), end: at.point(found + value.length) }, [], true));
}

/** Whether `held` calls some text translated that is still waiting. */
function overstates(held: NonNullable<Draft['alignments']>, found: Plan, source: string): boolean {
  const at = offsets(source);
  return held.some(row => !!row.target && found.pending.some(slot => {
    const [a, b] = [Math.max(slot.start, row.source.start), Math.min(slot.end, row.source.end)];
    return a < b && !!strip(source.slice(at.unit(a), at.unit(b)));
  }));
}

/**
 * The alignments of a copy without the translation state. It has nothing else to say what is translated, so there none
 * may call untranslated text translated.
 */
export function alignmentsForCopy(draft: Draft): Draft['alignments'] {
  const held = draft.alignments;
  return held !== null && draft.target.trim() && overstates(held, planOf(draft), draft.source) ? null : held;
}

export function isUnsaid(draft: DraftLike): boolean {
  return documents.get(draft)?.inferred ?? (draft.alignments === null && !!draft.target.trim());
}

/**
 * Whether it is known which part translates which: a person paired them, or this page's translations or the file say so
 * and not only the paragraphs. A saved file keeps both and not which page wrote the words, so this decides alike before
 * a save and after reopening.
 */
export const pairingKnown = (draft: Draft) => draft.alignments !== null || documentOf(draft).info.linked;

export type PairDoubts = { apart: ReadonlySet<number>; partial: ReadonlySet<number> };
const doubts = new WeakMap<Draft, { doc: Document; found: PairDoubts }>();

/** Project native unit status onto the paragraphs used by the review list. */
export function pairDoubts(draft: Draft): PairDoubts {
  const doc = documentOf(draft);
  const known = doubts.get(draft);
  if (doc === known?.doc) return known.found;
  const source = textParagraphs(draft.source);
  const target = textParagraphs(draft.target);
  const pairs = draft.alignments?.length
    ? draft.alignments.filter((row): row is typeof row & { target: Range } => !!row.target)
    : target.length && (source.length === 1 || source.length === target.length)
      ? source.map((s, i) => ({
          source: { start: s.coreStart, end: s.coreEnd },
          target: { start: target[i]!.coreStart, end: (source.length === 1 ? target.at(-1)! : target[i]!).coreEnd },
        })) : [];
  const { done, pending, unresolved } = plan(doc);
  const translated = overlapping(source, done);
  const apart = overlapping(source, unresolved.map(([start, end]) => ({ start, end })));
  if (pairs.length) {
    const held = new Set(doc.query<DoneRow[]>({ op: 'segments', pairs }).map(row => row.start));
    const invalid = pairs.filter(p => !held.has(p.source.start)).map(p => p.source);
    for (const i of overlapping(source, invalid)) apart.add(i);
  }
  const gaps = overlapping(source, pending.filter(slot => !slot.replace));
  const partial = new Set([...gaps].filter(i => translated.has(i)));
  const found = { apart, partial };
  doubts.set(draft, { doc, found });
  return found;
}

function overlapping(paragraphs: readonly { coreStart: number; coreEnd: number }[], ranges: readonly Range[]): Set<number> {
  const found = new Set<number>();
  let i = 0;
  for (const { start, end } of ranges) {
    while (i < paragraphs.length && paragraphs[i]!.coreEnd <= start) i += 1;
    for (let k = i; k < paragraphs.length && paragraphs[k]!.coreStart < end; k += 1) found.add(k);
  }
  return found;
}

export function isBrokenPair(draft: Draft, pair: PairRanges) {
  return !documentOf(draft).query<DoneRow[]>({ op: 'segments', pairs: [pair] }).length;
}

export function usesOwnershipForPairing(draft: DraftLike) {
  return documentOf(draft).info.linked;
}
export function sameOwnershipForPairing(before: Draft, after: Draft) {
  return before === after || documentOf(before) === documentOf(after)
    || (!usesOwnershipForPairing(before) && !usesOwnershipForPairing(after));
}

export function ownershipRows(draft: DraftLike, options: { groupParagraphs?: boolean } = {}): KnownRow[] | null {
  if (!usesOwnershipForPairing(draft)) return null;
  const stops = (draft.alignments ?? []).flatMap(a => [a.source.start, a.source.end]);
  return documentOf(draft).query({ op: 'rows', paragraphs: options.groupParagraphs !== false, stops });
}
export const noticesToSay = (draft: Draft): readonly Notice[] => planOf(draft).notices;

const states = new WeakMap<Document, TranslationState>();

/** The `translation_state` a manuscript file keeps of the draft (contracts/manuscript-v8). */
export function translationStateFor(draft: Draft): TranslationState {
  const doc = documentOf(draft);
  let state = states.get(doc);
  if (!state) states.set(doc, state = encodeState(doc, false));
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
