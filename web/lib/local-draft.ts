// Opt-in browser-local manuscript draft persistence (IndexedDB + Web Locks + localStorage flag).
// Default OFF: touches zero browser storage until enabled. Zero React imports.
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
  snippet?: string;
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
  const name = (cause as { name?: unknown } | null)?.name;
  return name === 'QuotaExceededError' || name === 'NS_ERROR_DOM_QUOTA_REACHED';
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

/** Admit each digest once, including writes still waiting for a lock or already failed. */
export function draftWriteAction(
  result: { digest: string | null; capExceeded?: boolean },
  attempted: string | null,
) {
  if (result.digest !== null && result.digest === attempted) return 'skip';
  return result.capExceeded ? 'too_large' : 'write';
}

export function draftSnippet(source: string, target: string): string {
  for (const text of [source, target]) {
    let snippet = '';
    let length = 0;
    let space = false;
    for (const char of text) {
      if (/\s/u.test(char)) {
        space = length > 0;
        continue;
      }
      if (space && length < 48) {
        snippet += ' ';
        length++;
      }
      if (length === 48) return snippet + '…';
      snippet += char;
      length++;
      space = false;
    }
    if (snippet) return snippet;
  }
  return '';
}

// Only drafts from before previews were stored need to unpack the workfile.
function legacySnippet(text: string): string {
  try {
    const { source, target } = JSON.parse(text);
    return draftSnippet(typeof source === 'string' ? source : '', typeof target === 'string' ? target : '');
  } catch {
    return '';
  }
}

export function formatDraftTimestamp(timestamp: number, lang: UiLanguage): string {
  try {
    const date = new Date(timestamp);
    return date.toLocaleString(numberLocale(lang), {
      ...(date.getFullYear() === new Date().getFullYear() ? {} : { year: 'numeric' }),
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

function tryAcquireDraftLock(id: string): Promise<(() => Promise<void>) | null> {
  return new Promise(resolve => {
    const released: Promise<void> = navigator.locks
      .request(`${LOCK_PREFIX}${id}`, { ifAvailable: true }, lock => {
        if (!lock) {
          resolve(null);
          return;
        }
        return new Promise<void>(done => {
          resolve(() => {
            done();
            return released;
          });
        });
      })
      .then(() => undefined, () => resolve(null));
  });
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
      try {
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
        transaction.onabort = () => {
          db.close();
          reject(transaction.error ?? request?.error);
        };
      } catch (cause) {
        db.close();
        reject(cause);
      }
    };
  });
}

/** A recovery suggestion is a snapshot. Only a held lock grants write access. */
export type HeldDraft = ReturnType<typeof heldDraft>;

function heldDraft(id: string, release: () => Promise<void>, initial: LocalDraftRecord | null) {
  // A later undo, delete or handoff must observe the previous transaction
  // even while IndexedDB is still confirming it. No work crosses draft IDs.
  let committed = Promise.resolve(initial);
  return {
    write(text: string, snippet: string) {
      const result = committed.then<DraftWriteResult>(stored => stored?.text === text
        ? { ok: true as const, savedAt: stored.savedAt }
        : writeDraft(id, text, snippet));
      committed = result.then(value => value.ok ? { id, text, savedAt: value.savedAt } : null);
      return result;
    },
    remove() {
      const removed = committed.then(() => deleteDraft(id));
      committed = removed.then(() => null);
      return removed;
    },
    async release() {
      await committed;
      await release();
    },
  };
}

async function freeDrafts(): Promise<LocalDraftRecord[]> {
  const [rows, lockState] = await Promise.all([
    withStore<LocalDraftRecord[]>('readonly', store => store.getAll()),
    navigator.locks.query(),
  ]);
  const held = new Set((lockState.held ?? []).map(item => item.name));
  return rows.filter(row => !held.has(`${LOCK_PREFIX}${row.id}`));
}

export async function holdDraft(source: LocalDraftRecord | string): Promise<HeldDraft | null> {
  const match = typeof source === 'string'
    ? (await freeDrafts()).find(row => row.text === source)
    : source;
  if (match) {
    const release = await tryAcquireDraftLock(match.id);
    if (release) {
      // Another tab could have edited and closed while the user was
      // considering the restore dialog. Keep both versions in that case.
      const stored = await readDraft(match.id).catch(() => null);
      if (stored?.text === match.text) return heldDraft(match.id, release, stored);
      await release();
    }
  }
  const id = crypto.randomUUID();
  const release = await tryAcquireDraftLock(id);
  return release ? heldDraft(id, release, null) : null;
}

export async function readRecoverableDrafts(): Promise<LocalDraftSummary[]> {
  if (!isLocalDraftEnabled()) return [];
  return (await freeDrafts())
    .sort((a, b) => b.savedAt - a.savedAt)
    .map(row => ({
      id: row.id,
      savedAt: row.savedAt,
      snippet: typeof row.snippet === 'string' ? row.snippet : legacySnippet(row.text),
    }));
}

export async function readDraft(id: string): Promise<LocalDraftRecord | null> {
  const row = await withStore<LocalDraftRecord | undefined>('readonly', store => store.get(id));
  return row ?? null;
}

async function writeDraft(id: string, text: string, snippet: string): Promise<DraftWriteResult> {
  const record = { id, savedAt: Date.now(), text, snippet };
  if (!isLocalDraftEnabled()) return { ok: false, reason: 'disabled' };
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

function deleteDraft(id: string): Promise<boolean> {
  return runWrite(store => {
    store.delete(id);
  });
}

/** Deletes these drafts (all on disk by default) only when their lock is free, so a live tab's draft is never deleted. */
export async function deleteUnheldDrafts(
  ids?: readonly string[],
): Promise<{ ok: boolean; skippedLocked: boolean }> {
  let ok = true;
  let skippedLocked = false;
  const targets = ids ?? await withStore<IDBValidKey[]>('readonly', store => store.getAllKeys()).catch(() => null);
  if (!targets) return { ok: false, skippedLocked };
  for (const id of targets as readonly string[]) {
    const outcome = await navigator.locks
      .request(`${LOCK_PREFIX}${id}`, { ifAvailable: true }, async lock => {
        if (!lock) return 'locked' as const;
        return (await deleteDraft(id)) ? ('deleted' as const) : ('failed' as const);
      })
      .catch(() => 'failed' as const);
    if (outcome === 'locked') skippedLocked = true;
    else if (outcome === 'failed') ok = false;
  }
  return { ok, skippedLocked };
}

export function clearAllDrafts(): Promise<boolean> {
  return runWrite(store => {
    store.clear();
  });
}
