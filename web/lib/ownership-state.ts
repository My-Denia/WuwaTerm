// A Document as plain JSON that leaves out its two texts: the `translation_state` of a v8 manuscript.
//
// A port of `wuwaterm_client/document/state.py` in WuwaTerm-Windows. The layout is shared with it byte for byte; the
// fields are in contracts/manuscript-v8/SPEC.md and the shared examples in tests/fixtures/translation-state.json.
//
// A crash draft (`draft`) keeps what was deleted or changed, so that a line put back is itself again. A manuscript file
// is sent to other people: it leaves out the records of cut lines, and every source or translation text that no longer
// stands in the document is null there (read as empty, which never equals the document). The only old text it keeps is
// the machine's draft of a translation that has changed, while its pair is still whole.

import {
  _changed, _keys, _pieces, _recover, _settled, Document, lstrip, offsets, Parts, strip, type Owner, type Piece, type Ref, type Unit,
} from './ownership.ts';

export const STATE_VERSION = 2;

// The Core kernel's blank, not the module's own, which also counts U+001C–U+001F and U+0085.
const INK = /[^\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]/;
const INK_ALL = /[^\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]/gu;
const UNCERTAIN = 1;
const BY_LINE = 2;
export const INFERRED = 4;
const ORIGINAL = 1;
const MIXED = 2;

/** `[offset, length]` into the text of the same side (baselines: the translation), a kept old text, or nothing. */
export type StateText = string | [number, number] | null;

export type TranslationState = {
  version: number;
  flags: number;
  source: number[];
  target: number[];
  attrs: number[][];
  owners: (number | [number, StateText, StateText, StateText])[];
  units: [StateText, StateText, StateText, number, number, number, [string, string, string][]][];
  removed_source: [string, number[]][];
  removed_target: [string, number[]][];
};

/** The keys of a state; the schema allows no other. */
const KEYS = new Set([
  'version', 'flags', 'source', 'target', 'attrs', 'owners', 'units', 'removed_source', 'removed_target',
]);

/** Lengths and offsets in the snapshot count Unicode scalars. */
const points = (text: string) => text.length - (text.match(/[\ud800-\udbff][\udc00-\udfff]/g)?.length ?? 0);

const same = (a: readonly StateText[], b: readonly StateText[]) => a.every((value, i) => {
  const other = b[i]!;
  return Array.isArray(value) && Array.isArray(other) ? value[0] === other[0] && value[1] === other[1] : value === other;
});

function sameInkAt(text: string, body: string, from: number): boolean {
  const words = text.match(INK_ALL);
  if (!words) return true;
  INK_ALL.lastIndex = from;
  for (let i = 0; i < words.length; i += 1) {
    const match = INK_ALL.exec(body);
    if (!match || match[0] !== words[i]) return false;
  }
  return true;
}

export function encodeState(given: Document, inferred = given.inferred, draft = true): TranslationState {
  if (given.typed) given = _settled(given); // only this page knows how it was written
  // What planning would recognise again must not be lost with its text.
  const doc = draft ? given : _recover(_recover(given, 'source'), 'target');
  const changed = draft ? new Set<Owner>() : new Set(_changed(doc, _keys(doc.tgt)).flatMap(([, , keys]) => keys));
  const attrs: number[][] = [[0]];
  const attrIds = new Map([['0', 0]]);
  const owners: Owner[] = [];
  const ownerIds = new Map<Owner, number>();
  // A rewrite of many lines gives every piece the same long owner list: its attribute is made once for each marking.
  const made = new Map<readonly Owner[], number[]>();

  function attr(part: Piece): number {
    const marks = (part.original ? ORIGINAL : 0) | (part.mixed ? MIXED : 0);
    let ofList = made.get(part.owners);
    if (!ofList) made.set(part.owners, ofList = []);
    const before = ofList[marks];
    if (before !== undefined) return before;
    let key = `${marks}`;
    for (const owner of part.owners) {
      let id = ownerIds.get(owner);
      if (id === undefined) {
        ownerIds.set(owner, id = owners.length);
        owners.push(owner);
      }
      key += `,${id}`;
    }
    let found = attrIds.get(key);
    if (found === undefined) {
      attrIds.set(key, found = attrs.length);
      attrs.push(key.split(',').map(Number));
    }
    return ofList[marks] = found;
  }

  /**
   * `[length, attr, ...]` over a text. A run starts at a visible character whose attribute differs; whitespace stays with
   * the run before it. `first` takes where each owner is first seen, in UTF-16.
   */
  function runs(parts: Iterable<Piece>, first?: Map<Owner, number>): number[] {
    const out: number[] = [];
    const read = new Set<readonly Owner[]>();
    let at = 0;
    for (const part of parts) {
      // Only the leading blanks join the previous run: a blank piece of the module can also hold controls the shared
      // constant counts as visible.
      const ink = INK.exec(part.text);
      const blank = ink ? ink.index : part.text.length;
      if (blank) {
        if (out.length) out[out.length - 2]! += blank;
        else out.push(blank, 0);
      }
      if (ink) {
        const k = attr(part);
        const size = points(part.text) - blank;
        if (out.length && out[out.length - 1] === k) out[out.length - 2]! += size;
        else out.push(size, k);
      }
      if (first && !read.has(part.owners)) {
        read.add(part.owners);
        for (const owner of part.owners) if (!first.has(owner)) first.set(owner, at);
      }
      at += part.text.length;
    }
    return out;
  }

  const atSource = new Map<Owner, number>();
  const atTarget = new Map<Owner, number>();
  const source = runs(doc.src, atSource);
  const target = runs(doc.tgt, atTarget);
  const [removedSource, removedTarget] = [doc.removed_src, doc.removed_tgt].map(records => (
    draft ? records.map(([text, parts]): [string, number[]] => [text, runs(parts)]) : []));

  const units: Unit[] = [];
  const unitIds = new Map<Unit, number>();
  const unitAt: [number | undefined, number | undefined][] = [];
  for (const owner of owners) {
    let i = unitIds.get(owner.unit);
    if (i === undefined) {
      unitIds.set(owner.unit, i = units.length);
      units.push(owner.unit);
      unitAt.push([undefined, undefined]);
    }
    const spot = unitAt[i]!;
    [atSource, atTarget].forEach((seen, side) => {
      const at = seen.get(owner);
      if (at !== undefined && (spot[side] === undefined || at < spot[side]!)) spot[side] = at;
    });
  }

  const inSource = offsets(doc.source);
  const inTarget = offsets(doc.target);
  /**
   * `[offset, length]` when the text stands there; else the text if it is kept and known, or null. `at` is its first
   * owned piece, so what leads it is blank as the module splits, not as runs are.
   */
  function held(
    text: string, body: string, where: ReturnType<typeof offsets>, at: number | undefined, keep: boolean,
  ): StateText {
    if (text && at !== undefined) {
      const start = at - (text.length - lstrip(text).length);
      if (start >= 0 && body.startsWith(text, start)) return [where.point(start), points(text)];
      // Every word of it is still here, only spaced otherwise.
      if (!keep) keep = sameInkAt(text, body, Math.max(start, 0));
    }
    return keep ? text || null : null;
  }
  const texts = (
    item: Unit | Owner, [x, y]: readonly [number | undefined, number | undefined], whole: boolean, says: boolean,
  ): [StateText, StateText, StateText] => [
    held(item.source, doc.source, inSource, x, draft || says),
    held(item.target, doc.target, inTarget, y, draft),
    item.baseline === null ? null : held(item.baseline, doc.target, inTarget, y, draft || whole),
  ];

  // A pair is whole while each of its owners still has both sides.
  const both = owners.map(owner => atSource.has(owner) && atTarget.has(owner));
  const standing = units.map(() => 0);
  owners.forEach((owner, k) => { if (both[k]) standing[unitIds.get(owner.unit)!]! += 1; });
  const stale = new Set([...changed].map(owner => owner.unit));
  const whole = units.map((unit, i) => standing[i]! >= (unit.lines[0] === unit.lines[1] ? unit.lines[0] : 1));
  const written = units.map((unit, i) => texts(unit, unitAt[i]!, whole[i]!, whole[i]! && !stale.has(unit)));

  return {
    version: STATE_VERSION,
    flags: (doc.uncertain ? UNCERTAIN : 0) | (doc.by_line ? BY_LINE : 0) | (inferred ? INFERRED : 0),
    source,
    target,
    attrs,
    owners: owners.map((owner, k) => {
      const i = unitIds.get(owner.unit)!;
      const mine = texts(owner, [atSource.get(owner), atTarget.get(owner)], both[k]!, both[k]! && !changed.has(owner));
      return same(mine, written[i]!) ? i : [i, ...mine];
    }),
    units: units.map((unit, i) => [
      ...written[i]!, unit.human ? 1 : 0, unit.lines[0], unit.lines[1],
      unit.refs.map((ref): [string, string, string] => [ref.kind, ref.source, ref.target]),
    ]),
    removed_source: removedSource!,
    removed_target: removedTarget!,
  };
}

function fail(): never {
  throw new RangeError('invalid translation state');
}

/** `value` as a non-negative integer below `limit`. */
const count = (value: unknown, limit = Infinity): number => (
  typeof value === 'number' && Number.isInteger(value) && value >= 0 && value < limit ? value : fail());
/** `state` with what a machine wrote at `lines`, in order, said to be a person's. */
export function writtenByHand(state: TranslationState, lines: readonly { start: number; end: number }[]): TranslationState {
  const mine = new Set<number>();
  let [at, i] = [0, 0];
  for (let r = 0; r < state.target.length; r += 2) {
    while (i < lines.length && lines[i]!.end <= at) i += 1;
    at += state.target[r]!;
    if (i < lines.length && lines[i]!.start < at) state.attrs[state.target[r + 1]!]!.slice(1).forEach(owner => mine.add(owner));
  }
  return { ...state, owners: state.owners.map((owner, id) => {
    if (!mine.has(id)) return owner;
    const [unit, source, target] = typeof owner === 'number' ? [owner, ...state.units[owner]!] as const : owner;
    return [unit, source, target, null];
  }) };
}

const string = (value: unknown): string => (typeof value === 'string' ? value : fail());
const list = (value: unknown): unknown[] => (Array.isArray(value) ? value : fail());
const tuple = (value: unknown, size: number): unknown[] => (list(value).length === size ? list(value) : fail());

/**
 * The Document over `source` and `target`, and whether its pairing was still unsaid; null when the state does not fit
 * them. It never throws: a manuscript opens whatever its state holds.
 */
export function decodeState(value: unknown, source: string, target: string): { document: Document; inferred: boolean } | null {
  try {
    const state = value as Partial<Record<keyof TranslationState, unknown>>;
    const version = count(state.version);
    if ((version !== 1 && version !== STATE_VERSION) || Object.keys(state).some(key => !KEYS.has(key))) return null;
    // Version 1 wrote a non-null owner baseline even for translations of unknown origin; ignore v1 owner baselines so
    // nothing from v1 is written over, while keeping unit.baseline for hand-edit diffs.
    const trusted = version === STATE_VERSION;
    const flags = count(state.flags, 8);

    const reader = (body: string) => {
      const at = offsets(body);
      return (text: unknown): string | null => {
        if (text === null) return null;
        if (!Array.isArray(text)) return string(text);
        const [pos, size] = tuple(text, 2);
        const end = count(pos) + count(size);
        if (end > at.length) fail();
        return body.slice(at.unit(count(pos)), at.unit(end));
      };
    };
    const inSource = reader(source);
    const inTarget = reader(target);

    const units = list(state.units).map((entry): Unit => {
      const [x, y, base, human, m, n, refs] = tuple(entry, 7);
      const kept = list(refs).map((ref): Ref => {
        const [kind, from, to] = tuple(ref, 3);
        return { kind: string(kind), source: string(from), target: string(to) };
      });
      const hand = count(human, 2) === 1;
      const [said, written, baseline] = [inSource(x) ?? '', inTarget(y) ?? '', inTarget(base)];
      // A machine's translation is its own draft, which a file keeps.
      return {
        source: said, target: written || (hand ? '' : baseline ?? ''), baseline, refs: kept, human: hand,
        lines: [count(m), count(n)],
      };
    });
    const owners = list(state.owners).map((entry): Owner => {
      if (!Array.isArray(entry)) {
        // An owner's texts are stripped; its unit keeps the indent.
        const unit = units[count(entry, units.length)]!;
        return { unit, source: strip(unit.source), target: strip(unit.target), baseline: trusted ? unit.baseline : null };
      }
      const [i, x, y, base] = tuple(entry, 4);
      const unit = units[count(i, units.length)]!;
      const [said, written, baseline] = [inSource(x) ?? '', inTarget(y) ?? '', inTarget(base)];
      return {
        unit, source: said, target: written || (unit.human ? '' : strip(baseline ?? '')),
        baseline: trusted ? baseline : null,
      };
    });
    const attrs = list(state.attrs).map(entry => {
      const [bits, ...ids] = list(entry);
      const set = count(bits, 4);
      return [ids.map(id => owners[count(id, owners.length)]!), !!(set & ORIGINAL), !!(set & MIXED)] as const;
    });

    const pieces = (runs: unknown, body: string): Piece[] => {
      const items = list(runs);
      if (items.length % 2) fail();
      const at = offsets(body);
      const out: Piece[] = [];
      let pos = 0;
      for (let i = 0; i < items.length; i += 2) {
        const size = count(items[i]);
        const [keys, original, mixed] = attrs[count(items[i + 1], attrs.length)]!;
        if (!size || pos + size > at.length) fail();
        for (const part of _pieces(body.slice(at.unit(pos), at.unit(pos + size)), keys, original, mixed)) out.push(part);
        pos += size;
      }
      if (pos !== at.length) fail();
      return out;
    };

    const [removedSource, removedTarget] = [state.removed_source, state.removed_target].map(records => (
      list(records).map(entry => {
        const [text, runs] = tuple(entry, 2);
        const line = string(text);
        return [line, pieces(runs, line)] as const;
      })));
    const document = new Document(
      source, target, Parts.of(pieces(state.source, source)), Parts.of(pieces(state.target, target)),
      !!(flags & UNCERTAIN), removedSource, removedTarget, !!(flags & BY_LINE));
    const inferred = !!(flags & INFERRED);
    return { document: inferred ? document.with({ inferred }) : document, inferred };
  } catch {
    return null;
  }
}
