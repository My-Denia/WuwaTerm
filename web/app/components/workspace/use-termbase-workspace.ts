'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { TERMBASE_LIMITS } from '../../../lib/generated/termbase-contract';
import { localizedTermPair } from '../../../lib/localized-terms';
import type { TermSeed } from '../quick-term-lookup';
import { fill, msg } from '../../../lib/messages';
import {
  inferAutoTranslationDirection,
  promoteTermbaseEntry,
  type PromoteResult,
  type TermbaseDirection,
  type TermbaseEntry,
  type TermbaseKind,
} from '../../../lib/termbase';
import type { UiLanguage } from '../../../lib/ui-language';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { Span } from '../../../lib/workbench-model';
import type { TermbaseDraftSeed, TermbaseExternalFeedback } from '../my-terms';

function termbaseFingerprint(entries: readonly TermbaseEntry[]): string {
  return JSON.stringify(entries.map(e => [e.id, e.source, e.target, e.direction, e.kind, e.note]));
}

export function useTermbaseWorkspace(options: {
  doc: WorkbenchController;
  lang: UiLanguage;
  quick: boolean;
  autoDirection: boolean;
  source: string;
  direction: 'en' | 'zh';
  onOpenTermsInspector: () => void;
}) {
  const { doc, lang, quick, autoDirection, source, direction, onOpenTermsInspector } = options;
  const [termbaseEntries, setTermbaseEntries] = useState<TermbaseEntry[]>([]);
  const [termbaseSavedBaseline, setTermbaseSavedBaseline] = useState<string | null>(null);
  const [termbaseOpen, setTermbaseOpen] = useState(false);
  const [termbaseDraftSeed, setTermbaseDraftSeed] = useState<TermbaseDraftSeed | null>(null);
  const [termbaseFeedback, setTermbaseFeedback] = useState<TermbaseExternalFeedback | null>(null);
  const termbaseSeq = useRef(0);

  const markTermbaseSaved = useCallback((entries: readonly TermbaseEntry[]) => {
    setTermbaseSavedBaseline(entries.length === 0 ? null : termbaseFingerprint(entries));
  }, []);

  const termbaseDirty = useMemo(
    () => termbaseEntries.length > 0 && termbaseFingerprint(termbaseEntries) !== termbaseSavedBaseline,
    [termbaseEntries, termbaseSavedBaseline],
  );

  useEffect(() => {
    doc.setTermbaseEntries(termbaseEntries);
  }, [doc, termbaseEntries]);

  const effectiveTermbaseDirection: TermbaseDirection = quick && autoDirection ? inferAutoTranslationDirection(source) : direction;

  const emitTermbaseFeedback = useCallback((kind: 'notice' | 'error', text: string) => {
    termbaseSeq.current += 1;
    setTermbaseFeedback({ key: termbaseSeq.current, kind, text });
  }, []);

  const promoteToTermbase = useCallback((candidate: {
    source: string;
    target: string;
    direction?: TermbaseDirection;
    kind?: TermbaseKind;
    note?: string;
    replaceSameSource?: boolean;
  }): PromoteResult => {
    const m = msg(lang);
    const targetDirection = candidate.direction ?? effectiveTermbaseDirection;
    const outcome = promoteTermbaseEntry(termbaseEntries, {
      source: candidate.source,
      target: candidate.target,
      direction: targetDirection,
      kind: candidate.kind ?? 'preferred_term',
      note: candidate.note,
      replaceSameSource: candidate.replaceSameSource,
    });
    if (outcome.status === 'added') {
      setTermbaseEntries(outcome.entries);
      emitTermbaseFeedback('notice', fill(m.termbase.notices.promoted, { source: outcome.entry.source, target: outcome.entry.target }));
      return outcome;
    }
    if (outcome.status === 'updated') {
      setTermbaseEntries(outcome.entries);
      emitTermbaseFeedback('notice', fill(m.termbase.notices.promotedUpdated, {
        source: outcome.entry.source,
        target: outcome.entry.target,
        previous: outcome.previousTarget,
      }));
      return outcome;
    }
    if (outcome.status === 'duplicate') {
      emitTermbaseFeedback('notice', fill(m.termbase.notices.alreadyPresent, { source: outcome.entry.source, target: outcome.entry.target }));
      return outcome;
    }
    if (outcome.status === 'incomplete') {
      termbaseSeq.current += 1;
      const seedKey = termbaseSeq.current;
      setTermbaseOpen(true);
      if (!quick) onOpenTermsInspector();
      setTermbaseDraftSeed({
        key: seedKey,
        source: outcome.source,
        target: outcome.target,
        direction: outcome.direction,
        kind: outcome.kind,
        note: candidate.note ?? '',
        feedback: {
          kind: 'notice',
          text: outcome.source || outcome.target ? m.termbase.notices.prefilled : m.termbase.notices.selectHint,
        },
      });
      return outcome;
    }
    const fieldName = outcome.field === 'target' ? m.termbase.fieldTarget
      : outcome.field === 'note' ? m.termbase.fieldNote : m.termbase.fieldSource;
    if (outcome.error === 'list_full') emitTermbaseFeedback('error', m.termbase.errors.listFull);
    else if (outcome.error === 'list_too_large') emitTermbaseFeedback('error', m.termbase.errors.listTooLarge);
    else if (outcome.error === 'field_too_long') emitTermbaseFeedback('error', fill(m.termbase.errors.fieldTooLong, { field: fieldName, max: outcome.max ?? 0 }));
    else emitTermbaseFeedback('error', fill(m.termbase.errors.fieldInvalid, { field: fieldName }));
    return outcome;
  }, [lang, effectiveTermbaseDirection, termbaseEntries, emitTermbaseFeedback, quick, onOpenTermsInspector]);

  const promoteSelectionToTermbase = useCallback((
    getSourceSelection: () => Span | null,
    getTargetSelection: () => Span | null,
  ) => {
    const selectedSource = getSourceSelection()?.text.trim() ?? '';
    const selectedTarget = getTargetSelection()?.text.trim() ?? '';
    promoteToTermbase({
      source: selectedSource,
      target: selectedTarget,
      direction: effectiveTermbaseDirection,
      kind: 'preferred_term',
    });
  }, [promoteToTermbase, effectiveTermbaseDirection]);

  const seedLocalizedTermbaseDraft = useCallback((item: TermSeed) => {
    const pair = 'zh' in item ? localizedTermPair(item, effectiveTermbaseDirection)
      : item.sourceLang === 'zh' || item.sourceLang === 'en'
        ? { source: item.query.trim(), target: '', direction: item.sourceLang === 'zh' ? 'en' as const : 'zh' as const }
        : null;
    if (!pair?.source) return;
    const m = msg(lang);
    const field = Array.from(pair.source).length > TERMBASE_LIMITS.source.max ? 'source' : 'target';
    const scalarCount = Array.from(pair[field]).length;
    const feedback = scalarCount > TERMBASE_LIMITS[field].max
      ? {
          kind: 'error' as const,
          text: fill(m.termbase.errors.prefillSourceTooLong, {
            field: field === 'source' ? m.termbase.fieldSource : m.termbase.fieldTarget,
            current: scalarCount,
            max: TERMBASE_LIMITS[field].max,
          }),
        }
      : { kind: 'notice' as const, text: m.termbase.notices.prefilled };
    termbaseSeq.current += 1;
    const seedKey = termbaseSeq.current;
    setTermbaseOpen(true);
    if (!quick) onOpenTermsInspector();
    // Never silently truncate a >120-scalar query; preserve the full text and tell the user to shorten it manually.
    // Attach feedback to the seed so MyTerms only displays it after the seed is applied (protecting unsaved drafts).
    setTermbaseDraftSeed({
      key: seedKey,
      ...pair,
      kind: 'community_term',
      note: '',
      feedback,
    });
  }, [lang, quick, onOpenTermsInspector, effectiveTermbaseDirection]);

  return {
    termbaseEntries,
    setTermbaseEntries,
    termbaseDirty,
    markTermbaseSaved,
    termbaseOpen,
    setTermbaseOpen,
    termbaseDraftSeed,
    termbaseFeedback,
    effectiveTermbaseDirection,
    promoteToTermbase,
    promoteSelectionToTermbase,
    seedLocalizedTermbaseDraft,
  };
}
