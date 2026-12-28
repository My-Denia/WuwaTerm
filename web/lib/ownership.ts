// Both editors own their native text and selection. Only a transaction's
// scalar delta crosses the WASM boundary. History retains snapshot references.
import { editorKernel } from './structure-worker-client.ts';
import type { ManuscriptSnapshot } from './wasm/index.mjs';
import { offsets } from './editor-coords.ts';
export { offsets };

export type Ref = { kind: string; source: string; target: string };
type Side = 'source' | 'target';
type Span = [number, number];
type Range_ = { start: number; end: number };
// Python's `str.isspace()`, which is not JavaScript's `\s`: it has U+001C–U+001F and U+0085, and not U+FEFF.
const OTHER = '\\t\\v\\f\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const WHITE = `${OTHER}\\r\\n`;
export const SPACE = new RegExp(`[${WHITE}]`);
const ROWS = new RegExp(`[^${WHITE}](?:[^\\r\\n]*[^${WHITE}])?`, 'g');
const _NEWLINE = /\r\n|\r|\n/g;
const INK = new RegExp(`[^${WHITE}]`);
// A line with nothing but spaces; CRLF is one break, never two.
const BLANK_LINE = new RegExp(`(?:\\r\\n|\\r(?!\\n)|\\n)[${OTHER}]*(?:\\r\\n|\\r|\\n)`);
const _LINE = `[${OTHER}]*[^${WHITE}][^\\r\\n]*`;
const PARAGRAPH = new RegExp(`${_LINE}(?:(?:\\r\\n|\\r|\\n)${_LINE})*`, 'g');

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
export function _rows(text: string): Span[] {
  return Array.from(text.matchAll(ROWS), match => [match.index, match.index + match[0].length]);
}
export type SeedUnit = {
  start: number; end: number; left: number; right: number; baseline?: string | null; refs?: readonly Ref[];
  human?: boolean; drafted?: boolean;
};

export type AlignmentRow = { source: { start: number; end: number }; target: { start: number; end: number } | null };

export type Slot = { start: number; end: number; at: number; replace?: [number, number] };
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
function _paragraphs(text: string, blank = BLANK_LINE.test(text)): Span[] {
  if (!blank) return _rows(text);
  return Array.from(text.matchAll(PARAGRAPH), m => [m.index, m.index + m[0].length]);
}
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
export type Line = Readonly<{ start: number; end: number; by: 'machine' | 'edited' | 'hand'; stood: Stood | null }>;
export const MANUAL = { origin: 'manual', source_hash: null, direction: null } as const;

type Stood = Readonly<{ kept: unknown }>;
export type Splice = { side: Side; start: number; end: number; text: string; hand?: boolean };
export type PairAction = 'align' | 'release' | 'pending' | 'omit' | 'confirm';
export type Plan = {
  document: Document; pending: Slot[]; notices: Notice[]; done: DoneRow[]; short: Short[];
  unresolved: Span[]; proposed: AlignmentRow[]; omitted: Span[];
};
type Info = Readonly<{ id: string; guarded: boolean; linked: boolean; inferred: boolean; pending: boolean }>;
type Texts = { source: string; target: string };

function key() {
  return Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
}

export class Document {
  readonly source: string;
  readonly target: string;
  readonly snapshot: ManuscriptSnapshot;
  readonly info: Info;
  readonly request: unknown;
  constructor(texts: Texts, snapshot: ManuscriptSnapshot, info: Info, request?: unknown) {
    this.source = texts.source;
    this.target = texts.target;
    this.snapshot = snapshot;
    this.info = info;
    this.request = request;
  }
  get inferred() { return this.info.inferred; }
  static open(source: string, target: string, fields: object) {
    const [snapshot, [info]] = editorKernel().manuscript<Info, null>(null,
      { op: 'open', key: key(), source, target, ...fields });
    return new Document({ source, target }, snapshot!, info!);
  }
  static reopen(
    source: string, target: string, alignments: readonly AlignmentRow[] | null = null,
    confirmed: readonly (readonly [number, number])[] = [],
  ) {
    return Document.open(source, target, { alignments, confirmed });
  }
  static seed(source: string, target = '', units: readonly SeedUnit[] = []) {
    return Document.open(source, target, { units });
  }
  run<T>(action: object) {
    return this.snapshot.kernel.manuscript<Info, T>(this.snapshot, action);
  }
  query<T>(action: object): T {
    return this.run<T>(action)[1][1];
  }
  change(action: object, texts: Texts = this, token = this.request) {
    const [snapshot, [info]] = this.run<null>(action);
    return new Document(texts, snapshot!, info!, token);
  }
}

function replace(before: string, a: number, b: number, text: string) {
  const index = offsets(before);
  return before.slice(0, index.unit(a)) + text + before.slice(index.unit(b));
}

export function edit(doc: Document, side: Side, start: number, end: number, text: string): Document;
export function edit(doc: Document, splices: readonly Splice[], texts?: Texts): Document;
export function edit(doc: Document, side: Side | readonly Splice[], value?: number | Texts, end = 0, text = '') {
  const edits = typeof side === 'string' ? [{ side, start: value as number, end, text }] : side;
  if (!edits.length) return doc;
  if (typeof value === 'object') return doc.change({ op: 'edit', edits }, value);
  const texts = { source: doc.source, target: doc.target };
  for (const { side, start, end, text } of edits) texts[side] = replace(texts[side], start, end, text);
  return doc.change({ op: 'edit', edits }, texts);
}

const plans = new WeakMap<Document, Plan>();
export function plan(doc: Document, rule: Rule = {}): Plan {
  const m = rule.missing;
  const found = !m && plans.get(doc);
  if (found) return found;
  const [snapshot, [info, value]] = doc.run<Omit<Plan, 'document'>>({ op: 'plan', missing: m && [m.start, m.count] });
  const document = snapshot ? new Document(doc, snapshot, info!) : doc;
  const result = { document, ...value };
  plans.set(document, result);
  return result;
}

export function translation_of(doc: Document, a: number, b: number): Span | [] | null {
  return doc.query<(Span | [] | null)[]>({ op: 'translations', ranges: [[a, b]] })[0] ?? null;
}

export function asked(doc: Document, request: unknown): boolean {
  return request != null && request === doc.request && doc.query<boolean>({ op: 'asked' });
}
export function mark({ document }: Plan, request: unknown) {
  if (request == null) throw new Error('Missing translation request');
  return document.change({ op: 'mark' }, document, request);
}

type Landing = {
  document: Document; source: Span; at: number; over: Span | null; prefix: string; suffix: string; written: string;
};
export type Reuse = readonly [Span, Span | null, string];
export function reuse(doc: Document, matches: Reuse[]) {
  const [snapshot, [info, writes]] = doc.run<Omit<Landing, 'document'>[]>({ op: 'reuse', matches });
  const target = snapshot!.kernel.manuscript<Info, string>(snapshot, { op: 'text', side: 'target' })[1][1];
  return { writes, document: new Document({ source: doc.source, target }, snapshot!, info!) };
}

export function land_over(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number,
  text: string, refs: readonly Ref[] = [], human = false,
): Landing | null {
  if (request == null || request !== doc.request) return null;
  const from = typeof sent === 'string' ? offsets(sent) : sent;
  if (!(0 <= start && start < end && end <= from.length)) return null;
  const [snapshot, [info, value]] = doc.run<Omit<Landing, 'document'> | null>({
    op: 'land', range: [start, end], sent: from.text.slice(from.unit(start), from.unit(end)), text, refs, human,
  });
  if (!snapshot || !value) return null;
  const target = replace(doc.target, value.at, value.over?.[1] ?? value.at, value.written);
  return { ...value, document: new Document({ source: doc.source, target }, snapshot, info!, request) };
}

export function land(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number,
  text: string, refs: readonly Ref[] = [],
) {
  return land_over(doc, request, sent, start, end, text, refs)?.document ?? null;
}
export function replace_pair(
  doc: Document, a: number, b: number, x: number, y: number, text: string, refs: readonly Ref[] = [], human = false,
  inside?: Span,
) {
  const [snapshot, [info, written]] = doc.run<string>({
    op: 'write', source: [a, b], over: [x, y], written: text, inside, refs, human,
  });
  return new Document({ source: doc.source, target: replace(doc.target, x, y, written) }, snapshot!, info!, doc.request);
}

export function realign(doc: Document, pairs: readonly AlignmentRow[], action: PairAction = 'align') {
  return pairs.length ? doc.change({ op: 'align', pairs, action }) : doc;
}

export function proposedPairs(doc: Document) {
  const at = (text: string, r: Range_): Span => [offsets(text).unit(r.start), offsets(text).unit(r.end)];
  return plan(doc).proposed.map(p => ({ source: at(doc.source, p.source), target: at(doc.target, p.target!) }));
}

const lines = new WeakMap<Document, readonly Line[]>();
export function target_lines(doc: Document): readonly Line[] {
  const cached = lines.get(doc);
  if (cached) return cached;
  const rows = doc.query<(Omit<Line, 'stood'> & { stood: [unknown] | null })[]>({ op: 'lines' });
  const result = rows.map(line => ({ ...line, stood: line.stood && { kept: line.stood[0] } }));
  lines.set(doc, result);
  return result;
}
export function stand(doc: Document, kept: (line: Line, index: number) => unknown) {
  const marks = target_lines(doc).flatMap((line, i) => {
    const value = kept(line, i);
    return value === undefined ? [] : [[[line.start, line.end], value]];
  });
  return marks.length ? doc.change({ op: 'approve', marks }) : doc;
}
export const guarded = (doc: Document) => doc.info.guarded;
