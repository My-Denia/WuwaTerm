'use client';

import { FormEvent, KeyboardEvent, useEffect, useId, useRef, useState } from 'react';
import { categoryLabel, labelJoiner } from '../../lib/dictionary-labels';
import {
  KNOWLEDGE_LIMITS,
  validKnowledgeQueryRequest,
  validKnowledgeQueryResponse,
} from '../../lib/knowledge-query.js';
import { fill, msg } from '../../lib/messages';
import { useRuntimeStore } from '../../lib/runtime-provider';
import { workbenchPath } from '../../lib/ui-runtime';
import { RequestId, type Failure } from './request-feedback';
import { useUiLanguage } from './ui-language-context';

export type KnowledgeSourceProvenance = {
  source_profile: string | null;
  source_commit: string | null;
  source_game_version: string | null;
  source_resource_version: string | null;
  source_changelist: string | null;
  terms_db_revision: string;
};

export type KnowledgeMatchReason = {
  primary_channel: 'lexical_alias' | 'short_ngram' | 'fts5_trigram' | 'dense_semantic' | 'graph_neighbor';
  channels: Array<'lexical_alias' | 'short_ngram' | 'fts5_trigram' | 'dense_semantic' | 'graph_neighbor'>;
  evidence_kind: 'surface' | 'gloss';
  matched_spans: Array<{ start: number; end: number }>;
  graph_boosted: boolean;
  anchor_entity_ids: string[];
};

export type KnowledgeContext = {
  context_kind: string;
  source_file: string;
  text_key: string;
  zh_text: string;
  en_text: string;
  truncated: boolean;
};

export type KnowledgeRelation = {
  relation_type: string;
  direction: 'outgoing' | 'incoming';
  related_entity_id: string;
  related_zh: string;
  related_en: string;
  source_file: string;
  evidence_key: string;
};

export type KnowledgeHit = {
  entity_id: string;
  source_surface: string;
  zh: string;
  en: string;
  entity_type: string;
  trust_tier: 'official_authoritative' | 'official_derived' | 'community_curated';
  retrieval_channel: 'lexical_alias' | 'short_ngram' | 'fts5_trigram' | 'dense_semantic' | 'graph_neighbor';
  score: number;
  context_gloss: string;
  lock_eligible: false;
  source_file?: string;
  source_id?: string;
  match_reason?: KnowledgeMatchReason;
  contexts?: KnowledgeContext[];
  relations?: KnowledgeRelation[];
};

export type KnowledgeQueryResult = {
  request_id: string;
  knowledge_revision: string;
  mode_used: 'lexical';
  source_provenance?: KnowledgeSourceProvenance;
  abstained?: boolean;
  decision_reason?: 'no_candidates' | 'below_evidence_threshold' | 'homograph_suppressed' | 'matched';
  hits: KnowledgeHit[];
};

export type KnowledgeLookupState =
  | { kind: 'idle' }
  | { kind: 'loading'; submittedQuery: string }
  | { kind: 'success'; submittedQuery: string; data: KnowledgeQueryResult }
  | { kind: 'error'; submittedQuery: string; error: Failure };

export type KnowledgeLookupPersisted = {
  query: string;
  submittedQuery: string;
  state: KnowledgeLookupState;
};

export const INITIAL_KNOWLEDGE_PERSISTED: KnowledgeLookupPersisted = {
  query: '',
  submittedQuery: '',
  state: { kind: 'idle' },
};

export type KnowledgeLookupRequestManager = {
  set(next: AbortController | null): void;
  isCurrent(controller: AbortController): boolean;
  clearIfCurrent(controller: AbortController): void;
};

const GLOSS_PREVIEW_SCALARS = 120;
const FALLBACK: Failure = { status: 'unavailable', reason: 'site_response_invalid' };

function isFailure(value: unknown): value is Failure {
  return !!value
    && typeof value === 'object'
    && (value as Failure).status === 'unavailable'
    && typeof (value as Failure).reason === 'string';
}

async function readPayload(response: Response): Promise<unknown> {
  try {
    return await response.json();
  } catch {
    return FALLBACK;
  }
}

function previewGloss(text: string): { text: string; clipped: boolean } {
  const scalars = Array.from(text);
  if (scalars.length <= GLOSS_PREVIEW_SCALARS) return { text, clipped: false };
  return { text: `${scalars.slice(0, GLOSS_PREVIEW_SCALARS).join('')}…`, clipped: true };
}

export function KnowledgeLookup({
  enabled,
  quick,
  embedded = false,
  persisted,
  onPersistedChange,
  requestManager,
}: {
  enabled: boolean;
  quick: boolean;
  embedded?: boolean;
  persisted?: KnowledgeLookupPersisted;
  onPersistedChange?: (next: KnowledgeLookupPersisted) => void;
  requestManager?: KnowledgeLookupRequestManager;
}) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const k = m.knowledge;
  const joiner = labelJoiner(lang);
  const runtime = useRuntimeStore();
  const baseId = useId();
  const inputRef = useRef<HTMLInputElement | null>(null);

  const [localPersisted, setLocalPersisted] = useState<KnowledgeLookupPersisted>(INITIAL_KNOWLEDGE_PERSISTED);
  const current = persisted ?? localPersisted;
  const currentRef = useRef<KnowledgeLookupPersisted>(current);
  useEffect(() => {
    currentRef.current = current;
  }, [current]);

  const updatePersisted = (patch: Partial<KnowledgeLookupPersisted>) => {
    const next = { ...currentRef.current, ...patch };
    currentRef.current = next;
    if (onPersistedChange) {
      onPersistedChange(next);
    } else {
      setLocalPersisted(next);
    }
  };

  const [open, setOpen] = useState(false);
  const [expandedGloss, setExpandedGloss] = useState<Record<string, boolean>>({});
  const [expandedContexts, setExpandedContexts] = useState<Record<string, boolean>>({});
  const [expandedRelations, setExpandedRelations] = useState<Record<string, boolean>>({});
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const localControllerRef = useRef<AbortController | null>(null);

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
  }, [requestManager]);

  if (!enabled) return null;

  const { query, state } = current;
  const trimmed = query.trim();
  const canSubmit = trimmed.length > 0 && Array.from(trimmed).length <= KNOWLEDGE_LIMITS.query && state.kind !== 'loading';
  const shown = quick || embedded || open;
  const bodyId = `${baseId}-body`;
  const inputId = `${baseId}-query`;
  const titleId = `${baseId}-title`;
  // An abstained response states why Core kept nothing; shapes without the decision keep the plain
  // "no entries matched" line.
  const emptyNote = state.kind === 'success' && state.data.abstained && state.data.decision_reason
    ? k.abstainReasons[state.data.decision_reason] ?? k.noneFound
    : k.noneFound;

  async function runLookup(rawText: string) {
    const clean = rawText.trim();
    const requestBody = { query: clean };
    if (!validKnowledgeQueryRequest(requestBody)) return;

    const controller = new AbortController();
    setActiveController(controller);
    setExpandedGloss({});
    setExpandedContexts({});
    setExpandedRelations({});
    updatePersisted({ submittedQuery: clean, state: { kind: 'loading', submittedQuery: clean } });

    try {
      const response = await fetch(workbenchPath('/api/knowledge/query'), {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        cache: 'no-store',
        signal: controller.signal,
        body: JSON.stringify(requestBody),
      });
      const v = await readPayload(response);
      if (controller.signal.aborted || !isCurrentController(controller)) return;

      if (response.ok && validKnowledgeQueryResponse(v, { query: clean })) {
        updatePersisted({
          submittedQuery: clean,
          state: { kind: 'success', submittedQuery: clean, data: v as KnowledgeQueryResult },
        });
      } else {
        const err: Failure = isFailure(v)
          ? v
          : response.status === 503
            ? { status: 'unavailable', reason: 'knowledge_unavailable' }
            : FALLBACK;
        updatePersisted({
          submittedQuery: clean,
          state: { kind: 'error', submittedQuery: clean, error: err },
        });
      }
      runtime.schedulePoolRefresh();
    } catch {
      if (!controller.signal.aborted && isCurrentController(controller)) {
        updatePersisted({
          submittedQuery: clean,
          state: { kind: 'error', submittedQuery: clean, error: FALLBACK },
        });
      }
    } finally {
      clearControllerIfCurrent(controller);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void runLookup(query);
  }

  function clearQuery() {
    setActiveController(null);
    setExpandedGloss({});
    setExpandedContexts({});
    setExpandedRelations({});
    updatePersisted({ query: '', submittedQuery: '', state: { kind: 'idle' } });
    inputRef.current?.focus();
  }

  function change(nextValue: string) {
    // Only update input state on edit; never trigger fetch or debounce on change.
    if (!nextValue.trim()) {
      setActiveController(null);
    }
    updatePersisted({ query: nextValue });
  }

  function handleKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key !== 'Escape') return;
    if (query) {
      event.preventDefault();
      clearQuery();
      return;
    }
    if (!quick && !embedded && open) {
      event.preventDefault();
      setOpen(false);
      return;
    }
    inputRef.current?.focus();
  }

  async function copyText(key: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      setTimeout(() => setCopiedKey(prev => (prev === key ? null : prev)), 2000);
    } catch {
      /* clipboard unavailable: text stays selectable */
    }
  }

  function toggleMap(setter: React.Dispatch<React.SetStateAction<Record<string, boolean>>>, key: string) {
    setter(prev => ({ ...prev, [key]: !prev[key] }));
  }

  const chipClass = (key: string) => `chip-button ${copiedKey === key ? 'chip-copied' : ''}`;

  return (
    <section
      className={`term-lookup knowledge-lookup${embedded ? ' inspector-section' : ''}`}
      data-testid="knowledge-lookup"
      data-open={shown ? 'true' : 'false'}
      aria-labelledby={titleId}
      onKeyDown={handleKeyDown}
    >
      <div className="lookup-heading">
        <h2 id={titleId} tabIndex={-1}>{k.title}</h2>
        {!quick && !embedded && (
          <button
            type="button"
            className="text-button"
            data-testid="knowledge-lookup-toggle"
            aria-expanded={open}
            aria-controls={bodyId}
            onClick={() => setOpen(value => !value)}
          >
            {open ? k.hidePanel : k.showPanel}
          </button>
        )}
      </div>

      <div id={bodyId} hidden={!shown}>
        <p className="track-note" data-testid="knowledge-lookup-note">{k.subtitle}</p>
        <form onSubmit={submit}>
          <label htmlFor={inputId} className="visually-hidden">{k.label}</label>
          <div className="input-row">
            <div className="input-wrap">
              <input
                ref={inputRef}
                id={inputId}
                data-testid="knowledge-query-input"
                value={query}
                onChange={e => change(e.target.value)}
                placeholder={k.placeholder}
                autoComplete="off"
                disabled={state.kind === 'loading'}
              />
              {query && (
                <button
                  type="button"
                  className="clear-input"
                  data-testid="knowledge-clear"
                  aria-label={k.clearQuery}
                  onClick={clearQuery}
                >
                  ✕
                </button>
              )}
            </div>
            <button type="submit" data-testid="knowledge-submit" disabled={!canSubmit}>
              {state.kind === 'loading' ? k.buttonLoading : k.buttonIdle}
            </button>
          </div>
          <p className="field-hint">{k.hint}</p>
        </form>

        {state.kind === 'idle' && <p className="lookup-empty">{k.emptyBody}</p>}

        {state.kind === 'loading' && (
          <p className="lookup-empty" role="status">{k.loading}</p>
        )}

        {state.kind === 'error' && (
          <div className="error-panel" role="alert" data-testid="knowledge-error">
            {state.error.reason === 'knowledge_unavailable' && <p><strong>{k.unavailableTitle}</strong></p>}
            <p>{(m.tMsg as Record<string, string>)[state.error.reason] ?? m.translation.failureFallback}</p>
            {state.error.retry_after_seconds !== undefined && (
              <p>
                {fill(
                  state.error.retry_after_seconds >= 3600 ? m.translation.retryHours : m.translation.retrySeconds,
                  {
                    n: state.error.retry_after_seconds >= 3600
                      ? Math.ceil(state.error.retry_after_seconds / 3600)
                      : Math.ceil(state.error.retry_after_seconds),
                  },
                )}
              </p>
            )}
            {state.error.request_id && <RequestId value={state.error.request_id} />}
            <div className="actions">
              <button
                type="button"
                className="secondary-button"
                data-testid="knowledge-retry"
                disabled={!state.submittedQuery}
                onClick={() => {
                  updatePersisted({ query: state.submittedQuery });
                  void runLookup(state.submittedQuery);
                }}
              >
                {k.retry}
              </button>
            </div>
          </div>
        )}

        {state.kind === 'success' && (
          <div className="terms-results" aria-live="polite" data-testid="knowledge-results">
            <p className="result-summary" data-testid="knowledge-summary">
              {fill(k.hitsFound, { n: state.data.hits.length })}
            </p>

            {state.data.hits.length === 0 && (
              <p className="lookup-empty">{emptyNote}</p>
            )}

            {state.data.hits.map((hit, i) => {
              const hitKey = `${hit.entity_id}:${i}`;
              const glossInfo = hit.context_gloss ? previewGloss(hit.context_gloss) : null;
              const glossOpen = Boolean(expandedGloss[hitKey]);
              const glossId = `${baseId}-gloss-${i}`;
              const contexts = hit.contexts ?? [];
              const contextsOpen = Boolean(expandedContexts[hitKey]);
              const contextsId = `${baseId}-contexts-${i}`;
              const relations = hit.relations ?? [];
              const relationsOpen = Boolean(expandedRelations[hitKey]);
              const relationsId = `${baseId}-relations-${i}`;

              return (
                <article className="term-result" key={hitKey} data-testid="knowledge-hit">
                  <div className="term-pair">
                    <strong>{hit.zh}</strong>
                    <span>{hit.en}</span>
                  </div>
                  <p className="my-terms-meta">
                    <span className="my-terms-badge">{k.lockNote}</span>
                  </p>
                  <dl>
                    {hit.source_surface && (
                      <div>
                        <dt>{k.sourceSurface}</dt>
                        <dd>{hit.source_surface}</dd>
                      </div>
                    )}
                    <div>
                      <dt>{k.entityType}</dt>
                      <dd>{categoryLabel(lang, hit.entity_type)}</dd>
                    </div>
                    <div>
                      <dt>{k.trustTier}</dt>
                      <dd>{k.trustTiers[hit.trust_tier] ?? hit.trust_tier}</dd>
                    </div>
                    <div>
                      <dt>{k.channel}</dt>
                      <dd>{k.channels[hit.retrieval_channel] ?? hit.retrieval_channel}</dd>
                    </div>
                    <div>
                      <dt>{k.entityId}</dt>
                      <dd>{hit.entity_id}</dd>
                    </div>
                    {(hit.source_file || hit.source_id) && (
                      <div>
                        <dt>{k.sourceLocation}</dt>
                        <dd>{[hit.source_file, hit.source_id].filter(Boolean).join(' · ')}</dd>
                      </div>
                    )}
                  </dl>

                  {glossInfo && (
                    <div className="finding-basis" data-testid="knowledge-gloss">
                      <p id={glossId}>
                        <strong>{k.glossHeading}{joiner}</strong>
                        {glossInfo.clipped && !glossOpen ? glossInfo.text : hit.context_gloss}
                      </p>
                      {glossInfo.clipped && (
                        <button
                          type="button"
                          className="text-button"
                          aria-expanded={glossOpen}
                          aria-controls={glossId}
                          onClick={() => toggleMap(setExpandedGloss, hitKey)}
                        >
                          {glossOpen ? k.glossHide : k.glossShow}
                        </button>
                      )}
                    </div>
                  )}

                  {hit.match_reason && (
                    <div className="finding-basis" data-testid="knowledge-match-reason">
                      <p>
                        <strong>{k.matchReasonHeading}{joiner}</strong>
                        {k.evidenceKinds[hit.match_reason.evidence_kind] ?? hit.match_reason.evidence_kind}
                        {' · '}
                        {k.matchAllChannels}{joiner}{hit.match_reason.channels.map(ch => k.channels[ch] ?? ch).join(', ')}
                      </p>
                      {hit.match_reason.matched_spans.length > 0 && (
                        <p>
                          {k.matchSpans}{joiner}{hit.match_reason.matched_spans
                            .map(span => fill(k.matchSpanItem, { start: span.start, end: span.end }))
                            .join(', ')}
                        </p>
                      )}
                      <p>
                        {k.matchGraphBoosted}{joiner}{hit.match_reason.graph_boosted
                          ? fill(k.matchGraphYes, { anchors: hit.match_reason.anchor_entity_ids.join(', ') })
                          : k.matchGraphNo}
                      </p>
                    </div>
                  )}

                  {contexts.length > 0 && (
                    <div className="finding-basis" data-testid="knowledge-contexts">
                      <button
                        type="button"
                        className="text-button"
                        aria-expanded={contextsOpen}
                        aria-controls={contextsId}
                        onClick={() => toggleMap(setExpandedContexts, hitKey)}
                      >
                        {fill(contextsOpen ? k.contextsHide : k.contextsShow, { n: contexts.length })}
                      </button>
                      <div id={contextsId} hidden={!contextsOpen}>
                        {contexts.map((ctx, ci) => (
                          <div key={`${hitKey}-ctx-${ci}`} className="choice-record">
                            <p>
                              <strong>{ctx.context_kind}</strong>
                              {' · '}
                              {fill(k.contextSource, { file: ctx.source_file, key: ctx.text_key })}
                              {ctx.truncated ? ` · ${k.contextsTruncated}` : ''}
                            </p>
                            {ctx.zh_text && <p>{ctx.zh_text}</p>}
                            {ctx.en_text && <p>{ctx.en_text}</p>}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}

                  {relations.length > 0 && (
                    <div className="finding-basis" data-testid="knowledge-relations">
                      <button
                        type="button"
                        className="text-button"
                        aria-expanded={relationsOpen}
                        aria-controls={relationsId}
                        onClick={() => toggleMap(setExpandedRelations, hitKey)}
                      >
                        {fill(relationsOpen ? k.relationsHide : k.relationsShow, { n: relations.length })}
                      </button>
                      <ul id={relationsId} hidden={!relationsOpen}>
                        {relations.map((rel, ri) => (
                          <li key={`${hitKey}-rel-${ri}`}>
                            <p>
                              <strong>{k.relationDirections[rel.direction] ?? rel.direction}</strong>
                              {' · '}
                              {rel.relation_type}
                              {joiner}
                              {rel.related_zh}
                              {rel.related_en ? ` (${rel.related_en})` : ''}
                              {` [${rel.related_entity_id}]`}
                            </p>
                            <p>{fill(k.relationEvidence, { file: rel.source_file, key: rel.evidence_key })}</p>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}

                  <div className="term-actions">
                    <button
                      type="button"
                      className={chipClass(`${hitKey}-zh`)}
                      onClick={() => void copyText(`${hitKey}-zh`, hit.zh)}
                    >
                      {copiedKey === `${hitKey}-zh` ? k.copied : k.copyZh}
                    </button>
                    <button
                      type="button"
                      className={chipClass(`${hitKey}-en`)}
                      onClick={() => void copyText(`${hitKey}-en`, hit.en)}
                    >
                      {copiedKey === `${hitKey}-en` ? k.copied : k.copyEn}
                    </button>
                    <button
                      type="button"
                      className={chipClass(`${hitKey}-pair`)}
                      onClick={() => void copyText(`${hitKey}-pair`, `${hit.zh} (${hit.en})`)}
                    >
                      {copiedKey === `${hitKey}-pair` ? k.copied : k.copyPair}
                    </button>
                  </div>
                </article>
              );
            })}

            <div className="finding-basis" data-testid="knowledge-provenance">
              <p><strong>{k.provenanceHeading}</strong></p>
              {!state.data.source_provenance && <p>{k.provenanceMissing}</p>}
              <dl>
                <div className="provenance-row">
                  <dt>{k.provenanceKnowledgeRev}</dt>
                  <dd>{state.data.knowledge_revision}</dd>
                </div>
                {state.data.source_provenance && (
                  <>
                    <div className="provenance-row">
                      <dt>{k.provenanceGame}</dt>
                      <dd>{state.data.source_provenance.source_game_version ?? k.provenanceNotProvided}</dd>
                    </div>
                    <div className="provenance-row">
                      <dt>{k.provenanceResource}</dt>
                      <dd>{state.data.source_provenance.source_resource_version ?? k.provenanceNotProvided}</dd>
                    </div>
                    <div className="provenance-row">
                      <dt>{k.provenanceChangelist}</dt>
                      <dd>{state.data.source_provenance.source_changelist ?? k.provenanceNotProvided}</dd>
                    </div>
                    <div className="provenance-row">
                      <dt>{k.provenanceCommit}</dt>
                      <dd>{state.data.source_provenance.source_commit ?? k.provenanceNotProvided}</dd>
                    </div>
                    <div className="provenance-row">
                      <dt>{k.provenanceProfile}</dt>
                      <dd>{state.data.source_provenance.source_profile ?? k.provenanceNotProvided}</dd>
                    </div>
                    <div className="provenance-row">
                      <dt>{k.provenanceTermsRev}</dt>
                      <dd>{state.data.source_provenance.terms_db_revision}</dd>
                    </div>
                  </>
                )}
              </dl>
            </div>

            <RequestId value={state.data.request_id} />
          </div>
        )}
      </div>
    </section>
  );
}
