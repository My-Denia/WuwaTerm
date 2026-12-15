'use client';

import { FormEvent, KeyboardEvent, useDeferredValue, useEffect, useId, useMemo, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  DEFAULT_CONCORDANCE_LIMIT,
  buildConcordanceIndex,
  extractOfficialExamplesFromKnowledge,
  findConcordanceSpans,
  searchConcordance,
  splitTextBySpans,
  type ConcordanceDirectionFilter,
  type ConcordanceScope,
  type ConcordanceSpan,
  type KnowledgeHitLike,
  type OfficialConcordanceExample,
} from '../../lib/concordance';
import {
  KNOWLEDGE_LIMITS,
  validKnowledgeQueryRequest,
  validKnowledgeQueryResponse,
} from '../../lib/knowledge-query.js';
import { fill, msg } from '../../lib/messages';
import { useRuntimeStore } from '../../lib/runtime-provider';
import type { TmDirection, TmEntry } from '../../lib/translation-memory';
import { workbenchPath } from '../../lib/ui-runtime';
import { useUiLanguage } from './ui-language-context';

export type OfficialConcordanceState =
  | { kind: 'idle' }
  | { kind: 'loading'; submittedQuery: string }
  | { kind: 'success'; submittedQuery: string; examples: OfficialConcordanceExample[] }
  | { kind: 'error'; submittedQuery: string };

export type ConcordancePersisted = {
  query: string;
  scope: ConcordanceScope;
  direction: ConcordanceDirectionFilter;
  officialState: OfficialConcordanceState;
  seenSeed: number | null;
};

export const INITIAL_CONCORDANCE_PERSISTED: ConcordancePersisted = {
  query: '',
  scope: 'both',
  direction: 'all',
  officialState: { kind: 'idle' },
  seenSeed: null,
};

export type ConcordanceSeed = {
  key: number;
  query: string;
  scope?: ConcordanceScope;
};

export type ConcordanceRequestManager = {
  set(next: AbortController | null): void;
  isCurrent(controller: AbortController): boolean;
  clearIfCurrent(controller: AbortController): void;
};

type Props = {
  entries: readonly TmEntry[];
  preferredDirection: TmDirection;
  knowledgeOn: boolean;
  embedded?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  seed?: ConcordanceSeed | null;
  persisted?: ConcordancePersisted;
  onPersistedChange?: Dispatch<SetStateAction<ConcordancePersisted>>;
  requestManager?: ConcordanceRequestManager;
  onInsertTarget: (text: string) => void;
};

function HighlightedText({ text, spans }: { text: string; spans: readonly ConcordanceSpan[] }) {
  const segments = splitTextBySpans(text, spans);
  return <>
    {segments.map((seg, idx) => (
      seg.highlight
        ? <mark className="concordance-hl" key={idx}>{seg.text}</mark>
        : <span key={idx}>{seg.text}</span>
    ))}
  </>;
}

/**
 * In-memory Concordance (sub-segment phrase search) over local TM entries, with
 * an explicit on-demand button to fetch official parallel bilingual examples via
 * the existing `/api/knowledge/query` BFF route when backend knowledge retrieval is enabled.
 * Sends zero network requests on typing, selection, or opening.
 */
export function ConcordancePanel({
  entries,
  preferredDirection,
  knowledgeOn,
  embedded = false,
  open: controlledOpen,
  onOpenChange,
  seed,
  persisted,
  onPersistedChange,
  requestManager,
  onInsertTarget,
}: Props) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const c = m.concordance;
  const tmMsg = m.memory;
  const runtime = useRuntimeStore();
  const baseId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const localControllerRef = useRef<AbortController | null>(null);

  const [localOpen, setLocalOpen] = useState(false);
  const open = embedded ? true : (controlledOpen ?? localOpen);
  const setOpen = (next: boolean | ((prev: boolean) => boolean)) => {
    const resolved = typeof next === 'function' ? next(open) : next;
    if (onOpenChange) onOpenChange(resolved);
    else setLocalOpen(resolved);
  };

  const [localState, setLocalState] = useState<ConcordancePersisted>(INITIAL_CONCORDANCE_PERSISTED);
  const state = persisted ?? localState;
  const setState = onPersistedChange ?? setLocalState;
  const { query, scope, direction, officialState, seenSeed } = state;

  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [insertedNotice, setInsertedNotice] = useState(false);
  const copiedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const insertedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const setActiveController = (next: AbortController | null) => {
    if (requestManager) {
      requestManager.set(next);
      return;
    }
    localControllerRef.current?.abort();
    localControllerRef.current = next;
  };
  const isCurrentController = (controller: AbortController) => (
    requestManager ? requestManager.isCurrent(controller) : localControllerRef.current === controller
  );
  const clearControllerIfCurrent = (controller: AbortController) => {
    if (requestManager) {
      requestManager.clearIfCurrent(controller);
      return;
    }
    if (localControllerRef.current === controller) localControllerRef.current = null;
  };

  useEffect(() => () => {
    if (!requestManager) {
      localControllerRef.current?.abort();
      localControllerRef.current = null;
    }
    if (copiedTimerRef.current) clearTimeout(copiedTimerRef.current);
    if (insertedTimerRef.current) clearTimeout(insertedTimerRef.current);
  }, [requestManager]);

  useEffect(() => {
    if (!seed || seed.key === seenSeed) return;
    const nextQuery = seed.query.trim();
    const queryChanged = nextQuery.length > 0 && nextQuery !== query.trim();
    if (queryChanged) {
      if (requestManager) {
        requestManager.set(null);
      } else {
        localControllerRef.current?.abort();
        localControllerRef.current = null;
      }
    }
    setState(prev => {
      if (prev.seenSeed === seed.key) return prev;
      const changed = nextQuery.length > 0 && nextQuery !== prev.query.trim();
      return {
        ...prev,
        seenSeed: seed.key,
        query: nextQuery || prev.query,
        scope: seed.scope ?? prev.scope,
        officialState: changed ? { kind: 'idle' } : prev.officialState,
      };
    });
  }, [seed, seenSeed, query, setState, requestManager]);

  useEffect(() => {
    if (!seed || !open) return;
    const el = inputRef.current;
    if (!el) return;
    el.focus();
    el.select();
    el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [seed, open]);

  const index = useMemo(() => buildConcordanceIndex(entries), [entries]);
  const deferredQuery = useDeferredValue(query);
  const result = useMemo(
    () => searchConcordance(index, deferredQuery, {
      scope,
      direction,
      preferredDirection,
      limit: DEFAULT_CONCORDANCE_LIMIT,
    }),
    [index, deferredQuery, scope, direction, preferredDirection],
  );

  const trimmedQuery = query.trim();
  const canFetchOfficial = knowledgeOn
    && trimmedQuery.length > 0
    && Array.from(trimmedQuery).length <= KNOWLEDGE_LIMITS.query
    && officialState.kind !== 'loading';

  async function fetchOfficialExamples(rawQuery: string) {
    const clean = rawQuery.trim();
    const requestBody = { query: clean };
    if (!knowledgeOn || !validKnowledgeQueryRequest(requestBody)) return;

    const controller = new AbortController();
    setActiveController(controller);
    setState(prev => ({
      ...prev,
      officialState: { kind: 'loading', submittedQuery: clean },
    }));

    try {
      const response = await fetch(workbenchPath('/api/knowledge/query'), {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        cache: 'no-store',
        signal: controller.signal,
        body: JSON.stringify(requestBody),
      });
      let payload: unknown = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }
      if (controller.signal.aborted || !isCurrentController(controller)) return;

      if (response.ok && validKnowledgeQueryResponse(payload, { query: clean })) {
        const hits = (payload as { hits: KnowledgeHitLike[] }).hits;
        const examples = extractOfficialExamplesFromKnowledge(hits);
        setState(prev => ({
          ...prev,
          officialState: { kind: 'success', submittedQuery: clean, examples },
        }));
      } else {
        setState(prev => ({
          ...prev,
          officialState: { kind: 'error', submittedQuery: clean },
        }));
      }
      runtime.schedulePoolRefresh();
    } catch {
      if (!controller.signal.aborted && isCurrentController(controller)) {
        setState(prev => ({
          ...prev,
          officialState: { kind: 'error', submittedQuery: clean },
        }));
      }
    } finally {
      clearControllerIfCurrent(controller);
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (canFetchOfficial) {
      void fetchOfficialExamples(query);
    }
  }

  function handleQueryChange(nextValue: string) {
    if (
      !nextValue.trim()
      || (officialState.kind !== 'idle' && nextValue.trim() !== officialState.submittedQuery)
    ) {
      setActiveController(null);
    }
    setState(prev => ({
      ...prev,
      query: nextValue,
      officialState: prev.officialState.kind !== 'idle' && nextValue.trim() !== prev.officialState.submittedQuery
        ? { kind: 'idle' }
        : prev.officialState,
    }));
  }

  function clearQuery() {
    setActiveController(null);
    setState(prev => ({ ...prev, query: '', officialState: { kind: 'idle' } }));
    inputRef.current?.focus();
  }

  function handleKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== 'Escape') return;
    if (query) {
      event.preventDefault();
      clearQuery();
    }
  }

  async function copySnippet(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      if (copiedTimerRef.current) clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = setTimeout(() => setCopiedKey(prev => (prev === key ? null : prev)), 1800);
    } catch {
      /* clipboard unavailable: text stays selectable */
    }
  }

  function insertSnippet(text: string) {
    onInsertTarget(text);
    setInsertedNotice(true);
    if (insertedTimerRef.current) clearTimeout(insertedTimerRef.current);
    insertedTimerRef.current = setTimeout(() => setInsertedNotice(false), 2200);
  }

  const titleId = `${baseId}-title`;
  const bodyId = `${baseId}-body`;
  const inputId = `${baseId}-input`;
  const dirId = `${baseId}-dir`;

  const scopeOptions: ReadonlyArray<{ id: ConcordanceScope; label: string }> = [
    { id: 'both', label: c.scopeBoth },
    { id: 'source', label: c.scopeSource },
    { id: 'target', label: c.scopeTarget },
  ];

  return (
    <section
      className={`concordance-panel${embedded ? ' inspector-section' : ''}`}
      data-testid="concordance-panel"
      data-open={open ? 'true' : 'false'}
      aria-labelledby={titleId}
      onKeyDown={handleKeyDown}
    >
      <div className="lookup-heading">
        <h2 id={titleId}>{c.title}</h2>
        {!embedded && (
          <button
            type="button"
            className="text-button"
            aria-expanded={open}
            aria-controls={bodyId}
            onClick={() => setOpen(v => !v)}
          >
            {open ? m.workspace.lookupHide : m.workspace.lookupShow}
          </button>
        )}
      </div>

      <div id={bodyId} hidden={!open}>
        <form onSubmit={handleSubmit}>
          <label htmlFor={inputId} className="visually-hidden">{c.inputLabel}</label>
          <div className="input-row">
            <div className="input-wrap">
              <input
                ref={inputRef}
                id={inputId}
                data-testid="concordance-input"
                value={query}
                onChange={e => handleQueryChange(e.target.value)}
                placeholder={c.placeholder}
                autoComplete="off"
              />
              {query && (
                <button
                  type="button"
                  className="clear-input"
                  data-testid="concordance-clear"
                  aria-label={c.clearQuery}
                  onClick={clearQuery}
                >
                  ✕
                </button>
              )}
            </div>
            {knowledgeOn && (
              <button
                type="submit"
                className="secondary-button concordance-official-btn"
                data-testid="concordance-official-btn"
                disabled={!canFetchOfficial}
              >
                {c.officialFetchButton}
              </button>
            )}
          </div>
        </form>

        <div className="concordance-controls">
          <div className="concordance-scope-group" role="group" aria-label={c.scopeAria}>
            {scopeOptions.map(opt => (
              <button
                key={opt.id}
                type="button"
                className="concordance-chip"
                data-scope={opt.id}
                aria-pressed={scope === opt.id}
                onClick={() => setState(prev => ({ ...prev, scope: opt.id }))}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <label htmlFor={dirId} className="visually-hidden">{c.directionAria}</label>
          <select
            id={dirId}
            className="concordance-dir-select"
            aria-label={c.directionAria}
            value={direction}
            onChange={e => setState(prev => ({ ...prev, direction: e.target.value as ConcordanceDirectionFilter }))}
          >
            <option value="all">{c.directionAll}</option>
            <option value="en">{c.directionEn}</option>
            <option value="zh">{c.directionZh}</option>
          </select>
        </div>

        {insertedNotice && (
          <p className="my-terms-feedback" role="status">{c.inserted}</p>
        )}

        <div className="concordance-results" aria-live="polite" data-testid="concordance-results">
          {result.queryTooLong ? (
            <p className="my-terms-feedback my-terms-error" role="alert">{c.queryTooLong}</p>
          ) : !trimmedQuery ? (
            <p className="lookup-empty">{entries.length === 0 ? c.emptyNoTm : c.emptyIdle}</p>
          ) : result.matches.length === 0 ? (
            <p className="lookup-empty">
              {entries.length === 0 ? c.emptyNoTm : fill(c.emptyNoHits, { query: trimmedQuery })}
            </p>
          ) : (
            <>
              <p className="my-terms-counts" data-testid="concordance-summary">
                {result.truncated
                  ? fill(c.summary, { shown: result.matches.length, total: result.totalMatches })
                  : fill(c.summaryExact, { total: result.totalMatches })}
              </p>
              {result.matches.map(match => {
                const hitKey = `tm:${match.order}`;
                const matchedLabel = match.matchedIn === 'both'
                  ? c.matchedBoth
                  : match.matchedIn === 'source'
                    ? c.matchedSource
                    : c.matchedTarget;
                return (
                  <article className="concordance-hit" key={hitKey} data-testid="concordance-hit">
                    <div className="term-pair">
                      <strong>
                        <HighlightedText text={match.entry.target_text} spans={match.targetSpans} />
                      </strong>
                      <span>
                        <HighlightedText text={match.entry.source_text} spans={match.sourceSpans} />
                      </span>
                    </div>
                    <p className="my-terms-meta">
                      {match.entry.direction === 'en' ? c.directionEn : c.directionZh} · {matchedLabel} ·{' '}
                      {fill(tmMsg.hitMeta, {
                        count: match.entry.use_count,
                        origin: tmMsg.origins[match.entry.origin],
                      })}
                    </p>
                    {match.entry.note && <p className="my-terms-meta">{match.entry.note}</p>}
                    <div className="finding-actions">
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => void copySnippet(hitKey, match.entry.target_text)}
                      >
                        {copiedKey === hitKey ? c.copied : c.copyTarget}
                      </button>
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => insertSnippet(match.entry.target_text)}
                      >
                        {c.insertTarget}
                      </button>
                    </div>
                  </article>
                );
              })}
            </>
          )}
        </div>

        {!knowledgeOn && trimmedQuery.length > 0 && (
          <p className="field-hint my-terms-note">{c.officialUnavailableHint}</p>
        )}

        {knowledgeOn && officialState.kind !== 'idle' && (
          <div className="concordance-official-block" data-testid="concordance-official-block">
            <h3>{c.officialTitle}</h3>
            {officialState.kind === 'loading' && (
              <p className="lookup-empty" role="status">{c.officialLoading}</p>
            )}
            {officialState.kind === 'error' && (
              <p className="lookup-empty" role="status">{c.officialError}</p>
            )}
            {officialState.kind === 'success' && (
              officialState.examples.length === 0 ? (
                <p className="lookup-empty">{fill(c.officialEmpty, { query: officialState.submittedQuery })}</p>
              ) : (
                officialState.examples.map(ex => {
                  const exKey = `kb:${ex.key}`;
                  const zhSpans = findConcordanceSpans(ex.zhText, officialState.submittedQuery);
                  const enSpans = findConcordanceSpans(ex.enText, officialState.submittedQuery);
                  const insertable = preferredDirection === 'en' ? (ex.enText || ex.zhText) : (ex.zhText || ex.enText);
                  return (
                    <article className="concordance-hit" key={exKey} data-testid="concordance-official-hit">
                      <p className="concordance-official-entity">{ex.entityZh} ↔ {ex.entityEn}</p>
                      <div className="term-pair">
                        {ex.zhText && <strong><HighlightedText text={ex.zhText} spans={zhSpans} /></strong>}
                        {ex.enText && <span><HighlightedText text={ex.enText} spans={enSpans} /></span>}
                      </div>
                      <div className="finding-actions">
                        <button
                          type="button"
                          className="text-button"
                          onClick={() => void copySnippet(exKey, insertable)}
                        >
                          {copiedKey === exKey ? c.copied : c.officialCopy}
                        </button>
                        <button
                          type="button"
                          className="text-button"
                          onClick={() => insertSnippet(insertable)}
                        >
                          {c.officialInsert}
                        </button>
                      </div>
                    </article>
                  );
                })
              )
            )}
          </div>
        )}
      </div>
    </section>
  );
}
