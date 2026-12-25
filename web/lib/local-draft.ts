// Opt-in browser-local manuscript draft persistence (IndexedDB + Web Locks + localStorage flag).
// Default OFF: touches zero browser storage until enabled. Zero React imports.
import { MAX_V3_WORKFILE_BYTES } from './manuscript.js';
import { numberLocale, type UiLanguage } from './ui-language.ts';
import type { ImportFileLike } from './workbench-model.ts';

export const LOCAL_DRAFT_KEY = 'wuwaterm.localDraftEnabled';
export const LOCAL_DRAFT_DEBOUNCE_MS = 700;
export const LOCAL_DRAFT_MAX_WAIT_MS = 5000;

const DB_NAME = 'wuwaterm-local-draft';
const STORE_NAME = 'drafts';
const LOCK_PREFIX = 'wuwaterm-local-draft:';
const encoder = new TextEncoder();

export type LocalDraftRecord = {
  id: string;
  savedAt: number;
  text: string;
};

export type LocalDraftSummary = {
  id: string;
  savedAt: number;
  snippet: string;
};

export type DraftWriteResult =
  | { ok: true; savedAt: number }
  | { ok: false; reason: 'disabled' | 'quota' | 'failed' };

function isQuotaError(cause: unknown): boolean {
  const err = cause as { name?: unknown; code?: unknown } | null;
  return (
    err?.name === 'QuotaExceededError'
    || err?.name === 'NS_ERROR_DOM_QUOTA_REACHED'
    || err?.code === 22
    || err?.code === 1014
  );
}

export function localDraftSupported(): boolean {
  try {
    if (
      typeof window === 'undefined'
      || typeof indexedDB === 'undefined'
      || !navigator?.locks?.request
      || !navigator?.locks?.query
    ) {
      return false;
    }
    void window.localStorage.getItem(LOCAL_DRAFT_KEY);
    return true;
  } catch {
    return false;
  }
}

export function isLocalDraftEnabled(): boolean {
  try {
    return typeof window !== 'undefined' && window.localStorage.getItem(LOCAL_DRAFT_KEY) === 'true';
  } catch {
    return false;
  }
}

export function setLocalDraftEnabled(
  enabled: boolean,
): { ok: true } | { ok: false; reason: 'quota' | 'failed' } {
  try {
    if (enabled) {
      window.localStorage.setItem(LOCAL_DRAFT_KEY, 'true');
    } else {
      window.localStorage.removeItem(LOCAL_DRAFT_KEY);
    }
    return { ok: true };
  } catch (cause) {
    return { ok: false, reason: isQuotaError(cause) ? 'quota' : 'failed' };
  }
}

export function makeDraftFile(text: string): ImportFileLike {
  const bytes = encoder.encode(text);
  return {
    name: 'wuwaterm-local-draft.wuwaterm',
    size: bytes.byteLength,
    arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  };
}

function extractSnippet(text: string, maxChars = 48): string {
  try {
    const parsed = JSON.parse(text) as { source?: unknown; target?: unknown } | null;
    const raw = (typeof parsed?.source === 'string' && parsed.source.trim())
      || (typeof parsed?.target === 'string' && parsed.target.trim())
      || '';
    const chars = Array.from(raw.replace(/\s+/gu, ' '));
    return chars.length > maxChars ? `${chars.slice(0, maxChars).join('')}…` : chars.join('');
  } catch {
    return '';
  }
}

/** Same-day timestamps show time only; earlier days include date and time via locale formatting. */
export function formatDraftTimestamp(
  timestamp: number,
  lang: UiLanguage,
  now = Date.now(),
): string {
  try {
    const date = new Date(timestamp);
    const current = new Date(now);
    const locale = numberLocale(lang);
    const sameDay = date.getFullYear() === current.getFullYear()
      && date.getMonth() === current.getMonth()
      && date.getDate() === current.getDate();
    if (sameDay) {
      return date.toLocaleTimeString(locale, {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
      });
    }
    return date.toLocaleString(locale, {
      ...(date.getFullYear() === current.getFullYear() ? {} : { year: 'numeric' }),
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  } catch {
    return '';
  }
}

export function tryAcquireDraftLock(id: string): Promise<(() => void) | null> {
  return new Promise(resolve => {
    void navigator.locks
      .request(`${LOCK_PREFIX}${id}`, { ifAvailable: true }, lock => {
        if (!lock) {
          resolve(null);
          return;
        }
        return new Promise<void>(release => {
          resolve(release);
        });
      })
      .catch(() => {
        resolve(null);
      });
  });
}

function isLocalDraftRecord(row: unknown): row is LocalDraftRecord {
  if (!row || typeof row !== 'object') return false;
  const candidate = row as Record<string, unknown>;
  return (
    typeof candidate.id === 'string'
    && typeof candidate.savedAt === 'number'
    && typeof candidate.text === 'string'
  );
}

function withStore<T>(
  mode: IDBTransactionMode,
  run: (store: IDBObjectStore) => IDBRequest<T> | void,
): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const open = indexedDB.open(DB_NAME, 1);
    open.onupgradeneeded = () => {
      if (!open.result.objectStoreNames.contains(STORE_NAME)) {
        open.result.createObjectStore(STORE_NAME, { keyPath: 'id' });
      }
    };
    open.onerror = () => reject(open.error);
    open.onsuccess = () => {
      const db = open.result;
      const transaction = mode === 'readwrite'
        ? db.transaction(STORE_NAME, mode, { durability: 'strict' })
        : db.transaction(STORE_NAME, mode);
      const request = run(transaction.objectStore(STORE_NAME));
      let result = undefined as T;
      if (request) {
        request.onsuccess = () => {
          result = request.result;
        };
      }
      transaction.oncomplete = () => {
        db.close();
        resolve(result);
      };
      const fail = () => {
        db.close();
        reject(transaction.error ?? request?.error);
      };
      transaction.onerror = fail;
      transaction.onabort = fail;
    };
  });
}

export async function readRecoverableDrafts(ownId: string): Promise<LocalDraftSummary[]> {
  if (!isLocalDraftEnabled()) return [];
  const [rows, lockState] = await Promise.all([
    withStore<unknown[]>('readonly', store => store.getAll()),
    navigator.locks.query(),
  ]);
  const heldIds = new Set<string>();
  for (const item of lockState.held ?? []) {
    if (item.name?.startsWith(LOCK_PREFIX)) {
      heldIds.add(item.name.slice(LOCK_PREFIX.length));
    }
  }
  return (rows ?? [])
    .filter(isLocalDraftRecord)
    .filter(row => row.id !== ownId && !heldIds.has(row.id))
    .sort((a, b) => b.savedAt - a.savedAt)
    .map(row => ({
      id: row.id,
      savedAt: row.savedAt,
      snippet: extractSnippet(row.text),
    }));
}

export async function readDraftText(id: string): Promise<string | null> {
  const row = await withStore<unknown>('readonly', store => store.get(id));
  return isLocalDraftRecord(row) ? row.text : null;
}

export async function writeDraft(record: LocalDraftRecord): Promise<DraftWriteResult> {
  if (!isLocalDraftEnabled()) return { ok: false, reason: 'disabled' };
  if (
    record.text.length * 3 > MAX_V3_WORKFILE_BYTES
    && encoder.encode(record.text).length > MAX_V3_WORKFILE_BYTES
  ) {
    return { ok: false, reason: 'failed' };
  }
  try {
    await withStore<void>('readwrite', store => {
      store.put(record);
    });
  } catch (cause) {
    return { ok: false, reason: isQuotaError(cause) ? 'quota' : 'failed' };
  }
  // Re-check after write: if another tab turned the switch off mid-write, clear the table immediately.
  if (!isLocalDraftEnabled()) {
    await clearAllDrafts();
    return { ok: false, reason: 'disabled' };
  }
  return { ok: true, savedAt: record.savedAt };
}

async function runWrite(run: (store: IDBObjectStore) => void): Promise<boolean> {
  try {
    await withStore<void>('readwrite', run);
    return true;
  } catch {
    return false;
  }
}

export function deleteDrafts(ids: readonly string[]): Promise<boolean> {
  if (ids.length === 0) return Promise.resolve(true);
  return runWrite(store => {
    for (const id of ids) {
      store.delete(id);
    }
  });
}

export function clearAllDrafts(): Promise<boolean> {
  return runWrite(store => {
    store.clear();
  });
}
