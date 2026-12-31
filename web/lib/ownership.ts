// Both editors own their native text and selection. Only a transaction's
// scalar delta crosses the WASM boundary. History retains snapshot references.
import { editorKernel, openManuscript } from './editor-kernel.js';
import type { ManuscriptSnapshot } from './wasm/index.mjs';
import { offsets } from './editor-coords.ts';
import { scalarOffset, type Splice as ReviewEdit } from './workbench-model.ts';
export { offsets };

export type Ref = { kind: string; source: string; target: string };
type Side = 'source' | 'target';
type Span = [number, number];
// Python's `str.isspace()`, which is not JavaScript's `\s`: it has U+001C–U+001F and U+0085, and not U+FEFF.
const OTHER = '\\t\\v\\f\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const WHITE = `${OTHER}\\r\\n`;
export const SPACE = new RegExp(`[${WHITE}]`);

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
export type SeedUnit = {
  start: number; end: number; left: number; right: number; baseline?: string | null; refs?: readonly Ref[];
  human?: boolean; drafted?: boolean;
};

export type AlignmentRow = { source: { start: number; end: number }; target: { start: number; end: number } | null };

export type Slot = { start: number; end: number; at: number; replace?: [number, number] };
/** `kept` is raised by the run, not by `plan`: translation a reopened manuscript already holds, on its first press. */
export type NoticeKind = 'align' | 'counted' | 'order' | 'rewrite' | 'changed' | 'short' | 'ambiguous' | 'mismatch' | 'blocked';
export type Notice = { kind: NoticeKind; first: number; last: number };

export type DoneRow = {
  start: number; end: number; origin: 'machine' | 'human'; target?: string; baseline?: string; refs?: Ref[];
};

export type AlignmentCell = {
  span: Span; other: number | null; divisions?: number;
  kind: 'proposal' | 'linked' | 'uncertain' | 'omitted' | 'loose' | 'pending' | 'changed';
};
export type Splice = { side: Side; start: number; end: number; text: string; transfer?: string; pasted?: boolean; inferred?: boolean };
export type PairAction = 'align' | 'order' | 'release' | 'pending' | 'omit' | 'confirm';
export type Plan = {
  pending: Slot[]; notices: Notice[]; done: DoneRow[];
  unresolved: Span[]; proposed: AlignmentRow[]; omitted: Span[];
};
type DeliveryCheck = { id: string; index: number; source: Span; target: Span; focus?: Span };
type Info = Readonly<{
  id: string; count: number; linked: boolean; inferred: boolean; pending: boolean; resumable: boolean; segmented: boolean;
  unchanged?: DeliveryCheck;
  repeated?: DeliveryCheck;
}>;
type Overview = Readonly<{
  notices: Notice[]; proposed: number; omitted: number; unresolved: number; insert: boolean; replace: boolean;
}>;
type Texts = { source: string; target: string };

export class Document {
  readonly source: string;
  readonly target: string;
  readonly snapshot: ManuscriptSnapshot;
  readonly info: Info;
  readonly request: unknown;
  // A dispatch ticket changes the request that can write, not the document
  // seen by a proofreader, a draft save or an undo step.
  readonly revision: object;
  // Only legacy protection restored outside linked units needs a separate file field.
  readonly restoredProtection: boolean;
  constructor(texts: Texts, snapshot: ManuscriptSnapshot, info: Info, request?: unknown, previous?: Document, op?: string) {
    this.revision = op === 'mark' && previous ? previous.revision : {};
    this.source = texts.source;
    this.target = texts.target;
    this.snapshot = snapshot;
    this.info = info;
    this.request = request;
    const restored = op === 'restore_protection' || (op !== 'replace_target' && !!previous?.restoredProtection);
    this.restoredProtection = restored && (!info.linked || (op !== 'restore_protection' && op !== 'align')
      || this.query<[AlignmentCell[], AlignmentCell[]]>({ op: 'layout' })[1].some(c => c.kind === 'loose' || c.kind === 'proposal'));
  }
  get inferred() { return this.info.inferred; }
  get deliveryCheck() { return this.info.unchanged ?? this.info.repeated; }
  // These views live only as long as the immutable revision they describe.
  // Showing progress must not retain every completed translation on undo.
  #overview?: Overview;
  #plan?: Plan;
  get overview() { return this.#overview ??= this.query<Overview>({ op: 'overview' }); }
  get planned() { return this.#plan ??= this.query<Plan>({ op: 'plan' }); }
  static open(source: string, target: string, fields: object) {
    // Each editing session needs a fresh namespace for future insertions.
    const key = Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    const [snapshot, info] = openManuscript<Info>(source, target, fields, key);
    return new Document({ source, target }, snapshot, info);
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
  /** Nearest trusted pair, in reading order from this side. It can be outside a gap. */
  reading(side: Side, at: number) {
    return this.info.linked ? this.query<[Span, Span] | null>({ op: 'reading', side, at }) : null;
  }
  change<T extends { op: string }>(action: T, texts: Texts = this, token = this.request) {
    const [snapshot, [info]] = this.run<null>(action);
    return new Document(texts, snapshot!, info!, token, this, action.op);
  }
}

/** Scalar coordinates in the original text, never the intermediate drafts. */
export function reviewPositions(edits: readonly number[][], ranges: readonly number[][]): [number, number, boolean][] {
  if (!ranges.length) return [];
  return editorKernel().manuscript<Info, [number, number, boolean][]>(null,
    { op: 'review_positions', edits, ranges })[1][1];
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
  const [snapshot, [info]] = doc.run<null>({ op: 'edit', edits });
  const texts = { source: doc.source, target: doc.target };
  for (const field of new Set(edits.map(e => e.side))) {
    texts[field] = snapshot!.kernel.manuscript<Info, string>(snapshot, { op: 'text', side: field })[1][1];
  }
  return new Document(texts, snapshot!, info!, doc.request, doc);
}

export function plan(doc: Document, { split = false } = {}): Plan {
  return split ? doc.query<Plan>({ op: 'plan', split }) : doc.planned;
}

export function translation_of(doc: Document, a: number, b: number): Span | [] | null {
  return doc.query<(Span | [] | null)[]>({ op: 'translations', ranges: [[a, b]] })[0] ?? null;
}

export function asked(doc: Document, request: unknown): boolean {
  return request != null && request === doc.request && doc.query<boolean>({ op: 'asked' });
}
export function mark(document: Document, request: unknown, scope?: readonly { start: number; end: number }[], over?: Span) {
  if (request == null) throw new Error('Missing translation request');
  return document.change({ op: 'mark', over, ranges: scope?.map(r => [r.start, r.end]) }, document, request);
}

type Landing = {
  document: Document; source: Span; at: number; over: Span | null; prefix: string; suffix: string; written: string;
};
export type Reuse = readonly [Span, Span | null, string];
export function reuse(doc: Document, matches: Reuse[]) {
  const [snapshot, [info, changes]] = doc.run<[number, number, string][]>({ op: 'reuse', matches });
  const at = offsets(doc.target);
  const chunks: string[] = [];
  const splices: ReviewEdit[] = [];
  let cursor = 0;
  for (const [start, end, text] of changes) {
    chunks.push(doc.target.slice(cursor, at.unit(start)), text);
    cursor = at.unit(end);
    splices.push({
      start: scalarOffset(start), oldEnd: scalarOffset(end), newEnd: scalarOffset(start + offsets(text).length),
    });
  }
  chunks.push(doc.target.slice(cursor));
  const target = chunks.join('');
  return { splices, document: new Document({ source: doc.source, target }, snapshot!, info!, undefined, doc) };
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
  return { ...value, document: new Document({ source: doc.source, target }, snapshot, info!, request, doc) };
}

export function land(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number,
  text: string, refs: readonly Ref[] = [],
) {
  return land_over(doc, request, sent, start, end, text, refs)?.document ?? null;
}

export function realign(doc: Document, pairs: readonly AlignmentRow[], action: PairAction = 'align') {
  return pairs.length ? doc.change({ op: 'align', pairs, action }) : doc;
}
