'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS, LOCAL_DRAFT_KEY,
  LOCAL_DRAFT_MAX_WAIT_MS,
  clearAllDrafts,
  deleteUnheldDrafts,
  draftSnippet,
  draftWriteAction,
  holdDraft,
  isLocalDraftEnabled,
  localDraftSupported,
  makeDraftFile,
  readDraft,
  readRecoverableDrafts,
  setLocalDraftEnabled,
  type HeldDraft,
  type LocalDraftRecord,
  type LocalDraftSummary,
} from '../../../lib/local-draft';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import { matchingSave, workPresent, rememberSave, saveMarker, saveSnapshot, type SaveInput } from '../../../lib/workbench-store';
import { canonicalDigestAsync } from '../../../lib/manuscript.js';
import type { PendingWorkfile } from '../../../lib/workbench-model';

export type LocalDraftStatus =
  | 'off'
  | 'idle'
  | 'saving'
  | 'saved'
  | 'cleared'
  | 'quota'
  | 'too_large'
  | 'failed'
  | 'not_serializable'
  | 'delete_failed';

export type RecoveryError = 'restore_failed' | 'restore_missing' | 'delete_failed';

type LocalDraftView = {
  supported: boolean;
  enabled: boolean;
  status: LocalDraftStatus;
  // Browsing old records must not replace the current write's retry state.
  recoveryError: RecoveryError | null;
  savedAt: number | null;
  recoverable: LocalDraftSummary[];
};

export type LocalDraftControls = LocalDraftView & {
  toggleEnabled: (next: boolean) => void;
  clearStoredDraft: () => void;
  retrySave: () => void;
  restoreDraft: (summary: LocalDraftSummary) => void;
  deleteRecoverableDraft: (id: string) => void;
  markConfirmedRestore: (record: LocalDraftRecord) => void;
  deleteOwnDraft: () => void;
};

type UseLocalDraftOptions = {
  doc: WorkbenchController;
  quick: boolean;
  documentEpoch: number;
  holdsWork: boolean;
  canonicalHash: string | null;
  onSavedCanonicalChange: (digest: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, record: LocalDraftRecord) => void;
};

type DraftRuntime = {
  options: UseLocalDraftOptions;
  lock: Promise<HeldDraft | null> | null;
  lastEpoch: number;
  idleTimer?: ReturnType<typeof setTimeout>;
  maxWaitTimer: ReturnType<typeof setTimeout> | null;
  seq: number;
  computation: number;
  enabled: boolean;
  attempted: string | null;
  // A clear can precede serialization. Remember that exact edit until its
  // file is available, then compare bytes as usual (including after undo).
  cleared: SaveInput | string | null;
};

type SetView = Dispatch<SetStateAction<LocalDraftView>>;

async function releaseDraft(runtime: DraftRuntime): Promise<void> {
  const lock = runtime.lock;
  runtime.lock = null;
  runtime.attempted = null;
  runtime.seq += 1;
  stopTimers(runtime);
  await (await lock)?.release();
}

function refreshRecoverable(runtime: DraftRuntime, setView: SetView): void {
  const lock = runtime.lock;
  void readRecoverableDrafts().then(recoverable => {
    if (runtime.enabled && runtime.lock === lock) setView(prev => ({ ...prev, recoverable }));
  }).catch(() => {
    if (runtime.enabled && runtime.lock === lock) setView(prev => ({ ...prev, recoveryError: 'restore_failed' }));
  });
}

function takeDraft(runtime: DraftRuntime, source: LocalDraftRecord | string, setView: SetView) {
  const lock = holdDraft(source).catch(() => null);
  runtime.lock = lock;
  void lock.then(held => {
    if (runtime.lock !== lock) return;
    if (held) refreshRecoverable(runtime, setView);
    else {
      runtime.lock = null;
      setView(prev => ({ ...prev, status: 'failed' }));
    }
  });
  return lock;
}

function removeCurrent(runtime: DraftRuntime): Promise<boolean> {
  runtime.attempted = null;
  runtime.options.onSavedCanonicalChange(null);
  return runtime.lock?.then<boolean>(held => held?.remove() ?? true) ?? Promise.resolve(true);
}

function stopTimers(runtime: DraftRuntime): void {
  clearTimeout(runtime.idleTimer);
  if (runtime.maxWaitTimer !== null) {
    clearTimeout(runtime.maxWaitTimer);
    runtime.maxWaitTimer = null;
  }
}

function resetToOff(
  runtime: DraftRuntime,
  setView: SetView,
  status: LocalDraftStatus = 'off',
): void {
  runtime.enabled = false;
  releaseDraft(runtime);
  runtime.cleared = null;
  setView(prev => ({
    ...prev,
    enabled: false,
    status,
    savedAt: null,
    recoveryError: null,
    recoverable: [],
  }));
  runtime.options.onSavedCanonicalChange(null);
}

function sameInput(a: SaveInput, b: SaveInput | string | null) {
  return b !== null && typeof b !== 'string' && a.draft === b.draft && a.choices === b.choices && a.reports === b.reports
    && a.semantic === b.semantic && a.basis === b.basis && a.formatEnvelope === b.formatEnvelope && a.entityProfiles === b.entityProfiles;
}

/** Single unified save path: only marks "saved" after confirming disk has matching content. */
async function saveCurrent(
  runtime: DraftRuntime,
  setView: SetView,
): Promise<void> {
  const { doc } = runtime.options;
  const saveInput = doc.getSnapshot();
  const { draft, choices, reports, semantic, formatEnvelope, entityProfiles } = saveInput;
  if (!runtime.enabled || saveInput.workspaceMode === 'quick' || !workPresent(draft, choices, reports, semantic, formatEnvelope, entityProfiles)
    || sameInput(saveInput, runtime.cleared)) return;
  const canonicalHash = matchingSave(saveInput, saveInput.importedCanonical, saveInput.downloadedCanonical, runtime.attempted);
  stopTimers(runtime);
  if (canonicalHash && (canonicalHash === runtime.attempted || canonicalHash === runtime.cleared)) return;
  const before = runtime.seq;
  const computation = ++runtime.computation;
  const computed = saveSnapshot(saveInput);
  const matches = computed && saveMarker(saveInput);
  const textDigest = computed?.capExceeded ? null : await canonicalDigestAsync(computed?.canonical);
  if (!runtime.enabled || doc.getSnapshot().workspaceMode === 'quick' || !sameInput(doc.getSnapshot(), saveInput) || runtime.seq !== before || runtime.computation !== computation) {
    return;
  }

  if (textDigest !== null && textDigest === runtime.cleared) return;
  const action = draftWriteAction({ digest: textDigest, capExceeded: computed?.capExceeded }, runtime.attempted);
  if (action === 'skip') return;
  if (action === 'too_large') {
    runtime.seq += 1;
    runtime.attempted = textDigest;
    runtime.options.onSavedCanonicalChange(null);
    setView(prev => ({ ...prev, status: 'too_large' }));
    return;
  }
  const text = computed?.canonical;
  if (!text || !matches) {
    runtime.options.onSavedCanonicalChange(null);
    setView(prev => ({ ...prev, status: 'not_serializable' }));
    return;
  }

  // Undo can return to the last confirmed bytes before this write
  // finishes. They are no longer safe to skip or to leave unguarded.
  const seq = ++runtime.seq;
  runtime.attempted = textDigest;
  runtime.options.onSavedCanonicalChange(null);
  setView(prev => ({ ...prev, status: 'saving' }));
  const held = await (runtime.lock ?? takeDraft(runtime, text, setView));
  if (!held || runtime.seq !== seq) return;
  const { source, target } = saveInput.draft;
  const result = await held.write(text, draftSnippet(source, target));
  if (runtime.seq !== seq) return;
  if (result.ok) {
    runtime.cleared = null;
    rememberSave(saveInput, 'local', textDigest, matches);
    runtime.options.onSavedCanonicalChange(textDigest);
    setView(prev => ({ ...prev, status: 'saved', savedAt: result.savedAt }));
    return;
  }
  if (result.reason === 'disabled') {
    resetToOff(runtime, setView);
    return;
  }
  const errorStatus = result.reason;
  runtime.options.onSavedCanonicalChange(null);
  setView(prev => ({ ...prev, status: errorStatus }));
}

export function useLocalDraftView() {
  return useState<LocalDraftView>({
    supported: true,
    enabled: false,
    status: 'off',
    savedAt: null,
    recoveryError: null,
    recoverable: [],
  });
}

export function useLocalDraft(options: UseLocalDraftOptions, [view, setView]: ReturnType<typeof useLocalDraftView>): LocalDraftControls {
  const { doc, quick, documentEpoch, holdsWork, canonicalHash } = options;
  const runtimeRef = useRef<DraftRuntime>({
    options,
    lock: null,
    lastEpoch: documentEpoch,
    maxWaitTimer: null,
    seq: 0,
    computation: 0,
    enabled: false,
    attempted: null,
    cleared: null,
  });

  useEffect(() => {
    const runtime = runtimeRef.current;
    runtime.options = options;
  });

  useEffect(() => {
    const runtime = runtimeRef.current;
    let cancelled = false;

    const activate = () => {
      runtime.enabled = true;
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      refreshRecoverable(runtime, setView);
    };

    void Promise.resolve().then(() => {
      if (cancelled) return;
      if (!localDraftSupported()) {
        setView(prev => ({ ...prev, supported: false }));
      } else if (isLocalDraftEnabled()) {
        activate();
      }
    });

    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== LOCAL_DRAFT_KEY) return;
      if (!isLocalDraftEnabled()) {
        resetToOff(runtime, setView);
        void clearAllDrafts().then(ok => {
          if (!ok && !runtime.enabled) {
            setView(prev => ({ ...prev, status: 'delete_failed' }));
          }
        });
      } else if (!runtime.enabled) {
        activate();
      }
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        void saveCurrent(runtime, setView);
      }
    };

    const flush = () => { void saveCurrent(runtime, setView); };
    window.addEventListener('blur', flush);
    window.addEventListener('storage', onStorage);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      cancelled = true;
      releaseDraft(runtime);
      window.removeEventListener('blur', flush);
      window.removeEventListener('storage', onStorage);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, [setView]);

  useEffect(() => {
    const runtime = runtimeRef.current;
    if (!view.enabled) {
      runtime.lastEpoch = documentEpoch;
      stopTimers(runtime);
      return;
    }

    // Rule 1: handle manuscript replacement (or quick-mode edits/emptying) before checking emptiness;
    // the old record stays recoverable, and only the explicit "clear" button deletes it.
    const otherInQuick = quick && runtime.attempted !== null
      && (!holdsWork || canonicalHash !== runtime.attempted);
    if (documentEpoch !== runtime.lastEpoch || otherInQuick) {
      runtime.lastEpoch = documentEpoch;
      runtime.cleared = null;
      runtime.options.onSavedCanonicalChange(null);
      // A Web Lock is still held until the outer request completes.
      void releaseDraft(runtime).then(() => {
        if (runtime.enabled && !runtime.lock) {
          setView(prev => ({ ...prev, status: 'idle', recoveryError: null, savedAt: null }));
          refreshRecoverable(runtime, setView);
        }
      });
    }

    if (quick) {
      stopTimers(runtime);
      return;
    }

    if (!holdsWork) {
      stopTimers(runtime);
      const seq = ++runtime.seq;
      if (!runtime.lock && runtime.attempted === null) return;
      runtime.cleared = null;
      void removeCurrent(runtime).then(ok => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        setView(prev => ({ ...prev, savedAt: null, status: ok ? 'idle' : 'delete_failed' }));
      });
      return;
    }

    function schedule() {
      runtime.computation++;
      clearTimeout(runtime.idleTimer);
      const live = doc.getSnapshot();
      const canonicalHash = matchingSave(live, live.importedCanonical, live.downloadedCanonical, runtime.attempted);
      if (sameInput(live, runtime.cleared) || (canonicalHash && (canonicalHash === runtime.attempted || canonicalHash === runtime.cleared))) {
        stopTimers(runtime);
        return;
      }
      runtime.idleTimer = setTimeout(() => void saveCurrent(runtime, setView), LOCAL_DRAFT_DEBOUNCE_MS);
      runtime.maxWaitTimer ??= setTimeout(() => void saveCurrent(runtime, setView), LOCAL_DRAFT_MAX_WAIT_MS);
    }
    schedule();
    return doc.subscribeSelector(s => s, schedule, sameInput);
  }, [doc, view.enabled, quick, documentEpoch, holdsWork, canonicalHash, setView]);

  const completeRestore = (record: LocalDraftRecord) => {
    const runtime = runtimeRef.current;
    if (!runtime.enabled) return;
    releaseDraft(runtime);
    runtime.lastEpoch = runtime.options.doc.getSnapshot().documentEpoch;
    runtime.cleared = null;
    runtime.options.onSavedCanonicalChange(null);
    const lock = takeDraft(runtime, record, setView);
    void lock.then(held => {
      if (held && runtime.lock === lock) void saveCurrent(runtime, setView);
    });
    setView(prev => ({
      ...prev,
      status: 'idle',
      recoveryError: null,
      savedAt: null,
      recoverable: prev.recoverable.filter(item => item.id !== record.id),
    }));
  };

  function retrySave() {
    const runtime = runtimeRef.current;
    if (!runtime.enabled || (view.status !== 'quota' && view.status !== 'failed')) return;
    runtime.attempted = null;
    void saveCurrent(runtime, setView);
  }

  return {
    ...view,
    markConfirmedRestore: completeRestore,
    retrySave,
    deleteOwnDraft() {
      const runtime = runtimeRef.current;
      if (!runtime.enabled) return;
      stopTimers(runtime);
      runtime.seq += 1;
      runtime.lastEpoch = runtime.options.doc.getSnapshot().documentEpoch;
      runtime.cleared = null;
      setView(prev => ({ ...prev, savedAt: null, status: 'idle' }));
      void removeCurrent(runtime).then(ok => {
        if (!ok && runtime.enabled) {
          setView(prev => ({ ...prev, status: 'delete_failed' }));
        }
      });
    },
    toggleEnabled(next) {
      const runtime = runtimeRef.current;
      if (!view.supported) return;
      if (!next) {
        setLocalDraftEnabled(false);
        resetToOff(runtime, setView);
        void clearAllDrafts().then(ok => {
          if (!ok && !runtime.enabled) {
            setView(prev => ({ ...prev, status: 'delete_failed' }));
          }
        });
        return;
      }
      const enabledResult = setLocalDraftEnabled(true);
      if (!enabledResult.ok) {
        const errorStatus = enabledResult.reason;
        setView(prev => ({ ...prev, status: errorStatus }));
        return;
      }
      runtime.enabled = true;
      runtime.cleared = null;
      runtime.lastEpoch = runtime.options.documentEpoch;
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      refreshRecoverable(runtime, setView);
      if (runtime.options.holdsWork && !runtime.options.quick) {
        void saveCurrent(runtime, setView);
      }
    },
    clearStoredDraft() {
      const runtime = runtimeRef.current;
      stopTimers(runtime);
      const seq = ++runtime.seq;
      runtime.cleared = canonicalHash ?? doc.getSnapshot();
      void Promise.all([removeCurrent(runtime), deleteUnheldDrafts()]).then(([ownOk, others]) => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        if (!ownOk || !others.ok) {
          setView(prev => ({ ...prev, status: 'delete_failed' }));
          refreshRecoverable(runtime, setView);
          return;
        }
        setView(prev => ({ ...prev, savedAt: null, status: 'cleared', recoveryError: null, recoverable: [] }));
        if (others.skippedLocked) {
          refreshRecoverable(runtime, setView);
        }
      });
    },
    restoreDraft(summary) {
      const startEpoch = doc.getSnapshot().documentEpoch;
      void readDraft(summary.id)
        .then(async record => {
          if (!runtimeRef.current.enabled || doc.getSnapshot().documentEpoch !== startEpoch) return;
          if (!record) {
            setView(prev => ({
              ...prev,
              recoveryError: 'restore_missing',
              recoverable: prev.recoverable.filter(item => item.id !== summary.id),
            }));
            return;
          }
          const outcome = await doc.importFile(makeDraftFile(record.text), { localDraft: true });
          if (outcome.status === 'imported') {
            completeRestore(record);
          } else if (outcome.status === 'needs_confirm_workfile') {
            runtimeRef.current.options.onNeedsConfirm(outcome.pendingWorkfile, record);
          } else if (outcome.status === 'error') {
            setView(prev => ({ ...prev, recoveryError: 'restore_failed' }));
          }
        })
        .catch(() => {
          if (runtimeRef.current.enabled && doc.getSnapshot().documentEpoch === startEpoch) {
            setView(prev => ({ ...prev, recoveryError: 'restore_failed' }));
          }
        });
    },
    deleteRecoverableDraft(id) {
      const runtime = runtimeRef.current;
      const seq = runtime.seq;
      void deleteUnheldDrafts([id]).then(({ ok, skippedLocked }) => {
        if (!runtime.enabled) return;
        if (!ok) {
          setView(prev => ({ ...prev, recoveryError: 'delete_failed' }));
          refreshRecoverable(runtime, setView);
          return;
        }
        if (skippedLocked) {
          refreshRecoverable(runtime, setView);
          return;
        }
        setView(prev => ({ ...prev, recoveryError: null, recoverable: prev.recoverable.filter(item => item.id !== id) }));
        if (view.status === 'quota' && runtime.seq === seq) retrySave();
      });
    },
  };
}
