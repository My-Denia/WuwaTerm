import type { KnowledgeQueryResult } from '../knowledge-lookup';
import { normMatch, resolveFallbackInspectOutcome } from '../../../lib/content-intent';
import type { InspectDisplay } from '../../../lib/inspect-contract';
import { validKnowledgeInspectResponse } from '../../../lib/knowledge-inspect.js';
import { validKnowledgeQueryResponse } from '../../../lib/knowledge-query.js';
import { workbenchFetch } from '../../../lib/ui-runtime';

type InspectResult =
  | { ok: true; data: InspectDisplay; usedFallback: boolean; dictionaryUnavailable: boolean }
  | { ok: false; reason: string | null };

export async function fetchContextInspect({
  surface, inspectDirection, initialContextExcerpt, knowledgeInspectOn, knowledgeQueryOn, signal,
}: {
  surface: string;
  inspectDirection: 'en' | 'zh';
  initialContextExcerpt: string | null;
  knowledgeInspectOn: boolean;
  knowledgeQueryOn: boolean;
  signal: AbortSignal;
}): Promise<InspectResult> {
  if (knowledgeInspectOn) {
    const response = await workbenchFetch('/api/knowledge/inspect', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      cache: 'no-store',
      signal,
      body: JSON.stringify({
        surface,
        direction: inspectDirection,
        ...(initialContextExcerpt ? { context_excerpt: initialContextExcerpt } : {}),
        include_examples: true,
        limit: 3,
      }),
    });
    const parsed: unknown = await response.json().catch(() => null);
    signal.throwIfAborted();
    if (response.ok && validKnowledgeInspectResponse(parsed, { limit: 3 })) {
      return { ok: true, data: parsed, usedFallback: false, dictionaryUnavailable: false };
    }
    const reason = parsed && typeof parsed === 'object' && 'reason' in parsed ? String(parsed.reason ?? '') : '';
    if (response.status !== 404 && reason !== 'knowledge_inspect_unavailable' && reason !== 'upstream_not_found') {
      return { ok: false, reason };
    }
  }
  return fetchFallbackInspect(surface, inspectDirection, knowledgeQueryOn, signal);
}

// For Core versions without knowledge-inspect-v1. No synthetic wire metadata.
type Term = { zh: string; en: string; category: string };

async function fetchFallbackInspect(
  surface: string,
  inspectDirection: 'en' | 'zh',
  knowledgeQueryOn: boolean,
  signal: AbortSignal,
): Promise<InspectResult> {
  const termsPromise = workbenchFetch(`/api/terms?q=${encodeURIComponent(surface)}`, {
    cache: 'no-store',
    signal,
  }).then(async (res): Promise<
    | { ok: true; data: { matches: Term[] } }
    | { ok: false; reason: string | null }
  > => {
    let parsed: unknown = null;
    try { parsed = await res.json(); } catch { parsed = null; }
    if (res.ok && parsed && typeof parsed === 'object' && Array.isArray((parsed as { matches?: unknown }).matches)) {
      return { ok: true, data: parsed as { matches: Term[] } };
    }
    const reason = parsed && typeof parsed === 'object' && typeof (parsed as { reason?: unknown }).reason === 'string'
      ? String((parsed as { reason: string }).reason)
      : null;
    return { ok: false, reason };
  }).catch(() => ({ ok: false as const, reason: null }));

  const kbPromise = knowledgeQueryOn
    ? workbenchFetch('/api/knowledge/query', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        cache: 'no-store',
        signal,
        body: JSON.stringify({ query: surface, top_k: 3 }),
      }).then(async (res): Promise<{ ok: true; data: KnowledgeQueryResult } | { ok: false }> => {
        if (!res.ok) return { ok: false };
        let parsed: unknown = null;
        try { parsed = await res.json(); } catch { parsed = null; }
        return validKnowledgeQueryResponse(parsed, { query: surface, top_k: 3 })
          ? { ok: true, data: parsed as KnowledgeQueryResult }
          : { ok: false };
      }).catch(() => ({ ok: false as const }))
    : Promise.resolve({ ok: false as const });

  const [termsOutcome, kbOutcome] = await Promise.all([termsPromise, kbPromise]);
  signal.throwIfAborted();

  const norm = normMatch(surface);
  const matches = termsOutcome.ok ? termsOutcome.data.matches : [];
  const exact = matches.find(item => normMatch(inspectDirection === 'en' ? item.zh : item.en) === norm)
    ?? matches.find(item => normMatch(item.zh) === norm || normMatch(item.en) === norm);
  const hits = kbOutcome.ok ? kbOutcome.data.hits.slice(0, 3) : [];
  const decision = resolveFallbackInspectOutcome({
    termsOk: termsOutcome.ok,
    hasOfficial: Boolean(exact),
    kbOk: kbOutcome.ok,
    hasKbEvidence: hits.length > 0,
  });
  if (decision.error) return { ok: false, reason: termsOutcome.ok ? null : termsOutcome.reason };

  const examples = hits.flatMap(hit => (hit.contexts ?? []).slice(0, 2).map(ctx => ({
    text_key: ctx.text_key, zh: ctx.zh_text, en: ctx.en_text,
  })));
  return {
    ok: true,
    usedFallback: true,
    dictionaryUnavailable: decision.dictionaryUnavailable,
    data: {
      provenance: decision.provenance,
      knowledge_status: kbOutcome.ok ? 'available' : 'unavailable',
      official: exact ? { zh: exact.zh, en: exact.en, category: exact.category } : null,
      dossiers: hits.map(hit => ({
        card_id: hit.entity_id, entity_type: hit.entity_type, zh: hit.zh, en: hit.en, summary: hit.context_gloss,
      })),
      senses: [],
      phrases: [],
      relations: hits.flatMap(hit => (hit.relations ?? []).slice(0, 4).map(rel => ({
        relation_type: rel.relation_type,
        related_entity_id: rel.related_entity_id,
        source_file: rel.source_file,
        related_zh: rel.related_zh,
        related_en: rel.related_en,
      }))),
      examples,
      examples_available: examples.length > 0,
    },
  };
}
