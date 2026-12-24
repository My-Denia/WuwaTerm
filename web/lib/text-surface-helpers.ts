// Pure, zero-dependency surface matching and structural text parsing helpers
// shared by `lib/entity-profiles.ts` and `lib/tm-term-promote.ts`.
// All span coordinates are Unicode scalar offsets (`Array.from`).

export const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/u;
export const LONE_SURROGATE_GLOBAL = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/gu;
export const HEADING_RE = /^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$/;
export const LIST_MARKER_RE = /^[ \t]*(?:[-*+>]|[0-9]+[.)])[ \t]+/;
export const SENTENCE_PUNCT_RE = /[。！？!?；;\n\r]/u;
export const SPEAKER_BAD_PUNCT_RE = /[。！？.!?,，;；\n\r]/u;
export const PURE_NUMBER_OR_PUNCT_RE = /^[\d\s\p{P}\p{S}]+$/u;
export const HAS_HAN_RE = /\p{Script=Han}/u;
export const HAS_LATIN_UPPER_RE = /[A-Z]/;

// Non-CJK word character for boundary-aware matching (letters, digits, underscore excluding CJK scripts).
export const NON_CJK_WORD = String.raw`(?!\p{Script=Han}|\p{Script=Hiragana}|\p{Script=Katakana}|\p{Script=Hangul})[\p{L}\p{N}_]`;
export const NON_CJK_WORD_CHAR_RE = new RegExp(`^${NON_CJK_WORD}$`, 'u');
const NON_CJK_WORD_START_RE = new RegExp(`^${NON_CJK_WORD}`, 'u');
const NON_CJK_WORD_END_RE = new RegExp(`${NON_CJK_WORD}$`, 'u');

const QUOTED_SPAN_RE = /《([^《》\n]{1,40})》|「([^「」\n]{1,40})」|『([^『』\n]{1,40})』|“([^“”\n]{1,50})”|"([^"\n]{1,50})"/gu;

export const ENGLISH_FUNCTION_WORDS = new Set([
  'a', 'about', 'across', 'after', 'again', 'against', 'all', 'along',
  'also', 'although', 'among', 'an', 'and', 'another', 'any', 'are',
  'around', 'as', 'at', 'be', 'because', 'before', 'behind', 'being',
  'below', 'beside', 'between', 'beyond', 'both', 'but', 'by', 'can',
  'could', 'despite', 'did', 'do', 'does', 'during', 'each', 'either',
  'else', 'even', 'every', 'except', 'far', 'few', 'for', 'from',
  'further', 'had', 'has', 'have', 'he', 'her', 'here', 'hers',
  'herself', 'him', 'himself', 'his', 'how', 'however', 'i', 'if',
  'in', 'inside', 'into', 'is', 'it', 'its', 'itself', 'just', 'may',
  'me', 'might', 'more', 'most', 'much', 'must', 'my', 'myself',
  'neither', 'no', 'nor', 'not', 'now', 'of', 'off', 'on', 'once',
  'only', 'or', 'other', 'our', 'ours', 'ourselves', 'out', 'outside',
  'over', 'own', 'same', 'she', 'should', 'since', 'so', 'some',
  'still', 'such', 'than', 'that', 'the', 'their', 'theirs', 'them',
  'themselves', 'then', 'there', 'these', 'they', 'this', 'those',
  'though', 'through', 'thus', 'to', 'today', 'too', 'toward', 'towards',
  'under', 'unless', 'until', 'up', 'upon', 'us', 'very', 'was', 'we',
  'were', 'what', 'when', 'where', 'whether', 'which', 'while', 'who',
  'whom', 'why', 'will', 'with', 'within', 'without', 'would', 'yet',
  'you', 'your', 'yours', 'yourself', 'yourselves',
]);

export const NON_SPEAKER_LABELS = new Set([
  'note', 'notes', 'tip', 'tips', 'warning', 'caution', 'summary', 'example', 'examples',
  'effect', 'effects', 'description', 'details', 'title', 'time', 'date', 'location',
  'condition', 'target', 'step', 'steps', 'reason', 'result', 'conclusion', 'source',
  'translation', 'context', 'reference', 'references', 'status', 'type', 'kind', 'mode',
  '注意', '提示', '警告', '说明', '效果', '简介', '备注', '总结', '示例', '例子',
  '标题', '时间', '日期', '地点', '条件', '目标', '步骤', '原因', '结果', '结论',
  '原文', '译文', '参考', '状态', '类型', '模式', '来源',
]);

export type ScalarTextSpan = {
  start: number;
  end: number;
  text: string;
};

export type NonEmptyLineSpan = {
  lineIndex: number;
  start: number;
  end: number;
  text: string;
};

export function cleanControlText(text: string): string {
  return text.replace(LONE_SURROGATE_GLOBAL, '').replaceAll('\u0000', '');
}

export function scalarCount(text: string): number {
  return Array.from(text).length;
}

export function clipScalars(text: string, limit: number): string {
  const chars = Array.from(text);
  return chars.length <= limit ? text : chars.slice(0, limit).join('');
}

export function utf16ToScalarIndex(text: string, utf16Index: number): number {
  let scalars = 0;
  for (let i = 0; i < utf16Index && i < text.length; scalars += 1) {
    i += text.codePointAt(i)! > 0xffff ? 2 : 1;
  }
  return scalars;
}

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function buildSurfaceRegExp(needle: string, global = false): RegExp {
  const before = NON_CJK_WORD_START_RE.test(needle) ? `(?<!${NON_CJK_WORD})` : '';
  const after = NON_CJK_WORD_END_RE.test(needle) ? `(?!${NON_CJK_WORD})` : '';
  return new RegExp(`${before}${escapeRegExp(needle)}${after}`, global ? 'giu' : 'iu');
}

export function surfaceMatchInText(haystack: string, needle: string): string | null {
  if (!haystack || !needle) return null;
  const hit = buildSurfaceRegExp(needle, false).exec(haystack);
  return hit ? hit[0] : null;
}

export function findScalarSpans(text: string, needle: string): ScalarTextSpan[] {
  if (!text || !needle) return [];
  const spans: ScalarTextSpan[] = [];
  for (const hit of text.matchAll(buildSurfaceRegExp(needle, true))) {
    const start = utf16ToScalarIndex(text, hit.index!);
    const matched = hit[0]!;
    spans.push({ start, end: start + scalarCount(matched), text: matched });
  }
  return spans;
}

export function splitNonEmptyLines(text: string): NonEmptyLineSpan[] {
  const out: NonEmptyLineSpan[] = [];
  const parts = text.split(/\r?\n/u);
  let cursor = 0;
  let lineIndex = 0;
  let rawCursor = 0;
  for (const part of parts) {
    const partScalars = scalarCount(part);
    if (part.trim().length > 0) {
      out.push({ lineIndex, start: cursor, end: cursor + partScalars, text: part });
      lineIndex += 1;
    }
    rawCursor += part.length;
    cursor += partScalars;
    if (text.startsWith('\r\n', rawCursor)) {
      rawCursor += 2;
      cursor += 2;
    } else if (text[rawCursor] === '\n') {
      rawCursor += 1;
      cursor += 1;
    }
  }
  return out;
}

const SPEAKER_WRAPPERS: readonly [string, string][] = [
  ['【', '】'],
  ['[', ']'],
  ['「', '」'],
  ['『', '』'],
  ['《', '》'],
];

/**
 * Extracts a speaker label and its exact Unicode-scalar span from a single line
 * (e.g. `【今汐】：...` or `- Yangyang: ...`). Rejects URLs, non-speaker label
 * prefixes, sentence punctuation, and empty dialogue bodies.
 */
export function extractSpeakerSpan(
  line: NonEmptyLineSpan,
  options: { stripListMarker?: boolean; isLatinSide?: boolean } = {},
): ScalarTextSpan | null {
  const raw = line.text;
  if (!raw || raw.includes('://')) return null;

  let prefixUtf16 = 0;
  if (options.stripListMarker) {
    const marker = LIST_MARKER_RE.exec(raw);
    if (marker) prefixUtf16 = marker[0].length;
  }
  const restRaw = raw.slice(prefixUtf16);
  const relColon = restRaw.search(/[:：]/u);
  if (relColon <= 0) return null;
  const colonIdx = prefixUtf16 + relColon;
  if (!raw.slice(colonIdx + 1).trim()) return null;

  let startUtf16 = prefixUtf16;
  while (startUtf16 < colonIdx && /\s/u.test(raw[startUtf16]!)) startUtf16 += 1;
  let endUtf16 = colonIdx;
  while (endUtf16 > startUtf16 && /\s/u.test(raw[endUtf16 - 1]!)) endUtf16 -= 1;

  for (const [open, close] of SPEAKER_WRAPPERS) {
    if (
      endUtf16 - startUtf16 > open.length + close.length
      && raw.slice(startUtf16, startUtf16 + open.length) === open
      && raw.slice(endUtf16 - close.length, endUtf16) === close
    ) {
      startUtf16 += open.length;
      endUtf16 -= close.length;
      while (startUtf16 < endUtf16 && /\s/u.test(raw[startUtf16]!)) startUtf16 += 1;
      while (endUtf16 > startUtf16 && /\s/u.test(raw[endUtf16 - 1]!)) endUtf16 -= 1;
      break;
    }
  }

  const label = raw.slice(startUtf16, endUtf16).trim();
  if (!label || PURE_NUMBER_OR_PUNCT_RE.test(label) || SPEAKER_BAD_PUNCT_RE.test(label)) return null;
  if (NON_SPEAKER_LABELS.has(label.toLowerCase())) return null;

  if (options.isLatinSide !== undefined) {
    const len = scalarCount(label);
    if (options.isLatinSide) {
      if (len < 2 || len > 40 || !HAS_LATIN_UPPER_RE.test(label)) return null;
      const words = label.split(/\s+/u).filter(Boolean);
      if (words.length > 4) return null;
      if (words.length === 1 && ENGLISH_FUNCTION_WORDS.has(words[0]!.toLowerCase())) return null;
    } else if (len < 1 || len > 16) {
      return null;
    }
  }

  const start = line.start + utf16ToScalarIndex(raw, startUtf16);
  const end = line.start + utf16ToScalarIndex(raw, endUtf16);
  return { start, end, text: label };
}

/** Extracts a Markdown heading's text and exact scalar span from a line. */
export function extractHeadingSpan(line: NonEmptyLineSpan): ScalarTextSpan | null {
  const m = HEADING_RE.exec(line.text);
  if (!m) return null;
  const headingText = m[2]!.trim();
  if (!headingText) return null;
  const utf16Start = line.text.indexOf(headingText, m[1]!.length);
  if (utf16Start < 0) return null;
  const start = line.start + utf16ToScalarIndex(line.text, utf16Start);
  return { start, end: start + scalarCount(headingText), text: headingText };
}

/**
 * Extracts raw quoted / book-title inner spans (`《》`, `「」`, `『』`, `“”`, `""`)
 * with exact Unicode-scalar coordinates. Callers apply their own domain filters.
 */
export function extractQuotedSpans(text: string): ScalarTextSpan[] {
  const out: ScalarTextSpan[] = [];
  for (const match of text.matchAll(QUOTED_SPAN_RE)) {
    const inner = (match[1] ?? match[2] ?? match[3] ?? match[4] ?? match[5] ?? '').trim();
    if (!inner) continue;
    const innerOffset = match[0]!.indexOf(inner);
    if (innerOffset < 0) continue;
    const start = utf16ToScalarIndex(text, match.index! + innerOffset);
    out.push({ start, end: start + scalarCount(inner), text: inner });
  }
  return out;
}
