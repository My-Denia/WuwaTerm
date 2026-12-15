// Pure in-memory Concordance (sub-segment phrase search) over confirmed TM entries,
// plus a lightweight extractor for optional official bilingual contexts returned by
// `/api/knowledge/query`. Zero React/DOM/storage/network imports; ES2017 safe.
import type { TmDirection, TmEntry } from './translation-memory.ts';

export const DEFAULT_CONCORDANCE_LIMIT = 50;
export const MAX_CONCORDANCE_LIMIT = 100;
export const MAX_CONCORDANCE_QUERY_SCALARS = 200;
export const MAX_CONCORDANCE_SPANS_PER_SIDE = 16;

export type ConcordanceScope = 'both' | 'source' | 'target';
export type ConcordanceDirectionFilter = TmDirection | 'all';

/** UTF-16 code unit range `[start, end)` into the original entry string (safe for `String.prototype.slice`). */
export type ConcordanceSpan = {
  start: number;
  end: number;
};

export type ConcordanceSegment = {
  text: string;
  highlight: boolean;
};

export type ConcordanceIndexRecord = {
  entry: TmEntry;
  order: number;
  sourceFolded: string;
  targetFolded: string;
  updatedMs: number;
};

/** Pre-folded snapshot over a TM entry list; rebuild when `entries` changes. */
export type ConcordanceIndex = {
  size: number;
  records: readonly ConcordanceIndexRecord[];
};

export type ConcordanceMatch = {
  entry: TmEntry;
  matchedIn: 'source' | 'target' | 'both';
  sourceSpans: ConcordanceSpan[];
  targetSpans: ConcordanceSpan[];
  score: number;
  order: number;
};

export type ConcordanceSearchOptions = {
  scope?: ConcordanceScope;
  direction?: ConcordanceDirectionFilter;
  preferredDirection?: TmDirection;
  limit?: number;
};

export type ConcordanceSearchResult = {
  query: string;
  matches: ConcordanceMatch[];
  totalMatches: number;
  truncated: boolean;
  queryTooLong: boolean;
};

export type KnowledgeContextLike = {
  context_kind: string;
  source_file: string;
  text_key: string;
  zh_text: string;
  en_text: string;
  truncated: boolean;
};

export type KnowledgeHitLike = {
  entity_id: string;
  zh: string;
  en: string;
  contexts?: readonly KnowledgeContextLike[];
};

export type OfficialConcordanceExample = {
  key: string;
  entityId: string;
  entityZh: string;
  entityEn: string;
  contextKind: string;
  sourceFile: string;
  textKey: string;
  zhText: string;
  enText: string;
  truncated: boolean;
};

const scalarLength = (text: string): number => Array.from(text).length;

function hasIllegalQueryChars(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i);
    if (code === 0) return true;
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = i + 1 < text.length ? text.charCodeAt(i + 1) : 0;
      if (next < 0xdc00 || next > 0xdfff) return true;
      i += 1;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      return true;
    }
  }
  return false;
}

function isWhitespaceCode(code: number): boolean {
  return (
    code === 0x20
    || code === 0x09
    || code === 0x0a
    || code === 0x0d
    || code === 0x0b
    || code === 0x0c
    || code === 0x00a0
    || code === 0x3000
    || (code >= 0x2000 && code <= 0x200a)
    || code === 0x2028
    || code === 0x2029
    || code === 0x202f
    || code === 0x205f
    || code === 0xfeff
  );
}

function isAsciiWordChar(code: number): boolean {
  return (
    (code >= 0x30 && code <= 0x39)
    || (code >= 0x41 && code <= 0x5a)
    || (code >= 0x61 && code <= 0x7a)
    || code === 0x5f
  );
}

/** Trims, collapses any Unicode whitespace run into one ASCII space, and lowercases. */
export function normalizeConcordanceText(text: string): string {
  return text.trim().replace(/\s+/gu, ' ').toLowerCase();
}

/** Builds a reusable folded snapshot for sub-20ms concordance search over up to 10,000 TM entries. */
export function buildConcordanceIndex(entries: readonly TmEntry[]): ConcordanceIndex {
  const records: ConcordanceIndexRecord[] = new Array(entries.length);
  for (let i = 0; i < entries.length; i += 1) {
    const entry = entries[i]!;
    const ms = Date.parse(entry.updated_at);
    records[i] = {
      entry,
      order: i,
      sourceFolded: normalizeConcordanceText(entry.source_text),
      targetFolded: normalizeConcordanceText(entry.target_text),
      updatedMs: Number.isFinite(ms) ? ms : 0,
    };
  }
  return { size: entries.length, records };
}

/**
 * Finds all non-overlapping UTF-16 highlight spans in `text` matching `query`
 * (case-insensitive, whitespace-normalized). Accurate across multi-spaces,
 * newlines, CJK, astral characters, and Unicode case-folding expansions.
 */
export function findConcordanceSpans(
  text: string,
  query: string,
  maxSpans = MAX_CONCORDANCE_SPANS_PER_SIDE,
): ConcordanceSpan[] {
  const normQuery = normalizeConcordanceText(query);
  if (!text || !normQuery || maxSpans <= 0) return [];

  // Fast path: single token (no spaces) and length-preserving lowercase.
  if (normQuery.indexOf(' ') < 0) {
    const lower = text.toLowerCase();
    if (lower.length === text.length) {
      const spans: ConcordanceSpan[] = [];
      let pos = 0;
      const qLen = normQuery.length;
      while (spans.length < maxSpans) {
        const idx = lower.indexOf(normQuery, pos);
        if (idx < 0) break;
        spans.push({ start: idx, end: idx + qLen });
        pos = idx + qLen;
      }
      return spans;
    }
  }

  // General path: fold each non-whitespace token as a whole string (matching
  // `normalizeConcordanceText` on context-sensitive lowercase such as Greek final
  // sigma `Σ -> ς` as well as length-changing casefolds such as `İ -> i\u0307`),
  // mapping every UTF-16 unit back to its exact `[origStart, origEnd)` range.
  const foldedChars: string[] = [];
  const origStarts: number[] = [];
  const origEnds: number[] = [];

  let i = 0;
  const len = text.length;
  let seenNonWs = false;
  let pendingWsStart = -1;
  let pendingWsEnd = -1;

  while (i < len) {
    if (isWhitespaceCode(text.charCodeAt(i))) {
      if (seenNonWs) {
        if (pendingWsStart < 0) pendingWsStart = i;
        pendingWsEnd = i + 1;
      }
      i += 1;
      continue;
    }

    if (pendingWsStart >= 0) {
      foldedChars.push(' ');
      origStarts.push(pendingWsStart);
      origEnds.push(pendingWsEnd);
      pendingWsStart = -1;
      pendingWsEnd = -1;
    }
    seenNonWs = true;

    const runStart = i;
    while (i < len && !isWhitespaceCode(text.charCodeAt(i))) {
      const cp = text.codePointAt(i)!;
      i += cp > 0xffff ? 2 : 1;
    }
    const runEnd = i;
    const runRaw = text.slice(runStart, runEnd);
    const runLower = runRaw.toLowerCase();

    if (runLower.length === runRaw.length) {
      let u = 0;
      while (u < runRaw.length) {
        const cp = runRaw.codePointAt(u)!;
        const step = cp > 0xffff ? 2 : 1;
        const origFrom = runStart + u;
        const origTo = origFrom + step;
        for (let k = 0; k < step; k += 1) {
          foldedChars.push(runLower[u + k]!);
          origStarts.push(origFrom);
          origEnds.push(origTo);
        }
        u += step;
      }
    } else {
      let u = 0;
      let lowPos = 0;
      while (u < runRaw.length) {
        const cp = runRaw.codePointAt(u)!;
        const step = cp > 0xffff ? 2 : 1;
        const origFrom = runStart + u;
        const origTo = origFrom + step;
        const cpLowerLen = runRaw.slice(u, u + step).toLowerCase().length;
        const sliceEnd = Math.min(runLower.length, lowPos + cpLowerLen);
        for (let k = lowPos; k < sliceEnd; k += 1) {
          foldedChars.push(runLower[k]!);
          origStarts.push(origFrom);
          origEnds.push(origTo);
        }
        lowPos = sliceEnd;
        u += step;
      }
      while (lowPos < runLower.length) {
        foldedChars.push(runLower[lowPos]!);
        origStarts.push(runStart);
        origEnds.push(runEnd);
        lowPos += 1;
      }
    }
  }

  const folded = foldedChars.join('');
  const spans: ConcordanceSpan[] = [];
  let pos = 0;
  const qLen = normQuery.length;
  while (spans.length < maxSpans) {
    const idx = folded.indexOf(normQuery, pos);
    if (idx < 0) break;
    const start = origStarts[idx]!;
    const end = origEnds[idx + qLen - 1]!;
    if (end > start) {
      spans.push({ start, end });
    }
    pos = idx + qLen;
  }
  return spans;
}

/** Splits `text` into alternating plain and highlighted slices for safe React rendering. */
export function splitTextBySpans(
  text: string,
  spans: readonly ConcordanceSpan[],
): ConcordanceSegment[] {
  if (!text) return [];
  if (!spans.length) return [{ text, highlight: false }];
  const out: ConcordanceSegment[] = [];
  let cursor = 0;
  for (let i = 0; i < spans.length; i += 1) {
    const start = Math.max(cursor, Math.min(text.length, spans[i]!.start));
    const end = Math.max(start, Math.min(text.length, spans[i]!.end));
    if (end <= start) continue;
    if (start > cursor) {
      out.push({ text: text.slice(cursor, start), highlight: false });
    }
    out.push({ text: text.slice(start, end), highlight: true });
    cursor = end;
  }
  if (cursor < text.length) {
    out.push({ text: text.slice(cursor), highlight: false });
  }
  return out;
}

function scoreSideMatch(folded: string, normQuery: string, idx: number): number {
  const qLen = normQuery.length;
  if (folded.length === qLen && idx === 0) return 120;
  let score = 20;
  if (idx === 0) {
    score += 25;
  } else {
    const prev = folded.charCodeAt(idx - 1);
    const first = normQuery.charCodeAt(0);
    if (!isAsciiWordChar(first) || !isAsciiWordChar(prev)) {
      score += 10;
    }
  }
  const afterIdx = idx + qLen;
  if (afterIdx === folded.length) {
    score += 10;
  } else {
    const next = folded.charCodeAt(afterIdx);
    const last = normQuery.charCodeAt(qLen - 1);
    if (!isAsciiWordChar(last) || !isAsciiWordChar(next)) {
      score += 8;
    }
  }
  score += Math.round((20 * qLen) / Math.max(qLen, folded.length));
  return score;
}

/**
 * Performs case-insensitive, whitespace-normalized substring concordance search
 * over a prebuilt `ConcordanceIndex`. Ranks by relevance, use count, recency,
 * and list order, and computes highlight spans only for the bounded Top-N winners.
 */
export function searchConcordance(
  index: ConcordanceIndex,
  query: string,
  options: ConcordanceSearchOptions = {},
): ConcordanceSearchResult {
  const trimmed = query.trim();
  if (!trimmed || hasIllegalQueryChars(trimmed)) {
    return { query: '', matches: [], totalMatches: 0, truncated: false, queryTooLong: false };
  }
  if (scalarLength(trimmed) > MAX_CONCORDANCE_QUERY_SCALARS) {
    return { query: '', matches: [], totalMatches: 0, truncated: false, queryTooLong: true };
  }
  const normQuery = normalizeConcordanceText(trimmed);
  if (!normQuery || !index.size) {
    return { query: normQuery, matches: [], totalMatches: 0, truncated: false, queryTooLong: false };
  }

  const scope: ConcordanceScope = options.scope ?? 'both';
  const direction: ConcordanceDirectionFilter = options.direction ?? 'all';
  const preferredDirection = options.preferredDirection;
  const rawLimit = options.limit ?? DEFAULT_CONCORDANCE_LIMIT;
  const limit = Math.max(1, Math.min(MAX_CONCORDANCE_LIMIT, Math.trunc(rawLimit)));

  const checkSource = scope === 'both' || scope === 'source';
  const checkTarget = scope === 'both' || scope === 'target';

  type RawHit = {
    record: ConcordanceIndexRecord;
    matchedIn: 'source' | 'target' | 'both';
    score: number;
  };

  const candidates: RawHit[] = [];
  const records = index.records;
  for (let i = 0; i < records.length; i += 1) {
    const record = records[i]!;
    if (direction !== 'all' && record.entry.direction !== direction) continue;

    const srcIdx = checkSource ? record.sourceFolded.indexOf(normQuery) : -1;
    const tgtIdx = checkTarget ? record.targetFolded.indexOf(normQuery) : -1;
    if (srcIdx < 0 && tgtIdx < 0) continue;

    let score = 0;
    let matchedIn: 'source' | 'target' | 'both';
    if (srcIdx >= 0 && tgtIdx >= 0) {
      matchedIn = 'both';
      score = Math.max(
        scoreSideMatch(record.sourceFolded, normQuery, srcIdx),
        scoreSideMatch(record.targetFolded, normQuery, tgtIdx),
      ) + 15;
    } else if (srcIdx >= 0) {
      matchedIn = 'source';
      score = scoreSideMatch(record.sourceFolded, normQuery, srcIdx);
    } else {
      matchedIn = 'target';
      score = scoreSideMatch(record.targetFolded, normQuery, tgtIdx);
    }

    if (direction === 'all' && preferredDirection && record.entry.direction === preferredDirection) {
      score += 8;
    }

    candidates.push({ record, matchedIn, score });
  }

  if (candidates.length === 0) {
    return { query: normQuery, matches: [], totalMatches: 0, truncated: false, queryTooLong: false };
  }

  candidates.sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    const useDiff = b.record.entry.use_count - a.record.entry.use_count;
    if (useDiff !== 0) return useDiff;
    if (b.record.updatedMs !== a.record.updatedMs) return b.record.updatedMs - a.record.updatedMs;
    return a.record.order - b.record.order;
  });

  const top = candidates.slice(0, limit);
  const matches: ConcordanceMatch[] = top.map(item => ({
    entry: item.record.entry,
    matchedIn: item.matchedIn,
    sourceSpans: item.matchedIn !== 'target'
      ? findConcordanceSpans(item.record.entry.source_text, normQuery)
      : [],
    targetSpans: item.matchedIn !== 'source'
      ? findConcordanceSpans(item.record.entry.target_text, normQuery)
      : [],
    score: item.score,
    order: item.record.order,
  }));

  return {
    query: normQuery,
    matches,
    totalMatches: candidates.length,
    truncated: candidates.length > top.length,
    queryTooLong: false,
  };
}

/**
 * Extracts deduplicated official parallel bilingual excerpts (`kb_contexts`)
 * from `/api/knowledge/query` hits for optional display inside Concordance.
 */
export function extractOfficialExamplesFromKnowledge(
  hits: readonly KnowledgeHitLike[],
  limit = 12,
): OfficialConcordanceExample[] {
  const cap = Math.max(1, Math.trunc(limit));
  const out: OfficialConcordanceExample[] = [];
  const seen = new Set<string>();
  for (let i = 0; i < hits.length; i += 1) {
    const hit = hits[i]!;
    const contexts = hit.contexts;
    if (!contexts || contexts.length === 0) continue;
    for (let c = 0; c < contexts.length; c += 1) {
      const ctx = contexts[c]!;
      if (!ctx.zh_text.trim() && !ctx.en_text.trim()) continue;
      const dedupeKey = `${ctx.text_key}\u0000${ctx.zh_text}\u0000${ctx.en_text}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      out.push({
        key: `${hit.entity_id}:${ctx.text_key || c}:${out.length}`,
        entityId: hit.entity_id,
        entityZh: hit.zh,
        entityEn: hit.en,
        contextKind: ctx.context_kind,
        sourceFile: ctx.source_file,
        textKey: ctx.text_key,
        zhText: ctx.zh_text,
        enText: ctx.en_text,
        truncated: ctx.truncated,
      });
      if (out.length >= cap) return out;
    }
  }
  return out;
}
