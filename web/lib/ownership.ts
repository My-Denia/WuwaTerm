// Native history owns the units. A document view names one journal position.
import { manuscriptKernel } from './editor-kernel.js';
import type { ManuscriptInfo, ManuscriptSessionHandle, ManuscriptStats, ManuscriptStep } from './wasm/index.mjs';
import { offsets } from './text-offsets.js';
import { scalarOffset, type Splice as ReviewEdit } from './workbench-model.ts';
export { offsets };

export type Ref = { kind: string; source: string; target: string };
type Side = 'source' | 'target';
type Span = [number, number];
// Python's `str.isspace()`, which is not JavaScript's `\s`: it has U+001C–U+001F and U+0085, and not U+FEFF.
const OTHER = '\\t\\v\\f\\x1c-\\x20\\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000';
const WHITE = `${OTHER}\\r\\n`;
const SPACE = new RegExp(`[${WHITE}]`);
export function strip(text: string): string {
  let a = 0, b = text.length;
  while (a < b && SPACE.test(text[a]!)) a++;
  while (b > a && SPACE.test(text[b - 1]!)) b--;
  return text.slice(a, b);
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
type Overview = Readonly<{
  notices: Notice[]; proposed: number; omitted: number; unresolved: number; insert: boolean; replace: boolean;
}>;
type Texts = { source: string; target: string };

type Command = Parameters<ManuscriptSessionHandle['request']>[0];
export type HistoryGroup = { end?: () => void; interrupted?: boolean };
type Session = { group?: HistoryGroup; handle: ManuscriptSessionHandle | null; step: number; revision?: object };

export class Document {
  readonly source: string;
  readonly target: string;
  readonly info: ManuscriptInfo;
  readonly stats: ManuscriptStats;
  readonly request: unknown;
  readonly revision: object;
  readonly restoredProtection: boolean;
  readonly review?: ManuscriptStep['review'];
  readonly step: number;
  readonly owner: Session;

  private constructor(texts: Texts, owner: Session, previous?: Document, op?: string, step?: ManuscriptStep, token?: unknown) {
    this.source = texts.source;
    this.target = texts.target;
    this.request = token;
    this.owner = owner;
    this.step = owner.step = step?.step_id ?? owner.step;
    this.review = step?.review;
    this.revision = owner.revision = op === 'mark' && previous ? previous.revision : {};
    this.stats = step?.stats ?? previous?.stats ?? this.session.unitStats();
    this.info = step?.info ?? previous?.info ?? this.session.info();
    const restored = op === 'restore_protection' || (op !== 'replace_target' && !!previous?.restoredProtection);
    this.restoredProtection = restored && (!this.info.linked || (op !== 'restore_protection' && op !== 'align')
      || this.query<[AlignmentCell[], AlignmentCell[]]>({ op: 'layout' })[1].some(c => c.kind === 'loose' || c.kind === 'proposal'));
  }
  get current() { return this.step === this.owner.step && this.revision === this.owner.revision; }
  get session() {
    if (!this.current) throw new Error('Stale manuscript revision');
    if (!this.owner.handle) throw new Error('Closed manuscript');
    return this.owner.handle;
  }
  free() {
    this.owner.group?.end?.();
    this.owner.handle?.free();
    this.owner.handle = null;
  }
  get inferred() { return this.stats.inferred; }
  get deliveryCheck() {
    const hint = this.info.unchanged ?? this.info.repeated;
    return hint?.source && hint.target ? { ...hint, source: hint.source, target: hint.target, focus: this.info.repeated?.focus } : undefined;
  }
  #overview?: Overview;
  #plan?: Plan;
  get overview() { return this.#overview ??= this.session.overview() as Overview; }
  get planned() { return this.#plan ??= this.session.plan() as Plan; }

  // Only explicit history navigation and IME replacement move the cursor.
  // A read of a deferred view never undoes an edit.
  restore(group?: HistoryGroup) {
    const { owner, step } = this;
    const handle = owner.handle;
    if (!handle) throw new Error('Closed manuscript');
    if (owner.step === step && !this.current) throw new Error('Stale manuscript revision');
    if (owner.group !== group || owner.step !== step) owner.group?.end?.();
    const restored = owner.step > step ? handle.undoTo(step) : owner.step < step ? handle.redoTo(step) : undefined;
    if (restored) owner.step = restored.step_id;
    if (owner.step !== step) throw new Error('Unreachable manuscript revision');
    owner.revision = this.revision;
    // A user edit interrupts a stream. Its next delivery starts another step.
    if (group && !owner.group) {
      handle.beginGroup();
      owner.group = group;
      group.end = () => {
        if (owner.step !== step) group.interrupted = true;
        owner.group = undefined;
        group.end = undefined;
        handle.endGroup();
      };
    }
    return restored?.splices ?? [];
  }

  static open(source: string, target: string, fields: { state?: object; [key: string]: unknown }) {
    const key = Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
    const handle = manuscriptKernel().openManuscriptSession({ source, target, ...fields, key });
    try {
      return new Document({ source, target }, { handle, step: 0 });
    } catch (error) {
      handle.free();
      throw error;
    }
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
  change(action: Command, texts: Texts = this, token = this.request, group?: HistoryGroup) {
    this.restore(group);
    const step = this.query<ManuscriptStep | undefined>(action);
    return this.advance(action, step, texts, token);
  }
  advance(action: Command, step: ManuscriptStep | undefined, texts: Texts, token: unknown) {
    return new Document(texts, this.owner, this, action.op, step, token);
  }
}

function replace(before: string, a: number, b: number, text: string) {
  const index = offsets(before);
  return before.slice(0, index.unit(a)) + text + before.slice(index.unit(b));
}

export function edit(doc: Document, side: Side, start: number, end: number, text: string): Document;
export function edit(doc: Document, splices: readonly Splice[], texts?: Texts, coalesce?: boolean | HistoryGroup): Document;
export function edit(doc: Document, side: Side | readonly Splice[], value?: number | Texts, end: number | boolean | HistoryGroup = 0, text = '') {
  const edits = typeof side === 'string' ? [{ side, start: value as number, end: end as number, text }] : side;
  doc.restore(edits.length && typeof end === 'object' ? end : undefined);
  if (!edits.length) return doc;
  const session = doc.session;
  const e = edits[0]!;
  const step = edits.length === 1 && !e.transfer && !e.inferred && !e.pasted
    ? session.editText(e.side, e.start, e.end, e.text, end === true) : session.editBatch([...edits], end === true);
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
export function mark(document: Document, request: unknown, scope?: readonly { start: number; end: number }[], over?: Span, group?: HistoryGroup) {
  if (request == null) throw new Error('Missing translation request');
  return document.change({ op: 'mark', over, ranges: scope?.map(r => [r.start, r.end]) }, document, request, group?.end ? group : undefined);
}

type Landing = {
  document: Document; source: Span; at: number; over: Span | null; prefix: string; suffix: string; written: string;
};
export type Reuse = readonly [Span, Span | null, string];
export function reuse(doc: Document, matches: Reuse[], group?: HistoryGroup) {
  const command = { op: 'reuse', matches };
  doc.restore(group);
  const step = doc.query<ManuscriptStep>(command);
  const target = doc.query<string>({ op: 'text', side: 'target' });
  const splices: ReviewEdit[] = step.splices.reverse().map(({ start, end, text }) => ({
    start: scalarOffset(start), oldEnd: scalarOffset(end), newEnd: scalarOffset(start + offsets(text).length),
  }));
  return { splices, document: doc.advance(command, step, { source: doc.source, target }, undefined) };
}

export function land_over(
  doc: Document, request: unknown, sent: string | ReturnType<typeof offsets>, start: number, end: number,
  text: string, refs: readonly Ref[] = [], human = false, group?: HistoryGroup,
): Landing | null {
  if (request == null || request !== doc.request) return null;
  const from = typeof sent === 'string' ? offsets(sent) : sent;
  if (!(0 <= start && start < end && end <= from.length)) return null;
  const reply = { range: [start, end] as Span, sent: from.text.slice(from.unit(start), from.unit(end)), text, refs: [...refs], human };
  const continuing = group?.end;
  doc.restore(group);
  const result = doc.session.land(reply);
  if (!result) {
    if (!continuing) group?.end?.();
    return null;
  }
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
