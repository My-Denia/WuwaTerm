'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS,
  LOCAL_DRAFT_KEY,
  MAX_UNCLAIMED_DRAFTS,
  acquireDraftLock,
  clearAllDrafts,
  deleteDraft,
  deleteDrafts,
  isLocalDraftEnabled,
  localDraftSupported,
  makeDraftFile,
  readRecoverableDrafts,
  setLocalDraftEnabled,
  writeDraft,
  type LocalDraftRecord,
} from '../../../lib/local-draft';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { PendingWorkfile } from '../../../lib/workbench-model';

export type LocalDraftStatus = 'off' | 'idle' | 'saving' | 'saved' | 'cleared' | 'quota' | 'failed';

type LocalDraftView = {
  supported: boolean;
  enabled: boolean;
  status: LocalDraftStatus;
  savedAt: number | null;
  recoverable: LocalDraftRecord[];
};

export type LocalDraftControls = LocalDraftView & {
  toggleEnabled: (next: boolean) => void;
  clearStoredDraft: () => void;
  restoreDraft: (record: LocalDraftRecord) => void;
  deleteRecoverableDraft: (id: string) => void;
  markConfirmedRestore: (record: LocalDraftRecord) => void;
};

type UseLocalDraftOptions = {
  doc: WorkbenchController;
  holdsWork: boolean;
  canonical: string | null;
  computeCanonicalSync: () => string | null;
  saveView: string;
  onSavedCanonicalChange: (canonical: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, record: LocalDraftRecord) => void;
};

type DraftRuntime = UseLocalDraftOptions & {
  tabId: string;
  releaseLock: (() => void) | null;
  timer: ReturnType<typeof setTimeout> | null;
  seq: number;
  enabled: boolean;
  lastSaved: string | null;
  cleared: string | null;
  wroteOwn: boolean;
  immediate: boolean;
};

type SetView = Dispatch<SetStateAction<LocalDraftView>>;

function stopTimer(runtime: DraftRuntime): void {
  if (runtime.timer !== null) {
    clearTimeout(runtime.timer);
    runtime.timer = null;
  }
}

function releaseLock(runtime: DraftRuntime): void {
  runtime.releaseLock?.();
  runtime.releaseLock = null;
}

async function ensureLock(runtime: DraftRuntime): Promise<string> {
  if (!runtime.tabId) {
    runtime.tabId = crypto.randomUUID();
  }
  if (!runtime.releaseLock) {
    runtime.releaseLock = await acquireDraftLock(runtime.tabId);
  }
  return runtime.tabId;
}

function resetToOff(runtime: DraftRuntime, setView: SetView): void {
  stopTimer(runtime);
  releaseLock(runtime);
  runtime.seq += 1;
  runtime.enabled = false;
  runtime.lastSaved = null;
  runtime.cleared = null;
  runtime.wroteOwn = false;
  setView(prev => ({
    ...prev,
    enabled: false,
    status: 'off',
    savedAt: null,
    recoverable: [],
  }));
  runtime.onSavedCanonicalChange(null);
}

async function readAndPruneRecoverable(ownId: string): Promise<LocalDraftRecord[]> {
  const unlocked = await readRecoverableDrafts(ownId);
  const staleIds = unlocked.slice(MAX_UNCLAIMED_DRAFTS).map(item => item.id);
  if (staleIds.length > 0) {
    void deleteDrafts(staleIds);
  }
  return unlocked.slice(0, MAX_UNCLAIMED_DRAFTS);
}

function commitWrite(
  runtime: DraftRuntime,
  setView: SetView,
  text: string,
  deleteOldId?: string,
): void {
  const seq = ++runtime.seq;
  setView(prev => ({ ...prev, status: 'saving' }));
  void ensureLock(runtime)
    .then(id => writeDraft({ id, savedAt: Date.now(), text }))
    .then(result => {
      if (runtime.seq !== seq) return;
      if (result.ok) {
        runtime.lastSaved = text;
        runtime.cleared = null;
        runtime.wroteOwn = true;
        runtime.onSavedCanonicalChange(text);
        setView(prev => ({
          ...prev,
          status: 'saved',
          savedAt: result.savedAt,
          recoverable: deleteOldId
            ? prev.recoverable.filter(item => item.id !== deleteOldId)
            : prev.recoverable,
        }));
        if (deleteOldId) {
          void deleteDraft(deleteOldId);
        }
        return;
      }
      if (result.reason === 'disabled') {
        resetToOff(runtime, setView);
        return;
      }
      const errorStatus = result.reason;
      runtime.onSavedCanonicalChange(null);
      setView(prev => ({ ...prev, status: errorStatus }));
    });
}

export function useLocalDraft(options: UseLocalDraftOptions): LocalDraftControls {
  const { doc, holdsWork, canonical, saveView } = options;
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
    releaseLock: null,
    timer: null,
    seq: 0,
    enabled: false,
    lastSaved: null,
    cleared: null,
    wroteOwn: false,
    immediate: false,
  });

  useEffect(() => {
    runtimeRef.current.doc = options.doc;
    runtimeRef.current.holdsWork = options.holdsWork;
    runtimeRef.current.canonical = options.canonical;
    runtimeRef.current.computeCanonicalSync = options.computeCanonicalSync;
    runtimeRef.current.saveView = options.saveView;
    runtimeRef.current.onSavedCanonicalChange = options.onSavedCanonicalChange;
    runtimeRef.current.onNeedsConfirm = options.onNeedsConfirm;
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
      const id = await ensureLock(runtime);
      if (cancelled) {
        releaseLock(runtime);
        return;
      }
      runtime.enabled = true;
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      try {
        const list = await readAndPruneRecoverable(id);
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
      } else if (!runtime.enabled) {
        runtime.enabled = true;
        setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
        void ensureLock(runtime);
      }
    };

    const flush = () => {
      if (!runtime.enabled || !runtime.tabId || !runtime.holdsWork) return;
      const text = runtime.canonical ?? runtime.computeCanonicalSync();
      if (!text || text === runtime.lastSaved || text === runtime.cleared) return;
      stopTimer(runtime);
      void writeDraft({ id: runtime.tabId, savedAt: Date.now(), text });
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        flush();
      }
    };

    window.addEventListener('storage', onStorage);
    window.addEventListener('pagehide', flush);
    document.addEventListener('visibilitychange', onVisibilityChange);
    return () => {
      cancelled = true;
      stopTimer(runtime);
      releaseLock(runtime);
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('pagehide', flush);
      document.removeEventListener('visibilitychange', onVisibilityChange);
    };
  }, []);

  useEffect(() => {
    const runtime = runtimeRef.current;
    if (!view.enabled) return;

    if (!holdsWork) {
      stopTimer(runtime);
      if (!runtime.wroteOwn) return;
      runtime.wroteOwn = false;
      runtime.lastSaved = null;
      runtime.cleared = null;
      const seq = ++runtime.seq;
      void deleteDraft(runtime.tabId).then(() => {
        if (runtime.seq !== seq || !runtime.enabled) return;
        runtime.onSavedCanonicalChange(null);
        setView(prev => ({ ...prev, savedAt: null, status: 'idle' }));
      });
      return;
    }

    if (
      saveView === 'not-serializable'
      || !canonical
      || canonical === runtime.lastSaved
      || canonical === runtime.cleared
    ) {
      return;
    }

    stopTimer(runtime);
    const delay = runtime.immediate ? 0 : LOCAL_DRAFT_DEBOUNCE_MS;
    runtime.immediate = false;
    runtime.timer = setTimeout(() => {
      runtime.timer = null;
      if (runtime.enabled) {
        commitWrite(runtime, setView, canonical);
      }
    }, delay);
    return () => stopTimer(runtime);
  }, [view.enabled, holdsWork, canonical, saveView]);

  const status: LocalDraftStatus = view.enabled && holdsWork && saveView === 'not-serializable'
    ? 'failed'
    : view.status;

  const markConfirmedRestore = (record: LocalDraftRecord) => {
    commitWrite(runtimeRef.current, setView, record.text, record.id);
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
      runtime.immediate = runtime.holdsWork;
      runtime.cleared = null;
      setView(prev => ({ ...prev, enabled: true, status: 'idle' }));
      void ensureLock(runtime)
        .then(readAndPruneRecoverable)
        .then(list => {
          if (runtime.enabled) {
            setView(prev => ({ ...prev, recoverable: list }));
          }
        })
        .catch(() => {});
    },
    clearStoredDraft() {
      const runtime = runtimeRef.current;
      stopTimer(runtime);
      runtime.seq += 1;
      runtime.cleared = runtime.canonical;
      runtime.lastSaved = null;
      runtime.wroteOwn = false;
      runtime.onSavedCanonicalChange(null);
      setView(prev => {
        const idsToDelete = [
          ...prev.recoverable.map(item => item.id),
          ...(runtime.tabId ? [runtime.tabId] : []),
        ];
        void deleteDrafts(idsToDelete);
        return { ...prev, savedAt: null, status: 'cleared', recoverable: [] };
      });
    },
    restoreDraft(record) {
      void doc.importFile(makeDraftFile(record.text), { localDraft: true }).then(outcome => {
        if (outcome.status === 'imported') {
          markConfirmedRestore(record);
        } else if (outcome.status === 'needs_confirm_workfile') {
          runtimeRef.current.onNeedsConfirm(outcome.pendingWorkfile, record);
        } else if (outcome.status === 'error') {
          setView(prev => ({ ...prev, status: 'failed' }));
        }
      });
    },
    deleteRecoverableDraft(id) {
      setView(prev => ({ ...prev, recoverable: prev.recoverable.filter(item => item.id !== id) }));
      void deleteDraft(id);
    },
  };
}
