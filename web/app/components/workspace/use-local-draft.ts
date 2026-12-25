'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS,
  LOCAL_DRAFT_KEY,
  LOCAL_DRAFT_MAX_WAIT_MS,
  clearAllDrafts,
  closeDraftDb,
  deleteDrafts,
  isLocalDraftEnabled,
  localDraftSupported,
  makeDraftFile,
  openDraftDb,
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
  | 'restore_failed';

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
  holdsWork: boolean;
  draft: Draft;
  canonical: string | null;
  computeCanonicalSync: () => string | null;
  computeCanonicalAsync: () => Promise<string | null>;
  saveView: string;
  onSavedCanonicalChange: (canonical: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, summary: LocalDraftSummary) => void;
};

type DraftRuntime = UseLocalDraftOptions & {
  tabId: string;
  lockPromise: Promise<void> | null;
  releaseLock: (() => void) | null;
  debounceTimer: ReturnType<typeof setTimeout> | null;
  maxWaitTimer: ReturnType<typeof setTimeout> | null;
  seq: number;
  enabled: boolean;
  lastSaved: string | null;
  cleared: string | null;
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

function releaseLock(runtime: DraftRuntime): void {
  runtime.releaseLock?.();
  runtime.releaseLock = null;
  runtime.lockPromise = null;
}

/** Acquires this page's exclusive Web Lock once; concurrent callers share the same promise. */
function ensureLock(runtime: DraftRuntime): Promise<void> {
  if (!runtime.tabId) {
    runtime.tabId = crypto.randomUUID();
  }
  if (runtime.lockPromise) return runtime.lockPromise;
  const targetId = runtime.tabId;
  runtime.lockPromise = tryAcquireDraftLock(targetId).then(release => {
    if (runtime.tabId !== targetId || !runtime.enabled) {
      release?.();
      return;
    }
    runtime.releaseLock = release;
  });
  return runtime.lockPromise;
}

/** Takes over a restored draft's id and lock directly so no duplicate record is written or deleted. */
async function adoptRestoredRecord(
  runtime: DraftRuntime,
  setView: SetView,
  summary: LocalDraftSummary,
): Promise<void> {
  const previousTabId = runtime.tabId;
  const hadOwnRecord = runtime.lastSaved !== null && previousTabId !== '' && previousTabId !== summary.id;
  const acquired = await tryAcquireDraftLock(summary.id);
  if (!runtime.enabled) {
    acquired?.();
    return;
  }
  if (acquired) {
    releaseLock(runtime);
    runtime.tabId = summary.id;
    runtime.releaseLock = acquired;
    runtime.lockPromise = Promise.resolve();
    if (hadOwnRecord) {
      void deleteDrafts([previousTabId]);
    }
  }
  const text = runtime.canonical ?? await runtime.computeCanonicalAsync();
  if (!runtime.enabled) return;
  runtime.lastSaved = acquired ? text : null;
  runtime.cleared = null;
  runtime.onSavedCanonicalChange(acquired ? text : null);
  setView(prev => ({
    ...prev,
    status: acquired ? 'saved' : 'idle',
    savedAt: acquired ? summary.savedAt : null,
    recoverable: prev.recoverable.filter(item => item.id !== summary.id),
  }));
  if (!acquired && text) {
    void saveCurrent(runtime, setView, { text });
  }
}

function resetToOff(runtime: DraftRuntime, setView: SetView): void {
  stopTimers(runtime);
  releaseLock(runtime);
  runtime.seq += 1;
  runtime.enabled = false;
  runtime.lastSaved = null;
  runtime.cleared = null;
  setView(prev => ({
    ...prev,
    enabled: false,
    status: 'off',
    savedAt: null,
    recoverable: [],
  }));
  runtime.onSavedCanonicalChange(null);
}

/** Single unified save path for timers, toggle-on, visibilitychange, and pagehide. */
async function saveCurrent(
  runtime: DraftRuntime,
  setView: SetView,
  options: { sync?: boolean; text?: string } = {},
): Promise<void> {
  if (!runtime.enabled || runtime.quick || !runtime.holdsWork) return;
  stopTimers(runtime);
  if (!runtime.tabId) {
    runtime.tabId = crypto.randomUUID();
  }
  const seq = ++runtime.seq;
  let text = options.text ?? runtime.canonical;
  if (!text) {
    text = options.sync
      ? runtime.computeCanonicalSync()
      : await runtime.computeCanonicalAsync();
  }
  if (!runtime.enabled || runtime.quick || !runtime.holdsWork || runtime.seq !== seq) return;
  if (!text) {
    if (runtime.saveView === 'not-serializable') {
      runtime.onSavedCanonicalChange(null);
      setView(prev => ({ ...prev, status: 'failed' }));
    }
    return;
  }
  if (text === runtime.lastSaved || text === runtime.cleared) return;

  setView(prev => ({ ...prev, status: 'saving' }));
  // Write does not wait for the lock promise: openDb is kept open so pagehide queues put() synchronously.
  const result = await writeDraft({ id: runtime.tabId, savedAt: Date.now(), text });
  if (runtime.seq !== seq) {
    if (!runtime.holdsWork && runtime.tabId) {
      void deleteDrafts([runtime.tabId]);
    }
    return;
  }
  if (result.ok) {
    runtime.lastSaved = text;
    runtime.cleared = null;
    if (runtime.canonical === text) {
      stopTimers(runtime);
    }
    runtime.onSavedCanonicalChange(text);
    setView(prev => ({ ...prev, status: 'saved', savedAt: result.savedAt }));
    return;
  }
  if (result.reason === 'disabled') {
    resetToOff(runtime, setView);
    return;
  }
  const errorStatus = result.reason;
  runtime.onSavedCanonicalChange(null);
  setView(prev => ({ ...prev, status: errorStatus }));
}

export function useLocalDraft(options: UseLocalDraftOptions): LocalDraftControls {
  const { doc, quick, holdsWork, draft, canonical, saveView } = options;
  const [view, setView] = useState<LocalDraftView>({
    supported: true,
    enabled: false,
    status: 'off',
    savedAt: null,
    recoverable: [],
  });
  const runtimeRef = useRef<DraftRuntime>({
    ...options,
    tabId: '',
    lockPromise: null,
    releaseLock: null,
    debounceTimer: null,
    maxWaitTimer: null,
    seq: 0,
    enabled: false,
    lastSaved: null,
    cleared: null,
  });

  useEffect(() => {
    const runtime = runtimeRef.current;
    runtime.doc = options.doc;
    runtime.quick = options.quick;
    runtime.holdsWork = options.holdsWork;
    runtime.draft = options.draft;
    runtime.canonical = options.canonical;
    runtime.computeCanonicalSync = options.computeCanonicalSync;
    runtime.computeCanonicalAsync = options.computeCanonicalAsync;
    runtime.saveView = options.saveView;
    runtime.onSavedCanonicalChange = options.onSavedCanonicalChange;
    runtime.onNeedsConfirm = options.onNeedsConfirm;
  });

  useEffect(() => {
    const runtime = runtimeRef.current;
    let cancelled = false;

    void (async () => {
      if (!localDraftSupported()) {
        if (!cancelled) {
          setView(prev => ({ ...prev, supported: false }));
        }
        return;
      }
      if (!isLocalDraftEnabled()) return;
      runtime.enabled = true;
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      void ensureLock(runtime);
      try {
        await openDraftDb();
        await ensureLock(runtime);
        if (cancelled) {
          releaseLock(runtime);
          return;
        }
        const list = await readRecoverableDrafts(runtime.tabId);
        if (!cancelled) {
          setView(prev => ({ ...prev, recoverable: list }));
        }
      } catch {
        if (!cancelled) {
          setView(prev => ({ ...prev, status: 'failed' }));
        }
      }
    })();

    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== LOCAL_DRAFT_KEY) return;
      if (!isLocalDraftEnabled()) {
        resetToOff(runtime, setView);
        void clearAllDrafts().then(() => closeDraftDb());
      } else if (!runtime.enabled) {
        runtime.enabled = true;
        setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
        void openDraftDb().catch(() => {});
        void ensureLock(runtime);
      }
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        void saveCurrent(runtime, setView);
      }
    };

    const onPageHide = () => {
      void saveCurrent(runtime, setView, { sync: true });
    };

    window.addEventListener('storage', onStorage);
    window.addEventListener('pagehide', onPageHide);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      cancelled = true;
      stopTimers(runtime);
      releaseLock(runtime);
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('pagehide', onPageHide);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, []);

  useEffect(() => {
    const runtime = runtimeRef.current;
    if (!view.enabled || quick) {
      stopTimers(runtime);
      return;
    }

    if (!holdsWork) {
      stopTimers(runtime);
      if (runtime.lastSaved === null) return;
      const ownId = runtime.tabId;
      runtime.lastSaved = null;
      runtime.cleared = null;
      const seq = ++runtime.seq;
      void deleteDrafts([ownId]).then(ok => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        runtime.onSavedCanonicalChange(null);
        setView(prev => ({ ...prev, savedAt: null, status: ok ? 'idle' : 'failed' }));
      });
      return;
    }

    if (saveView === 'not-serializable') {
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
        void saveCurrent(runtime, setView);
      }, LOCAL_DRAFT_MAX_WAIT_MS);
    }

    if (runtime.debounceTimer !== null) {
      clearTimeout(runtime.debounceTimer);
      runtime.debounceTimer = null;
    }
    if (canonical !== null) {
      runtime.debounceTimer = setTimeout(() => {
        runtime.debounceTimer = null;
        void saveCurrent(runtime, setView);
      }, LOCAL_DRAFT_DEBOUNCE_MS);
    }
  }, [view.enabled, quick, holdsWork, draft, canonical, saveView]);

  const status: LocalDraftStatus = view.enabled && !quick && holdsWork && saveView === 'not-serializable'
    ? 'failed'
    : view.status;

  const markConfirmedRestore = (summary: LocalDraftSummary) => {
    void adoptRestoredRecord(runtimeRef.current, setView, summary);
  };

  return {
    ...view,
    status,
    markConfirmedRestore,
    toggleEnabled(next) {
      const runtime = runtimeRef.current;
      if (!view.supported) return;
      if (!next) {
        setLocalDraftEnabled(false);
        resetToOff(runtime, setView);
        void clearAllDrafts().then(() => closeDraftDb());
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
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      void ensureLock(runtime);
      void openDraftDb()
        .then(() => ensureLock(runtime))
        .then(() => readRecoverableDrafts(runtime.tabId))
        .then(list => {
          if (runtime.enabled) {
            setView(prev => ({ ...prev, recoverable: list }));
          }
        })
        .catch(() => {});
      if (runtime.holdsWork && !runtime.quick) {
        void saveCurrent(runtime, setView);
      }
    },
    clearStoredDraft() {
      const runtime = runtimeRef.current;
      stopTimers(runtime);
      const seq = ++runtime.seq;
      const idsToDelete = [
        ...view.recoverable.map(item => item.id),
        ...(runtime.tabId ? [runtime.tabId] : []),
      ];
      void deleteDrafts(idsToDelete).then(ok => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        if (!ok) {
          setView(prev => ({ ...prev, status: 'failed' }));
          return;
        }
        runtime.cleared = runtime.canonical;
        runtime.lastSaved = null;
        runtime.onSavedCanonicalChange(null);
        setView(prev => ({ ...prev, savedAt: null, status: 'cleared', recoverable: [] }));
      });
    },
    restoreDraft(summary) {
      void readDraftText(summary.id)
        .then(text => {
          if (text === null) return { status: 'error' as const };
          return doc.importFile(makeDraftFile(text), { localDraft: true });
        })
        .then(outcome => {
          if (outcome.status === 'imported') {
            markConfirmedRestore(summary);
          } else if (outcome.status === 'needs_confirm_workfile') {
            runtimeRef.current.onNeedsConfirm(outcome.pendingWorkfile, summary);
          } else if (outcome.status === 'error') {
            setView(prev => ({ ...prev, status: 'restore_failed' }));
          }
        })
        .catch(() => {
          setView(prev => ({ ...prev, status: 'restore_failed' }));
        });
    },
    deleteRecoverableDraft(id) {
      void deleteDrafts([id]).then(ok => {
        if (ok) {
          setView(prev => ({ ...prev, recoverable: prev.recoverable.filter(item => item.id !== id) }));
        } else {
          setView(prev => ({ ...prev, status: 'failed' }));
        }
      });
    },
  };
}
