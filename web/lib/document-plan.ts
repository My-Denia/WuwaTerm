// What the workbench sends `POST /v1/documents/translations`. Core cuts units, derives context and names, and ranks
// references; this module only says which source ranges are translated, by whom, and what the user chose. Every offset
// is a Unicode scalar index. Zero React imports.
import { sanitizeEntityProfiles } from './entity-profiles.ts';
import { bisectRight, offsets, type DoneRow, type Ref } from './ownership.ts';
import { selectUserGlossaryReferences, type TermbaseEntry } from './termbase.ts';
import { segmentParagraphs } from './tm-segment.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import { selectTmFewShotReferences, type TmSimilarIndex } from './translation-memory.ts';
import type { Draft, PromptReferenceItem } from './workbench-model.ts';

export type Range = { start: number; end: number };

const DOCUMENT_REQUEST_LIMIT_BYTES = 4 * 1024 * 1024;
const MAX_EXAMPLE_WORK = 2_000_000;
const MIN_EXAMPLE_PARAGRAPHS = 200;
const ENCODER = new TextEncoder();
const utf8Bytes = (text: string) => ENCODER.encode(text).byteLength;
const chars = (text: string) => Array.from(text);

/** Core's reading of prompt references as `done[].refs`, in the order returned. */
export function refsFrom(items: readonly PromptReferenceItem[] | null | undefined, direction: 'en' | 'zh'): Ref[] {
  return (items ?? []).map(item => ({
    kind: item.kind,
    source: item.source || (direction === 'zh' ? item.en : item.zh) || '',
    target: (direction === 'zh' ? item.zh : item.en) || '',
  }));
}

export type Choice = { start: number; end: number; choice: 'official_pair' | 'not_a_term' | 'user_rendering'; rendering: string | null };

export type DocumentInput = {
  draft: Draft;
  /** Omitted: Core reads the direction from the whole source. */
  to?: 'en' | 'zh';
  direction: 'en' | 'zh';
  /** The source ranges to translate, in order; null for the whole text. */
  scope: readonly Range[] | null;
  /** The translated parts, as `plan` of lib/ownership.ts lists them. */
  done: readonly DoneRow[];
  /** Whether the page itself says a person stands behind a part: it is in the memory, reviewed or protected. */
  confirmed: (part: DoneRow, source: string) => boolean;
  documentMemory: boolean;
  promptReferences: boolean;
  drafts: boolean;
  maxUnits?: number;
  choices: readonly Choice[];
  profiles: Parameters<typeof sanitizeEntityProfiles>[0];
  /** Null while sharing personal references is off. */
  references: { termbase: readonly TermbaseEntry[]; memory: TmSimilarIndex | null; basis: TmServiceBasis | null } | null;
};

/**
 * Selects personal glossary and similar TM references while staying within `budget` (the 4 MiB route cap).
 * When TM examples stop early (at `MAX_EXAMPLE_PARAGRAPHS` or the byte cap), `limitEnd` names the scalar end of the last
 * covered paragraph so the request only translates the slice whose references are complete; the batch runner continues the rest.
 */
function personalReferences(input: DocumentInput, history: readonly DoneRow[], budget: number) {
  const { references, direction, draft, scope } = input;
  if (!references || budget <= 0 || (!references.memory && !references.termbase.length)) {
    return { refs: {}, limitEnd: null as number | null };
  }
  // Both lists are ordered disjoint scalar ranges. Advance once across the manuscript.
  const ranges = scope ?? history;
  let index = 0;
  const paragraphs = segmentParagraphs(draft.source).filter(p => {
    while (index < ranges.length && ranges[index]!.end <= p.coreStart) index++;
    const range = ranges[index];
    return scope ? !!range && range.start < p.coreEnd
      : !range || range.start > p.coreStart || range.end < p.coreEnd;
  });
  const hits = new Set<string>();
  let candidates = references.termbase.filter(e => e.direction === direction);
  for (const p of paragraphs) {
    if (!candidates.length) break;
    for (const hit of selectUserGlossaryReferences(candidates, p.text, direction)) hits.add(hit.id);
    candidates = candidates.filter(e => !hits.has(e.id));
  }
  let glossary = references.termbase.filter(e => hits.has(e.id)).map(
    ({ id, source, target, direction: dir, kind, note }) => ({ id, source, target, direction: dir, kind, note }),
  );
  while (glossary.length && utf8Bytes(JSON.stringify({ glossary })) > budget - 64) glossary = glossary.slice(0, glossary.length >> 1);
  const examples: object[] = [];
  let left = budget - (glossary.length ? utf8Bytes(JSON.stringify({ glossary })) : 0) - 64;
  let covered = paragraphs.length;
  let truncated = false;
  if (references.memory && paragraphs.length) {
    const maxParagraphs = Math.max(MIN_EXAMPLE_PARAGRAPHS, Math.floor(MAX_EXAMPLE_WORK / Math.max(1, references.memory.size)));
    covered = 0;
    for (let i = 0; i < paragraphs.length; i += 1) {
      if (i >= maxParagraphs) { truncated = true; break; }
      const p = paragraphs[i]!;
      const found = selectTmFewShotReferences(references.memory, p.text, direction, {
        currentTermsDbRevision: references.basis?.currentTermsDbRevision,
        currentGameVersion: references.basis?.currentGameVersion,
      }).map(item => ({ start: p.coreStart, end: p.coreEnd, ...item }));
      if (found.length) {
        const cost = utf8Bytes(JSON.stringify(found));
        if (cost > left) {
          if (i === 0) { covered = 1; truncated = paragraphs.length > 1; }
          else truncated = true;
          break;
        }
        left -= cost;
        examples.push(...found);
      }
      covered = i + 1;
    }
  }
  const limitEnd = truncated && covered > 0 ? paragraphs[covered - 1]!.coreEnd : null;
  return { refs: { ...(glossary.length ? { glossary } : {}), ...(examples.length ? { examples } : {}) }, limitEnd };
}

/** Core refuses a whole request for one choice outside these, so such a choice is left out. */
const sendableChoice = (c: Choice) => c.end - c.start >= 1 && c.end - c.start <= 32
  && (c.choice === 'not_a_term' || (!!c.rendering && chars(c.rendering).length <= 48));

export function documentRequest(input: DocumentInput) {
  const { draft, scope, documentMemory } = input;
  const source = offsets(draft.source);
  const cut = (start: number, end: number) => draft.source.slice(source.unit(start), source.unit(end));
  const history = [...input.done].sort((a, b) => a.start - b.start);
  // Without document memory only the previous context needs translations. Core makes it from the parts that lead up to
  // each pending range with nothing but whitespace between, so all of those carry theirs.
  const context = new Set<DoneRow>();
  if (!documentMemory && history.length) {
    const ends = history.map(part => part.end);
    for (const start of scope?.length ? scope.map(r => r.start) : [0]) {
      let from = start;
      while (from < source.length && !draft.source.charAt(source.unit(from)).trim()) from += 1;
      for (let index = bisectRight(ends, from) - 1; index >= 0; index -= 1) {
        const part = history[index]!;
        if (context.has(part) || cut(part.end, from).trim()) break;
        context.add(part);
        from = part.start;
      }
    }
  }
  const done = history.map(part => {
    const confirmed = input.confirmed(part, cut(part.start, part.end));
    const refs = (part.refs ?? [])
      .filter(ref => input.references || (ref.kind !== 'user_glossary' && ref.kind !== 'memory_reference'));
    // Beside a confirmed part, an earlier text equal to it would tell Core that nothing in it was confirmed.
    const baseline = confirmed && part.baseline?.trim() === part.target?.trim() ? undefined : part.baseline;
    return {
      start: part.start,
      end: part.end,
      ...(part.target !== undefined && (documentMemory || context.has(part)) ? { target: part.target } : {}),
      origin: confirmed ? 'human' as const : part.origin,
      ...(documentMemory && baseline ? { baseline } : {}),
      ...(documentMemory && refs.length ? { refs } : {}),
    };
  });
  const choices = documentMemory ? input.choices.filter(sendableChoice).map(c => (
    { start: c.start, end: c.end, choice: c.choice, ...(c.rendering === null ? {} : { rendering: c.rendering }) })) : [];
  const profiles = documentMemory ? sanitizeEntityProfiles(input.profiles) : [];
  const base = {
    source: draft.source,
    ...(input.to ? { to: input.to } : {}),
    ...(scope ? { scope: scope.map(({ start, end }) => ({ start, end })) } : {}),
    ...(done.length ? { done } : {}),
    ...(choices.length ? { choices } : {}),
    ...(profiles.length ? { profiles } : {}),
    document_memory: documentMemory,
    ...(input.promptReferences ? { include_prompt_references: true } : {}),
    ...(input.drafts ? { include_drafts: true } : {}),
    ...(input.maxUnits ? { max_units: input.maxUnits } : {}),
  };
  const budget = input.references ? DOCUMENT_REQUEST_LIMIT_BYTES - utf8Bytes(JSON.stringify(base)) : 0;
  const { refs, limitEnd } = personalReferences(input, history, budget);
  if (limitEnd === null || !input.maxUnits) return { ...base, ...refs };
  const clamped = (scope ?? [{ start: 0, end: source.length }])
    .flatMap(r => (r.start < limitEnd ? [{ start: r.start, end: Math.min(r.end, limitEnd) }] : []));
  return { ...base, ...(clamped.length ? { scope: clamped } : {}), ...refs };
}
