// Opt-in browser-local manuscript draft persistence (IndexedDB + localStorage flag).
// Default OFF: touches zero browser storage (localStorage, sessionStorage, IndexedDB)
// until the user explicitly enables it. Stores only the canonical `.wuwaterm` manuscript
// string — never personal termbases or standalone translation memory. Zero React imports.
import { MAX_V3_WORKFILE_BYTES } from './manuscript.js';
import type { ImportFileLike } from './workbench-model.ts';

export const LOCAL_DRAFT_ENABLED_KEY = 'wuwaterm.localDraftEnabled';
export const LOCAL_DRAFT_TAB_ID_KEY = 'wuwaterm.localDraftTabId';
export const LOCAL_DRAFT_DB_NAME = 'wuwaterm-local-draft';
export const LOCAL_DRAFT_STORE_NAME = 'drafts';
export const LOCAL_DRAFT_CHANNEL_NAME = 'wuwaterm-local-draft';
export const LOCAL_DRAFT_LOCK_PREFIX = 'wuwaterm-local-draft:';
export const LOCAL_DRAFT_DEBOUNCE_MS = 700;
export const MAX_LOCAL_DRAFTS = 8;

export type LocalDraftRecord = {
  id: string;
  updatedAt: number;
  content: string;
  byteLength: number;
  preview: string;
};

export type LocalDraftErrorReason = 'quota' | 'unavailable' | 'too_large' | 'unserializable' | 'corrupted';

export type LocalDraftStatus =
  | { kind: 'off' }
  | { kind: 'idle' }
  | { kind: 'saving' }
  | { kind: 'saved'; updatedAt: number; byteLength: number }
  | { kind: 'cleared' }
  | { kind: 'error'; reason: LocalDraftErrorReason };

export type RecoveryDecision =
  | { kind: 'none' }
  | { kind: 'auto'; draft: LocalDraftRecord; extras: LocalDraftRecord[] }
  | { kind: 'prompt'; drafts: LocalDraftRecord[] };

export type StorageLike = Pick<Storage, 'getItem' | 'setItem' | 'removeItem'>;

export type DraftDbAdapter = {
  readAll(): Promise<LocalDraftRecord[]>;
  put(record: LocalDraftRecord): Promise<void>;
  remove(id: string): Promise<void>;
  deleteDatabase(): Promise<void>;
  close(): void;
};

export type TabLockAdapter = {
  readonly verified: boolean;
  acquire(id: string): Promise<(() => void) | null>;
  heldIds(): Promise<Set<string> | null>;
};

export type DraftChannelAdapter = {
  post(message: { type: 'disabled' | 'enabled' }): void;
  subscribe(listener: (message: { type: 'disabled' | 'enabled' }) => void): () => void;
  close(): void;
};

export type LocalDraftSessionOptions = {
  localStorage?: StorageLike | null;
  sessionStorage?: StorageLike | null;
  db?: DraftDbAdapter;
  locks?: TabLockAdapter;
  channel?: DraftChannelAdapter | null;
  now?: () => number;
  uid?: () => string;
  retryLockDelayMs?: number;
};

const encoder = new TextEncoder();

export function utf8ByteLength(text: string): number {
  return encoder.encode(text).length;
}

/** Wraps stored manuscript JSON as an ImportFileLike so recovery reuses the exact open-manuscript path. */
export function makeDraftFile(content: string): ImportFileLike {
  const bytes = encoder.encode(content);
  return {
    name: 'wuwaterm-local-draft.wuwaterm',
    size: bytes.byteLength,
    arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  };
}

/** Short plain-text preview for recovery banners when multiple drafts or a query conflict exist. */
export function draftPreview(source: string, target: string, maxChars = 60): string {
  const raw = (source.trim() || target.trim()).replace(/\s+/gu, ' ');
  const chars = Array.from(raw);
  return chars.length > maxChars ? `${chars.slice(0, maxChars).join('')}…` : raw;
}

/**
 * Decides whether recoverable local draft(s) can be restored directly or must prompt via an inline banner.
 * Never auto-overwrites existing page work, never hijacks a `?q=` term-lookup visit, and never guesses
 * among multiple crashed-tab drafts or unverified cross-tab locks.
 */
export function decideRecoveryAction(params: {
  own: LocalDraftRecord | null;
  others: readonly LocalDraftRecord[];
  hasUrlQuery: boolean;
  pageHasWork: boolean;
  locksVerified: boolean;
}): RecoveryDecision {
  const { own, others, hasUrlQuery, pageHasWork, locksVerified } = params;
  const all = own ? [own, ...others] : [...others];
  if (all.length === 0) return { kind: 'none' };
  if (pageHasWork || hasUrlQuery) return { kind: 'prompt', drafts: all };
  if (own) return { kind: 'auto', draft: own, extras: [...others] };
  if (locksVerified && others.length === 1) return { kind: 'auto', draft: others[0]!, extras: [] };
  return { kind: 'prompt', drafts: all };
}

export function classifyStorageError(cause: unknown): 'quota' | 'unavailable' {
  const name = cause instanceof Error
    ? cause.name
    : cause && typeof cause === 'object' && 'name' in cause
      ? String((cause as { name?: unknown }).name)
      : '';
  const code = cause && typeof cause === 'object' && 'code' in cause
    ? Number((cause as { code?: unknown }).code)
    : 0;
  if (name === 'QuotaExceededError' || name === 'NS_ERROR_DOM_QUOTA_REACHED' || code === 22 || code === 1014) {
    return 'quota';
  }
  return 'unavailable';
}

function isLocalDraftRecord(value: unknown): value is LocalDraftRecord {
  if (!value || typeof value !== 'object') return false;
  const record = value as Record<string, unknown>;
  return typeof record.id === 'string'
    && record.id.length > 0
    && typeof record.updatedAt === 'number'
    && Number.isFinite(record.updatedAt)
    && typeof record.content === 'string'
    && typeof record.byteLength === 'number'
    && typeof record.preview === 'string';
}

function createBrowserIndexedDbAdapter(): DraftDbAdapter {
  let openPromise: Promise<IDBDatabase> | null = null;
  let openDb: IDBDatabase | null = null;

  function close(): void {
    if (openDb) {
      try { openDb.close(); } catch { /* ignore */ }
      openDb = null;
    }
    openPromise = null;
  }

  function open(): Promise<IDBDatabase> {
    if (openDb) return Promise.resolve(openDb);
    if (openPromise) return openPromise;
    if (typeof indexedDB === 'undefined') {
      return Promise.reject(Object.assign(new Error('IndexedDB unavailable'), { name: 'SecurityError' }));
    }
    openPromise = new Promise<IDBDatabase>((resolve, reject) => {
      let req: IDBOpenDBRequest;
      try {
        req = indexedDB.open(LOCAL_DRAFT_DB_NAME, 1);
      } catch (cause) {
        openPromise = null;
        reject(cause);
        return;
      }
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(LOCAL_DRAFT_STORE_NAME)) {
          db.createObjectStore(LOCAL_DRAFT_STORE_NAME, { keyPath: 'id' });
        }
      };
      req.onsuccess = () => {
        const db = req.result;
        db.onversionchange = () => {
          close();
        };
        openDb = db;
        resolve(db);
      };
      req.onerror = () => {
        openPromise = null;
        reject(req.error ?? new Error('IndexedDB open failed'));
      };
      req.onblocked = () => {
        openPromise = null;
        reject(new Error('IndexedDB open blocked'));
      };
    });
    return openPromise;
  }

  return {
    async readAll(): Promise<LocalDraftRecord[]> {
      const db = await open();
      return new Promise<LocalDraftRecord[]>((resolve, reject) => {
        const tx = db.transaction(LOCAL_DRAFT_STORE_NAME, 'readonly');
        const req = tx.objectStore(LOCAL_DRAFT_STORE_NAME).getAll();
        req.onsuccess = () => {
          const rows = Array.isArray(req.result) ? req.result.filter(isLocalDraftRecord) : [];
          rows.sort((a, b) => b.updatedAt - a.updatedAt);
          resolve(rows);
        };
        req.onerror = () => reject(req.error ?? tx.error ?? new Error('IndexedDB read failed'));
        tx.onabort = () => reject(tx.error ?? req.error ?? new Error('IndexedDB read aborted'));
      });
    },
    async put(record: LocalDraftRecord): Promise<void> {
      const db = await open();
      return new Promise<void>((resolve, reject) => {
        let settled = false;
        const fail = (err: unknown) => {
          if (settled) return;
          settled = true;
          reject(err);
        };
        const tx = db.transaction(LOCAL_DRAFT_STORE_NAME, 'readwrite');
        const req = tx.objectStore(LOCAL_DRAFT_STORE_NAME).put(record);
        req.onerror = () => fail(req.error ?? tx.error ?? new Error('IndexedDB write failed'));
        tx.oncomplete = () => {
          if (settled) return;
          settled = true;
          resolve();
        };
        tx.onerror = () => fail(tx.error ?? req.error ?? new Error('IndexedDB write failed'));
        tx.onabort = () => fail(tx.error ?? req.error ?? new Error('IndexedDB write aborted'));
      });
    },
    async remove(id: string): Promise<void> {
      const db = await open();
      return new Promise<void>((resolve, reject) => {
        const tx = db.transaction(LOCAL_DRAFT_STORE_NAME, 'readwrite');
        tx.objectStore(LOCAL_DRAFT_STORE_NAME).delete(id);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error ?? new Error('IndexedDB delete failed'));
        tx.onabort = () => reject(tx.error ?? new Error('IndexedDB delete aborted'));
      });
    },
    async deleteDatabase(): Promise<void> {
      close();
      if (typeof indexedDB === 'undefined') return;
      await new Promise<void>(resolve => {
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          resolve();
        };
        let req: IDBOpenDBRequest;
        try {
          req = indexedDB.deleteDatabase(LOCAL_DRAFT_DB_NAME);
        } catch {
          finish();
          return;
        }
        req.onsuccess = finish;
        req.onerror = finish;
        req.onblocked = () => { setTimeout(finish, 150); };
      });
    },
    close,
  };
}

function createBrowserTabLockAdapter(): TabLockAdapter {
  const lockManager = typeof navigator !== 'undefined' && navigator.locks && typeof navigator.locks.request === 'function'
    ? navigator.locks
    : null;
  if (!lockManager) {
    return {
      verified: false,
      async acquire() { return () => {}; },
      async heldIds() { return null; },
    };
  }
  return {
    verified: true,
    acquire(id: string): Promise<(() => void) | null> {
      const name = `${LOCAL_DRAFT_LOCK_PREFIX}${id}`;
      return new Promise<(() => void) | null>(resolve => {
        void lockManager.request(name, { ifAvailable: true }, lock => {
          if (!lock) {
            resolve(null);
            return;
          }
          return new Promise<void>(release => {
            resolve(release);
          });
        }).catch(() => {
          resolve(null);
        });
      });
    },
    async heldIds(): Promise<Set<string> | null> {
      if (typeof lockManager.query !== 'function') return null;
      try {
        const state = await lockManager.query();
        const ids = new Set<string>();
        for (const item of state.held ?? []) {
          if (typeof item.name === 'string' && item.name.startsWith(LOCAL_DRAFT_LOCK_PREFIX)) {
            ids.add(item.name.slice(LOCAL_DRAFT_LOCK_PREFIX.length));
          }
        }
        return ids;
      } catch {
        return null;
      }
    },
  };
}

function createBrowserChannelAdapter(): DraftChannelAdapter | null {
  if (typeof BroadcastChannel === 'undefined') return null;
  try {
    const channel = new BroadcastChannel(LOCAL_DRAFT_CHANNEL_NAME);
    return {
      post(message) {
        try { channel.postMessage(message); } catch { /* ignore */ }
      },
      subscribe(listener) {
        const handler = (event: MessageEvent<unknown>) => {
          const data = event.data as { type?: unknown } | null;
          if (data && (data.type === 'disabled' || data.type === 'enabled')) {
            listener({ type: data.type });
          }
        };
        channel.addEventListener('message', handler);
        return () => channel.removeEventListener('message', handler);
      },
      close() {
        try { channel.close(); } catch { /* ignore */ }
      },
    };
  } catch {
    return null;
  }
}

function defaultUid(): string {
  return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `draft-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
}

function safeBrowserStorage(kind: 'localStorage' | 'sessionStorage'): StorageLike | null {
  if (typeof window === 'undefined') return null;
  try {
    return window[kind];
  } catch {
    return null;
  }
}

export type LocalDraftSession = {
  readonly locksVerified: boolean;
  isEnabled(): boolean;
  currentTabId(): string | null;
  enable(): Promise<{ ok: true } | { ok: false; reason: 'quota' | 'unavailable' }>;
  disable(): Promise<void>;
  handleExternalDisable(): void;
  loadRecoverable(): Promise<{ own: LocalDraftRecord | null; others: LocalDraftRecord[]; error?: LocalDraftErrorReason }>;
  claimDraft(id: string): Promise<boolean>;
  save(content: string, preview: string): Promise<{ ok: true; record: LocalDraftRecord } | { ok: false; reason: LocalDraftErrorReason }>;
  deleteOwnDraft(): Promise<void>;
  deleteDraft(id: string): Promise<void>;
  clearOwnAndUnclaimed(): Promise<void>;
  subscribeChannel(listener: (message: { type: 'disabled' | 'enabled' }) => void): () => void;
  dispose(): void;
};

export function createLocalDraftSession(options: LocalDraftSessionOptions = {}): LocalDraftSession {
  const localStore = options.localStorage !== undefined ? options.localStorage : safeBrowserStorage('localStorage');
  const sessionStore = options.sessionStorage !== undefined ? options.sessionStorage : safeBrowserStorage('sessionStorage');
  const db = options.db ?? createBrowserIndexedDbAdapter();
  const locks = options.locks ?? createBrowserTabLockAdapter();
  const channel = options.channel !== undefined ? options.channel : createBrowserChannelAdapter();
  const now = options.now ?? (() => Date.now());
  const uid = options.uid ?? defaultUid;
  const retryLockDelayMs = options.retryLockDelayMs ?? 45;

  let activeTabId: string | null = null;
  let releaseLock: (() => void) | null = null;

  function releaseActiveLock(): void {
    if (releaseLock) {
      try { releaseLock(); } catch { /* ignore */ }
      releaseLock = null;
    }
    activeTabId = null;
  }

  function writeSessionTabId(id: string | null): void {
    if (!sessionStore) return;
    try {
      if (id) sessionStore.setItem(LOCAL_DRAFT_TAB_ID_KEY, id);
      else sessionStore.removeItem(LOCAL_DRAFT_TAB_ID_KEY);
    } catch { /* sessionStorage is optional; in-memory tab id still isolates live tabs */ }
  }

  function readSessionTabId(): string | null {
    if (!sessionStore) return null;
    try {
      const value = sessionStore.getItem(LOCAL_DRAFT_TAB_ID_KEY);
      return value && value.trim() ? value : null;
    } catch {
      return null;
    }
  }

  function isEnabled(): boolean {
    if (!localStore) return false;
    try {
      return localStore.getItem(LOCAL_DRAFT_ENABLED_KEY) === 'true';
    } catch {
      return false;
    }
  }

  async function tryAcquire(id: string, retryOnReload = false): Promise<boolean> {
    if (activeTabId === id && releaseLock) return true;
    let release = await locks.acquire(id);
    if (!release && retryOnReload && retryLockDelayMs > 0) {
      await new Promise<void>(resolve => setTimeout(resolve, retryLockDelayMs));
      release = await locks.acquire(id);
    }
    if (!release) return false;
    releaseActiveLock();
    activeTabId = id;
    releaseLock = release;
    writeSessionTabId(id);
    return true;
  }

  async function ensureOwnTabId(): Promise<string> {
    if (activeTabId && releaseLock) return activeTabId;
    const saved = readSessionTabId();
    if (saved && await tryAcquire(saved, false)) return saved;
    for (let attempt = 0; attempt < 4; attempt += 1) {
      const fresh = uid();
      if (await tryAcquire(fresh, false)) return fresh;
    }
    // Fallback if lock manager unexpectedly refused every candidate: keep an isolated id.
    const fresh = uid();
    activeTabId = fresh;
    writeSessionTabId(fresh);
    return fresh;
  }

  async function deleteIfEmpty(): Promise<void> {
    try {
      const remaining = await db.readAll();
      if (remaining.length === 0) await db.deleteDatabase();
    } catch {
      /* ignore cleanup errors */
    }
  }

  return {
    get locksVerified() { return locks.verified; },
    isEnabled,
    currentTabId: () => activeTabId,

    async enable() {
      if (!localStore) return { ok: false, reason: 'unavailable' };
      try {
        localStore.setItem(LOCAL_DRAFT_ENABLED_KEY, 'true');
        if (localStore.getItem(LOCAL_DRAFT_ENABLED_KEY) !== 'true') {
          return { ok: false, reason: 'unavailable' };
        }
      } catch (cause) {
        return { ok: false, reason: classifyStorageError(cause) };
      }
      await ensureOwnTabId();
      channel?.post({ type: 'enabled' });
      return { ok: true };
    },

    async disable() {
      try { localStore?.removeItem(LOCAL_DRAFT_ENABLED_KEY); } catch { /* ignore */ }
      writeSessionTabId(null);
      releaseActiveLock();
      channel?.post({ type: 'disabled' });
      await db.deleteDatabase();
    },

    handleExternalDisable() {
      writeSessionTabId(null);
      releaseActiveLock();
      db.close();
    },

    async loadRecoverable() {
      if (!isEnabled()) return { own: null, others: [] };
      let rows: LocalDraftRecord[];
      try {
        rows = await db.readAll();
      } catch (cause) {
        return { own: null, others: [], error: classifyStorageError(cause) };
      }
      const savedTabId = readSessionTabId();
      let own: LocalDraftRecord | null = null;
      if (savedTabId) {
        const acquired = await tryAcquire(savedTabId, true);
        if (acquired) {
          own = rows.find(row => row.id === savedTabId) ?? null;
        } else {
          // Another live tab already owns `savedTabId` (e.g. "Duplicate Tab"); allocate a fresh id so we never clobber it.
          writeSessionTabId(null);
          await ensureOwnTabId();
        }
      }
      const held = await locks.heldIds();
      const others = rows.filter(row => {
        if (row.id === activeTabId) return false;
        if (held && held.has(row.id)) return false;
        return true;
      });
      return { own, others };
    },

    async claimDraft(id: string) {
      return tryAcquire(id, false);
    },

    async save(content: string, preview: string) {
      if (!isEnabled()) return { ok: false, reason: 'unavailable' };
      const byteLength = utf8ByteLength(content);
      if (byteLength > MAX_V3_WORKFILE_BYTES) {
        return { ok: false, reason: 'too_large' };
      }
      const id = await ensureOwnTabId();
      const record: LocalDraftRecord = {
        id,
        updatedAt: now(),
        content,
        byteLength,
        preview,
      };
      try {
        await db.put(record);
      } catch (cause) {
        return { ok: false, reason: classifyStorageError(cause) };
      }
      // Best-effort pruning of old unclaimed drafts beyond MAX_LOCAL_DRAFTS; never evicts live tabs' drafts.
      try {
        const all = await db.readAll();
        if (all.length > MAX_LOCAL_DRAFTS) {
          const held = await locks.heldIds();
          const evictable = all
            .filter(row => row.id !== id && !(held && held.has(row.id)))
            .sort((a, b) => a.updatedAt - b.updatedAt);
          let excess = all.length - MAX_LOCAL_DRAFTS;
          for (const victim of evictable) {
            if (excess <= 0) break;
            await db.remove(victim.id);
            excess -= 1;
          }
        }
      } catch {
        /* pruning is best-effort; the saved record already succeeded */
      }
      return { ok: true, record };
    },

    async deleteOwnDraft() {
      const id = activeTabId ?? readSessionTabId();
      if (!id) return;
      try {
        await db.remove(id);
        await deleteIfEmpty();
      } catch {
        /* ignore if DB does not exist */
      }
    },

    async deleteDraft(id: string) {
      try {
        await db.remove(id);
        await deleteIfEmpty();
      } catch {
        /* ignore */
      }
    },

    async clearOwnAndUnclaimed() {
      try {
        const all = await db.readAll();
        const held = await locks.heldIds();
        for (const row of all) {
          if (row.id === activeTabId || !(held && held.has(row.id))) {
            await db.remove(row.id);
          }
        }
        await deleteIfEmpty();
      } catch {
        /* ignore */
      }
    },

    subscribeChannel(listener) {
      return channel ? channel.subscribe(listener) : () => {};
    },

    dispose() {
      releaseActiveLock();
      db.close();
      channel?.close();
    },
  };
}
