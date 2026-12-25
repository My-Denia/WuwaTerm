'use client';

import { useEffect, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  LOCAL_DRAFT_DEBOUNCE_MS, LOCAL_DRAFT_KEY, acquireDraftLock, clearAllDrafts, deleteDraft, draftSnippet,
  isLocalDraftEnabled, localDraftSupported, makeDraftFile, readRecoverableDrafts, setLocalDraftEnabled, writeDraft,
  type LocalDraftRecord,
} from '../../../lib/local-draft';
import { fill, msg } from '../../../lib/messages';
import { numberLocale, type UiLanguage } from '../../../lib/ui-language';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { PendingWorkfile } from '../../../lib/workbench-model';

type Status = 'off' | 'idle' | 'saving' | 'saved' | 'cleared' | 'quota' | 'failed';
type View = { supported: boolean; enabled: boolean; status: Status; savedAt: number | null; recoverable: LocalDraftRecord[] };
export type LocalDraftControls = View & {
  toggleEnabled: (next: boolean) => void; clearStoredDraft: () => void;
  restoreDraft: (record: LocalDraftRecord) => void; deleteRecoverableDraft: (id: string) => void;
  markConfirmedRestore: (record: LocalDraftRecord) => void;
};
type Options = {
  doc: WorkbenchController; holdsWork: boolean; canonical: string | null; computeCanonicalSync: () => string | null;
  saveView: string; onSavedCanonicalChange: (c: string | null) => void; onNeedsConfirm: (w: PendingWorkfile, r: LocalDraftRecord) => void;
};
type Rt = Options & {
  tabId: string; release: (() => void) | null; timer: ReturnType<typeof setTimeout> | null;
  seq: number; enabled: boolean; lastSaved: string | null; cleared: string | null; wroteOwn: boolean; immediate: boolean;
};
type SetView = Dispatch<SetStateAction<View>>;

const stopTimer = (s: Rt) => { if (s.timer !== null) { clearTimeout(s.timer); s.timer = null; } };
const releaseLock = (s: Rt) => { s.release?.(); s.release = null; };
const ensureLock = async (s: Rt) => {
  if (!s.tabId) s.tabId = crypto.randomUUID();
  if (!s.release) s.release = await acquireDraftLock(s.tabId);
  return s.tabId;
};
const resetToOff = (s: Rt, setView: SetView) => {
  stopTimer(s); releaseLock(s);
  Object.assign(s, { seq: s.seq + 1, enabled: false, lastSaved: null, cleared: null, wroteOwn: false });
  setView(v => ({ ...v, enabled: false, status: 'off', savedAt: null, recoverable: [] }));
  s.onSavedCanonicalChange(null);
};
const commitWrite = (s: Rt, setView: SetView, text: string, deleteOldId?: string) => {
  const seq = ++s.seq;
  setView(v => ({ ...v, status: 'saving' }));
  void ensureLock(s).then(id => writeDraft({ id, savedAt: Date.now(), text })).then(res => {
    if (s.seq !== seq) return;
    if (res.ok) {
      Object.assign(s, { lastSaved: text, cleared: null, wroteOwn: true });
      s.onSavedCanonicalChange(text);
      setView(v => ({ ...v, status: 'saved', savedAt: res.savedAt, recoverable: deleteOldId ? v.recoverable.filter(i => i.id !== deleteOldId) : v.recoverable }));
      if (deleteOldId) void deleteDraft(deleteOldId);
    } else if (res.reason === 'disabled') resetToOff(s, setView);
    else { s.onSavedCanonicalChange(null); setView(v => ({ ...v, status: res.reason })); }
  });
};

export function useLocalDraft(options: Options): LocalDraftControls {
  const { doc, holdsWork, canonical, saveView } = options;
  const [view, setView] = useState<View>({ supported: true, enabled: false, status: 'off', savedAt: null, recoverable: [] });
  const rt = useRef<Rt>({ ...options, tabId: '', release: null, timer: null, seq: 0, enabled: false, lastSaved: null, cleared: null, wroteOwn: false, immediate: false });
  useEffect(() => { Object.assign(rt.current, options); });

  useEffect(() => {
    const s = rt.current;
    let cancelled = false;
    void (async () => {
      if (!localDraftSupported()) { if (!cancelled) setView(v => ({ ...v, supported: false })); return; }
      if (!isLocalDraftEnabled()) return;
      const id = await ensureLock(s);
      if (cancelled) { releaseLock(s); return; }
      s.enabled = true;
      setView(v => ({ ...v, enabled: true, status: 'idle' }));
      try { const list = await readRecoverableDrafts(id); if (!cancelled) setView(v => ({ ...v, recoverable: list })); }
      catch { if (!cancelled) setView(v => ({ ...v, status: 'failed' })); }
    })();
    const onStorage = (e: StorageEvent) => {
      if (e.key !== null && e.key !== LOCAL_DRAFT_KEY) return;
      if (!isLocalDraftEnabled()) resetToOff(s, setView);
      else if (!s.enabled) { s.enabled = true; setView(v => ({ ...v, enabled: true, status: 'idle' })); void ensureLock(s); }
    };
    const flush = () => {
      if (!s.enabled || !s.tabId || !s.holdsWork) return;
      const text = s.canonical ?? s.computeCanonicalSync();
      if (!text || text === s.lastSaved || text === s.cleared) return;
      stopTimer(s);
      void writeDraft({ id: s.tabId, savedAt: Date.now(), text });
    };
    const onVis = () => { if (document.visibilityState === 'hidden') flush(); };
    window.addEventListener('storage', onStorage);
    window.addEventListener('pagehide', flush);
    document.addEventListener('visibilitychange', onVis);
    return () => {
      cancelled = true; stopTimer(s); releaseLock(s);
      window.removeEventListener('storage', onStorage);
      window.removeEventListener('pagehide', flush);
      document.removeEventListener('visibilitychange', onVis);
    };
  }, []);

  useEffect(() => {
    const s = rt.current;
    if (!view.enabled) return;
    if (!holdsWork) {
      stopTimer(s);
      if (!s.wroteOwn) return;
      Object.assign(s, { wroteOwn: false, lastSaved: null, cleared: null });
      const seq = ++s.seq;
      void deleteDraft(s.tabId).then(() => {
        if (s.seq === seq && s.enabled) { s.onSavedCanonicalChange(null); setView(v => ({ ...v, savedAt: null, status: 'idle' })); }
      });
      return;
    }
    if (saveView === 'not-serializable' || !canonical || canonical === s.lastSaved || canonical === s.cleared) return;
    stopTimer(s);
    const delay = s.immediate ? 0 : LOCAL_DRAFT_DEBOUNCE_MS;
    s.immediate = false;
    s.timer = setTimeout(() => { s.timer = null; if (s.enabled) commitWrite(s, setView, canonical); }, delay);
    return () => stopTimer(s);
  }, [view.enabled, holdsWork, canonical, saveView]);

  const status: Status = view.enabled && holdsWork && saveView === 'not-serializable' ? 'failed' : view.status;
  const markConfirmedRestore = (record: LocalDraftRecord) => commitWrite(rt.current, setView, record.text, record.id);
  return {
    ...view, status, markConfirmedRestore,
    toggleEnabled(next) {
      const s = rt.current;
      if (!view.supported) return;
      if (!next) { setLocalDraftEnabled(false); resetToOff(s, setView); void clearAllDrafts(); return; }
      const res = setLocalDraftEnabled(true);
      if (!res.ok) { setView(v => ({ ...v, status: res.reason })); return; }
      Object.assign(s, { enabled: true, immediate: s.holdsWork, cleared: null });
      setView(v => ({ ...v, enabled: true, status: 'idle' }));
      void ensureLock(s).then(readRecoverableDrafts).then(list => { if (s.enabled) setView(v => ({ ...v, recoverable: list })); }).catch(() => {});
    },
    clearStoredDraft() {
      const s = rt.current;
      stopTimer(s);
      Object.assign(s, { seq: s.seq + 1, cleared: s.canonical, lastSaved: null, wroteOwn: false });
      s.onSavedCanonicalChange(null);
      setView(v => { for (const item of v.recoverable) void deleteDraft(item.id); return { ...v, savedAt: null, status: 'cleared', recoverable: [] }; });
      if (s.tabId) void deleteDraft(s.tabId);
    },
    restoreDraft(record) {
      void doc.importFile(makeDraftFile(record.text), { localDraft: true }).then(outcome => {
        if (outcome.status === 'imported') markConfirmedRestore(record);
        else if (outcome.status === 'needs_confirm_workfile') rt.current.onNeedsConfirm(outcome.pendingWorkfile, record);
        else if (outcome.status === 'error') setView(v => ({ ...v, status: 'failed' }));
      });
    },
    deleteRecoverableDraft(id) { setView(v => ({ ...v, recoverable: v.recoverable.filter(item => item.id !== id) })); void deleteDraft(id); },
  };
}

const formatTime = (ts: number, lang: UiLanguage) => {
  try { return new Date(ts).toLocaleTimeString(numberLocale(lang), { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }); } catch { return ''; }
};
const draftMeta = (item: LocalDraftRecord, lang: UiLanguage) => [formatTime(item.savedAt, lang), draftSnippet(item.text)].filter(Boolean).join(' · ');

export function LocalDraftBar({ lang, localDraft }: { lang: UiLanguage; localDraft: LocalDraftControls }) {
  const ld = msg(lang).localDraft;
  const { supported, enabled, status, savedAt, recoverable } = localDraft;
  const statusLine = !supported ? ld.unsupported : status === 'off' ? ld.offHint : status === 'idle' ? ld.idleHint
    : status === 'saving' ? ld.saving : status === 'saved' && savedAt !== null ? fill(ld.savedAt, { time: formatTime(savedAt, lang) })
      : status === 'cleared' ? ld.cleared : '';
  const errorLine = status === 'quota' ? ld.errorQuota : status === 'failed' ? ld.errorFailed : '';
  const showClear = enabled && (status === 'saved' || recoverable.length > 0 || status === 'quota' || status === 'failed');

  return (
    <div className="local-draft-area" data-testid="local-draft-area">
      <div className="local-draft-bar">
        <label className="inline-check local-draft-toggle">
          <input type="checkbox" data-testid="local-draft-toggle" disabled={!supported} checked={enabled} onChange={e => localDraft.toggleEnabled(e.target.checked)} />
          <span>{ld.toggleLabel}</span>
        </label>
        {statusLine && <span className="local-draft-status" role="status" data-testid="local-draft-status">{statusLine}</span>}
        {showClear && <button type="button" className="text-button local-draft-clear" data-testid="local-draft-clear" onClick={localDraft.clearStoredDraft}>{ld.clearButton}</button>}
      </div>
      {errorLine && <p className="local-draft-error" role="alert" data-testid="local-draft-error">{errorLine}</p>}
      {recoverable.length > 0 && (
        <div className="local-draft-recovery" role="region" aria-label={ld.recoveryAria} data-testid="local-draft-recovery">
          <p className="local-draft-recovery-title">{ld.recoveryTitle}</p>
          <ul className="local-draft-recovery-list">
            {recoverable.map(item => (
              <li key={item.id} className="local-draft-recovery-item">
                <span className="local-draft-recovery-meta">{draftMeta(item, lang)}</span>
                <span className="local-draft-recovery-actions">
                  <button type="button" className="secondary-button" data-testid="local-draft-restore-btn" onClick={() => localDraft.restoreDraft(item)}>{ld.restoreButton}</button>
                  <button type="button" className="text-button" data-testid="local-draft-delete-item-btn" onClick={() => localDraft.deleteRecoverableDraft(item.id)}>{ld.deleteItemButton}</button>
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
