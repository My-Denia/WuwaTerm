// What the workbench sends `POST /v1/documents/translations`. Core cuts units, derives context and names, and ranks
// references; this module only says which source ranges are translated, by whom, and what the user chose. Every offset
// is a Unicode scalar index. Zero React imports.
import { sanitizeEntityProfiles } from './entity-profiles.ts';
import type { DoneRow, Ref } from './ownership.ts';
import { selectUserGlossaryReferences, type TermbaseEntry } from './termbase.ts';
import { segmentParagraphs } from './tm-segment.ts';
import type { TmServiceBasis } from './tm-live-provenance.ts';
import { selectTmFewShotReferences, type TmSimilarIndex } from './translation-memory.ts';
import type { Draft, PromptReferenceItem } from './workbench-model.ts';

export type Range = { start: number; end: number };

const DOCUMENT_REQUEST_LIMIT_BYTES = 4 * 1024 * 1024;
const ENCODER = new TextEncoder();
const utf8Bytes = (text: string) => ENCODER.encode(text).byteLength;
const chars = (text: string) => Array.from(text);
const cut = (list: readonly string[], range: Range) => list.slice(range.start, range.end).join('');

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
  /** Nothing is held back from this run, so no scope is sent and Core divides the whole text as it would from the start. */
  whole?: boolean;
  /** The translated parts, as `plan` of lib/ownership.ts lists them. */
  done: readonly DoneRow[];
  /** Whether the page itself says a person stands behind a part: it is in the memory, reviewed or protected. */
  confirmed: (part: DoneRow, source: string) => boolean;
  documentMemory: boolean;
  promptReferences: boolean;
  drafts: boolean;
  choices: readonly Choice[];
  profiles: Parameters<typeof sanitizeEntityProfiles>[0];
  /** Null while sharing personal references is off. */
  references: { termbase: readonly TermbaseEntry[]; memory: TmSimilarIndex | null; basis: TmServiceBasis | null } | null;
};

/** Every editor paragraph that overlaps the pending ranges of this request. */
function pendingParagraphs(source: string, scope: readonly Range[] | null, done: readonly DoneRow[]) {
  return segmentParagraphs(source).filter(p => (scope
    ? scope.some(r => r.start < p.coreEnd && p.coreStart < r.end)
    : !done.some(d => d.start <= p.coreStart && p.coreEnd <= d.end)));
}

/**
 * Selects personal glossary and similar TM references across the entire pending range while keeping the full JSON request
 * within `budgetBytes` (the 4 MiB document route ceiling). Glossary hits are packed first across all pending paragraphs;
 * memory examples follow in source order while space remains.
 */
function personalReferences(input: DocumentInput, budgetBytes: number) {
  const { references, direction, draft, scope, done } = input;
  if (!references || budgetBytes <= 0) return {};
  const paragraphs = pendingParagraphs(draft.source, scope, done);
  if (!paragraphs.length) return {};

  let remainingBytes = budgetBytes;
  const glossary: object[] = [];
  if (references.termbase.length) {
    let candidates = references.termbase.filter(entry => entry.direction === direction);
    const hitIds = new Set<string>();
    for (const paragraph of paragraphs) {
      if (!candidates.length) break;
      const found = selectUserGlossaryReferences(candidates, paragraph.text, direction);
      if (!found.length) continue;
      for (const hit of found) hitIds.add(hit.id);
      candidates = candidates.filter(entry => !hitIds.has(entry.id));
    }
    const ordered = references.termbase.filter(entry => hitIds.has(entry.id)).map(entry => ({
      id: entry.id, source: entry.source, target: entry.target, direction: entry.direction, kind: entry.kind, note: entry.note,
    }));
    const header = utf8Bytes(',"glossary":[]');
    if (ordered.length && remainingBytes > header) {
      let used = header;
      for (const item of ordered) {
        const cost = utf8Bytes(JSON.stringify(item)) + (glossary.length ? 1 : 0);
        if (used + cost > remainingBytes) break;
        used += cost;
        glossary.push(item);
      }
      if (glossary.length) remainingBytes -= used;
    }
  }

  const examples: object[] = [];
  if (references.memory) {
    const header = utf8Bytes(',"examples":[]');
    if (remainingBytes > header) {
      let used = header;
      outer: for (const paragraph of paragraphs) {
        const found = selectTmFewShotReferences(references.memory, paragraph.text, direction, {
          currentTermsDbRevision: references.basis?.currentTermsDbRevision,
          currentGameVersion: references.basis?.currentGameVersion,
        });
        for (const item of found) {
          const entry = { start: paragraph.coreStart, end: paragraph.coreEnd, ...item };
          const cost = utf8Bytes(JSON.stringify(entry)) + (examples.length ? 1 : 0);
          if (used + cost > remainingBytes) break outer;
          used += cost;
          examples.push(entry);
        }
      }
    }
  }

  return { ...(glossary.length ? { glossary } : {}), ...(examples.length ? { examples } : {}) };
}

/** Core refuses a whole request for one choice outside these, so such a choice is left out. */
const sendableChoice = (c: Choice) => c.end - c.start >= 1 && c.end - c.start <= 32
  && (c.choice === 'not_a_term' || (!!c.rendering && chars(c.rendering).length <= 48));

export function documentRequest(input: DocumentInput) {
  const { draft, scope, documentMemory } = input;
  const source = chars(draft.source);
  const history = [...input.done].sort((a, b) => a.start - b.start);
  let pendingFrom = scope?.[0]?.start ?? 0;
  while (pendingFrom < source.length && !source[pendingFrom]!.trim()) pendingFrom += 1;
  // Without document memory only the previous context needs translations. Core makes it from the parts that lead up to the
  // first pending one with nothing but whitespace between, so all of those carry theirs.
  const context = new Set<DoneRow>();
  if (!documentMemory) {
    let from = pendingFrom;
    for (let index = history.length - 1; index >= 0; index -= 1) {
      const part = history[index]!;
      if (part.end > pendingFrom) continue;
      if (cut(source, { start: part.end, end: from }).trim()) break;
      context.add(part);
      from = part.start;
    }
  }
  const done = history.map(part => {
    const confirmed = input.confirmed(part, cut(source, part));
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
    ...(scope && !input.whole ? { scope: scope.map(({ start, end }) => ({ start, end })) } : {}),
    ...(done.length ? { done } : {}),
    ...(choices.length ? { choices } : {}),
    ...(profiles.length ? { profiles } : {}),
    document_memory: documentMemory,
    ...(input.promptReferences ? { include_prompt_references: true } : {}),
    ...(input.drafts ? { include_drafts: true } : {}),
  };
  const budget = input.references ? DOCUMENT_REQUEST_LIMIT_BYTES - utf8Bytes(JSON.stringify(base)) : 0;
  return { ...base, ...personalReferences(input, budget) };
}
