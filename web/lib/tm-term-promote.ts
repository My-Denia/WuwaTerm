// Pure, deterministic lexical-edit extraction for suggesting a one-click
// "Also save to My terms" promotion when a user edits a translation and
// confirms it into Translation Memory. Zero React or storage dependencies.
import { TERMBASE_LIMITS } from './generated/termbase-contract.ts';
import {
  findMatchingTermbaseEntry,
  findSameSourceTermbaseEntry,
  type TermbaseDirection,
  type TermbaseEntry,
  type TermbaseKind,
} from './termbase.ts';
import {
  ENGLISH_FUNCTION_WORDS,
  HAS_HAN_RE,
  LONE_SURROGATE,
  NON_CJK_WORD_CHAR_RE,
  PURE_NUMBER_OR_PUNCT_RE,
  SENTENCE_PUNCT_RE,
  extractHeadingSpan,
  extractQuotedSpans,
  extractSpeakerSpan,
  findScalarSpans,
  scalarCount,
  splitNonEmptyLines,
  surfaceMatchInText,
} from './text-surface-helpers.ts';

export type TmLexicalTermReference = {
  source: string;
  zh: string;
  en: string;
  kind?: string;
};

export type TmLexicalTermCandidate = {
  source: string;
  target: string;
  direction: TermbaseDirection;
  kind: TermbaseKind;
  beforeTargetFragment: string;
  action: 'add' | 'update';
  existingTarget?: string;
};

export type ExtractTmLexicalTermInput = {
  sourceText: string;
  beforeTarget: string;
  afterTarget: string;
  direction: TermbaseDirection;
  promptReferences?: readonly TmLexicalTermReference[] | null;
  existingTermbase?: readonly TermbaseEntry[];
};

const MAX_PROMOTE_SOURCE_SCALARS = Math.min(40, TERMBASE_LIMITS.source.max);
const MAX_PROMOTE_TARGET_SCALARS = Math.min(48, TERMBASE_LIMITS.target.max);
const MAX_PROMOTE_CJK_SCALARS = 20;
const MAX_PROMOTE_LATIN_WORDS = 6;
const MAX_SHORT_TERM_CJK_SCALARS = 10;
const MAX_SHORT_TERM_LATIN_WORDS = 4;
const MAX_REWRITE_RATIO = 0.6;

const NOISE_ONLY_RE = /[\s\p{P}\p{S}]+/gu;
const CJK_CLAUSE_MARKER_RE = /[我你您他她它咱了吗呢吧啊呀哦哈]/u;
const ENGLISH_CLAUSE_WORDS = new Set([
  'i', 'you', 'we', 'they', 'he', 'she', 'it', 'me', 'him', 'her', 'us', 'them',
  'my', 'your', 'our', 'their', 'am', 'is', 'are', 'was', 'were', 'be', 'been',
  'do', 'does', 'did', 'have', 'has', 'had', 'will', 'would', 'can', 'could',
  'shall', 'should', 'may', 'might', 'must', 'want', 'wants', 'wanted',
  'need', 'needs', 'go', 'going', 'went', 'take', 'took', 'make', 'made',
  'get', 'got', 'let', "don't", "doesn't", "didn't", "won't", "can't",
  "couldn't", "i'm", "you're", "we're", "they're", "it's", "that's", "let's",
]);

function stripNoise(text: string): string {
  return text.replace(NOISE_ONLY_RE, '').toLowerCase();
}

function isLatinWordChar(ch: string | undefined): boolean {
  if (!ch) return false;
  return ch === '-' || ch === "'" || ch === '’' || NON_CJK_WORD_CHAR_RE.test(ch);
}

function hasScatteredInteriorMatch(oldText: string, newText: string): boolean {
  const oldClean = oldText.trim();
  const newClean = newText.trim();
  if (!oldClean || !newClean) return false;

  const oldWords = oldClean.split(/\s+/u).filter(Boolean);
  const newWords = newClean.split(/\s+/u).filter(Boolean);
  if (oldWords.length >= 4 && newWords.length >= 4) {
    const newSet = new Set(newWords.map(w => w.toLowerCase()));
    let shared = 0;
    for (const w of oldWords) {
      if (newSet.has(w.toLowerCase())) shared += 1;
    }
    if (shared >= 3) return true;
  }

  const oldCompact = Array.from(oldClean.replace(/\s+/gu, ''));
  const newCompact = newClean.replace(/\s+/gu, '');
  if (oldCompact.length >= 8 && scalarCount(newCompact) >= 8) {
    for (let i = 1; i + 6 < oldCompact.length; i += 1) {
      const sub = oldCompact.slice(i, i + 6).join('');
      if (newCompact.includes(sub)) return true;
    }
  }
  return false;
}

function isValidTermSide(value: string, maxScalars: number): boolean {
  const trimmed = value.trim();
  if (!trimmed) return false;
  if (trimmed.includes('\u0000') || LONE_SURROGATE.test(trimmed)) return false;
  if (PURE_NUMBER_OR_PUNCT_RE.test(trimmed)) return false;
  if (SENTENCE_PUNCT_RE.test(trimmed) || trimmed.endsWith('.')) return false;
  if (trimmed.includes(', ') || trimmed.includes('，')) return false;
  const len = scalarCount(trimmed);
  if (len < 1 || len > maxScalars) return false;
  if (HAS_HAN_RE.test(trimmed)) {
    if (len > MAX_PROMOTE_CJK_SCALARS) return false;
  } else {
    const words = trimmed.split(/\s+/u).filter(Boolean);
    if (words.length > MAX_PROMOTE_LATIN_WORDS) return false;
    if (words.length === 1 && len < 2) return false;
  }
  return true;
}

function looksLikeShortClause(text: string): boolean {
  if (CJK_CLAUSE_MARKER_RE.test(text)) return true;
  const words = text.toLowerCase().split(/\s+/u).filter(Boolean);
  return words.some(w => ENGLISH_CLAUSE_WORDS.has(w));
}

function isConciseNominalPhrase(text: string, maxScalars: number): boolean {
  if (!isValidTermSide(text, maxScalars)) return false;
  const trimmed = text.trim();
  if (trimmed.includes('\n') || looksLikeShortClause(trimmed)) return false;
  if (HAS_HAN_RE.test(trimmed)) {
    return scalarCount(trimmed) <= MAX_SHORT_TERM_CJK_SCALARS;
  }
  const words = trimmed.split(/\s+/u).filter(Boolean);
  return words.length >= 1 && words.length <= MAX_SHORT_TERM_LATIN_WORDS;
}

/**
 * Unanchored short-phrase edits must preserve a non-trivial lexical anchor (e.g. shared word
 * `"Circuit"` in `"Resonance Circuit" -> "Forte Circuit"` or shared CJK morpheme) so a short
 * full-sentence rewrite (`"I want to go home" -> "Take me back"`) is never suggested as a term.
 */
function hasSharedLexicalAnchor(prefixText: string, suffixText: string): boolean {
  const unchanged = `${prefixText} ${suffixText}`.trim();
  const lexical = unchanged.replace(NOISE_ONLY_RE, '');
  if (scalarCount(lexical) < 2) return false;
  if (HAS_HAN_RE.test(lexical)) return true;
  const tokens = unchanged
    .toLowerCase()
    .split(/[^a-z0-9'’-]+/u)
    .filter(token => token.length >= 2 && !ENGLISH_FUNCTION_WORDS.has(token));
  return tokens.length >= 1;
}

/**
 * Compares a pre-edit/model translation (`beforeTarget`) with the user's edited and TM-confirmed
 * translation (`afterTarget`) to detect a single clean lexical/phrase edit that can be promoted
 * into the local in-memory termbase (`wuwaterm-termbase-v1`).
 *
 * Returns `null` when the change looks like a whole-sentence rewrite, short-clause rewrite,
 * scattered multi-edit, punctuation/whitespace-only tweak, oversized phrase, unaligned prose
 * change, or an identical entry already present in `existingTermbase`.
 */
export function extractTmLexicalTermCandidate(
  input: ExtractTmLexicalTermInput,
): TmLexicalTermCandidate | null {
  const source = input.sourceText.trim();
  const before = input.beforeTarget.trim();
  const after = input.afterTarget.trim();
  if (!source || !before || !after || before === after) return null;
  if (source.includes('\n\n') || before.includes('\n\n') || after.includes('\n\n')) return null;
  if (
    source.includes('\u0000') || before.includes('\u0000') || after.includes('\u0000')
    || LONE_SURROGATE.test(source) || LONE_SURROGATE.test(before) || LONE_SURROGATE.test(after)
  ) {
    return null;
  }
  if (stripNoise(before) === stripNoise(after)) return null;

  const bChars = Array.from(before);
  const aChars = Array.from(after);
  const minLen = Math.min(bChars.length, aChars.length);

  let prefix = 0;
  while (prefix < minLen && bChars[prefix] === aChars[prefix]) prefix += 1;

  let suffix = 0;
  while (
    prefix + suffix < minLen
    && bChars[bChars.length - 1 - suffix] === aChars[aChars.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const rawOldStart = prefix;
  const rawOldEnd = bChars.length - suffix;
  const rawNewEnd = aChars.length - suffix;
  const delta = aChars.length - bChars.length;
  const rawOld = bChars.slice(rawOldStart, rawOldEnd).join('');
  const rawNew = aChars.slice(rawOldStart, rawNewEnd).join('');

  // Expand raw edit outward to whole Latin/alphanumeric word boundaries when a Latin word was split.
  let expStart = rawOldStart;
  let expOldEnd = rawOldEnd;
  let expNewEnd = rawNewEnd;
  const touchesLatinLeft =
    isLatinWordChar(bChars[rawOldStart])
    || isLatinWordChar(aChars[rawOldStart])
    || (rawOldStart > 0 && isLatinWordChar(bChars[rawOldStart - 1]) && isLatinWordChar(bChars[rawOldEnd]));
  if (touchesLatinLeft) {
    while (expStart > 0 && isLatinWordChar(bChars[expStart - 1])) expStart -= 1;
  }
  const touchesLatinRight =
    (rawOldEnd > rawOldStart && isLatinWordChar(bChars[rawOldEnd - 1]))
    || (rawNewEnd > rawOldStart && isLatinWordChar(aChars[rawNewEnd - 1]))
    || (rawOldEnd < bChars.length && isLatinWordChar(bChars[rawOldEnd]) && rawOldStart > 0 && isLatinWordChar(bChars[rawOldStart - 1]));
  if (touchesLatinRight) {
    while (expOldEnd < bChars.length && expNewEnd < aChars.length && isLatinWordChar(bChars[expOldEnd])) {
      expOldEnd += 1;
      expNewEnd += 1;
    }
  }
  const expOld = bChars.slice(expStart, expOldEnd).join('').trim();
  const expNew = aChars.slice(expStart, expNewEnd).join('').trim();

  const existing = input.existingTermbase ?? [];

  const finalize = (
    rawSource: string,
    rawTarget: string,
    beforeFragment: string,
    kind: TermbaseKind,
    isShortSegment: boolean,
  ): TmLexicalTermCandidate | null => {
    const candSource = rawSource.trim();
    const candTarget = rawTarget.trim();
    const oldFrag = beforeFragment.trim();
    if (!oldFrag || candTarget === oldFrag) return null;
    if (!isValidTermSide(candSource, MAX_PROMOTE_SOURCE_SCALARS)) return null;
    if (!isValidTermSide(candTarget, MAX_PROMOTE_TARGET_SCALARS)) return null;
    if (!isShortSegment) {
      const unchangedScalars = prefix + suffix;
      const changedOldLen = rawOldEnd - rawOldStart;
      const changedNewLen = rawNewEnd - rawOldStart;
      if (unchangedScalars < 3) return null;
      if (bChars.length >= 16 && (changedOldLen / bChars.length > MAX_REWRITE_RATIO || changedNewLen / aChars.length > MAX_REWRITE_RATIO)) {
        return null;
      }
      if (hasScatteredInteriorMatch(rawOld, rawNew)) return null;
    }
    if (findMatchingTermbaseEntry(existing, { source: candSource, target: candTarget, direction: input.direction })) {
      return null;
    }
    const sameSource = findSameSourceTermbaseEntry(existing, { source: candSource, direction: input.direction });
    return {
      source: candSource,
      target: candTarget,
      direction: input.direction,
      kind,
      beforeTargetFragment: oldFrag,
      action: sameSource ? 'update' : 'add',
      ...(sameSource ? { existingTarget: sameSource.target } : {}),
    };
  };

  const enclosingReplacement = (spanStart: number, spanEnd: number): { oldText: string; newText: string } | null => {
    if (spanStart > rawOldStart || rawOldEnd > spanEnd) return null;
    const newEnd = spanEnd + delta;
    if (spanStart < 0 || newEnd <= spanStart || newEnd > aChars.length) return null;
    const oldText = bChars.slice(spanStart, spanEnd).join('');
    const newText = aChars.slice(spanStart, newEnd).join('');
    return { oldText, newText };
  };

  // Strategy 1: Prompt references from model translation (or review findings) whose target span encloses the edit.
  if (Array.isArray(input.promptReferences) && input.promptReferences.length > 0) {
    for (const ref of input.promptReferences) {
      if (ref.kind === 'memory_reference') continue;
      const refSource = (ref.source || (input.direction === 'en' ? ref.zh : ref.en)).trim();
      const refTarget = (input.direction === 'en' ? ref.en : ref.zh).trim();
      if (!refSource || !refTarget) continue;
      if (!surfaceMatchInText(source, refSource)) continue;
      for (const span of findScalarSpans(before, refTarget)) {
        const rep = enclosingReplacement(span.start, span.end);
        if (!rep) continue;
        const hit = finalize(refSource, rep.newText, rep.oldText, 'preferred_term', false);
        if (hit) return hit;
      }
    }
  }

  // Strategy 2: Existing local termbase entry whose rendering in `beforeTarget` was edited to a new rendering.
  for (const entry of existing) {
    if (entry.direction !== input.direction) continue;
    if (!surfaceMatchInText(source, entry.source)) continue;
    for (const span of findScalarSpans(before, entry.target)) {
      const rep = enclosingReplacement(span.start, span.end);
      if (!rep) continue;
      const hit = finalize(entry.source, rep.newText, rep.oldText, entry.kind, false);
      if (hit) return hit;
    }
  }

  // Strategy 3: Structural alignment via shared parsers (speaker tags, short headings, single-per-line quoted spans).
  const srcLines = splitNonEmptyLines(source);
  const beforeLines = splitNonEmptyLines(before);
  const sameLineCount = srcLines.length > 0 && srcLines.length === beforeLines.length;
  if (sameLineCount) {
    for (let i = 0; i < srcLines.length; i += 1) {
      const srcSpeaker = extractSpeakerSpan(srcLines[i]!);
      const beforeSpeaker = extractSpeakerSpan(beforeLines[i]!);
      if (srcSpeaker && beforeSpeaker) {
        const rep = enclosingReplacement(beforeSpeaker.start, beforeSpeaker.end);
        if (rep) {
          const hit = finalize(srcSpeaker.text, rep.newText, rep.oldText, 'preferred_term', false);
          if (hit) return hit;
        }
      }
      const srcHeading = extractHeadingSpan(srcLines[i]!);
      const beforeHeading = extractHeadingSpan(beforeLines[i]!);
      if (srcHeading && beforeHeading) {
        const rep = enclosingReplacement(beforeHeading.start, beforeHeading.end);
        if (rep) {
          const hit = finalize(srcHeading.text, rep.newText, rep.oldText, 'preferred_term', srcLines.length === 1);
          if (hit) return hit;
        }
      }
      const lineSrcQuotes = extractQuotedSpans(srcLines[i]!.text).filter(q => isValidTermSide(q.text, MAX_PROMOTE_SOURCE_SCALARS));
      const lineBeforeQuotes = extractQuotedSpans(beforeLines[i]!.text).filter(q => isValidTermSide(q.text, MAX_PROMOTE_TARGET_SCALARS));
      if (lineSrcQuotes.length === 1 && lineBeforeQuotes.length === 1) {
        const q = lineBeforeQuotes[0]!;
        const qStart = beforeLines[i]!.start + q.start;
        const qEnd = beforeLines[i]!.start + q.end;
        const rep = enclosingReplacement(qStart, qEnd);
        if (rep) {
          const standaloneQuote = srcLines.length === 1 && bChars.length <= (q.end - q.start) + 2;
          const hit = finalize(lineSrcQuotes[0]!.text, rep.newText, rep.oldText, 'preferred_term', standaloneQuote);
          if (hit) return hit;
        }
      }
    }
  }

  // Strategy 4: Concise nominal term/phrase segment with explicit partial lexical continuity
  // (rejects short-sentence full rewrites like `我想回家`: `I want to go home` -> `Take me back`).
  const prefixText = bChars.slice(0, prefix).join('');
  const suffixText = bChars.slice(bChars.length - suffix).join('');
  if (
    isConciseNominalPhrase(source, MAX_PROMOTE_SOURCE_SCALARS)
    && isConciseNominalPhrase(before, MAX_PROMOTE_TARGET_SCALARS)
    && isConciseNominalPhrase(after, MAX_PROMOTE_TARGET_SCALARS)
    && hasSharedLexicalAnchor(prefixText, suffixText)
  ) {
    const hit = finalize(source, after, before, 'preferred_term', true);
    if (hit) return hit;
  }

  // Strategy 5: Verbatim source surface match (`expOld` kept untranslated in `before`, or `expNew` restored verbatim from `source`).
  if (expOld && expNew) {
    const oldInSource = surfaceMatchInText(source, expOld);
    if (oldInSource && !ENGLISH_FUNCTION_WORDS.has(oldInSource.toLowerCase())) {
      const hit = finalize(oldInSource, expNew, expOld, 'preferred_term', false);
      if (hit) return hit;
    }
    const newInSource = surfaceMatchInText(source, expNew);
    if (newInSource && !ENGLISH_FUNCTION_WORDS.has(newInSource.toLowerCase())) {
      const hit = finalize(newInSource, newInSource, expOld, 'do_not_translate', false);
      if (hit) return hit;
    }
  }

  return null;
}
