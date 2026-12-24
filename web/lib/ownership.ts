// Which text of a manuscript is translated already, kept character by character while both boxes are edited.
//
// A port of `wuwaterm_client/document/ownership.py` in WuwaTerm-Windows, with the same structure and names. Both run the
// same case table (tests/fixtures/document-ownership.json): change the two together.
//
// Snapshots are immutable: keep them with the undo history, and never call `edit` for an undo or for what `land` wrote. To
// translate, adopt `plan(doc).document` and then `mark(plan, newRequestId)` without an undo step, send `done` and the
// pending ranges, and `land` each reply on the latest snapshot; null ends that request. Never reuse an id. Never save a
// Document: save `export_alignments(doc)`, and leave them out when `Document.reopen(source, target)` pairs the same way.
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
type Patch = [number, number, readonly Piece[]];

// Python's `str.isspace()`, which is not JavaScript's `\s`: it has U+001C–U+001F and U+0085, and not U+FEFF.
const OTHER = '\\t\\v\\f\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const WHITE = `${OTHER}\\r\\n`;
const SPACE = new RegExp(`[${WHITE}]`);
const INK = new RegExp(`[^${WHITE}]`);
const ROWS = new RegExp(`[^${WHITE}](?:[^\\r\\n]*[^${WHITE}])?`, 'g');
const TOKENS = new RegExp(`[^${WHITE}]+|[${OTHER}]+|[\\r\\n]+`, 'g');
const BLANK_LINE = new RegExp(`\\n[${OTHER}\\r]*\\n`);
const PARAGRAPH = new RegExp(`[^\\r\\n]+(?:\\r?\\n(?![${OTHER}\\r]*\\n)[^\\r\\n]+)*`, 'g');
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

function _pair(
  source: string, target: string, baseline: string | null = null, refs: readonly Ref[] = [], human = false,
): [Piece[], Piece[]] {
  const kept = baseline === null && !human ? target : baseline;
  if (hasInk(source) && hasInk(target) && !/[\r\n]/.test(source + target)) {
    const unit: Unit = { source, target, baseline: kept, refs: [...refs], human, lines: [1, 1] };
    const key = [{ unit, source: strip(source), target: strip(target), baseline: kept }];
    if (!SPACE.test(source + target)) return [[piece(source, key, true)], [piece(target, key, !human)]];
    return [_pieces(source, key, true), _pieces(target, key, !human)];
  }
  const src = _rows(source);
  const tgt = _rows(target);
  const base = _rows(kept ?? '');
  const unit: Unit = { source, target, baseline: kept, refs: [...refs], human, lines: [src.length, tgt.length] };
  if (!src.length || !tgt.length) throw new RangeError('a pair needs text on both sides');
  if (src.length !== tgt.length) {
    const key = [{ unit, source: strip(source), target: strip(target), baseline: kept }];
    return [_pieces(source, key, true), _pieces(target, key, !human)];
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
    append(second, _pieces(target.slice(i ? tgt[i - 1]![1] : 0, y), key, !human));
  });
  return [append(first, _pieces(source.slice(src.at(-1)![1]))), append(second, _pieces(target.slice(tgt.at(-1)![1])))];
}

/** A translated part of a manuscript being opened or written: source `start:end` and translation `left:right`. */
export type SeedUnit = {
  start: number; end: number; left: number; right: number; baseline?: string | null; refs?: readonly Ref[]; human?: boolean;
};

export type AlignmentRow = { source: { start: number; end: number }; target: { start: number; end: number } | null };

export class Document {
  readonly source: string;
  readonly target: string;
  readonly src: readonly Piece[];
  readonly tgt: readonly Piece[];
  readonly uncertain: boolean;
  readonly removed_src: readonly Removed[];
  readonly removed_tgt: readonly Removed[];

  constructor(
    source: string, target: string, src: readonly Piece[], tgt: readonly Piece[], uncertain = false,
    removedSrc: readonly Removed[] = [], removedTgt: readonly Removed[] = [],
  ) {
    this.source = source;
    this.target = target;
    this.src = src;
    this.tgt = tgt;
    this.uncertain = uncertain;
    this.removed_src = removedSrc;
    this.removed_tgt = removedTgt;
  }

  with(patch: Partial<Pick<Document, 'source' | 'target' | 'src' | 'tgt' | 'uncertain' | 'removed_src' | 'removed_tgt'>>): Document {
    const next = { ...this, ...patch };
    return new Document(next.source, next.target, next.src, next.tgt, next.uncertain, next.removed_src, next.removed_tgt);
  }

  /** A manuscript that was saved or imported: by its alignments when it has them, else by its paragraphs. */
  static reopen(source: string, target: string, alignments: readonly AlignmentRow[] | null = null): Document {
    if (alignments?.length) {
      return Document.seed(source, target, _spans(source, target, alignments).map(
        ([start, end, left, right]) => ({ start, end, left, right, human: true })));
    }
    const src = _paragraphs(source);
    const tgt = _paragraphs(target);
    if (tgt.length > src.length) return Document.seed(source, target).with({ uncertain: true });
    const from = offsets(source);
    const to = offsets(target);
    return Document.seed(source, target, tgt.map(([x, y], index) => ({
      start: from.point(src[index]![0]), end: from.point(src[index]![1]), left: to.point(x), right: to.point(y), human: true,
    })));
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
      append(tgt, _pieces(target.slice(x, y)));
      a = end;
      x = right;
      const [first, second] = _pair(source.slice(b, a), target.slice(y, x), unit.baseline ?? null, unit.refs ?? [], unit.human ?? false);
      append(src, first);
      append(tgt, second);
    }
    return new Document(source, target, append(src, _pieces(source.slice(a))), append(tgt, _pieces(target.slice(x))));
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

function _cut(parts: readonly Piece[], at: number): [readonly Piece[], readonly Piece[]] {
  let left = at;
  for (let i = 0; i < parts.length; i += 1) {
    const p = parts[i]!;
    if (!left) return [parts.slice(0, i), parts.slice(i)];
    if (left < p.text.length) {
      return [
        parts.slice(0, i).concat({ ...p, text: p.text.slice(0, left) }),
        [{ ...p, text: p.text.slice(left), offset: p.offset + left }].concat(parts.slice(i + 1)),
      ];
    }
    left -= p.text.length;
  }
  if (left) throw new RangeError('offset outside manuscript');
  return [parts, []];
}

function _ranges(parts: readonly Piece[]): [number, number, Piece][] {
  const found: [number, number, Piece][] = [];
  let pos = 0;
  for (const p of parts) {
    if (!SPACE.test(p.text[0]!)) found.push([pos, pos + p.text.length, p]);
    pos += p.text.length;
  }
  return found;
}

function _bind(parts: readonly Piece[], patches: readonly Patch[]): readonly Piece[] {
  if (!patches.length) return parts;
  if (patches.length === 1) {
    const [a, b, added] = patches[0]!;
    return _cut(parts, a)[0].concat(added, _cut(parts, b)[1]);
  }
  // Batch adoptions have endpoints at existing piece boundaries.
  const output: Piece[] = [];
  let pos = 0;
  let i = 0;
  for (const [a, b, added] of [...patches].sort((x, y) => x[0] - y[0])) {
    while (pos < b) {
      if (pos < a) output.push(parts[i]!);
      pos += parts[i]!.text.length;
      i += 1;
    }
    append(output, added);
  }
  return append(output, parts.slice(i));
}

/** Match whole lines in document order, retaining unowned runs inside a cut line. */
function _recover(
  doc: Document, side: Side, touched: Span | null = null, lost: readonly Removed[] = [], insertions: readonly Span[] = [],
): Document {
  const name = side === 'source' ? 'src' : 'tgt';
  const removed = side === 'source' ? 'removed_src' : 'removed_tgt';
  const text = doc[side];
  const parts = doc[name];
  const records = doc[removed].concat(lost);
  if (touched !== null && !records.length) return doc;
  if (touched === null && !parts.some(p => !p.owners.length && hasInk(p.text))) return doc;
  const live = new Set<Owner>();
  for (const p of parts) for (const key of p.owners) live.add(key);
  if (touched === null) {
    // Recover the originally written spelling after a character-at-a-time cut.
    const seen = new Set(live);
    for (const p of side === 'source' ? doc.tgt : doc.src) {
      for (const key of p.owners) {
        if (seen.has(key)) continue;
        records.push([key[side], _pieces(key[side], [key], true)]);
        seen.add(key);
      }
    }
  }
  const [a, b] = touched && !lost.length ? touched : [0, text.length];
  const inserted = new Set(insertions.map(([x, y]) => `${x}:${y}`));
  const spans = insertions.concat(_rows(text.slice(a, b)).map(([i, j]): Span => [a + i, a + j])
    .filter(([x, y]) => !inserted.has(`${x}:${y}`)));
  const available = new Map<string, (readonly Piece[])[]>();
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const [value, group] = records[i]!;
    const queue = available.get(value);
    if (queue) queue.push(group);
    else available.set(value, [group]);
  }
  const patches: Patch[] = [];
  const restored = new Set<Owner>();
  for (const [x, y] of spans) {
    const queue = available.get(text.slice(x, y));
    if (!queue?.length || patches.some(([l, r]) => x < r && l < y)) continue;
    if (!inserted.has(`${x}:${y}`) && _cut(_cut(parts, x)[1], y - x)[0].some(p => p.owners.length)) continue;
    while (queue.length) {
      const replacement = queue.pop()!.map(p => piece(p.text, p.owners.filter(key => !live.has(key)), p.original, p.mixed));
      const keys = replacement.flatMap(p => p.owners);
      if (keys.length) {
        for (const key of keys) restored.add(key);
        patches.push([x, y, replacement]);
        break;
      }
    }
  }
  // One owner may cover several lines: it counts as live once all are matched.
  for (const key of restored) live.add(key);
  const saved = records.filter(([, group]) => group.some(p => p.owners.some(key => !live.has(key))));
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
  for (let i = head.length - 1; i >= 0 && lost.size; i -= 1) for (const key of head[i]!.owners) lost.delete(key);
  for (let i = 0; i < rest.length && lost.size; i += 1) for (const key of rest[i]!.owners) lost.delete(key);
  const a = Math.max(rfind(old, '\n', start), rfind(old, '\r', start)) + 1;
  const ends = [old.indexOf('\n', end), old.indexOf('\r', end)].filter(found => found >= 0);
  const b = ends.length ? Math.min(...ends) : old.length;
  const records: Removed[] = [];
  if (lost.size) {
    for (const [lo, hi] of _rows(old.slice(a, b))) {
      const group = _cut(_cut(doc[name], a + lo)[1], hi - lo)[0];
      if (group.some(p => p.owners.some(key => lost.has(key)))) records.push([old.slice(a + lo, a + hi), group]);
    }
  }
  const mixed = lost.size > 0 && deleted.some(p => (!p.owners.length || p.mixed) && hasInk(p.text));
  // Separate the touched line from untouched pieces on both sides.
  let i = head.length;
  while (i > 0 && !_break(head[i - 1]!.text)) i -= 1;
  let j = 0;
  while (j < rest.length && !_break(rest[j]!.text)) j += 1;
  const left = head.slice(0, i);
  const lhs = head.slice(i);
  const rhs = rest.slice(0, j);
  const right = rest.slice(j);
  const l = lhs.findLast(p => hasInk(p.text)) ?? null;
  const r = rhs.find(p => hasInk(p.text)) ?? null;
  const added: Piece[] = [];
  const moved: Span[] = [];
  let at = start;
  const lines = text.split(/(\r\n|\r|\n)/);
  const gone = new Set(doc[removed].map(([value]) => value));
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
  const next = doc.with({ [side]: old.slice(0, start) + text + old.slice(end), [name]: left.concat(combined, right) });
  return _recover(next, side, [a, b + text.length - (end - start)], records, moved);
}

export type Slot = { start: number; end: number; at: number };
/** A slot with what `land` needs: where the translated part before it ends and the one after it starts, on both sides. */
type InnerSlot = Slot & { before: Span | null; after: Span | null };

export type NoticeKind = 'align' | 'mixed' | 'manual' | 'order' | 'rewrite' | 'ambiguous' | 'mismatch' | 'blocked';
export type Notice = { kind: NoticeKind; first: number; last: number };

export type DoneRow = {
  start: number; end: number; origin: 'machine' | 'human'; target?: string; baseline?: string; refs?: Ref[];
};

export type Plan = { document: Document; pending: Slot[]; notices: Notice[]; done: DoneRow[] };
type InnerPlan = Plan & { pending: InnerSlot[] };

function _paragraphs(text: string): Span[] {
  if (!BLANK_LINE.test(text)) return _rows(text);
  return Array.from(text.matchAll(PARAGRAPH)).filter(m => hasInk(m[0])).map(m => [m.index, m.index + m[0].length]);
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

function _blocks(doc: Document, warn: Warn): [_Block[], Map<Owner, Target>, Span[]] {
  const layout = doc.source.replaceAll('\r', '\n');
  const live = new Set<Owner>();
  for (const p of doc.src) for (const key of p.owners) live.add(key);
  const targets = new Map<Owner, Target>();
  const manual: Span[] = [];
  const blocks: _Block[] = [];
  const written = _ranges(doc.tgt);
  for (const [x, y, p] of written) {
    if (!p.owners.length) manual.push([x, y]);
    for (const key of p.owners) {
      const span = targets.get(key);
      if (!span) targets.set(key, [x, y, p.original]);
      else {
        span[1] = y;
        span[2] = span[2] && p.original;
      }
    }
  }
  const revised = new Set<Owner>();
  for (const [key, [, , original]] of targets) if (!original && !live.has(key)) revised.add(key);
  if (revised.size) {
    for (const [x, y, p] of written) {
      if (p.owners.every(key => !live.has(key)) && p.owners.some(key => revised.has(key))) manual.push([x, y]);
    }
    manual.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  }
  let high = -1;
  const seen = new Set<Owner>();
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
      if (seen.has(key)) continue;
      const [from] = targets.get(key)!;
      if (from < high) {
        warn(a, b, 'order');
        changed = true;
      }
      high = Math.max(high, from);
      seen.add(key);
    }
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
  if (block.changed || units.length > 1 || unit.human || keys.some(key => !targets.get(key)![2])
      || (full && text !== strip(unit.target)) || counts[0] !== counts[1]) {
    row.origin = 'human';
    let base = full || (units.length === 1 && keys.length === unit.lines[0]) ? unit.baseline : null;
    if (!base && keys.every(key => key.baseline !== null)) {
      base = first.baseline;
      let stop = block.keys.get(first)![1];
      for (const key of keys.slice(1)) {
        const [start, end] = block.keys.get(key)!;
        base += (start >= stop ? s.slice(stop, start) : '\n') + key.baseline;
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
 * Workfile rows in source order, or null when the format cannot hold them.
 *
 * Crossed pairs merge until their translations are in order, and adjacent pairs with matching line counts share a row
 * (reopening pairs them line by line again). An untranslated row keeps only where it starts.
 */
export function export_alignments(doc: Document) {
  const s = doc.source;
  const t = doc.target;
  const rows: _Row[] = [];
  for (const block of _blocks(doc, () => {})[0]) {
    if (!block.keys.size) {
      rows.push([block.start, block.end, null, null]);
      continue;
    }
    let row: _Row = [block.start, block.end, block.left, block.right];
    for (;;) {
      const last = rows.findLastIndex(found => found[2] !== null);
      if (last < 0 || row[2]! >= rows[last]![3]!) break;
      const [a, , x, y] = rows[last]!;
      rows.splice(last);
      row = [a, row[1], Math.min(x!, row[2]!), Math.max(y!, row[3]!)];
    }
    rows.push(row);
  }

  const even = ([a, b, x, y]: _Row) => _rows(s.slice(a, b)).length === _rows(t.slice(x!, y!)).length;

  let joined: _Row[] = [];
  let open = false;
  for (const row of rows) {
    const prev = joined.at(-1);
    const fits = row[2] !== null && even(row);
    if (fits && open && !hasInk(s.slice(prev![1], row[0])) && !hasInk(t.slice(prev![3]!, row[2]!))
        && !_longer(s, prev![0], row[1]) && !_longer(t, prev![2]!, row[3]!)) {
      prev![1] = row[1];
      prev![3] = row[3];
    } else {
      joined.push([...row]);
      open = fits;
    }
  }
  if (joined.length > _MAX_ROWS) joined = joined.filter(row => row[2] !== null);
  if (joined.length > _MAX_ROWS
      || joined.some(([a, b, x, y]) => x !== null && (_longer(s, a, b) || _longer(t, x, y!)))) return null;

  const from = offsets(s);
  const to = offsets(t);
  const span = (text: string, at: ReturnType<typeof offsets>, a: number, b: number) => (
    { start: at.point(a), end: at.point(b), text: text.slice(a, b) });
  return joined.map(([a, b, x, y]) => ({
    source: span(s, from, a, x !== null ? b : Math.min(b, _forward(s, a, _MAX_ROW))),
    target: x === null ? null : span(t, to, x, y!),
  }));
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
    breaks ??= Array.from(s.matchAll(/\r\n|\r|\n/g), m => m.index);
    let first = bisect(breaks, a) + 1;
    if (kind === 'rewrite' && notices.at(-1)?.kind === kind && notices.at(-1)!.last + 1 === first) first = notices.pop()!.first;
    notices.push({ kind, first, last: bisect(breaks, Math.max(a, b - 1)) + 1 });
  };

  doc = _recover(_recover(doc, 'source'), 'target');
  const [blocks, targets, manual] = _blocks(doc, warn);
  const sourceLines = s.replaceAll('\r', '\n');
  const targetLines = t.replaceAll('\r', '\n');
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
      } else done.push({ start: a, end: b, origin: 'human' });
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
      let source = _paragraphs(s.slice(a, b));
      let written = _paragraphs(t.slice(x, y));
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
        const [first, second] = _pair(s.slice(a + u, a + v), t.slice(x + l, x + r), null, [], true);
        patches.push([a + u, a + v, first]);
        translations.push([x + l, x + r, second]);
      }
      continue;
    }
    let at = nxt ? Math.max(lo, rfind(targetLines, '\n', hi) + 1) : hi;
    if (!hasInk(t.slice(lo, hi)) && nxt && _break(s.slice(b, nxt.start))) {
      const sep = _break(s.slice(b, nxt.start));
      if (t.slice(lo, at).endsWith(sep) && (!prev || _break(t.slice(lo, at - sep.length)))) at -= sep.length;
    } else if (hasInk(t.slice(at, hi))) at = hi;
    const line = rfind(sourceLines, '\n', a) + 1;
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
  return { document: doc, pending, notices, done };
}

/** The planned document with each pending range marked, so that edits carry where it has gone. */
export function mark(result: Plan, request: unknown): Document {
  if (request === null || request === undefined) throw new Error('missing request identity');
  const at = offsets(result.document.source);
  const slots = result.pending.map((slot): Span => [at.unit(slot.start), at.unit(slot.end)]);
  let next = 0;
  let slot: Span | null = slots[next++] ?? null;
  let pos = 0;
  const parts: Piece[] = [];
  for (let part of result.document.src) {
    if (slot && pos >= slot[1]) slot = slots[next++] ?? null;
    if (slot && pos < slot[0] && slot[0] < pos + part.text.length) {
      // An indent can straddle the start of a slot; only its second half belongs to it.
      const [head, [rest]] = _cut([part], slot[0] - pos);
      append(parts, head);
      part = rest!;
      pos = slot[0];
    }
    parts.push(slot && slot[0] <= pos && pos < slot[1] ? { ...part, request, offset: pos } : part);
    pos += part.text.length;
  }
  return result.document.with({ src: parts });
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
  if (doc.source.slice(a, b) !== sent.slice(first, last)) return null;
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
    if (suffix && doc.target.startsWith(suffix, x)) suffix = '';
    const [source, written] = _pair(raw, text, null, refs);
    const added = _pieces(prefix).concat(written, _pieces(suffix));
    return doc.with({
      src: _bind(doc.src, [[a, b, source]]),
      target: doc.target.slice(0, x) + prefix + text + suffix + doc.target.slice(x),
      tgt: _bind(doc.tgt, [[x, x, added]]),
    });
  }
  return null;
}

/**
 * Write `text` over `x:y` of the translation as the translation of `a:b` of the source: a segment translated again, or a
 * pair the user aligned by hand (`human`).
 */
export function replace_pair(
  doc: Document, a: number, b: number, x: number, y: number, text: string, refs: readonly Ref[] = [], human = false,
): Document {
  const from = offsets(doc.source);
  const to = offsets(doc.target);
  const [start, end, left, right] = [from.unit(a), from.unit(b), to.unit(x), to.unit(y)];
  const [source, written] = _pair(doc.source.slice(start, end), text, null, refs, human);
  return doc.with({
    src: _bind(doc.src, [[start, end, source]]),
    target: doc.target.slice(0, left) + text + doc.target.slice(right),
    tgt: _bind(doc.tgt, [[left, right, written]]),
  });
}

/** Apply a hand-made alignment: rebuild, as the user's, only the pairs that differ from what the document holds. */
export function realign(doc: Document, alignments: readonly AlignmentRow[]): Document {
  const from = offsets(doc.source);
  const to = offsets(doc.target);
  const trim = (text: string, at: ReturnType<typeof offsets>, a: number, b: number): Span => {
    const cut = text.slice(at.unit(a), at.unit(b));
    // What is trimmed is whitespace, which has no surrogate pairs.
    return [a + cut.length - lstrip(cut).length, b - (cut.length - rstrip(cut).length)];
  };
  const key = (a: number, b: number, x: number, y: number) => `${trim(doc.source, from, a, b)};${trim(doc.target, to, x, y)}`;
  const held = new Set<string>();
  for (const row of export_alignments(doc) ?? []) {
    if (row.target) held.add(key(row.source.start, row.source.end, row.target.start, row.target.end));
  }
  for (const block of _blocks(doc, () => {})[0]) {
    if (block.keys.size) {
      held.add(key(from.point(block.start), from.point(block.end), to.point(block.left), to.point(block.right)));
    }
  }
  let now = doc;
  for (const [a, b, x, y] of _spans(doc.source, doc.target, alignments)) {
    if (held.has(key(a, b, x, y))) continue;
    const [start, end] = trim(doc.source, from, a, b);
    const [left, right] = trim(now.target, offsets(now.target), x, y);
    const at = offsets(now.target);
    now = replace_pair(now, start, end, left, right, now.target.slice(at.unit(left), at.unit(right)), [], true);
  }
  return now;
}
