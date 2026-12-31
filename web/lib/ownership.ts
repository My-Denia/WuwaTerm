// Native history owns the units. A document view names one journal position.
import { editorKernel } from './editor-kernel.js';
import { ManuscriptJournal, type Command } from './kernel-sessions.ts';
import type { ManuscriptStats, ManuscriptStep } from './wasm/index.mjs';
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

// The session exposes memory rows but no delivery hint. This read-only check
// never schedules work or changes a translation.
type Row = { id: string; source: Span; target: Span | null; trusted: boolean; protected: boolean; origin: string };
function delivery(doc: Document): DeliveryCheck | undefined {
  if (!doc.stats.machine || doc.stats.target_chars < 32 || doc.info.resumable) return;
  const rows = doc.query<Row[]>({ op: 'memory' });
  const source = offsets(doc.source), target = offsets(doc.target);
  const lines = (at: ReturnType<typeof offsets>, [a, b]: Span) =>
    at.text.slice(at.unit(a), at.unit(b)).split(/\r\n|[\r\n\v\f\x85\u2028\u2029]/u).map(strip).filter(Boolean);
  const letters = (s: string) => s.match(/\p{Alphabetic}/gu) ?? [];
  for (const [index, row] of rows.entries()) {
    const { id, source: s, target: t } = row;
    if (!row.trusted || row.protected || row.origin !== 'machine' || !t || t[1] - t[0] < 32) continue;
    const a = lines(source, s), b = lines(target, t);
    const answer = letters(b.join(''));
    if (answer.length >= 32 && answer.join('') === letters(a.join('')).join('')) return { index, id, source: s, target: t };
    const prev = rows[index - 1];
    if (b.length <= a.length || !prev?.trusted || prev.origin !== 'machine' || !prev.target || prev.target[1] > t[0]
      || strip(doc.target.slice(target.unit(prev.target[1]), target.unit(t[0])))) continue;
    const tail = lines(target, prev.target).at(-1);
    if (!tail || !b.includes(tail) || letters(tail).length < 32 || a.includes(lines(source, prev.source).at(-1)!)) continue;
    const base = target.unit(t[0]);
    const text = doc.target.slice(base, target.unit(t[1]));
    for (const line of text.matchAll(/[^\r\n\v\f\x85\u2028\u2029]+/gu)) {
      if (strip(line[0]) !== tail) continue;
      const start = target.point(base + line.index + line[0].indexOf(tail));
      return { index, id, source: s, target: t, focus: [start, start + offsets(tail).length] };
    }
  }
}

export class Document {
  readonly source: string;
  readonly target: string;
  readonly info: Info;
  readonly stats: ManuscriptStats;
  readonly request: unknown;
  readonly revision: object;
  readonly restoredProtection: boolean;
  readonly delta?: ManuscriptStep['delta'];
  readonly journal: ManuscriptJournal;
  readonly position: number;
  readonly step: number;

  private constructor(texts: Texts, journal: ManuscriptJournal, id: string, previous?: Document,
    command?: Command, step?: ManuscriptStep, token?: unknown) {
    this.source = texts.source;
    this.target = texts.target;
    this.request = token;
    this.step = step?.step_id ?? previous?.step ?? 0;
    const live = command && previous ? journal.record(previous.position, command, this.step) : null;
    this.journal = live?.owner ?? journal;
    this.position = live?.position ?? 0;
    this.delta = step?.delta;
    const op = command?.op;
    this.revision = op === 'mark' && previous ? previous.revision : {};
    const stats = this.stats = this.session.unitStats();
    const overview = () => this.overview;
    const check = () => this.deliveryCheck;
    this.info = {
      id, count: stats.total, linked: stats.linked > 0, inferred: stats.inferred, segmented: stats.segmented,
      get resumable() { return overview().insert || overview().replace; },
      get pending() { return this.resumable || overview().unresolved > 0; },
      get unchanged() { return check()?.focus ? undefined : check(); },
      get repeated() { return check()?.focus ? check() : undefined; },
    };
    const restored = op === 'restore_protection' || (op !== 'replace_target' && !!previous?.restoredProtection);
    this.restoredProtection = restored && (!this.info.linked || (op !== 'restore_protection' && op !== 'align')
      || this.query<[AlignmentCell[], AlignmentCell[]]>({ op: 'layout' })[1].some(c => c.kind === 'loose' || c.kind === 'proposal'));
  }
  get session() { return this.journal.at(this.position); }
  get inferred() { return this.stats.inferred; }
  #check?: DeliveryCheck | null;
  get deliveryCheck() {
    if (this.#check === undefined) this.#check = delivery(this) ?? null;
    return this.#check ?? undefined;
  }
  #overview?: Overview;
  #plan?: Plan;
  get overview() { return this.#overview ??= this.query<Overview>({ op: 'overview' }); }
  get planned() { return this.#plan ??= this.session.plan() as Plan; }
  static open(source: string, target: string, fields: { state?: object; [key: string]: unknown }) {
    const key = Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    const journal = new ManuscriptJournal(editorKernel(), { source, target, ...fields, key });
    const id = (fields.state as { document?: string })?.document ?? key;
    return new Document({ source, target }, journal, id);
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
  query<T>(action: Command): T {
    return this.session.request(action) as T;
  }
  reading(side: Side, at: number) {
    return this.info.linked ? this.session.reading(side, at) : null;
  }
  change(action: Command, texts: Texts = this, token = this.request) {
    const step = this.query<ManuscriptStep | undefined>(action);
    return this.advance(action, step, texts, token);
  }
  advance(action: Command, step: ManuscriptStep | undefined, texts: Texts, token: unknown) {
    return new Document(texts, this.journal, this.info.id, this, action, step, token);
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
  const session = doc.session;
  const e = edits[0]!;
  const step = edits.length === 1 && !e.transfer && !e.inferred && !e.pasted
    ? session.editText(e.side, e.start, e.end, e.text) : session.editBatch([...edits]);
  const texts = typeof value === 'object' ? value : { source: doc.source, target: doc.target };
  if (typeof value !== 'object') for (const field of new Set(edits.map(e => e.side))) {
    texts[field] = session.request({ op: 'text', side: field }) as string;
  }
  return doc.advance({ op: 'edit', edits }, step, texts, doc.request);
}

export function plan(doc: Document, { split = false } = {}): Plan {
  return split ? doc.session.plan(true) as Plan : doc.planned;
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
  const command = { op: 'reuse', matches };
  const step = doc.query<ManuscriptStep>(command);
  const at = offsets(doc.target);
  const chunks: string[] = [];
  const splices: ReviewEdit[] = [];
  let cursor = 0;
  for (const { start, end, text } of step.splices.reverse()) {
    chunks.push(doc.target.slice(cursor, at.unit(start)), text);
    cursor = at.unit(end);
    splices.push({
      start: scalarOffset(start), oldEnd: scalarOffset(end), newEnd: scalarOffset(start + offsets(text).length),
    });
  }
  chunks.push(doc.target.slice(cursor));
  const target = chunks.join('');
  return { splices, document: doc.advance(command, step, { source: doc.source, target }, undefined) };
}

export function land_over(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number,
  text: string, refs: readonly Ref[] = [], human = false,
): Landing | null {
  if (request == null || request !== doc.request) return null;
  const from = typeof sent === 'string' ? offsets(sent) : sent;
  if (!(0 <= start && start < end && end <= from.length)) return null;
  const reply = { range: [start, end] as Span, sent: from.text.slice(from.unit(start), from.unit(end)), text, refs: [...refs], human };
  const result = doc.session.land(reply);
  if (!result) return null;
  const value = result.landing as Omit<Landing, 'document'>;
  const target = replace(doc.target, value.at, value.over?.[1] ?? value.at, value.written);
  return { ...value, document: doc.advance({ op: 'land', ...reply }, result.step, { source: doc.source, target }, request) };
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
