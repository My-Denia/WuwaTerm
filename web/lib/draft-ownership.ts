// Which text of each state of the manuscript is translated (lib/ownership.ts). It is kept beside the draft objects, so
// undo and redo bring back what held in that state; it is never stored. Offsets are Unicode scalars. Zero React imports.
import { directionOf } from './direction.js';
import { validAlignments } from './manuscript.js';
import {
  Document, Parts, edit, export_alignments, inferable, offsets, plan, realign, replace_pair, SPACE, strip,
  type AlignmentRow, type DoneRow, type Owner, type Piece, type Plan, type Ref, type SeedUnit, type Unit,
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

const BREAK = /\r\n|\r|\n/;

/**
 * Where lines of `a` and `b` stayed, as `[in a, in b, how many]` in order: Python's difflib.SequenceMatcher, which the
 * Windows client compares lines with, popular lines of a long text left out of the anchors as it does.
 */
function matchingLines(a: readonly string[], b: readonly string[]): [number, number, number][] {
  const places = new Map<string, number[]>();
  b.forEach((line, j) => {
    const found = places.get(line);
    if (found) found.push(j);
    else places.set(line, [j]);
  });
  if (b.length >= 200) {
    const popular = Math.floor(b.length / 100) + 1;
    for (const [line, found] of places) if (found.length > popular) places.delete(line);
  }
  const blocks: [number, number, number][] = [];
  const queue: [number, number, number, number][] = [[0, a.length, 0, b.length]];
  while (queue.length) {
    const [alo, ahi, blo, bhi] = queue.pop()!;
    let [i, j, size] = [alo, blo, 0];
    let run = new Map<number, number>();
    for (let x = alo; x < ahi; x += 1) {
      const next = new Map<number, number>();
      for (const y of places.get(a[x]!) ?? []) {
        if (y < blo) continue;
        if (y >= bhi) break;
        const length = (run.get(y - 1) ?? 0) + 1;
        next.set(y, length);
        if (length > size) [i, j, size] = [x - length + 1, y - length + 1, length];
      }
      run = next;
    }
    while (i > alo && j > blo && a[i - 1] === b[j - 1]) [i, j, size] = [i - 1, j - 1, size + 1];
    while (i + size < ahi && j + size < bhi && a[i + size] === b[j + size]) size += 1;
    if (!size) continue;
    blocks.push([i, j, size]);
    if (alo < i && blo < j) queue.push([alo, i, blo, j]);
    if (i + size < ahi && j + size < bhi) queue.push([i + size, ahi, j + size, bhi]);
  }
  return blocks.sort((p, q) => p[0] - q[0]);
}

/**
 * `[start, end, text]` turning `before` into `after` a run of changed lines at a time, so that a line that stayed keeps
 * its owners: a shared "。" must not pass a new sentence off as the old one, nor an untouched line count as rewritten.
 * Lines are compared without their breaks, which may be of either kind.
 */
function lineSplices(before: string, after: string): [number, number, string][] {
  // line, break, line, ..., line
  const [a, b] = [before.split(/(\r\n|\r|\n)/), after.split(/(\r\n|\r|\n)/)];
  const starts = (parts: string[]) => parts.reduce((found, part) => (found.push(found.at(-1)! + part.length), found), [0]);
  const [at, bt] = [starts(a), starts(b)];
  const [x, y] = [a.filter((_, i) => i % 2 === 0), b.filter((_, i) => i % 2 === 0)];
  const splices: [number, number, string][] = [];
  /** Line `n` stays as line `m`: only its break may differ, and by as little as it does, so it stays one break. */
  const keep = (n: number, m: number) => {
    if (n >= x.length - 1 || m >= y.length - 1 || a[2 * n + 1] === b[2 * m + 1]) return;
    const [was, now] = [a[2 * n + 1]!, b[2 * m + 1]!];
    const found = diffSplice(was, now)!;
    splices.push([at[2 * n + 1]! + found.start, at[2 * n + 1]! + found.oldEnd, now.slice(found.start, found.newEnd)]);
  };
  let [i, k] = [0, 0];
  for (const [j, m, size] of [...matchingLines(x, y), [x.length, y.length, 0] as const]) {
    if (i < j && k < m) {
      splices.push([at[2 * i]!, at[2 * j - 1]!, after.slice(bt[2 * k]!, bt[2 * m - 1]!)]);
      keep(j - 1, m - 1);
    } else if (i < j) {
      splices.push(j < x.length ? [at[2 * i]!, at[2 * j]!, ''] : [i ? at[2 * i - 1]! : 0, before.length, '']);
    } else if (k < m) {
      splices.push(i < x.length ? [at[2 * i]!, at[2 * i]!, after.slice(bt[2 * k]!, bt[2 * m]!)]
        : [before.length, before.length, after.slice(k ? bt[2 * k - 1]! : 0)]);
    }
    for (let n = 0; n < size; n += 1) keep(j + n, m + n);
    [i, k] = [j + size, m + size];
  }
  return splices;
}

/** The changes of the source with what replaces lines by other lines compared as lines. */
function byLines(before: string, changes: readonly TextChange[]): TextChange[] {
  const at = offsets(before);
  const groups: { first: number; last: number; lines: boolean; held: { from: number; to: number; change: TextChange }[] }[] = [];
  for (const change of changes) {
    const [from, to] = [at.unit(change.start), at.unit(change.oldEnd)];
    const start = from ? Math.max(before.lastIndexOf('\n', from - 1), before.lastIndexOf('\r', from - 1)) + 1 : 0;
    const following = BREAK.exec(before.slice(to));
    const last = following ? to + following.index : before.length;
    const lines = to > from && !!change.inserted && BREAK.test(before.slice(from, to) + change.inserted);
    const held = { from, to, change };
    const group = groups.at(-1);
    // Changes on the same lines are compared together.
    if (group && start <= group.last) {
      group.last = Math.max(group.last, last);
      group.lines ||= lines;
      group.held.push(held);
    } else groups.push({ first: start, last, lines, held: [held] });
  }
  return groups.flatMap(({ first, last, lines, held }) => {
    if (!lines) return held.map(item => item.change);
    let [now, pos] = ['', first];
    for (const { from, to, change } of held) {
      now += before.slice(pos, from) + change.inserted;
      pos = to;
    }
    return lineSplices(before.slice(first, last), now + before.slice(pos, last)).map(([from, to, inserted]) => (
      { start: at.point(first + from), oldEnd: at.point(first + to), inserted }));
  });
}

/** The changes of one side when all that is known is the two texts. */
function readChanges(side: Side, before: string, after: string): TextChange[] {
  const spacing = spacingChanges(before, after);
  if (spacing) return spacing;
  if (side === 'source') {
    const at = offsets(before);
    return lineSplices(before, after).map(([from, to, inserted]) => ({ start: at.point(from), oldEnd: at.point(to), inserted }));
  }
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
    let next = given ? apply(doc, side, side === 'source' ? byLines(before.source, given) : given) : null;
    if (next?.[side] !== after[side]) next = apply(doc, side, readChanges(side, before[side], after[side]));
    doc = next;
  }
  documents.set(after, doc);
}

/** The user aligned by hand: only the pairs that differ are made anew. No text changes. */
export function alignDraft(before: Draft, after: Draft): void {
  const doc = documentOf(before);
  if (after.alignments) documents.set(after, realign(doc, after.alignments));
}

/**
 * The user dropped hand alignments. While rows remain, only what a dropped one paired lets go; with none left, the draft
 * is read by its paragraphs, as the saved file would be. No text changes.
 */
export function unalignDraft(before: Draft, after: Draft): void {
  const doc = documentOf(before);
  const left = after.alignments;
  if (!left?.length) {
    documents.set(after, byParagraphs(doc));
    return;
  }
  const source = offsets(doc.source);
  const target = offsets(doc.target);
  const dropped = (before.alignments ?? []).flatMap(row => (row.target && !left.includes(row) ? [{
    source: { start: source.unit(row.source.start), end: source.unit(row.source.end) },
    target: { start: target.unit(row.target.start), end: target.unit(row.target.end) },
  }] : []));
  documents.set(after, release(doc, dropped.map(row => row.source), dropped.map(row => row.target)));
}

/** `parts` with nothing in `ranges` (UTF-16, ascending) paired to anything. */
function unpaired(parts: Iterable<Piece>, ranges: readonly Range[], original: boolean): Piece[] {
  const out: Piece[] = [];
  let at = 0;
  let next = 0;
  for (const part of parts) {
    const end = at + part.text.length;
    for (let from = at; from < end;) {
      while (next < ranges.length && ranges[next]!.end <= from) next += 1;
      const range = ranges[next];
      const inside = !!range && range.start <= from;
      const to = Math.min(end, range ? (inside ? range.end : range.start) : end);
      const text = part.text.slice(from - at, to - at);
      out.push(inside ? { ...part, text, owners: [], original, mixed: false, offset: 0 }
        : { ...part, text, offset: part.offset + from - at });
      from = to;
    }
    at = end;
  }
  return out;
}

const release = (doc: Document, source: readonly Range[], target: readonly Range[]): Document => (
  doc.with({ src: Parts.of(unpaired(doc.src, source, false)), tgt: Parts.of(unpaired(doc.tgt, target, true)) }));

/** The span (UTF-16) of each unit's text on one side, in the order of the text. */
function unitSpans(parts: Iterable<Piece>): Map<Unit, Range> {
  const found = new Map<Unit, Range>();
  let at = 0;
  for (const part of parts) {
    for (const { unit } of part.owners) {
      const range = found.get(unit);
      if (range) range.end = at + part.text.length;
      else found.set(unit, { start: at, end: at + part.text.length });
    }
    at += part.text.length;
  }
  return found;
}

/** The keys that own the text of `range`; null when some of it has none. */
function keysOf(parts: Iterable<Piece>, range: Range): Set<Owner> | null {
  const found = new Set<Owner>();
  let at = 0;
  for (const part of parts) {
    const end = at + part.text.length;
    if (at < range.end && end > range.start && !SPACE.test(part.text[0]!)) {
      if (!part.owners.length) return null;
      for (const owner of part.owners) found.add(owner);
    }
    at = end;
  }
  return found;
}

/** Whether no key of `keys` owns text outside `range`. */
function within(parts: Iterable<Piece>, keys: ReadonlySet<Owner>, range: Range): boolean {
  let at = 0;
  for (const part of parts) {
    const end = at + part.text.length;
    if ((at < range.start || end > range.end) && part.owners.some(owner => keys.has(owner))) return false;
    at = end;
  }
  return true;
}

/**
 * The document paired paragraph by paragraph. A pair `doc` already holds is left alone, so it keeps where its words came
 * from; the others are aligned as by hand, and nothing outside the pairs stays paired.
 */
function byParagraphs(doc: Document): Document {
  const read = Document.reopen(doc.source, doc.target);
  if (read.uncertain) return read;
  const targets = unitSpans(read.tgt);
  const pairs = [...unitSpans(read.src)].map(([unit, source]) => ({ source, target: targets.get(unit)! }));
  const holds = ({ source, target }: { source: Range; target: Range }) => {
    const keys = keysOf(doc.src, source);
    const said = keysOf(doc.tgt, target);
    return !!keys && !!said && keys.size === said.size && [...keys].every(key => said.has(key))
      && within(doc.src, keys, source) && within(doc.tgt, keys, target);
  };
  const source = offsets(doc.source);
  const target = offsets(doc.target);
  const rows: AlignmentRow[] = pairs.filter(pair => !holds(pair)).map(pair => ({
    source: { start: source.point(pair.source.start), end: source.point(pair.source.end) },
    target: { start: target.point(pair.target.start), end: target.point(pair.target.end) },
  }));
  const paired = rows.length ? realign(doc, rows) : doc;
  const between = (ranges: readonly Range[], length: number) => [{ start: 0, end: 0 }, ...ranges]
    .map((range, index) => ({ start: range.end, end: ranges[index]?.start ?? length }));
  const next = release(paired, between(pairs.map(pair => pair.source), doc.source.length),
    between(pairs.map(pair => pair.target), doc.target.length));
  // A pair made anew over what this page translated is still this page's.
  if ([...doc.src].some(part => part.owners.some(owner => written.has(owner.unit)))) noteWritten(doc, next);
  return next;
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
export const hasWritten = (draft: Draft): boolean => draft.alignments !== null || wroteHere(draft);

/** Whether a person wrote or chose part of the translation. */
export const editedByHand = (draft: Draft): boolean => planOf(draft).done.some(row => row.origin === 'human')
  || [...documentOf(draft).tgt].some(part => !part.original && !!strip(part.text));

/** Whether this page's translations wrote part of the box. */
const wroteHere = (draft: Draft): boolean => [...documentOf(draft).src].some(part => part.owners.some(owner => written.has(owner.unit)));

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

type Rows = NonNullable<Draft['alignments']>;

/** Whether `held` calls some text translated that is still waiting. */
function overstates(held: Rows, found: Plan, source: string): boolean {
  const at = offsets(source);
  return held.some(row => !!row.target && found.pending.some(slot => {
    const [a, b] = [Math.max(slot.start, row.source.start), Math.min(slot.end, row.source.end)];
    return a < b && !!strip(source.slice(at.unit(a), at.unit(b)));
  }));
}

/** Whether some text of `text` within `range` is in none of the `spans`, which are in order. */
function uncovered(text: string, spans: readonly Range[], range: Range): boolean {
  const at = offsets(text);
  const open = (from: number, to: number) => !!strip(text.slice(at.unit(from), at.unit(Math.max(from, to))));
  let from = range.start;
  for (const span of spans) {
    if (span.end <= from || span.start >= range.end) continue;
    if (open(from, span.start)) return true;
    from = span.end;
  }
  return open(from, range.end);
}

/** Whether `held` misses, or calls waiting, something that `rows` show as translated: reopening would ask for it again. */
function leavesOut(held: Rows, rows: Rows, source: string, target: string): boolean {
  const paired = held.filter(item => item.target);
  const sources = paired.map(item => item.source);
  const targets = paired.map(item => item.target!);
  return rows.some(row => !!row.target && (uncovered(source, sources, row.source) || uncovered(target, targets, row.target)));
}

/** Whether `held` pairs all of the translation: reopening then has nothing left to pair in order with what waits. */
function claimsAll(held: Rows, target: string): boolean {
  const spans = held.flatMap(row => (row.target ? [row.target] : [])).sort((a, b) => a.start - b.start);
  return !!spans.length && !uncovered(target, spans, { start: 0, end: offsets(target).length });
}

/**
 * The draft as a manuscript file keeps it. A manuscript without alignments is read back by pairing paragraphs, so what
 * is known here is written only where that pairing would differ, and alignments it already has stay while they still
 * hold. `unaligned`: the file cannot hold it.
 */
export function draftForSave(draft: Draft): SavedDraft {
  const plain = { draft, unaligned: false };
  // Only a state this page has followed knows more than its texts and alignments say.
  if (!documents.get(draft) || !draft.target.trim()) return plain;
  const found = planOf(draft);
  const held = draft.alignments;
  // A translation only typed here, with nothing from a model, the memory or a file to keep apart, is paired as ever.
  const paired = found.done.filter(row => row.target !== undefined);
  if (held === null && !(paired.length && (hasWritten(draft) || paired.some(row => row.origin === 'machine')))) return plain;
  // Never paired and the paragraphs say which part is which. Not enough where this page translated part and the rest
  // waits: after reopening it offers to go on only from what the file says.
  const inferred = held === null && inferable(found.document);
  if (inferred && !hasWritten(draft)) return plain;
  const overstated = held !== null && overstates(held, found, draft.source);
  // Where this page translated nothing, the alignments a file came with stay as the edits left them, unless they now
  // call translated something that is not, or something waits beside translation they do not pair: reading the file
  // back would pair that with what waits.
  if (held !== null && !overstated && !wroteHere(draft) && (!found.pending.length || claimsAll(held, draft.target))) {
    return plain;
  }
  const rows = export_alignments(found.document) as Rows | null;
  if (!rows || !validAlignments(rows, draft.source, draft.target)) {
    // Saved plain without a word only where the page itself had nothing to say about the pairing.
    if (inferred && !found.pending.length && !found.notices.length) return plain;
    return { draft: overstated ? { ...draft, alignments: null } : draft, unaligned: true };
  }
  if (held !== null && !overstated && !leavesOut(held, rows, draft.source, draft.target)) return plain;
  return { draft: { ...draft, alignments: rows }, unaligned: false };
}
