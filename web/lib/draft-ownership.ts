// Which text of each state of the manuscript is translated (lib/ownership.ts). It is kept beside the draft objects, so
// undo and redo bring back what held in that state; it is never stored. Offsets are Unicode scalars. Zero React imports.
import type { TypedChanges } from './editor-coords.ts';
import {
  Document, Parts, _line_at, _ranges, _whole, edit, keeping, offsets, plan, realign, replace_pair, ownerLists, SPACE, spliced, stand, strip,
  target_lines, untranslatedSpans, type DoneRow, type Notice, type NoticeKind, type Owner, type Piece, type Plan, type Ref, type Rewrite,
  type Rule, type SeedUnit, type Unit,
} from './ownership.ts';
import { decodeState, encodeState, INFERRED, type TranslationState } from './ownership-state.ts';
import { textParagraphs, WHITESPACE, type KnownRow } from './segmentation.ts';
import { diffSplice } from './semantic-run.js';
import { scalarOffset, type Alignment, type Draft } from './workbench-model.ts';

type DraftLike = Pick<Draft, 'source' | 'target' | 'alignments'>;

type Side = 'source' | 'target';
type Range = { start: number; end: number };

/**
 * One replaced stretch of a text: what `inserted` took the place of, in the text before the edit. `compared`: read from the
 * lines of the translation a replacement wrote over. `hand`, `whole`: as in `Splice`.
 */
export type TextChange = {
  start: number; oldEnd: number; inserted: string; rewrite?: Rewrite; compared?: boolean; hand?: boolean; whole?: boolean;
};
/** Where an edit wrote, for the callers that know. A side left out is read from the two texts. */
export type DraftChanges = { source?: readonly TextChange[]; target?: readonly TextChange[] };

// Null: not worked out yet; the draft is read from its own texts when something needs it.
const documents = new WeakMap<DraftLike, Document | null>();
const plans = new WeakMap<Document, Plan>();
/** The units a translation of this page wrote, as opposed to what was read from the texts themselves. */
const written = new WeakSet<Unit>();
/** Whether a state's pairing was inferred from its paragraphs and no press has said so yet (Windows `edits.inferred`). */
const unsaid = new WeakMap<DraftLike, boolean>();
let revisionSeq = 0;
const revisions = new WeakMap<DraftLike, number>();
const touch = (draft: DraftLike): void => void revisions.set(draft, ++revisionSeq);

/** Monotonic per-draft ownership revision; bumped whenever a draft's ownership document or unsaid flag changes. */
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

export function planOf(draft: Draft): Plan {
  const doc = documentOf(draft);
  let found = plans.get(doc);
  if (!found) plans.set(doc, found = plan(doc));
  return found;
}

/** Whether a notice is about translation of a person's just paired: planned again, the document no longer says it. */
export const isTaken = ({ kind }: Notice): boolean => kind === 'manual' || kind === 'counted';

/** Whether nothing of the source is left to translate or to ask about. */
export const isTranslated = (draft: Draft): boolean => {
  const { pending, short } = planOf(draft);
  return !pending.length && !short.length;
};

/**
 * The same texts with what the person said of the paragraphs a translation lacks, and what was paired for it. A state of its
 * own: undone, it is asked again.
 */
export function answered(draft: Draft, missing: NonNullable<Rule['missing']>): { draft: Draft; notices: Notice[] } {
  const next = { ...draft };
  const { document, notices } = plan(documentOf(draft), { missing });
  setDocument(next, document);
  unsaid.set(next, isUnsaid(draft));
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
 * Windows client compares lines with. A `junk` line never starts a match but may extend one, and so does a line said
 * often in a text of 200 lines or more.
 */
function matchingLines(
  a: readonly string[], b: readonly string[], junk?: (line: string) => boolean,
): [number, number, number][] {
  const places = new Map<string, number[]>();
  b.forEach((line, j) => {
    const found = places.get(line);
    if (found) found.push(j);
    else places.set(line, [j]);
  });
  if (junk) for (const line of places.keys()) if (junk(line)) places.delete(line);
  if (b.length >= 200) {
    const popular = Math.floor(b.length / 100) + 1;
    for (const [line, found] of places) if (found.length > popular) places.delete(line);
  }
  const found = a.map(line => places.get(line) ?? []);
  // How long the run of matching lines ending at each line of `b` is, for the line of `a` before and for this one, with
  // a mark saying which search and line wrote it: a long text is searched once per block, and must not allocate for each.
  const lengths = [new Int32Array(b.length), new Int32Array(b.length)] as const;
  const marks = [new Float64Array(b.length), new Float64Array(b.length)] as const;
  let searches = 0;
  const blocks: [number, number, number][] = [];
  // The last number is the longest run the block can hold: a part of a block has none longer than the block's own.
  const queue: [number, number, number, number, number][] = [[0, a.length, 0, b.length, a.length]];
  while (queue.length) {
    const [alo, ahi, blo, bhi, longest] = queue.pop()!;
    let [i, j, size] = [alo, blo, 0];
    searches += 1;
    for (let x = alo; x < ahi && size < longest; x += 1) {
      const mark = searches * (a.length + 1) + x;
      const [now, above] = [x & 1, 1 - (x & 1)] as [0 | 1, 0 | 1];
      for (const y of found[x]!) {
        if (y < blo) continue;
        if (y >= bhi) break;
        const length = y && marks[above][y - 1] === mark - 1 ? lengths[above][y - 1]! + 1 : 1;
        marks[now][y] = mark;
        lengths[now][y] = length;
        if (length > size) [i, j, size] = [x - length + 1, y - length + 1, length];
      }
    }
    const run = size;
    // Other lines first, then junk on each side of what they gave.
    for (const wanted of junk ? [false, true] : [false]) {
      const fits = (x: number, y: number) => a[x] === b[y] && (!junk || junk(b[y]!) === wanted);
      while (i > alo && j > blo && fits(i - 1, j - 1)) [i, j, size] = [i - 1, j - 1, size + 1];
      while (i + size < ahi && j + size < bhi && fits(i + size, j + size)) size += 1;
    }
    if (!size) continue;
    blocks.push([i, j, size]);
    if (alo < i && blo < j) queue.push([alo, i, blo, j, run]);
    if (i + size < ahi && j + size < bhi) queue.push([i + size, ahi, j + size, bhi, run]);
  }
  return blocks.sort((p, q) => p[0] - q[0]);
}

/**
 * `matchingLines`, with each run it found replaced compared once more on its own, as the Windows client does: a short
 * sentence said often all through a long text ("Yes.") would otherwise count as rewritten along with its neighbours.
 * Do not anchor on such lines in a long run outright: one removed or added pairs every row after it with a neighbour's
 * translation.
 */
function stayedLines(
  a: readonly string[], b: readonly string[], junk?: (line: string) => boolean,
): [number, number, number][] {
  const stayed: [number, number, number][] = [];
  let [i, k] = [0, 0];
  for (const [j, m, size] of [...matchingLines(a, b, junk), [a.length, b.length, 0] as const]) {
    if (i < j && k < m) {
      for (const [x, y, n] of matchingLines(a.slice(i, j), b.slice(k, m), junk)) stayed.push([i + x, k + y, n]);
    }
    if (size) stayed.push([j, m, size]);
    [i, k] = [j + size, m + size];
  }
  return stayed;
}

/**
 * `[start, end, text]` turning `before` into `after` a run of changed lines at a time, so that a line that stayed keeps
 * its owners: a shared "。" must not pass a new sentence off as the old one, nor an untouched line count as rewritten.
 * Lines are compared without their breaks, which may be of either kind.
 *
 * `translation`: the lines are translations, each to stay with its own paragraph. A blank line matches nothing, or a
 * paragraph would be handed to whatever now stands in its place; and a run rewritten line for line is taken one line at
 * a time, or none of them could be translated again on its own.
 */
function lineSplices(before: string, after: string, translation = false): [number, number, string, Rewrite?][] {
  // line, break, line, ..., line
  const [a, b] = [before.split(/(\r\n|\r|\n)/), after.split(/(\r\n|\r|\n)/)];
  const starts = (parts: string[]) => parts.reduce((found, part) => (found.push(found.at(-1)! + part.length), found), [0]);
  const [at, bt] = [starts(a), starts(b)];
  const [x, y] = [a.filter((_, i) => i % 2 === 0), b.filter((_, i) => i % 2 === 0)];
  const splices: [number, number, string, Rewrite?][] = [];
  const blank = (line: string) => !strip(line);
  /** Line `n` stays as line `m`: only its break may differ, and by as little as it does, so it stays one break. */
  const keep = (n: number, m: number) => {
    if (n >= x.length - 1 || m >= y.length - 1 || a[2 * n + 1] === b[2 * m + 1]) return;
    const [was, now] = [a[2 * n + 1]!, b[2 * m + 1]!];
    const found = diffSplice(was, now)!;
    splices.push([at[2 * n + 1]! + found.start, at[2 * n + 1]! + found.oldEnd, now.slice(found.start, found.newEnd)]);
  };
  let [i, k] = [0, 0];
  const stayed = stayedLines(x, y, translation ? blank : undefined);
  for (const [j, m, size] of [...stayed, [x.length, y.length, 0] as const]) {
    if (translation && i < j && j - i === m - k && x.slice(i, j).every((line, n) => blank(line) === blank(y[k + n]!))) {
      for (let n = i, o = k; n < j; n += 1, o += 1) {
        if (x[n] !== y[o]) splices.push([at[2 * n]!, at[2 * n + 1]!, y[o]!, 'line']);
        keep(n, o);
      }
    } else if (i < j && k < m) {
      splices.push([at[2 * i]!, at[2 * j - 1]!, after.slice(bt[2 * k]!, bt[2 * m - 1]!), translation ? 'run' : undefined]);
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

/**
 * The changes of one side with what replaces lines by other lines compared as lines. A break typed into a line of the
 * translation replaces no line of it, so there only what is replaced counts; on the source also what arrives.
 */
function byLines(side: Side, before: string, changes: readonly TextChange[]): TextChange[] {
  const at = offsets(before);
  const groups: { first: number; last: number; lines: boolean; held: { from: number; to: number; change: TextChange }[] }[] = [];
  for (const change of changes) {
    const [from, to] = [at.unit(change.start), at.unit(change.oldEnd)];
    const [start, last] = _line_at(before, from, to);
    const spanned = before.slice(from, to) + (side === 'source' ? change.inserted : '');
    const lines = to > from && !!change.inserted && BREAK.test(spanned);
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
    const whole = _whole(before, held[0]!.from, held[0]!.to);
    let [now, pos] = ['', first];
    for (const { from, to, change } of held) {
      now += before.slice(pos, from) + change.inserted;
      pos = to;
    }
    return lineSplices(before.slice(first, last), now + before.slice(pos, last), side === 'target')
      .map(([from, to, inserted, rewrite]) => ({
        start: at.point(first + from), oldEnd: at.point(first + to), inserted, rewrite, compared: side === 'target', whole,
      }));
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
  return splice ? byLines(side, before, [changeOf(splice, after)]) : [];
}

/**
 * The changes of one side as one edit. They are given ascending in the old text. What only removes goes first, so that
 * text moved in one step, as a line moved up or down is, is gone before it arrives and is recognised where it lands.
 * Lines of the translation written over go in as the Windows client puts them in: from the last one, as they come.
 */
function apply(doc: Document, side: Side, changes: readonly TextChange[], write: typeof spliced = edit): Document {
  const asTheyCome = changes.some(change => change.compared);
  const removals = asTheyCome ? [] : changes.filter(change => !change.inserted);
  const rest = asTheyCome ? changes : changes.filter(change => change.inserted);
  const shift = (position: number) => removals.reduce(
    (sum, removed) => (removed.oldEnd <= position ? sum + removed.oldEnd - removed.start : sum), 0);
  // From the last one, so that the earlier positions stay.
  return write(doc, [
    ...[...removals].reverse().map(c => ({ side, start: c.start, end: c.oldEnd, text: '', rewrite: c.rewrite, whole: c.whole })),
    ...[...rest].reverse().map(c => ({
      side, start: c.start - shift(c.start), end: c.oldEnd - shift(c.oldEnd), text: c.inserted, rewrite: c.rewrite, hand: c.hand, whole: c.whole,
    })),
  ]);
}

/** The document after the changes an editor reports for one side of it. */
export function edited(doc: Document, side: Side, changes: readonly TextChange[]): Document {
  return apply(doc, side, byLines(side, doc[side], changes));
}

/** Carry what is translated over one edit of the draft. A draft already known keeps its own. */
export function followDraft(before: Draft, after: Draft, known?: () => DraftChanges): void {
  // What the person has been told stays true through an edit.
  if (!unsaid.has(after)) {
    unsaid.set(after, isUnsaid(before));
    touch(after);
  }
  if (documents.has(after)) return;
  let doc = documentOf(before);
  const changes = before.source === after.source && before.target === after.target ? undefined : known?.();
  for (const side of ['source', 'target'] as const) {
    if (before[side] === after[side]) continue;
    const given = changes?.[side];
    let next = given ? edited(doc, side, given) : null;
    if (next?.[side] !== after[side]) next = apply(doc, side, readChanges(side, before[side], after[side]));
    doc = next;
  }
  documents.set(after, doc);
  touch(after);
}

/** The user aligned by hand: only the pairs that differ are made anew. No text changes. */
export function alignDraft(before: Draft, after: Draft): void {
  const doc = documentOf(before);
  if (!after.alignments) return;
  // Pairing one paragraph does not make another pair anew that text was moved into since.
  const old = pairsOf(before.alignments);
  const broken = brokenPairs(doc, old, true);
  const fresh = pairsOf(after.alignments).filter(row => !old.includes(row));
  const rows = after.alignments.filter(row => !old.some((held, i) => held === row && broken.has(i)));
  let next = realign(doc, rows);
  // With a line of another pair among its own, it looked like a pair that is held already.
  if (brokenPairs(next, fresh, true).size) next = realign(releaseRows(next, fresh), rows);
  documents.set(after, next);
  touch(after);
}

/**
 * The user dropped hand alignments. While rows remain, only what a dropped one paired lets go; with none left, the draft
 * is read by its paragraphs, as the saved file would be. No text changes.
 */
export function unalignDraft(before: Draft, after: Draft): void {
  const doc = documentOf(before);
  const left = after.alignments;
  unsaid.set(after, left === null ? !!after.target.trim() : isUnsaid(before));
  const free = releaseRows(doc, pairsOf(before.alignments).filter(row => !left?.includes(row)));
  documents.set(after, left?.length ? free : byParagraphs(doc, free));
  touch(after);
}

type AlignedRow = Alignment & { target: Range };
const pairsOf = (alignments: Draft['alignments']) => (alignments ?? []).filter((row): row is AlignedRow => row.target !== null);

/** The document with nothing in `rows` paired to anything. */
function releaseRows(doc: Document, rows: readonly PairRanges[]): Document {
  const [source, target] = [offsets(doc.source), offsets(doc.target)];
  return release(doc, rows.map(row => ({ start: source.unit(row.source.start), end: source.unit(row.source.end) })),
    rows.map(row => ({ start: target.unit(row.target.start), end: target.unit(row.target.end) })));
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
  // Each owner list once, where it starts and ends: many pieces may hold one long list.
  const lists = new Map<readonly Owner[], Range>();
  let at = 0;
  for (const part of parts) {
    const range = lists.get(part.owners);
    if (range) range.end = at + part.text.length;
    else if (part.owners.length) lists.set(part.owners, { start: at, end: at + part.text.length });
    at += part.text.length;
  }
  const found = new Map<Unit, Range>();
  for (const [owners, { start, end }] of lists) {
    for (const { unit } of owners) {
      const range = found.get(unit);
      if (range) range.end = Math.max(range.end, end);
      else found.set(unit, { start, end });
    }
  }
  return found;
}

/** The source characters that have no translation. */
function waiting(doc: Document): Set<number> {
  const out = new Set<number>();
  for (const [a, b] of untranslatedSpans(doc)) {
    for (let at = a; at < b; at += 1) if (!SPACE.test(doc.source[at]!)) out.add(at);
  }
  return out;
}

/**
 * The document once hand alignments give way to paragraph pairing, as the Windows client does it: those pairs, each
 * keeping where its words came from. The held one unless the paragraphs match one to one: pairing a prefix of them could
 * leave translated text to be translated again, and so could pairing by number what `free`, the document without the
 * alignments, knows to stand elsewhere.
 */
function byParagraphs(doc: Document, free: Document): Document {
  const read = Document.reopen(doc.source, doc.target);
  if (read.uncertain) return doc;
  const targets = unitSpans(read.tgt);
  const pairs = [...unitSpans(read.src)].map(([unit, source]) => ({ source, target: targets.get(unit) }));
  if (pairs.some(pair => !pair.target) || strip(doc.source.slice(pairs.at(-1)?.source.end ?? 0))) return doc;
  const source = offsets(doc.source);
  const target = offsets(doc.target);
  const rows = pairs.map(pair => ({
    source: { start: source.point(pair.source.start), end: source.point(pair.source.end) },
    target: { start: target.point(pair.target!.start), end: target.point(pair.target!.end) },
  }));
  if (brokenPairs(free, rows, false).size) return doc;
  const next = realign(doc, rows);
  // Pairing paragraphs must not call a line translated that was waiting.
  const still = waiting(next);
  if (!doc.uncertain && [...waiting(doc)].some(at => !still.has(at))) return doc;
  // A pair made anew over what this page translated is still this page's.
  if (holdsWritten(doc)) noteWritten(doc, next);
  return next;
}

/** Where one side of `after` holds the unit that `before` does not have; null when there is none. */
export function writtenAt(before: Document, after: Document, side: Side = 'target'): Range | null {
  const name = side === 'source' ? 'src' : 'tgt';
  const known = new Set(ownerLists(before[name]).flat());
  const fresh = new Set(ownerLists(after[name]).filter(owners => owners.some(owner => !known.has(owner))));
  let position = 0;
  let start = -1;
  let end = -1;
  for (const part of after[name]) {
    if (fresh.has(part.owners)) {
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
  const known = new Set(ownerLists(before.src).flat().map(owner => owner.unit));
  for (const owners of ownerLists(after.src)) {
    for (const owner of owners) if (!known.has(owner.unit)) written.add(owner.unit);
  }
}

/** Whether something in the draft says which part is translated, beyond what its paragraphs suggest. */
export const hasWritten = (draft: Draft): boolean => draft.alignments !== null || wroteHere(draft);

/**
 * Whether part of the translation, or of its range `target` for the range `source`, is a person's: written or chosen, or
 * standing there with nothing to say where it is from.
 */
export function editedByHand(draft: Draft, source?: Range, target?: Range): boolean {
  const over = (start: number, end: number, range?: Range) => !range || (start < range.end && range.start < end);
  // A translation is a person's as a whole once a word of it is, also in a range that still reads as a machine wrote it.
  const doc = documentOf(draft);
  if (target && target_lines(doc).every(line => line.by === 'machine' || !over(line.start, line.end, target))) return false;
  if (planOf(draft).done.some(row => row.origin === 'human' && over(row.start, row.end, source))) return true;
  const { point } = offsets(draft.target);
  let at = 0;
  return [...doc.tgt].some(({ text, original, owners }) => (
    over(point(at), point(at += text.length), target) && (!original || !owners.length) && !!strip(text)));
}

// Block by block, up to the first: asked on every keystroke.
const holdsWritten = (doc: Document): boolean => doc.src.runs.some(run => {
  for (const owner of run.keys) if (written.has(owner.unit)) return true;
  return false;
});

/** Whether this page's translations wrote part of the box. A draft without a recorded Document cannot hold written units. */
const wroteHere = (draft: DraftLike): boolean => {
  const doc = documents.get(draft);
  return !!doc && holdsWritten(doc);
};

/**
 * A translation the model or the memory (`human`) put into the translation box by the change `change`, standing at `at`
 * afterwards, for the source range `source`.
 */
export function writePair(
  doc: Document, change: TextChange, source: Range, at: Range, refs: readonly Ref[] = [], human = false,
): Document {
  const next = apply(doc, 'target', [change], spliced);
  const points = offsets(next.target);
  const text = next.target.slice(points.unit(at.start), points.unit(at.end));
  const paired = keeping(doc, replace_pair(next, source.start, source.end, at.start, at.end, text, refs, human));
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
    // Lists already counted, outside the segment and in it.
    const [outside, inside] = [new Set<readonly Owner[]>(), new Set<readonly Owner[]>()];
    for (const part of parts) {
      const [start, end] = [position, position + part.text.length];
      position = end;
      if (end <= from || start >= to) {
        if (!outside.has(part.owners)) for (const owner of part.owners) beyond.add(owner);
        outside.add(part.owners);
        continue;
      }
      const piece = part.text.slice(Math.max(0, from - start), to - start);
      if (SPACE.test(part.text[0]!)) {
        gap += piece;
        continue;
      }
      const owner = part.owners[0] ?? null;
      if (!inside.has(part.owners)) for (const each of part.owners) owners.add(each);
      inside.add(part.owners);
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
  markSaid(draft);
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

/** The units a translation, the memory or the texts themselves paired, not ones a person only typed. */
function notTyped(doc: Document): Set<Unit> {
  const out = new Set<Unit>();
  for (const owners of ownerLists(doc.src)) for (const { unit } of owners) if (!unit.human || unit.baseline !== null) out.add(unit);
  for (const owners of ownerLists([...doc.tgt].filter(part => part.original))) for (const { unit } of owners) out.add(unit);
  return out;
}

export function isUnsaid(draft: DraftLike): boolean {
  return unsaid.get(draft) ?? (draft.alignments === null && !!draft.target.trim() && !wroteHere(draft));
}

/**
 * Whether it is known which part translates which: a person paired them, or this page's translations or the file say so
 * and not only the paragraphs. A saved file keeps both and not which page wrote the words, so this decides alike before
 * a save and after reopening.
 */
export const pairingKnown = (draft: Draft): boolean => draft.alignments !== null || (hasWritten(draft) && !isUnsaid(draft));

const SEG_WS = new Set<number>(WHITESPACE);

/** Whether `text.slice(a, b)` contains only segmentation whitespace and fewer than two newlines (no blank-line break, no ink). */
function sameParagraphGap(text: string, a: number, b: number): boolean {
  let newlines = 0;
  for (let i = a; i < b; i += 1) {
    const code = text.charCodeAt(i);
    if (!SEG_WS.has(code)) return false;
    if (code === 0x0a && ++newlines >= 2) return false;
  }
  return true;
}

/** What the record says against taking a paragraph of the source and the translation it is paired with for a pair. */
export type PairDoubts = {
  /** Paragraphs whose paired text is not their translation, or not only or not all of it. */
  apart: ReadonlySet<number>;
  /** Paragraphs with lines that have a translation and lines still waiting for one. */
  partial: ReadonlySet<number>;
};
type PairRanges = { source: Range; target: Range };
/** Where an owner's text stands, by the index of the range (-1: in none): words of the pair it was made with, and words typed among them since. */
type Homes = Map<Owner, { kept: Set<number>; typed: Set<number> }>;
const doubts = new WeakMap<Document, { alignments: Draft['alignments']; found: PairDoubts }>();

function homes(doc: Document, side: Side, ranges: readonly Range[]): Homes {
  const text = doc[side];
  const { point } = offsets(text);
  const found: Homes = new Map();
  let i = 0;
  const places = (from: number, to: number): number[] => {
    const [start, end] = [point(from), point(to)];
    const at = [];
    for (let k = i; k < ranges.length && ranges[k]!.start < end; k += 1) if (start < ranges[k]!.end) at.push(k);
    // A line that a range ends within stands on both sides of its end.
    if (at.length !== 1 || start < ranges[at[0]!]!.start || ranges[at[0]!]!.end < end) at.push(-1);
    return at;
  };
  for (const [from, to, { owners, mixed }] of _ranges(side === 'source' ? doc.src : doc.tgt)) {
    const words = strip(text.slice(from, to));
    // Text written over several lines at once may be of any of them.
    if (mixed || !words) continue;
    const start = text.indexOf(words, from);
    while (i < ranges.length && ranges[i]!.end <= point(start)) i += 1;
    const line = places(start, start + words.length);
    for (const owner of owners) {
      let home = found.get(owner);
      if (!home) found.set(owner, home = { kept: new Set(), typed: new Set() });
      // Joined with other text, its own words still tell where they are.
      const own = strip(owner[side]);
      const at = own && !own.includes(words) ? words.indexOf(own) : -1;
      const joined = at >= 0 && words.indexOf(own, at + 1) < 0;
      for (const place of joined ? places(start + at, start + at + own.length) : line) home[joined || own.includes(words) ? 'kept' : 'typed'].add(place);
    }
  }
  return found;
}

/**
 * Which of `pairs` (ascending on both sides) hold a translation of source text outside them, or miss a translation of
 * their own that stands outside. `whole`: also those with a translation of source text that is gone, or a paragraph that
 * translates nothing of the pair.
 */
function brokenPairs(doc: Document, pairs: readonly PairRanges[], whole: boolean): Set<number> {
  const broken = new Set<number>();
  const from = homes(doc, 'source', pairs.map(pair => pair.source));
  for (const [owner, there] of homes(doc, 'target', pairs.map(pair => pair.target))) {
    const here = from.get(owner);
    if (!here && !(whole && there.kept.size)) continue;
    const [own, its] = [here, there].map(home => (home?.kept.size ? home.kept : home?.typed ?? new Set<number>()));
    const common = [...own!].filter(i => its!.has(i)).length;
    // Words of the pair on both sides stand in the same ranges; where one side is written anew, one range in common will do.
    if (here?.kept.size && there.kept.size ? common === own!.size && common === its!.size : common) continue;
    for (const i of [...own!, ...there.kept, ...there.typed]) if (i >= 0) broken.add(i);
  }
  if (!whole) return broken;
  const paragraphs = textParagraphs(doc.target).map(p => ({ start: p.coreStart, end: p.coreEnd }));
  let translating: ReadonlySet<number> | undefined;
  let i = 0;
  for (const [index, { target }] of pairs.entries()) {
    while (i < paragraphs.length && paragraphs[i]!.end <= target.start) i += 1;
    let k = i;
    while (k < paragraphs.length && paragraphs[k]!.start < target.end) k += 1;
    // Numbered pairs hold one paragraph each: the text is read again only for a pair with several.
    if (k - i < 2) continue;
    translating ??= new Set([...homes(doc, 'target', paragraphs)].flatMap(([owner, { kept, typed }]) => (from.has(owner) ? [...kept, ...typed] : [])));
    let own = 0;
    for (let at = i; at < k; at += 1) if (translating.has(at)) own += 1;
    if (own && own < k - i) broken.add(index);
  }
  return broken;
}

/**
 * Two texts with as many paragraphs may still not answer each other one by one: a paragraph was moved, or two were joined
 * and another cut. A person's alignment makes a pair whatever the record said; text moved into it or out of it since does not.
 */
export function pairDoubts(draft: Draft): PairDoubts {
  const doc = documentOf(draft);
  const alignments = draft.alignments?.length ? draft.alignments : null;
  const known = doubts.get(doc);
  if (known && known.alignments === alignments) return known.found;
  const [source, target] = [textParagraphs(draft.source), textParagraphs(draft.target)];
  let apart = new Set<number>();
  if (doc.uncertain) {
    // Which text answers which is not known; there is nothing to hold against the numbers.
  } else if (alignments) {
    const pairs = pairsOf(alignments);
    apart = overlapping(source, [...brokenPairs(doc, pairs, true)].sort((a, b) => a - b).map(i => pairs[i]!.source));
  } else if (target.length && (source.length === 1 || source.length === target.length)) {
    // One paragraph is paired with the whole translation.
    const last = target.at(-1)!;
    apart = brokenPairs(doc, source.map((range, i) => ({
      source: range, target: source.length === 1 ? { start: 0, end: last.end } : target[i]!,
    })), true);
  }
  const { done, pending } = planOf(draft);
  const translated = overlapping(source, done);
  const partial = new Set([...overlapping(source, pending.filter(slot => !slot.replace))].filter(i => translated.has(i)));
  const found = { apart, partial };
  doubts.set(doc, { alignments, found });
  return found;
}

/** The paragraphs that `ranges` (ascending) reach into. */
function overlapping(paragraphs: readonly { coreStart: number; coreEnd: number }[], ranges: readonly Range[]): Set<number> {
  const found = new Set<number>();
  let i = 0;
  for (const { start, end } of ranges) {
    while (i < paragraphs.length && paragraphs[i]!.coreEnd <= start) i += 1;
    for (let k = i; k < paragraphs.length && paragraphs[k]!.coreStart < end; k += 1) found.add(k);
  }
  return found;
}

/** Whether writing `pair` anew would take the place of the translation of other text, or leave a part of its own elsewhere. */
export function isBrokenPair(draft: Draft, pair: PairRanges): boolean {
  const doc = documentOf(draft);
  return !doc.uncertain && brokenPairs(doc, [pair], false).size > 0;
}

export function usesOwnershipForPairing(draft: DraftLike): boolean {
  return (!!draft.source.trim() || !!draft.target.trim()) && wroteHere(draft) && !isUnsaid(draft);
}

/** Whether two drafts share the same ownership basis for review pairing (used by reconcileLong's fast no-op check). */
export function sameOwnershipForPairing(before: Draft, after: Draft): boolean {
  if (before === after) return true;
  const a = usesOwnershipForPairing(before);
  const b = usesOwnershipForPairing(after);
  if (a !== b) return false;
  return !a || documentOf(before) === documentOf(after);
}

// [start, end, hasOriginal, firstInk, lastInk, inkCount]
type SideSpan = [number, number, boolean, number, number, number];
type SideScan = { spans: ReadonlyMap<Owner, SideSpan>; tainted: ReadonlySet<Owner>; hasInk: boolean; hasOriginal: boolean };
/** Kept per text: a keystroke leaves the other side as it was. */
const scans = new WeakMap<Parts, SideScan>();

/** Where each owner of one side stands, and the owners that cannot be told apart from what is around them. */
function scanSide(parts: Parts): SideScan {
  const known = scans.get(parts);
  if (known) return known;
  const spans = new Map<Owner, SideSpan>();
  const tainted = new Set<Owner>();
  // Many lines may share one list of thousands: read it once.
  const mixed = new Set<readonly Owner[]>();
  let ink = 0;
  let hasOriginal = false;
  for (const [pos, end, p] of _ranges(parts)) {
    if (p.mixed) {
      if (!mixed.has(p.owners)) for (const o of p.owners) tainted.add(o);
      mixed.add(p.owners);
    } else if (p.owners.length) {
      if (p.original) hasOriginal = true;
      for (const o of p.owners) {
        const cur = spans.get(o);
        if (cur) { cur[1] = end; cur[2] ||= p.original; cur[4] = ink; cur[5] += 1; }
        else spans.set(o, [pos, end, p.original, ink, ink, 1]);
      }
    }
    ink += 1;
  }
  for (const [o, s] of spans) if (s[4] - s[3] + 1 !== s[5]) tainted.add(o);
  const scan = { spans, tainted, hasInk: ink > 0, hasOriginal };
  scans.set(parts, scan);
  return scan;
}

/**
 * Known correspondence rows read from the draft's ownership Document, or null when the draft has no trustworthy ownership
 * record. Used only to refine `needs_manual_split` blocks produced by `pairSegments` / `pairSegmentsWithGaps`:
 * - Excludes `mixed` (multi-line paste/rewrite) owners and any owner whose span sandwiches unowned visible text or
 *   another owner on either side (preventing silent overwrite of user-inserted paragraphs).
 * - Merges target-order-crossing spans into `crossed: true` rows.
 * - Drops non-original multi-paragraph rewrites to gaps, and returns null when no trustworthy rows survive.
 * - Groups adjacent same-paragraph rows when `groupParagraphs` is true (or within one unit when false), never across the ends
 *   of a hand-aligned row.
 */
export function ownershipRows(
  draft: DraftLike,
  options: { groupParagraphs?: boolean } = {},
): KnownRow[] | null {
  if (!usesOwnershipForPairing(draft)) return null;
  const doc = documentOf(draft);
  if (doc.uncertain) return null;

  const groupParagraphs = options.groupParagraphs !== false;
  const tgt = scanSide(doc.tgt);
  const src = scanSide(doc.src);
  if (tgt.hasInk && !tgt.hasOriginal) return null;
  const tgtSpans = tgt.spans;
  const srcSpans = src.spans;
  const hasTargetInk = tgt.hasInk;
  const hasSourceInk = src.hasInk;

  const from = offsets(doc.source);
  const to = offsets(doc.target);
  type Row = {
    sStart: number; sEnd: number; tStart: number; tEnd: number;
    hasSrcOriginal: boolean; hasTgtOriginal: boolean; crossed: boolean; unit: Unit | null;
  };
  const raw: Row[] = [];
  for (const [o, [a, b, sOrig]] of srcSpans) {
    if (src.tainted.has(o) || tgt.tainted.has(o)) continue;
    const t = tgtSpans.get(o);
    if (!t) continue;
    raw.push({
      sStart: from.point(a),
      sEnd: from.point(b),
      tStart: to.point(t[0]),
      tEnd: to.point(t[1]),
      hasSrcOriginal: sOrig,
      hasTgtOriginal: t[2],
      crossed: false,
      unit: o.unit,
    });
  }
  raw.sort((a, b) => a.sStart - b.sStart || a.sEnd - b.sEnd || a.tStart - b.tStart);

  // Merge source-overlapping rows first.
  const bySource: Row[] = [];
  for (const r of raw) {
    const prev = bySource.at(-1);
    if (prev && r.sStart < prev.sEnd) {
      if (r.tStart < prev.tStart && r.tEnd !== prev.tEnd) prev.crossed = true;
      prev.sEnd = Math.max(prev.sEnd, r.sEnd);
      prev.tStart = Math.min(prev.tStart, r.tStart);
      prev.tEnd = Math.max(prev.tEnd, r.tEnd);
      prev.hasSrcOriginal ||= r.hasSrcOriginal;
      prev.hasTgtOriginal ||= r.hasTgtOriginal;
      if (prev.unit !== r.unit) prev.unit = null;
    } else {
      bySource.push(r);
    }
  }

  // Stack-merge target-overlapping or order-crossed rows in O(N).
  const ordered: Row[] = [];
  for (const r of bySource) {
    let cur = r;
    while (ordered.length && cur.tStart < ordered.at(-1)!.tEnd) {
      const top = ordered.pop()!;
      const sameTarget = cur.tStart === top.tStart && cur.tEnd === top.tEnd;
      cur = {
        sStart: Math.min(top.sStart, cur.sStart),
        sEnd: Math.max(top.sEnd, cur.sEnd),
        tStart: Math.min(top.tStart, cur.tStart),
        tEnd: Math.max(top.tEnd, cur.tEnd),
        hasSrcOriginal: top.hasSrcOriginal || cur.hasSrcOriginal,
        hasTgtOriginal: top.hasTgtOriginal || cur.hasTgtOriginal,
        crossed: top.crossed || cur.crossed || !sameTarget,
        unit: top.unit === cur.unit ? top.unit : null,
      };
    }
    ordered.push(cur);
  }

  // Drop non-original multi-paragraph rewrites (e.g. pasting 1 line over several paragraphs or inserting a new
  // source paragraph inside a single-line paragraph) so they stay gaps.
  const kept = ordered.filter(row => {
    if (row.crossed || (row.hasSrcOriginal && row.hasTgtOriginal)) return true;
    const sp = textParagraphs(doc.source.slice(from.unit(row.sStart), from.unit(row.sEnd))).length;
    const tp = textParagraphs(doc.target.slice(to.unit(row.tStart), to.unit(row.tEnd))).length;
    if (!row.hasTgtOriginal && (sp !== 1 || tp !== 1)) return false;
    if (!row.hasSrcOriginal && sp !== 1) return false;
    return true;
  });
  if (hasSourceInk && hasTargetInk && !kept.length) return null;

  // Group adjacent lines inside the same blank-line paragraph (or within one unit when unmerged). A row aligned by hand
  // that starts or ends between two lines keeps them apart.
  const grouped: Row[] = [];
  const ends = (draft.alignments ?? []).flatMap(a => [a.source.start, a.source.end]);
  let next = 0;
  for (const row of kept) {
    const prev = grouped.at(-1);
    while (prev && next < ends.length && ends[next]! < prev.sEnd) next += 1;
    const allow = (groupParagraphs || (prev !== undefined && prev.unit !== null && prev.unit === row.unit))
      && !(next < ends.length && ends[next]! <= row.sStart);
    if (prev && allow
      && sameParagraphGap(doc.source, from.unit(prev.sEnd), from.unit(row.sStart))
      && sameParagraphGap(doc.target, to.unit(prev.tEnd), to.unit(row.tStart))) {
      prev.sEnd = row.sEnd;
      prev.tEnd = row.tEnd;
      prev.hasSrcOriginal ||= row.hasSrcOriginal;
      prev.hasTgtOriginal ||= row.hasTgtOriginal;
      prev.crossed ||= row.crossed;
      if (prev.unit !== row.unit) prev.unit = null;
    } else {
      grouped.push(row);
    }
  }

  return grouped.map(r => ({
    source: [scalarOffset(r.sStart), scalarOffset(r.sEnd)],
    target: [scalarOffset(r.tStart), scalarOffset(r.tEnd)],
    trusted: r.hasTgtOriginal,
    ...(r.crossed ? { crossed: true } : {}),
  }));
}

// Until it is known which part translates which, translation taken for a part of two texts that merely pair is no news.
// Beside pairs already held it is.
const NO_NEWS: ReadonlySet<NoticeKind> = new Set(['manual', 'kept']);

/** The plan's notices the page says: whatever cannot be told, stands in another order or will not be translated, always. */
export function noticesToSay(draft: Draft): readonly Notice[] {
  const { notices } = planOf(draft);
  if (pairingKnown(draft) || !notices.some(({ kind }) => NO_NEWS.has(kind))) return notices;
  const beside = [...documentOf(draft).src].some(part => part.owners.length > 0);
  return notices.filter(({ kind }) => !NO_NEWS.has(kind) || (beside && kind === 'manual'));
}

/** A state shown in place of another keeps what it had been told, or is told apart by its texts. */
export function settleUnsaid(draft: DraftLike): void {
  unsaid.set(draft, isUnsaid(draft));
  touch(draft);
}

/** A translate press has said which part is taken as translated, for this state and what it writes. */
export function markSaid(draft: DraftLike): void {
  unsaid.set(draft, false);
  touch(draft);
}

const states = new WeakMap<Document, TranslationState>();

/** The `translation_state` a manuscript file keeps of the draft (contracts/manuscript-v8). */
export function translationStateFor(draft: Draft): TranslationState {
  const doc = documentOf(draft);
  const inferred = isUnsaid(draft);
  let state = states.get(doc);
  if (!state || !!(state.flags & INFERRED) !== inferred) states.set(doc, state = encodeState(doc, inferred, false));
  return state;
}

/**
 * Hold what an opened manuscript says of who translated what. False when its state does not fit the texts: the draft is
 * then read from them like a file without one.
 */
export function readTranslationState(draft: Draft, value: unknown): boolean {
  const read = decodeState(value, draft.source, draft.target);
  if (!read) return false;
  documents.set(draft, read.document);
  unsaid.set(draft, read.inferred);
  // Said already: which part is translated is known here, as before the file was saved.
  if (!read.inferred) for (const unit of notTyped(read.document)) written.add(unit);
  touch(draft);
  return true;
}
