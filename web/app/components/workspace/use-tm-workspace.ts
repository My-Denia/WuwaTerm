'use client';

import { useCallback, useDeferredValue, useEffect, useMemo, useRef, useState } from 'react';
import { useRuntime, useRuntimeStore } from '../../../lib/runtime-provider';
import { DICTIONARY_FRESH_TTL_MS, META_FRESH_TTL_MS } from '../../../lib/runtime-store';
import {
  isDictionaryFresh,
  isMetaFresh,
  sanitizeGameVersion,
  tmConfirmBasis,
  tmDisplayMatchBasis,
} from '../../../lib/tm-live-provenance';
import { pairDoubts } from '../../../lib/draft-ownership';
import { describeTmSegmentAlignment, resolveActiveSegment, type TmSegmentCursor } from '../../../lib/tm-segment';
import type { TmLexicalTermReference } from '../../../lib/tm-term-promote';
import {
  TM_FORMAT,
  TM_ORIGIN_HUMAN,
  TM_SCHEMA_VERSION,
  TranslationMemoryError,
  confirmTranslationMemoryEntry,
  tmNow,
  type TmConfirmCandidate,
  type TmConfirmResult,
  type TmDirection,
  type TmEntry,
  type TmErrorCode,
  type TmFile,
} from '../../../lib/translation-memory';
import {
  batchConfirmSegmentsToTm,
  captureSegmentRowSnapshotStamp,
  isSegmentRowSnapshotCurrent,
  type SegmentRowSnapshotStamp,
  type SegmentStatusRow,
} from '../../../lib/workbench-segment-filter';
import { workbenchPath } from '../../../lib/ui-runtime';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { Draft, Snapshot } from '../../../lib/workbench-model';
import type { TmDictionaryStatusView, TmPersistenceAdapter } from '../my-memory';
import { directionOf } from '../../../lib/direction.js';

function tmFingerprint(entries: readonly TmEntry[]): string {
  return JSON.stringify(entries.map(e => [
    e.direction, e.source_text, e.target_text, e.prev_source_hash, e.next_source_hash, e.use_count, e.note,
  ]));
}

export function useTmWorkspace(options: {
  doc: WorkbenchController;
  draft: Draft;
  resetSignal: number;
  latest: Snapshot | null;
  selfHosted: boolean;
  onFocusTarget: () => void;
}) {
  const { doc, draft, resetSignal, latest, selfHosted, onFocusTarget } = options;
  const runtime = useRuntimeStore();
  const { meta, dictionary } = useRuntime();

  const [tmEntries, setTmEntries] = useState<TmEntry[]>([]);
  const [tmSavedBaseline, setTmSavedBaseline] = useState<string | null>(null);
  const tmEntriesRef = useRef<TmEntry[]>(tmEntries);
  const [tmStorageState, setTmStorageState] = useState<'idle' | 'loading' | 'ready' | 'error'>(selfHosted ? 'loading' : 'ready');
  const [tmBatchBusy, setTmBatchBusy] = useState(false);
  const tmStorageVersionRef = useRef<string | null>(null);
  const [tmOpen, setTmOpen] = useState(false);
  const [tmCursorState, setTmCursorState] = useState<{ resetSignal: number; cursor: TmSegmentCursor | null }>({
    resetSignal,
    cursor: null,
  });
  const [, setTmTtlVersion] = useState(0);

  const tmCursor = tmCursorState.resetSignal === resetSignal ? tmCursorState.cursor : null;
  const setTmCursor = useCallback((next: TmSegmentCursor | null | ((prev: TmSegmentCursor | null) => TmSegmentCursor | null)) => {
    setTmCursorState(prev => {
      const current = prev.resetSignal === resetSignal ? prev.cursor : null;
      const resolved = typeof next === 'function' ? next(current) : next;
      if (prev.resetSignal === resetSignal && prev.cursor === resolved) return prev;
      return { resetSignal, cursor: resolved };
    });
  }, [resetSignal]);

  const markTmSaved = useCallback((entries: readonly TmEntry[]) => {
    setTmSavedBaseline(entries.length === 0 ? null : tmFingerprint(entries));
  }, []);

  const tmDirty = useMemo(
    () => !selfHosted && tmEntries.length > 0 && tmFingerprint(tmEntries) !== tmSavedBaseline,
    [selfHosted, tmEntries, tmSavedBaseline],
  );

  const tmSegmentInput = useMemo(() => ({ draft, tmCursor }), [draft, tmCursor]);
  const deferredTmSegmentInput = useDeferredValue(tmSegmentInput);
  const activeTmSegment = useMemo(
    () => resolveActiveSegment(
      deferredTmSegmentInput.draft.source,
      deferredTmSegmentInput.draft.target,
      deferredTmSegmentInput.tmCursor,
      deferredTmSegmentInput.draft.alignments,
      // Reading a large manuscript takes a while, and only the open panel can store or replace a translation.
      tmOpen ? pairDoubts(deferredTmSegmentInput.draft) : null,
    ),
    [deferredTmSegmentInput, tmOpen],
  );
  const tmAlignmentStatus = useMemo(
    () => describeTmSegmentAlignment(
      deferredTmSegmentInput.draft.source,
      deferredTmSegmentInput.draft.target,
      activeTmSegment,
      deferredTmSegmentInput.draft.alignments,
    ),
    [deferredTmSegmentInput, activeTmSegment],
  );

  // Self-hosted instances load persisted confirmed TM entries from private `/api/tm` on mount;
  // public Cloudflare Web stays strictly in React page memory and never calls `/api/tm`.
  useEffect(() => {
    tmEntriesRef.current = tmEntries;
    doc.setTmEntries(tmEntries);
  }, [doc, tmEntries]);

  const loadSelfhostTm = useCallback(async () => {
    if (!selfHosted) return;
    setTmStorageState('loading');
    try {
      const response = await fetch(workbenchPath('/api/tm'), { cache: 'no-store' });
      if (!response.ok) {
        setTmStorageState('error');
        return;
      }
      const value = await response.json() as { entries?: unknown; storageVersion?: unknown };
      if (Array.isArray(value?.entries)) {
        tmStorageVersionRef.current = typeof value.storageVersion === 'string' ? value.storageVersion : null;
        tmEntriesRef.current = value.entries as TmEntry[];
        setTmEntries(value.entries as TmEntry[]);
        setTmStorageState('ready');
      } else {
        setTmStorageState('error');
      }
    } catch {
      setTmStorageState('error');
    }
  }, [selfHosted]);

  useEffect(() => {
    if (!selfHosted) return;
    let active = true;
    void (async () => {
      try {
        const response = await fetch(workbenchPath('/api/tm'), { cache: 'no-store' });
        if (!active) return;
        if (!response.ok) {
          setTmStorageState('error');
          return;
        }
        const value = await response.json() as { entries?: unknown; storageVersion?: unknown };
        if (!active) return;
        if (Array.isArray(value?.entries)) {
          tmStorageVersionRef.current = typeof value.storageVersion === 'string' ? value.storageVersion : null;
          setTmEntries(value.entries as TmEntry[]);
          setTmStorageState('ready');
        } else {
          setTmStorageState('error');
        }
      } catch {
        if (active) setTmStorageState('error');
      }
    })();
    return () => { active = false; };
  }, [selfHosted]);

  useEffect(() => {
    if (!tmOpen) return;
    void (async () => {
      await runtime.loadDictionary();
      if (runtime.getSnapshot().dictionary.kind === 'unsupported') {
        await runtime.loadMeta();
      }
    })();
  }, [runtime, tmOpen]);

  useEffect(() => {
    if (!tmOpen) return;
    let remaining = -1;
    if (dictionary.kind === 'success') {
      remaining = dictionary.fetchedAt + DICTIONARY_FRESH_TTL_MS - Date.now();
    } else if (dictionary.kind === 'unsupported' && meta.kind === 'success') {
      remaining = meta.fetchedAt + META_FRESH_TTL_MS - Date.now();
    }
    if (remaining <= 0) return;
    const timer = setTimeout(() => {
      setTmTtlVersion(v => v + 1);
    }, remaining + 1);
    return () => clearTimeout(timer);
  }, [tmOpen, dictionary, meta]);

  // Tier 1 / 2 display basis: fresh `/api/dictionary` when supported, else legacy `/api/meta` + trusted live review.
  const tmDisplayBasis = tmDisplayMatchBasis(dictionary, meta, latest);
  const tmDictionaryStatus: TmDictionaryStatusView = (() => {
    if (dictionary.kind === 'loading') return { kind: 'loading', revision: null, gameVersion: null };
    if (isDictionaryFresh(dictionary)) {
      return {
        kind: 'verified',
        revision: dictionary.data.revision,
        gameVersion: sanitizeGameVersion(dictionary.data.game_version),
      };
    }
    if (dictionary.kind === 'error') return { kind: 'error', revision: null, gameVersion: null };
    if (dictionary.kind === 'unsupported') {
      if (meta.kind === 'loading') return { kind: 'loading', revision: null, gameVersion: null };
      if (meta.kind === 'error') return { kind: 'error', revision: null, gameVersion: null };
      if (tmDisplayBasis.currentTermsDbRevision) {
        return {
          kind: 'legacy',
          revision: tmDisplayBasis.currentTermsDbRevision,
          gameVersion: tmDisplayBasis.currentGameVersion,
        };
      }
      return { kind: 'unverified', revision: null, gameVersion: null };
    }
    return { kind: 'unverified', revision: null, gameVersion: null };
  })();

  const getDisplayTmBasis = useCallback(() => {
    const live = runtime.getSnapshot();
    const liveLatest = doc.getSnapshot().reports.at(-1) ?? null;
    if (
      (live.dictionary.kind === 'success' && !isDictionaryFresh(live.dictionary))
      || (live.dictionary.kind === 'unsupported' && live.meta.kind === 'success' && !isMetaFresh(live.meta))
    ) {
      setTmTtlVersion(v => v + 1);
    }
    return tmDisplayMatchBasis(live.dictionary, live.meta, liveLatest);
  }, [runtime, doc]);

  const getConfirmTmBasis = useCallback(() => {
    const live = runtime.getSnapshot();
    const liveLatest = doc.getSnapshot().reports.at(-1) ?? null;
    if (
      (live.dictionary.kind === 'success' && !isDictionaryFresh(live.dictionary))
      || (live.dictionary.kind === 'unsupported' && live.meta.kind === 'success' && !isMetaFresh(live.meta))
    ) {
      setTmTtlVersion(v => v + 1);
    }
    return tmConfirmBasis(live.dictionary, live.meta, liveLatest);
  }, [runtime, doc]);

  const tmPersistence = useMemo<TmPersistenceAdapter | undefined>(() => {
    if (!selfHosted) return undefined;
    const postTm = async (payload: object) => fetch(workbenchPath('/api/tm'), {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      cache: 'no-store',
      body: JSON.stringify(payload),
    });
    const toTmError = (value: unknown) => {
      if (value && typeof value === 'object' && typeof (value as { code?: unknown }).code === 'string') {
        const v = value as { code: TmErrorCode; detail?: string };
        return new TranslationMemoryError(v.code, typeof v.detail === 'string' ? v.detail : '');
      }
      return undefined;
    };
    return {
      async confirm(candidate: TmConfirmCandidate): Promise<TmConfirmResult | { status: 'error' }> {
        try {
          const response = await postTm({ action: 'confirm', candidate });
          const value = await response.json() as Record<string, unknown>;
          if (response.ok && (value.status === 'added' || value.status === 'updated') && Array.isArray(value.entries)) {
            if (typeof value.storageVersion === 'string') tmStorageVersionRef.current = value.storageVersion;
            setTmStorageState('ready');
            return {
              status: value.status,
              entry: value.entry as TmEntry,
              entries: value.entries as TmEntry[],
            };
          }
          if (value.status === 'invalid' && typeof value.error === 'string') {
            return value as unknown as TmConfirmResult;
          }
          return { status: 'error' };
        } catch {
          return { status: 'error' };
        }
      },
      async replace(file: TmFile, optionsArg?: { force?: boolean }) {
        try {
          const response = await postTm({
            action: 'replace',
            file,
            forceReplace: optionsArg?.force === true,
            expectedVersion: tmStorageVersionRef.current,
          });
          const value = await response.json() as Record<string, unknown>;
          if (response.ok && Array.isArray(value.entries)) {
            if (typeof value.storageVersion === 'string') tmStorageVersionRef.current = value.storageVersion;
            setTmStorageState('ready');
            return { ok: true as const, entries: value.entries as TmEntry[] };
          }
          if (response.status === 409 && Array.isArray(value.entries)) {
            if (typeof value.storageVersion === 'string') tmStorageVersionRef.current = value.storageVersion;
            setTmStorageState('ready');
            return { ok: false as const, conflict: true as const, entries: value.entries as TmEntry[] };
          }
          return { ok: false as const, error: toTmError(value) };
        } catch {
          return { ok: false as const };
        }
      },
      async merge(file: TmFile) {
        try {
          const response = await postTm({ action: 'merge', file });
          const value = await response.json() as Record<string, unknown>;
          if (response.ok && Array.isArray(value.entries)) {
            if (typeof value.storageVersion === 'string') tmStorageVersionRef.current = value.storageVersion;
            setTmStorageState('ready');
            return { ok: true as const, entries: value.entries as TmEntry[] };
          }
          return { ok: false as const, error: toTmError(value) };
        } catch {
          return { ok: false as const };
        }
      },
      async remove(entry: TmEntry) {
        try {
          const response = await postTm({
            action: 'delete',
            entry: {
              direction: entry.direction,
              source_text: entry.source_text,
              target_text: entry.target_text,
              prev_source_hash: entry.prev_source_hash,
              next_source_hash: entry.next_source_hash,
            },
          });
          const value = await response.json() as Record<string, unknown>;
          if (response.ok && Array.isArray(value.entries)) {
            if (typeof value.storageVersion === 'string') tmStorageVersionRef.current = value.storageVersion;
            setTmStorageState('ready');
            return { ok: true as const, entries: value.entries as TmEntry[] };
          }
          return { ok: false as const };
        } catch {
          return { ok: false as const };
        }
      },
    };
  }, [selfHosted]);

  const applyMemorySuggestion = useCallback((suggestionText: string) => {
    const outcome = doc.applyMemorySuggestion(activeTmSegment.index, suggestionText);
    if (!outcome.applied) return outcome;
    setTmCursor({ kind: 'index', index: activeTmSegment.index });
    onFocusTarget();
    return outcome;
  }, [doc, activeTmSegment.index, setTmCursor, onFocusTarget]);

  const getTermPromoteContext = useCallback((direction: TmDirection, segmentSource: string): {
    beforeTarget: string | null;
    promptReferences: TmLexicalTermReference[];
  } => {
    const trimmedSource = segmentSource.trim();
    if (!trimmedSource) return { beforeTarget: null, promptReferences: [] };
    const snap = doc.getSnapshot();
    const baseline = doc.getTranslationBaseline(direction, trimmedSource);
    const refs: TmLexicalTermReference[] = [];
    const pushRefs = (items: readonly TmLexicalTermReference[] | null | undefined) => {
      if (!items) return;
      for (const item of items) refs.push(item);
    };

    pushRefs(baseline?.promptReferences);
    if (snap.documentPromptReference?.sourceText.trim() === trimmedSource) {
      pushRefs(snap.documentPromptReference.references?.items);
    }
    for (const rec of Object.values(snap.segmentPromptReferences)) {
      if (rec.sourceText.trim() === trimmedSource) {
        pushRefs(rec.references?.items);
      }
    }

    let beforeTarget: string | null = baseline?.targetText ?? null;
    const latestReport = snap.reports.at(-1) ?? null;
    if (latestReport && latestReport.direction === direction && latestReport.source.trim() === trimmedSource) {
      if (beforeTarget === null && latestReport.target.trim()) {
        beforeTarget = latestReport.target;
      }
      for (const finding of latestReport.report.findings) {
        if (finding.target_span?.text && finding.source_span?.text) {
          refs.push({
            source: finding.source_span.text,
            zh: direction === 'en' ? finding.source_span.text : finding.target_span.text,
            en: direction === 'en' ? finding.target_span.text : finding.source_span.text,
            kind: 'dictionary_reference',
          });
        }
      }
    }
    if (beforeTarget === null) {
      for (let i = snap.semantic.results.length - 1; i >= 0; i -= 1) {
        const res = snap.semantic.results[i];
        if (res && res.sentSource.trim() === trimmedSource && res.sentTarget.trim()) {
          beforeTarget = res.sentTarget;
          break;
        }
      }
    }
    return { beforeTarget, promptReferences: refs };
  }, [doc]);

  const getDocumentEpoch = useCallback(() => doc.getSnapshot().documentEpoch, [doc]);
  const getSnapshotStamp = useCallback(() => captureSegmentRowSnapshotStamp(doc.getSnapshot()), [doc]);

  const recordConfirmedTmBaseline = useCallback((
    direction: TmDirection,
    segmentSource: string,
    confirmedTarget: string,
    expectedEpoch?: number,
  ) => {
    if (expectedEpoch !== undefined && doc.getSnapshot().documentEpoch !== expectedEpoch) {
      return;
    }
    const existing = doc.getTranslationBaseline(direction, segmentSource);
    doc.recordTranslationBaseline(direction, segmentSource, {
      targetText: confirmedTarget,
      promptReferences: existing?.promptReferences ?? null,
      origin: 'human',
    });
  }, [doc]);

  const handleConfirmedSegment = useCallback((info: {
    segmentIndex: number;
    sourceText: string;
    targetText: string;
    entries: readonly TmEntry[];
    expectedStamp: SegmentRowSnapshotStamp;
  }) => {
    const snap = doc.getSnapshot();
    if (snap.documentEpoch !== info.expectedStamp.documentEpoch) return;
    doc.recordConfirmedTargetProtection([{ index: info.segmentIndex, sourceText: info.sourceText, targetText: info.targetText }]);
    if (!isSegmentRowSnapshotCurrent(snap, info.expectedStamp)) return;
    if (!snap.autoPropagateOnConfirm) return;
    doc.autoPropagateConfirmedSegment({
      segmentIndex: info.segmentIndex,
      sourceText: info.sourceText,
      targetText: info.targetText,
      tmEntries: info.entries,
      expectedStamp: info.expectedStamp,
    });
  }, [doc]);

  const confirmSegment = useCallback(async (
    segment: Pick<SegmentStatusRow, 'index' | 'sourceText' | 'targetText' | 'prevSource' | 'nextSource'>,
    expectedStamp: SegmentRowSnapshotStamp,
  ): Promise<
    | { ok: true; status: 'added' | 'updated' }
    | { ok: false; error: string }
  > => {
    if (selfHosted && tmStorageState !== 'ready') {
      return { ok: false, error: 'storage_unavailable' };
    }
    if (tmBatchBusy) {
      return { ok: false, error: 'busy' };
    }
    const snap = doc.getSnapshot();
    if (!isSegmentRowSnapshotCurrent(snap, expectedStamp)) {
      return { ok: false, error: 'stale_snapshot' };
    }
    const startEpoch = snap.documentEpoch;
    const startStamp = captureSegmentRowSnapshotStamp(snap);
    const direction = directionOf(snap.draft);
    const confirmBasis = getConfirmTmBasis();
    const candidate: TmConfirmCandidate = {
      sourceText: segment.sourceText,
      targetText: segment.targetText,
      direction,
      prevSource: segment.prevSource,
      nextSource: segment.nextSource,
      origin: TM_ORIGIN_HUMAN,
      termsDbRevision: confirmBasis.currentTermsDbRevision,
      gameVersion: confirmBasis.currentGameVersion,
    };

    if (tmPersistence) {
      setTmBatchBusy(true);
      try {
        const outcome = await tmPersistence.confirm(candidate);
        if (outcome.status === 'invalid') {
          return { ok: false, error: outcome.error };
        }
        if (outcome.status === 'error') {
          return { ok: false, error: 'storage_error' };
        }
        tmEntriesRef.current = outcome.entries;
        setTmEntries(outcome.entries);
        recordConfirmedTmBaseline(direction, segment.sourceText, segment.targetText, startEpoch);
        handleConfirmedSegment({
          segmentIndex: segment.index,
          sourceText: segment.sourceText,
          targetText: segment.targetText,
          entries: outcome.entries,
          expectedStamp: startStamp,
        });
        return { ok: true, status: outcome.status };
      } finally {
        setTmBatchBusy(false);
      }
    }

    const outcome = confirmTranslationMemoryEntry(tmEntriesRef.current, candidate);
    if (outcome.status === 'invalid') {
      return { ok: false, error: outcome.error };
    }
    tmEntriesRef.current = outcome.entries;
    setTmEntries(outcome.entries);
    recordConfirmedTmBaseline(direction, segment.sourceText, segment.targetText, startEpoch);
    handleConfirmedSegment({
      segmentIndex: segment.index,
      sourceText: segment.sourceText,
      targetText: segment.targetText,
      entries: outcome.entries,
      expectedStamp: startStamp,
    });
    return { ok: true, status: outcome.status };
  }, [doc, selfHosted, tmStorageState, tmBatchBusy, getConfirmTmBasis, tmPersistence, recordConfirmedTmBaseline, handleConfirmedSegment]);

  const batchConfirmSegments = useCallback(async (
    segments: readonly SegmentStatusRow[],
    expectedStamp: SegmentRowSnapshotStamp,
  ): Promise<{
    confirmedCount: number;
    stoppedError: 'list_full' | 'list_too_large' | 'storage_error' | 'stale_snapshot' | null;
  }> => {
    if (selfHosted && tmStorageState !== 'ready') {
      return { confirmedCount: 0, stoppedError: 'storage_error' };
    }
    if (tmBatchBusy || segments.length === 0) {
      return { confirmedCount: 0, stoppedError: null };
    }
    const snap = doc.getSnapshot();
    if (!isSegmentRowSnapshotCurrent(snap, expectedStamp)) {
      return { confirmedCount: 0, stoppedError: 'stale_snapshot' };
    }
    const startEpoch = snap.documentEpoch;
    const direction = directionOf(snap.draft);
    const confirmBasis = getConfirmTmBasis();
    const batch = batchConfirmSegmentsToTm(tmEntriesRef.current, segments, {
      direction,
      termsDbRevision: confirmBasis.currentTermsDbRevision,
      gameVersion: confirmBasis.currentGameVersion,
    });

    if (batch.confirmedIndices.length === 0) {
      return { confirmedCount: 0, stoppedError: batch.stoppedError };
    }

    if (tmPersistence) {
      setTmBatchBusy(true);
      try {
        const res = await tmPersistence.merge({
          format: TM_FORMAT,
          schema_version: TM_SCHEMA_VERSION,
          exported_at: tmNow(),
          entries: batch.batchEntries,
        });
        if (!res.ok) {
          return { confirmedCount: 0, stoppedError: 'storage_error' };
        }
        tmEntriesRef.current = res.entries;
        setTmEntries(res.entries);
      } finally {
        setTmBatchBusy(false);
      }
    } else {
      tmEntriesRef.current = batch.entries;
      setTmEntries(batch.entries);
    }

    const indices = new Set(batch.confirmedIndices);
    const confirmed = segments.filter(seg => indices.has(seg.index));
    for (const seg of confirmed) recordConfirmedTmBaseline(direction, seg.sourceText, seg.targetText, startEpoch);
    if (doc.getSnapshot().documentEpoch === startEpoch) doc.recordConfirmedTargetProtection(confirmed);

    return {
      confirmedCount: batch.confirmedIndices.length,
      stoppedError: batch.stoppedError,
    };
  }, [doc, selfHosted, tmStorageState, tmBatchBusy, getConfirmTmBasis, tmPersistence, recordConfirmedTmBaseline]);

  return {
    tmEntries,
    setTmEntries,
    tmDirty,
    markTmSaved,
    tmStorageState,
    tmBatchBusy,
    tmOpen,
    setTmOpen,
    setTmCursor,
    activeTmSegment,
    tmAlignmentStatus,
    tmDisplayBasis,
    tmDictionaryStatus,
    loadSelfhostTm,
    getDisplayTmBasis,
    getConfirmTmBasis,
    tmPersistence,
    applyMemorySuggestion,
    getTermPromoteContext,
    getDocumentEpoch,
    getSnapshotStamp,
    recordConfirmedTmBaseline,
    handleConfirmedSegment,
    confirmSegment,
    batchConfirmSegments,
  };
}
