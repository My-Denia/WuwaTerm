// The native session owns text, units and their journal.
import { manuscriptKernel } from './editor-kernel.js';
import type { ManuscriptFormatEnvelope, ManuscriptSessionHandle, ManuscriptStep } from './wasm/index.mjs';
import { offsets } from './text-offsets.js';
export type { ManuscriptSessionHandle, ManuscriptStep };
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

export function openSession(source: string, target = '', fields: {
  state?: object; units?: SeedUnit[]; alignments?: AlignmentRow[] | null; confirmed?: Span[];
  format_envelope?: ManuscriptFormatEnvelope | null;
} = {}) {
  const key = Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
  return manuscriptKernel().openManuscriptSession({ source, target, key, ...fields });
}

export function query<T>(session: ManuscriptSessionHandle, command: Parameters<ManuscriptSessionHandle['request']>[0]): T {
  return session.request(command) as T;
}

export type HistoryGroup = { end?: () => void; interrupted?: boolean };
const groups = new WeakMap<ManuscriptSessionHandle, HistoryGroup>();
const writeEpochs = new WeakMap<ManuscriptSessionHandle, number>();

export function sessionWriteEpoch(session: ManuscriptSessionHandle): number {
  return writeEpochs.get(session) ?? 0;
}

export function markSessionMutated(session: ManuscriptSessionHandle): void {
  writeEpochs.set(session, (writeEpochs.get(session) ?? 0) + 1);
}

// Only one writer can group edits at a time. A stream interrupted by a
// local command must start a new transaction on its next delivery.
export function groupWrites(session: ManuscriptSessionHandle, group?: HistoryGroup) {
  markSessionMutated(session);
  const previous = groups.get(session);
  if (previous === group) return;
  previous?.end?.();
  if (!group) return;
  session.beginGroup();
  groups.set(session, group);
  group.end = () => {
    session.endGroup();
    groups.delete(session);
    group.end = undefined;
    group.interrupted = true;
  };
}

export function replayText(text: string, side: Side, step: ManuscriptStep) {
  for (const edit of step.utf16_splices ?? []) {
    if (edit.side === side) text = text.slice(0, edit.from_u16) + edit.text + text.slice(edit.to_u16);
  }
  return text;
}

export type Landing = { source: Span; at: number; over: Span | null; prefix: string; suffix: string; written: string };
export type Reuse = readonly [Span, Span | null, string];
export function land(
  session: ManuscriptSessionHandle, target: string, sent: string | ReturnType<typeof offsets>, start: number, end: number,
  text: string, refs: readonly Ref[] = [], human = false, group?: HistoryGroup,
) {
  const from = typeof sent === 'string' ? offsets(sent) : sent;
  if (!(0 <= start && start < end && end <= from.length)) return null;
  groupWrites(session, group);
  const result = session.land({ range: [start, end], sent: from.text.slice(from.unit(start), from.unit(end)), text, refs: [...refs], human });
  if (!result) return null;
  const value = result.landing as Landing;
  return { ...value, step: result.step, target: replayText(target, 'target', result.step) };
}
