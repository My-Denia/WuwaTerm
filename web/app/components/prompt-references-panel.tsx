'use client';

import { useId, useState } from 'react';
import { categoryLabel, entityTypeLabel, labelJoiner } from '../../lib/dictionary-labels';
import { fill, msg } from '../../lib/messages';
import type {
  PromptReferenceCall,
  PromptReferenceEntryKind,
  PromptReferenceItem,
  PromptReferenceRecord,
  PromptReferencesData,
  TranslationRetrievalMode,
} from '../../lib/workbench-model';
import { RequestId } from './request-feedback';
import { useUiLanguage } from './ui-language-context';

const ITEM_GROUPS: ReadonlyArray<PromptReferenceItem['kind']> = [
  'locked_term',
  'dictionary_reference',
  'domain_knowledge',
  'user_glossary',
  'memory_reference',
];

function noModelReason(
  entryKind: PromptReferenceEntryKind,
  translationKind: PromptReferenceRecord['translationKind'],
  m: ReturnType<typeof msg>,
): string {
  const p = m.promptRefs;
  if (entryKind === 'tm_reuse' || translationKind === 'tm') {
    return p.noModelCalledTm;
  }
  if (translationKind === 'exact' || translationKind === 'fuzzy' || translationKind === 'noop') {
    const kindLabel = translationKind === 'exact'
      ? m.translation.kindExact
      : translationKind === 'fuzzy'
        ? m.translation.kindFuzzy
        : m.translation.kindNoop;
    return fill(p.noModelCalledDict, { kind: kindLabel });
  }
  return p.noModelCalledDefault;
}

function isRetrievalMode(value: string): value is TranslationRetrievalMode {
  return value === 'auto' || value === 'lexical' || value === 'off';
}

export function PromptReferencesPanel({
  enabled,
  record,
  stale,
  onClear,
  compact = false,
  idPrefix,
}: {
  enabled: boolean;
  record: PromptReferenceRecord | null;
  stale: boolean;
  onClear?: () => void;
  compact?: boolean;
  idPrefix?: string;
}) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const p = m.promptRefs;
  const k = m.knowledge;
  const reactId = useId();
  const [open, setOpen] = useState(false);

  if (!enabled || !record) return null;

  const prefix = idPrefix ?? `prompt-references-${reactId}`;
  const bodyId = `${prefix}-body`;
  const references: PromptReferencesData | null = record.references;
  const calls: PromptReferenceCall[] = references?.calls ?? [];
  const items: PromptReferenceItem[] = references?.items ?? [];
  const explicitNonModel = record.entryKind === 'tm_reuse'
    || record.translationKind === 'tm'
    || record.translationKind === 'exact'
    || record.translationKind === 'fuzzy'
    || record.translationKind === 'noop';
  const noModelCalled = (references !== null && calls.length === 0)
    || (references === null && explicitNonModel);
  if (references === null && !noModelCalled) return null;

  const summaryText = noModelCalled
    ? p.summaryNoModel
    : fill(p.summaryCounts, { calls: calls.length, items: items.length });

  const scopeLabel = record.scope === 'segment' && record.segmentIndex !== null
    ? fill(p.scopeSegment, { n: record.segmentIndex + 1 })
    : p.scopeDocument;

  const grouped: Record<PromptReferenceItem['kind'], PromptReferenceItem[]> = {
    locked_term: [],
    dictionary_reference: [],
    domain_knowledge: [],
    user_glossary: [],
    memory_reference: [],
  };
  for (const item of items) {
    grouped[item.kind].push(item);
  }

  const groupHeading = (kind: PromptReferenceItem['kind']) => {
    if (kind === 'locked_term') return p.groupLocked;
    if (kind === 'dictionary_reference') return p.groupDictionary;
    if (kind === 'domain_knowledge') return p.groupKnowledge;
    if (kind === 'user_glossary') return p.groupUserGlossary;
    return p.groupMemoryReference;
  };

  const itemCategoryLabel = (item: PromptReferenceItem) => {
    if (!item.category) return null;
    if (item.kind === 'user_glossary') return m.termbase.kinds[item.category] ?? item.category;
    if (item.kind === 'memory_reference') return p.memoryMatchKinds[item.category] ?? item.category;
    return categoryLabel(lang, item.category);
  };

  return (
    <section
      className={`alignment-panel prompt-references-panel${compact ? ' prompt-references-compact' : ''}`}
      data-testid="prompt-references-panel"
      data-stale={stale ? 'true' : 'false'}
      data-open={open ? 'true' : 'false'}
      aria-labelledby={`${prefix}-title`}
    >
      <div className="lookup-heading">
        <div>
          <h3 id={`${prefix}-title`}>{p.panelTitle}</h3>
          <p className="field-hint">
            {scopeLabel}
            {' · '}
            {summaryText}
          </p>
        </div>
        <div className="finding-actions">
          {stale && (
            <span className="verdict-badge verdict-needs_review" data-testid="prompt-references-stale-badge">
              {p.staleBadge}
            </span>
          )}
          <button
            type="button"
            className="text-button"
            data-testid="prompt-references-toggle"
            aria-expanded={open}
            aria-controls={bodyId}
            onClick={() => setOpen(value => !value)}
          >
            {open ? p.hide : p.show}
          </button>
          {onClear && (
            <button
              type="button"
              className="text-button"
              data-testid="prompt-references-clear"
              onClick={onClear}
            >
              {p.clearButton}
            </button>
          )}
        </div>
      </div>

      <div id={bodyId} hidden={!open} data-testid="prompt-references-body">
        {stale && (
          <div className="notice-state" role="status" data-testid="prompt-references-stale-banner">
            <p>{p.staleBanner}</p>
          </div>
        )}

        <div className="finding-basis" data-testid="prompt-references-related-boundary">
          <h4>{p.relatedKnowledgeHeading}</h4>
          <p className="track-note">{p.relatedKnowledgeNote}</p>
        </div>

        <div className="finding-basis" data-testid="prompt-references-included">
          <h4>{p.promptIncludedHeading}</h4>
          <p className="track-note">{p.promptIncludedNote}</p>

          {noModelCalled || references === null ? (
            <div className="lookup-empty" data-testid="prompt-references-no-model">
              <p><strong>{p.noModelCalledTitle}</strong></p>
              <p>{noModelReason(record.entryKind, record.translationKind, m)}</p>
            </div>
          ) : (
            <>
              {references.truncated && (
                <div className="notice-state" role="status" data-testid="prompt-references-truncated">
                  <p>{p.truncatedWarning}</p>
                </div>
              )}

              {calls.length > 1 && (
                <div className="notice-state" role="note" data-testid="prompt-references-multi-call">
                  <p>{fill(p.multiCallNotice, { n: calls.length })}</p>
                </div>
              )}

              <div className="finding-basis" data-testid="prompt-references-calls">
                <h5>{p.callsHeading}</h5>
                <ul>
                  {calls.map((call: PromptReferenceCall) => (
                    <li key={call.index} className="choice-record">
                      <p>
                        <strong>{fill(p.callLabel, { index: call.index + 1 })}</strong>
                        {' · '}
                        {p.attemptKinds[call.attempt_kind] ?? call.attempt_kind}
                        {' · '}
                        {p.outcomes[call.outcome] ?? call.outcome}
                      </p>
                      <p>
                        {call.knowledge_revision
                          ? fill(p.callKnowledgeRevision, { rev: call.knowledge_revision })
                          : p.callNoKnowledgeRevision}
                      </p>
                    </li>
                  ))}
                </ul>
              </div>

              {references.knowledge_revisions.length > 0 && (
                <div className="finding-basis" data-testid="prompt-references-revisions">
                  <p>
                    <strong>{p.knowledgeRevisionsHeading}{labelJoiner(lang)}</strong>
                    {references.knowledge_revisions.join(', ')}
                  </p>
                </div>
              )}

              {ITEM_GROUPS.map(groupKind => {
                const groupItems = grouped[groupKind];
                return (
                  <div
                    key={groupKind}
                    className="finding-basis"
                    data-testid={`prompt-references-group-${groupKind}`}
                  >
                    <h5>
                      {groupHeading(groupKind)} ({groupItems.length})
                    </h5>
                    {groupItems.length === 0 ? (
                      <p className="lookup-empty">{p.groupEmpty}</p>
                    ) : (
                      groupItems.map((item, idx) => (
                        <article
                          key={`${groupKind}-${item.entity_id ?? item.source}-${idx}`}
                          className="term-result"
                          data-testid="prompt-reference-item"
                        >
                          <div className="term-pair">
                            <strong>{item.zh}</strong>
                            <span>{item.en}</span>
                          </div>
                          <p className="my-terms-meta">
                            {item.source}
                            {(() => {
                              const label = itemCategoryLabel(item);
                              return label ? ` · ${fill(p.itemCategory, { category: label })}` : '';
                            })()}
                            {item.entity_type ? ` · ${fill(p.itemEntityType, { type: entityTypeLabel(lang, item.entity_type) })}` : ''}
                            {item.trust_tier ? ` · ${fill(p.itemTrustTier, { tier: k.trustTiers[item.trust_tier] ?? item.trust_tier })}` : ''}
                            {item.retrieval_channel ? ` · ${fill(p.itemChannel, { channel: k.channels[item.retrieval_channel] ?? item.retrieval_channel })}` : ''}
                            {` · ${fill(p.itemCalls, { calls: item.call_indexes.map(ci => `#${ci + 1}`).join(', ') })}`}
                          </p>
                          {item.gloss && <p className="track-note">{item.gloss}</p>}
                        </article>
                      ))
                    )}
                  </div>
                );
              })}
            </>
          )}
        </div>

        <div className="notice-state" role="note" data-testid="prompt-references-adoption-boundary">
          <h4>{p.adoptionBoundaryHeading}</h4>
          <p>{p.adoptionBoundaryNote}</p>
        </div>

        {record.requestId && <RequestId value={record.requestId} />}
        <p className="field-hint" data-testid="prompt-references-ephemeral-note">{p.ephemeralNote}</p>
      </div>
    </section>
  );
}

export function RetrievalModeControl({
  knowledgeOn,
  contextOn,
  mode,
  onChange,
  disabled = false,
  id,
  localOnlyNote = false,
}: {
  knowledgeOn: boolean;
  contextOn: boolean;
  mode: TranslationRetrievalMode;
  onChange: (mode: TranslationRetrievalMode) => void;
  disabled?: boolean;
  id?: string;
  localOnlyNote?: boolean;
}) {
  const { lang } = useUiLanguage();
  const p = msg(lang).promptRefs;
  const fallbackId = useId();

  if (!knowledgeOn) return null;

  const selectId = id ?? `retrieval-mode-${fallbackId}`;
  const noteId = `${selectId}-note`;
  const isDisabled = disabled || !contextOn;
  const describedBy = !contextOn || localOnlyNote ? noteId : undefined;

  return (
    <div className="retrieval-mode-control" data-testid="retrieval-mode-control">
      <label htmlFor={selectId}>{p.retrievalModeLabel}</label>
      <select
        id={selectId}
        data-testid="retrieval-mode-select"
        value={mode}
        disabled={isDisabled}
        aria-describedby={describedBy}
        onChange={event => {
          const next = event.target.value;
          if (isRetrievalMode(next)) onChange(next);
        }}
      >
        <option value="auto">{p.retrievalModes.auto}</option>
        <option value="lexical">{p.retrievalModes.lexical}</option>
        <option value="off">{p.retrievalModes.off}</option>
      </select>
      {!contextOn ? (
        <p id={noteId} className="field-hint" data-testid="retrieval-mode-disabled-reason">
          {p.retrievalModeNoContext}
        </p>
      ) : localOnlyNote ? (
        <p id={noteId} className="field-hint" data-testid="retrieval-mode-local-note">
          {p.retrievalModeLocalOnly}
        </p>
      ) : null}
    </div>
  );
}
