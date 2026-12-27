// The v6 runtime side of the manuscript container (contracts/manuscript-v6/SPEC.md):
// turning a live structured skeleton into a persisted format envelope, verifying
// one when a file is reopened, and which lines of the translation are protected.
// Zero React imports.
import { directionOf } from './direction.js';
import { documentOf, setDocument } from './draft-ownership.ts';
import { MAX_PROTECTED_PARAGRAPHS, validFormatEnvelope } from './manuscript.js';
import { decodeState, writtenByHand, type TranslationState } from './ownership-state.ts';
import { guarded, MANUAL, stand, target_lines, Document, type Line } from './ownership.ts';
import { sha256Hex } from './sha256.js';
import type { Direction, Draft, FormatEnvelopeV6, LongState, ParagraphProtectionEntry } from './workbench-model.ts';
import {
  StructuredFormatError,
  parseCsv,
  parseSrt,
  parseStructuredJson,
  parseTsv,
  type StructuredFormatEnvelope,
} from './structured-formats.ts';
import { TextKernelUnavailableError } from './structure-worker-client.ts';
import { segmentParagraphs, type TmSegment } from './tm-segment.ts';

/** SHA-256, lowercase hex, of a string's UTF-8 bytes: the hash every v6 field carries. */
export function textSha256(value: string): string { return sha256Hex(value); }

/**
 * The canonical `source_slots_sha256` of a v6 envelope: SHA-256 of the slot cores joined by U+0000, in order. A slot may not
 * contain U+0000 (the structured parser rejects it), so the separator is unambiguous.
 */
export function sourceSlotsSha256(slots: readonly string[]): string {
  for (const slot of slots) if (slot.includes('\u0000')) throw new TypeError('a source slot may not contain U+0000');
  return sha256Hex(slots.join('\u0000'));
}

/** The `source-target` language pair of the app's Direction, which names the target language. */
export function languageDirectionOf(direction: Direction): 'en-zh' | 'zh-en' {
  return direction === 'en' ? 'zh-en' : 'en-zh';
}

/** The envelope a structured skeleton is persisted as. `raw` is the exact imported file text (BOM included). */
export function formatEnvelopeOf(envelope: StructuredFormatEnvelope, raw = envelope.raw): FormatEnvelopeV6 {
  return {
    kind: envelope.kind,
    raw,
    columns: envelope.kind === 'csv' || envelope.kind === 'tsv'
      ? { source: envelope.sourceColIndex, target: envelope.targetColIndex >= 0 ? envelope.targetColIndex : null }
      : null,
    raw_sha256: raw === envelope.raw ? envelope.rawSha256 : textSha256(raw),
    slot_count: envelope.slotCount,
    source_slots_sha256: envelope.sourceSlotsSha256,
  };
}

/** Why a stored envelope could not be turned back into a skeleton. */
export type FormatEnvelopeRejection = 'raw_sha256' | 'parse' | 'slot_count' | 'source_slots_sha256';

export type FormatEnvelopeRestore =
  | { status: 'absent' }
  | { status: 'restored'; envelope: FormatEnvelopeV6; structured: StructuredFormatEnvelope }
  | { status: 'kernel_unavailable'; envelope: FormatEnvelopeV6 }
  | { status: 'rejected'; reason: FormatEnvelopeRejection };

/**
 * Re-parses a stored envelope with its recorded kind and columns and checks both digests and the slot count. The shape was
 * already checked by the container reader; anything that does not reproduce exactly is rejected here, so the caller can keep
 * the bilingual manuscript and disable only the original-format export skeleton. When the local WASM kernel is temporarily
 * unavailable, the valid stored envelope is returned intact as `kernel_unavailable` so saving never destroys it.
 */
export async function restoreFormatEnvelope(stored: unknown): Promise<FormatEnvelopeRestore> {
  if (stored === null || stored === undefined) return { status: 'absent' };
  if (!validFormatEnvelope(stored)) return { status: 'rejected', reason: 'parse' };
  const envelope = stored as FormatEnvelopeV6;
  if (textSha256(envelope.raw) !== envelope.raw_sha256) return { status: 'rejected', reason: 'raw_sha256' };
  let structured: StructuredFormatEnvelope;
  try {
    if (envelope.kind === 'srt') structured = (await parseSrt(envelope.raw)).envelope;
    else if (envelope.kind === 'json') structured = (await parseStructuredJson(envelope.raw)).envelope;
    else {
      if (envelope.columns === null) return { status: 'rejected', reason: 'parse' };
      const options = { sourceColIndex: envelope.columns.source, targetColIndex: envelope.columns.target ?? -1 };
      structured = envelope.kind === 'csv'
        ? (await parseCsv(envelope.raw, 'table.csv', options)).envelope
        : (await parseTsv(envelope.raw, 'table.tsv', options)).envelope;
    }
  } catch (cause) {
    if (
      (cause instanceof StructuredFormatError && cause.code === 'structured_kernel_unavailable')
      || cause instanceof TextKernelUnavailableError
    ) {
      return { status: 'kernel_unavailable', envelope };
    }
    return { status: 'rejected', reason: 'parse' };
  }
  if (structured.slotCount !== envelope.slot_count) return { status: 'rejected', reason: 'slot_count' };
  // A column outside the table is clamped or rejected by the parser; the envelope must name the columns it really used.
  if (envelope.columns !== null) {
    if (structured.kind !== 'csv' && structured.kind !== 'tsv') return { status: 'rejected', reason: 'parse' };
    const effectiveTarget = structured.targetColIndex >= 0 ? structured.targetColIndex : null;
    if (structured.sourceColIndex !== envelope.columns.source || effectiveTarget !== envelope.columns.target) {
      return { status: 'rejected', reason: 'parse' };
    }
  }
  if (structured.sourceSlotsSha256 !== envelope.source_slots_sha256) {
    return { status: 'rejected', reason: 'source_slots_sha256' };
  }
  return { status: 'restored', envelope, structured };
}

type ParagraphText = { readonly text: string };

/**
 * Lazy SHA-256 reader for one round over already-segmented paragraphs. Only a
 * paragraph that a protection entry actually compares is hashed; later entries
 * reuse the cached hash.
 */
function createParagraphHasher(paragraphs: readonly ParagraphText[]) {
  const hashes: (string | undefined)[] = new Array(paragraphs.length);
  return (index: number): string | undefined => {
    if (index < 0 || index >= paragraphs.length) return undefined;
    let hash = hashes[index];
    if (hash === undefined) {
      hash = textSha256(paragraphs[index]!.text);
      hashes[index] = hash;
    }
    return hash;
  };
}

/** Keep the strongest origin and the lowest index for entries that resolve to the same paragraph. */
function normalized(entries: Iterable<ParagraphProtectionEntry>): ParagraphProtectionEntry[] {
  const byIndex = new Map<number, ParagraphProtectionEntry>();
  for (const entry of entries) {
    const previous = byIndex.get(entry.target_index);
    if (!previous || (previous.origin !== 'confirmed' && entry.origin === 'confirmed')) byIndex.set(entry.target_index, entry);
  }
  return [...byIndex.values()].sort((a, b) => a.target_index - b.target_index);
}

/**
 * Restores the protection list of a reopened v6 file into its runtime form (SPEC "Runtime: reopening", step 2):
 * matching indices stay, a uniquely relocated hash moves (even from an out-of-range index), an unresolvable one keeps
 * its index with the current hash but drops to `manual`, and one that resolves nowhere is dropped.
 */
export function restoreParagraphProtection(
  entries: readonly ParagraphProtectionEntry[],
  paragraphs: readonly ParagraphText[],
): ParagraphProtectionEntry[] {
  if (entries.length === 0) return [];
  const hashAt = createParagraphHasher(paragraphs);
  let positions: Map<string, number> | undefined;
  const restored: ParagraphProtectionEntry[] = [];
  for (const entry of entries) {
    const inRange = entry.target_index < paragraphs.length;
    const currentHash = hashAt(entry.target_index);
    if (inRange && currentHash === entry.target_hash) {
      restored.push(entry);
      continue;
    }
    // The text may merely have moved, even past the old end: relocate on a unique hash first.
    if (!positions) {
      positions = new Map();
      for (let index = 0; index < paragraphs.length; index += 1) {
        const hash = hashAt(index)!;
        positions.set(hash, positions.has(hash) ? -1 : index);
      }
    }
    const match = positions.get(entry.target_hash) ?? -1;
    if (match >= 0) {
      restored.push({ ...entry, target_index: match });
      continue;
    }
    if (!inRange) continue;
    // Fail-safe: keep the index, but the text is not the confirmed one any more, so it is only a manual edit.
    restored.push({ ...entry, target_hash: currentHash as string, origin: 'manual', source_hash: null, direction: null });
  }
  return normalized(restored);
}

/**
 * Whether what a person writes into the translation is protected: the manuscript has a skeleton, a machine's translation or a
 * line someone approved. In one that is all the person's own nothing needs to be.
 */
export function needsProtection(doc: Document, envelope: FormatEnvelopeV6 | null): boolean {
  return envelope !== null || guarded(doc);
}

/**
 * The lines of the translation nothing automatic may change. One taken as it stood is, when a person approved it, and is not
 * when it was only there; of the rest, all a person wrote or changed since the manuscript needed protection.
 */
export function protectedLines(draft: Draft, envelope: FormatEnvelopeV6 | null): Line[] {
  const doc = documentOf(draft);
  const needed = needsProtection(doc, envelope);
  return target_lines(doc).filter(({ by, stood }) => (stood ? !!stood.kept : needed && by !== 'machine'));
}

/** Before the first machine translation or approval: what stands there is the person's own, and nothing to protect. */
export const standing = (doc: Document, envelope: FormatEnvelopeV6 | null): Document => (
  needsProtection(doc, envelope) ? doc : stand(doc, () => null));

type Range = { start: number; end: number };

/** For each of `ranges`, the first of `spans` (in the order of the text, none over another) that holds part of it. */
export function holding<T extends Range>(spans: readonly T[], ranges: readonly Range[]): (T | undefined)[] {
  return ranges.map(({ start, end }) => {
    let [low, high] = [0, spans.length];
    while (low < high) {
      const middle = (low + high) >> 1;
      if (spans[middle]!.end <= start) low = middle + 1;
      else high = middle;
    }
    return low < spans.length && spans[low]!.start < end ? spans[low] : undefined;
  });
}

/** How many paragraphs of the translation, or of `range` of it, hold a protected line. */
export function protectedParagraphs(draft: Draft, envelope: FormatEnvelopeV6 | null, range?: Range): number {
  const lines = protectedLines(draft, envelope).filter(line => !range || (line.start < range.end && range.start < line.end));
  return new Set(holding(segmentParagraphs(draft.target), lines).filter(Boolean)).size;
}

/**
 * The protection entries of a manuscript: each paragraph with a protected line. One is `confirmed` while it reads as it was
 * confirmed; a `manual` one that says of which source was confirmed and then changed in part.
 */
export function paragraphProtectionOf(draft: Draft, envelope: FormatEnvelopeV6 | null): ParagraphProtectionEntry[] {
  const lines = protectedLines(draft, envelope);
  if (!lines.length) return [];
  const paragraphs = segmentParagraphs(draft.target);
  const found = new Map<number, ParagraphProtectionEntry>();
  holding(paragraphs, lines).forEach((paragraph, i) => {
    const kept = lines[i]!.stood?.kept as ParagraphProtectionEntry | undefined;
    if (!paragraph || (found.has(paragraph.index) && !kept?.source_hash)) return;
    const target_hash = found.get(paragraph.index)?.target_hash ?? textSha256(paragraph.text);
    found.set(paragraph.index, {
      ...(kept?.source_hash ? kept : MANUAL), ...(kept?.target_hash === target_hash ? {} : { origin: 'manual' }),
      target_index: paragraph.index, target_hash,
    });
  });
  return [...found.values()];
}

/**
 * The entry that protects each of `lines`: that of its paragraph, or, where a person edited one never confirmed and the file tells
 * whose each line is, only for the lines that are not a machine's.
 */
function heldBy(entries: readonly ParagraphProtectionEntry[], paragraphs: readonly TmSegment[], lines: readonly Line[]) {
  const byIndex = new Map(entries.map(entry => [entry.target_index, entry]));
  const named = holding(paragraphs, lines).map(paragraph => byIndex.get(paragraph?.index ?? -1));
  const told = new Set(named.filter((entry, i) => entry && !entry.source_hash && lines[i]!.by !== 'machine'));
  return named.map((entry, i) => (entry && told.has(entry) && lines[i]!.by === 'machine' ? undefined : entry));
}

/**
 * What a file, which lists 512, says of `entries` with the translation `state` beside them. Of more, it leaves some out, `manual`
 * ones first: the lines they protect are a person's in the state, and a full list protects all of those.
 */
export function listedProtection(
  entries: readonly ParagraphProtectionEntry[], state: TranslationState | null, { source, target }: Pick<Draft, 'source' | 'target'>,
): { entries: readonly ParagraphProtectionEntry[]; state: TranslationState | null } {
  const over = entries.length - MAX_PROTECTED_PARAGRAPHS;
  const read = over > 0 ? decodeState(state, source, target) : null;
  if (!state || !read) return { entries, state };
  const left = new Set([...entries].sort((a, b) => Number(a.origin === 'confirmed') - Number(b.origin === 'confirmed')).slice(0, over));
  const lines = target_lines(read.document);
  const held = heldBy([...left], segmentParagraphs(target), lines);
  return {
    entries: entries.filter(entry => !left.has(entry)),
    state: writtenByHand(state, lines.filter((line, i) => held[i] && line.by === 'machine')),
  };
}

/**
 * Take an opened manuscript's translation as it stands, the lines its `entries` name protected. A full list beside a translation
 * state may have left others out: every line that is not a machine's is.
 */
export function openProtection(
  draft: Draft, saved: readonly ParagraphProtectionEntry[], stated = false, long?: LongState,
): void {
  const paragraphs = saved.length ? segmentParagraphs(draft.target) : [];
  const entries = restoreParagraphProtection(saved, paragraphs);
  let doc: Document;
  if (stated) {
    doc = documentOf(draft);
  } else {
    // Without a usable v8 snapshot, only resolved protection and completed
    // records that survived text and direction validation establish authorship.
    const approved = entries.map(({ target_index }): [number, number] => {
      const p = paragraphs[target_index]!;
      return [p.coreStart, p.coreEnd];
    });
    if (long) for (const i of long.progress.completed) {
      const record = long.records[i]!;
      approved.push([record.target_start, record.target_end]);
    }
    doc = Document.reopen(draft.source, draft.target, draft.alignments, approved);
  }
  const held = entries.length ? heldBy(entries, paragraphs, target_lines(doc)) : [];
  const full = stated && entries.length === MAX_PROTECTED_PARAGRAPHS;
  setDocument(draft, stand(doc, ({ by }, i) => held[i] ?? (full && by !== 'machine' ? MANUAL : null)));
}

/** A person confirmed the translation at each of `rows`, as that of its `source`. */
export function confirmTranslation(
  draft: Draft, envelope: FormatEnvelopeV6 | null, rows: readonly (Range & { source: string })[],
): void {
  const doc = standing(documentOf(draft), envelope);
  const lines = target_lines(doc);
  const paragraphs = holding(segmentParagraphs(draft.target), lines);
  const confirmed = holding([...rows].sort((a, b) => a.start - b.start), lines);
  setDocument(draft, stand(doc, (_, i) => {
    const [row, paragraph] = [confirmed[i], paragraphs[i]];
    return row && paragraph ? {
      target_index: paragraph.index, target_hash: textSha256(paragraph.text), origin: 'confirmed',
      source_hash: textSha256(row.source), direction: languageDirectionOf(directionOf(draft)),
    } : undefined;
  }));
}

/**
 * A term put into many places, or an alignment, changes no line's protection. `after` has the lines of `before`.
 */
export function sameProtection(before: Draft, after: Draft, envelope: FormatEnvelopeV6 | null): void {
  const [was, doc] = [documentOf(before), documentOf(after)];
  const held = new Map(protectedLines(before, envelope).map(line => [line, line.stood?.kept ?? MANUAL]));
  const lines = target_lines(was);
  if (lines.length !== target_lines(doc).length) return;
  // `false`: not protected, but in a manuscript where what a person writes next is.
  setDocument(after, stand(doc, ({ by }, i) => held.get(lines[i]!) ?? (by === 'machine' ? undefined : false)));
}
