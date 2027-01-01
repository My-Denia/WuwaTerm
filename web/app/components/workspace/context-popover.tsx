'use client';

import { memo, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { projection } from '../../../lib/draft-ownership';
import { offsets, spanAt } from '../../../lib/text-offsets.js';
import {
  extractContextExcerpt,
  isAdoptedPair,
  normMatch,
  resolveInspectDirection,
} from '../../../lib/content-intent';
import { categoryLabel, entityTypeLabel } from '../../../lib/dictionary-labels';
import type { InspectDisplay } from '../../../lib/inspect-contract';
import { fetchContextInspect } from './context-inspect';
import { fill, msg } from '../../../lib/messages';
import { useRuntimeStore } from '../../../lib/runtime-provider';
import type { PromoteResult, TermbaseDirection, TermbaseEntry, TermbaseKind } from '../../../lib/termbase';
import type { TmEntry } from '../../../lib/translation-memory';
import type { UiLanguage } from '../../../lib/ui-language';
import { findScalarSpans } from '../../../lib/text-surface-helpers';
import { referenceHeading } from '../prompt-references-panel';
import type { selectionReferences } from '../../../lib/tm-segment';
import { CorrectionRow } from './workspace-excerpt';
import type { Draft, Span } from '../../../lib/workbench-model';
import type { EditorAnchorRect } from '../editor-surface';

export type ContextInspectTrigger = {
  key: number;
  draft: Draft;
  surface: string;
  side: 'source' | 'target';
  span: Span | null;
  targetSpan?: Span;
  anchorRect: EditorAnchorRect | null;
};

type FetchState =
  | { kind: 'loading' }
  | { kind: 'ready'; data: InspectDisplay; usedFallback: boolean; dictionaryUnavailable: boolean }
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
  supplied: ReturnType<typeof selectionReferences>;
  stale: boolean;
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

export function ContextPopover({
  lang,
  trigger,
  supplied,
  stale,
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

  const { source, target } = trigger.draft;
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
  // Mount corrections on first use. Looking back at the evidence keeps both scroll positions, picks and wording.
  const [applyOpen, setApplyOpen] = useState<boolean | null>(null);
  const opener = useRef<HTMLElement | null>(null);
  function restoreFocus() {
    if (opener.current?.isConnected && popoverRef.current?.contains(document.activeElement)) {
      opener.current.focus({ preventScroll: true });
    }
  }
  const dismiss = useEffectEvent(onClose);
  // Move keyboard focus into the popover on open; dismiss on Escape or outside click.
  useEffect(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement && !popoverRef.current?.contains(active)) opener.current = active;
    closeBtnRef.current?.focus({ preventScroll: true });
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.isComposing) {
        event.preventDefault();
        restoreFocus();
        dismiss();
      }
    };
    const onPointerDown = (event: MouseEvent) => {
      if (!(event.target instanceof Node)) return;
      if (popoverRef.current?.contains(event.target)) return;
      dismiss();
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('mousedown', onPointerDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('mousedown', onPointerDown);
    };
  }, []);

  // Ignore late results when the selection changes or the popover closes.
  useEffect(() => {
    if (!surface) return;
    const abort = new AbortController();
    let active = true;

    const load = async () => {
      try {
        const result = await fetchContextInspect({
          surface, inspectDirection, initialContextExcerpt, knowledgeInspectOn, knowledgeQueryOn, signal: abort.signal,
        });
        if (!active || abort.signal.aborted) return;
        if (result.ok) {
          setState({
            kind: 'ready',
            data: result.data,
            usedFallback: result.usedFallback,
            dictionaryUnavailable: result.dictionaryUnavailable,
          });
        } else {
          setState({
            kind: 'error',
            message: (result.reason && (m.tMsg as Record<string, string>)[result.reason]) || c.errorFallback,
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
    const fromSource = trigger.side === 'source';
    const matchingTermbase = termbaseEntries.filter(e => e.direction === direction &&
      normMatch(fromSource || e.kind === 'do_not_translate' ? e.source : e.target) === norm);
    const matchingTm = tmEntries.filter(e => e.direction === direction &&
      normMatch(fromSource ? e.source_text : e.target_text) === norm);
    return { termbase: matchingTermbase, tm: matchingTm };
  }, [surface, termbaseEntries, tmEntries, trigger.side, direction]);

  const hasUserConfirmed = localMatches.termbase.length > 0 || localMatches.tm.length > 0;

  const badgeState: FourStateBadge = useMemo(() => {
    if (state.kind !== 'ready') return 'unrecorded_model';
    const { provenance } = state.data;
    if (provenance === 'official_confirmed') return provenance;
    if (hasUserConfirmed) return 'user_confirmed';
    return provenance ?? (state.dictionaryUnavailable ? 'dictionary_unavailable' : 'unverified_kb_down');
  }, [state, hasUserConfirmed]);

  // Evidence can arrive while the reader is already typing a correction.
  // Never substitute a whole memory or the first search result.
  const official = state.kind === 'ready' ? state.data.official : null;
  // Search relations can combine namesakes. Only the skill card itself
  // links its bilingual name to the actors that use it.
  const owners = state.kind === 'ready' && official?.category === 'skill'
    ? new Set(state.data.dossiers
      .filter(d => d.entity_type === 'combat_skill' && d.zh === official.zh && d.en === official.en)
      .flatMap(d => d.relations ?? [])
      .filter(r => r.relation_type === 'skill_of')
      .map(r => [r.label_zh, r.label_en].filter(Boolean).join(' · ')).filter(Boolean))
    : null;
  const original = official ? (direction === 'en' ? official.zh : official.en) : '';
  const rendering = official ? (direction === 'en' ? official.en : official.zh) : '';
  // A shared source spelling can have different renderings. Keep the
  // reader's choice local to this edit, even when a personal term exists.
  const alternatives = new Map<string, string>();
  if (applyOpen !== null && trigger.side === 'source') {
    const name = normMatch(surface);
    if (state.kind === 'ready') {
      for (const d of state.data.dossiers) {
        if (d[direction] && normMatch(direction === 'en' ? d.zh : d.en) === name) {
          alternatives.set(d[direction], entityTypeLabel(lang, d.entity_type));
        }
      }
    }
    for (const term of localMatches.termbase) {
      alternatives.set(term.kind === 'do_not_translate' ? term.source : term.target, m.termbase.title);
    }
    alternatives.delete(rendering);
  }
  const sourceTerm = trigger.side === 'source' ? surface : original || surface;
  const targetTerm = trigger.side === 'target' ? surface : rendering || surface;
  const sourceOccurrences = useMemo(() => findScalarSpans(source, sourceTerm), [source, sourceTerm]);
  const targetOccurrences = useMemo(() => findScalarSpans(target, targetTerm), [target, targetTerm]);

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

  function sourceDetails(key: string, value: string) {
    if (!value) return null;
    return <details className="context-meta-line">
      <summary>{c.sourceDetails}</summary>
      <code>{value}</code>{' '}
      <button type="button" className={`chip-button${copiedKey === key ? ' chip-copied' : ''}`} onClick={() => void copyValue(key, value)}>
        {copiedKey === key ? c.copied : c.copySource}
      </button>
    </details>;
  }

  function termPair(zh: string, en: string): Pick<TermbaseEntry, 'source' | 'target' | 'direction'> {
    return direction === 'en'
      ? { source: zh, target: en, direction }
      : { source: en, target: zh, direction };
  }

  function adoptionButton(zh: string, en: string) {
    const adopted = isAdoptedPair(termbaseEntries, termPair(zh, en));
    return (
      <button
        type="button"
        className="chip-button"
        data-testid="context-adopt-candidate"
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
          {!!target.trim() && <button type="button" className="secondary-button context-edit"
            data-testid="context-apply-toggle" aria-expanded={!!applyOpen} onClick={() => setApplyOpen(!applyOpen)}>
            {applyOpen ? c.applyInDocHide : c.applyInDocToggle}
          </button>}
          <button
            ref={closeBtnRef}
            type="button"
            className="context-popover-close"
            data-testid="context-popover-close"
            aria-label={c.close}
            onClick={event => {
              if (event.detail === 0) restoreFocus();
              onClose();
            }}
          >
            ✕
          </button>
        </div>

        {applyOpen !== null && (
          <TargetCorrection hidden={!applyOpen} supplied={supplied} lang={lang} trigger={trigger} stale={stale} rendering={rendering}
            alternatives={alternatives} targetTerm={targetTerm} hits={targetOccurrences}
            onApplyTargetSpans={onApplyTargetSpans} onJumpTo={onJumpTo} />
        )}
        <div className="context-popover-body" hidden={!!applyOpen}>
          {supplied && <section className="context-supplied" data-testid="context-supplied">
            <strong>{c.supplied}</strong>
            {supplied.items.map((item, i) => (
              <p key={i}>
                <span>{referenceHeading(m.promptRefs, item.kind)}</span>
                <bdi>{item.zh}</bdi> · <bdi>{item.en}</bdi>
              </p>
            ))}
            <small>{c.adoptionUnknown}</small>
          </section>}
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
                    {owners && owners.size > 0 && <div className="localized-term-row"><dt>{c.skillOwners}</dt><dd>{[...owners].join(' / ')}</dd></div>}
                    {official?.ja && <div className="localized-term-row"><dt>日本語</dt><dd>{official.ja}</dd></div>}
                    {official?.ko && <div className="localized-term-row"><dt>한국어</dt><dd>{official.ko}</dd></div>}
                  </dl>
                  <p className="context-meta-line">
                    {c.categoryLabel}: {categoryLabel(lang, state.data.official.category)}
                    {state.data.official.dictionary?.source_game_version
                      ? ` · ${c.versionLabel}: ${state.data.official.dictionary?.source_game_version}`
                      : ''}
                  </p>
                  <div className="term-actions">
                    <button
                      type="button"
                      className={`chip-button${copiedKey === 'official-render' ? ' chip-copied' : ''}`}
                      onClick={() => void copyValue(
                        'official-render',
                        rendering,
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
                          {adoptionButton(d.zh, d.en)}
                        </div>
                      )}
                    </article>
                  ))}
                </section>
              )}

              {state.data.senses.length > 0 && (
                <details className="context-section" data-testid="context-senses-section">
                  <summary>{c.sensesHeading} · {[...new Set(state.data.senses.map(s => s.en_norm))].join(' / ')}</summary>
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
                      </li>
                    ))}
                  </ul>
                </details>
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
                <details className="context-section" data-testid="context-relations-section">
                  <summary>{fill(c.relationsHeading, { n: state.data.relations.length })}</summary>
                  <ul className="context-compact-list">
                    {state.data.relations.map((r, idx) => (
                      <li key={`${r.related_entity_id}:${r.relation_type}:${idx}`}>
                        <span className="context-rel-type">{r.relation_type}</span>{' '}
                        <strong>{r.related_zh}</strong>
                        {r.related_en ? ` (${r.related_en})` : ''}
                        {sourceDetails(`relation-${idx}`, r.source_file)}
                      </li>
                    ))}
                  </ul>
                </details>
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
                      {sourceDetails(`example-${ex.text_key}`, ex.text_key)}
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
                {stale ? <p role="status">{c.applyStale}</p> : sourceOccurrences.length === 0 && targetOccurrences.length === 0 ? (
                  <p className="context-meta-line">{c.occurrencesNone}</p>
                ) : (
                  <>
                    <p className="context-meta-line">
                      {fill(c.occurrencesSummary, { from: sourceTerm, source: sourceOccurrences.length, to: targetTerm, target: targetOccurrences.length })}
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

              {!state.data.official && (
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => onPromoteToTermbase({
                    source: trigger.side === 'source' ? surface : '',
                    target: trigger.side === 'target' ? surface : '',
                    direction,
                    kind: 'preferred_term',
                  })}
                >
                  {c.addToTermbase}
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

const PAGE_SIZE = 6;

// The editor can scroll to the neighbour of a loose passage. A correction
// needs its actual owner. A link applies to the whole unit, never to a word.
const SourcePassage = memo(function SourcePassage({ draft, start, end, label }: {
  draft: Draft; start: number; end: number; label: string;
}) {
  const [open, setOpen] = useState(false);
  const pair = useMemo(() => projection(draft).session.reading('target', start), [draft, start]);
  if (!pair || start < pair[0][0] || end > pair[0][1]) return null;
  const source = pair[1];
  const long = source[1] - source[0] > 84;
  const text = !long || open ? spanAt(offsets(draft.source), source).text : null;
  return long
    ? <details className="context-original" onToggle={e => setOpen(e.currentTarget.open)}><summary>{label}</summary>{text}</details>
    : <p className="context-original">{label} · {text}</p>;
});

function TargetCorrection({
  hidden, lang, trigger, supplied, stale, rendering, alternatives, targetTerm, hits, onApplyTargetSpans, onJumpTo,
}: Pick<Props, 'lang' | 'trigger' | 'supplied' | 'stale' | 'onApplyTargetSpans' | 'onJumpTo'> & {
  hidden: boolean; rendering: string; alternatives: ReadonlyMap<string, string>; targetTerm: string; hits: readonly Span[];
}) {
  const c = msg(lang).contextInspect;
  const target = trigger.draft.target;
  const origin = trigger.side === 'target' ? trigger.span : trigger.targetSpan;
  const cue = !origin && supplied?.query ? supplied : null;
  const [query, setQuery] = useState(origin?.text.trim() ?? cue?.query ?? '');
  const [replacement, setReplacement] = useState(alternatives.size || rendering === query ? '' : rendering);
  const [picks, setPicks] = useState<Set<number> | null>(null);
  const [page, setPage] = useState<number | null>(null);
  const [result, setResult] = useState<number | null>(null);
  const search = query.trim();
  const matches = useMemo(() => search === targetTerm ? hits : findScalarSpans(target, search),
    [search, targetTerm, hits, target]);
  const prompted = !!cue && search === cue.query;
  const anchor = prompted ? cue.target : search === origin?.text.trim() ? origin : null;
  const focus = useMemo(() => anchor
    ? matches.findIndex(hit => hit.start >= anchor.start && hit.end <= anchor.end)
    : matches.length === 1 ? 0 : -1, [anchor, matches]);
  const start = page ?? Math.floor(Math.max(focus, 0) / PAGE_SIZE) * PAGE_SIZE;
  const end = Math.min(start + PAGE_SIZE, matches.length);
  const selected = picks ?? new Set(focus < 0 || prompted ? [] : [focus]);
  const checked = Array.from(selected, index => matches[index]!).filter(hit => hit.text !== replacement);
  const all = selected.size === matches.length;
  const active = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (page === null) active.current?.scrollIntoView({ block: 'nearest' });
  }, [focus, page]);

  function apply() {
    if (stale || !replacement.trim() || !checked.length) return;
    const outcome = onApplyTargetSpans(checked, replacement);
    setResult(outcome.appliedCount);
    if (outcome.firstSpan) onJumpTo('target', outcome.firstSpan);
  }

  if (stale || result !== null) return (
    <div className="context-popover-body" hidden={hidden} role="status" data-testid="context-apply-done">
      {result ? fill(c.applyDone, { n: result }) : c.applyStale}
    </div>
  );

  return <div className="context-popover-body context-apply-preview" hidden={hidden} data-testid="context-apply-preview">
    <div className="context-edit-fields">
      <label>{c.applySearchLabel}
        <input type="text" value={query} onChange={e => {
          setQuery(e.target.value);
          setPage(null);
          setPicks(null);
        }} />
      </label>
      <label>{c.applyReplacementLabel}
        <input type="text" value={replacement} onChange={e => setReplacement(e.target.value)} />
      </label>
    </div>
    {prompted && !picks && <p className="context-meta-line">{c.chooseMatch}</p>}
    <div className="term-actions context-offers">
      {!!rendering && rendering !== replacement && rendering !== query &&
        <button type="button" className="text-button" onClick={() => setReplacement(rendering)}>
          {fill(c.applyOfficial, { term: rendering })}
        </button>}
      {[...alternatives].map(([word, origin]) => word !== query && word !== replacement &&
        <button key={word} type="button" className="chip-button" onClick={() => setReplacement(word)}>
          {origin} · <bdi>{word}</bdi>
        </button>)}
    </div>
    {!matches.length ? <p className="context-meta-line">{search ? c.applyPreviewEmpty : c.applySearchHint}</p> : <>
      <div className="context-edit-range">
        <span aria-live="polite">{fill(c.applyPreviewSummary, { start: start + 1, end, n: matches.length })}</span>
        {matches.length > 1 && <button type="button" className="text-button"
          onClick={() => setPicks(new Set(all ? [] : matches.keys()))}>{all ? c.applyClear : c.applyAll}</button>}
      </div>
      <div key={start} className="context-apply-list">
        {matches.slice(start, end).map((hit, offset) => {
          const index = start + offset;
          return <div className="context-apply-item" key={hit.start}
            ref={index === focus ? active : null} aria-current={index === focus || undefined}>
            <CorrectionRow text={target} hit={hit} label={index + 1}
              checked={selected.has(index)} replacement={replacement} onChange={include => {
                const next = new Set(selected);
                if (include) next.add(index);
                else next.delete(index);
                setPicks(next);
              }} />
            <SourcePassage draft={trigger.draft} start={hit.start} end={hit.end} label={msg(lang).review.sourceLabel} />
          </div>;
        })}
      </div>
      <div className="context-edit-pager">
        {matches.length > PAGE_SIZE && <button type="button" className="text-button" disabled={!start}
          onClick={() => setPage(start - PAGE_SIZE)}>{c.applyPrev}</button>}
        <button type="button" className="primary-button context-apply-confirm" data-testid="context-apply-confirm"
          disabled={!checked.length || !replacement.trim()} onClick={apply}>
          {fill(c.applyConfirm, { n: checked.length })}
        </button>
        {matches.length > PAGE_SIZE && <button type="button" className="text-button" disabled={end === matches.length}
          onClick={() => setPage(end)}>{c.applyNext}</button>}
      </div>
    </>}
  </div>;
}
