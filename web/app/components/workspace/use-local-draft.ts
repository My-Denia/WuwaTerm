'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_KEY,
  LOCAL_DRAFT_MAX_WAIT_MS,
  clearAllDrafts,
  deleteUnheldDrafts,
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
import type { CanonicalInput, CanonicalResult } from '../../../lib/canonical-worker-client';
import type { PendingWorkfile } from '../../../lib/workbench-model';

export type LocalDraftStatus =
  | 'off'
  | 'idle'
  | 'saving'
  | 'saved'
  | 'cleared'
  | 'quota'
  | 'failed'
  | 'not_serializable'
  | 'delete_failed'
  | 'restore_failed'
  | 'restore_missing';

type LocalDraftView = {
  supported: boolean;
  enabled: boolean;
  status: LocalDraftStatus;
  savedAt: number | null;
  recoverable: LocalDraftSummary[];
};

export type LocalDraftControls = LocalDraftView & {
  toggleEnabled: (next: boolean) => void;
  clearStoredDraft: () => void;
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
  saveInput: CanonicalInput | null;
  canonical: string | null;
  canonicalHash: string | null;
  computeCanonicalAsync: () => Promise<CanonicalResult>;
  saveView: string;
  onSavedCanonicalChange: (digest: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, record: LocalDraftRecord) => void;
};

type DraftRuntime = {
  options: UseLocalDraftOptions;
  lock: Promise<HeldDraft | null> | null;
  lastEpoch: number;
  maxWaitTimer: ReturnType<typeof setTimeout> | null;
  seq: number;
  enabled: boolean;
  lastSaved: string | null;
  // A clear can precede serialization. Remember that exact edit until its
  // file is available, then compare bytes as usual (including after undo).
  cleared: CanonicalInput | string | null;
};

type SetView = Dispatch<SetStateAction<LocalDraftView>>;

async function releaseDraft(runtime: DraftRuntime): Promise<void> {
  const lock = runtime.lock;
  runtime.lock = null;
  runtime.lastSaved = null;
  runtime.seq += 1;
  stopTimers(runtime);
  await (await lock)?.release();
}

function refreshRecoverable(runtime: DraftRuntime, setView: SetView): void {
  const lock = runtime.lock;
  void readRecoverableDrafts().then(recoverable => {
    if (runtime.enabled && runtime.lock === lock) setView(prev => ({ ...prev, recoverable }));
  }).catch(() => {
    if (runtime.enabled && runtime.lock === lock) setView(prev => ({ ...prev, status: 'failed' }));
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
  runtime.lastSaved = null;
  runtime.options.onSavedCanonicalChange(null);
  return runtime.lock?.then<boolean>(held => held?.remove() ?? true) ?? Promise.resolve(true);
}

function stopTimers(runtime: DraftRuntime): void {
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
    recoverable: [],
  }));
  runtime.options.onSavedCanonicalChange(null);
}

/** Single unified save path: only marks "saved" after confirming disk has matching content. */
async function saveCurrent(
  runtime: DraftRuntime,
  setView: SetView,
): Promise<void> {
  const { quick, holdsWork, saveInput, canonical, canonicalHash, computeCanonicalAsync, saveView } = runtime.options;
  if (!runtime.enabled || quick || !holdsWork || saveInput === runtime.cleared) return;
  stopTimers(runtime);
  const seq = ++runtime.seq;
  const computed: CanonicalResult = canonical !== null && canonicalHash !== null
    ? { canonical, digest: canonicalHash }
    : await computeCanonicalAsync();
  if (!runtime.enabled || runtime.options.quick || !runtime.options.holdsWork || runtime.seq !== seq) {
    return;
  }
  const text = computed.canonical;
  if (!text) {
    if (saveView === 'not-serializable' || runtime.options.saveView === 'not-serializable') {
      runtime.options.onSavedCanonicalChange(null);
      setView(prev => ({ ...prev, status: 'not_serializable' }));
    }
    return;
  }
  const textDigest = computed.digest;
  if (textDigest !== null && (textDigest === runtime.lastSaved || textDigest === runtime.cleared)) return;

  // Undo can return to the last confirmed bytes before this write
  // finishes. They are no longer safe to skip or to leave unguarded.
  runtime.lastSaved = null;
  runtime.options.onSavedCanonicalChange(null);
  setView(prev => ({ ...prev, status: 'saving' }));
  const held = await (runtime.lock ?? takeDraft(runtime, text, setView));
  if (!held || runtime.seq !== seq) return;
  const result = await held.write(text);
  if (runtime.seq !== seq) return;
  if (result.ok) {
    runtime.lastSaved = textDigest;
    runtime.cleared = null;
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
    recoverable: [],
  });
}

export function useLocalDraft(options: UseLocalDraftOptions, [view, setView]: ReturnType<typeof useLocalDraftView>): LocalDraftControls {
  const { doc, quick, documentEpoch, holdsWork, saveInput, canonical, canonicalHash, saveView } = options;
  const runtimeRef = useRef<DraftRuntime>({
    options,
    lock: null,
    lastEpoch: documentEpoch,
    maxWaitTimer: null,
    seq: 0,
    enabled: false,
    lastSaved: null,
    cleared: null,
  });

  useEffect(() => {
    runtimeRef.current.options = options;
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

    window.addEventListener('storage', onStorage);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      cancelled = true;
      releaseDraft(runtime);
      window.removeEventListener('storage', onStorage);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, []);

  useEffect(() => {
    const runtime = runtimeRef.current;
    if (!view.enabled) {
      runtime.lastEpoch = documentEpoch;
      stopTimers(runtime);
      return;
    }

    // Rule 1: handle manuscript replacement (or quick-mode edits/emptying) before checking emptiness;
    // the old record stays recoverable, and only the explicit "clear" button deletes it.
    const otherInQuick = quick && runtime.lastSaved !== null
      && (!holdsWork || (canonicalHash !== null && canonicalHash !== runtime.lastSaved));
    if (documentEpoch !== runtime.lastEpoch || otherInQuick) {
      runtime.lastEpoch = documentEpoch;
      runtime.cleared = null;
      runtime.options.onSavedCanonicalChange(null);
      // A Web Lock is still held until the outer request completes.
      void releaseDraft(runtime).then(() => {
        if (runtime.enabled && !runtime.lock) {
          setView(prev => ({ ...prev, status: 'idle', savedAt: null }));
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
      if (!runtime.lock) return;
      runtime.cleared = null;
      void removeCurrent(runtime).then(ok => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        setView(prev => ({ ...prev, savedAt: null, status: ok ? 'idle' : 'delete_failed' }));
      });
      return;
    }

    if (saveView === 'not-serializable') {
      stopTimers(runtime);
      return;
    }

    if (saveInput === runtime.cleared && canonicalHash !== null) runtime.cleared = canonicalHash;
    const alreadyHandled = canonicalHash !== null && (canonicalHash === runtime.lastSaved || canonicalHash === runtime.cleared);
    if (saveInput === runtime.cleared || alreadyHandled) {
      stopTimers(runtime);
      return;
    }

    // The leave guard already waits for idle before preparing this exact
    // file. Persist it now. Only continuous typing needs a separate deadline.
    if (canonical !== null) {
      void saveCurrent(runtime, setView);
    } else if (runtime.maxWaitTimer === null) {
      runtime.maxWaitTimer = setTimeout(() => {
        runtime.maxWaitTimer = null;
        void saveCurrent(runtime, setView);
      }, LOCAL_DRAFT_MAX_WAIT_MS);
    }
  }, [view.enabled, quick, documentEpoch, holdsWork, saveInput, canonical, canonicalHash, saveView]);

  const completeRestore = (record: LocalDraftRecord) => {
    const runtime = runtimeRef.current;
    if (!runtime.enabled) return;
    releaseDraft(runtime);
    runtime.lastEpoch = runtime.options.doc.getSnapshot().documentEpoch;
    runtime.cleared = null;
    runtime.options.onSavedCanonicalChange(null);
    takeDraft(runtime, record, setView);
    setView(prev => ({
      ...prev,
      status: 'idle',
      savedAt: null,
      recoverable: prev.recoverable.filter(item => item.id !== record.id),
    }));
  };

  const status: LocalDraftStatus = view.enabled && !quick && holdsWork && saveView === 'not-serializable'
    ? 'not_serializable'
    : view.status;

  return {
    ...view,
    status,
    markConfirmedRestore: completeRestore,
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
      runtime.cleared = canonicalHash ?? saveInput;
      void Promise.all([removeCurrent(runtime), deleteUnheldDrafts()]).then(([ownOk, others]) => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        if (!ownOk || !others.ok) {
          setView(prev => ({ ...prev, status: 'delete_failed' }));
          refreshRecoverable(runtime, setView);
          return;
        }
        setView(prev => ({ ...prev, savedAt: null, status: 'cleared', recoverable: [] }));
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
              status: 'restore_missing',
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
            setView(prev => ({ ...prev, status: 'restore_failed' }));
          }
        })
        .catch(() => {
          if (runtimeRef.current.enabled) {
            setView(prev => ({ ...prev, status: 'restore_failed' }));
          }
        });
    },
    deleteRecoverableDraft(id) {
      const runtime = runtimeRef.current;
      const retryQuotaSave = view.status === 'quota';
      void deleteUnheldDrafts([id]).then(({ ok, skippedLocked }) => {
        if (!ok) {
          setView(prev => ({ ...prev, status: 'delete_failed' }));
          refreshRecoverable(runtime, setView);
          return;
        }
        if (skippedLocked) {
          refreshRecoverable(runtime, setView);
          return;
        }
        setView(prev => ({ ...prev, recoverable: prev.recoverable.filter(item => item.id !== id) }));
        if (retryQuotaSave && runtimeRef.current.enabled) {
          void saveCurrent(runtimeRef.current, setView);
        }
      });
    },
  };
}
