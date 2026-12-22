'use client';

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  buildReplacementPreviews,
  extractContextExcerpt,
  findSurfaceOccurrences,
  resolveFallbackInspectOutcome,
  resolveInspectDirection,
} from '../../../lib/content-intent';
import { categoryLabel, entityTypeLabel } from '../../../lib/dictionary-labels';
import {
  validKnowledgeInspectResponse,
} from '../../../lib/knowledge-inspect.js';
import { validKnowledgeQueryResponse } from '../../../lib/knowledge-query.js';
import { fill, msg } from '../../../lib/messages';
import { useRuntimeStore } from '../../../lib/runtime-provider';
import { findMatchingTermbaseEntry, type PromoteResult, type TermbaseDirection, type TermbaseEntry, type TermbaseKind } from '../../../lib/termbase';
import type { TmEntry } from '../../../lib/translation-memory';
import type { UiLanguage } from '../../../lib/ui-language';
import { workbenchFetch } from '../../../lib/ui-runtime';
import type { Span } from '../../../lib/workbench-model';
import type { EditorAnchorRect } from '../editor-surface';
import type { KnowledgeQueryResult } from '../knowledge-lookup';

export type ContextInspectTrigger = {
  key: number;
  surface: string;
  side: 'source' | 'target';
  span: Span | null;
  anchorRect: EditorAnchorRect | null;
};

type InspectDictionaryMeta = {
  revision: string;
  schema_version: string | null;
  source_commit: string | null;
  source_game_version: string | null;
};

type InspectOfficialMatch = {
  zh: string;
  en: string;
  ja: string | null;
  ko: string | null;
  category: string;
  dictionary: InspectDictionaryMeta;
};

type InspectDossierRelation = {
  relation_type: string;
  target: string;
  label_zh: string;
  label_en: string;
};

type InspectDossier = {
  card_id: string;
  entity_id: string;
  entity_type: string;
  field_role: string;
  zh: string;
  zh_hant: string;
  en: string;
  pronoun: string;
  summary: string;
  relations: InspectDossierRelation[];
};

type InspectSense = {
  surface: string;
  en_norm: string;
  field_role: string;
  key_family: string;
  occurrence_count: number;
  is_multi_translation: boolean;
  is_multi_role: boolean;
};

type InspectPhrase = {
  phrase_zh: string;
  phrase_en: string;
  support: number;
  dice: number;
  pmi: number;
};

type InspectRelation = {
  relation_type: string;
  direction: 'outgoing' | 'incoming';
  related_entity_id: string;
  related_zh: string;
  related_en: string;
  source_file: string;
};

type InspectDialogueInfo = {
  state_key: string;
  speaker_zh: string | null;
  speaker_en: string | null;
  previous_zh: string | null;
  previous_en: string | null;
  following_zh: string | null;
  following_en: string | null;
};

type InspectExample = {
  text_key: string;
  zh: string;
  en: string;
  match_kind: 'exact' | 'linked' | 'fts';
  dialogue: InspectDialogueInfo | null;
};

export type KnowledgeInspectResponseData = {
  request_id: string;
  surface: string;
  provenance: 'official_confirmed' | 'retrieval_candidate' | 'unrecorded_model' | null;
  provenance_reason: string;
  knowledge_status: 'available' | 'corpus_free' | 'unavailable';
  knowledge_revision: string | null;
  official: InspectOfficialMatch | null;
  dossiers: InspectDossier[];
  senses: InspectSense[];
  phrases: InspectPhrase[];
  relations: InspectRelation[];
  examples: InspectExample[];
  examples_available: boolean;
  truncated: boolean;
  truncated_reason: 'byte_limit' | null;
};

type FetchState =
  | { kind: 'loading' }
  | { kind: 'ready'; data: KnowledgeInspectResponseData; usedFallback: boolean; dictionaryUnavailable: boolean }
  | { kind: 'error'; message: string };

type FourStateBadge =
  | 'official_confirmed'
  | 'user_confirmed'
  | 'retrieval_candidate'
  | 'unrecorded_model'
  | 'unverified_kb_down'
  | 'dictionary_unavailable';

type Props = {
  lang: UiLanguage;
  trigger: ContextInspectTrigger;
  source: string;
  target: string;
  direction: 'en' | 'zh';
  autoDirection: boolean;
  quick: boolean;
  knowledgeInspectOn: boolean;
  knowledgeQueryOn: boolean;
  termbaseEntries: readonly TermbaseEntry[];
  tmEntries: readonly TmEntry[];
  onClose: () => void;
  onJumpTo: (side: 'source' | 'target', span: Span) => void;
  onPromoteToTermbase: (candidate: {
    source: string;
    target: string;
    direction?: TermbaseDirection;
    kind?: TermbaseKind;
  }) => PromoteResult;
  onApplyTargetSpans: (spans: readonly Span[], replacement: string) => { appliedCount: number; firstSpan: Span | null };
};

function normMatch(value: string): string {
  return value.trim().toLowerCase();
}

type FallbackInspectResult =
  | { ok: true; data: KnowledgeInspectResponseData; dictionaryUnavailable: boolean }
  | { ok: false; reason: string | null };

async function fetchFallbackInspect(
  surface: string,
  inspectDirection: 'en' | 'zh',
  knowledgeQueryOn: boolean,
  signal: AbortSignal,
): Promise<FallbackInspectResult> {
  const termsPromise = workbenchFetch(`/api/terms?q=${encodeURIComponent(surface)}`, {
    cache: 'no-store',
    signal,
  }).then(async (res): Promise<
    | { ok: true; data: { request_id?: string; matches: Array<{ zh: string; en: string; category: string; score: number }> } }
    | { ok: false; reason: string | null }
  > => {
    let parsed: unknown = null;
    try { parsed = await res.json(); } catch { parsed = null; }
    if (res.ok && parsed && typeof parsed === 'object' && Array.isArray((parsed as { matches?: unknown }).matches)) {
      return { ok: true, data: parsed as { request_id?: string; matches: Array<{ zh: string; en: string; category: string; score: number }> } };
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
  if (signal.aborted) throw new DOMException('Aborted', 'AbortError');

  let official: InspectOfficialMatch | null = null;
  let requestId = 'fallback';
  if (termsOutcome.ok) {
    const tr = termsOutcome.data;
    if (typeof tr.request_id === 'string' && tr.request_id) requestId = tr.request_id;
    const normSurface = normMatch(surface);
    const exact = tr.matches.find(item => (
      inspectDirection === 'en' ? normMatch(item.zh) === normSurface : normMatch(item.en) === normSurface
    )) ?? tr.matches.find(item => normMatch(item.zh) === normSurface || normMatch(item.en) === normSurface);
    if (exact) {
      official = {
        zh: exact.zh,
        en: exact.en,
        ja: null,
        ko: null,
        category: exact.category,
        dictionary: {
          revision: '0'.repeat(64),
          schema_version: null,
          source_commit: null,
          source_game_version: null,
        },
      };
    }
  }

  let knowledgeStatus: 'available' | 'corpus_free' | 'unavailable' = 'unavailable';
  let knowledgeRevision: string | null = null;
  const dossiers: InspectDossier[] = [];
  const relations: InspectRelation[] = [];
  const examples: InspectExample[] = [];
  let examplesAvailable = false;

  if (kbOutcome.ok) {
    const kb = kbOutcome.data;
    knowledgeStatus = 'available';
    knowledgeRevision = kb.knowledge_revision;
    if (kb.request_id) requestId = kb.request_id;
    for (const hit of kb.hits.slice(0, 3)) {
      dossiers.push({
        card_id: hit.entity_id,
        entity_id: hit.entity_id,
        entity_type: hit.entity_type,
        field_role: '',
        zh: hit.zh,
        zh_hant: '',
        en: hit.en,
        pronoun: '',
        summary: hit.context_gloss,
        relations: [],
      });
      for (const rel of (hit.relations ?? []).slice(0, 4)) {
        relations.push({
          relation_type: rel.relation_type,
          direction: rel.direction,
          related_entity_id: rel.related_entity_id,
          related_zh: rel.related_zh,
          related_en: rel.related_en,
          source_file: rel.source_file,
        });
      }
      for (const ctx of (hit.contexts ?? []).slice(0, 2)) {
        examplesAvailable = true;
        examples.push({
          text_key: ctx.text_key,
          zh: ctx.zh_text,
          en: ctx.en_text,
          match_kind: 'linked',
          dialogue: null,
        });
      }
    }
  }

  const hasKbEvidence = dossiers.length > 0 || relations.length > 0 || examples.length > 0;
  const decision = resolveFallbackInspectOutcome({
    termsOk: termsOutcome.ok,
    hasOfficial: official !== null,
    kbOk: kbOutcome.ok,
    hasKbEvidence,
  });
  if (decision.error) {
    return { ok: false, reason: termsOutcome.ok ? null : termsOutcome.reason };
  }

  return {
    ok: true,
    dictionaryUnavailable: decision.dictionaryUnavailable,
    data: {
      request_id: requestId,
      surface,
      provenance: decision.provenance,
      provenance_reason: '',
      knowledge_status: knowledgeStatus,
      knowledge_revision: knowledgeRevision,
      official,
      dossiers,
      senses: [],
      phrases: [],
      relations,
      examples,
      examples_available: examplesAvailable,
      truncated: false,
      truncated_reason: null,
    },
  };
}

export function ContextPopover({
  lang,
  trigger,
  source,
  target,
  direction,
  autoDirection,
  quick,
  knowledgeInspectOn,
  knowledgeQueryOn,
  termbaseEntries,
  tmEntries,
  onClose,
  onJumpTo,
  onPromoteToTermbase,
  onApplyTargetSpans,
}: Props) {
  const m = msg(lang);
  const c = m.contextInspect;
  const runtime = useRuntimeStore();
  const popoverRef = useRef<HTMLDivElement>(null);
  const closeBtnRef = useRef<HTMLButtonElement>(null);

  const surface = trigger.surface.trim();
  const inspectDirection = useMemo(
    () => resolveInspectDirection(trigger.side, direction, quick && autoDirection, surface),
    [trigger.side, direction, quick, autoDirection, surface],
  );
  const [initialContextExcerpt] = useState(() => extractContextExcerpt(
    trigger.side === 'source' ? source : target,
    trigger.span,
  ));

  const [state, setState] = useState<FetchState>({ kind: 'loading' });
  const [retrySeq, setRetrySeq] = useState(0);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [localNotice, setLocalNotice] = useState<string | null>(null);
  const [applyOpen, setApplyOpen] = useState(false);
  const [applySearch, setApplySearch] = useState(() => (trigger.side === 'target' ? surface : ''));
  const [applyReplacement, setApplyReplacement] = useState('');
  const [uncheckedSpans, setUncheckedSpans] = useState<Record<string, boolean>>({});
  const [applyResultText, setApplyResultText] = useState<string | null>(null);

  // Move keyboard focus into the popover on open; dismiss on Escape or outside click.
  useEffect(() => {
    closeBtnRef.current?.focus({ preventScroll: true });
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    const onPointerDown = (event: MouseEvent) => {
      if (!(event.target instanceof Node)) return;
      if (popoverRef.current?.contains(event.target)) return;
      onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('mousedown', onPointerDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('mousedown', onPointerDown);
    };
  }, [onClose]);

  // Fetch contextual knowledge evidence (primary `/api/knowledge/inspect`, fallback `/api/terms` + `/api/knowledge/query`).
  useEffect(() => {
    if (!surface) return;
    const abort = new AbortController();
    let active = true;

    const load = async () => {
      try {
        if (knowledgeInspectOn) {
          const response = await workbenchFetch('/api/knowledge/inspect', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            cache: 'no-store',
            signal: abort.signal,
            body: JSON.stringify({
              surface,
              direction: inspectDirection,
              ...(initialContextExcerpt ? { context_excerpt: initialContextExcerpt } : {}),
              include_examples: true,
              limit: 3,
            }),
          });
          if (!active || abort.signal.aborted) return;
          let parsed: unknown = null;
          try { parsed = await response.json(); } catch { parsed = null; }
          if (response.ok && validKnowledgeInspectResponse(parsed, { limit: 3 })) {
            const data = parsed as KnowledgeInspectResponseData;
            setState({ kind: 'ready', data, usedFallback: false, dictionaryUnavailable: false });
            runtime.schedulePoolRefresh();
            return;
          }
          const reason = parsed && typeof parsed === 'object' && 'reason' in parsed
            ? String((parsed as { reason?: unknown }).reason ?? '')
            : '';
          if (response.status !== 404 && reason !== 'knowledge_inspect_unavailable' && reason !== 'upstream_not_found') {
            setState({ kind: 'error', message: (m.tMsg as Record<string, string>)[reason] ?? c.errorFallback });
            runtime.schedulePoolRefresh();
            return;
          }
        }
        const fallback = await fetchFallbackInspect(surface, inspectDirection, knowledgeQueryOn, abort.signal);
        if (!active || abort.signal.aborted) return;
        if (!fallback.ok) {
          setState({
            kind: 'error',
            message: (fallback.reason && (m.tMsg as Record<string, string>)[fallback.reason]) || c.errorFallback,
          });
        } else {
          setState({
            kind: 'ready',
            data: fallback.data,
            usedFallback: true,
            dictionaryUnavailable: fallback.dictionaryUnavailable,
          });
        }
        runtime.schedulePoolRefresh();
      } catch {
        if (!active || abort.signal.aborted) return;
        setState({ kind: 'error', message: c.errorFallback });
      }
    };

    void load();
    return () => {
      active = false;
      abort.abort();
    };
  }, [surface, inspectDirection, initialContextExcerpt, knowledgeInspectOn, knowledgeQueryOn, retrySeq, runtime, c.errorFallback, m.tMsg]);

  // Match local in-memory personal termbase & confirmed TM entries for the four-state overlay.
  const localMatches = useMemo(() => {
    const norm = normMatch(surface);
    const matchingTermbase = termbaseEntries.filter(
      e => normMatch(e.source) === norm || normMatch(e.target) === norm,
    );
    const matchingTm = tmEntries.filter(
      e => normMatch(e.source_text) === norm || normMatch(e.target_text) === norm,
    );
    return { termbase: matchingTermbase, tm: matchingTm };
  }, [surface, termbaseEntries, tmEntries]);

  const hasUserConfirmed = localMatches.termbase.length > 0 || localMatches.tm.length > 0;

  const badgeState: FourStateBadge = useMemo(() => {
    if (state.kind !== 'ready') return 'unrecorded_model';
    const data = state.data;
    if (data.official !== null || data.provenance === 'official_confirmed') return 'official_confirmed';
    if (hasUserConfirmed) return 'user_confirmed';
    if (data.provenance === 'retrieval_candidate') return 'retrieval_candidate';
    if (state.dictionaryUnavailable) return 'dictionary_unavailable';
    if (data.provenance === null && data.knowledge_status === 'unavailable') return 'unverified_kb_down';
    return 'unrecorded_model';
  }, [state, hasUserConfirmed]);

  // Preferred target rendering suggestion for the "Apply in document" preview tool.
  const suggestedReplacement = useMemo(() => {
    if (state.kind !== 'ready') return '';
    const data = state.data;
    const docTargetIsEn = direction === 'en';
    if (data.official) return docTargetIsEn ? data.official.en : data.official.zh;
    if (localMatches.termbase[0]) {
      const entry = localMatches.termbase[0];
      return entry.kind === 'do_not_translate' ? entry.source : entry.target;
    }
    if (localMatches.tm[0]) return localMatches.tm[0].target_text;
    if (data.dossiers[0]) return docTargetIsEn ? data.dossiers[0].en : data.dossiers[0].zh;
    if (data.senses[0]) return docTargetIsEn ? data.senses[0].en_norm : data.senses[0].surface;
    return '';
  }, [state, direction, localMatches]);

  const effectiveReplacement = applyReplacement || suggestedReplacement;

  const sourceOccurrences = useMemo(() => findSurfaceOccurrences(source, surface, 20), [source, surface]);
  const targetOccurrences = useMemo(() => {
    const needle = trigger.side === 'target' ? surface : (effectiveReplacement || surface);
    return findSurfaceOccurrences(target, needle, 20);
  }, [target, trigger.side, surface, effectiveReplacement]);

  const replacementPreviews = useMemo(
    () => (applyOpen && applySearch.trim() && effectiveReplacement
      ? buildReplacementPreviews(target, applySearch, effectiveReplacement, 30)
      : []),
    [applyOpen, target, applySearch, effectiveReplacement],
  );

  const selectedReplacementSpans = useMemo(
    () => replacementPreviews
      .filter(item => !uncheckedSpans[`${item.span.start}:${item.span.end}`])
      .map(item => item.span),
    [replacementPreviews, uncheckedSpans],
  );

  useLayoutEffect(() => {
    const card = popoverRef.current;
    if (!card) return;
    const anchor = trigger.anchorRect;
    const positionCard = () => {
      const { clientWidth, clientHeight } = document.documentElement;
      const { width, height } = card.getBoundingClientRect();
      const below = anchor ? anchor.bottom + 8 : 84;
      const above = anchor ? anchor.top - 8 - height : -1;
      const top = below + height + 12 > clientHeight && above >= 12 ? above : below;
      card.style.top = `${Math.max(12, Math.min(top, clientHeight - height - 12))}px`;
      const left = anchor?.left ?? (clientWidth - width) / 2;
      card.style.left = `${Math.max(12, Math.min(left, clientWidth - width - 12))}px`;
    };
    positionCard();
    const observer = new ResizeObserver(positionCard);
    observer.observe(card);
    window.addEventListener('resize', positionCard);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', positionCard);
    };
  }, [trigger.anchorRect]);

  async function copyValue(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      setTimeout(() => setCopiedKey(prev => (prev === key ? null : prev)), 1800);
    } catch {
      /* clipboard unavailable */
    }
  }

  function termPair(zh: string, en: string): Pick<TermbaseEntry, 'source' | 'target' | 'direction'> {
    return direction === 'en'
      ? { source: zh, target: en, direction }
      : { source: en, target: zh, direction };
  }

  function adoptionButton(zh: string, en: string, dossier: boolean) {
    const adopted = !!findMatchingTermbaseEntry(termbaseEntries, termPair(zh, en));
    return (
      <button
        type="button"
        className={dossier ? 'chip-button' : 'text-button'}
        data-testid={dossier ? 'context-adopt-candidate' : undefined}
        disabled={adopted}
        onClick={() => handleAdoptPairAsUser(zh, en)}
      >
        {adopted ? c.adopted : c.adoptCandidateAsUser}
      </button>
    );
  }

  function handleAdoptPairAsUser(zh: string, en: string) {
    const { source: src, target: tgt } = termPair(zh, en);
    if (!src.trim() || !tgt.trim()) return;
    const res = onPromoteToTermbase({
      source: src,
      target: tgt,
      direction,
      kind: 'preferred_term',
    });
    if (res.status === 'added' || res.status === 'updated' || res.status === 'duplicate') {
      setLocalNotice(c.adoptedAsUser);
    }
  }

  function openApplyPreview(seedReplacement?: string) {
    if (seedReplacement) setApplyReplacement(seedReplacement);
    if (!applySearch) {
      setApplySearch(trigger.side === 'target' ? surface : (targetOccurrences[0]?.text ?? ''));
    }
    setUncheckedSpans({});
    setApplyResultText(null);
    setApplyOpen(prev => !prev);
  }

  function confirmApplyReplacements() {
    if (!effectiveReplacement || selectedReplacementSpans.length === 0) return;
    const outcome = onApplyTargetSpans(selectedReplacementSpans, effectiveReplacement);
    if (outcome.appliedCount > 0) {
      setApplyResultText(fill(c.applyDone, { n: outcome.appliedCount }));
      setUncheckedSpans({});
      if (outcome.firstSpan) onJumpTo('target', outcome.firstSpan);
    }
  }

  return (
    <div className="context-popover-layer" data-testid="context-popover-layer">
      <div className="context-popover-backdrop" aria-hidden="true" onClick={onClose} />
      <div
        ref={popoverRef}
        className="context-popover"
        role="dialog"
        aria-modal="false"
        aria-label={fill(c.dialogAria, { surface })}
        data-testid="context-popover"
      >
        <div className="context-popover-head">
          <div className="context-popover-title-block">
            <strong className="context-popover-surface" data-testid="context-popover-surface">{surface}</strong>
            <div className="context-popover-badges">
              {state.kind === 'ready' && (
                <span
                  className="context-provenance-badge"
                  data-provenance={badgeState}
                  data-testid="context-provenance-badge"
                >
                  {c.provenance[badgeState]}
                </span>
              )}
              <span className="context-direction-pill" data-testid="context-inspect-direction" data-direction={inspectDirection}>
                {inspectDirection === 'en' ? c.directionBadgeEn : c.directionBadgeZh}
              </span>
            </div>
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            className="context-popover-close"
            data-testid="context-popover-close"
            aria-label={c.close}
            onClick={onClose}
          >
            ✕
          </button>
        </div>

        <div className="context-popover-body">
          {state.kind === 'loading' && (
            <p className="lookup-empty" role="status" data-testid="context-popover-loading">{c.loading}</p>
          )}

          {state.kind === 'error' && (
            <div className="error-panel" role="alert" data-testid="context-popover-error">
              <p>{state.message}</p>
              <button
                type="button"
                className="secondary-button"
                onClick={() => {
                  setState({ kind: 'loading' });
                  setRetrySeq(n => n + 1);
                }}
              >
                {c.retry}
              </button>
            </div>
          )}

          {state.kind === 'ready' && (
            <>
              <div className="context-status-pills">
                {state.usedFallback && (
                  <span className="context-status-pill" data-testid="context-fallback-note">{c.fallbackNote}</span>
                )}
                {state.dictionaryUnavailable && (
                  <span className="context-status-pill context-status-warn" data-testid="context-dict-unavailable">
                    {c.dictUnavailable}
                  </span>
                )}
                {state.data.knowledge_status === 'unavailable' && (
                  <span className="context-status-pill context-status-warn" data-testid="context-kb-unavailable">
                    {c.kbUnavailable}
                  </span>
                )}
                {state.data.knowledge_status !== 'unavailable' && state.data.examples_available === false && (
                  <span className="context-status-pill" data-testid="context-examples-unavailable">
                    {c.examplesUnavailable}
                  </span>
                )}
                {state.data.truncated && (
                  <span className="context-status-pill context-status-warn" data-testid="context-truncated">
                    {c.truncatedNotice}
                  </span>
                )}
              </div>

              {state.data.official && (
                <section className="context-section" data-testid="context-official-section">
                  <h3>{c.officialHeading}</h3>
                  <dl className="localized-term-rows context-lang-rows">
                    <div className="localized-term-row"><dt>中文</dt><dd>{state.data.official.zh}</dd></div>
                    <div className="localized-term-row"><dt>English</dt><dd>{state.data.official.en}</dd></div>
                    <div className="localized-term-row"><dt>日本語</dt><dd className={state.data.official.ja ? '' : 'localized-term-missing'}>{state.data.official.ja ?? '—'}</dd></div>
                    <div className="localized-term-row"><dt>한국어</dt><dd className={state.data.official.ko ? '' : 'localized-term-missing'}>{state.data.official.ko ?? '—'}</dd></div>
                  </dl>
                  <p className="context-meta-line">
                    {c.categoryLabel}: {categoryLabel(lang, state.data.official.category)}
                    {state.data.official.dictionary.source_game_version
                      ? ` · ${c.versionLabel}: ${state.data.official.dictionary.source_game_version}`
                      : ''}
                  </p>
                  {hasUserConfirmed && <p className="context-meta-line">{c.officialPrecedence}</p>}
                  <div className="term-actions">
                    <button
                      type="button"
                      className={`chip-button${copiedKey === 'official-render' ? ' chip-copied' : ''}`}
                      onClick={() => void copyValue(
                        'official-render',
                        direction === 'en' ? state.data.official!.en : state.data.official!.zh,
                      )}
                    >
                      {copiedKey === 'official-render' ? c.copied : c.copyOfficial}
                    </button>
                    <button
                      type="button"
                      className="chip-button"
                      data-testid="context-add-termbase"
                      onClick={() => handleAdoptPairAsUser(state.data.official!.zh, state.data.official!.en)}
                    >
                      {c.addToTermbase}
                    </button>
                  </div>
                </section>
              )}

              {hasUserConfirmed && (
                <section className="context-section" data-testid="context-user-section">
                  <h3>{c.userHeading}</h3>
                  <ul className="context-compact-list">
                    {localMatches.termbase.map(entry => (
                      <li key={entry.id}>
                        <strong>{entry.source}</strong> → <span>{entry.kind === 'do_not_translate' ? entry.source : entry.target}</span>
                        <small>{c.userSourceTermbase}</small>
                      </li>
                    ))}
                    {localMatches.tm.slice(0, 3).map((entry, idx) => (
                      <li key={`${entry.source_text}:${idx}`}>
                        <strong>{entry.source_text}</strong> → <span>{entry.target_text}</span>
                        <small>{c.userSourceTm}</small>
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {state.data.dossiers.length > 0 && (
                <section className="context-section" data-testid="context-dossiers-section">
                  <h3>{c.dossiersHeading}</h3>
                  {state.data.dossiers.map(d => (
                    <article className="context-card-item" key={d.card_id}>
                      <div className="context-card-pair">
                        <strong>{d.zh || d.en}</strong>
                        {d.zh && d.en && <span>{d.en}</span>}
                      </div>
                      <p className="context-meta-line">
                        {entityTypeLabel(lang, d.entity_type)}
                        {d.pronoun ? ` · ${d.pronoun}` : ''}
                      </p>
                      {d.summary && <p className="context-summary-text">{d.summary}</p>}
                      {d.zh && d.en && !state.data.official && (
                        <div className="term-actions">
                          {adoptionButton(d.zh, d.en, true)}
                        </div>
                      )}
                    </article>
                  ))}
                </section>
              )}

              {state.data.senses.length > 0 && (
                <section className="context-section" data-testid="context-senses-section">
                  <h3>{fill(c.sensesHeading, { n: state.data.senses.length })}</h3>
                  <ul className="context-compact-list">
                    {state.data.senses.map((s, idx) => (
                      <li key={`${s.en_norm}:${s.field_role}:${idx}`}>
                        <div className="context-sense-row">
                          <strong>{s.en_norm}</strong>
                          <small>
                            {fill(c.senseCount, { n: s.occurrence_count })}
                            {s.is_multi_translation ? ` · ${c.senseMultiTranslation}` : ''}
                            {s.is_multi_role ? ` · ${c.senseMultiRole}` : ''}
                          </small>
                        </div>
                        {s.surface && s.en_norm && !state.data.official && (
                          {adoptionButton(s.surface, s.en_norm, false)}
                        )}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {state.data.phrases.length > 0 && (
                <section className="context-section" data-testid="context-phrases-section">
                  <h3>{fill(c.phrasesHeading, { n: state.data.phrases.length })}</h3>
                  <ul className="context-compact-list">
                    {state.data.phrases.map((p, idx) => (
                      <li key={`${p.phrase_zh}:${idx}`}>
                        <strong>{p.phrase_zh}</strong> → <span>{p.phrase_en}</span>
                        <small>{fill(c.phraseSupport, { n: p.support })}</small>
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {state.data.relations.length > 0 && (
                <section className="context-section" data-testid="context-relations-section">
                  <h3>{fill(c.relationsHeading, { n: state.data.relations.length })}</h3>
                  <ul className="context-compact-list">
                    {state.data.relations.map((r, idx) => (
                      <li key={`${r.related_entity_id}:${r.relation_type}:${idx}`}>
                        <span className="context-rel-type">{r.relation_type}</span>{' '}
                        <strong>{r.related_zh}</strong>
                        {r.related_en ? ` (${r.related_en})` : ''}
                      </li>
                    ))}
                  </ul>
                </section>
              )}

              {state.data.examples.length > 0 && (
                <section className="context-section" data-testid="context-examples-section">
                  <h3>{fill(c.examplesHeading, { n: state.data.examples.length })}</h3>
                  {state.data.examples.map(ex => (
                    <article className="context-example-item" key={ex.text_key}>
                      {ex.dialogue && (ex.dialogue.speaker_zh || ex.dialogue.speaker_en) && (
                        <p className="context-meta-line">
                          {fill(c.dialogueSpeaker, {
                            speaker: [ex.dialogue.speaker_zh, ex.dialogue.speaker_en].filter(Boolean).join(' / '),
                          })}
                        </p>
                      )}
                      {ex.dialogue && (ex.dialogue.previous_zh || ex.dialogue.previous_en) && (
                        <p className="context-dialogue-neighbor">
                          <small>{c.dialoguePrev}:</small> {ex.dialogue.previous_zh ?? ex.dialogue.previous_en}
                        </p>
                      )}
                      <p className="context-example-zh">{ex.zh}</p>
                      <p className="context-example-en">{ex.en}</p>
                      {ex.dialogue && (ex.dialogue.following_zh || ex.dialogue.following_en) && (
                        <p className="context-dialogue-neighbor">
                          <small>{c.dialogueNext}:</small> {ex.dialogue.following_zh ?? ex.dialogue.following_en}
                        </p>
                      )}
                    </article>
                  ))}
                </section>
              )}

              {localNotice && (
                <p className="termbase-promote-status" role="status" data-testid="context-local-notice">
                  {localNotice}
                </p>
              )}

              <section className="context-section" data-testid="context-occurrences-section">
                <h3>{c.occurrencesHeading}</h3>
                {sourceOccurrences.length === 0 && targetOccurrences.length === 0 ? (
                  <p className="context-meta-line">{c.occurrencesNone}</p>
                ) : (
                  <>
                    <p className="context-meta-line">
                      {fill(c.occurrencesSummary, { source: sourceOccurrences.length, target: targetOccurrences.length })}
                    </p>
                    <div className="context-occurrence-chips">
                      {sourceOccurrences.slice(0, 6).map((span, idx) => (
                        <button
                          key={`src-${span.start}-${span.end}`}
                          type="button"
                          className="chip-button"
                          onClick={() => onJumpTo('source', span)}
                        >
                          {fill(c.jumpSource, { n: idx + 1 })}
                        </button>
                      ))}
                      {targetOccurrences.slice(0, 6).map((span, idx) => (
                        <button
                          key={`tgt-${span.start}-${span.end}`}
                          type="button"
                          className="chip-button"
                          onClick={() => onJumpTo('target', span)}
                        >
                          {fill(c.jumpTarget, { n: idx + 1 })}
                        </button>
                      ))}
                    </div>
                  </>
                )}
              </section>

              <section className="context-section" data-testid="context-apply-section">
                <div className="term-actions">
                  <button
                    type="button"
                    className="secondary-button"
                    data-testid="context-apply-toggle"
                    disabled={!target.trim()}
                    onClick={() => openApplyPreview()}
                  >
                    {applyOpen ? c.applyInDocHide : c.applyInDocToggle}
                  </button>
                  {!state.data.official && (
                    <button
                      type="button"
                      className="secondary-button"
                      onClick={() => onPromoteToTermbase({
                        source: trigger.side === 'source' ? surface : '',
                        target: trigger.side === 'target' ? surface : effectiveReplacement,
                        direction,
                        kind: 'preferred_term',
                      })}
                    >
                      {c.addToTermbase}
                    </button>
                  )}
                </div>
                {!target.trim() && <p className="context-meta-line">{c.applyNoTarget}</p>}
                {applyOpen && target.trim() && (
                  <div className="context-apply-preview" data-testid="context-apply-preview">
                    <label>
                      {c.applySearchLabel}
                      <input
                        type="text"
                        value={applySearch}
                        onChange={e => {
                          setApplySearch(e.target.value);
                          setUncheckedSpans({});
                          setApplyResultText(null);
                        }}
                      />
                    </label>
                    <label>
                      {c.applyReplacementLabel}
                      <input
                        type="text"
                        value={effectiveReplacement}
                        onChange={e => {
                          setApplyReplacement(e.target.value);
                          setApplyResultText(null);
                        }}
                      />
                    </label>
                    {replacementPreviews.length === 0 ? (
                      <p className="context-meta-line">{c.applyPreviewEmpty}</p>
                    ) : (
                      <>
                        <p className="context-meta-line">
                          {fill(c.applyPreviewSummary, { n: replacementPreviews.length })}
                        </p>
                        <div className="context-apply-list">
                          {replacementPreviews.map(item => {
                            const spanKey = `${item.span.start}:${item.span.end}`;
                            const checked = !uncheckedSpans[spanKey];
                            return (
                              <label className="inline-check context-apply-row" key={spanKey}>
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  onChange={e => setUncheckedSpans(prev => ({ ...prev, [spanKey]: !e.target.checked }))}
                                />
                                <span>
                                  <del>{item.beforeExcerpt}</del> → <ins>{item.afterExcerpt}</ins>
                                </span>
                              </label>
                            );
                          })}
                        </div>
                        <button
                          type="button"
                          className="primary-button context-apply-confirm"
                          data-testid="context-apply-confirm"
                          disabled={selectedReplacementSpans.length === 0 || !effectiveReplacement}
                          onClick={confirmApplyReplacements}
                        >
                          {fill(c.applyConfirm, { n: selectedReplacementSpans.length })}
                        </button>
                      </>
                    )}
                    {applyResultText && (
                      <p className="termbase-promote-status" role="status" data-testid="context-apply-done">
                        {applyResultText}
                      </p>
                    )}
                  </div>
                )}
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
}
