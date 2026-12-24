// Which text of each state of the manuscript is translated (lib/ownership.ts). It is kept beside the draft objects, so
// undo and redo bring back what held in that state; it is never stored. Offsets are Unicode scalars. Zero React imports.
import { directionOf } from './direction.js';
import { validAlignments } from './manuscript.js';
import {
  Document, edit, export_alignments, inferable, offsets, plan, realign, replace_pair, SPACE, strip,
  type DoneRow, type Owner, type Plan, type Ref, type SeedUnit, type Unit,
} from './ownership.ts';
import { diffSplice } from './semantic-run.js';
import { scalarOffset, type Draft } from './workbench-model.ts';

type Side = 'source' | 'target';
type Range = { start: number; end: number };

/** One replaced stretch of a text: what `inserted` took the place of, in the text before the edit. */
export type TextChange = { start: number; oldEnd: number; inserted: string };
/** Where an edit wrote, for the callers that know. A side left out is read from the two texts. */
export type DraftChanges = { source?: readonly TextChange[]; target?: readonly TextChange[] };

// Null: not worked out yet; the draft is read from its own texts when something needs it.
const documents = new WeakMap<Draft, Document | null>();
const plans = new WeakMap<Document, Plan>();
/** The units a translation of this page wrote, as opposed to what was read from the texts themselves. */
const written = new WeakSet<Unit>();

export function documentOf(draft: Draft): Document {
  let doc = documents.get(draft);
  if (!doc) {
    doc = Document.reopen(draft.source, draft.target, draft.alignments);
    documents.set(draft, doc);
  }
  return doc;
}

export const setDocument = (draft: Draft, doc: Document): void => void documents.set(draft, doc);

/** A manuscript put in place of another is read from its own texts, unless this page has had that state before. */
export function startDocument(draft: Draft): void {
  if (!documents.has(draft)) documents.set(draft, null);
}

export function planOf(draft: Draft): Plan {
  const doc = documentOf(draft);
  let found = plans.get(doc);
  if (!found) plans.set(doc, found = plan(doc));
  return found;
}

/** The editor's own change ranges (ascending, UTF-16 offsets of `base`). */
export function changesFromEditor(base: string, ranges: readonly { from: number; to: number; insert: string }[]): TextChange[] {
  const at = offsets(base);
  return ranges.map(({ from, to, insert }) => ({ start: at.point(from), oldEnd: at.point(to), inserted: insert }));
}

/** The change a splice of a writer made, read from the text it produced. */
export function changeOf(splice: { start: number; oldEnd: number; newEnd: number }, after: string): TextChange {
  const at = offsets(after);
  return { start: splice.start, oldEnd: splice.oldEnd, inserted: after.slice(at.unit(splice.start), at.unit(splice.newEnd)) };
}

/** The changes when only line breaks and spaces differ, as after joining, splitting or converting lines; else null. */
function spacingChanges(before: string, after: string): TextChange[] | null {
  const past = (text: string, from: number) => {
    let end = from;
    while (end < text.length && SPACE.test(text[end]!)) end += 1;
    return end;
  };
  const at = offsets(before);
  const changes: TextChange[] = [];
  for (let i = 0, j = 0; ; i += 1, j += 1) {
    const [a, b] = [past(before, i), past(after, j)];
    const run = after.slice(j, b);
    if (before.slice(i, a) !== run) changes.push({ start: at.point(i), oldEnd: at.point(a), inserted: run });
    if (a === before.length && b === after.length) return changes;
    if (before[a] !== after[b]) return null;
    [i, j] = [a, b];
  }
}

function readChanges(before: string, after: string): TextChange[] {
  const spacing = spacingChanges(before, after);
  if (spacing) return spacing;
  const splice = diffSplice(before, after);
  return splice ? [changeOf(splice, after)] : [];
}

/**
 * The changes of one side as one edit. They are given ascending in the old text. What only removes goes first, so that
 * text moved in one step, as a line moved up or down is, is gone before it arrives and is recognised where it lands.
 */
function apply(doc: Document, side: Side, changes: readonly TextChange[]): Document {
  const removals = changes.filter(change => !change.inserted);
  const rest = changes.filter(change => change.inserted);
  const shift = (position: number) => removals.reduce(
    (sum, removed) => (removed.oldEnd <= position ? sum + removed.oldEnd - removed.start : sum), 0);
  // From the last one, so that the earlier positions stay.
  return edit(doc, [
    ...[...removals].reverse().map(c => ({ side, start: c.start, end: c.oldEnd, text: '' })),
    ...[...rest].reverse().map(c => ({ side, start: c.start - shift(c.start), end: c.oldEnd - shift(c.oldEnd), text: c.inserted })),
  ]);
}

/** Carry what is translated over one edit of the draft. A draft already known keeps its own. */
export function followDraft(before: Draft, after: Draft, known?: () => DraftChanges): void {
  // Turned to the other direction, the texts are read afresh.
  if (documents.has(after) || directionOf(before) !== directionOf(after)) return;
  let doc = documentOf(before);
  const changes = before.source === after.source && before.target === after.target ? undefined : known?.();
  for (const side of ['source', 'target'] as const) {
    if (before[side] === after[side]) continue;
    const given = changes?.[side];
    let next = given ? apply(doc, side, given) : null;
    if (next?.[side] !== after[side]) next = apply(doc, side, readChanges(before[side], after[side]));
    doc = next;
  }
  documents.set(after, doc);
}

/** The user aligned by hand: only the pairs that differ are made anew. No text changes. */
export function alignDraft(before: Draft, after: Draft): void {
  const doc = documentOf(before);
  if (after.alignments) documents.set(after, realign(doc, after.alignments));
}

/** Where one side of `after` holds the unit that `before` does not have; null when there is none. */
export function writtenAt(before: Document, after: Document, side: Side = 'target'): Range | null {
  const name = side === 'source' ? 'src' : 'tgt';
  const known = new Set([...before[name]].flatMap(part => part.owners));
  let position = 0;
  let start = -1;
  let end = -1;
  for (const part of after[name]) {
    if (part.owners.some(owner => !known.has(owner))) {
      if (start < 0) start = position;
      end = position + part.text.length;
    }
    position += part.text.length;
  }
  if (start < 0) return null;
  const at = offsets(after[side]);
  return { start: at.point(start), end: at.point(end) };
}

/** The splice that only inserts and holds `at`, between a text and what a translation's write made of it. */
export function insertionOf(before: string, after: string, at: Range) {
  let prefix = 0;
  while (prefix < before.length && before[prefix] === after[prefix]) prefix += 1;
  if (prefix && (before.charCodeAt(prefix - 1) & 0xfc00) === 0xd800) prefix -= 1;
  const [was, now] = [offsets(before), offsets(after)];
  // With the same text on both sides of it, several places do; the last one before `at` leaves what precedes untouched.
  const start = scalarOffset(Math.min(was.point(prefix), at.start));
  return { start, oldEnd: start, newEnd: scalarOffset(start + now.length - was.length) };
}

/** Remember the units of `after` that `before` does not have as written by a translation of this page. */
export function noteWritten(before: Document, after: Document): void {
  const known = new Set([...before.src].flatMap(part => part.owners.map(owner => owner.unit)));
  for (const part of after.src) {
    for (const owner of part.owners) if (!known.has(owner.unit)) written.add(owner.unit);
  }
}

/** Whether something in the draft says which part is translated, beyond what its paragraphs suggest. */
export const hasWritten = (draft: Draft): boolean => draft.alignments !== null
  || [...documentOf(draft).src].some(part => part.owners.some(owner => written.has(owner.unit)));

/**
 * A translation the model or the memory (`human`) put into the translation box by the change `change`, standing at `at`
 * afterwards, for the source range `source`.
 */
export function writePair(
  doc: Document, change: TextChange, source: Range, at: Range, refs: readonly Ref[] = [], human = false,
): Document {
  const next = apply(doc, 'target', [change]);
  const points = offsets(next.target);
  const text = next.target.slice(points.unit(at.start), points.unit(at.end));
  const paired = replace_pair(next, source.start, source.end, at.start, at.end, text, refs, human);
  noteWritten(next, paired);
  return paired;
}

/**
 * The other translated parts when one segment of the review view is translated. A segment there can be cut differently from
 * the unit that wrote it, so each row is one of the view's segments, and what is known of it is read from the words in it.
 */
export function segmentRows(draft: Draft, segments: readonly { source: Range; target: Range; text: string }[]): DoneRow[] {
  const doc = documentOf(draft);
  const at = offsets(draft.target);
  const parts = [...doc.tgt];
  return segments.map(({ source, target, text }) => {
    const [from, to] = [at.unit(target.start), at.unit(target.end)];
    const current = draft.target.slice(from, to);
    const owners = new Set<Owner>();
    const beyond = new Set<Owner>();
    let typed = false;
    // The words as the model wrote them: each stretch of one owner gives way to what it was written as.
    let written = '';
    let gap = '';
    let running: Owner | null = null;
    let known = true;
    let position = 0;
    for (const part of parts) {
      const [start, end] = [position, position + part.text.length];
      position = end;
      if (end <= from || start >= to) {
        for (const owner of part.owners) beyond.add(owner);
        continue;
      }
      const piece = part.text.slice(Math.max(0, from - start), to - start);
      if (SPACE.test(part.text[0]!)) {
        gap += piece;
        continue;
      }
      const owner = part.owners[0] ?? null;
      for (const each of part.owners) owners.add(each);
      if (!owner || !part.original || part.mixed) typed = true;
      if (!owner || owner !== running) written += gap + (owner?.baseline ?? piece);
      known &&= owner === null || owner.baseline !== null;
      running = owner;
      gap = '';
    }
    // What an owner that reaches past the segment was written as cannot be cut to it.
    const baseline = known && [...owners].every(owner => !beyond.has(owner)) && strip(written) !== strip(current)
      ? strip(written) : undefined;
    const human = typed || baseline !== undefined || [...owners].some(owner => owner.unit.human);
    const refs = new Map([...owners].filter(owner => strip(owner.unit.source) === strip(text))
      .flatMap(owner => owner.unit.refs).map(ref => [JSON.stringify([ref.kind, ref.source, ref.target]), ref]));
    return {
      start: source.start,
      end: source.end,
      target: strip(current),
      origin: human ? 'human' as const : 'machine' as const,
      ...(baseline === undefined ? {} : { baseline }),
      ...(refs.size ? { refs: [...refs.values()] } : {}),
    };
  });
}

/** A translation that replaced the whole box: the translation of `units`. */
export function noteReplaced(draft: Draft, units: readonly SeedUnit[]): void {
  // A reply with nothing to pair leaves the box to be read from its texts.
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  const paired = units.every(unit => strip(draft.source.slice(source.unit(unit.start), source.unit(unit.end)))
    && strip(draft.target.slice(target.unit(unit.left), target.unit(unit.right))));
  if (!paired) return;
  const doc = Document.seed(draft.source, draft.target, units);
  noteWritten(Document.seed(draft.source), doc);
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

export type SavedDraft = { draft: Draft; unaligned: boolean };

/**
 * The draft as a manuscript file keeps it. A manuscript without alignments is read back by pairing paragraphs, so what
 * is known here is written only where that pairing would differ. `unaligned`: the file cannot hold it.
 */
export function draftForSave(draft: Draft): SavedDraft {
  const plain = { draft, unaligned: false };
  // Only a state this page has followed knows more than its texts say.
  if (draft.alignments !== null || !documents.get(draft) || !draft.target.trim()) return plain;
  const found = planOf(draft);
  // Never paired, or nothing translated: the paragraphs are all there is.
  if (!found.done.some(row => row.target !== undefined) || inferable(found.document)) return plain;
  const rows = export_alignments(found.document) as NonNullable<Draft['alignments']> | null;
  if (!rows || !validAlignments(rows, draft.source, draft.target)) return { draft, unaligned: true };
  return { draft: { ...draft, alignments: rows }, unaligned: false };
}
