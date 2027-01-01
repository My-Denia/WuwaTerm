// The v6 runtime side of the manuscript container (contracts/manuscript-v6/SPEC.md):
// turning a live structured skeleton into a persisted format envelope, verifying
// one when a file is reopened, and which lines of the translation are protected.
// Zero React imports.
import { segmentInputs } from './long-review.ts';
import { projection, releaseSession, project, legacyProtection } from './draft-ownership.ts';
import { validFormatEnvelope } from './manuscript.js';
import { openSession, query, type ManuscriptStep } from './ownership.ts';
import { sha256Hex } from './review-report.js';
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
    // No parser digest on failure. Check before retaining an unavailable skeleton.
    if (textSha256(envelope.raw) !== envelope.raw_sha256) return { status: 'rejected', reason: 'raw_sha256' };
    if (
      (cause instanceof StructuredFormatError && cause.code === 'structured_kernel_unavailable')
      || cause instanceof TextKernelUnavailableError
    ) {
      return { status: 'kernel_unavailable', envelope };
    }
    return { status: 'rejected', reason: 'parse' };
  }
  if (structured.rawSha256 !== envelope.raw_sha256) return { status: 'rejected', reason: 'raw_sha256' };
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

/** The v6 paragraph field is a compatibility projection. The unit decisions
 * themselves live in the same snapshot as the texts and the pending work. */
export function paragraphProtectionOf(draft: Draft, listed = true) {
  return projection(draft).query<ParagraphProtectionEntry[]>({ op: 'protection', listed });
}

export function fileProtection(draft: Draft) {
  return projection(draft).restoredProtection ? paragraphProtectionOf(draft) : [];
}

export function protectedParagraphs(draft: Draft, range?: { start: number; end: number }) {
  return projection(draft).query<number>({
    op: 'protection', count: true, range: range && [range.start, range.end],
  });
}

export function openProtection(
  draft: Draft, entries: readonly ParagraphProtectionEntry[], version: number | null = null, long?: LongState,
  formatEnvelope?: FormatEnvelopeV6 | null,
) {
  const approved: [number, number][] = [];
  if (!version && long) for (const i of long.progress.completed) {
    const row = segmentInputs(draft).items[i]!.range;
    approved.push([row.target_start, row.target_end]);
  }
  if (approved.length) releaseSession(draft);
  const session = approved.length
    ? openSession(draft.source, draft.target, { alignments: draft.alignments, confirmed: approved, format_envelope: formatEnvelope })
    : projection(draft).session;
  if (entries.length || approved.length) {
    const step = entries.length ? query<ManuscriptStep>(session, { op: 'restore_protection', entries, version }) : undefined;
    project(draft, session, step, !!entries.length && legacyProtection(session));
  }
}
