// Which text of a manuscript is translated already, kept character by character while both boxes are edited.
//
// A port of `wuwaterm_client/document/ownership.py` in WuwaTerm-Windows, with the same structure and names. Both run the
// same case table (tests/fixtures/document-ownership.json): change the two together.
//
// Snapshots are immutable: keep them with the undo history, and never call `edit` for an undo or for what `land` wrote. To
// translate, adopt `plan(doc).document` and then `mark(plan, newRequestId)` without an undo step, send `done` and the
// pending ranges, and `land` each reply (`segment.text` as Core sent it) on the latest snapshot; null ends that request.
// Never reuse an id. Never save a
// Document: save `export_alignments(doc)`, and leave them out when `Document.reopen(source, target)` pairs the same way.
// A reopened pair counts as the machine's; pass the translation ranges a person approved as `confirmed`.
//
// Every position taken or returned is in Unicode code points, as in the Core API. Inside, positions are UTF-16.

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

export type Piece = Readonly<{
  text: string;
  owners: readonly Owner[];
  original: boolean;
  mixed: boolean;
  request: unknown;
  offset: number;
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
const INK = new RegExp(`[^${WHITE}]`);
const ROWS = new RegExp(`[^${WHITE}](?:[^\\r\\n]*[^${WHITE}])?`, 'g');
const TOKENS = new RegExp(`[^${WHITE}]+|[${OTHER}]+|[\\r\\n]+`, 'g');
// A line with nothing but spaces; CRLF is one break, never two.
const BLANK_LINE = new RegExp(`(?:\\r\\n|\\r(?!\\n)|\\n)[${OTHER}]*(?:\\r\\n|\\r|\\n)`);
const _LINE = `[${OTHER}]*[^${WHITE}][^\\r\\n]*`;
const PARAGRAPH = new RegExp(`${_LINE}(?:(?:\\r\\n|\\r|\\n)${_LINE})*`, 'g');
const _NEWLINE = /\r\n|\r|\n/g;
const NONE: readonly Owner[] = [];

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

/** Code point ↔ UTF-16 positions of one text. */
export function offsets(text: string) {
  const pairs: number[] = [];
  for (const match of text.matchAll(/[\ud800-\udbff][\udc00-\udfff]/g)) pairs.push(match.index);
  const points = pairs.map((unit, index) => unit - index);
  return {
    length: text.length - pairs.length,
    point: (unit: number) => unit - bisect(pairs, unit - 1),
    unit: (point: number) => point + bisect(points, point),
  };
}

const append = <T,>(into: T[], more: readonly T[]) => {
  for (const item of more) into.push(item);
  return into;
};

const piece = (text: string, owners: readonly Owner[] = NONE, original = false, mixed = false): Piece => (
  { text, owners, original, mixed, request: null, offset: 0 });

function _rows(text: string): Span[] {
  return Array.from(text.matchAll(ROWS), match => [match.index, match.index + match[0].length]);
}

function _pieces(text: string, keys: readonly Owner[] = NONE, original = false, mixed = false): Piece[] {
  return (text.match(TOKENS) ?? []).map(token => (SPACE.test(token[0]!) ? piece(token) : piece(token, keys, original, mixed)));
}

/** Pieces of one new unit. Only hand-written translation is not original. */
function _pair(
  source: string, target: string, baseline: string | null = null, refs: readonly Ref[] = [], human = false, typed = false,
): [Piece[], Piece[]] {
  const kept = baseline === null && !human ? target : baseline;
  if (hasInk(source) && hasInk(target) && !/[\r\n]/.test(source + target)) {
    const unit: Unit = { source, target, baseline: kept, refs: [...refs], human, lines: [1, 1] };
    const key = [{ unit, source: strip(source), target: strip(target), baseline: kept }];
    if (!SPACE.test(source + target)) return [[piece(source, key, true)], [piece(target, key, !typed)]];
    return [_pieces(source, key, true), _pieces(target, key, !typed)];
  }
  const src = _rows(source);
  const tgt = _rows(target);
  const base = _rows(kept ?? '');
  const unit: Unit = { source, target, baseline: kept, refs: [...refs], human, lines: [src.length, tgt.length] };
  if (!src.length || !tgt.length) throw new RangeError('a pair needs text on both sides');
  if (src.length !== tgt.length) {
    const key = [{ unit, source: strip(source), target: strip(target), baseline: kept }];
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
      baseline: base.length === src.length ? kept!.slice(...base[i]!) : null,
    }];
    append(first, _pieces(source.slice(i ? src[i - 1]![1] : 0, b), key, true));
    append(second, _pieces(target.slice(i ? tgt[i - 1]![1] : 0, y), key, !typed));
  });
  return [append(first, _pieces(source.slice(src.at(-1)![1]))), append(second, _pieces(target.slice(tgt.at(-1)![1])))];
}

const _same = (p: Piece, q: Piece) => p.original === q.original && !p.mixed && !q.mixed
  && p.owners.length === q.owners.length && p.owners.every((key, index) => key === q.owners[index]);

const _BLOCK = 64;

type Ranged = [number, number, Piece, boolean];

/** An immutable block of pieces, caching what whole-document passes ask of it. */
class _Run {
  readonly items: readonly Piece[];
  readonly size: number;
  private found_keys: ReadonlySet<Owner> | null = null;
  private found_loose: boolean | null = null;
  private found_ranges: readonly [readonly Ranged[], boolean] | null = null;

  constructor(items: readonly Piece[]) {
    this.items = items;
    let size = 0;
    for (const p of items) size += p.text.length;
    this.size = size;
  }

  get keys(): ReadonlySet<Owner> {
    return this.found_keys ??= new Set(this.items.flatMap(p => p.owners));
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
  start: number; end: number; left: number; right: number; baseline?: string | null; refs?: readonly Ref[]; human?: boolean;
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

  constructor(
    source: string, target: string, src: Parts | readonly Piece[], tgt: Parts | readonly Piece[], uncertain = false,
    removedSrc: readonly Removed[] = [], removedTgt: readonly Removed[] = [], byLine = false,
  ) {
    this.source = source;
    this.target = target;
    this.src = Parts.of(src);
    this.tgt = Parts.of(tgt);
    this.uncertain = uncertain;
    this.by_line = byLine;
    this.removed_src = removedSrc;
    this.removed_tgt = removedTgt;
  }

  with(patch: Partial<Pick<Document,
    'source' | 'target' | 'src' | 'tgt' | 'uncertain' | 'by_line' | 'removed_src' | 'removed_tgt'>>): Document {
    const next = { ...this, ...patch };
    return new Document(
      next.source, next.target, next.src, next.tgt, next.uncertain, next.removed_src, next.removed_tgt, next.by_line);
  }

  /**
   * A manuscript that was saved or imported: by its alignments when it has them, else by its paragraphs.
   * `confirmed`: translation ranges a person approved before this session.
   */
  static reopen(
    source: string, target: string, alignments: readonly AlignmentRow[] | null = null,
    confirmed: readonly (readonly [number, number])[] = [],
  ): Document {
    let pairs: [number, number, number, number][];
    let byLine = false;
    if (alignments?.length) {
      pairs = _spans(source, target, alignments);
    } else {
      const [src, tgt] = _paired(source, target);
      if (tgt.length > src.length) return Document.seed(source, target).with({ uncertain: true });
      const from = offsets(source);
      const to = offsets(target);
      pairs = tgt.map(([x, y], index) => [from.point(src[index]![0]), from.point(src[index]![1]), to.point(x), to.point(y)]);
      // Blank lines cut the source and none the translation: line by line.
      byLine = hasInk(target) && BLANK_LINE.test(source) && !BLANK_LINE.test(target)
        && !src.some(([a, b]) => /[\r\n]/.test(source.slice(a, b)));
    }
    const to = offsets(target);
    return Document.seed(source, target, pairs.map(([start, end, left, right]) => (
      confirmed.some(([l, r]) => l < right && left < r)
        ? { start, end, left, right, human: true, baseline: target.slice(to.unit(left), to.unit(right)) }
        : { start, end, left, right }))).with({ by_line: byLine });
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
      const [first, second] = _pair(source.slice(b, a), target.slice(y, x), unit.baseline ?? null, unit.refs ?? [], unit.human ?? false);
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

function _bind(parts: Parts, patches: readonly Patch[]): Parts {
  if (!patches.length) return parts;
  if (patches.length === 1) {
    const [a, b, added] = patches[0]!;
    return _cut(parts, a)[0].concat(added).concat(_cut(parts, b)[1]);
  }
  // Batch adoptions have endpoints at existing piece boundaries.
  const flat = [...parts];
  const output: Piece[] = [];
  let pos = 0;
  let i = 0;
  for (const [a, b, added] of [...patches].sort((x, y) => x[0] - y[0])) {
    while (pos < b) {
      if (pos < a) output.push(flat[i]!);
      pos += flat[i]!.text.length;
      i += 1;
    }
    append(output, added);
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

/** The owners found on one side. */
const _keys = (parts: Parts): Set<Owner> => {
  const found = new Set<Owner>();
  for (const run of parts.runs) for (const key of run.keys) found.add(key);
  return found;
};

/** The cut lines whose owner is still on the other side; the rest can never be given back. */
function _standing(records: readonly Removed[], other: Parts): Removed[] {
  if (!records.length) return [];
  const alive = _keys(other);
  return records.filter(([, pieces]) => pieces.some(p => p.owners.some(key => alive.has(key))));
}

/** Match whole lines in document order, retaining unowned runs inside a cut line. */
function _recover(
  doc: Document, side: Side, touched: Span | null = null, lost: readonly Removed[] = [], insertions: readonly Span[] = [],
): Document {
  const name = side === 'source' ? 'src' : 'tgt';
  const removed = side === 'source' ? 'removed_src' : 'removed_tgt';
  const text = doc[side];
  const parts = doc[name];
  const other = doc[side === 'source' ? 'tgt' : 'src'];
  let records: Removed[] = doc[removed].concat(lost);
  if (touched !== null && !records.length) return doc;
  if (touched === null && !parts.runs.some(run => run.loose)) return doc;
  records = _standing(records, other);
  const kept = records.length; // what follows is rebuilt each time, never remembered
  if (touched === null) {
    // Recover the originally written spelling after a character-at-a-time cut.
    const seen = _keys(parts);
    const known = new Map<Owner, Set<string>>();
    for (const [value, pieces] of records) {
      for (const p of pieces) {
        for (const key of p.owners) {
          const values = known.get(key);
          if (values) values.add(value);
          else known.set(key, new Set([value]));
        }
      }
    }
    for (const p of other) {
      for (const key of p.owners) {
        if (seen.has(key)) continue;
        seen.add(key);
        if (!known.get(key)?.has(key[side])) records.push([key[side], _pieces(key[side], [key], true)]);
      }
    }
  }
  const [a, b] = touched && !lost.length ? touched : [0, text.length];
  const inserted = new Set(insertions.map(([x, y]) => `${x}:${y}`));
  const spans = insertions.concat(_rows(text.slice(a, b)).map(([i, j]): Span => [a + i, a + j])
    .filter(([x, y]) => !inserted.has(`${x}:${y}`)));
  const available = new Map<string, number[]>();
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const [value] = records[i]!;
    const queue = available.get(value);
    if (queue) queue.push(i);
    else available.set(value, [i]);
  }
  const patches: Patch[] = [];
  const used = new Set<number>();
  for (const [x, y] of spans) {
    const queue = available.get(text.slice(x, y));
    if (!queue?.length || patches.some(([l, r]) => x < r && l < y)) continue;
    if (!inserted.has(`${x}:${y}`) && [..._cut(_cut(parts, x)[1], y - x)[0]].some(p => p.owners.length)) continue;
    const i = queue.pop()!;
    used.add(i);
    patches.push([x, y, records[i]![1].map(p => piece(p.text, p.owners, p.original, p.mixed))]);
  }
  const saved = records.slice(0, kept).filter((_, i) => !used.has(i));
  return doc.with({ [name]: _bind(parts, patches), [removed]: saved });
}

export type Splice = { side: Side; start: number; end: number; text: string };

/** One replacement of `start:end`; a list is one history step, each splice placed in what the one before it left. */
export function edit(doc: Document, side: Side, start: number, end: number, text: string): Document;
export function edit(doc: Document, splices: readonly Splice[]): Document;
export function edit(doc: Document, side: Side | readonly Splice[], start = 0, end = 0, text = ''): Document {
  if (typeof side !== 'string') return side.reduce((now, splice) => edit(now, splice.side, splice.start, splice.end, splice.text), doc);
  const at = offsets(doc[side]);
  if (!(0 <= start && start <= end && end <= at.length)) throw new RangeError('invalid edit');
  return _edit(doc, side, at.unit(start), at.unit(end), text);
}

function _edit(doc: Document, side: Side, start: number, end: number, text: string): Document {
  const name = side === 'source' ? 'src' : 'tgt';
  const removed = side === 'source' ? 'removed_src' : 'removed_tgt';
  const old = doc[side];
  const [head, tail] = _cut(doc[name], start);
  const [deleted, rest] = _cut(tail, end - start);
  const lost = new Set<Owner>();
  for (const p of deleted) for (const key of p.owners) lost.add(key);
  if (lost.size) {
    for (const seq of [head.reversed(), rest]) {
      for (const p of seq) {
        if (!lost.size) break;
        for (const key of p.owners) lost.delete(key);
      }
    }
  }
  const a = Math.max(rfind(old, '\n', start), rfind(old, '\r', start)) + 1;
  const ends = [old.indexOf('\n', end), old.indexOf('\r', end)].filter(found => found >= 0);
  const b = ends.length ? Math.min(...ends) : old.length;
  const mixed = lost.size > 0 && [...deleted].some(p => (!p.owners.length || p.mixed) && hasInk(p.text));
  // Separate the touched line from untouched pieces on both sides.
  const [left, before_line] = _cut(head, head.size - _line_span(head.reversed()));
  const [after_line, right] = _cut(rest, _line_span(rest));
  const lhs = [...before_line];
  const rhs = [...after_line];
  const l = lhs.findLast(p => hasInk(p.text)) ?? null;
  const r = rhs.find(p => hasInk(p.text)) ?? null;
  const added: Piece[] = [];
  const moved: Span[] = [];
  let at = start;
  const lines = text.split(/(\r\n|\r|\n)/);
  const other = doc[side === 'source' ? 'tgt' : 'src'];
  const gone = new Set(_standing(doc[removed], other).map(([value]) => value));
  lines.forEach((line, index) => {
    const here = at;
    at += line.length;
    if (index % 2) {
      added.push(piece(line));
      return;
    }
    if (gone.has(strip(line))) {
      // A line that was cut earlier arrives as itself; recovery gives it its owners.
      append(added, _pieces(line));
      moved.push([here + line.length - lstrip(line).length, here + rstrip(line).length]);
      return;
    }
    const choices = [added.length ? null : l, index === lines.length - 1 ? r : null].filter(p => p !== null);
    const donor = choices.find(p => !p.owners.length) ?? choices[0] ?? null;
    const keys = [...new Set([...lost, ...(donor?.owners ?? [])])];
    append(added, _pieces(line, keys, false, mixed || !!donor?.mixed));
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
  const cut = lines.every((line, index) => index % 2 === 1 || !hasInk(line) || gone.has(strip(line)));
  const stayed = new Set<Owner>();
  if (lost.size) for (const p of combined) for (const key of p.owners) stayed.add(key);
  const vanished = new Set([...lost].filter(key => !stayed.has(key)));
  const records: Removed[] = [];
  for (const [lo, hi] of _rows(old.slice(a, b))) {
    const whole = cut && start <= a + lo && a + hi <= end;
    if (!whole && !vanished.size) continue;
    const group = [..._cut(_cut(doc[name], a + lo)[1], hi - lo)[0]];
    if (group.some(p => (whole ? p.owners.length > 0 : p.owners.some(key => vanished.has(key))))) {
      records.push([old.slice(a + lo, a + hi), group]);
    }
  }
  const next = doc.with({ [side]: old.slice(0, start) + text + old.slice(end), [name]: left.concat(combined).concat(right) });
  return _recover(next, side, [a, b + text.length - (end - start)], records, moved);
}

export type Slot = { start: number; end: number; at: number };
/** A slot with what `land` needs: where the translated part before it ends and the one after it starts, on both sides. */
type InnerSlot = Slot & { before: Span | null; after: Span | null };

/** `kept` is raised by the run, not by `plan`: translation a reopened manuscript already holds, on its first press. */
export type NoticeKind = 'align' | 'mixed' | 'manual' | 'order' | 'rewrite' | 'ambiguous' | 'mismatch' | 'blocked' | 'kept';
export type Notice = { kind: NoticeKind; first: number; last: number };

export type DoneRow = {
  start: number; end: number; origin: 'machine' | 'human'; target?: string; baseline?: string; refs?: Ref[];
};

export type Plan = { document: Document; pending: Slot[]; notices: Notice[]; done: DoneRow[] };
type InnerPlan = Plan & { pending: InnerSlot[] };

/** Lines, or with a blank line among them the stretches between blank lines. */
function _paragraphs(text: string): Span[] {
  if (!BLANK_LINE.test(text)) return _rows(text);
  return Array.from(text.matchAll(PARAGRAPH), m => [m.index, m.index + m[0].length]);
}

/** Cut a gap of the source and its hand-written translation the same way. */
function _paired(gap: string, written: string): [Span[], Span[]] {
  if (!BLANK_LINE.test(gap)) return [_rows(gap), _rows(written)];
  const source = _paragraphs(gap);
  if (BLANK_LINE.test(written) || source.every(([a, b]) => !/[\r\n]/.test(gap.slice(a, b)))) {
    return [source, _paragraphs(written)];
  }
  // Paragraphs of several lines: a translation without a blank line is one of them.
  const rows = _rows(written);
  return [source, rows.length ? [[rows[0]![0], rows.at(-1)![1]]] : []];
}

type _Block = {
  start: number; end: number; keys: Map<Owner, Span>; left: number; right: number;
  changed: boolean; vacant: boolean; cleared: boolean;
};

const _block = (start: number, end: number, keys: Map<Owner, Span>, left = 0, right = 0, changed = false): _Block => (
  { start, end, keys, left, right, changed, vacant: false, cleared: false });

/** Add the owners of a later block; an owner in both now reaches from its first piece to its last. */
function _join(into: Map<Owner, Span>, more: Map<Owner, Span>) {
  for (const [owner, [a, b]] of more) into.set(owner, [into.get(owner)?.[0] ?? a, b]);
}

type Warn = (a: number, b: number, kind: NoticeKind) => void;
type Target = [number, number, boolean];

/** A stretch of translation with no live source: where it is, and whether it was typed. */
type Manual = [number, number, boolean];

function _blocks(doc: Document, warn: Warn): [_Block[], Map<Owner, Target>, Manual[]] {
  const layout = doc.source.replaceAll('\r', '\n');
  const live = _keys(doc.src);
  const targets = new Map<Owner, Target>();
  const manual: Manual[] = [];
  const blocks: _Block[] = [];
  const written = _ranges(doc.tgt);
  // Owners whose translation is read again after another's: part of it moved.
  let last: readonly Owner[] = NONE;
  const split = new Set<Owner>();
  for (const [x, y, p] of written) {
    if (!p.owners.length) manual.push([x, y, !p.original]);
    for (const key of p.owners) {
      if (targets.has(key) && !last.includes(key)) split.add(key);
      const span = targets.get(key);
      if (!span) targets.set(key, [x, y, p.original]);
      else {
        span[1] = y;
        span[2] = span[2] && p.original;
      }
    }
    if (p.owners.some(key => live.has(key))) last = p.owners;
  }
  const revised = new Set<Owner>();
  for (const [key, [, , original]] of targets) if (!original && !live.has(key)) revised.add(key);
  if (revised.size) {
    for (const [x, y, p] of written) {
      if (p.owners.every(key => !live.has(key)) && p.owners.some(key => revised.has(key))) manual.push([x, y, !p.original]);
    }
    manual.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  }
  let high = -1;
  const seen = new Set<Owner>();
  let before = new Map<Owner, Span>();
  const originals = new Set<number>();
  const rewritten = new Map<number, number>();
  for (const [a, b, p] of _ranges(doc.src)) {
    const keys = new Map<Owner, Span>();
    for (const key of p.owners) if (targets.has(key)) keys.set(key, [a, b]);
    let prev = blocks.at(-1) ?? null;
    if (!keys.size) {
      if (!prev || prev.keys.size) {
        prev = _block(a, b, new Map());
        blocks.push(prev);
      }
      prev.end = b;
      prev.cleared ||= p.owners.length > 0;
      prev.vacant ||= !p.owners.length;
      continue;
    }
    const line = rfind(layout, '\n', a) + 1;
    if (p.original) originals.add(line);
    else rewritten.set(line, b);
    let changed = !p.original || p.mixed;
    for (const key of keys.keys()) {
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
    const key = keys.keys().next().value!;
    let [x, y] = targets.get(key)!;
    if (keys.size > 1) {
      for (const other of keys.keys()) {
        x = Math.min(x, targets.get(other)![0]);
        y = Math.max(y, targets.get(other)![1]);
      }
    }
    if (prev && prev.keys.size && (key.unit === prev.keys.keys().next().value!.unit || (x < prev.right && y > prev.left)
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
  for (const [a, b] of rewritten) if (!originals.has(a)) warn(a, b, 'rewrite');
  // A single translation spanning a gap belongs to its first block.
  for (let i = 1; i < blocks.length - 1; i += 1) {
    if (blocks[i]!.keys.size) continue;
    const before = blocks[i - 1]!;
    const after = blocks[i + 1]!;
    if (before.right === after.left && layout.slice(before.end, after.start).includes('\n')) {
      before.right = after.right;
      before.changed = true;
      _join(before.keys, after.keys);
    }
  }
  return [blocks, targets, manual];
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
  const text = t.slice(block.left, block.right);
  const full = s.slice(a, b) === raw;
  const row: DoneRow = { start: a, end: b, origin: 'machine', target: text };
  if (full && !block.changed && !unit.human && text === strip(unit.target)
      && keys.every(key => targets.get(key)![2] && key.unit === unit)) {
    if (unit.refs.length) row.refs = [...unit.refs];
    return row;
  }
  const units = [...new Set(keys.map(key => key.unit))];
  const counts = [_rows(s.slice(a, b)).length, _rows(text).length];
  if ((counts[0] !== unit.lines[0] || counts[1] !== unit.lines[1])
      && (counts[0] !== counts[1] || unit.lines[0] !== unit.lines[1])) warn(a, b, 'mismatch');
  const edited = keys.some(key => !targets.get(key)![2]) || (full && text !== strip(unit.target));
  if (edited || units.length > 1 || units.some(u => u.human)) {
    row.origin = 'human';
    let base = units.length === 1 && (full || keys.length === unit.lines[0]) ? unit.baseline : null;
    if (!base) {
      base = '';
      let stop: number | null = null;
      for (const [key, [start, end]] of block.keys) {
        if (key.baseline === null) continue;
        const gap: string | null = stop !== null && start >= stop ? s.slice(stop, start) : null;
        base += (stop === null ? '' : gap !== null && !hasInk(gap) ? gap : '\n') + key.baseline;
        stop = end;
      }
    }
    if (base) row.baseline = base;
  }
  const refs = new Map<string, Ref>();
  for (const item of units) {
    for (const ref of item.refs) refs.set(JSON.stringify([ref.kind, ref.source, ref.target]), ref);
  }
  if (refs.size) row.refs = [...refs.values()];
  return row;
}

// The workfile's limits (manuscript.js `validAlignments`).
const _MAX_ROWS = 64;
const _MAX_ROW = 2000;

type _Row = [number, number, number | null, number | null];

/** End, in UTF-16, of the first `count` code points from `from`. */
function _forward(text: string, from: number, count: number): number {
  let at = from;
  for (let n = 0; n < count && at < text.length; n += 1) at += text.codePointAt(at)! > 0xffff ? 2 : 1;
  return at;
}

const _longer = (text: string, a: number, b: number) => _forward(text, a, _MAX_ROW) < b;

/**
 * Put each translation whose source is gone into the translated row beside it: reopening reads text no row covers as
 * the translation of a waiting line. False when no row can take it without taking a person's own words too.
 */
function _adopt_orphans(doc: Document, rows: _Row[], merged: Set<_Row>): boolean {
  const live = _keys(doc.src);
  const revised = new Set([...doc.tgt].filter(p => !p.original).flatMap(p => p.owners.filter(k => !live.has(k))));
  const orphans: Span[] = [];
  const hand: Span[] = []; // text a person wrote that no row has claimed
  for (const [x, y, p] of _ranges(doc.tgt)) {
    if (!hasInk(doc.target.slice(x, y))) continue;
    if (!p.owners.length || p.owners.some(k => revised.has(k))) hand.push([x, y]);
    else if (!p.owners.some(k => live.has(k))) orphans.push([x, y]);
  }
  for (const [x, y] of orphans) {
    const said = rows.filter(row => row[2] !== null);
    const before = said.findLast(row => row[2]! < y);
    const after = said.find(row => row[3]! > x);
    let took: _Row;
    if (before && before[3]! >= y) took = before;
    else if (before && !hand.some(([i, j]) => before[3]! <= i && j <= x)) {
      took = before;
      before[3] = y;
    } else if (after && !hand.some(([i, j]) => y <= i && j <= after[2]!)) {
      took = after;
      after[2] = Math.min(after[2]!, x);
    } else return false;
    merged.add(took);
  }
  return true;
}

/**
 * The rows, and those of them that are not one pair or a run of pairs: they hold a crossing, or they took in an orphaned
 * translation. Null when the format cannot hold the pairs.
 */
function _export(given: Document): { rows: _Row[]; merged: Set<_Row> } | null {
  if (given.uncertain) return null;
  // Hand translations are paired first, as a press would.
  const doc = plan(given).document;
  const s = doc.source;
  const t = doc.target;
  const rows: _Row[] = [];
  const merged = new Set<_Row>();
  const crossed: number[] = []; // where the source is read out of its translation's order
  for (const block of _blocks(doc, (a, _, kind) => { if (kind === 'order') crossed.push(a); })[0]) {
    if (!block.keys.size) {
      rows.push([block.start, block.end, null, null]);
      continue;
    }
    let row: _Row = [block.start, block.end, block.left, block.right];
    for (;;) {
      const last = rows.findLastIndex(found => found[2] !== null);
      if (last < 0 || row[2]! >= rows[last]![3]!) break;
      // Merging would call the untranslated lines between translated.
      if (rows.slice(last + 1).some(([i, j]) => hasInk(s.slice(i, j)))) return null;
      const [a, , x, y] = rows[last]!;
      rows.splice(last);
      row = [a, row[1], Math.min(x!, row[2]!), Math.max(y!, row[3]!)];
      merged.add(row);
    }
    const i = bisect(crossed, block.start);
    if (i < crossed.length && crossed[i]! < block.end) merged.add(row); // lines of one unit changed places
    rows.push(row);
  }

  if (!_adopt_orphans(doc, rows, merged)) return null;

  const even = (a: number, b: number, x: number, y: number) => _rows(s.slice(a, b)).length === _rows(t.slice(x, y)).length;

  // Reopening cuts a row of equal line counts into lines and pairs them in order, which such a row does not promise.
  if (rows.some(row => merged.has(row) && even(row[0], row[1], row[2]!, row[3]!) && _rows(s.slice(row[0], row[1])).length > 1)) {
    return null;
  }

  // A row too long for the file that has equal line counts reads as its lines in order, so cut it there; the joining
  // below puts back what fits. A row that fits stays whole: its ends are what reopening calls one translated stretch.
  const cut = rows.flatMap((row): _Row[] => {
    const [a, b, x, y] = row;
    if (x === null || merged.has(row) || !(_longer(s, a, b) || _longer(t, x, y!)) || !even(a, b, x, y!)) return [row];
    const said = _rows(t.slice(x, y!));
    return _rows(s.slice(a, b)).map(([i, j], n): _Row => [a + i, a + j, x + said[n]![0], x + said[n]![1]]);
  });

  let joined: _Row[] = [];
  let open = false;
  for (const row of cut) {
    const prev = joined.at(-1);
    const fits = row[2] !== null && even(row[0], row[1], row[2], row[3]!);
    if (fits && open && !hasInk(s.slice(prev![1], row[0])) && !hasInk(t.slice(prev![3]!, row[2]!))
        && !_longer(s, prev![0], row[1]) && !_longer(t, prev![2]!, row[3]!)
        && even(prev![0], row[1], prev![2]!, row[3]!)) {
      prev![1] = row[1];
      prev![3] = row[3];
      if (merged.has(row)) merged.add(prev!);
    } else {
      joined.push(row);
      open = fits;
    }
  }
  if (joined.length > _MAX_ROWS) joined = joined.filter(row => row[2] !== null);
  if (joined.length > _MAX_ROWS
      || joined.some(([a, b, x, y]) => x !== null && (_longer(s, a, b) || _longer(t, x, y!)))) return null;
  return { rows: joined, merged };
}

/**
 * Workfile rows in source order, or null when the format cannot hold them.
 *
 * Crossed pairs merge until their translations are in order, and adjacent pairs with matching line counts share a row
 * (reopening pairs them line by line again). An untranslated row keeps only where it starts.
 */
export function export_alignments(doc: Document) {
  const built = _export(doc);
  if (!built) return null;
  const s = doc.source;
  const t = doc.target;
  const from = offsets(s);
  const to = offsets(t);
  const span = (text: string, at: ReturnType<typeof offsets>, a: number, b: number) => (
    { start: at.point(a), end: at.point(b), text: text.slice(a, b) });
  return built.rows.map(([a, b, x, y]) => ({
    source: span(s, from, a, x !== null ? b : Math.min(b, _forward(s, a, _MAX_ROW))),
    target: x === null ? null : span(t, to, x, y!),
  }));
}

const _newlines = (text: string): string[] => text.match(_NEWLINE) ?? [];

/** For each non-blank translation line, the source lines it translates. */
function _said(doc: Document): Set<number>[] {
  const sources = _rows(doc.source);
  const targets = _rows(doc.target);
  function* rows_in(rows: readonly Span[], a: number, b: number) {
    // The last row that starts at or before `a`.
    let low = 0;
    let high = rows.length;
    while (low < high) {
      const middle = (low + high) >> 1;
      if (rows[middle]![0] <= a) low = middle + 1;
      else high = middle;
    }
    for (let i = Math.max(low - 1, 0); i < rows.length && rows[i]![0] < b; i += 1) if (rows[i]![1] > a) yield i;
  }
  const owned = new Map<Owner, Set<number>>();
  for (const [a, b, p] of _ranges(doc.src)) {
    for (const i of rows_in(sources, a, b)) {
      for (const k of p.owners) {
        const found = owned.get(k);
        if (found) found.add(i);
        else owned.set(k, new Set([i]));
      }
    }
  }
  const said = targets.map(() => new Set<number>());
  for (const [x, y, p] of _ranges(doc.tgt)) {
    for (const j of rows_in(targets, x, y)) {
      for (const k of p.owners) for (const i of owned.get(k) ?? []) said[j]!.add(i);
    }
  }
  return said;
}

/** Whether reopening without alignments would pair the translations the same way. */
export function inferable(doc: Document): boolean {
  const trimmed = (text: string, spans: readonly Span[]): Span[] => spans.map(([a, b]) => {
    const cut = text.slice(a, b);
    return [a + cut.length - lstrip(cut).length, b - (cut.length - rstrip(cut).length)];
  });
  const [sourceSpans, targetSpans] = _paired(doc.source, doc.target);
  const src = trimmed(doc.source, sourceSpans);
  const tgt = trimmed(doc.target, targetSpans);
  if (tgt.length > src.length) return false;
  let i = 0;
  let open = false;
  for (const block of _blocks(doc, () => {})[0]) {
    if (!block.keys.size) {
      if (open || i < tgt.length) return false;
      continue;
    }
    if (!open && (i >= tgt.length || block.start !== src[i]![0] || block.left !== tgt[i]![0])) return false;
    while (i < tgt.length && src[i]![1] <= block.end && tgt[i]![1] <= block.right) i += 1;
    open = !i || block.end !== src[i - 1]![1] || block.right !== tgt[i - 1]![1];
  }
  if (open || i !== tgt.length) return false;
  // Line by line too: a unit's own lines can have changed places.
  const now = _said(doc);
  return _said(Document.reopen(doc.source, doc.target)).every((then, line) => (
    then.size > 0 && [...then].every(at => now[line]?.has(at))));
}

function _break(text: string, fallback = ''): string {
  return /(\r\n|\r|\n)\1?/.exec(text)?.[0] ?? fallback;
}

export function plan(doc: Document): Plan {
  const result = _checked(doc);
  const from = offsets(result.document.source);
  const to = offsets(result.document.target);
  return {
    document: result.document,
    pending: result.pending.map(slot => ({ start: from.point(slot.start), end: from.point(slot.end), at: to.point(slot.at) })),
    notices: result.notices,
    done: result.done.map(row => ({ ...row, start: from.point(row.start), end: from.point(row.end) })),
  };
}

function _checked(doc: Document): InnerPlan {
  const result = _plan(doc);
  const ranges = [...result.done, ...result.pending].sort((a, b) => a.start - b.start || a.end - b.end);
  let end = 0;
  for (const range of ranges) {
    if (!(end <= range.start && range.start < range.end && range.end <= doc.source.length)) {
      // A rule left a gap in the model: call no model and ask the user to look.
      return { document: doc, pending: [], notices: [{ kind: 'align', first: 1, last: doc.source.split('\n').length }], done: [] };
    }
    end = range.end;
  }
  return result;
}

function _plan(given: Document): InnerPlan {
  const s = given.source;
  const t = given.target;
  let doc = given;
  if (doc.uncertain) {
    doc = Document.reopen(s, t);
    if (doc.uncertain) {
      return { document: doc, pending: [], notices: [{ kind: 'align', first: 1, last: s.split('\n').length }], done: [] };
    }
  }
  let notices: Notice[] = [];
  const pending: InnerSlot[] = [];
  const done: DoneRow[] = [];
  let breaks: number[] | null = null;
  const warn: Warn = (a, b, kind) => {
    breaks ??= Array.from(s.matchAll(_NEWLINE), m => m.index);
    let first = bisect(breaks, a) + 1;
    if (kind === 'rewrite' && notices.at(-1)?.kind === kind && notices.at(-1)!.last + 1 === first) first = notices.pop()!.first;
    notices.push({ kind, first, last: bisect(breaks, Math.max(a, b - 1)) + 1 });
  };

  doc = _recover(_recover(doc, 'source'), 'target');
  const [blocks, targets, manual] = _blocks(doc, warn);
  const used = new Set<Owner>();
  const patches: Patch[] = [];
  const translations: Patch[] = [];
  const starts = manual.map(([x]) => x);
  for (let i = 0; i < blocks.length; i += 1) {
    const block = blocks[i]!;
    const { start: a, end: b } = block;
    const prev = i ? blocks[i - 1]! : null;
    const nxt = blocks[i + 1] ?? null;
    if (block.keys.size) {
      if ([...block.keys.keys()].every(key => !used.has(key))) {
        done.push(_done(block, targets, s, t, warn, Math.max(done.at(-1)?.end ?? 0, pending.at(-1)?.end ?? 0)));
        for (const key of block.keys.keys()) used.add(key);
      } else done.push({ start: a, end: b, origin: 'machine' });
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
      const x = fills[0]![0];
      const y = fills.at(-1)![1];
      let [source, written] = _paired(s.slice(a, b), t.slice(x, y));
      if ((block.cleared && block.vacant && written.length < source.length)
          || fills.some(([l], index) => index > 0 && hasInk(t.slice(fills[index - 1]![1], l)))) {
        warn(a, b, 'ambiguous');
        continue;
      }
      if (written.length > source.length) {
        written = [[0, y - x]];
        source = [[0, b - a]];
      }
      for (let index = 0; index < Math.min(source.length, written.length); index += 1) {
        const [u, v] = source[index]!;
        const [l, r] = written[index]!;
        const typed = fills.some(([i, j, hand]) => hand && i < x + r && x + l < j);
        const [first, second] = _pair(s.slice(a + u, a + v), t.slice(x + l, x + r), null, [], typed, typed);
        patches.push([a + u, a + v, first]);
        translations.push([x + l, x + r, second]);
      }
      continue;
    }
    let at = nxt ? Math.max(lo, rfind(t, '\n', hi) + 1, rfind(t, '\r', hi) + 1) : hi;
    if (!hasInk(t.slice(lo, hi)) && nxt && _break(s.slice(b, nxt.start))) {
      const sep = _break(s.slice(b, nxt.start));
      if (t.slice(lo, at).endsWith(sep) && (!prev || _break(t.slice(lo, at - sep.length)))) at -= sep.length;
    } else if (hasInk(t.slice(at, hi))) at = hi;
    const line = Math.max(rfind(s, '\n', a), rfind(s, '\r', a)) + 1;
    pending.push({
      start: prev ? Math.max(line, done.length ? done.at(-1)!.end : prev.end) : 0,
      end: nxt ? b : s.length,
      at,
      before: prev ? [prev.end, prev.right] : null,
      after: nxt ? [nxt.start, nxt.left] : null,
    });
  }
  if (patches.length) {
    const spans = translations.map(([a, b]): Span => [a, b]).sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    if (spans.some(([start], index) => index > 0 && spans[index - 1]![1] > start)) {
      warn(0, s.length, 'ambiguous');
      return { document: doc, pending: [], notices, done };
    }
    const paired = doc.with({ src: _bind(doc.src, patches), tgt: _bind(doc.tgt, translations) });
    notices = [];
    for (const [a, b] of patches) warn(a, b, 'manual');
    const result = _checked(paired);
    return { ...result, notices: notices.concat(result.notices) };
  }
  // Said once: the adopted document no longer carries it.
  if (doc.by_line) return { document: doc.with({ by_line: false }), pending, notices: notices.concat(_kept(s, done, pending)), done };
  return { document: doc, pending, notices, done };
}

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
  doc: Document, request: unknown, sent: string, start: number, end: number, text: string, refs: readonly Ref[] = [],
): Document | null {
  const from = offsets(sent);
  if (request === null || request === undefined || !(0 <= start && start < end && end <= from.length)) return null;
  const first = from.unit(start);
  const last = from.unit(end);
  let pos = 0;
  let offset = first;
  let a = 0;
  let found = false;
  for (const part of doc.src) {
    if (offset === first && part.request === request && part.offset <= first && first < part.offset + part.text.length) {
      a = pos + first - part.offset;
      offset = part.offset + part.text.length;
    } else if (offset > first) {
      if (part.request !== request || part.offset !== offset) return null;
      offset += part.text.length;
    }
    if (offset >= last) {
      found = true;
      break;
    }
    pos += part.text.length;
  }
  if (!found) return null;
  const b = a + last - first;
  if (doc.source.slice(a, b) !== sent.slice(first, last) || !hasInk(doc.source.slice(a, b))) return null;
  for (const slot of _checked(doc).pending) {
    if (!(slot.start <= a && a < b && b <= slot.end) || !hasInk(text)) continue;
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
    // A removed translation leaves its space at the end of the line: that is the one this continuation needs.
    if (continuation && text.startsWith(' ') && !prefix && !hasInk(right) && doc.target.startsWith(' ', x)) x += 1;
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
    const [lead, core] = spacing((prefix || doc.target.slice(Math.max(x - 1, 0), x)).slice(-1), text);
    prefix += lead;
    const [source, written] = _pair(raw, core, null, refs);
    const added = _pieces(prefix).concat(written, _pieces(suffix));
    return doc.with({
      src: _bind(doc.src, [[a, b, source]]),
      target: doc.target.slice(0, x) + prefix + core + suffix + doc.target.slice(x),
      tgt: _bind(doc.tgt, [[x, x, added]]),
    });
  }
  return null;
}

/**
 * Core starts the translation of a continuation on one line with a space. It separates the two and is no part of the
 * translation: none is written where whitespace already stands `before` it.
 */
export function spacing(before: string, text: string): [string, string] {
  if (!text.startsWith(' ')) return ['', text];
  return [before && !hasInk(before) ? '' : ' ', text.slice(1)];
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
  const [start, end, left, right] = [from.unit(a), from.unit(b), to.unit(x), to.unit(y)];
  const [lead, core] = spacing(doc.target.slice(Math.max(left - 1, 0), left), text);
  const [source, written] = _pair(doc.source.slice(start, end), core, null, refs, human);
  return doc.with({
    src: _bind(doc.src, [[start, end, source]]),
    target: doc.target.slice(0, left) + lead + core + doc.target.slice(right),
    tgt: _bind(doc.tgt, [[left, right, _pieces(lead).concat(written)]]),
  });
}

/**
 * Apply a hand-made alignment: rebuild only the pairs that differ from what the document holds. No text changes, and
 * neither does where the words came from.
 */
export function realign(doc: Document, alignments: readonly AlignmentRow[]): Document {
  const from = offsets(doc.source);
  const to = offsets(doc.target);
  const trim = (text: string, a: number, b: number): Span => {
    const cut = text.slice(a, b);
    return [a + cut.length - lstrip(cut).length, b - (cut.length - rstrip(cut).length)];
  };
  const key = (a: number, b: number, x: number, y: number) => `${trim(doc.source, a, b)};${trim(doc.target, x, y)}`;
  const quiet: Warn = () => {};
  const [blocks, targets] = _blocks(doc, quiet);
  const old = blocks.filter(block => block.keys.size)
    .map(block => [block, _done(block, targets, doc.source, doc.target, quiet, 0)] as const);
  const held = new Set<string>();
  const built = _export(doc);
  for (const row of built?.rows ?? []) {
    if (row[2] !== null && !built!.merged.has(row)) held.add(key(row[0], row[1], row[2], row[3]!));
  }
  for (const [block] of old) held.add(key(block.start, block.end, block.left, block.right));
  const hand = _ranges(doc.tgt).filter(([, , p]) => !p.original);
  let now = doc;
  for (const row of _spans(doc.source, doc.target, alignments)) {
    const [a, b] = trim(doc.source, from.unit(row[0]), from.unit(row[1]));
    const [x, y] = trim(doc.target, to.unit(row[2]), to.unit(row[3]));
    if (held.has(`${[a, b]};${[x, y]}`)) continue;
    const rows = old.filter(([block]) => block.left < y && x < block.right).map(([, done]) => done);
    const typed = hand.some(([l, r]) => l < y && x < r);
    const human = typed || rows.some(done => done.origin === 'human');
    // What the machine had, so that only what the user changed stays claimed.
    const before = rows.map(done => (done.origin === 'human' ? done.baseline : done.target)).filter(Boolean).join('\n');
    const refs = new Map(rows.flatMap(done => done.refs ?? []).map(ref => [JSON.stringify([ref.kind, ref.source, ref.target]), ref]));
    const [first, second] = _pair(doc.source.slice(a, b), doc.target.slice(x, y), before || null, [...refs.values()], human, typed);
    now = now.with({ src: _bind(now.src, [[a, b, first]]), tgt: _bind(now.tgt, [[x, y, second]]) });
  }
  // The user has said what belongs to what: stop re-inferring it on every press.
  return alignments.length ? now.with({ uncertain: false }) : now;
}

export { SPACE };
