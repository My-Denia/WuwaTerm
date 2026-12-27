// Which text of a manuscript is translated already, kept character by character while both boxes are edited.
//
// A port of `wuwaterm_client/document/ownership.py` in WuwaTerm-Windows, with the same structure and names. Both run the
// same case table (tests/fixtures/document-ownership.json): change the two together.
//
// Snapshots are immutable: keep them with the undo history, and never call `edit` for an undo or for what `land` wrote. To
// translate, adopt `plan(doc).document` and then `mark(plan, newRequestId)` without an undo step, send `done` and the
// pending ranges, and `land` each reply (`segment.text` as Core sent it) on the latest snapshot; null ends that request.
// Never reuse an id. A file carries a Document as `encodeState` (lib/ownership-state.ts) writes it; `Document.reopen`
// reads the texts of a file without one and leaves its owners without a machine draft so nothing of unknown origin is
// written over: pass the translation ranges a person approved as `confirmed`.
//
// Every position taken or returned is in Unicode code points, as in the Core API. Inside, positions are UTF-16.

import { offsets } from './editor-coords.ts';
export { offsets };

export type Ref = { kind: string; source: string; target: string };

export type Unit = Readonly<{
  source: string;
  target: string;
  baseline: string | null;
  refs: readonly Ref[];
  human: boolean;
  /** Non-blank lines of the source and of the translation when it was written. */
  lines: readonly [number, number];
}>;

export type Owner = Readonly<{ unit: Unit; source: string; target: string; baseline: string | null }>;

/**
 * How a line of the translation read when it was taken as it is, as when the manuscript was opened: `kept` is what a person's
 * approval of it says, or nothing. Its characters carry it through every edit, and it holds while the line still reads so.
 */
export type Stood = Readonly<{ text: string; kept: unknown }>;

export type Piece = Readonly<{
  text: string;
  owners: readonly Owner[];
  original: boolean;
  mixed: boolean;
  request: unknown;
  offset: number;
  stood: Stood | null;
}>;

/** A line that lost its translated unit, and the pieces it was made of. */
type Removed = readonly [string, readonly Piece[]];
type Side = 'source' | 'target';
type Span = [number, number];
type Range_ = { start: number; end: number };
type Patch = [number, number, readonly Piece[]];

// Python's `str.isspace()`, which is not JavaScript's `\s`: it has U+001C–U+001F and U+0085, and not U+FEFF.
const OTHER = '\\t\\v\\f\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const WHITE = `${OTHER}\\r\\n`;
const SPACE = new RegExp(`[${WHITE}]`);
const ALL_WHITE = new RegExp(`[${WHITE}]+`, 'g');
const INK = new RegExp(`[^${WHITE}]`);
const ROWS = new RegExp(`[^${WHITE}](?:[^\\r\\n]*[^${WHITE}])?`, 'g');
const TOKENS = new RegExp(`[^${WHITE}]+|[${OTHER}]+|[\\r\\n]+`, 'g');
// A line with nothing but spaces; CRLF is one break, never two.
const BLANK_LINE = new RegExp(`(?:\\r\\n|\\r(?!\\n)|\\n)[${OTHER}]*(?:\\r\\n|\\r|\\n)`);
const _LINE = `[${OTHER}]*[^${WHITE}][^\\r\\n]*`;
const PARAGRAPH = new RegExp(`${_LINE}(?:(?:\\r\\n|\\r|\\n)${_LINE})*`, 'g');
const _NEWLINE = /\r\n|\r|\n/g;
const NONE: readonly Owner[] = [];
const NOBODY: ReadonlySet<Unit> = new Set();

const hasInk = (text: string) => INK.test(text);

export function lstrip(text: string): string {
  let at = 0;
  while (at < text.length && SPACE.test(text[at]!)) at += 1;
  return text.slice(at);
}

export function rstrip(text: string): string {
  let at = text.length;
  while (at && SPACE.test(text[at - 1]!)) at -= 1;
  return text.slice(0, at);
}

export const strip = (text: string) => rstrip(lstrip(text));

const rfind = (text: string, search: string, end: number) => (end > 0 ? text.lastIndexOf(search, end - 1) : -1);

function bisect(list: readonly number[], value: number): number {
  let low = 0;
  let high = list.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (list[middle]! < value) low = middle + 1;
    else high = middle;
  }
  return low;
}

export function bisectRight(list: readonly number[], value: number): number {
  let low = 0;
  let high = list.length;
  while (low < high) {
    const middle = (low + high) >> 1;
    if (list[middle]! <= value) low = middle + 1;
    else high = middle;
  }
  return low;
}

const append = <T,>(into: T[], more: readonly T[]) => {
  for (const item of more) into.push(item);
  return into;
};

const piece = (text: string, owners: readonly Owner[] = NONE, original = false, mixed = false): Piece => (
  { text, owners, original, mixed, request: null, offset: 0, stood: null });

function _rows(text: string): Span[] {
  return Array.from(text.matchAll(ROWS), match => [match.index, match.index + match[0].length]);
}

function _pieces(text: string, keys: readonly Owner[] = NONE, original = false, mixed = false): Piece[] {
  return (text.match(TOKENS) ?? []).map(token => (SPACE.test(token[0]!) ? piece(token) : piece(token, keys, original, mixed)));
}

/**
 * Pieces of one new unit. Only hand-written translation is not original.
 * `drafted`: the caller knows a model wrote `baseline` (`target` when none is given). Without that the owners carry no
 * draft to be written over.
 */
function _pair(
  source: string, target: string, baseline: string | null = null, refs: readonly Ref[] = [],
  human = false, typed = false, drafted = false,
): [Piece[], Piece[]] {
  const kept = baseline === null && !human ? target : baseline;
  if (hasInk(source) && hasInk(target) && !/[\r\n]/.test(source + target)) {
    const unit: Unit = { source, target, baseline: kept, refs: [...refs], human, lines: [1, 1] };
    const key = [{ unit, source: strip(source), target: strip(target), baseline: drafted ? kept : null }];
    if (!SPACE.test(source + target)) return [[piece(source, key, true)], [piece(target, key, !typed)]];
    return [_pieces(source, key, true), _pieces(target, key, !typed)];
  }
  const src = _rows(source);
  const tgt = _rows(target);
  const base = _rows(kept ?? '');
  const unit: Unit = { source, target, baseline: kept, refs: [...refs], human, lines: [src.length, tgt.length] };
  if (!src.length || !tgt.length) throw new RangeError('a pair needs text on both sides');
  if (src.length !== tgt.length) {
    const key = [{ unit, source: strip(source), target: strip(target), baseline: drafted ? kept : null }];
    return [_pieces(source, key, true), _pieces(target, key, !typed)];
  }
  const first: Piece[] = [];
  const second: Piece[] = [];
  src.forEach(([a, b], i) => {
    const [x, y] = tgt[i]!;
    const key = [{
      unit,
      source: source.slice(a, b),
      target: target.slice(x, y),
      baseline: drafted && base.length === src.length ? kept!.slice(...base[i]!) : null,
    }];
    append(first, _pieces(source.slice(i ? src[i - 1]![1] : 0, b), key, true));
    append(second, _pieces(target.slice(i ? tgt[i - 1]![1] : 0, y), key, !typed));
  });
  return [append(first, _pieces(source.slice(src.at(-1)![1]))), append(second, _pieces(target.slice(tgt.at(-1)![1])))];
}

const _same = (p: Piece, q: Piece) => p.original === q.original && !p.mixed && !q.mixed
  && (p.owners === q.owners
    || (p.owners.length === q.owners.length && p.owners.every((key, index) => key === q.owners[index])));

const _BLOCK = 256; // pieces: an English line is some twenty-five
/** Pieces on either side of a splice that reach the next line. */
const _NEAR = 64;

// A rewrite of many lines gives every one of them the same long owner list. What follows reads such a list once, however
// many pieces hold it.
function ownerLists(pieces: Iterable<Piece>): (readonly Owner[])[] {
  const found = new Set<readonly Owner[]>();
  for (const p of pieces) if (p.owners.length) found.add(p.owners);
  return [...found];
}

/** The set of each long list, for the blocks holding only it. Weak: a cleared manuscript is let go. */
const shared = new WeakMap<readonly Owner[], ReadonlySet<Owner>>();

function _keyset(lists: readonly (readonly Owner[])[]): ReadonlySet<Owner> {
  const only = lists.length === 1 ? lists[0]! : NONE;
  if (only.length > _BLOCK) {
    let set = shared.get(only);
    if (!set) shared.set(only, set = new Set(only));
    return set;
  }
  const found = new Set<Owner>();
  for (const list of lists) for (const key of list) found.add(key);
  return found;
}

type Ranged = [number, number, Piece, boolean];

/** An immutable block of pieces, caching what whole-document passes ask of it. */
class _Run {
  readonly items: readonly Piece[];
  readonly size: number;
  private sentEnd: number | undefined;
  private found_keys: ReadonlySet<Owner> | null = null;
  private found_loose: boolean | null = null;
  private found_ranges: readonly [readonly Ranged[], boolean] | null = null;

  constructor(items: readonly Piece[]) {
    this.items = items;
    let size = 0;
    for (const p of items) size += p.text.length;
    this.size = size;
  }

  // Original offsets, not current positions. Edits share unchanged blocks.
  get requestEnd(): number {
    return this.sentEnd ??= this.items.reduce((end, p) =>
      p.request == null ? end : Math.max(end, p.offset + p.text.length), 0);
  }

  get keys(): ReadonlySet<Owner> {
    return this.found_keys ??= _keyset(ownerLists(this.items));
  }

  /** Whether visible text here has no owner. */
  get loose(): boolean {
    return this.found_loose ??= this.items.some(p => !p.owners.length && hasInk(p.text));
  }

  /** `[[start, end, piece, after a line break], ends with one]`. */
  get ranges(): readonly [readonly Ranged[], boolean] {
    if (this.found_ranges) return this.found_ranges;
    const found: Ranged[] = [];
    let pos = 0;
    let broken = false;
    for (const p of this.items) {
      const end = pos + p.text.length;
      if (!SPACE.test(p.text[0]!)) {
        const last = found.at(-1);
        if (last && !broken && _same(last[2], p)) found[found.length - 1] = [last[0], end, p, last[3]];
        else found.push([pos, end, p, broken]);
        broken = false;
      } else if (p.text.includes('\n') || p.text.includes('\r')) broken = true;
      pos = end;
    }
    return this.found_ranges = [found, broken];
  }
}

/** Pieces kept in blocks: an edit rebuilds the blocks it touches and shares the rest. */
export class Parts {
  readonly runs: readonly _Run[];
  readonly size: number;

  constructor(runs: readonly _Run[] = []) {
    this.runs = runs;
    let size = 0;
    for (const run of runs) size += run.size;
    this.size = size;
  }

  static of(items: Parts | readonly Piece[]): Parts {
    if (items instanceof Parts) return items;
    const runs: _Run[] = [];
    for (let i = 0; i < items.length; i += _BLOCK) runs.push(new _Run(items.slice(i, i + _BLOCK)));
    return new Parts(runs);
  }

  *[Symbol.iterator](): IterableIterator<Piece> {
    for (const run of this.runs) yield* run.items;
  }

  *reversed(): IterableIterator<Piece> {
    for (let r = this.runs.length - 1; r >= 0; r -= 1) {
      const { items } = this.runs[r]!;
      for (let i = items.length - 1; i >= 0; i -= 1) yield items[i]!;
    }
  }

  concat(other: Parts | readonly Piece[]): Parts {
    let left = this.runs;
    let right = Parts.of(other).runs;
    if (left.length && right.length && left.at(-1)!.items.length + right[0]!.items.length <= _BLOCK) {
      right = [new _Run(left.at(-1)!.items.concat(right[0]!.items)), ...right.slice(1)];
      left = left.slice(0, -1);
    }
    return new Parts(left.concat(right));
  }
}

/** A translated part of a manuscript being opened or written: source `start:end` and translation `left:right`. */
export type SeedUnit = {
  start: number; end: number; left: number; right: number; baseline?: string | null; refs?: readonly Ref[];
  human?: boolean; drafted?: boolean;
};

export type AlignmentRow = { source: { start: number; end: number }; target: { start: number; end: number } | null };

export class Document {
  readonly source: string;
  readonly target: string;
  readonly src: Parts;
  readonly tgt: Parts;
  readonly uncertain: boolean;
  /** Paragraphs paired line by line on reopening; the first plan says so. */
  readonly by_line: boolean;
  readonly removed_src: readonly Removed[];
  readonly removed_tgt: readonly Removed[];
  /**
   * What is not paired yet is left so until paragraphs arrive: their numbers differ, or agree only since some were taken
   * out, as between a cut and its paste. A page's own knowledge, never stored.
   */
  readonly held: boolean;
  /**
   * The translation nobody has given a source was all typed by hand, each paragraph below the last: it answers the first
   * paragraphs waiting there. Never stored either: a file holds the pairs.
   */
  readonly typed: boolean;
  /** Paragraphs came or went while the two sides did not agree: that they agree since says nothing. Never stored. */
  readonly chance: boolean;
  /** The units paired in order all the same, until a press has said so. Never stored. */
  readonly counted: ReadonlySet<Unit>;
  /** Another translation was written over all of the last one, and the source is the same since. Never stored. */
  readonly renewed: boolean;
  readonly inferred: boolean;

  constructor(
    source: string, target: string, src: Parts | readonly Piece[], tgt: Parts | readonly Piece[], uncertain = false,
    removedSrc: readonly Removed[] = [], removedTgt: readonly Removed[] = [], byLine = false, held = false, typed = false,
    chance = false, counted: ReadonlySet<Unit> = NOBODY, renewed = false, inferred = false,
  ) {
    this.source = source;
    this.target = target;
    this.src = Parts.of(src);
    this.tgt = Parts.of(tgt);
    this.uncertain = uncertain;
    this.by_line = byLine;
    this.removed_src = removedSrc;
    this.removed_tgt = removedTgt;
    this.held = held;
    this.typed = typed;
    this.chance = chance;
    this.counted = counted;
    this.renewed = renewed;
    this.inferred = inferred;
  }

  with(patch: Partial<Pick<Document,
    'source' | 'target' | 'src' | 'tgt' | 'uncertain' | 'by_line' | 'removed_src' | 'removed_tgt' | 'held' | 'typed' | 'chance'
    | 'counted' | 'renewed' | 'inferred'>>): Document {
    const next = { ...this, ...patch };
    return new Document(
      next.source, next.target, next.src, next.tgt, next.uncertain, next.removed_src, next.removed_tgt, next.by_line,
      next.held, next.typed, next.chance, next.counted, next.renewed, next.inferred);
  }

  /**
   * A manuscript that was saved or imported: by its alignments when it has them, else by its paragraphs, one to one. With
   * fewer in the translation nothing says which are missing: `plan` asks.
   * `confirmed`: translation ranges a person approved before this session.
   */
  static reopen(
    source: string, target: string, alignments: readonly AlignmentRow[] | null = null,
    confirmed: readonly (readonly [number, number])[] = [],
  ): Document {
    let pairs: [number, number, number, number][];
    let byLine = false;
    const inferred = alignments === null && hasInk(target);
    if (alignments?.length) {
      pairs = _spans(source, target, alignments);
    } else {
      const [src, tgt] = _paired(source, target);
      if (tgt.length > src.length) return Document.seed(source, target).with({ uncertain: true, inferred });
      if (tgt.length < src.length) return Document.seed(source, target).with({ inferred });
      const from = offsets(source);
      const to = offsets(target);
      pairs = tgt.map(([x, y], index) => [from.point(src[index]![0]), from.point(src[index]![1]), to.point(x), to.point(y)]);
      // Blank lines cut the source and none the translation: line by line.
      byLine = hasInk(target) && BLANK_LINE.test(source) && !BLANK_LINE.test(target)
        && !src.some(([a, b]) => /[\r\n]/.test(source.slice(a, b)));
    }
    const to = offsets(target);
    const approved = [...confirmed].sort(([a], [b]) => a - b);
    let i = 0;
    return Document.seed(source, target, pairs.map(([start, end, left, right]) => {
      while (i < approved.length && approved[i]![1] <= left) i += 1;
      return i < approved.length && approved[i]![0] < right
        ? { start, end, left, right, human: true, baseline: target.slice(to.unit(left), to.unit(right)) }
        : { start, end, left, right };
    })).with({ by_line: byLine, inferred });
  }

  /** `units` in document order. */
  static seed(source: string, target = '', units: readonly SeedUnit[] = []): Document {
    const src: Piece[] = [];
    const tgt: Piece[] = [];
    const from = offsets(source);
    const to = offsets(target);
    let a = 0;
    let x = 0;
    for (const unit of units) {
      const [b, end, y, right] = [from.unit(unit.start), from.unit(unit.end), to.unit(unit.left), to.unit(unit.right)];
      if (!(a <= b && b < end && end <= source.length) || !(x <= y && y < right && right <= target.length)) {
        throw new RangeError('invalid alignment');
      }
      append(src, _pieces(source.slice(a, b)));
      append(tgt, _pieces(target.slice(x, y), NONE, true));
      a = end;
      x = right;
      const [first, second] = _pair(
        source.slice(b, a), target.slice(y, x), unit.baseline ?? null, unit.refs ?? [],
        unit.human ?? false, false, unit.drafted ?? false,
      );
      append(src, first);
      append(tgt, second);
    }
    return new Document(source, target, append(src, _pieces(source.slice(a))),
      append(tgt, _pieces(target.slice(x), NONE, true)));
  }
}

/** Aligned `[a, b, x, y]` rows with text on both sides, in code points. */
function _spans(source: string, target: string, alignments: readonly AlignmentRow[]): [number, number, number, number][] {
  const from = offsets(source);
  const to = offsets(target);
  return alignments.flatMap(row => {
    if (!row.target) return [];
    const [a, b, x, y] = [row.source.start, row.source.end, row.target.start, row.target.end];
    const both = hasInk(source.slice(from.unit(a), from.unit(b))) && hasInk(target.slice(to.unit(x), to.unit(y)));
    return both ? [[a, b, x, y]] : [];
  });
}

function _split(items: readonly Piece[], at: number): [readonly Piece[], readonly Piece[]] {
  let left = at;
  for (let i = 0; i < items.length; i += 1) {
    const p = items[i]!;
    if (!left) return [items.slice(0, i), items.slice(i)];
    if (left < p.text.length) {
      return [
        items.slice(0, i).concat({ ...p, text: p.text.slice(0, left) }),
        [{ ...p, text: p.text.slice(left), offset: p.offset + left }].concat(items.slice(i + 1)),
      ];
    }
    left -= p.text.length;
  }
  return [items, []];
}

function _cut(parts: Parts, at: number): [Parts, Parts] {
  const { runs } = parts;
  let left = at;
  for (let i = 0; i < runs.length; i += 1) {
    const run = runs[i]!;
    if (left < run.size) {
      if (!left) return [new Parts(runs.slice(0, i)), new Parts(runs.slice(i))];
      const [head, tail] = _split(run.items, left);
      return [new Parts(runs.slice(0, i).concat(new _Run(head))), new Parts([new _Run(tail), ...runs.slice(i + 1)])];
    }
    left -= run.size;
  }
  if (left) throw new RangeError('offset outside manuscript');
  return [parts, new Parts()];
}

/** Visible stretches as `[start, end, piece]`. The words of one line with the same ownership count as one. */
function _ranges(parts: Parts): [number, number, Piece][] {
  const found: [number, number, Piece][] = [];
  let pos = 0;
  let held: [number, number, Piece] | null = null;
  let broken = false;
  for (const run of parts.runs) {
    const [ranges, trailing] = run.ranges;
    for (const [a, b, p, afterBreak] of ranges) {
      if (held && !broken && !afterBreak && _same(held[2], p)) held = [held[0], pos + b, p];
      else {
        if (held) found.push(held);
        held = [pos + a, pos + b, p];
      }
      broken = false;
    }
    broken ||= trailing;
    pos += run.size;
  }
  if (held) found.push(held);
  return found;
}

/** `added` written over `old`: what it says of the same characters is how their line stood. */
function _standing(old: Iterable<Piece>, added: readonly Piece[]): readonly Piece[] {
  const marks = [...old];
  if (!marks.some(p => p.stood)) return added;
  let i = 0;
  let left = 0;
  return added.map(p => {
    while (i < marks.length && left >= marks[i]!.text.length) left -= marks[i++]!.text.length;
    left += p.text.length;
    return { ...p, stood: marks[i]?.stood ?? null };
  });
}

function _bind(parts: Parts, patches: readonly Patch[]): Parts {
  if (patches.length <= 8) { // cheaper than rebuilding every block
    return [...patches].sort((x, y) => y[0] - x[0]).reduce((now, [a, b, added]) => {
      const [head, rest] = _cut(now, a);
      const [old, tail] = _cut(rest, b - a);
      return head.concat(_standing(old, added)).concat(tail);
    }, parts);
  }
  // Batch adoptions have endpoints at existing piece boundaries.
  const flat = [...parts];
  const output: Piece[] = [];
  let pos = 0;
  let i = 0;
  for (const [a, b, added] of [...patches].sort((x, y) => x[0] - y[0])) {
    const old: Piece[] = [];
    while (pos < b) {
      (pos < a ? output : old).push(flat[i]!);
      pos += flat[i]!.text.length;
      i += 1;
    }
    append(output, _standing(old, added));
  }
  return Parts.of(append(output, flat.slice(i)));
}

/** Characters up to the first line break met in `pieces`. */
function _line_span(pieces: Iterable<Piece>): number {
  let total = 0;
  for (const p of pieces) {
    if (_break(p.text)) break;
    total += p.text.length;
  }
  return total;
}

/** The first words met in `pieces` when at most one line break leads to them, counting those already in `gap`. */
function _beside(pieces: Iterable<Piece>, gap = ''): Piece | null {
  for (const p of pieces) {
    if (hasInk(p.text)) return _newlines(gap).length <= 1 ? p : null;
    gap += p.text;
  }
  return null;
}

/** The owners found on one side. */
const _keys = (parts: Parts): Set<Owner> => {
  const found = new Set<Owner>();
  for (const keys of new Set(parts.runs.map(run => run.keys))) for (const key of keys) found.add(key);
  return found;
};

/**
 * The cut lines of one side while splices of that side are applied: kept so that a splice costs what it cuts, not all
 * that was cut before it.
 */
class _Cuts {
  readonly name: 'removed_src' | 'removed_tgt';
  /** Number → record, in order. */
  readonly held = new Map<number, Removed>();
  readonly blocked = new Set<string>();
  count = 0;
  /** Whether every unowned line has been held against every cut one. */
  looked = false;
  private readonly numbers = new Map<string, number[]>();
  private readonly other: Parts; // unchanged by these splices
  private alive: ReadonlySet<Owner> | null = null;

  constructor(doc: Document, side: Side) {
    this.name = side === 'source' ? 'removed_src' : 'removed_tgt';
    this.other = side === 'source' ? doc.tgt : doc.src;
    this.add(doc[this.name]);
  }

  has(value: string): boolean {
    return this.numbers.has(value);
  }

  unique(value: string): boolean { return this.numbers.get(value)?.length === 1; }

  get empty(): boolean {
    return !this.numbers.size;
  }

  /** Keep those whose owner is still on the other side; the rest can never be given back. */
  add(records: readonly Removed[]) {
    for (const record of records) {
      const alive = this.alive ??= _keys(this.other);
      if (!record[1].some(p => p.owners.some(key => alive.has(key)))) continue;
      const queue = this.numbers.get(record[0]);
      if (queue) queue.push(this.count);
      else this.numbers.set(record[0], [this.count]);
      this.held.set(this.count, record);
      this.count += 1;
    }
  }

  /** A repeated spelling is not an identity. Keep its other side for review. */
  take(value: string): readonly Piece[] {
    const numbers = this.numbers.get(value)!;
    if (numbers.length !== 1) {
      this.blocked.add(value);
      return _pieces(value, NONE, false, true);
    }
    this.numbers.delete(value);
    const record = this.held.get(numbers[0]!)!;
    this.held.delete(numbers[0]!);
    return record[1].map(p => ({ ...p, request: null, offset: 0 }));
  }

  unresolved(edited: Parts): Set<Owner> {
    const missing = new Set<Owner>();
    for (const value of this.blocked) for (const i of this.numbers.get(value)!) {
      for (const p of this.held.get(i)![1]) for (const key of p.owners) missing.add(key);
    }
    for (const key of _keys(edited)) missing.delete(key);
    return missing;
  }
}

/**
 * Give each of `spans` that reads as a cut line the owners that line had. Only a span without owners takes them, or one
 * that has just `arrived`.
 */
function _match(
  text: string, parts: Parts, spans: readonly Span[], cuts: _Cuts, arrived: ReadonlySet<string>,
): Patch[] {
  const patches: Patch[] = [];
  const starts: number[] = [];
  for (const [x, y] of spans) {
    const value = text.slice(x, y);
    if (!cuts.has(value)) continue;
    const i = bisect(starts, x);
    if ((i && patches[i - 1]![1] > x) || (i < starts.length && starts[i]! < y)) continue;
    if (!arrived.has(`${x}:${y}`) && [..._cut(_cut(parts, x)[1], y - x)[0]].some(p => p.owners.length)) continue;
    starts.splice(i, 0, x);
    patches.splice(i, 0, [x, y, cuts.take(value)]);
  }
  return patches;
}

/** Each line that is `value` and blanks. */
function* _lines_reading(text: string, value: string): Iterable<Span> {
  for (let at = text.indexOf(value); at >= 0; at = text.indexOf(value, at + 1)) {
    if (_alone(text, at, at + value.length)) yield [at, at + value.length];
  }
}

/** Keep the identity of one intact unit deleted in stages, not its last character. */
function cutLine(record: Removed, side: Side, missing: ReadonlySet<Owner>): Removed {
  const [value, parts] = record;
  const key = parts[0]?.owners[0];
  if (key && missing.has(key) && parts.every(p => p.original && !p.mixed && p.owners.length === 1 && p.owners[0] === key)) {
    const line = key[side];
    if (value !== line && line.includes(value) && !/[\r\n]/.test(line)) return [line, _pieces(line, [key], true)];
  }
  return record;
}

/** Old local drafts could still hold a fragment after its line was retyped. */
export function restoreCuts(doc: Document, side: Side): Document {
  const name = side === 'source' ? 'src' : 'tgt';
  const removed = side === 'source' ? 'removed_src' : 'removed_tgt';
  const records = doc[removed];
  const parts = doc[name];
  if (!records.length || !parts.runs.some(run => run.loose)) return doc;
  const missing = _keys(side === 'source' ? doc.tgt : doc.src);
  for (const key of _keys(parts)) missing.delete(key);
  const lines = records.map(record => cutLine(record, side, missing));
  const possible = new Set(lines.flatMap(([line], i) => lines[i] !== records[i] ? [line] : []));
  if (!possible.size) return doc;
  const text = doc[side];
  const cuts = new _Cuts(doc.with({ [removed]: lines }), side);
  const spans = new Map<string, Span | null>();
  for (const span of _rows(text)) {
    const line = text.slice(...span);
    if (possible.has(line) && cuts.unique(line)) spans.set(line, spans.has(line) ? null : span);
  }
  const patches = _match(text, parts, [...spans.values()].filter((v): v is Span => !!v), cuts, new Set());
  return patches.length ? doc.with({ [name]: _bind(parts, patches), [removed]: [...cuts.held.values()] }) : doc;
}

/**
 * Whole lines of the translation rewritten, `line` one for one or `run` lines that do not pair off. The new ones stay
 * with every owner of the old, also one that stands on a neighbouring line too.
 */
export type Rewrite = 'line' | 'run';
/**
 * `hand`: the keyboard or an input method wrote it; it was not pasted. `whole`: it is what differs in a text written over
 * all of that side.
 */
export type Splice = { side: Side; start: number; end: number; text: string; rewrite?: Rewrite; hand?: boolean; whole?: boolean };

/**
 * One replacement of `start:end`; a list is one history step, each splice placed in what the one before it left.
 *
 * Paragraphs that pair one to one before an edit moves them are paired first: afterwards their numbers say something else.
 */
export function edit(doc: Document, side: Side, start: number, end: number, text: string): Document;
export function edit(doc: Document, splices: readonly Splice[]): Document;
export function edit(doc: Document, side: Side | readonly Splice[], start = 0, end = 0, text = ''): Document {
  const splices: readonly Splice[] = typeof side === 'string' ? [{ side, start, end, text }] : side;
  return keeping(doc, spliced(doc, splices));
}

/** The first half of a change that goes on to say whose the text is: `keeping` is for the whole of it. */
export function spliced(doc: Document, splices: readonly Splice[]): Document {
  let targetAt: ReturnType<typeof offsets> | null = null;
  const needsSettle = !doc.held && _loose(doc.src) && _loose(doc.tgt) && splices.some(splice => {
    if (splice.side === 'source') return true;
    targetAt ??= offsets(doc.target);
    return _moves_lines(doc, splice, targetAt);
  });
  let now = needsSettle ? _settled(doc) : doc;
  const before = now;
  const gained: Record<Side, number> = { source: 0, target: 0 };
  const one = splices.length === 1 ? splices[0]! : null;
  let whole = splices.some(splice => splice.whole);
  for (let i = 0; i < splices.length;) {
    const name = splices[i]!.side;
    const cuts = new _Cuts(now, name);
    let endIdx = i;
    while (endIdx < splices.length && splices[endIdx]!.side === name) endIdx += 1;
    let at = offsets(now[name]);
    let good = at.length; // how far `at` still reads the text: a splice leaves what is before it
    for (; i < endIdx; i += 1) {
      const splice = splices[i]!;
      if (splice.end > good) {
        at = offsets(now[name]);
        good = at.length;
      }
      if (!(0 <= splice.start && splice.start <= splice.end && splice.end <= good)) throw new RangeError('invalid edit');
      const [from, to] = [at.unit(splice.start), at.unit(splice.end)];
      if (one) whole ||= _whole(now[name], from, to);
      gained[name] += _gain(now[name], from, to, splice.text);
      now = _splice(now, cuts, name, from, to, splice.text, splice.rewrite);
      good = splice.start;
    }
    if (cuts.blocked.size) {
      // Neither half of a disputed move is new text for automatic pairing.
      const other = name === 'target' ? 'src' : 'tgt';
      const missing = cuts.unresolved(name === 'target' ? now.tgt : now.src);
      now = now.with({ [other]: Parts.of(Array.from(now[other], p =>
        p.owners.some(key => missing.has(key)) ? { ...p, mixed: true } : p)) });
    }
    now = now.with({ [cuts.name]: [...cuts.held.values()] });
  }
  const grown = gained.source > 0 || gained.target > 0;
  if (grown || gained.source < 0 || gained.target < 0) {
    const chance = !grown || (!whole && _loose(before.src) && _loose(before.tgt) && (before.chance || !one || !_below(now, one)));
    now = now.with({ held: !grown, chance });
  }
  // A whole new translation is written for the source, or for one still to come; one older than a new source is not.
  const translation = splices.every(splice => splice.side === 'target');
  if (whole && (translation || doc.renewed)) now = now.with({ chance: false, counted: NOBODY });
  const renewed = translation && (doc.renewed || (whole && hasInk(doc.target)));
  if (renewed !== now.renewed) now = now.with({ renewed });
  if (splices.every(splice => splice.side === 'source')) return now;
  const typed = splices.length === 1 && _typed(now, splices[0]!, gained.target);
  return typed === now.typed ? now : now.with({ typed });
}

/** Whether nothing of `text` is written outside `start:end`. */
export const _whole = (text: string, start: number, end: number): boolean => (
  !hasInk(text.slice(0, start)) && !hasInk(text.slice(end)));

/** Whether the one splice that left `doc` only added, below all else on that side. */
const _below = (doc: Document, { side, start, end, text }: Splice): boolean => (
  start === end && !hasInk(doc[side].slice(offsets(doc[side]).unit(start) + text.length)));

/** `typed` of `doc` after its one splice, which added `gained` paragraphs; it still says what it said before. */
function _typed(doc: Document, { start, text, hand }: Splice, gained: number): boolean {
  if (gained < 0 || (hasInk(text) && !hand)) return false;
  if (!gained || !hasInk(text)) return doc.typed;
  const [above, rest] = _cut(doc.tgt, offsets(doc.target).unit(start));
  if (_loose(_cut(rest, text.length)[1])) return false;
  // Below what was typed it goes on with it; below translation that has its source it starts anew, when nothing else has none.
  for (const p of above.reversed()) if (hasInk(p.text)) return p.owners.length ? !_loose(above) : doc.typed;
  return true;
}

/** The line `at` stands on, `[start, end)`. */
export function _line_at(text: string, at: number, end = at): Span {
  while (at && text[at - 1] !== '\n' && text[at - 1] !== '\r') at -= 1;
  while (end < text.length && text[end] !== '\n' && text[end] !== '\r') end += 1;
  return [at, end];
}

/** How many paragraphs a replacement adds: the lines beside it say whether what it touches stands alone. */
function _gain(text: string, start: number, end: number, inserted: string): number {
  // Unchanged breaks and a surviving non-space leave the line nonempty.
  if (!/[\r\n]/.test(inserted) && !/[\r\n]/.test(text.slice(start, end))
    && (hasInk(text[start - 1] ?? '') || hasInk(text[end] ?? ''))) return 0;
  let [a, b] = _line_at(text, start, end);
  [a, b] = _line_at(text, Math.max(a - 1, 0), Math.min(b + 1, text.length));
  const [was, now] = [text.slice(a, b), text.slice(a, start) + inserted + text.slice(end, b)];
  const blank = BLANK_LINE.test(text);
  const count = (part: string) => (blank ? (part.match(PARAGRAPH) ?? []) : _rows(part)).length;
  return count(now) - count(was);
}

/**
 * Whether a splice takes whole lines of translation out, brings some, cuts one in two or starts one above others. Joining
 * lines and typing on below do not count: that is how translation is written, and the paragraphs of an unfinished one can
 * agree by chance.
 */
function _moves_lines(doc: Document, { start, end, text, hand }: Splice, at = offsets(doc.target)): boolean {
  if (end > at.length) return false; // placed in what a splice before it left, which has been asked already
  const [a, b] = [at.unit(start), at.unit(end)];
  const taken = doc.target.slice(a, b);
  if (hasInk(taken)) return !hasInk(text) && _rows(taken).some(([x, y]) => _alone(doc.target, a + x, a + y));
  const [from, to] = _line_at(doc.target, a, b);
  const below = _loose(_cut(doc.tgt, b)[1]);
  if (!_break(text)) return hasInk(text) && (below || !hand) && !hasInk(doc.target.slice(from, to));
  return hasInk(text) ? below || !hand : hasInk(doc.target.slice(from, a)) && hasInk(doc.target.slice(b, to));
}

const _loose = (parts: Parts): boolean => parts.runs.some(run => run.loose);

/** `doc` with translation nobody has given a source paired where its paragraphs answer the waiting ones one to one. */
export function _settled(doc: Document): Document {
  if (doc.held || !_loose(doc.src) || !_loose(doc.tgt)) return doc;
  const { document } = _checked(doc, { exact: true });
  return document.with({ by_line: doc.by_line, held: _loose(document.src) && _loose(document.tgt) });
}

/** Whether one of the next few `pieces` holds `list` itself. */
function _near(pieces: Iterable<Piece>, list: readonly Owner[]): boolean {
  let left = _NEAR;
  for (const p of pieces) {
    if (p.owners === list) return true;
    if (!(left -= 1)) break;
  }
  return false;
}

/**
 * One replacement; `cuts` holds this side's cut lines meanwhile.
 *
 * `mixed` on a translation piece says only that which of several lines are its owner's is unknown: a run writing more
 * than one sets it, and nothing else does (the Windows client, whose selection command reads it, gets it with the file).
 * On the source it marks text that took in words with no owner.
 */
function _splice(
  doc: Document, cuts: _Cuts, side: Side, start: number, end: number, text: string, rewrite?: Rewrite,
): Document {
  const name = side === 'source' ? 'src' : 'tgt';
  const old = doc[side];
  const [head, tail] = _cut(doc[name], start);
  const [deleted, rest] = _cut(tail, end - start);
  const lists = ownerLists(deleted);
  // A list still standing next door keeps all its owners: none to spell out. One list may hold thousands, and a paste
  // rewrites thousands of lines under it.
  const stays = lists.length === 1 && (_near(head.reversed(), lists[0]!) || _near(rest, lists[0]!));
  const lost = new Set<Owner>();
  if (!stays) for (const list of lists) for (const key of list) lost.add(key);
  for (const runs of [head.runs, rest.runs]) {
    for (const run of runs) {
      if (!lost.size) break;
      const { keys } = run;
      if (lost.size < keys.size) {
        for (const key of lost) if (keys.has(key)) lost.delete(key);
      } else for (const key of keys) lost.delete(key);
    }
  }
  // Whose owners, and marks, the new text takes on: the list itself when there is one, so that lines go on sharing it.
  let taken: readonly Owner[] = !rewrite ? [...lost] : lists.length === 1 ? lists[0]! : [...new Set(lists.flat())];
  let mixed = taken.length > 0 && (side === 'source'
    ? [...deleted].some(p => (!p.owners.length || p.mixed) && hasInk(p.text))
    : (rewrite === 'run' && text.split(_NEWLINE).filter(hasInk).length > 1)
      || [...deleted].some(p => p.mixed && hasInk(p.text)));
  // Separate the touched line from untouched pieces on both sides.
  const [left, before_line] = _cut(head, head.size - _line_span(head.reversed()));
  const [after_line, right] = _cut(rest, _line_span(rest));
  const a = left.size, b = end + after_line.size;
  const lhs = [...before_line];
  const rhs = [...after_line];
  const l = lhs.findLast(p => hasInk(p.text)) ?? null;
  const r = rhs.find(p => hasInk(p.text)) ?? null;
  // Translation written where a line of a longer translation stood stays that translation's: without an owner, the next
  // paragraph waiting would take it as its own and never be translated.
  if (side === 'target' && !taken.length && l === null && r === null && hasInk(text)) {
    if (lists.length) { // over whole lines, in one step
      taken = lists.length === 1 ? lists[0]! : [...new Set(lists.flat())];
      mixed ||= [...deleted].some(p => p.mixed && hasInk(p.text));
    } else if (!rewrite && ![...deleted].some(p => hasInk(p.text)) && !BLANK_LINE.test(strip(text))) {
      // On a line emptied before: the records say whose line went. Several paragraphs arriving there are more than that
      // line was.
      const gone = new Set<Owner>();
      for (const [, pieces] of cuts.held.values()) for (const list of ownerLists(pieces)) for (const k of list) gone.add(k);
      const lead = text.slice(0, text.length - lstrip(text).length);
      const tail = text.slice(rstrip(text).length);
      for (const near of [_beside(left.reversed(), lead), _beside(right, tail)]) {
        if (near && !taken.length) taken = near.owners.filter(k => gone.has(k));
      }
    }
    if (taken.length && text.split(_NEWLINE).filter(hasInk).length > 1) mixed = true;
  }
  const added: Piece[] = [];
  const moved: Span[] = [];
  let at = start;
  const lines = text.split(/(\r\n|\r|\n)/);
  let among: ReadonlySet<Owner> | null = null;
  /** `taken` itself for a line that takes nothing from a neighbour. */
  const owned = (more: readonly Owner[]): readonly Owner[] => {
    if (!more.length) return taken;
    if (!taken.length) return more;
    const have = among ??= new Set(taken);
    const fresh = more.filter(key => !have.has(key));
    return fresh.length ? taken.concat(fresh) : taken;
  };
  lines.forEach((line, index) => {
    const here = at;
    at += line.length;
    if (index % 2) {
      added.push(piece(line));
      return;
    }
    if (cuts.has(strip(line))) {
      // A line that was cut earlier arrives as itself; recovery gives it its owners.
      append(added, _pieces(line));
      moved.push([here + line.length - lstrip(line).length, here + rstrip(line).length]);
      return;
    }
    const choices = [added.length ? null : l, index === lines.length - 1 ? r : null].filter(p => p !== null);
    const donor = choices.find(p => !p.owners.length) ?? choices[0] ?? null;
    append(added, _pieces(line, owned(donor?.owners ?? NONE), false, mixed || !!donor?.mixed));
  });
  const combined = lhs.concat(added, rhs);
  const before = lhs.some(p => p.original);
  const after = rhs.some(p => p.original);
  if (lines.length > 1 && before !== after) {
    for (let step = 0; step < combined.length; step += 1) {
      const n = after ? step : combined.length - 1 - step;
      if (_break(combined[n]!.text)) break;
      combined[n] = { ...combined[n]!, owners: NONE, mixed: false };
    }
  }
  // So that a cut line can come back as itself, remember it: each line removed whole by a cut or a paste of cut lines
  // (a rewrite replaces it instead), and each that takes an owner with it.
  const cut = lines.every((line, index) => index % 2 === 1 || !hasInk(line) || cuts.has(strip(line)));
  const stayed = new Set<Owner>();
  if (lost.size) for (const list of ownerLists(combined)) for (const key of list) stayed.add(key);
  const vanished = new Set([...lost].filter(key => !stayed.has(key)));
  const records: Removed[] = [];
  for (const [lo, hi] of _rows(old.slice(a, b))) {
    const whole = cut && start <= a + lo && a + hi <= end;
    if (!whole && !vanished.size) continue;
    const group = [..._cut(_cut(doc[name], a + lo)[1], hi - lo)[0]];
    if (group.some(p => (whole ? p.owners.length > 0 : p.owners.some(key => vanished.has(key))))) {
      const record: Removed = [old.slice(a + lo, a + hi), group];
      records.push(whole ? cutLine(record, side, vanished) : record);
    }
  }
  const written = old.slice(0, start) + text + old.slice(end);
  const parts = left.concat(combined).concat(right);
  const next = doc.with({ [side]: written, [name]: parts });
  // Give cut lines back to lines that read as they did: those touched here, and, for a line just cut, any that was
  // already standing elsewhere.
  cuts.add(records);
  if (cuts.empty) return next;
  const [lo, hi] = [a, b + written.length - old.length];
  let spans = _rows(written.slice(lo, hi)).map(([i, j]): Span => [lo + i, lo + j]);
  if (records.length) {
    const values = new Set(records.map(([value]) => value).filter(value => cuts.has(value)));
    if (!cuts.looked || values.size > 16) { // one pass over the text is then cheaper
      spans = _rows(written);
      cuts.looked = true;
    } else {
      const all = new Map(spans.map(span => [`${span[0]}:${span[1]}`, span]));
      for (const value of values) for (const span of _lines_reading(written, value)) all.set(`${span[0]}:${span[1]}`, span);
      spans = [...all.values()].sort((p, q) => p[0] - q[0] || p[1] - q[1]);
    }
  }
  const arrived = new Set(moved.map(([x, y]) => `${x}:${y}`));
  const patches = _match(written, parts, moved.concat(spans.filter(([x, y]) => !arrived.has(`${x}:${y}`))), cuts, arrived);
  return next.with({ [name]: _bind(parts, patches) });
}

export type Slot = { start: number; end: number; at: number; replace?: [number, number] };
/** A slot with what `land` needs: where the translated part before it ends and the one after it starts, on both sides. */
type InnerSlot = Slot & { before: Span | null; after: Span | null };

/** `kept` is raised by the run, not by `plan`: translation a reopened manuscript already holds, on its first press. */
export type NoticeKind = 'align' | 'mixed' | 'manual' | 'counted' | 'order' | 'rewrite' | 'changed' | 'short' | 'ambiguous' | 'mismatch' | 'blocked' | 'kept';
export type Notice = { kind: NoticeKind; first: number; last: number };

export type DoneRow = {
  start: number; end: number; origin: 'machine' | 'human'; target?: string; baseline?: string; refs?: Ref[];
};

/**
 * A stretch of source with fewer paragraphs of translation than it has: only the person knows which are missing (notice
 * `short`). `paragraphs`: where each of its paragraphs is; `translated`: how many stand on the other side.
 */
export type Short = { paragraphs: Span[]; translated: number };

export type Plan = { document: Document; pending: Slot[]; notices: Notice[]; done: DoneRow[]; short: Short[] };
type InnerPlan = Plan & { pending: InnerSlot[]; lumped?: boolean };

/**
 * How translation nobody has given a source is paired with the paragraphs waiting beside it. As many as those: in order.
 * More: all of it with all of them, or with `exact` not at all. Fewer: not at all, unless it was `typed` (`Document`) or the
 * person said which are `missing`: `count` of them from the paragraph starting at `start`, in the stretch that has it.
 */
export type Rule = { exact?: true; missing?: { start: number; count: number } };

/**
 * What the paragraphs of a `Short` are called: `numbers` from 1 in the whole source, by paragraph, or by line where they are
 * lines of one paragraph.
 */
export function numbered(source: string, { paragraphs }: Short): { unit: 'paragraph' | 'line'; numbers: number[] } {
  const at = offsets(source);
  const starts = _paragraphs(source).map(([a]) => at.point(a));
  const numbers = paragraphs.map(([a]) => bisectRight(starts, a));
  if (numbers.every((number, i) => !i || number > numbers[i - 1]!)) return { unit: 'paragraph', numbers };
  const breaks = Array.from(source.matchAll(_NEWLINE), match => at.point(match.index));
  return { unit: 'line', numbers: paragraphs.map(([a]) => bisect(breaks, a) + 1) };
}

/**
 * `[source, written]` index pairs of a stretch with more paragraphs of source than are `written`, `count` of them missing
 * from the `first` on; null when nobody has said.
 */
function _named(source: number, written: number, first: number, count: number): [number, number][] | null {
  if (first < 0 || first > written) return null;
  const all = source - written;
  count = first === written ? all : Math.min(count, all);
  // With more missing further on, only the paragraph after these is known.
  return Array.from({ length: count === all ? written : first + 1 }, (_, i) => [i < first ? i : i + count, i]);
}

/** Lines, or with a blank line among them the stretches between blank lines. */
function _paragraphs(text: string, blank = BLANK_LINE.test(text)): Span[] {
  if (!blank) return _rows(text);
  return Array.from(text.matchAll(PARAGRAPH), m => [m.index, m.index + m[0].length]);
}

/** Cut a gap of the source and its hand-written translation the same way. `blank`: blank lines part that translation. */
function _paired(gap: string, written: string, blank = BLANK_LINE.test(written)): [Span[], Span[]] {
  if (!BLANK_LINE.test(gap)) return [_rows(gap), _rows(written)];
  const source = _paragraphs(gap);
  if (blank || source.every(([a, b]) => !/[\r\n]/.test(gap.slice(a, b)))) return [source, _paragraphs(written, blank)];
  // Paragraphs of several lines: a translation without a blank line is one of them.
  const rows = _rows(written);
  return [source, rows.length ? [[rows[0]![0], rows.at(-1)![1]]] : []];
}

type _Block = {
  start: number; end: number; keys: Map<Owner, Span>; left: number; right: number;
  changed: boolean; stale: Span | null; others: readonly Span[];
};

const _block = (
  start: number, end: number, keys: Map<Owner, Span>, left = 0, right = 0, changed = false, stale: Span | null = null,
): _Block => ({ start, end, keys, left, right, changed, stale, others: [] });

/** What a text says, spacing and line breaks aside. */
const _words = (text: string): string => text.replace(ALL_WHITE, '');

/** Whether `words` read from `at` on (`step` 1) or up to it (-1). */
function _stands(text: string, at: number, words: string, step: 1 | -1): boolean {
  const back = step < 0 ? 1 : 0;
  for (let i = step > 0 ? 0 : words.length - 1; i >= 0 && i < words.length; i += step) {
    while (at - back >= 0 && at - back < text.length && SPACE.test(text[at - back]!)) at += step;
    if (at - back < 0 || at - back >= text.length || text[at - back] !== words[i]) return false;
    at += step;
  }
  return true;
}

/**
 * `[a, b, owners]` of each stretch of source that no longer says what its translation was written from, in order. Owners
 * whose text interleaves or is shared are one stretch. `translated`: the owners found on the target.
 */
function _changed(
  doc: Document, translated: ReadonlySet<Owner>, srcRanges: readonly [number, number, Piece][] = _ranges(doc.src),
): [number, number, Owner[]][] {
  const lists = new Map<readonly Owner[], number[]>();
  let held: readonly Owner[] | null = null;
  let spans: number[] | null = null;
  for (const [a, b, p] of srcRanges) {
    if (p.owners !== held) {
      held = p.owners;
      if (held.length) {
        spans = lists.get(held) ?? null;
        if (!spans) lists.set(held, spans = []);
      } else spans = null;
    }
    if (spans !== null) spans.push(a, b);
  }
  const s = doc.source;
  // Most owners stand on a single list; keep extras separately to avoid a wrapper array per owner.
  const firstOn = new Map<Owner, number[]>();
  const extraOn = new Map<Owner, number[][]>();
  for (const [owners, stretches] of lists) {
    for (const k of owners) {
      if (!translated.has(k)) continue;
      const first = firstOn.get(k);
      if (!first) firstOn.set(k, stretches);
      else {
        let more = extraOn.get(k);
        if (!more) extraOn.set(k, more = [first]);
        more.push(stretches);
      }
    }
  }
  const read = new Map<number[], string>();
  const odd = new Set<Owner>();
  for (const [k, first] of firstOn) {
    const on = extraOn.get(k);
    let a: number;
    let b: number;
    if (!on && first.length === 2) {
      a = first[0]!;
      b = first[1]!;
      if (b - a === k.source.length && s.startsWith(k.source, a)) continue;
    } else if (!on) {
      a = first[0]!;
      b = first[first.length - 1]!;
    } else {
      a = Infinity;
      b = -Infinity;
      for (const x of on) {
        if (x[0]! < a) a = x[0]!;
        const end = x[x.length - 1]!;
        if (end > b) b = end;
      }
    }
    const listOf = on ?? [first];
    let size = 0;
    for (const x of listOf) {
      let cached = read.get(x);
      if (cached === undefined) {
        let out = '';
        for (let i = 0; i < x.length; i += 2) out += _words(s.slice(x[i]!, x[i + 1]!));
        read.set(x, cached = out);
      }
      size += cached.length;
    }
    const then = _words(k.source);
    if (size === then.length) {
      // One owner's words may be on several lists: joined as they stand.
      let now: string;
      if (!on) now = read.get(first)!;
      else {
        const flat: Span[] = [];
        for (const x of on) for (let i = 0; i < x.length; i += 2) flat.push([x[i]!, x[i + 1]!]);
        flat.sort((p, q) => p[0] - q[0] || p[1] - q[1]);
        now = flat.map(([u, v]) => _words(s.slice(u, v))).join('');
      }
      if (now === then) continue;
      // Whole lines moved elsewhere say what they said.
      const nowLines: string[] = [];
      for (const x of listOf) for (let i = 0; i < x.length; i += 2) nowLines.push(_words(s.slice(x[i]!, x[i + 1]!)));
      nowLines.sort();
      const thenLines = k.source.split(_NEWLINE).map(_words).filter(Boolean).sort();
      if (nowLines.length === thenLines.length && nowLines.every((v, i) => v === thenLines[i])) continue;
    } else if (size < then.length && (_stands(s, a, then, 1) || _stands(s, b, then, -1))) {
      // Another translation took over part of it, which is still beside this one.
      continue;
    }
    odd.add(k);
  }
  if (!odd.size) return [];
  const groups: [number, number, Owner][] = [];
  for (const [k, first] of firstOn) {
    const on = extraOn.get(k);
    if (!on) {
      groups.push([first[0]!, first[first.length - 1]!, k]);
      continue;
    }
    let a = Infinity;
    let b = -Infinity;
    for (const x of on) {
      if (x[0]! < a) a = x[0]!;
      const end = x[x.length - 1]!;
      if (end > b) b = end;
    }
    groups.push([a, b, k]);
  }
  groups.sort((p, q) => p[0] - q[0] || p[1] - q[1]);
  const out: [number, number, Owner[]][] = [];
  let curA = 0;
  let curB = -1;
  let curFirst: Owner | null = null;
  let curRest: Owner[] | null = null;
  let curOdd = false;
  const flush = () => {
    if (!curOdd || !curFirst) return;
    const keys = curRest ?? [curFirst];
    if (!keys.every(k => k.source) || _words(s.slice(curA, curB)) !== keys.map(k => _words(k.source)).join('')) {
      out.push([curA, curB, keys]);
    }
  };
  for (const [a, b, k] of groups) {
    if (curFirst && a < curB) {
      if (b > curB) curB = b;
      if (!curRest) curRest = [curFirst];
      curRest.push(k);
      curOdd ||= odd.has(k);
    } else {
      flush();
      curA = a;
      curB = b;
      curFirst = k;
      curRest = null;
      curOdd = odd.has(k);
    }
  }
  flush();
  return out;
}

/** Whether `a` and `b` share any element, iterating the smaller set. */
function _intersects<T>(a: ReadonlySet<T>, b: ReadonlySet<T>): boolean {
  const [small, big] = a.size <= b.size ? [a, b] : [b, a];
  for (const x of small) if (big.has(x)) return true;
  return false;
}

/** Whether a model wrote all their translation and a person chose none of it. */
const _drafted = (owners: readonly Owner[]): boolean => owners.every(k => k.baseline !== null && !k.unit.human);

/**
 * For each non-overlapping `[a, b)` of source (ascending, UTF-16): the target range translating all and only it, `[]`
 * when it has none, or `null` when `[a, b)` cuts a pair or other text shares that translation. Only blocks holding an
 * owner found in a span are read through.
 */
function _translations_of(doc: Document, spans: readonly Span[]): (Span | [] | null)[] {
  const starts = spans.map(([a]) => a);
  const ends = spans.map(([, b]) => b);
  const wanted = new Set<Owner>();
  let pos = 0;
  for (const run of doc.src.runs) {
    if (bisectRight(ends, pos) < bisect(starts, pos + run.size)) for (const k of run.keys) wanted.add(k);
    pos += run.size;
  }
  const home = new Map<Owner, number>();
  const inside = spans.map(() => new Set<Owner>());
  const doneInside = new Map<readonly Owner[], Set<number>>();
  const doneHome = new Map<readonly Owner[], Set<number>>();
  pos = 0;
  for (const run of doc.src.runs) {
    if (!_intersects(run.keys, wanted)) {
      pos += run.size;
      continue;
    }
    for (const p of run.items) {
      const end = pos + p.text.length;
      const first = bisectRight(ends, pos);
      const last = bisect(starts, end);
      let at = -1;
      if (last - first === 1) {
        const [a, b] = spans[first]!;
        if (!hasInk(p.text.slice(0, Math.max(0, a - pos))) && !hasInk(p.text.slice(b - pos))) at = first;
      }
      if (p.owners.length) {
        for (let i = first; i < last; i += 1) {
          let seen = doneInside.get(p.owners);
          if (!seen) doneInside.set(p.owners, seen = new Set());
          if (!seen.has(i)) {
            seen.add(i);
            for (const k of p.owners) inside[i]!.add(k);
          }
        }
        let seen = doneHome.get(p.owners);
        if (!seen) doneHome.set(p.owners, seen = new Set());
        if (!seen.has(at)) {
          seen.add(at);
          for (const k of p.owners) {
            const held = home.get(k);
            if (held === undefined) home.set(k, at);
            else if (held !== at) home.set(k, -1);
          }
        }
      }
      pos = end;
    }
  }
  const clean = inside.map((keys, i) => {
    for (const k of keys) if (home.get(k) !== i) return false;
    return true;
  });
  // Per span: `[firstCount, lastCount, pieceCount, firstPos, lastEnd]`, avoiding per-piece array allocations.
  const firstCount = new Int32Array(spans.length);
  const lastCount = new Int32Array(spans.length);
  const pieceCount = new Int32Array(spans.length);
  const firstPos = new Int32Array(spans.length);
  const lastEnd = new Int32Array(spans.length);
  const homes = new Map<readonly Owner[], readonly number[]>();
  const sole = new Map<readonly Owner[], Unit | false>();
  const heads = new Map<number, Map<Unit, number>>();
  const beside = new Set<number>();
  const written = _keys(doc.src);
  let count = 0;
  pos = 0;
  for (const run of doc.tgt.runs) {
    if (!_intersects(run.keys, wanted)) {
      if (run.ranges[0].length) count += 1;
      pos += run.size;
      continue;
    }
    for (const p of run.items) {
      const end = pos + p.text.length;
      if (p.text.length && !SPACE.test(p.text[0]!)) {
        let found = homes.get(p.owners);
        if (!found) {
          const set = new Set<number>();
          for (const k of p.owners) if (written.has(k)) set.add(home.get(k) ?? -1);
          homes.set(p.owners, found = [...set]);
        }
        for (let f = 0; f < found.length; f += 1) {
          const i = found[f]!;
          if (i < 0) continue;
          if (found.length !== 1) clean[i] = false;
          if (!pieceCount[i]) {
            firstCount[i] = count;
            firstPos[i] = pos;
          }
          lastCount[i] = count;
          lastEnd[i] = end;
          pieceCount[i] = (pieceCount[i] ?? 0) + 1;
          if (!p.mixed) continue;
          let unit = sole.get(p.owners);
          if (unit === undefined) {
            const units = new Set(p.owners.map(k => k.unit));
            unit = units.size === 1 ? units.values().next().value! : false;
            sole.set(p.owners, unit);
          }
          if (unit) {
            let ofSpan = heads.get(i);
            if (!ofSpan) heads.set(i, ofSpan = new Map());
            let head = ofSpan.get(unit);
            if (head === undefined) ofSpan.set(unit, head = pos);
            if (/[\r\n]/.test(doc.target.slice(head, end))) beside.add(i);
          }
        }
        count += 1;
      }
      pos = end;
    }
  }
  return clean.map((ok, i) => {
    const n = pieceCount[i]!;
    if (!ok || beside.has(i) || (n && lastCount[i]! - firstCount[i]! + 1 !== n)) return null;
    return n ? [firstPos[i]!, lastEnd[i]!] : [];
  });
}

/**
 * The target range (code points) translating all and only `[a, b)` of source, `[]` when it has none, or `null` when
 * `[a, b)` cuts a pair or other text shares that translation.
 */
export function translation_of(doc: Document, a: number, b: number): [number, number] | [] | null {
  const from = offsets(doc.source);
  const found = _translations_of(doc, [[from.unit(a), from.unit(b)]])[0]!;
  if (!found || !found.length) return found;
  const to = offsets(doc.target);
  return [to.point(found[0]), to.point(found[1])];
}

/**
 * `[a, b, owners, [x, y]]` for those of `changed` whose translation still is what a model wrote: only there may a new
 * one be written over it.
 */
function _replaceable(
  doc: Document, changed: readonly [number, number, Owner[]][],
): [number, number, Owner[], Span][] {
  if (!changed.length) return [];
  const spans = _translations_of(doc, changed.map(([a, b]): Span => [a, b]));
  const out: [number, number, Owner[], Span][] = [];
  changed.forEach(([a, b, owners], i) => {
    const span = spans[i];
    if (span && span.length === 2 && _drafted(owners)
        && _words(doc.target.slice(span[0], span[1])) === owners.map(k => _words(k.baseline!)).join('')) {
      out.push([a, b, owners, span]);
    }
  });
  return out;
}

/** Add the owners of a later block; an owner in both now reaches from its first piece to its last. */
function _join(into: Map<Owner, Span>, more: Map<Owner, Span>) {
  for (const [owner, [a, b]] of more) into.set(owner, [into.get(owner)?.[0] ?? a, b]);
}

type Warn = (a: number, b: number, kind: NoticeKind) => void;
type Target = [number, number, boolean];

/** A stretch of translation with no live source: where it is, and whether it was typed. */
type Manual = [number, number, boolean];

function _blocks(
  doc: Document, warn: Warn, replaced: readonly [number, number, Owner[], Span][] = [],
  srcRanges: readonly [number, number, Piece][] = _ranges(doc.src),
): [_Block[], Map<Owner, Target>, Manual[], number[]] {
  const layout = doc.source.replaceAll('\r', '\n');
  const live = _keys(doc.src);
  const targets = new Map<Owner, Target>();
  const manual: Manual[] = [];
  const idle: number[] = []; // where translation without live source starts
  const blocks: _Block[] = [];
  const starts: number[] = [];
  const ends: number[] = [];
  const holders: (readonly Owner[])[] = [];
  const written = _ranges(doc.tgt);
  let disputed = false;
  // Owners whose translation is read again after another's: part of it moved.
  let last: readonly Owner[] = NONE;
  const split = new Set<Owner>();
  // One list on stretch after stretch only reaches further.
  let held: readonly Owner[] = NONE;
  let reach = 0;
  let kept = true;
  const settle = () => {
    for (const key of held) {
      const span = targets.get(key)!;
      span[1] = reach;
      span[2] &&= kept;
    }
  };
  for (const [x, y, p] of written) {
    if (p.mixed && p.owners.every(key => !live.has(key))) {
      disputed = true;
      continue;
    }
    if (!p.owners.length) {
      manual.push([x, y, !p.original]);
      idle.push(x);
      continue;
    }
    starts.push(x);
    ends.push(y);
    holders.push(p.owners);
    if (p.owners === held) {
      reach = y;
      kept &&= p.original;
      continue;
    }
    settle();
    [held, reach, kept] = [p.owners, y, p.original];
    for (const key of p.owners) {
      if (!targets.has(key)) targets.set(key, [x, y, true]);
      else if (!last.includes(key)) split.add(key);
    }
    if (p.owners.some(key => live.has(key))) last = p.owners;
    else idle.push(x);
  }
  settle();
  const revised = new Set<Owner>();
  // Words of the person that read as they did when paired are the translation of a source since deleted, not a new one; with
  // nothing left of that source there is another text, and which translation answers it is asked of the numbers again.
  for (const [key, [x, y, original]] of targets) {
    if (!original && !live.has(key) && (!live.size || _words(doc.target.slice(x, y)) !== _words(key.target))) revised.add(key);
  }
  if (revised.size) {
    for (const [x, y, p] of written) {
      if (!p.mixed && p.owners.every(key => !live.has(key)) && p.owners.some(key => revised.has(key))) manual.push([x, y, !p.original]);
    }
    manual.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  }
  let high = -1;
  const seen = new Set<Owner>();
  let before = new Map<Owner, Span>();
  let redoIndex = 0;
  // As above: the list of the stretch before, and where it now ends.
  let above: readonly Owner[] | null = null;
  let further: number | null = null;
  const stretch = () => {
    if (further === null) return;
    const spans = blocks.at(-1)!.keys;
    for (const key of before.keys()) spans.set(key, [spans.get(key)![0], further]);
    further = null;
  };
  for (const [a, b, p] of srcRanges) {
    while (redoIndex < replaced.length && a >= replaced[redoIndex]![1]) redoIndex += 1;
    const redo = redoIndex < replaced.length ? replaced[redoIndex]! : null;
    if (redo && a >= redo[0]) {
      const [lo, hi, owners, over] = redo;
      if (blocks.at(-1)?.stale !== over) {
        stretch();
        above = null;
        before = new Map();
        for (const k of owners) seen.add(k);
        high = Math.max(high, over[0]);
        blocks.push(_block(lo, hi, new Map(owners.map(k => [k, [lo, hi] as Span])), over[0], over[1], true, over));
      }
      continue;
    }
    const again = p.owners === above;
    if (!again) stretch();
    let keys = before;
    if (!again) {
      keys = new Map();
      for (const key of p.owners) if (targets.has(key)) keys.set(key, [a, b]);
    }
    above = keys.size ? p.owners : null; // a stretch without keys ends the run of one list
    let prev = blocks.at(-1) ?? null;
    if (!keys.size) {
      const ambiguous = disputed && p.mixed;
      if (!prev || prev.keys.size || (prev.changed !== ambiguous && _break(doc.source.slice(prev.end, a)))) {
        prev = _block(a, b, new Map());
        blocks.push(prev);
      }
      prev.end = b;
      prev.changed ||= ambiguous;
      continue;
    }
    let changed = !p.original || p.mixed;
    for (const key of again ? NONE : keys.keys()) {
      const [from] = targets.get(key)!;
      if (!seen.has(key)) {
        if (from < high || split.has(key)) {
          warn(a, b, 'order');
          changed = true;
        }
        high = Math.max(high, from);
        seen.add(key);
      } else if (from < high && !before.has(key)) {
        // The same owner again, after one translated further down.
        warn(a, b, 'order');
        changed = true;
      }
    }
    before = keys;
    if (p.mixed) warn(a, b, 'mixed');
    if (again) {
      prev!.end = further = b;
      prev!.changed ||= changed;
      continue;
    }
    const key = keys.keys().next().value!;
    let [x, y] = targets.get(key)!;
    if (keys.size > 1) {
      for (const other of keys.keys()) {
        x = Math.min(x, targets.get(other)![0]);
        y = Math.max(y, targets.get(other)![1]);
      }
    }
    if (prev && prev.keys.size && !prev.stale && (key.unit === prev.keys.keys().next().value!.unit || (x < prev.right && y > prev.left)
        || (x >= prev.right && layout.slice(prev.end, a).includes('\n') && !_break(doc.target.slice(prev.right, x))))) {
      prev.end = b;
      prev.left = Math.min(x, prev.left);
      prev.right = Math.max(y, prev.right);
      _join(prev.keys, keys);
      prev.changed ||= changed;
    } else {
      blocks.push(_block(a, b, keys, x, y, changed));
    }
  }
  stretch();
  // A single translation spanning a gap belongs to its first block.
  for (let i = 1; i < blocks.length - 1; i += 1) {
    if (blocks[i]!.keys.size) continue;
    const beforeBlock = blocks[i - 1]!;
    const afterBlock = blocks[i + 1]!;
    if (beforeBlock.right === afterBlock.left && layout.slice(beforeBlock.end, afterBlock.start).includes('\n')
        && !(beforeBlock.stale || afterBlock.stale)) {
      beforeBlock.right = afterBlock.right;
      beforeBlock.changed = true;
      _join(beforeBlock.keys, afterBlock.keys);
    }
  }
  _find_others(blocks, starts, ends, holders, live);
  return [blocks, targets, manual, idle];
}

/** A block's translation runs from the first to the last word of its owners'. Note what lies between that translates live source of other blocks. */
function _find_others(
  blocks: readonly _Block[], starts: readonly number[], ends: readonly number[],
  holders: readonly (readonly Owner[])[], live: ReadonlySet<Owner>,
): void {
  const other = new Map<readonly Owner[], boolean>();
  for (const block of blocks) {
    if (!block.keys.size || block.stale) continue;
    const first = bisect(starts, block.left);
    // In the usual case the block's translation is one range: nothing lies between its ends.
    if (first + 1 >= starts.length || starts[first + 1]! >= block.right) continue;
    const others: Span[] = [];
    other.clear();
    const stop = bisect(starts, block.right);
    for (let i = first; i < stop; i += 1) {
      const owners = holders[i]!;
      let found = other.get(owners);
      if (found === undefined) {
        found = owners.every(k => !block.keys.has(k)) && owners.some(k => live.has(k));
        other.set(owners, found);
      }
      if (found) others.push([starts[i]!, ends[i]!]);
    }
    if (others.length) block.others = others;
  }
}

/**
 * `[left, right)` of `t` less the other blocks' stretches. Of the blanks around and between those taken out together one
 * run stays: the first that breaks the line, else the first there is.
 */
function _own_text(t: string, block: _Block): string {
  if (!block.others.length) return t.slice(block.left, block.right);
  const parts: string[] = [];
  let before = '';
  let pos = block.left;
  for (const [x, y] of [...block.others, [block.right, block.right] as Span]) {
    const chunk = t.slice(pos, x);
    pos = y;
    const words = strip(chunk);
    const head = chunk.slice(0, chunk.length - lstrip(chunk).length);
    if (head && (!before || (/[\r\n]/.test(head) && !/[\r\n]/.test(before)))) before = head;
    if (words) {
      if (parts.length) parts.push(before);
      parts.push(words);
      before = chunk.slice(rstrip(chunk).length);
    }
  }
  return parts.join('');
}

/** Lines `[first, last)` of `then` that `now` no longer says. */
function _differing(nowText: string, thenText: string): [number, number] {
  const now = _rows(nowText).map(([a, b]) => _words(nowText.slice(a, b)));
  const then = _rows(thenText).map(([a, b]) => _words(thenText.slice(a, b)));
  let head = 0;
  let tail = 0;
  const limit = Math.min(now.length, then.length);
  while (head < limit && now[head] === then[head]) head += 1;
  while (tail < limit - head && now[now.length - 1 - tail] === then[then.length - 1 - tail]) tail += 1;
  return [head, then.length - tail];
}

/** Whether only blanks share the lines of `s[a:b]`. Looks no further than them: it is asked for every changed row. */
function _alone(s: string, a: number, b: number): boolean {
  while (a && SPACE.test(s[a - 1]!) && !/[\r\n]/.test(s[a - 1]!)) a -= 1;
  while (b < s.length && SPACE.test(s[b]!) && !/[\r\n]/.test(s[b]!)) b += 1;
  return (!a || /[\r\n]/.test(s[a - 1]!)) && (b === s.length || /[\r\n]/.test(s[b]!));
}

/** What a machine wrote for the lines of `block`. */
function _drafts(block: _Block, s: string): string {
  let base = '';
  let stop: number | null = null;
  for (const [key, [start, end]] of block.keys) {
    if (key.baseline === null) continue;
    const gap: string | null = stop !== null && start >= stop ? s.slice(stop, start) : null;
    base += (stop === null ? '' : gap !== null && !hasInk(gap) ? gap : '\n') + key.baseline;
    stop = end;
  }
  return base;
}

function _done(
  block: _Block, targets: Map<Owner, Target>, s: string, t: string, warn: Warn, floor: number,
): DoneRow {
  let { start: a, end: b } = block;
  const keys = [...block.keys.keys()];
  const first = keys[0]!;
  const unit = first.unit;
  const raw = unit.source;
  const lo = a - (raw.length - lstrip(raw).length);
  if (lo >= floor && strip(raw) === s.slice(a, b) && s.startsWith(raw, lo)) [a, b] = [lo, lo + raw.length];
  const text = _own_text(t, block);
  const full = s.slice(a, b) === raw;
  const row: DoneRow = { start: a, end: b, origin: 'machine', target: text };
  if (full && !block.changed && !unit.human && text === strip(unit.target)
      && keys.every(key => targets.get(key)![2] && key.unit === unit)) {
    if (unit.refs.length) row.refs = [...unit.refs];
    return row;
  }
  const units = [...new Set(keys.map(key => key.unit))];
  const rows = _rows(s.slice(a, b));
  const counts = [rows.length, _rows(text).length];
  if ((counts[0] !== unit.lines[0] || counts[1] !== unit.lines[1])
      && (counts[0] !== counts[1] || unit.lines[0] !== unit.lines[1])) {
    // Lines only split or run together, every word kept, differ in nothing.
    const same = _words(s.slice(a, b)) === units.map(u => _words(u.source)).join('');
    if (!(same && _words(text) === units.map(u => _words(u.target)).join(''))) {
      // Each line had its own translation: name those whose translation differs.
      if (same && units.length === 1 && unit.lines[0] === rows.length && unit.lines[1] === rows.length) {
        const [firstLine, rawLast] = _differing(text, unit.target);
        const lastLine = Math.min(Math.max(rawLast, firstLine + 1), rows.length);
        warn(a + rows[Math.min(firstLine, rows.length - 1)]![0], a + rows[lastLine - 1]![1], 'mismatch');
      } else {
        warn(a, b, 'mismatch');
      }
    }
  }
  // The whole unit is still here, its source rewritten or not. A row sharing a source line may be only a part of its
  // unit, so units run together on one line are compared only while their source is unchanged.
  const whole = full || (units.length === 1 && keys.length === unit.lines[0] && _alone(s, a, b));
  const edited = keys.some(key => !targets.get(key)![2]) || (whole && text !== strip(unit.target));
  if (edited || units.length > 1 || units.some(u => u.human)) {
    row.origin = 'human';
    const base = (units.length === 1 && whole && unit.baseline) || _drafts(block, s);
    if (base) row.baseline = base;
  }
  const refs = new Map<string, Ref>();
  for (const item of units) {
    for (const ref of item.refs) refs.set(JSON.stringify([ref.kind, ref.source, ref.target]), ref);
  }
  if (refs.size) row.refs = [...refs.values()];
  return row;
}

const _newlines = (text: string): string[] => text.match(_NEWLINE) ?? [];

function _break(text: string, fallback = ''): string {
  return /(\r\n|\r|\n)\1?/.exec(text)?.[0] ?? fallback;
}

/** What a press would do. `rule`: what is known beyond the texts. */
export function plan(doc: Document, rule: Rule = PRESS): Plan {
  const from = offsets(doc.source);
  const { missing } = rule;
  const result = _checked(doc, missing ? { ...rule, missing: { ...missing, start: from.unit(missing.start) } } : rule);
  const to = offsets(result.document.target);
  return {
    document: result.document.counted.size ? result.document.with({ counted: NOBODY }) : result.document,
    pending: result.pending.map(slot => ({
      start: from.point(slot.start),
      end: from.point(slot.end),
      at: to.point(slot.at),
      ...(slot.replace ? { replace: [to.point(slot.replace[0]), to.point(slot.replace[1])] as [number, number] } : {}),
    })),
    notices: result.notices,
    done: result.done.map(row => ({ ...row, start: from.point(row.start), end: from.point(row.end) })),
    short: result.short.map(({ paragraphs, translated }) => (
      { paragraphs: paragraphs.map(([a, b]): Span => [from.point(a), from.point(b)]), translated })),
  };
}

const PRESS: Rule = {};
/** The last document read: the page asks after every edit what a press would do, and the next edit asks the same. */
let pressed: { doc: Document; plan: InnerPlan } | null = null;

function _checked(doc: Document, rule: Rule = PRESS): InnerPlan {
  if (pressed?.doc !== doc) pressed = { doc, plan: _sound(doc, PRESS) };
  const result = pressed.plan;
  // Any other rule differs only where a press pairs more with fewer, or leaves fewer unpaired.
  return (rule.exact ? result.lumped : result.short.length > 0 && rule !== PRESS) ? _sound(doc, rule) : result;
}

function _sound(doc: Document, rule: Rule): InnerPlan {
  const result = _plan(doc, rule);
  const ranges = [...result.done, ...result.pending].sort((a, b) => a.start - b.start || a.end - b.end);
  let end = 0;
  for (const range of ranges) {
    if (!(end <= range.start && range.start < range.end && range.end <= doc.source.length)) {
      // A rule left a gap in the model: call no model and ask the user to look.
      return { document: doc, pending: [], notices: [{ kind: 'align', first: 1, last: doc.source.split('\n').length }], done: [], short: [] };
    }
    end = range.end;
  }
  return result;
}

function _plan(given: Document, rule: Rule): InnerPlan {
  const s = given.source;
  const t = given.target;
  let doc = given;
  if (doc.uncertain) {
    doc = Document.reopen(s, t);
    doc = doc.with({ tgt: Parts.of(_standing(given.tgt, [...doc.tgt])) });
    if (doc.uncertain) {
      return { document: doc, pending: [], notices: [{ kind: 'align', first: 1, last: s.split('\n').length }], done: [], short: [] };
    }
    // Edits brought the numbers here.
    doc = doc.with({ chance: true, counted: new Set([..._keys(doc.src)].map(key => key.unit)) });
  }
  let notices: Notice[] = [];
  const pending: InnerSlot[] = [];
  const done: DoneRow[] = [];
  const short: Short[] = [];
  let lumped = false;
  const taken: Parameters<Warn>[] = []; // what is said of the translation paired here
  const counted = new Set(doc.counted);
  const told = new Set<number>();
  let breaks: number[] | null = null;
  const warn: Warn = (a, b, kind) => {
    breaks ??= Array.from(s.matchAll(_NEWLINE), m => m.index);
    let first = bisect(breaks, a) + 1;
    if ((kind === 'rewrite' || kind === 'changed') && notices.at(-1)?.kind === kind && notices.at(-1)!.last + 1 === first) {
      first = notices.pop()!.first;
    }
    notices.push({ kind, first, last: bisect(breaks, Math.max(a, b - 1)) + 1 });
  };

  const srcRanges = _ranges(doc.src);
  const changed = _changed(doc, _keys(doc.tgt), srcRanges);
  const replaced = _replaceable(doc, changed);
  const [blocks, targets, manual, idle] = _blocks(doc, warn, replaced, srcRanges);
  const redone = new Set(replaced.map(([a]) => a));
  for (const [a, b] of changed) warn(a, b, redone.has(a) ? 'changed' : 'rewrite');
  const used = new Set<Owner>();
  const patches: Patch[] = [];
  const translations: Patch[] = [];
  const starts = manual.map(([x]) => x);
  const blank = manual.length > 0 && BLANK_LINE.test(t);
  for (let i = 0; i < blocks.length; i += 1) {
    const block = blocks[i]!;
    const { start: a, end: b } = block;
    const prev = i ? blocks[i - 1]! : null;
    const nxt = blocks[i + 1] ?? null;
    const opening = () => {
      if (!prev) return 0;
      const line = Math.max(rfind(s, '\n', a), rfind(s, '\r', a)) + 1;
      return Math.max(line, done.length ? done.at(-1)!.end : prev.end, pending.length ? pending.at(-1)!.end : 0);
    };
    if (block.stale) {
      for (const key of block.keys.keys()) used.add(key);
      pending.push({
        start: opening(),
        end: nxt ? b : s.length,
        at: block.stale[0],
        before: prev ? [prev.end, prev.right] : null,
        after: nxt ? [nxt.start, nxt.left] : null,
        replace: block.stale,
      });
      continue;
    }
    if (block.keys.size) {
      if ([...block.keys.keys()].every(key => !used.has(key))) {
        done.push(_done(block, targets, s, t, warn, Math.max(done.at(-1)?.end ?? 0, pending.at(-1)?.end ?? 0)));
        for (const key of block.keys.keys()) used.add(key);
        if (counted.size && [...block.keys.keys()].some(key => counted.has(key.unit))) warn(a, b, 'counted');
      } else done.push({ start: a, end: b, origin: 'machine' });
      continue;
    }
    if (block.changed) {
      warn(a, b, 'ambiguous');
      continue;
    }
    const lo = prev ? prev.right : 0;
    const hi = nxt ? nxt.left : t.length;
    if (lo > hi || (prev && nxt && _break(s.slice(prev.end, nxt.start)) && !_break(t.slice(lo, hi)))) {
      warn(a, b, 'blocked');
      continue;
    }
    const fills = manual.slice(bisect(starts, lo), bisect(starts, hi));
    if (fills.length) {
      for (const [l] of fills) told.add(l);
      const x = fills[0]![0];
      const y = fills.at(-1)![1];
      const [source, written] = _paired(s.slice(a, b), t.slice(x, y), blank);
      if (fills.some(([l], index) => index > 0 && hasInk(t.slice(fills[index - 1]![1], l)))) {
        warn(a, b, 'ambiguous');
        continue;
      }
      let rows: (readonly [Span, Span])[];
      if (written.length === source.length) rows = source.map((span, index) => [span, written[index]!]);
      else if (written.length > source.length) {
        if (rule.exact) continue;
        lumped = true;
        rows = [[[0, b - a], [0, y - x]]];
      } else {
        const { missing } = rule;
        const first = doc.typed && !doc.held && !_skipped(doc, a, b, prev, x) ? written.length
          : source.findIndex(([u]) => a + u === missing?.start);
        const named = _named(source.length, written.length, first, missing?.count ?? 0);
        if (!named) {
          warn(a, b, 'short');
          short.push({ paragraphs: source.map(([u, v]): Span => [a + u, a + v]), translated: written.length });
          continue;
        }
        rows = named.map(([from, to]) => [source[from]!, written[to]!]);
      }
      let next = 0;
      for (const [[u, v], [l, r]] of rows) {
        while (next < fills.length && fills[next]![1] <= x + l) next += 1;
        let typed = false;
        for (let i = next; !typed && i < fills.length && fills[i]![0] < x + r; i += 1) typed = fills[i]![2];
        const [first, second] = _pair(s.slice(a + u, a + v), t.slice(x + l, x + r), null, [], typed, typed);
        patches.push([a + u, a + v, first]);
        translations.push([x + l, x + r, second]);
        if (doc.chance && written.length === source.length) for (const key of ownerLists(first).flat()) counted.add(key.unit);
        else taken.push([a + u, a + v, 'manual']);
      }
      if (written.length > source.length) taken.push([a, b, 'mismatch']);
      continue;
    }
    let at = nxt ? Math.max(lo, rfind(t, '\n', hi) + 1, rfind(t, '\r', hi) + 1) : hi;
    if (!hasInk(t.slice(lo, hi)) && nxt && _break(s.slice(b, nxt.start))) {
      const sep = _break(s.slice(b, nxt.start));
      if (t.slice(lo, at).endsWith(sep) && (!prev || _break(t.slice(lo, at - sep.length)))) at -= sep.length;
    } else if (hasInk(t.slice(at, hi))) at = hi;
    pending.push({
      start: opening(),
      end: nxt ? b : s.length,
      at,
      before: prev ? [prev.end, prev.right] : null,
      after: nxt ? [nxt.start, nxt.left] : null,
    });
  }
  // Lines already called rewritten need no second sentence about their counts.
  const covered = notices.filter(n => n.kind === 'rewrite' || n.kind === 'changed')
    .map((n): Span => [n.first, n.last]).sort((p, q) => p[0] - q[0] || p[1] - q[1]);
  const firsts = covered.map(([first]) => first);
  notices = notices.filter(n => {
    if (n.kind !== 'mismatch') return true;
    const i = bisect(firsts, n.last + 1) - 1;
    return !(i >= 0 && n.first <= covered[i]![1]);
  });
  if (patches.length) {
    const spans = translations.map(([a, b]): Span => [a, b]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    if (spans.some(([start], index) => index > 0 && spans[index - 1]![1] > start)) {
      warn(0, s.length, 'ambiguous');
      return { document: doc, pending: [], notices, done, short };
    }
    const paired = doc.with({ src: _bind(doc.src, patches), tgt: _bind(doc.tgt, translations), typed: false, counted });
    notices = [];
    for (const said of taken) warn(...said);
    const result = _checked(paired, rule);
    return { ...result, notices: notices.concat(result.notices), lumped: lumped || !!result.lumped };
  }
  // Translation no source here is waiting for, or whose source went, still stands in the box.
  const owned = blocks.filter(block => block.keys.size > 0);
  const rights = owned.map(block => block.right);
  let near: _Block | undefined;
  for (const x of idle) {
    if (told.has(x)) continue;
    const beside = owned[Math.max(bisectRight(rights, x) - 1, 0)];
    if (beside && beside !== near) warn(beside.start, beside.end, 'mismatch');
    near = beside;
  }
  // Said once: the adopted document no longer carries it.
  if (doc.by_line) return { document: doc.with({ by_line: false }), pending, notices: notices.concat(_kept(s, done, pending)), done, short };
  return { document: doc, pending, notices, done, short };
}

/**
 * Whether translation written at `x` for the source `a:b` leaves lines above it empty whose translation was taken out: it
 * may be for any of them.
 */
const _skipped = (doc: Document, a: number, b: number, prev: _Block | null, x: number): boolean => (
  _newlines(doc.target.slice(prev?.right ?? 0, x)).length > _newlines(doc.source.slice(prev?.end ?? 0, a)).length
  && [..._cut(_cut(doc.src, a)[1], b - a)[0]].some(p => p.owners.length > 0));

/** One notice for each stretch of lines that stays as already translated. The ranges count as `source` is indexed. */
function _kept(source: string, done: readonly Range_[], pending: readonly Range_[]): Notice[] {
  const breaks = Array.from(source.matchAll(_NEWLINE), match => match.index);
  const rows = [...done.map(row => [row.start, row.end, 1]), ...pending.map(slot => [slot.start, slot.end, 0])] as
    [number, number, number][];
  const stretches: Notice[] = [];
  let open = false;
  for (const [a, b, kept] of rows.sort((x, y) => x[0] - y[0] || x[1] - y[1] || x[2] - y[2])) {
    if (kept) {
      const last = bisect(breaks, b - 1) + 1;
      if (open) stretches.at(-1)!.last = last;
      else stretches.push({ kind: 'kept', first: bisect(breaks, a) + 1, last });
    }
    open = !!kept;
  }
  return stretches;
}

export function kept_notices(source: string, { done, pending }: Plan): Notice[] {
  const at = offsets(source);
  const units = ({ start, end }: Range_) => ({ start: at.unit(start), end: at.unit(end) });
  return _kept(source, done.map(units), pending.map(units));
}

/** Whether some of the source sent with `request` now stands in a stretch that is asked about: its translation has no place. */
export function asked(doc: Document, request: unknown): boolean {
  return _checked(doc).short.some(({ paragraphs }) => {
    const [from, to] = [paragraphs[0]![0], paragraphs.at(-1)![1]];
    return [..._cut(_cut(doc.src, from)[1], to - from)[0]].some(p => p.request === request);
  });
}

/** The planned document with each pending range marked, so that edits carry where it has gone. */
export function mark(result: Plan, request: unknown): Document {
  if (request === null || request === undefined) throw new Error('missing request identity');
  const at = offsets(result.document.source);
  const slots = result.pending.map((slot): Span => [at.unit(slot.start), at.unit(slot.end)]);
  let i = 0;
  let pos = 0;
  const runs: _Run[] = [];
  for (const run of result.document.src.runs) {
    while (i < slots.length && slots[i]![1] <= pos) i += 1;
    if (i === slots.length || slots[i]![0] >= pos + run.size) {
      runs.push(run);
      pos += run.size;
      continue;
    }
    const items: Piece[] = [];
    for (let part of run.items) {
      while (i < slots.length && pos >= slots[i]![1]) i += 1;
      const slot = i < slots.length ? slots[i]! : null;
      if (slot && pos < slot[0] && slot[0] < pos + part.text.length) {
        // An indent can straddle the start of a slot; only its second half belongs to it.
        const [head, [rest]] = _split([part], slot[0] - pos);
        append(items, head);
        part = rest!;
        pos = slot[0];
      }
      items.push(slot && slot[0] <= pos && pos < slot[1] ? { ...part, request, offset: pos } : part);
      pos += part.text.length;
    }
    runs.push(new _Run(items));
  }
  return result.document.with({ src: new Parts(runs) });
}

/** Write one checked reply for `start:end` of `sent`, if that text and its place are still as they were. */
export function land(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number, text: string, refs: readonly Ref[] = [],
): Document | null {
  return land_over(doc, request, sent, start, end, text, refs)?.document ?? null;
}

/** Live source and pre-write target coordinates in Unicode scalars, as in Windows. */
type Landing = {
  document: Document; source: Span; at: number; over: Span | null; prefix: string; suffix: string; written: string;
};

export function land_over(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number, text: string, refs: readonly Ref[] = [],
): Landing | null {
  const from = typeof sent === 'string' ? offsets(sent) : sent;
  if (request === null || request === undefined || !(0 <= start && start < end && end <= from.length)) return null;
  const first = from.unit(start);
  const last = from.unit(end);
  let pos = 0;
  let offset = first;
  let a = 0;
  blocks: for (const block of doc.src.runs) {
    if (offset === first && block.requestEnd <= first) {
      pos += block.size;
      continue;
    }
    for (const part of block.items) {
      if (offset === first) {
        if (part.request === request && part.offset <= first && first < part.offset + part.text.length) {
          a = pos + first - part.offset;
          offset = part.offset + part.text.length;
        }
      } else {
        if (part.request !== request || part.offset !== offset) return null;
        offset += part.text.length;
      }
      if (offset >= last) break blocks;
      pos += part.text.length;
    }
  }
  if (offset < last) return null;
  const b = a + last - first;
  if (doc.source.slice(a, b) !== from.text.slice(first, last) || !hasInk(doc.source.slice(a, b))) return null;
  for (const slot of _checked(doc).pending) {
    if (!(slot.start <= a && a < b && b <= slot.end) || !hasInk(text)) continue;
    const live = doc.source === from.text ? from : offsets(doc.source);
    const sourceSpan: Span = [live.point(a), live.point(b)];
    const to = offsets(doc.target);
    if (slot.replace) {
      const at = to.point(slot.replace[0]);
      const document = _replace_pair(doc, a, b, slot.replace[0], slot.replace[1], text, refs, false);
      const tail = doc.target.length - slot.replace[1];
      return {
        document, written: document.target.slice(slot.replace[0], document.target.length - tail),
        source: sourceSpan, at, over: [at, to.point(slot.replace[1])], prefix: '', suffix: '',
      };
    }
    const raw = doc.source.slice(a, b);
    let x = slot.at;
    const before = slot.before ? doc.source.slice(slot.before[0], a) : '';
    const after = slot.after ? doc.source.slice(b, slot.after[0]) : '';
    const continuation = !!slot.before && !_break(before);
    if (continuation) x = slot.before![1];
    let prefix = raw.slice(0, raw.length - lstrip(raw).length);
    let suffix = raw.slice(rstrip(raw).length);
    const left = doc.target.slice(Math.max(rfind(doc.target, '\n', x), rfind(doc.target, '\r', x)) + 1, x);
    const right = doc.target.slice(x).split(/[\r\n]/, 1)[0]!;
    if (hasInk(left) && !continuation && !_break(prefix)) prefix = _break(before, '\n') + prefix;
    if (hasInk(right) && !_break(suffix) && (!slot.after || _break(after))) suffix += _break(after, '\n');
    if (suffix && doc.target.startsWith(suffix, x)) suffix = '';
    // An empty line at the landing spot is not yet a paragraph break: add what the source has there and the translation lacks.
    if (slot.before && !continuation) {
      const gap = doc.source.slice(slot.before[0], a + raw.length - lstrip(raw).length);
      const have = _newlines(doc.target.slice(slot.before[1], x) + prefix);
      prefix = _newlines(gap.slice(rstrip(gap).length)).slice(have.length, 2).join('') + prefix;
    }
    if (slot.after) {
      const gap = doc.source.slice(a + rstrip(raw).length, slot.after[0]);
      const have = _newlines(suffix + doc.target.slice(x, slot.after[1]));
      suffix += _newlines(gap.slice(0, gap.length - lstrip(gap).length)).slice(have.length, 2).join('');
    }
    let spaced = text.startsWith(' '); // Core's, on a continuation
    const core = spaced ? text.slice(1) : text;
    let rest = right;
    // A space in the source, in the translation so far (the unit before, or one since removed) or from Core makes this a
    // spaced seam.
    if (continuation && hasInk(left) && !_break(prefix)) {
      spaced ||= !!prefix || SPACE.test(left.slice(-1)) || SPACE.test(rest.slice(0, 1))
        || SPACE.test(doc.source.slice(Math.max(a - 1, 0), a + 1));
      prefix = spaced ? _seam(rstrip(left), core) : '';
      if (prefix && SPACE.test(left.slice(-1))) prefix = '';
      // A space already there is the following translation's first.
      else if (prefix && SPACE.test(rest.slice(0, 1)) && (!hasInk(rest) || SPACE.test(rest.slice(1, 2)))) {
        [x, prefix, rest] = [x + 1, '', rest.slice(1)];
      }
    }
    if (hasInk(rest) && !_break(suffix)) {
      spaced = !!suffix || SPACE.test(doc.source.slice(b - 1, b + 1));
      suffix = spaced && !SPACE.test(rest.slice(0, 1)) ? _seam(core, rest) : '';
    }
    const [source, written] = _pair(raw, core, null, refs, false, false, true);
    const added = _pieces(prefix).concat(written, _pieces(suffix));
    const document = doc.with({
      src: _bind(doc.src, [[a, b, source]]),
      target: doc.target.slice(0, x) + prefix + core + suffix + doc.target.slice(x),
      tgt: _bind(doc.tgt, [[x, x, added]]),
    });
    return { document, source: sourceSpan, at: to.point(x), over: null, prefix, suffix, written: prefix + core + suffix };
  }
  return null;
}

/**
 * What a space at the seam of two translations on one line becomes: one where a character beside it is ASCII, nothing
 * between two that are not. A seam without one anywhere, a word cut in two, gets none.
 */
const _seam = (before: string, after: string): string => (
  before.charCodeAt(before.length - 1) < 128 || after.charCodeAt(0) < 128 ? ' ' : '');

/**
 * Core starts the translation of a continuation on one line with a space. It separates the two and is no part of the
 * translation: the seam decides, and none is written where nothing or whitespace already stands `before`.
 */
export function spacing(before: string, text: string): [string, string] {
  if (!text.startsWith(' ')) return ['', text];
  const core = text.slice(1);
  return [!before || !hasInk(before) ? '' : _seam(before, core), core];
}

function _replace_pair(
  doc: Document, start: number, end: number, left: number, right: number, text: string, refs: readonly Ref[], human: boolean,
): Document {
  const [lead, core] = spacing(doc.target.slice(Math.max(left - 1, 0), left), text);
  const [source, written] = _pair(doc.source.slice(start, end), core, null, refs, human, false, !human);
  return doc.with({
    src: _bind(doc.src, [[start, end, source]]),
    target: doc.target.slice(0, left) + lead + core + doc.target.slice(right),
    tgt: _bind(doc.tgt, [[left, right, _pieces(lead).concat(written)]]),
  });
}

/**
 * Write `text` over `x:y` of the translation as the translation of `a:b` of the source: a segment translated again, or
 * one a person chose from memory or the panel (`human`).
 */
export function replace_pair(
  doc: Document, a: number, b: number, x: number, y: number, text: string, refs: readonly Ref[] = [], human = false,
): Document {
  const from = offsets(doc.source);
  const to = offsets(doc.target);
  return _replace_pair(doc, from.unit(a), from.unit(b), to.unit(x), to.unit(y), text, refs, human);
}

function trim(text: string, a: number, b: number): Span {
  const cut = text.slice(a, b);
  return [b - lstrip(cut).length, a + rstrip(cut).length];
}

/** A positional proposal only. Do not create owners just to recover the ranges. */
export function paragraphPairs(doc: Document) {
  const [src, tgt] = _paired(doc.source, doc.target);
  if (src.length !== tgt.length) return [];
  const range = (text: string) => {
    const at = offsets(text);
    return (span: Span) => {
      const [a, b] = trim(text, ...span);
      return { start: at.point(a), end: at.point(b) };
    };
  };
  const source = range(doc.source);
  const target = range(doc.target);
  return src.map((span, i) => ({ source: source(span), target: target(tgt[i]!) }));
}

/**
 * Apply a hand-made alignment: rebuild only the pairs that differ from what the document holds. No text changes, and
 * neither does where the words came from.
 */
export function realign(doc: Document, alignments: readonly AlignmentRow[], automatic = false): Document {
  const from = offsets(doc.source);
  const to = offsets(doc.target);
  const key = (a: number, b: number, x: number, y: number) => `${trim(doc.source, a, b)};${trim(doc.target, x, y)}`;
  const quiet: Warn = () => {};
  const ranges = _ranges(doc.src);
  const [blocks, targets] = _blocks(doc, quiet, [], ranges);
  // An inferred 1:1 reset would call every paragraph complete, even a rewrite
  // whose old translation still stands. Only a person may make that decision.
  if (automatic && !doc.uncertain && (blocks.some(block => !block.keys.size)
    || _changed(doc, _keys(doc.tgt), ranges).length)) return doc;
  const old = blocks.filter(block => block.keys.size)
    .map(block => [block, _done(block, targets, doc.source, doc.target, quiet, 0)] as const);
  const pairs = blocks.filter(block => block.keys.size).map(block => [block.start, block.end, block.left, block.right] as const);
  const held = new Set(pairs.map(p => key(...p)));
  // A paragraph over neighbouring pairs whose lines go one to one says nothing more: where each begins and ends, by
  // which run of neighbours it is in.
  const begins = new Map<string, number>();
  const ends = new Map<string, number>();
  let run = 0;
  let prev: [number, number] | null = null;
  for (const [a, b, x, y] of pairs) {
    if (_rows(doc.source.slice(a, b)).length !== _rows(doc.target.slice(x, y)).length) { prev = null; continue; }
    const gaps: [string, string] | null = prev && x >= prev[1] ? [doc.source.slice(prev[0], a), doc.target.slice(prev[1], x)] : null;
    // Blank between them, and both sides go on to a new line or neither does.
    if (!gaps || hasInk(gaps[0] + gaps[1]) || /[\r\n]/.test(gaps[0]) !== /[\r\n]/.test(gaps[1])) run += 1;
    const [c, d] = trim(doc.source, a, b);
    const [e, f] = trim(doc.target, x, y);
    begins.set(`${c},${e}`, run);
    ends.set(`${d},${f}`, run);
    prev = [b, y];
  }
  const hand = _ranges(doc.tgt).filter(([, , p]) => !p.original);
  let now = doc;
  for (const row of _spans(doc.source, doc.target, alignments)) {
    const [a, b] = trim(doc.source, from.unit(row[0]), from.unit(row[1]));
    const [x, y] = trim(doc.target, to.unit(row[2]), to.unit(row[3]));
    const opened = begins.get(`${a},${x}`);
    if (held.has(`${[a, b]};${[x, y]}`) || (opened !== undefined && opened === ends.get(`${b},${y}`))) continue;
    const rows = old.filter(([block]) => block.left < y && x < block.right);
    const typed = hand.some(([l, r]) => l < y && x < r);
    const human = typed || rows.some(([, done]) => done.origin === 'human');
    // What the machine had, so that only what the user changed stays claimed.
    const had = rows.flatMap(([block]) => [...block.keys.keys()]);
    const drafted = had.length > 0 && had.every(k => k.baseline !== null);
    // Not what stands there: a translation whose source was deleted, and that a person changed, may be in it.
    const before = rows.map(([block, done]) => (done.origin === 'human' ? done.baseline : _drafts(block, doc.source) || done.target))
      .filter(Boolean).join('\n');
    const refs = new Map(rows.flatMap(([, done]) => done.refs ?? []).map(ref => [JSON.stringify([ref.kind, ref.source, ref.target]), ref]));
    const [first, second] = _pair(doc.source.slice(a, b), doc.target.slice(x, y), before || null, [...refs.values()], human, typed, drafted);
    now = now.with({ src: _bind(now.src, [[a, b, first]]), tgt: _bind(now.tgt, [[x, y, second]]) });
  }
  // The user has said what belongs to what: stop re-inferring it on every press.
  return alignments.length ? now.with({ uncertain: false }) : now;
}

/**
 * A line of the translation that says something, and who wrote it: `machine`, it reads as a machine wrote it; `edited`, a
 * person changed what one wrote; `hand`, the person's own, or read from a file that does not say. `stood`: how it was taken,
 * while it still reads so.
 */
export type Line = Readonly<{ start: number; end: number; by: 'machine' | 'edited' | 'hand'; stood: Stood | null }>;

const found_lines = new WeakMap<Document, readonly Line[]>();

export function target_lines(doc: Document): readonly Line[] {
  let found = found_lines.get(doc);
  if (!found) found_lines.set(doc, found = _target_lines(doc));
  return found;
}

function _target_lines(doc: Document): Line[] {
  const at = offsets(doc.target);
  const pieces = [...doc.tgt];
  // Of a long list many pieces share, and of the source, only what is asked for is read, once.
  const drafts = new Map<readonly Owner[], boolean>();
  const drafted = (list: readonly Owner[]) => {
    let any = drafts.get(list);
    if (any === undefined) drafts.set(list, any = list.some(k => k.baseline !== null));
    return any;
  };
  let homes: Map<Owner, Span> | null = null;
  const home = (k: Owner) => (homes ??= _homes(doc)).get(k);
  const lines = new Map<Owner, Set<string>>();
  /** Whether `text` is a line a machine wrote for `k`. */
  const wrote = (k: Owner, text: string) => {
    if (text === k.baseline || !k.baseline || !_break(k.baseline)) return text === k.baseline;
    let all = lines.get(k);
    if (!all) lines.set(k, all = new Set(k.baseline.split(_NEWLINE).map(strip)));
    return all.has(text);
  };
  let i = 0;
  let pos = 0;
  return _rows(doc.target).map(([a, b]) => {
    const text = doc.target.slice(a, b);
    const held: [Owner, number, number][] = [];
    let [whole, machine]: [boolean, boolean] = [true, false];
    let stood: Stood | null = null;
    for (; pos < b; pos += pieces[i]!.text.length, i += 1) {
      const p = pieces[i]!;
      if (!hasInk(p.text)) continue;
      if (p.stood?.text === text) stood = p.stood;
      machine ||= drafted(p.owners);
      const last = held.at(-1);
      if (p.owners.length !== 1) whole = false;
      else if (last && last[0] === p.owners[0]) last[2] = pos + p.text.length;
      else held.push([p.owners[0]!, pos, pos + p.text.length]);
    }
    // Several translations on one line are as they were written only where their sources share one too.
    whole &&= held.every(([k, x, y], n) => wrote(k, doc.target.slice(x, y))
      && (!n || (home(k) !== undefined && home(held[n - 1]![0])?.[1] === home(k)![0])));
    return { start: at.point(a), end: at.point(b), by: whole ? 'machine' : machine ? 'edited' : 'hand', stood };
  });
}

/** The first and the last line of the source each owner stands on. */
function _homes(doc: Document): Map<Owner, Span> {
  const lists = new Map<readonly Owner[], Span>();
  const rows = _rows(doc.source);
  let line = 0;
  let pos = 0;
  for (const p of doc.src) {
    while (line < rows.length && rows[line]![1] <= pos) line += 1;
    const span = lists.get(p.owners);
    if (span) span[1] = line;
    else lists.set(p.owners, [line, line]);
    pos += p.text.length;
  }
  const found = new Map<Owner, Span>();
  for (const [list, [first, last]] of lists) {
    for (const k of list) {
      const span = found.get(k);
      if (span) span[1] = last;
      else found.set(k, [first, last]);
    }
  }
  return found;
}

/** Take each line of the translation as it stands, `kept` giving its approval; undefined leaves one as it is. */
export function stand(doc: Document, kept: (line: Line, index: number) => unknown): Document {
  const to = offsets(doc.target);
  const lines = target_lines(doc).flatMap((line, index) => {
    const said = kept(line, index);
    const [a, b] = [to.unit(line.start), to.unit(line.end)];
    return said === undefined ? [] : [{ a, b, stood: { text: doc.target.slice(a, b), kept: said } }];
  });
  if (!lines.length) return doc;
  let i = 0;
  let pos = 0;
  return doc.with({ tgt: Parts.of(Array.from(doc.tgt, p => {
    const at = pos;
    pos += p.text.length;
    while (i < lines.length && lines[i]!.b <= at) i += 1;
    return i < lines.length && lines[i]!.a <= at && hasInk(p.text) ? { ...p, stood: lines[i]!.stood } : p;
  })) });
}

/** What a file says of a line a person wrote or changed. */
export const MANUAL = { origin: 'manual', source_hash: null, direction: null } as const;

/** Whether what a person writes into the translation is protected: a machine's is there too, or a line someone approved. */
export const guarded = (doc: Document): boolean => doc.tgt.runs.some(run => [...run.keys].some(owner => owner.baseline !== null)
  || run.items.some(part => part.stood && part.stood.kept !== null));

/**
 * `next`, made of `doc` by an edit. When the last that called for protection went with it, what a person had written or
 * changed stays protected, and so will what is changed in the rest.
 */
export const keeping = (doc: Document, next: Document): Document => (
  !guarded(doc) || guarded(next) ? next : stand(next, ({ stood }) => (stood ? false : MANUAL)));

export { SPACE, _changed, _keys, _pieces, _ranges, _rows };

/** Existing ordered links in string coordinates. Equal counts alone cannot establish a match. */
export function proposedPairs(doc: Document) {
  if (!doc.inferred || doc.uncertain) return [];
  const [src, tgt] = _paired(doc.source, doc.target);
  if (src.length < 2 || src.length !== tgt.length) return [];
  const source = src.map(span => trim(doc.source, ...span));
  const actual = _translations_of(doc, source);
  const pairs = [];
  for (const [i, span] of source.entries()) {
    const target = trim(doc.target, ...tgt[i]!);
    if (actual[i]?.[0] !== target[0] || actual[i]?.[1] !== target[1]) return [];
    pairs.push({ source: span, target });
  }
  return pairs;
}
