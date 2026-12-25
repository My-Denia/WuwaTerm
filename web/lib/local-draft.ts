// Opt-in browser-local manuscript draft persistence (IndexedDB + Web Locks + localStorage flag).
// Default OFF: touches zero browser storage until enabled. Zero React imports.
import { MAX_V3_WORKFILE_BYTES } from './manuscript.js';
import type { ImportFileLike } from './workbench-model.ts';

export const LOCAL_DRAFT_KEY = 'wuwaterm.localDraftEnabled';
export const LOCAL_DRAFT_DEBOUNCE_MS = 700;
const DB_NAME = 'wuwaterm-local-draft';
const STORE_NAME = 'drafts';
const LOCK_PREFIX = 'wuwaterm-local-draft:';
const encoder = new TextEncoder();

export type LocalDraftRecord = { id: string; savedAt: number; text: string };
export type DraftWriteResult = { ok: true; savedAt: number } | { ok: false; reason: 'disabled' | 'quota' | 'failed' };

export const isQuotaError = (cause: unknown): boolean => {
  const err = cause as { name?: unknown; code?: unknown } | null;
  return err?.name === 'QuotaExceededError' || err?.name === 'NS_ERROR_DOM_QUOTA_REACHED' || err?.code === 22 || err?.code === 1014;
};

export const localDraftSupported = (): boolean => {
  try {
    if (typeof window === 'undefined' || typeof indexedDB === 'undefined' || !navigator?.locks?.request || !navigator?.locks?.query) return false;
    void window.localStorage.getItem(LOCAL_DRAFT_KEY);
    return true;
  } catch { return false; }
};
export const isLocalDraftEnabled = (): boolean => {
  try { return typeof window !== 'undefined' && window.localStorage.getItem(LOCAL_DRAFT_KEY) === 'true'; } catch { return false; }
};
export const setLocalDraftEnabled = (on: boolean): { ok: true } | { ok: false; reason: 'quota' | 'failed' } => {
  try { if (on) window.localStorage.setItem(LOCAL_DRAFT_KEY, 'true'); else window.localStorage.removeItem(LOCAL_DRAFT_KEY); return { ok: true }; }
  catch (cause) { return { ok: false, reason: isQuotaError(cause) ? 'quota' : 'failed' }; }
};

export const makeDraftFile = (text: string): ImportFileLike => {
  const bytes = encoder.encode(text);
  return { name: 'wuwaterm-local-draft.wuwaterm', size: bytes.byteLength, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
};

export const draftSnippet = (text: string, maxChars = 48): string => {
  try {
    const p = JSON.parse(text) as { source?: unknown; target?: unknown } | null;
    const raw = (typeof p?.source === 'string' && p.source.trim()) || (typeof p?.target === 'string' && p.target.trim()) || '';
    const chars = Array.from(raw.replace(/\s+/gu, ' '));
    return chars.length > maxChars ? `${chars.slice(0, maxChars).join('')}…` : chars.join('');
  } catch { return ''; }
};

export const acquireDraftLock = (id: string): Promise<() => void> => new Promise(resolve => {
  void navigator.locks.request(`${LOCK_PREFIX}${id}`, () => new Promise<void>(release => { resolve(release); })).catch(() => resolve(() => {}));
});

async function withStore<T>(mode: IDBTransactionMode, run: (store: IDBObjectStore) => IDBRequest<T> | void): Promise<T> {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => { if (!req.result.objectStoreNames.contains(STORE_NAME)) req.result.createObjectStore(STORE_NAME, { keyPath: 'id' }); };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  try {
    return await new Promise<T>((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, mode);
      const req = run(tx.objectStore(STORE_NAME));
      let result = undefined as T;
      if (req) req.onsuccess = () => { result = req.result; };
      tx.oncomplete = () => resolve(result);
      tx.onerror = tx.onabort = () => reject(tx.error ?? req?.error);
    });
  } finally { db.close(); }
}

export async function readRecoverableDrafts(ownId: string): Promise<LocalDraftRecord[]> {
  if (!isLocalDraftEnabled()) return [];
  const [rows, state] = await Promise.all([withStore<LocalDraftRecord[]>('readonly', s => s.getAll()), navigator.locks.query()]);
  const held = new Set((state.held ?? []).flatMap(i => (i.name?.startsWith(LOCK_PREFIX) ? [i.name.slice(LOCK_PREFIX.length)] : [])));
  return (rows ?? []).filter(r => r && typeof r.id === 'string' && typeof r.savedAt === 'number' && typeof r.text === 'string' && r.id !== ownId && !held.has(r.id)).sort((a, b) => b.savedAt - a.savedAt);
}

export async function writeDraft(record: LocalDraftRecord): Promise<DraftWriteResult> {
  if (!isLocalDraftEnabled()) return { ok: false, reason: 'disabled' };
  if (encoder.encode(record.text).length > MAX_V3_WORKFILE_BYTES) return { ok: false, reason: 'failed' };
  try { await withStore('readwrite', s => { s.put(record); }); }
  catch (cause) { return { ok: false, reason: isQuotaError(cause) ? 'quota' : 'failed' }; }
  if (!isLocalDraftEnabled()) { await clearAllDrafts(); return { ok: false, reason: 'disabled' }; }
  return { ok: true, savedAt: record.savedAt };
}

export const deleteDraft = (id: string): Promise<void> => withStore('readwrite', s => { s.delete(id); }).catch(() => {});
export const clearAllDrafts = (): Promise<void> => withStore('readwrite', s => { s.clear(); }).catch(() => {});
