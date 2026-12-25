'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS,
  LOCAL_DRAFT_KEY,
  LOCAL_DRAFT_MAX_WAIT_MS,
  clearAllDrafts,
  deleteDrafts,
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
  computeCanonicalAsync: () => Promise<string | null>;
  saveView: string;
  onSavedCanonicalChange: (canonical: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, summary: LocalDraftSummary) => void;
};

type DraftRuntime = {
  options: UseLocalDraftOptions;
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

async function loadRecoverable(
  runtime: DraftRuntime,
  setView: SetView,
  isActive: () => boolean,
): Promise<void> {
  try {
    await ensureLock(runtime);
    if (!isActive()) {
      releaseLock(runtime);
      return;
    }
    const list = await readRecoverableDrafts(runtime.tabId);
    if (isActive()) {
      setView(prev => ({ ...prev, recoverable: list }));
    }
  } catch {
    if (isActive()) {
      setView(prev => ({ ...prev, status: 'failed' }));
    }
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
  runtime.options.onSavedCanonicalChange(null);
}

/** Single unified save path for timers, toggle-on, and visibilitychange. */
async function saveCurrent(runtime: DraftRuntime, setView: SetView): Promise<void> {
  const { quick, holdsWork, canonical, computeCanonicalAsync, saveView } = runtime.options;
  if (!runtime.enabled || quick || !holdsWork) return;
  stopTimers(runtime);
  if (!runtime.tabId) {
    runtime.tabId = crypto.randomUUID();
  }
  const seq = ++runtime.seq;
  const text = canonical ?? await computeCanonicalAsync();
  if (!runtime.enabled || runtime.options.quick || !runtime.options.holdsWork || runtime.seq !== seq) {
    return;
  }
  if (!text) {
    if (saveView === 'not-serializable' || runtime.options.saveView === 'not-serializable') {
      runtime.options.onSavedCanonicalChange(null);
      setView(prev => ({ ...prev, status: 'failed' }));
    }
    return;
  }
  if (text === runtime.lastSaved || text === runtime.cleared) return;

  setView(prev => ({ ...prev, status: 'saving' }));
  const result = await writeDraft({ id: runtime.tabId, savedAt: Date.now(), text });
  if (runtime.seq !== seq) {
    if (!runtime.options.holdsWork && runtime.tabId) {
      void deleteDrafts([runtime.tabId]);
    }
    return;
  }
  if (result.ok) {
    runtime.lastSaved = text;
    runtime.cleared = null;
    if (runtime.options.canonical === text) {
      stopTimers(runtime);
    }
    runtime.options.onSavedCanonicalChange(text);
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

/** Takes over a restored draft's id and lock directly so no duplicate record is written or deleted. */
async function adoptRestoredRecord(
  runtime: DraftRuntime,
  setView: SetView,
  summary: LocalDraftSummary,
  restoredText?: string,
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
  const text = restoredText ?? runtime.options.canonical ?? await runtime.options.computeCanonicalAsync();
  if (!runtime.enabled) return;
  runtime.lastSaved = acquired ? text : null;
  runtime.cleared = null;
  runtime.options.onSavedCanonicalChange(acquired ? text : null);
  setView(prev => ({
    ...prev,
    status: acquired ? 'saved' : 'idle',
    savedAt: acquired ? summary.savedAt : null,
    recoverable: prev.recoverable.filter(item => item.id !== summary.id),
  }));
  if (!acquired) {
    void saveCurrent(runtime, setView);
  }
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
    options,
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
    runtimeRef.current.options = options;
  });

  useEffect(() => {
    const runtime = runtimeRef.current;
    let cancelled = false;

    void Promise.resolve().then(() => {
      if (cancelled) return;
      if (!localDraftSupported()) {
        setView(prev => ({ ...prev, supported: false }));
      } else if (isLocalDraftEnabled()) {
        runtime.enabled = true;
        setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
        void loadRecoverable(runtime, setView, () => !cancelled && runtime.enabled);
      }
    });

    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== LOCAL_DRAFT_KEY) return;
      if (!isLocalDraftEnabled()) {
        resetToOff(runtime, setView);
        void clearAllDrafts();
      } else if (!runtime.enabled) {
        runtime.enabled = true;
        setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
        void ensureLock(runtime);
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
      stopTimers(runtime);
      releaseLock(runtime);
      window.removeEventListener('storage', onStorage);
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
      const seq = ++runtime.seq;
      if (runtime.lastSaved === null) return;
      const ownId = runtime.tabId;
      runtime.lastSaved = null;
      runtime.cleared = null;
      void deleteDrafts([ownId]).then(ok => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        runtime.options.onSavedCanonicalChange(null);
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

  const markConfirmedRestore = (summary: LocalDraftSummary, restoredText?: string) => {
    void adoptRestoredRecord(runtimeRef.current, setView, summary, restoredText);
  };

  return {
    ...view,
    status,
    markConfirmedRestore: summary => markConfirmedRestore(summary),
    toggleEnabled(next) {
      const runtime = runtimeRef.current;
      if (!view.supported) return;
      if (!next) {
        setLocalDraftEnabled(false);
        resetToOff(runtime, setView);
        void clearAllDrafts();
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
      void loadRecoverable(runtime, setView, () => runtime.enabled);
      if (runtime.options.holdsWork && !runtime.options.quick) {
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
        runtime.cleared = runtime.options.canonical;
        runtime.lastSaved = null;
        runtime.options.onSavedCanonicalChange(null);
        setView(prev => ({ ...prev, savedAt: null, status: 'cleared', recoverable: [] }));
      });
    },
    restoreDraft(summary) {
      void readDraftText(summary.id)
        .then(async text => {
          if (text === null) return { status: 'error' as const, text: null };
          const outcome = await doc.importFile(makeDraftFile(text), { localDraft: true });
          return { ...outcome, text };
        })
        .then(outcome => {
          if (outcome.status === 'imported') {
            markConfirmedRestore(summary, outcome.text ?? undefined);
          } else if (outcome.status === 'needs_confirm_workfile') {
            runtimeRef.current.options.onNeedsConfirm(outcome.pendingWorkfile, summary);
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
