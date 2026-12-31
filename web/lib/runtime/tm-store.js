// Self-hosted SQLite Translation Memory store (`state-web/data/tm.sqlite3`, ADR 0023 / MY-491).
//
// Imported ONLY by `lib/runtime/node.js`, never by the public Cloudflare runtime or browser bundle.
// Stores only confirmed (`human_confirmed` | `imported_confirmed`) user entries under the instance's
// local data directory, completely separate from official `terms.db` and `pool.sqlite3`.
import { closeSync, constants, lstatSync, openSync } from 'node:fs';
import { dirname, isAbsolute, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import {
  MAX_TM_BYTES,
  MAX_TM_ENTRIES,
  TranslationMemoryError,
  confirmTmRow,
  mergeTmEntryPair,
  serializeTranslationMemory,
  tmFile,
  tmKeys,
  tmNow,
} from '../translation-memory.ts';

export const TM_APPLICATION_ID = 0x5755544e;
export const TM_SQLITE_SCHEMA_VERSION = 1;
const BUSY_TIMEOUT_MS = 1_000;

const EXPECTED_COLUMNS = [
  'id',
  'direction',
  'source_text',
  'source_hash',
  'source_norm',
  'source_masked',
  'target_text',
  'prev_source_hash',
  'next_source_hash',
  'origin',
  'terms_db_revision',
  'game_version',
  'note',
  'use_count',
  'created_at',
  'updated_at',
];

const SCHEMA_SQL = `
CREATE TABLE tm_schema (
  key TEXT PRIMARY KEY NOT NULL,
  value TEXT NOT NULL
) STRICT;

INSERT INTO tm_schema (key, value) VALUES
  ('format', 'wuwaterm-tm-v1'),
  ('schema_version', '1');

CREATE TABLE tm_entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL CHECK(direction IN ('en', 'zh')),
  source_text TEXT NOT NULL CHECK(length(source_text) > 0),
  source_hash TEXT NOT NULL CHECK(length(source_hash) = 64),
  source_norm TEXT NOT NULL CHECK(length(source_norm) > 0),
  source_masked TEXT NOT NULL CHECK(length(source_masked) > 0),
  target_text TEXT NOT NULL CHECK(length(target_text) > 0),
  prev_source_hash TEXT CHECK(prev_source_hash IS NULL OR length(prev_source_hash) = 64),
  next_source_hash TEXT CHECK(next_source_hash IS NULL OR length(next_source_hash) = 64),
  origin TEXT NOT NULL CHECK(origin IN ('human_confirmed', 'imported_confirmed')),
  terms_db_revision TEXT,
  game_version TEXT,
  note TEXT NOT NULL DEFAULT '',
  use_count INTEGER NOT NULL CHECK(use_count >= 0 AND use_count <= 2147483647),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
) STRICT;

CREATE UNIQUE INDEX tm_entries_candidate ON tm_entries (
  direction,
  source_hash,
  COALESCE(prev_source_hash, ''),
  COALESCE(next_source_hash, ''),
  target_text
);

CREATE INDEX tm_entries_norm ON tm_entries (direction, source_norm);
CREATE INDEX tm_entries_masked ON tm_entries (direction, source_masked);
`;

function invalidConfiguration() {
  // Never include file paths, environment values, or entry content in startup errors.
  return new Error('Invalid self-host runtime configuration or database');
}

// Both the file and bare-entry API forms must be exportable. Let Rust
// validate the original fields before binding any of them to SQLite.
function validatedEntries(payload) {
  const file = Array.isArray(payload) ? tmFile(payload) : payload;
  return JSON.parse(serializeTranslationMemory(file)).entries;
}

function entryRawBytes(entry) {
  return Buffer.byteLength(entry.source_text, 'utf8')
    + Buffer.byteLength(entry.target_text, 'utf8')
    + Buffer.byteLength(entry.note ?? '', 'utf8')
    + Buffer.byteLength(entry.terms_db_revision ?? '', 'utf8')
    + Buffer.byteLength(entry.game_version ?? '', 'utf8');
}

function withinMaxBytesFast(cnt, rawBytes) {
  return 256 + cnt * 600 + rawBytes * 6 <= MAX_TM_BYTES;
}

export function tmDatabasePathForPool(poolDbPath) {
  if (typeof poolDbPath !== 'string' || !isAbsolute(poolDbPath) || poolDbPath.includes('\0')) {
    throw invalidConfiguration();
  }
  return join(dirname(poolDbPath), 'tm.sqlite3');
}

export function openTmStore(filename) {
  if (typeof filename !== 'string' || !isAbsolute(filename) || filename.includes('\0')) {
    throw invalidConfiguration();
  }
  let created = false;
  try {
    const fd = openSync(filename, constants.O_CREAT | constants.O_EXCL | constants.O_RDWR | constants.O_NOFOLLOW, 0o600);
    closeSync(fd);
    created = true;
  } catch (error) {
    if (error?.code !== 'EEXIST') throw invalidConfiguration();
  }
  let sqlite;
  try {
    const info = lstatSync(filename);
    if (!info.isFile() || (info.mode & 0o077) !== 0) throw invalidConfiguration();
    sqlite = new DatabaseSync(filename, { timeout: BUSY_TIMEOUT_MS });
    if (created) {
      sqlite.exec('BEGIN IMMEDIATE');
      sqlite.exec(SCHEMA_SQL);
      sqlite.exec(`PRAGMA application_id=${TM_APPLICATION_ID}`);
      sqlite.exec(`PRAGMA user_version=${TM_SQLITE_SCHEMA_VERSION}`);
      sqlite.exec('COMMIT');
    } else {
      const app = sqlite.prepare('PRAGMA application_id').get();
      const version = sqlite.prepare('PRAGMA user_version').get();
      if (app?.application_id !== TM_APPLICATION_ID || version?.user_version !== TM_SQLITE_SCHEMA_VERSION) {
        throw invalidConfiguration();
      }
      const schemaRows = sqlite.prepare('SELECT key, value FROM tm_schema').all();
      const schemaMap = new Map(schemaRows.map(row => [row.key, row.value]));
      if (schemaMap.get('format') !== 'wuwaterm-tm-v1' || schemaMap.get('schema_version') !== '1') {
        throw invalidConfiguration();
      }
    }
    const columns = sqlite.prepare('PRAGMA table_info(tm_entries)').all().map(column => column.name);
    if (columns.length !== EXPECTED_COLUMNS.length || columns.some((name, i) => name !== EXPECTED_COLUMNS[i])) {
      throw invalidConfiguration();
    }
    if (sqlite.prepare('PRAGMA quick_check(1)').get()?.quick_check !== 'ok') {
      throw invalidConfiguration();
    }
    const modeRow = sqlite.prepare('PRAGMA journal_mode').get();
    if (String(modeRow?.journal_mode ?? '').toLowerCase() !== 'wal') {
      sqlite.exec('PRAGMA journal_mode=WAL');
    }
    sqlite.exec('PRAGMA synchronous=FULL');
  } catch {
    try { sqlite?.close(); } catch { /* startup fails closed */ }
    throw invalidConfiguration();
  }

  const selectAllStmt = sqlite.prepare(
    `SELECT direction, source_text, target_text, prev_source_hash, next_source_hash,
            origin, terms_db_revision, game_version, note, use_count, created_at, updated_at
     FROM tm_entries
     ORDER BY id ASC`,
  );
  const selectByCandidateStmt = sqlite.prepare(
    `SELECT id, direction, source_text, target_text, prev_source_hash, next_source_hash,
            origin, terms_db_revision, game_version, note, use_count, created_at, updated_at
     FROM tm_entries
     WHERE direction = ?
       AND source_hash = ?
       AND COALESCE(prev_source_hash, '') = ?
       AND COALESCE(next_source_hash, '') = ?
       AND target_text = ?`,
  );
  const countAndBytesStmt = sqlite.prepare(
    `SELECT COUNT(*) AS cnt,
            COALESCE(SUM(
              LENGTH(CAST(source_text AS BLOB))
              + LENGTH(CAST(target_text AS BLOB))
              + LENGTH(CAST(note AS BLOB))
              + LENGTH(CAST(COALESCE(terms_db_revision, '') AS BLOB))
              + LENGTH(CAST(COALESCE(game_version, '') AS BLOB))
            ), 0) AS raw_bytes
     FROM tm_entries`,
  );
  const selectVersionStmt = sqlite.prepare("SELECT value FROM tm_schema WHERE key = 'storage_version'");
  const upsertVersionStmt = sqlite.prepare(
    `INSERT INTO tm_schema (key, value) VALUES ('storage_version', ?)
     ON CONFLICT(key) DO UPDATE SET value = excluded.value`,
  );
  const deleteAllStmt = sqlite.prepare('DELETE FROM tm_entries');
  const insertStmt = sqlite.prepare(
    `INSERT INTO tm_entries (
       direction, source_text, source_hash, source_norm, source_masked, target_text,
       prev_source_hash, next_source_hash, origin, terms_db_revision, game_version,
       note, use_count, created_at, updated_at
     ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
  );
  const updateByIdStmt = sqlite.prepare(
    `UPDATE tm_entries
     SET origin = ?,
         terms_db_revision = ?,
         game_version = ?,
         note = ?,
         use_count = ?,
         created_at = ?,
         updated_at = ?
     WHERE id = ?`,
  );
  const deleteOneStmt = sqlite.prepare(
    `DELETE FROM tm_entries
     WHERE direction = ?
       AND source_hash = ?
       AND COALESCE(prev_source_hash, '') = ?
       AND COALESCE(next_source_hash, '') = ?
       AND target_text = ?`,
  );

  function readVersionInternal() {
    const row = selectVersionStmt.get();
    const raw = row?.value;
    return typeof raw === 'string' && /^[0-9]+$/u.test(raw) ? raw : '0';
  }

  function bumpVersionInternal() {
    const next = String(Number(readVersionInternal()) + 1);
    upsertVersionStmt.run(next);
    return next;
  }

  function readEntriesInternal() {
    return selectAllStmt.all().map(row => ({ ...row }));
  }

  function find(entry, keys) {
    return selectByCandidateStmt.get(
      entry.direction, keys.source_hash, entry.prev_source_hash ?? '', entry.next_source_hash ?? '', entry.target_text,
    );
  }

  function insert(entry, keys) {
    // SQLite length(TEXT) stops at NUL. Keep the on-disk escape used by v1.
    const masked = keys.source_masked.replaceAll('\uE000', '\uE000\uE001').replaceAll('\0', '\uE0000');
    insertStmt.run(
      entry.direction, entry.source_text, keys.source_hash, keys.source_norm, masked, entry.target_text,
      entry.prev_source_hash, entry.next_source_hash, entry.origin, entry.terms_db_revision, entry.game_version,
      entry.note, entry.use_count, entry.created_at, entry.updated_at,
    );
  }

  function update(id, entry) {
    updateByIdStmt.run(
      entry.origin, entry.terms_db_revision, entry.game_version, entry.note,
      entry.use_count, entry.created_at, entry.updated_at, id,
    );
  }

  // A conservative bound avoids materializing every row for small writes.
  // Near the cap, validate the transaction's actual rows before committing
  // and return that same snapshot to the caller.
  function finishWrite(count, rawBytes, includeEntries) {
    const checkSize = !withinMaxBytesFast(count, rawBytes);
    const entries = checkSize || includeEntries ? readEntriesInternal() : undefined;
    if (checkSize) serializeTranslationMemory(tmFile(entries));
    return { ...(includeEntries ? { entries } : {}), storageVersion: bumpVersionInternal() };
  }

  function withImmediateTransaction(fn) {
    sqlite.exec('BEGIN IMMEDIATE');
    try {
      const value = fn();
      sqlite.exec('COMMIT');
      return value;
    } catch (error) {
      try { sqlite.exec('ROLLBACK'); } catch { /* ignore rollback error */ }
      throw error;
    }
  }

  return {
    path: filename,
    getSnapshot() {
      const snapshot = withImmediateTransaction(() => ({
        entries: readEntriesInternal(), storageVersion: readVersionInternal(),
      }));
      // Check older stores before the browser uses the entries for lookup.
      serializeTranslationMemory(tmFile(snapshot.entries));
      return snapshot;
    },
    replaceEntries(payload, { expectedVersion = null, forceReplace = false } = {}) {
      const entries = validatedEntries(payload);
      return withImmediateTransaction(() => {
        const storageVersion = readVersionInternal();
        const mismatched = expectedVersion === null ? storageVersion !== '0' : expectedVersion !== storageVersion;
        if (mismatched || (!forceReplace && countAndBytesStmt.get().cnt > 0)) {
          return { conflict: true, entries: readEntriesInternal(), storageVersion };
        }
        deleteAllStmt.run();
        for (const entry of entries) insert(entry, tmKeys(entry.source_text));
        return { conflict: false, entries, storageVersion: bumpVersionInternal() };
      });
    },
    confirmEntry(candidate, { includeEntries = true, now } = {}) {
      const stamp = tmNow(now);
      const probe = confirmTmRow(candidate, stamp);
      if (probe.status === 'invalid') return probe;
      const keys = tmKeys(probe.entry.source_text);
      try {
        return withImmediateTransaction(() => {
          const row = find(probe.entry, keys);
          const { cnt, raw_bytes } = countAndBytesStmt.get();
          let result = probe;
          let bytes = raw_bytes;
          if (row) {
            const { id, ...old } = row;
            result = confirmTmRow(candidate, stamp, old);
            if (result.status === 'invalid') return result;
            update(id, result.entry);
            bytes -= entryRawBytes(old);
          } else {
            if (cnt >= MAX_TM_ENTRIES) return { status: 'invalid', error: 'list_full' };
            insert(probe.entry, keys);
          }
          return {
            ...result,
            ...finishWrite(row ? cnt : cnt + 1, bytes + entryRawBytes(result.entry), includeEntries),
          };
        });
      } catch (error) {
        if (error.code === 'tm_too_large') return { status: 'invalid', error: 'list_too_large' };
        throw error;
      }
    },
    mergeEntries(payload, { includeEntries = true } = {}) {
      const incoming = validatedEntries(payload);
      return withImmediateTransaction(() => {
        if (!incoming.length) return {
          ...(includeEntries ? { entries: readEntriesInternal() } : {}), storageVersion: readVersionInternal(),
        };
        const stats = countAndBytesStmt.get();
        let count = stats.cnt;
        let bytes = stats.raw_bytes;
        for (const item of incoming) {
          const keys = tmKeys(item.source_text);
          const row = find(item, keys);
          if (row) {
            const { id, ...old } = row;
            const merged = mergeTmEntryPair(old, item);
            bytes += entryRawBytes(merged) - entryRawBytes(old);
            update(id, merged);
          } else {
            if (count >= MAX_TM_ENTRIES) throw new TranslationMemoryError('tm_too_many_entries');
            insert(item, keys);
            count++;
            bytes += entryRawBytes(item);
          }
        }
        return finishWrite(count, bytes, includeEntries);
      });
    },
    deleteEntry(identity, options = {}) {
      if (!identity || typeof identity !== 'object') throw new Error('tm_invalid_content');
      if ((identity.direction !== 'en' && identity.direction !== 'zh')
        || typeof identity.source_text !== 'string'
        || typeof identity.target_text !== 'string') {
        throw new Error('tm_invalid_content');
      }
      const prevHash = identity.prev_source_hash ?? '';
      const nextHash = identity.next_source_hash ?? '';
      if (typeof prevHash !== 'string' || typeof nextHash !== 'string') {
        throw new Error('tm_invalid_content');
      }
      const includeEntries = options.includeEntries ?? true;
      return withImmediateTransaction(() => {
        const result = deleteOneStmt.run(
          identity.direction,
          tmKeys(identity.source_text).source_hash,
          prevHash,
          nextHash,
          identity.target_text,
        );
        const deleted = Number(result?.changes ?? 0) > 0;
        const storageVersion = deleted ? bumpVersionInternal() : readVersionInternal();
        return {
          deleted,
          ...(includeEntries ? { entries: readEntriesInternal() } : {}),
          storageVersion,
        };
      });
    },
    clearEntries() {
      return withImmediateTransaction(() => {
        const result = deleteAllStmt.run();
        const storageVersion = Number(result?.changes ?? 0) > 0 ? bumpVersionInternal() : readVersionInternal();
        return { entries: [], storageVersion };
      });
    },
    close() {
      sqlite.close();
    },
  };
}
