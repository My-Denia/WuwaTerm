'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS,
  LOCAL_DRAFT_KEY,
  LOCAL_DRAFT_MAX_WAIT_MS,
  clearAllDrafts,
  deleteDraft,
  deleteUnheldDrafts,
  isLocalDraftEnabled,
  localDraftSupported,
  makeDraftFile,
  readDraftText,
  readRecoverableDrafts,
  setLocalDraftEnabled,
  tryAcquireDraftLock,
  writeDraft,
  type LocalDraftSummary,
} from '../../../lib/local-draft';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { Draft, PendingWorkfile } from '../../../lib/workbench-model';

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
  markConfirmedRestore: (summary: LocalDraftSummary) => void;
};

type UseLocalDraftOptions = {
  doc: WorkbenchController;
  quick: boolean;
  documentEpoch: number;
  holdsWork: boolean;
  draft: Draft;
  canonical: string | null;
  computeCanonicalAsync: () => Promise<string | null>;
  saveView: string;
  onSavedCanonicalChange: (canonical: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, summary: LocalDraftSummary) => void;
};

type DraftRuntime = {
  options: UseLocalDraftOptions;
  activeId: string;
  lastEpoch: number;
  debounceTimer: ReturnType<typeof setTimeout> | null;
  maxWaitTimer: ReturnType<typeof setTimeout> | null;
  seq: number;
  enabled: boolean;
  lastSaved: string | null;
  cleared: string | null;
  restoring: boolean;
  pendingRestore: { id: string; text: string } | null;
};

type SetView = Dispatch<SetStateAction<LocalDraftView>>;

function stopTimers(runtime: DraftRuntime): void {
  if (runtime.debounceTimer !== null) {
    clearTimeout(runtime.debounceTimer);
    runtime.debounceTimer = null;
  }
  if (runtime.maxWaitTimer !== null) {
    clearTimeout(runtime.maxWaitTimer);
    runtime.maxWaitTimer = null;
  }
}

function resetToOff(
  runtime: DraftRuntime,
  setActiveId: Dispatch<SetStateAction<string>>,
  setView: SetView,
  status: 'off' | 'delete_failed' = 'off',
): void {
  stopTimers(runtime);
  runtime.seq += 1;
  runtime.enabled = false;
  runtime.activeId = '';
  runtime.lastSaved = null;
  runtime.cleared = null;
  runtime.pendingRestore = null;
  setActiveId('');
  setView(prev => ({
    ...prev,
    enabled: false,
    status,
    savedAt: null,
    recoverable: [],
  }));
  runtime.options.onSavedCanonicalChange(null);
}

/** Single unified save path for timers, toggle-on, and visibilitychange. */
async function saveCurrent(
  runtime: DraftRuntime,
  setActiveId: Dispatch<SetStateAction<string>>,
  setView: SetView,
): Promise<void> {
  const { quick, holdsWork, canonical, computeCanonicalAsync, saveView } = runtime.options;
  if (!runtime.enabled || quick || !holdsWork || !runtime.activeId) return;
  stopTimers(runtime);
  const seq = ++runtime.seq;
  const targetId = runtime.activeId;
  const text = canonical ?? await computeCanonicalAsync();
  if (!runtime.enabled || runtime.options.quick || !runtime.options.holdsWork || runtime.seq !== seq) {
    return;
  }
  if (!text) {
    if (saveView === 'not-serializable' || runtime.options.saveView === 'not-serializable') {
      runtime.options.onSavedCanonicalChange(null);
      setView(prev => ({ ...prev, status: 'not_serializable' }));
    }
    return;
  }
  if (text === runtime.lastSaved || text === runtime.cleared) return;

  setView(prev => ({ ...prev, status: 'saving' }));
  const result = await writeDraft({ id: targetId, savedAt: Date.now(), text });
  if (runtime.seq !== seq) {
    if (!runtime.options.holdsWork && targetId === runtime.activeId) {
      void deleteDraft(targetId);
    }
    return;
  }
  if (result.ok) {
    runtime.lastSaved = text;
    runtime.cleared = null;
    runtime.options.onSavedCanonicalChange(text);
    setView(prev => ({ ...prev, status: 'saved', savedAt: result.savedAt }));
    return;
  }
  if (result.reason === 'disabled') {
    resetToOff(runtime, setActiveId, setView);
    return;
  }
  const errorStatus = result.reason;
  runtime.options.onSavedCanonicalChange(null);
  setView(prev => ({ ...prev, status: errorStatus }));
}

export function useLocalDraft(options: UseLocalDraftOptions): LocalDraftControls {
  const { doc, quick, documentEpoch, holdsWork, draft, canonical, saveView } = options;
  const [activeId, setActiveId] = useState('');
  const [view, setView] = useState<LocalDraftView>({
    supported: true,
    enabled: false,
    status: 'off',
    savedAt: null,
    recoverable: [],
  });
  const runtimeRef = useRef<DraftRuntime>({
    options,
    activeId: '',
    lastEpoch: documentEpoch,
    debounceTimer: null,
    maxWaitTimer: null,
    seq: 0,
    enabled: false,
    lastSaved: null,
    cleared: null,
    restoring: false,
    pendingRestore: null,
  });

  useEffect(() => {
    runtimeRef.current.options = options;
  });

  // Hold one Web Lock for the current document's draft id; releasing it on switch leaves the old draft recoverable.
  useEffect(() => {
    if (!view.enabled || !activeId) return;
    const runtime = runtimeRef.current;
    let cancelled = false;
    let release: (() => void) | null = null;

    void (async () => {
      const acquired = await tryAcquireDraftLock(activeId);
      if (cancelled) {
        acquired?.();
        return;
      }
      if (!acquired) {
        // Another live tab already owns this draft id; switch this page to a fresh record id.
        const freshId = crypto.randomUUID();
        runtime.activeId = freshId;
        runtime.lastSaved = null;
        runtime.options.onSavedCanonicalChange(null);
        setActiveId(freshId);
        return;
      }
      release = acquired;
      try {
        const list = await readRecoverableDrafts(activeId);
        if (!cancelled) {
          setView(prev => ({ ...prev, recoverable: list }));
        }
      } catch {
        if (!cancelled) {
          setView(prev => ({ ...prev, status: 'failed' }));
        }
      }
    })();

    return () => {
      cancelled = true;
      release?.();
    };
  }, [view.enabled, activeId]);

  useEffect(() => {
    const runtime = runtimeRef.current;
    let cancelled = false;

    void Promise.resolve().then(() => {
      if (cancelled) return;
      if (!localDraftSupported()) {
        setView(prev => ({ ...prev, supported: false }));
      } else if (isLocalDraftEnabled()) {
        const id = crypto.randomUUID();
        runtime.enabled = true;
        runtime.activeId = id;
        setActiveId(id);
        setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      }
    });

    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== LOCAL_DRAFT_KEY) return;
      if (!isLocalDraftEnabled()) {
        resetToOff(runtime, setActiveId, setView);
        void clearAllDrafts().then(ok => {
          if (!ok && !runtime.enabled) {
            setView(prev => ({ ...prev, status: 'delete_failed' }));
          }
        });
      } else if (!runtime.enabled) {
        const id = crypto.randomUUID();
        runtime.enabled = true;
        runtime.activeId = id;
        setActiveId(id);
        setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      }
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        void saveCurrent(runtime, setActiveId, setView);
      }
    };

    window.addEventListener('storage', onStorage);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      cancelled = true;
      stopTimers(runtime);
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

    if (!holdsWork) {
      runtime.lastEpoch = documentEpoch;
      stopTimers(runtime);
      const seq = ++runtime.seq;
      if (runtime.lastSaved === null) return;
      const ownId = runtime.activeId;
      runtime.lastSaved = null;
      runtime.cleared = null;
      void deleteDraft(ownId).then(ok => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        runtime.options.onSavedCanonicalChange(null);
        setView(prev => ({ ...prev, savedAt: null, status: ok ? 'idle' : 'delete_failed' }));
      });
      return;
    }

    // Replacing the manuscript (import, undo across replace) releases the old draft record and starts a new id.
    if (documentEpoch !== runtime.lastEpoch) {
      runtime.lastEpoch = documentEpoch;
      if (!runtime.restoring) {
        runtime.seq += 1;
        stopTimers(runtime);
        const nextId = crypto.randomUUID();
        runtime.activeId = nextId;
        runtime.lastSaved = null;
        runtime.cleared = null;
        runtime.options.onSavedCanonicalChange(null);
        queueMicrotask(() => {
          if (runtime.activeId === nextId && runtime.enabled) {
            setActiveId(nextId);
            setView(prev => ({ ...prev, status: 'idle', savedAt: null }));
          }
        });
      }
    }

    if (quick || saveView === 'not-serializable') {
      stopTimers(runtime);
      return;
    }

    const dirty = canonical === null || (canonical !== runtime.lastSaved && canonical !== runtime.cleared);
    if (!dirty) {
      stopTimers(runtime);
      return;
    }

    // Start the max-wait timer on the first dirty edit and never reset it until a save fires.
    if (runtime.maxWaitTimer === null) {
      runtime.maxWaitTimer = setTimeout(() => {
        runtime.maxWaitTimer = null;
        void saveCurrent(runtime, setActiveId, setView);
      }, LOCAL_DRAFT_MAX_WAIT_MS);
    }

    if (runtime.debounceTimer !== null) {
      clearTimeout(runtime.debounceTimer);
      runtime.debounceTimer = null;
    }
    if (canonical !== null) {
      runtime.debounceTimer = setTimeout(() => {
        runtime.debounceTimer = null;
        void saveCurrent(runtime, setActiveId, setView);
      }, LOCAL_DRAFT_DEBOUNCE_MS);
    }
  }, [view.enabled, quick, documentEpoch, holdsWork, draft, canonical, saveView]);

  const completeRestore = (summary: LocalDraftSummary, text?: string) => {
    const runtime = runtimeRef.current;
    const restoredText = text
      ?? (runtime.pendingRestore?.id === summary.id ? runtime.pendingRestore.text : null);
    runtime.pendingRestore = null;
    runtime.seq += 1;
    stopTimers(runtime);
    runtime.lastEpoch = runtime.options.doc.getSnapshot().documentEpoch;
    runtime.activeId = summary.id;
    runtime.lastSaved = restoredText;
    runtime.cleared = null;
    runtime.options.onSavedCanonicalChange(restoredText);
    setActiveId(summary.id);
    setView(prev => ({
      ...prev,
      status: 'saved',
      savedAt: summary.savedAt,
      recoverable: prev.recoverable.filter(item => item.id !== summary.id),
    }));
  };

  const refreshRecoverable = (ownId: string) => {
    void readRecoverableDrafts(ownId)
      .then(list => {
        if (runtimeRef.current.enabled && runtimeRef.current.activeId === ownId) {
          setView(prev => ({ ...prev, recoverable: list }));
        }
      })
      .catch(() => {});
  };

  const status: LocalDraftStatus = view.enabled && !quick && holdsWork && saveView === 'not-serializable'
    ? 'not_serializable'
    : view.status;

  return {
    ...view,
    status,
    markConfirmedRestore: summary => completeRestore(summary),
    toggleEnabled(next) {
      const runtime = runtimeRef.current;
      if (!view.supported) return;
      if (!next) {
        setLocalDraftEnabled(false);
        resetToOff(runtime, setActiveId, setView);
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
      const id = crypto.randomUUID();
      runtime.enabled = true;
      runtime.activeId = id;
      runtime.cleared = null;
      runtime.lastEpoch = runtime.options.documentEpoch;
      setActiveId(id);
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      if (runtime.options.holdsWork && !runtime.options.quick) {
        void saveCurrent(runtime, setActiveId, setView);
      }
    },
    clearStoredDraft() {
      const runtime = runtimeRef.current;
      stopTimers(runtime);
      const seq = ++runtime.seq;
      const ownId = runtime.activeId;
      const otherIds = view.recoverable.map(item => item.id);
      void Promise.all([deleteDraft(ownId), deleteUnheldDrafts(otherIds)]).then(([ownOk, others]) => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        if (!ownOk || !others.ok) {
          setView(prev => ({ ...prev, status: 'delete_failed' }));
          refreshRecoverable(ownId);
          return;
        }
        runtime.cleared = runtime.options.canonical;
        runtime.lastSaved = null;
        runtime.options.onSavedCanonicalChange(null);
        setView(prev => ({ ...prev, savedAt: null, status: 'cleared', recoverable: [] }));
        if (others.skippedLocked) {
          refreshRecoverable(ownId);
        }
      });
    },
    restoreDraft(summary) {
      const runtime = runtimeRef.current;
      void readDraftText(summary.id)
        .then(async text => {
          if (text === null) {
            setView(prev => ({
              ...prev,
              status: 'restore_missing',
              recoverable: prev.recoverable.filter(item => item.id !== summary.id),
            }));
            return;
          }
          runtime.restoring = true;
          try {
            const outcome = await doc.importFile(makeDraftFile(text), { localDraft: true });
            if (outcome.status === 'imported') {
              completeRestore(summary, text);
            } else if (outcome.status === 'needs_confirm_workfile') {
              runtime.pendingRestore = { id: summary.id, text };
              runtime.options.onNeedsConfirm(outcome.pendingWorkfile, summary);
            } else if (outcome.status === 'error') {
              setView(prev => ({ ...prev, status: 'restore_failed' }));
            }
          } finally {
            runtime.restoring = false;
          }
        })
        .catch(() => {
          setView(prev => ({ ...prev, status: 'restore_failed' }));
        });
    },
    deleteRecoverableDraft(id) {
      const ownId = runtimeRef.current.activeId;
      void deleteUnheldDrafts([id]).then(({ ok, skippedLocked }) => {
        if (!ok) {
          setView(prev => ({ ...prev, status: 'delete_failed' }));
          refreshRecoverable(ownId);
          return;
        }
        if (skippedLocked) {
          refreshRecoverable(ownId);
          return;
        }
        setView(prev => ({ ...prev, recoverable: prev.recoverable.filter(item => item.id !== id) }));
      });
    },
  };
}
