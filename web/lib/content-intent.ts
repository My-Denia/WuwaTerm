// Zero-LLM content-driven intent detection, direction resolution, occurrence lookup,
// and safe previewed replacement helpers for contextual knowledge inspection.

import type { TextChange } from './draft-ownership.ts';
import { offsets, scalarLength } from './editor-coords.ts';
import type { TermbaseEntry } from './termbase.ts';
import { scalarOffset, type ScalarOffset, type Span } from './workbench-model.ts';

const CJK_RE = /[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]/u;
const KANA_OR_HANGUL_RE = /[\u3040-\u30ff\uac00-\ud7af]/u;
const SENTENCE_PUNCT_RE = /[。！？!?；;：:\n\r]/u;
const LATIN_WORD_RE = /[A-Za-z0-9]/u;

export function normMatch(value: string): string {
  return value.trim().toLowerCase();
}

type TermPair = Pick<TermbaseEntry, 'source' | 'target' | 'direction'>;

// Sense rows carry folded English names while dossiers retain display casing.
export function isAdoptedPair(entries: readonly TermPair[], pair: TermPair): boolean {
  const source = normMatch(pair.source);
  const target = normMatch(pair.target);
  return entries.some(entry => entry.direction === pair.direction
    && normMatch(entry.source) === source && normMatch(entry.target) === target);
}

export type SingleTermDetection = {
  isTermCandidate: boolean;
  surface: string;
  script: 'cjk' | 'latin' | 'mixed';
};

/**
 * Pure local zero-LLM heuristic (using native Intl.Segmenter when available) to detect
 * whether an input string looks like a single term/entity rather than a full sentence.
 */
export function detectSingleTermCandidate(raw: string): SingleTermDetection {
  const surface = raw.trim();
  if (!surface) return { isTermCandidate: false, surface: '', script: 'latin' };
  const scalars = Array.from(surface);
  if (scalars.length > 32 || SENTENCE_PUNCT_RE.test(surface)) {
    return { isTermCandidate: false, surface, script: CJK_RE.test(surface) ? 'cjk' : 'latin' };
  }
  const hasCjk = CJK_RE.test(surface) || KANA_OR_HANGUL_RE.test(surface);
  const hasLatin = LATIN_WORD_RE.test(surface);
  const script: SingleTermDetection['script'] = hasCjk && hasLatin ? 'mixed' : hasCjk ? 'cjk' : 'latin';

  // Reject multi-clause comma sentences.
  if (/[，,]/u.test(surface)) {
    return { isTermCandidate: false, surface, script };
  }

  const IntlWithSegmenter = typeof Intl !== 'undefined'
    ? (Intl as unknown as {
        Segmenter?: new (
          locale: string,
          options: { granularity: 'word' },
        ) => { segment(input: string): Iterable<{ segment: string; isWordLike?: boolean }> };
      })
    : undefined;

  if (IntlWithSegmenter?.Segmenter) {
    try {
      const locale = hasCjk ? 'zh' : 'en';
      const segmenter = new IntlWithSegmenter.Segmenter(locale, { granularity: 'word' });
      let wordCount = 0;
      for (const part of segmenter.segment(surface)) {
        if (part.isWordLike) wordCount += 1;
      }
      if (hasCjk) {
        const compactLen = scalars.filter(ch => !/\s/u.test(ch)).length;
        const ok = compactLen >= 1 && compactLen <= 12 && wordCount >= 1 && wordCount <= 4;
        return { isTermCandidate: ok, surface, script };
      }
      const ok = wordCount >= 1 && wordCount <= 4;
      return { isTermCandidate: ok, surface, script };
    } catch {
      // Fall through to lightweight regex fallback.
    }
  }

  if (hasCjk) {
    const compactLen = scalars.filter(ch => !/\s/u.test(ch)).length;
    return { isTermCandidate: compactLen >= 1 && compactLen <= 12, surface, script };
  }
  const words = surface.split(/\s+/u).filter(Boolean);
  return { isTermCandidate: words.length >= 1 && words.length <= 4, surface, script };
}

/**
 * Resolve Core `POST /v1/knowledge/inspect` `direction` (`en` = zh->en lookup, `zh` = en->zh lookup).
 * Critically flips the direction when inspecting a selection from the target editor so e.g.
 * selecting an English word in a `zh -> en` target box queries English official entries instead of Chinese.
 */
export function resolveInspectDirection(
  side: 'source' | 'target',
  docDirection: 'en' | 'zh',
  autoDirection: boolean,
  surface: string,
): 'en' | 'zh' {
  if (autoDirection) {
    return CJK_RE.test(surface) ? 'en' : 'zh';
  }
  if (side === 'target') {
    return docDirection === 'en' ? 'zh' : 'en';
  }
  return docDirection;
}

/**
 * Find all occurrences of `surface` in `text`, returning Unicode scalar Spans.
 * Uses ASCII case-insensitive matching for Latin/ASCII surfaces and exact matching for CJK.
 */
export function findSurfaceOccurrences(text: string, surface: string, limit = 50): Span[] {
  const needle = surface.trim();
  if (!text || !needle || limit <= 0) return [];
  const textChars = Array.from(text);
  const needleChars = Array.from(needle);
  if (needleChars.length === 0 || needleChars.length > textChars.length) return [];

  const isAscii = /^[\x00-\x7f]+$/u.test(needle);
  const foldedNeedle = isAscii ? needleChars.map(c => c.toLowerCase()) : needleChars;
  const foldedText = isAscii ? textChars.map(c => c.toLowerCase()) : textChars;
  const wordBoundaryRequired = isAscii && /^[A-Za-z0-9]/.test(needle) && /[A-Za-z0-9]$/.test(needle);
  const isWordChar = (ch: string | undefined) => Boolean(ch && /[A-Za-z0-9_]/u.test(ch));

  const matches: Span[] = [];
  const lastStart = foldedText.length - foldedNeedle.length;
  for (let i = 0; i <= lastStart; i += 1) {
    let ok = true;
    for (let j = 0; j < foldedNeedle.length; j += 1) {
      if (foldedText[i + j] !== foldedNeedle[j]) {
        ok = false;
        break;
      }
    }
    if (!ok) continue;
    if (wordBoundaryRequired) {
      if (isWordChar(textChars[i - 1]) || isWordChar(textChars[i + foldedNeedle.length])) continue;
    }
    const end = i + foldedNeedle.length;
    matches.push({
      start: scalarOffset(i),
      end: scalarOffset(end),
      text: textChars.slice(i, end).join(''),
    });
    if (matches.length >= limit) break;
    i = end - 1;
  }
  return matches;
}

/**
 * Extract a bounded surrounding excerpt (<= maxScalars Unicode scalars) around `span` for
 * `POST /v1/knowledge/inspect`'s `context_excerpt`.
 */
export function extractContextExcerpt(text: string, span: Span | null, maxScalars = 240): string | null {
  if (!text.trim()) return null;
  const chars = Array.from(text);
  if (chars.length <= maxScalars) return text.trim() || null;
  if (!span) return chars.slice(0, maxScalars).join('').trim() || null;
  const spanLen = Math.max(0, span.end - span.start);
  const pad = Math.max(0, Math.floor((maxScalars - spanLen) / 2));
  let start = Math.max(0, span.start - pad);
  const end = Math.min(chars.length, start + maxScalars);
  if (end - start < maxScalars) {
    start = Math.max(0, end - maxScalars);
  }
  return chars.slice(start, end).join('').trim() || null;
}

export type ReplacementPreviewItem = {
  span: Span;
  beforeExcerpt: string;
  afterExcerpt: string;
};

/**
 * Build before/after excerpt previews for each candidate target occurrence so users can
 * selectively check/uncheck before applying (preventing homograph false positives).
 */
export function buildReplacementPreviews(
  targetText: string,
  search: string,
  replacement: string,
  limit = 40,
): ReplacementPreviewItem[] {
  const occurrences = findSurfaceOccurrences(targetText, search, limit);
  if (occurrences.length === 0) return [];
  const chars = Array.from(targetText);
  return occurrences.map(span => {
    const ctxStart = Math.max(0, span.start - 20);
    const ctxEnd = Math.min(chars.length, span.end + 20);
    const left = chars.slice(ctxStart, span.start).join('');
    const right = chars.slice(span.end, ctxEnd).join('');
    const prefix = ctxStart > 0 ? '…' : '';
    const suffix = ctxEnd < chars.length ? '…' : '';
    return {
      span,
      beforeExcerpt: `${prefix}${left}${span.text}${right}${suffix}`,
      afterExcerpt: `${prefix}${left}${replacement}${right}${suffix}`,
    };
  });
}

/**
 * Use the same ordered edits to write the text and move review marks, regardless of click order.
 * Returns null if any span no longer matches `text`.
 */
export function applySelectedReplacements(
  text: string,
  spans: readonly Span[],
  replacement: string,
): { changes: TextChange[]; nextText: string; appliedCount: number; firstSpan: Span | null } | null {
  if (spans.length === 0) return { changes: [], nextText: text, appliedCount: 0, firstSpan: null };
  const sorted = [...spans].sort((a, b) => a.start - b.start);
  const at = offsets(text);
  const chunks: string[] = [];
  const changes: TextChange[] = [];
  let cursor = 0;
  for (const span of sorted) {
    const { start, end } = span;
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start || end > at.length) return null;
    const from = at.unit(start);
    const to = at.unit(end);
    if (from < cursor || text.slice(from, to) !== span.text) return null;
    chunks.push(text.slice(cursor, from), replacement);
    changes.push({ start, oldEnd: end, inserted: replacement });
    cursor = to;
  }
  chunks.push(text.slice(cursor));
  const first = sorted[0]!;
  return {
    changes,
    nextText: chunks.join(''),
    appliedCount: changes.length,
    firstSpan: {
      start: first.start,
      end: scalarOffset(first.start + scalarLength(replacement)),
      text: replacement,
    },
  };
}

export function extractWordAtCaret(text: string, caretScalar: ScalarOffset): Span | null {
  if (!text) return null;
  const chars = Array.from(text);
  const pos = Math.max(0, Math.min(chars.length, caretScalar));
  const at = pos < chars.length && !/\s/u.test(chars[pos]!) ? pos : pos > 0 ? pos - 1 : 0;
  const ch = chars[at];
  if (!ch || /\s/u.test(ch) || SENTENCE_PUNCT_RE.test(ch)) return null;
  if (/[A-Za-z0-9_-]/u.test(ch)) {
    let start = at;
    let end = at + 1;
    while (start > 0 && /[A-Za-z0-9_-]/u.test(chars[start - 1]!)) start -= 1;
    while (end < chars.length && /[A-Za-z0-9_-]/u.test(chars[end]!)) end += 1;
    return { start: scalarOffset(start), end: scalarOffset(end), text: chars.slice(start, end).join('') };
  }
  // For CJK without explicit selection, grab a short contiguous CJK run (<= 8 chars) or segment around caret.
  const IntlWithSegmenter = typeof Intl !== 'undefined'
    ? (Intl as unknown as {
        Segmenter?: new (
          locale: string,
          options: { granularity: 'word' },
        ) => { segment(input: string): Iterable<{ segment: string; index: number; isWordLike?: boolean }> };
      })
    : undefined;
  if (IntlWithSegmenter?.Segmenter) {
    try {
      const seg = new IntlWithSegmenter.Segmenter('zh', { granularity: 'word' });
      let scalarCursor = 0;
      for (const part of seg.segment(text)) {
        const len = Array.from(part.segment).length;
        if (at >= scalarCursor && at < scalarCursor + len && part.isWordLike && part.segment.trim()) {
          return {
            start: scalarOffset(scalarCursor),
            end: scalarOffset(scalarCursor + len),
            text: part.segment,
          };
        }
        scalarCursor += len;
      }
    } catch {
      // Fallback below.
    }
  }
  const end = Math.min(chars.length, at + 2);
  return { start: scalarOffset(at), end: scalarOffset(end), text: chars.slice(at, end).join('') };
}

export type FallbackInspectProvenanceDecision = {
  error: boolean;
  dictionaryUnavailable: boolean;
  provenance: 'official_confirmed' | 'retrieval_candidate' | 'unrecorded_model' | null;
};

/**
 * Derive fallback provenance from independent dictionary (/api/terms) and knowledge
 * (/api/knowledge/query) outcomes so a failed/timed-out dictionary lookup is never
 * mislabeled as `unrecorded_model`.
 */
export function resolveFallbackInspectOutcome(input: {
  termsOk: boolean;
  hasOfficial: boolean;
  kbOk: boolean;
  hasKbEvidence: boolean;
}): FallbackInspectProvenanceDecision {
  if (!input.termsOk && !input.kbOk) {
    return { error: true, dictionaryUnavailable: true, provenance: null };
  }
  if (!input.termsOk) {
    return {
      error: false,
      dictionaryUnavailable: true,
      provenance: input.hasKbEvidence ? 'retrieval_candidate' : null,
    };
  }
  if (input.hasOfficial) {
    return { error: false, dictionaryUnavailable: false, provenance: 'official_confirmed' };
  }
  if (input.hasKbEvidence) {
    return { error: false, dictionaryUnavailable: false, provenance: 'retrieval_candidate' };
  }
  if (!input.kbOk) {
    return { error: false, dictionaryUnavailable: false, provenance: null };
  }
  return { error: false, dictionaryUnavailable: false, provenance: 'unrecorded_model' };
}
