'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS,
  LOCAL_DRAFT_ENABLED_KEY,
  createLocalDraftSession,
  decideRecoveryAction,
  draftPreview,
  makeDraftFile,
  type LocalDraftRecord,
  type LocalDraftSession,
  type LocalDraftStatus,
} from '../../../lib/local-draft';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { Draft, PendingWorkfile } from '../../../lib/workbench-model';

const FLUSH_SYNC_CHAR_CAP = 4000;

export type LocalDraftControls = {
  enabled: boolean;
  status: LocalDraftStatus;
  recoverable: readonly LocalDraftRecord[];
  toggleEnabled: (next: boolean) => void;
  clearStoredDraft: () => void;
  restoreDraft: (record: LocalDraftRecord) => void;
  deleteRecoverableDraft: (id: string) => void;
  dismissRecoverable: () => void;
  markConfirmedRestore: (record: LocalDraftRecord) => void;
};

export function useLocalDraft(options: {
  doc: WorkbenchController;
  holdsWork: boolean;
  canonical: string | null;
  computeCanonicalSync: () => string | null;
  saveView: string;
  draft: Draft;
  onSavedCanonicalChange: (canonical: string | null) => void;
  onNeedsConfirm: (workfile: PendingWorkfile, record: LocalDraftRecord) => void;
}): LocalDraftControls {
  const { doc, holdsWork, canonical, computeCanonicalSync, saveView, draft, onSavedCanonicalChange, onNeedsConfirm } = options;

  const [enabled, setEnabled] = useState(false);
  const [status, setStatus] = useState<LocalDraftStatus>({ kind: 'off' });
  const [recoverable, setRecoverable] = useState<LocalDraftRecord[]>([]);

  const sessionRef = useRef<LocalDraftSession | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const saveSeqRef = useRef(0);
  const enabledRef = useRef(false);
  const lastSavedCanonicalRef = useRef<string | null>(null);
  const clearedCanonicalRef = useRef<string | null>(null);
  const hadSavedInSessionRef = useRef(false);
  const immediateNextSaveRef = useRef(false);
  const latestStateRef = useRef({ holdsWork, canonical, source: draft.source, target: draft.target });
  const computeCanonicalSyncRef = useRef(computeCanonicalSync);
  const onSavedChangeRef = useRef(onSavedCanonicalChange);
  const onNeedsConfirmRef = useRef(onNeedsConfirm);

  useEffect(() => {
    latestStateRef.current = { holdsWork, canonical, source: draft.source, target: draft.target };
  }, [holdsWork, canonical, draft.source, draft.target]);

  useEffect(() => {
    computeCanonicalSyncRef.current = computeCanonicalSync;
    onSavedChangeRef.current = onSavedCanonicalChange;
    onNeedsConfirmRef.current = onNeedsConfirm;
  }, [computeCanonicalSync, onSavedCanonicalChange, onNeedsConfirm]);

  const cancelPendingSave = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
  }, []);

  const reportSavedCanonical = useCallback((value: string | null) => {
    onSavedChangeRef.current(value);
  }, []);

  // Mount: check opt-in flag; only open IndexedDB when already enabled.
  useEffect(() => {
    const session = createLocalDraftSession();
    sessionRef.current = session;
    let cancelled = false;

    const applyExternalDisable = () => {
      cancelPendingSave();
      saveSeqRef.current += 1;
      enabledRef.current = false;
      lastSavedCanonicalRef.current = null;
      clearedCanonicalRef.current = null;
      hadSavedInSessionRef.current = false;
      session.handleExternalDisable();
      setEnabled(false);
      setStatus({ kind: 'off' });
      setRecoverable([]);
      reportSavedCanonical(null);
    };

    const applyExternalEnable = () => {
      if (enabledRef.current) return;
      enabledRef.current = true;
      setEnabled(true);
      setStatus({ kind: 'idle' });
    };

    const unsubChannel = session.subscribeChannel(message => {
      if (cancelled) return;
      if (message.type === 'disabled') applyExternalDisable();
      else if (message.type === 'enabled') applyExternalEnable();
    });

    const onStorage = (event: StorageEvent) => {
      if (cancelled) return;
      if (event.key !== null && event.key !== LOCAL_DRAFT_ENABLED_KEY) return;
      if (event.newValue === 'true') applyExternalEnable();
      else applyExternalDisable();
    };
    window.addEventListener('storage', onStorage);

    const flushOnHide = () => {
      if (cancelled || !enabledRef.current) return;
      const { holdsWork: hasWork, canonical: curCanonical, source, target } = latestStateRef.current;
      if (!hasWork) return;
      let content = curCanonical;
      if (!content && source.length + target.length < FLUSH_SYNC_CHAR_CAP) {
        content = computeCanonicalSyncRef.current();
      }
      if (!content || content === lastSavedCanonicalRef.current || content === clearedCanonicalRef.current) return;
      cancelPendingSave();
      void session.save(content, draftPreview(source, target));
    };

    const onVisibilityChange = () => {
      if (document.visibilityState === 'hidden') flushOnHide();
    };
    window.addEventListener('pagehide', flushOnHide);
    document.addEventListener('visibilitychange', onVisibilityChange);

    void (async () => {
      const on = session.isEnabled();
      if (cancelled) return;
      enabledRef.current = on;
      setEnabled(on);
      if (!on) {
        setStatus({ kind: 'off' });
        reportSavedCanonical(null);
        return;
      }
      setStatus({ kind: 'idle' });
      const { own, others, error } = await session.loadRecoverable();
      if (cancelled) return;
      if (error) {
        setStatus({ kind: 'error', reason: error });
        return;
      }
      const snap = doc.getSnapshot();
      const pageHasWork = snap.sourceRevision > 0
        || snap.targetRevision > 0
        || snap.documentEpoch > 0
        || latestStateRef.current.holdsWork;
      const hasUrlQuery = Boolean(new URLSearchParams(window.location.search).get('q')?.trim());
      const decision = decideRecoveryAction({
        own,
        others,
        hasUrlQuery,
        pageHasWork,
        locksVerified: session.locksVerified,
      });
      if (decision.kind === 'none') return;
      if (decision.kind === 'prompt') {
        setRecoverable(decision.drafts);
        return;
      }
      const target = decision.draft;
      if (session.currentTabId() !== target.id) {
        const claimed = await session.claimDraft(target.id);
        if (cancelled) return;
        if (!claimed) {
          if (decision.extras.length > 0) setRecoverable(decision.extras);
          return;
        }
      }
      const outcome = await doc.importFile(makeDraftFile(target.content), { localDraft: true });
      if (cancelled) return;
      if (outcome.status === 'imported') {
        lastSavedCanonicalRef.current = target.content;
        clearedCanonicalRef.current = null;
        hadSavedInSessionRef.current = true;
        reportSavedCanonical(target.content);
        setStatus({ kind: 'saved', updatedAt: target.updatedAt, byteLength: target.byteLength });
        if (decision.extras.length > 0) setRecoverable(decision.extras);
      } else if (outcome.status === 'needs_confirm_workfile') {
        setRecoverable([target, ...decision.extras]);
      } else if (outcome.status === 'error') {
        setStatus({ kind: 'error', reason: 'corrupted' });
        if (decision.extras.length > 0) setRecoverable(decision.extras);
      }
    })();

    return () => {
      cancelled = true;
      cancelPendingSave();
      unsubChannel();
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('pagehide', flushOnHide);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      session.dispose();
      if (sessionRef.current === session) sessionRef.current = null;
    };
  }, [doc, cancelPendingSave, reportSavedCanonical]);

  // Debounced auto-save when enabled; also deletes this tab's stored draft if the manuscript was cleared.
  useEffect(() => {
    if (!enabled) return;
    const session = sessionRef.current;
    if (!session) return;

    if (!holdsWork) {
      cancelPendingSave();
      if (hadSavedInSessionRef.current) {
        hadSavedInSessionRef.current = false;
        lastSavedCanonicalRef.current = null;
        clearedCanonicalRef.current = null;
        const seq = ++saveSeqRef.current;
        void session.deleteOwnDraft().then(() => {
          if (saveSeqRef.current !== seq || !enabledRef.current) return;
          reportSavedCanonical(null);
          setStatus({ kind: 'idle' });
        });
      }
      return;
    }

    if (saveView === 'not-serializable') {
      cancelPendingSave();
      const seq = ++saveSeqRef.current;
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        if (saveSeqRef.current !== seq || !enabledRef.current) return;
        reportSavedCanonical(null);
        setStatus({ kind: 'error', reason: 'unserializable' });
      }, 0);
      return () => cancelPendingSave();
    }

    if (canonical === null) return;
    if (canonical === lastSavedCanonicalRef.current || canonical === clearedCanonicalRef.current) return;

    cancelPendingSave();
    const delay = immediateNextSaveRef.current ? 0 : LOCAL_DRAFT_DEBOUNCE_MS;
    immediateNextSaveRef.current = false;
    const contentToSave = canonical;
    const preview = draftPreview(draft.source, draft.target);
    const seq = ++saveSeqRef.current;

    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      if (saveSeqRef.current !== seq || !enabledRef.current) return;
      setStatus({ kind: 'saving' });
      void session.save(contentToSave, preview).then(result => {
        if (saveSeqRef.current !== seq || !enabledRef.current) return;
        if (result.ok) {
          lastSavedCanonicalRef.current = contentToSave;
          clearedCanonicalRef.current = null;
          hadSavedInSessionRef.current = true;
          reportSavedCanonical(contentToSave);
          setStatus({ kind: 'saved', updatedAt: result.record.updatedAt, byteLength: result.record.byteLength });
        } else {
          reportSavedCanonical(null);
          setStatus({ kind: 'error', reason: result.reason });
        }
      });
    }, delay);

    return () => cancelPendingSave();
  }, [enabled, holdsWork, canonical, saveView, draft.source, draft.target, cancelPendingSave, reportSavedCanonical]);

  const toggleEnabled = useCallback((next: boolean) => {
    const session = sessionRef.current;
    if (!session) return;
    cancelPendingSave();
    saveSeqRef.current += 1;
    if (next) {
      void session.enable().then(res => {
        if (!res.ok) {
          enabledRef.current = false;
          setEnabled(false);
          reportSavedCanonical(null);
          setStatus({ kind: 'error', reason: res.reason });
          return;
        }
        enabledRef.current = true;
        immediateNextSaveRef.current = latestStateRef.current.holdsWork;
        clearedCanonicalRef.current = null;
        setEnabled(true);
        setStatus({ kind: 'idle' });
      });
      return;
    }
    enabledRef.current = false;
    lastSavedCanonicalRef.current = null;
    clearedCanonicalRef.current = null;
    hadSavedInSessionRef.current = false;
    setEnabled(false);
    setRecoverable([]);
    reportSavedCanonical(null);
    setStatus({ kind: 'off' });
    void session.disable();
  }, [cancelPendingSave, reportSavedCanonical]);

  const clearStoredDraft = useCallback(() => {
    const session = sessionRef.current;
    if (!session) return;
    cancelPendingSave();
    saveSeqRef.current += 1;
    clearedCanonicalRef.current = latestStateRef.current.canonical;
    lastSavedCanonicalRef.current = null;
    hadSavedInSessionRef.current = false;
    reportSavedCanonical(null);
    setRecoverable([]);
    setStatus(enabledRef.current ? { kind: 'cleared' } : { kind: 'off' });
    void session.clearOwnAndUnclaimed();
  }, [cancelPendingSave, reportSavedCanonical]);

  const markConfirmedRestore = useCallback((record: LocalDraftRecord) => {
    const session = sessionRef.current;
    if (session) void session.claimDraft(record.id);
    lastSavedCanonicalRef.current = record.content;
    clearedCanonicalRef.current = null;
    hadSavedInSessionRef.current = true;
    reportSavedCanonical(record.content);
    setStatus({ kind: 'saved', updatedAt: record.updatedAt, byteLength: record.byteLength });
    setRecoverable(prev => prev.filter(item => item.id !== record.id));
  }, [reportSavedCanonical]);

  const restoreDraft = useCallback((record: LocalDraftRecord) => {
    const session = sessionRef.current;
    if (!session) return;
    void (async () => {
      const outcome = await doc.importFile(makeDraftFile(record.content), { localDraft: true });
      if (outcome.status === 'imported') {
        markConfirmedRestore(record);
      } else if (outcome.status === 'needs_confirm_workfile') {
        onNeedsConfirmRef.current(outcome.pendingWorkfile, record);
      } else if (outcome.status === 'error') {
        setStatus({ kind: 'error', reason: 'corrupted' });
      }
    })();
  }, [doc, markConfirmedRestore]);

  const deleteRecoverableDraft = useCallback((id: string) => {
    const session = sessionRef.current;
    if (!session) return;
    setRecoverable(prev => prev.filter(item => item.id !== id));
    void session.deleteDraft(id);
  }, []);

  const dismissRecoverable = useCallback(() => {
    setRecoverable([]);
  }, []);

  return {
    enabled,
    status,
    recoverable,
    toggleEnabled,
    clearStoredDraft,
    restoreDraft,
    deleteRecoverableDraft,
    dismissRecoverable,
    markConfirmedRestore,
  };
}
