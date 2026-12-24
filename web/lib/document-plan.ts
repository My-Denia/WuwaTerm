// What the workbench sends `POST /v1/documents/translations`, built from the manuscript. Core cuts units, derives context and
// names, and ranks references; this module only says which source ranges are translated, by whom, and what the user chose.
// Every offset is a Unicode scalar index. Zero React imports.
import { directionOf } from './direction.js';
import { sanitizeEntityProfiles } from './entity-profiles.ts';
import { segmentInputs } from './long-review.ts';
import { MAX_ALIGNMENTS, validAlignments } from './manuscript.js';
import { core, pairSegments, paragraphRanges, segmentText } from './segmentation.ts';
import { diffSplice, mapRegion, shiftSpan } from './semantic-run.js';
import { selectUserGlossaryReferences, type TermbaseEntry } from './termbase.ts';
import { segmentParagraphs } from './tm-segment.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import { selectTmFewShotReferences, type TmSimilarIndex } from './translation-memory.ts';
import { scalarOffset, type Draft, type PromptReferenceItem } from './workbench-model.ts';
import type { TranslationBaseline } from './workbench-store.ts';

export type Range = { start: number; end: number };
export type DocumentRef = { kind: string; source: string; target: string };

/**
 * A translated part of this session's manuscript, one unit as Core delivered it unless an edit has split it or run it
 * together with others. It follows the edits and goes only when its source or its translation is emptied. Never saved: a
 * reopened manuscript is read from its own text.
 */
export type LedgerEntry = {
  /** The units of Core it comes from, as `start:end`; more than one once an edit has run several together. */
  units: readonly string[];
  /** The source range it translates. */
  start: number;
  end: number;
  /** Where its translation, without outer whitespace, is in the target now. */
  at: Range;
  /** What the model wrote there; absent for a part that was read from the manuscript itself. */
  text?: string;
  /** The source texts it was written from, under which the page remembers their references. */
  sources: readonly string[];
  /** The user ran it together with another: the translation is theirs. */
  user?: boolean;
};

/** A translated part of the manuscript, read for `done`. */
export type Translated = {
  start: number;
  end: number;
  at: Range;
  /** What was written here before the user touched it, when the draft itself tells: a unit's receipt, or a cut of those. */
  machine?: string;
  /** The source texts a receipt was written from, when an edit may have changed the range since. */
  sources?: readonly string[];
  /** The user's own, whatever the text says. */
  human?: boolean;
};

const chars = (text: string) => Array.from(text);
const cut = (list: readonly string[], range: Range) => list.slice(range.start, range.end).join('');
const blank = (list: readonly string[], start: number, end: number) => !cut(list, { start, end }).trim();

/** The range without its outer whitespace, as Core cuts its units. */
function coreRange(list: string[], range: Range): Range {
  const [start, end] = core(list, range.start, range.end);
  return { start, end };
}

/** One replaced stretch of a text: what `inserted` took the place of, in code points of the text before the edit. */
export type TextChange = { start: number; oldEnd: number; inserted: string };
/** Where an edit wrote, for the callers that know. A side left out is read from the two texts, as one stretch. */
export type DraftChanges = { source?: readonly TextChange[]; target?: readonly TextChange[] };

/** The editor's own change ranges (ascending, UTF-16 offsets of `base`), each cut down to what differs. */
export function changesFromEditor(base: string, ranges: readonly { from: number; to: number; insert: string }[]): TextChange[] {
  let unit = 0;
  let point = 0;
  return ranges.map(({ from, to, insert }) => {
    for (; unit < from; point += 1) unit += base.codePointAt(unit)! > 0xffff ? 2 : 1;
    const old = chars(base.slice(from, to));
    const now = chars(insert);
    let head = 0;
    while (head < old.length && head < now.length && old[head] === now[head]) head += 1;
    let tail = 0;
    while (tail < old.length - head && tail < now.length - head && old.at(-1 - tail) === now.at(-1 - tail)) tail += 1;
    return { start: point + head, oldEnd: point + old.length - tail, inserted: now.slice(head, now.length - tail).join('') };
  });
}

/** The change a splice of a writer made, read from the text it produced. */
export function changeOf(splice: { start: number; oldEnd: number; newEnd: number }, after: string): TextChange {
  return { start: splice.start, oldEnd: splice.oldEnd, inserted: cut(chars(after), { start: splice.start, end: splice.newEnd }) };
}

type Splice = { start: number; oldEnd: number; newEnd: number; inserted: string };

/** The non-blank lines between two positions, without their outer whitespace. */
function lines(list: string[], from: number, to: number): Range[] {
  const found: Range[] = [];
  for (let start = from, at = from; at <= to; at += 1) {
    if (at < to && list[at] !== '\n') continue;
    const line = coreRange(list, { start, end: at });
    if (line.end > line.start) found.push(line);
    start = at + 1;
  }
  return found;
}

/** Whether nothing but blanks stands between a position and the end, or the start, of its line. */
function atLineEdge(list: string[], from: number, step: 1 | -1) {
  for (let at = step === 1 ? from : from - 1; at >= 0 && at < list.length && list[at] !== '\n'; at += step) {
    if (list[at]!.trim()) return false;
  }
  return true;
}

/** How far the text before a change moved. */
const shiftOf = (splices: readonly Splice[], change: Splice) => splices.reduce(
  (sum, other) => (other.start < change.start ? sum + other.newEnd - other.oldEnd : sum), 0);

/**
 * Where a range lands after the changes. What replaced part of it is its own; what is inserted against it is not, unless it
 * stands on the same line against a closed side, one with no untranslated text of the same line beside it. `closed` holds,
 * for a closed side, how far such text can stand: up to the neighbouring range.
 */
function follow(splices: readonly Splice[], old: string[], range: Range, closed: { start: number | null; end: number | null }): Range {
  const moved = (position: number, end: boolean) => {
    let shift = 0;
    for (const change of splices) {
      const insertion = change.start === change.oldEnd;
      const past = insertion ? (end ? change.start < position : change.start <= position)
        : (end ? change.oldEnd < position : change.oldEnd <= position);
      if (past) {
        shift += change.newEnd - change.oldEnd;
        continue;
      }
      if (!insertion && (end ? change.start < position : change.start <= position)) {
        return (end ? change.newEnd : change.start) + shift;
      }
      break;
    }
    return position + shift;
  };
  let start = moved(range.start, false);
  let end = moved(range.end, true);
  for (const change of splices) {
    if (change.start !== change.oldEnd) continue;
    const at = change.start + shiftOf(splices, change);
    const typed = chars(change.inserted);
    if (closed.end !== null && change.start >= range.end && change.start <= closed.end
      && !cut(old, { start: range.end, end: change.start }).includes('\n')) {
      const newline = typed.indexOf('\n');
      end = Math.max(end, at + (newline < 0 ? typed.length : newline));
    }
    if (closed.start !== null && change.start <= range.start && change.start >= closed.start
      && !cut(old, { start: change.start, end: range.start }).includes('\n')) {
      start = Math.min(start, at + typed.lastIndexOf('\n') + 1);
    }
  }
  return { start, end: Math.max(start, end) };
}

const unique = <T,>(list: readonly T[]) => [...new Set(list)];

/** The two sides before an edit, and as it left them, in code points. */
type Texts = { source: string[]; target: string[]; now: { source: string[]; target: string[] } };

/** Entries in source order run into one, their machine text put together as the source separates them. */
function join(entries: readonly LedgerEntry[], source: string[]): LedgerEntry {
  return entries.reduce((a, b) => {
    const between = cut(source, { start: coreRange(source, a).end, end: coreRange(source, b).start });
    return {
      units: unique([...a.units, ...b.units]),
      start: Math.min(a.start, b.start),
      end: Math.max(a.end, b.end),
      at: { start: Math.min(a.at.start, b.at.start), end: Math.max(a.at.end, b.at.end) },
      ...(a.text === undefined && b.text === undefined ? {} : { text: `${a.text ?? ''}${between.trim() ? '\n\n' : between}${b.text ?? ''}` }),
      sources: unique([...a.sources, ...b.sources]),
      user: true,
    };
  });
}

/** The runs of entries, by index, that one of the changes wrote over on `side`. */
function writtenOver(entries: readonly LedgerEntry[], splices: readonly Splice[], side: (entry: LedgerEntry) => Range) {
  return splices.flatMap(change => {
    const hit = entries.flatMap((entry, index) => {
      const range = side(entry);
      return change.oldEnd > change.start && range.start < change.oldEnd && change.start < range.end ? [index] : [];
    });
    return hit.length > 1 ? [{ change, from: hit[0]!, to: hit.at(-1)! }] : [];
  });
}

/**
 * A unit of several short paragraphs is one receipt until an edit gives one of them a life of its own: a new paragraph typed
 * between two, or the whole translation of one emptied. Then it is split there, the paragraphs matched by their order. Where
 * source and translation had different numbers of lines there is no matching them, and the edit only changes the receipt.
 */
function split(entry: LedgerEntry, sourceSplices: readonly Splice[], targetSplices: readonly Splice[], texts: Texts): LedgerEntry[] {
  const { source, target, now } = texts;
  const rows = lines(source, entry.start, entry.end);
  const out = lines(target, entry.at.start, entry.at.end);
  if (rows.length < 2 || rows.length !== out.length) return [entry];
  const emptied = new Set<number>();
  if (targetSplices.length) {
    out.forEach((line, index) => {
      const at = follow(targetSplices, target, line, { start: null, end: null });
      if (blank(now.target, at.start, at.end)) emptied.add(index);
    });
  }
  // Lines that are wholly new and replaced nothing.
  const opens = new Set(rows.flatMap((row, index) => (index && sourceSplices.some(change => {
    const gap = { start: rows[index - 1]!.end, end: row.start };
    if (change.start !== change.oldEnd || change.start < gap.start || change.start > gap.end) return false;
    const between = cut(source, { start: gap.start, end: change.start }) + change.inserted + cut(source, { start: change.start, end: gap.end });
    return between.split('\n').slice(1, -1).some(line => line.trim());
  }) ? [index] : [])));
  if ((!opens.size && !emptied.size) || emptied.size === rows.length) return [entry];
  const runs: number[][] = [];
  rows.forEach((_, index) => {
    if (emptied.has(index)) return;
    if (opens.has(index) || runs.at(-1)?.at(-1) !== index - 1) runs.push([index]);
    else runs.at(-1)!.push(index);
  });
  const written = entry.text === undefined ? null : chars(entry.text);
  const own = written ? lines(written, 0, written.length) : [];
  return runs.map(run => {
    const [first, last] = [run[0]!, run.at(-1)!];
    const { text: _, ...rest } = entry;
    return {
      ...rest,
      start: first ? rows[first]!.start : entry.start,
      end: last < rows.length - 1 ? rows[last]!.end : entry.end,
      at: { start: out[first]!.start, end: out[last]!.end },
      ...(written && own.length === rows.length ? { text: cut(written, { start: own[first]!.start, end: own[last]!.end }) } : {}),
    };
  });
}

/** One edit of the source or the translation, followed by every entry. */
function followSide(entries: LedgerEntry[], splices: readonly Splice[], side: 'source' | 'target', texts: Texts): LedgerEntry[] {
  const { source } = texts;
  const old = texts[side];
  const now = texts.now[side];
  const core = (entry: LedgerEntry) => coreRange(source, entry);
  const rangeOf = (entry: LedgerEntry) => (side === 'source' ? core(entry) : entry.at);
  let next = [...entries].sort((a, b) => a.start - b.start);
  /** Untranslated source between an entry and the one after it. */
  const gapAfter = (list: LedgerEntry[], index: number) => !!list[index + 1] && !blank(source, core(list[index]!).end, core(list[index + 1]!).start);
  // One change over several parts runs them into one, except a change of the source around untranslated text: there each
  // part keeps what is left of it, and what was typed is read on its own.
  const cuts = new Map<LedgerEntry, { start?: Splice; end?: Splice }>();
  const merges = new Set<number>();
  for (const run of writtenOver(next, splices, rangeOf)) {
    for (let index = run.from; index < run.to; index += 1) {
      if (side === 'target' || !gapAfter(next, index)) merges.add(index);
      else {
        cuts.set(next[index]!, { ...cuts.get(next[index]!), end: run.change });
        cuts.set(next[index + 1]!, { ...cuts.get(next[index + 1]!), start: run.change });
      }
    }
  }
  for (let index = next.length - 2; index >= 0; index -= 1) {
    if (!merges.has(index)) continue;
    const [a, b] = [next[index]!, next[index + 1]!];
    const joined = join([a, b], source);
    cuts.set(joined, { start: cuts.get(a)?.start, end: cuts.get(b)?.end });
    next.splice(index, 2, joined);
  }
  // Each entry's neighbours on the side being edited, which its typed text cannot pass.
  const placedOrder = [...next].sort((a, b) => rangeOf(a).start - rangeOf(b).start);
  next = next.map((entry, index) => {
    const range = rangeOf(entry);
    const own = core(entry);
    const previous = next[index - 1];
    const following = next[index + 1];
    const at = placedOrder.indexOf(entry);
    const closed = {
      start: atLineEdge(source, own.start, -1) || (!!previous && blank(source, core(previous).end, own.start))
        ? (placedOrder[at - 1] ? rangeOf(placedOrder[at - 1]!).end : 0) : null,
      end: atLineEdge(source, own.end, 1) || (!!following && blank(source, own.end, core(following).start))
        ? (placedOrder[at + 1] ? rangeOf(placedOrder[at + 1]!).start : old.length) : null,
    };
    let { start, end } = follow(splices, old, range, closed);
    const cutting = cuts.get(entry);
    if (cutting?.start) start = Math.max(start, cutting.start.newEnd + shiftOf(splices, cutting.start));
    if (cutting?.end) end = Math.min(end, cutting.end.start + shiftOf(splices, cutting.end));
    return side === 'target'
      ? { ...entry, at: { start, end: Math.max(start, end) } }
      : { ...entry, start, end: Math.max(start, end) };
  });
  // Emptied, a part is gone. Of two that took the same typed text, the earlier one keeps it.
  const placed = (entry: LedgerEntry) => (side === 'source' ? entry : entry.at);
  let floor = 0;
  return next.sort((a, b) => placed(a).start - placed(b).start).flatMap(entry => {
    const range = coreRange(now, { start: Math.max(placed(entry).start, floor), end: placed(entry).end });
    if (range.end <= range.start) return [];
    floor = range.end;
    return [side === 'source' ? { ...entry, ...range } : { ...entry, at: range }];
  });
}

/** Follow one edit of the draft. */
export function remapLedger(ledger: readonly LedgerEntry[], before: Draft, after: Draft, known: DraftChanges = {}): LedgerEntry[] {
  const splicesOf = (side: 'source' | 'target'): Splice[] => {
    const whole = known[side] ? null : diffSplice(before[side], after[side]);
    return [...(known[side] ?? (whole ? [changeOf(whole, after[side])] : []))]
      .sort((a, b) => a.start - b.start)
      .map(({ start, oldEnd, inserted }) => ({ start, oldEnd, newEnd: start + chars(inserted).length, inserted }));
  };
  const source = before.source === after.source ? [] : splicesOf('source');
  const target = before.target === after.target ? [] : splicesOf('target');
  // Each whole text is opened up once per edit, however many parts there are.
  const was = { source: chars(before.source), target: chars(before.target) };
  const texts: Texts = {
    ...was,
    now: {
      source: before.source === after.source ? was.source : chars(after.source),
      target: before.target === after.target ? was.target : chars(after.target),
    },
  };
  let next = ledger.flatMap(entry => split(entry, source, target, texts));
  // The translation first: both sides read the source as it was to tell which sides of a part are closed.
  if (next.length && target.length) next = followSide(next, target, 'target', texts);
  if (next.length && source.length) next = followSide(next, source, 'source', texts);
  return next;
}

// What each draft of this page session holds. Keyed by the draft object, so undo and redo bring back the parts of that state.
// `had` stays once a draft has had a receipt: from then on only the gaps between receipts are untranslated.
const ledgers = new WeakMap<Draft, { entries: LedgerEntry[]; had: boolean }>();
const savedForms = new WeakMap<Draft, Draft>();

export const ledgerOf = (draft: Draft): readonly LedgerEntry[] => ledgers.get(draft)?.entries ?? [];
export const hasHadReceipts = (draft: Draft) => !!ledgers.get(draft)?.had;

export function setLedger(draft: Draft, entries: LedgerEntry[]): void {
  ledgers.set(draft, { entries, had: true });
  savedForms.delete(draft);
}

/** A manuscript put in place of another starts without receipts, unless it is a state this page has already seen. */
export function startLedger(draft: Draft): void {
  if (!ledgers.has(draft)) ledgers.set(draft, { entries: [], had: false });
}

/** Keeps the ledger when the manuscript moves on to another draft. A draft already known keeps its own; a change of direction starts again. */
export function followDraft(before: Draft, after: Draft, known?: () => DraftChanges): void {
  startLedger(before);
  if (ledgers.has(after)) return;
  const { entries, had } = ledgers.get(before)!;
  const same = directionOf(before) === directionOf(after);
  ledgers.set(after, {
    entries: same && entries.length ? remapLedger(entries, before, after, known?.()) : [],
    had: same && had,
  });
}

/** The receipt of one delivered unit, whose translation `text` stands at `at`. */
export function unitEntry(
  source: string[], unit: { start: number; end: number; core_start: number; core_end: number }, at: Range, text: string,
): LedgerEntry {
  return {
    units: [`${unit.start}:${unit.end}`], start: unit.start, end: unit.end, at, text,
    sources: [cut(source, { start: unit.core_start, end: unit.core_end })],
  };
}

/**
 * The ledger after the model or the memory wrote `entry`, changing the target by `splice`. Unlike `remapLedger`, a unit
 * appended right behind another never reads as text typed into it.
 */
export function addUnit(
  ledger: readonly LedgerEntry[],
  splice: { start: number; oldEnd: number; newEnd: number } | null,
  entry: LedgerEntry,
): LedgerEntry[] {
  const delta = splice ? splice.newEnd - splice.oldEnd : 0;
  const keys = new Set(entry.units);
  const kept = ledger.flatMap(found => {
    if (found.start < entry.end && entry.start < found.end) return [];
    // A unit of an earlier run can have had the same range before the source moved.
    const other = found.units.some(key => keys.has(key)) ? { ...found, units: found.units.filter(key => !keys.has(key)) } : found;
    if (!splice || other.at.end <= splice.start) return [other];
    return other.at.start >= splice.oldEnd ? [{ ...other, at: { start: other.at.start + delta, end: other.at.end + delta } }] : [];
  });
  return [...kept, entry];
}

/**
 * The parts a manuscript has before its first receipt: what pairing its paragraphs in order says is translated. Once it has
 * receipts only their gaps count, so this is written down with the first one.
 */
export function seedLedger(draft: Draft): LedgerEntry[] {
  if (hasHadReceipts(draft) || hasAlignments(draft) || !draft.target.trim()) return [...ledgerOf(draft)];
  const source = chars(draft.source);
  return paragraphHistory(draft, source.length).map(part => ({
    units: [], start: part.start, end: part.end, at: part.at, sources: [cut(source, part)],
  }));
}

/** The receipts as translated parts. */
export function receiptParts(draft: Draft, ledger: readonly LedgerEntry[] = ledgerOf(draft)): (Translated & { units: readonly string[] })[] {
  return [...ledger].sort((a, b) => a.start - b.start).map(entry => ({
    start: entry.start,
    end: entry.end,
    at: entry.at,
    units: entry.units,
    sources: entry.sources,
    ...(entry.user ? { human: true } : {}),
    // The receipt's own text: what this page remembers by source text is overwritten by a later run that was then undone.
    ...(entry.text === undefined ? {} : { machine: entry.text }),
  }));
}

/**
 * What the receipts leave: between two of them, the source lines that are not translated yet. Lines the user wrote in that
 * stretch of the translation are paired with the first of them. `blocked` when something cannot be placed.
 */
export function readGaps(draft: Draft, ledger: readonly LedgerEntry[] = ledgerOf(draft)) {
  const source = chars(draft.source);
  const target = chars(draft.target);
  const entries = [...ledger].sort((a, b) => a.start - b.start);
  const pairs: Translated[] = [];
  const pending: Range[] = [];
  let blocked = false;
  for (let index = 0; index <= entries.length; index += 1) {
    const previous = entries[index - 1];
    const following = entries[index];
    const rows = lines(source, previous?.end ?? 0, following?.start ?? source.length);
    if (!rows.length) continue;
    const from = previous?.at.end ?? 0;
    const to = following?.at.start ?? target.length;
    // The translations around the gap are in the other order, so there is no place between them.
    if (from > to) {
      blocked = true;
      continue;
    }
    const written = lines(target, from, to);
    written.slice(0, rows.length).forEach((at, row) => pairs.push({
      start: rows[row]!.start,
      end: rows[row]!.end,
      // More lines written than the gap has: the last one takes the rest.
      at: row === rows.length - 1 ? { start: at.start, end: written.at(-1)!.end } : at,
    }));
    const rest = rows.slice(written.length);
    if (rest.length) pending.push({ start: rest[0]!.start, end: rest.at(-1)!.end });
  }
  return { pairs, pending: blocked ? [] : pending, blocked };
}

/** Core's reading of prompt references as `done[].refs`, in the order returned. */
export function refsFrom(items: readonly PromptReferenceItem[] | null | undefined, direction: 'en' | 'zh'): DocumentRef[] {
  return (items ?? []).map(item => ({
    kind: item.kind,
    source: item.source || (direction === 'zh' ? item.en : item.zh) || '',
    target: (direction === 'zh' ? item.zh : item.en) || '',
  }));
}

/** Whether every visible character of the target belongs to an entry. */
function covers(entries: readonly { at: Range }[], target: string): boolean {
  const list = chars(target);
  let from = 0;
  for (const entry of [...entries].sort((a, b) => a.at.start - b.at.start)) {
    if (list.slice(from, entry.at.start).join('').trim()) return false;
    from = entry.at.end;
  }
  return !list.slice(from).join('').trim();
}

export const hasAlignments = (draft: Draft) => draft.alignments !== null && draft.alignments.length > 0;

/** One part per alignment that has a translation. */
export function alignedHistory(draft: Draft): Translated[] {
  const source = chars(draft.source);
  const target = chars(draft.target);
  return (draft.alignments ?? []).flatMap(entry => (entry.target === null
    ? [] : [{ ...coreRange(source, entry.source), at: coreRange(target, entry.target) }]));
}

/** The first editor paragraphs of the source, paired in order with those of the translation, as far as `before`. */
export function paragraphHistory(draft: Draft, before: number): Translated[] {
  const targets = segmentParagraphs(draft.target);
  return segmentParagraphs(draft.source).slice(0, targets.length).flatMap((paragraph, index) => (
    paragraph.coreEnd <= before
      ? [{ start: paragraph.coreStart, end: paragraph.coreEnd, at: { start: targets[index]!.coreStart, end: targets[index]!.coreEnd } }]
      : []));
}

/**
 * The history of a run: what is translated outside its scope, and what it has written itself (`received`, exact unit ranges).
 * Without alignments that is what the receipts and their gaps say; before the first receipt, what pairing paragraphs says.
 */
export function runHistory(draft: Draft, ledger: readonly LedgerEntry[], scope: readonly Range[] | null, received: readonly Range[]): Translated[] {
  if (hasAlignments(draft)) return alignedHistory(draft);
  const mine: Translated[] = [];
  const others: Translated[] = [];
  const outside = (part: Range) => scope !== null && !scope.some(range => range.start < part.end && part.start < range.end);
  for (const part of receiptParts(draft, ledger)) {
    // What this run wrote is named by the ranges Core returned.
    const units = received.filter(range => part.units.includes(`${range.start}:${range.end}`));
    if (units.length) {
      mine.push({ ...part, start: Math.min(...units.map(u => u.start)), end: Math.max(...units.map(u => u.end)) });
    } else if (outside(part)) others.push(part);
  }
  if (scope === null) return mine;
  const rest = hasHadReceipts(draft)
    ? [...others, ...readGaps(draft, ledger).pairs.filter(outside)]
    : paragraphHistory(draft, scope[0]!.start);
  return [...rest, ...mine];
}

/** A stretch of the target as the model wrote it, as far as this session knows. */
function machineText(target: string[], entries: readonly LedgerEntry[], range: Range): string {
  let from = range.start;
  const out: string[] = [];
  for (const entry of [...entries].sort((a, b) => a.at.start - b.at.start)) {
    if (entry.text === undefined) continue;
    out.push(cut(target, { start: from, end: entry.at.start }), entry.text);
    from = entry.at.end;
  }
  out.push(cut(target, { start: from, end: range.end }));
  return out.join('');
}

/**
 * The other translated parts when one segment of the review view is translated. A segment there can be cut differently from the
 * unit that wrote it, so the model's text of it is read from the machine translation cut the same way.
 */
export function pairHistory(draft: Draft, ledger: readonly LedgerEntry[], skipIndex: number): Translated[] {
  if (draft.alignments?.some(entry => entry.target === null)) return alignedHistory(draft);
  const inputs = segmentInputs(draft).items;
  const target = chars(draft.target);
  const written = machineText(target, ledger, { start: 0, end: target.length });
  const before = written === draft.target ? null : pairSegments(draft.source, written);
  const writtenChars = before?.length === inputs.length ? chars(written) : null;
  return inputs.flatMap(input => {
    const { pair } = input;
    if (pair.index === skipIndex || pair.status !== 'ready' || !input.sourceCore.trim() || !input.targetCore.trim()) return [];
    const prior = writtenChars ? before![pair.index]!.target : null;
    return [{
      start: pair.source.core_start,
      end: pair.source.core_end,
      at: { start: pair.target.core_start, end: pair.target.core_end },
      ...(prior ? { machine: writtenChars!.slice(prior.core_start, prior.core_end).join('') } : {}),
    }];
  });
}

/** Whether pairing paragraphs in order, as a reopened manuscript is read, gives the same correspondence as the units. */
function pairsByParagraph(source: string[], target: string[], entries: readonly { start: number; end: number; at: Range }[]): boolean {
  const sources = paragraphRanges(source);
  const targets = paragraphRanges(target);
  const touched = (list: typeof sources, range: Range) => list.flatMap(([start, end], index) => (start < range.end && range.start < end ? [index] : []));
  return entries.every(entry => {
    const from = touched(sources, coreRange(source, entry));
    const to = touched(targets, entry.at);
    return from[0] === to[0] && from.at(-1) === to.at(-1);
  });
}

/**
 * The draft as a manuscript file keeps it. A manuscript without alignments is read back by pairing paragraphs, so the
 * correspondence of this session's units is written only where that pairing would get it wrong and the field can hold it.
 */
export function draftForSave(draft: Draft): Draft {
  const entries = receiptParts(draft);
  // More units than the field holds alignments can never be written.
  if (!entries.length || entries.length > MAX_ALIGNMENTS || draft.alignments !== null || !covers(entries, draft.target)) return draft;
  const known = savedForms.get(draft);
  if (known) return known;
  const source = chars(draft.source);
  const target = chars(draft.target);
  let saved = draft;
  if (!pairsByParagraph(source, target, entries)) {
    const span = (list: string[], { start, end }: Range) => ({ start: scalarOffset(start), end: scalarOffset(end), text: cut(list, { start, end }) });
    const items: NonNullable<Draft['alignments']> = [];
    const untranslated = (from: number, to: number) => {
      for (const segment of segmentText(cut(source, { start: from, end: to }))) {
        const range = { start: from + segment.core_start, end: from + segment.core_end };
        if (cut(source, range).trim()) items.push({ source: span(source, range), target: null });
      }
    };
    let at = 0;
    for (const entry of entries) {
      untranslated(at, entry.start);
      items.push({ source: span(source, coreRange(source, entry)), target: span(target, entry.at) });
      at = entry.end;
    }
    untranslated(at, source.length);
    if (validAlignments(items, draft.source, draft.target)) saved = { ...draft, alignments: items };
  }
  savedForms.set(draft, saved);
  return saved;
}

export type Choice = { start: number; end: number; choice: 'official_pair' | 'not_a_term' | 'user_rendering'; rendering: string | null };

const UNIT_REACH = 2000;

export type DocumentInput = {
  draft: Draft;
  /** Omitted: Core reads the direction from the whole source. */
  to?: 'en' | 'zh';
  direction: 'en' | 'zh';
  scope: readonly Range[] | null;
  history: readonly Translated[];
  /** Whether the translation of a part is one a person stands behind, with or without an edit of the model's. */
  confirmed: (part: Translated, source: string, target: string) => boolean;
  /** What this page remembers of a source text: the model's translation, its references, or a reused human one. */
  baselineOf: (source: string) => TranslationBaseline | null;
  documentMemory: boolean;
  promptReferences: boolean;
  drafts: boolean;
  choices: readonly Choice[];
  profiles: Parameters<typeof sanitizeEntityProfiles>[0];
  /** Null while sharing personal references is off. */
  references: { termbase: readonly TermbaseEntry[]; memory: TmSimilarIndex | null; basis: TmServiceBasis | null } | null;
};

/**
 * The editor paragraphs the next unit can reach, where personal references are looked up. A request translates one unit of at
 * most 2,000 characters from the first pending one, and searching all of a long manuscript for every unit would stall the page.
 */
function nextParagraphs(source: string, scope: readonly Range[] | null, from: number) {
  return segmentParagraphs(source).filter(p => p.coreEnd > from && p.coreStart < from + UNIT_REACH
    && (!scope || scope.some(r => r.start < p.coreEnd && p.coreStart < r.end)));
}

function personalReferences(input: DocumentInput, from: number) {
  const { references, direction, draft, scope } = input;
  if (!references) return {};
  const paragraphs = nextParagraphs(draft.source, scope, from);
  const hits = new Set<string>();
  const examples: object[] = [];
  for (const paragraph of paragraphs) {
    if (references.termbase.length) {
      for (const hit of selectUserGlossaryReferences(references.termbase, paragraph.text, direction)) hits.add(hit.id);
    }
    if (references.memory) {
      const found = selectTmFewShotReferences(references.memory, paragraph.text, direction, {
        currentTermsDbRevision: references.basis?.currentTermsDbRevision,
        currentGameVersion: references.basis?.currentGameVersion,
      });
      examples.push(...found.map(item => ({ start: paragraph.coreStart, end: paragraph.coreEnd, ...item })));
    }
  }
  const glossary = references.termbase.filter(entry => hits.has(entry.id)).map(entry => ({
    id: entry.id, source: entry.source, target: entry.target, direction: entry.direction, kind: entry.kind, note: entry.note,
  }));
  return { ...(glossary.length ? { glossary } : {}), ...(examples.length ? { examples } : {}) };
}

/** Core refuses a whole request for one choice outside these, so such a choice is left out. */
const sendableChoice = (c: Choice) => c.end - c.start >= 1 && c.end - c.start <= 32
  && (c.choice === 'not_a_term' || (!!c.rendering && chars(c.rendering).length <= 48));

export function documentRequest(input: DocumentInput) {
  const { draft, scope, documentMemory } = input;
  const source = chars(draft.source);
  const target = chars(draft.target);
  const history = [...input.history].sort((a, b) => a.start - b.start);
  // The first position still to translate: in each range of the scope, past every part that follows on from its start.
  let pendingFrom = source.length;
  for (const range of scope ?? [{ start: 0, end: source.length }]) {
    let at = range.start;
    for (const part of history) {
      if (part.start < at) continue;
      // Text between: every later part has it too.
      if (!blank(source, at, part.start)) break;
      at = part.end;
    }
    while (at < source.length && !source[at]!.trim()) at += 1;
    if (at < range.end) {
      pendingFrom = at;
      break;
    }
  }
  // Without document memory only the previous context needs translations. Core makes it from the parts that lead up to the
  // first pending one with nothing but whitespace between, so all of those carry theirs.
  const context = new Set<Translated>();
  if (!documentMemory) {
    let from = pendingFrom;
    for (let index = history.length - 1; index >= 0; index -= 1) {
      const part = history[index]!;
      if (part.end > pendingFrom) continue;
      if (!blank(source, part.end, from)) break;
      context.add(part);
      from = part.start;
    }
  }
  const done = history.map(part => {
    const sourceText = cut(source, part);
    const text = cut(target, part.at).trim();
    const remembered = (part.sources ?? [sourceText]).flatMap(written => input.baselineOf(written) ?? []);
    const machine = (part.machine ?? remembered[0]?.targetText ?? '').trim();
    const confirmed = input.confirmed(part, sourceText, text);
    const edited = !confirmed && !!machine && machine !== text;
    const person = confirmed || !!part.human || remembered.some(baseline => baseline.origin === 'human');
    const refs = refsFrom(remembered.flatMap(baseline => baseline.promptReferences ?? []), input.direction)
      .filter(ref => input.references || (ref.kind !== 'user_glossary' && ref.kind !== 'memory_reference'));
    return {
      start: part.start,
      end: part.end,
      ...(documentMemory || context.has(part) ? { target: text } : {}),
      origin: person || edited ? 'human' as const : 'machine' as const,
      ...(documentMemory && edited ? { baseline: machine } : {}),
      ...(documentMemory && refs.length ? { refs } : {}),
    };
  });
  const choices = documentMemory ? input.choices.filter(sendableChoice).map(c => (
    { start: c.start, end: c.end, choice: c.choice, ...(c.rendering === null ? {} : { rendering: c.rendering }) })) : [];
  const profiles = documentMemory ? sanitizeEntityProfiles(input.profiles) : [];
  return {
    source: draft.source,
    ...(input.to ? { to: input.to } : {}),
    ...(scope ? { scope: scope.map(({ start, end }) => ({ start, end })) } : {}),
    ...(done.length ? { done } : {}),
    ...(choices.length ? { choices } : {}),
    ...(profiles.length ? { profiles } : {}),
    ...personalReferences(input, pendingFrom),
    document_memory: documentMemory,
    ...(input.promptReferences ? { include_prompt_references: true } : {}),
    ...(input.drafts ? { include_drafts: true } : {}),
  };
}
