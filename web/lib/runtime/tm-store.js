// Self-hosted SQLite Translation Memory store (`state-web/data/tm.sqlite3`, ADR 0023 / MY-491).
//
// Imported ONLY by `lib/runtime/node.js`, never by the public Cloudflare runtime or browser bundle.
// Stores only confirmed (`human_confirmed` | `imported_confirmed`) user entries under the instance's
// local data directory, completely separate from official `terms.db` and `pool.sqlite3`.
import { closeSync, constants, lstatSync, openSync } from 'node:fs';
import { dirname, isAbsolute, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import {
  HASH_HEX,
  LONE_SURROGATE,
  MAX_TM_BYTES,
  MAX_TM_ENTRIES,
  MAX_USE_COUNT,
  TM_DIRECTION_VALUES,
  TM_FORMAT,
  TM_LIMITS,
  TM_ORIGIN_VALUES,
  TM_SCHEMA_VERSION,
  applyTmConfirmationUpdate,
  canonicalTmEntry,
  createConfirmedTmEntry,
  isTmTimestamp,
  mergeTmEntryPair,
  normalizeSource,
  scalarLength,
  sourceHash,
  tmNow,
  validateTmConfirmCandidate,
} from '../tm-shared.js';

export const TM_APPLICATION_ID = 0x5755544e;
export const TM_SQLITE_SCHEMA_VERSION = 1;
const BUSY_TIMEOUT_MS = 1_000;
const VALID_DIRECTIONS = new Set(TM_DIRECTION_VALUES);
const VALID_ORIGINS = new Set(TM_ORIGIN_VALUES);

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

function tmStorageError(code, detail = '') {
  const error = new Error(detail ? `${code}: ${detail}` : code);
  error.code = code;
  error.detail = detail;
  return error;
}

const NUMERIC_MASK_ESCAPE = '\uE000';

function numericMask(text) {
  // Never emit NUL (\x00): SQLite length(TEXT) stops at the first NUL byte,
  // which would fail CHECK(length(source_masked) > 0) for leading-digit sources like "10% 暴击率".
  return text
    .replaceAll(NUMERIC_MASK_ESCAPE, `${NUMERIC_MASK_ESCAPE}\uE001`)
    .replace(/[0-9]+/gu, `${NUMERIC_MASK_ESCAPE}0`);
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

function entrySerializedJsonBytes(entry) {
  return Buffer.byteLength(JSON.stringify(canonicalTmEntry(entry), null, 2), 'utf8');
}

function serializedSizeBytes(entries) {
  const serialized = JSON.stringify({
    format: TM_FORMAT,
    schema_version: TM_SCHEMA_VERSION,
    exported_at: '2026-01-01T00:00:00Z',
    entries: entries.map(canonicalTmEntry),
  }, null, 2) + '\n';
  return Buffer.byteLength(serialized, 'utf8');
}

function assertValidSingleEntry(entry) {
  if (!entry || typeof entry !== 'object' || Array.isArray(entry)) throw tmStorageError('tm_invalid_content');
  if (!VALID_DIRECTIONS.has(entry.direction)) throw tmStorageError('tm_invalid_content');
  if (!VALID_ORIGINS.has(entry.origin)) throw tmStorageError('tm_unconfirmed_origin');
  if (typeof entry.source_text !== 'string' || !normalizeSource(entry.source_text)) throw tmStorageError('tm_invalid_content');
  if (typeof entry.target_text !== 'string' || !normalizeSource(entry.target_text)) throw tmStorageError('tm_invalid_content');
  if (entry.source_text.includes('\u0000') || entry.target_text.includes('\u0000')) throw tmStorageError('tm_nul');
  if (LONE_SURROGATE.test(entry.source_text) || LONE_SURROGATE.test(entry.target_text)) throw tmStorageError('tm_surrogate');
  if (scalarLength(entry.source_text) > TM_LIMITS.source.max || scalarLength(entry.target_text) > TM_LIMITS.target.max) {
    throw tmStorageError('tm_invalid_content');
  }
  if (entry.prev_source_hash !== null && (typeof entry.prev_source_hash !== 'string' || !HASH_HEX.test(entry.prev_source_hash))) {
    throw tmStorageError('tm_invalid_content');
  }
  if (entry.next_source_hash !== null && (typeof entry.next_source_hash !== 'string' || !HASH_HEX.test(entry.next_source_hash))) {
    throw tmStorageError('tm_invalid_content');
  }
  if (entry.terms_db_revision !== null && (typeof entry.terms_db_revision !== 'string' || entry.terms_db_revision.includes('\u0000') || LONE_SURROGATE.test(entry.terms_db_revision) || scalarLength(entry.terms_db_revision) < TM_LIMITS.revision.min || scalarLength(entry.terms_db_revision) > TM_LIMITS.revision.max)) {
    throw tmStorageError('tm_invalid_content');
  }
  if (entry.game_version !== null && (typeof entry.game_version !== 'string' || entry.game_version.includes('\u0000') || LONE_SURROGATE.test(entry.game_version) || scalarLength(entry.game_version) < TM_LIMITS.revision.min || scalarLength(entry.game_version) > TM_LIMITS.revision.max)) {
    throw tmStorageError('tm_invalid_content');
  }
  const note = entry.note ?? '';
  if (typeof note !== 'string' || note.includes('\u0000') || LONE_SURROGATE.test(note) || scalarLength(note) > TM_LIMITS.note.max) {
    throw tmStorageError('tm_invalid_content');
  }
  if (typeof entry.use_count !== 'number' || !Number.isInteger(entry.use_count) || entry.use_count < 0 || entry.use_count > MAX_USE_COUNT) {
    throw tmStorageError('tm_invalid_content');
  }
  if (!isTmTimestamp(entry.created_at) || !isTmTimestamp(entry.updated_at)) {
    throw tmStorageError('tm_invalid_content');
  }
}

function assertValidEntriesForStorage(entries) {
  if (!Array.isArray(entries)) throw tmStorageError('tm_invalid_content');
  if (entries.length > MAX_TM_ENTRIES) throw tmStorageError('tm_too_many_entries', `${entries.length} entries`);
  for (const entry of entries) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) throw tmStorageError('tm_invalid_content');
    if (!VALID_DIRECTIONS.has(entry.direction)) throw tmStorageError('tm_invalid_content');
    if (!VALID_ORIGINS.has(entry.origin)) throw tmStorageError('tm_unconfirmed_origin');
    if (typeof entry.source_text !== 'string' || !normalizeSource(entry.source_text)) throw tmStorageError('tm_invalid_content');
    if (typeof entry.target_text !== 'string' || !normalizeSource(entry.target_text)) throw tmStorageError('tm_invalid_content');
  }
  const bytes = serializedSizeBytes(entries);
  if (bytes > MAX_TM_BYTES) {
    throw tmStorageError('tm_too_large', `${bytes} bytes`);
  }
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
  const updateConfirmByIdStmt = sqlite.prepare(
    `UPDATE tm_entries
     SET origin = ?,
         terms_db_revision = ?,
         game_version = ?,
         note = ?,
         use_count = ?,
         updated_at = ?
     WHERE id = ?`,
  );
  const updateMergedByIdStmt = sqlite.prepare(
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
    return selectAllStmt.all().map(canonicalTmEntry);
  }

  function writeEntriesInternal(entries) {
    assertValidEntriesForStorage(entries);
    deleteAllStmt.run();
    for (const entry of entries) {
      insertStmt.run(
        entry.direction,
        entry.source_text,
        sourceHash(entry.source_text),
        normalizeSource(entry.source_text),
        numericMask(entry.source_text),
        entry.target_text,
        entry.prev_source_hash ?? null,
        entry.next_source_hash ?? null,
        entry.origin,
        entry.terms_db_revision ?? null,
        entry.game_version ?? null,
        entry.note ?? '',
        entry.use_count,
        entry.created_at,
        entry.updated_at,
      );
    }
    return bumpVersionInternal();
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
    getVersion() {
      return readVersionInternal();
    },
    listEntries() {
      return readEntriesInternal();
    },
    getSnapshot() {
      return withImmediateTransaction(() => ({
        entries: readEntriesInternal(),
        storageVersion: readVersionInternal(),
      }));
    },
    replaceEntries(entries) {
      return withImmediateTransaction(() => {
        writeEntriesInternal(entries);
        return readEntriesInternal();
      });
    },
    runAtomic(transform) {
      return withImmediateTransaction(() => {
        const current = readEntriesInternal();
        const currentVersion = readVersionInternal();
        const outcome = transform(current, currentVersion);
        if (outcome && outcome.write && Array.isArray(outcome.entries)) {
          const storageVersion = writeEntriesInternal(outcome.entries);
          return { ...outcome.result, entries: readEntriesInternal(), storageVersion };
        }
        return { ...(outcome?.result ?? { entries: current }), storageVersion: currentVersion };
      });
    },
    confirmEntry(candidate, options = {}) {
      const checked = validateTmConfirmCandidate(candidate);
      if (!checked.ok) return checked.invalid;
      const v = checked.value;
      const includeEntries = options.includeEntries ?? true;
      const stamp = tmNow(options.now ?? new Date());
      const srcHash = sourceHash(v.sourceText);
      const srcNorm = normalizeSource(v.sourceText);
      const srcMasked = numericMask(v.sourceText);

      return withImmediateTransaction(() => {
        const existing = selectByCandidateStmt.get(
          v.direction,
          srcHash,
          v.prevHash ?? '',
          v.nextHash ?? '',
          v.targetText,
        );
        if (existing) {
          const updatedEntry = applyTmConfirmationUpdate(existing, v, stamp);
          const oldRowBytes = entrySerializedJsonBytes(existing);
          const newRowBytes = entrySerializedJsonBytes(updatedEntry);
          if (newRowBytes > oldRowBytes) {
            const { cnt, raw_bytes } = countAndBytesStmt.get();
            const delta = entryRawBytes(updatedEntry) - entryRawBytes(existing);
            if (!withinMaxBytesFast(cnt, raw_bytes + delta)) {
              const all = readEntriesInternal();
              const prospective = all.map(item => (
                item.direction === updatedEntry.direction
                && item.source_text === updatedEntry.source_text
                && item.target_text === updatedEntry.target_text
                && item.prev_source_hash === updatedEntry.prev_source_hash
                && item.next_source_hash === updatedEntry.next_source_hash
                  ? updatedEntry
                  : item
              ));
              if (serializedSizeBytes(prospective) > MAX_TM_BYTES) {
                return { status: 'invalid', error: 'list_too_large' };
              }
            }
          }
          updateConfirmByIdStmt.run(
            updatedEntry.origin,
            updatedEntry.terms_db_revision,
            updatedEntry.game_version,
            updatedEntry.note,
            updatedEntry.use_count,
            updatedEntry.updated_at,
            existing.id,
          );
          const storageVersion = bumpVersionInternal();
          return {
            status: 'updated',
            entry: updatedEntry,
            ...(includeEntries ? { entries: readEntriesInternal() } : {}),
            storageVersion,
          };
        }

        const { cnt, raw_bytes } = countAndBytesStmt.get();
        if (cnt >= MAX_TM_ENTRIES) {
          return { status: 'invalid', error: 'list_full' };
        }
        const newEntry = createConfirmedTmEntry(v, stamp);
        if (!withinMaxBytesFast(cnt + 1, raw_bytes + entryRawBytes(newEntry))) {
          if (serializedSizeBytes([...readEntriesInternal(), newEntry]) > MAX_TM_BYTES) {
            return { status: 'invalid', error: 'list_too_large' };
          }
        }
        insertStmt.run(
          newEntry.direction,
          newEntry.source_text,
          srcHash,
          srcNorm,
          srcMasked,
          newEntry.target_text,
          newEntry.prev_source_hash,
          newEntry.next_source_hash,
          newEntry.origin,
          newEntry.terms_db_revision,
          newEntry.game_version,
          newEntry.note,
          1,
          stamp,
          stamp,
        );
        const storageVersion = bumpVersionInternal();
        return {
          status: 'added',
          entry: newEntry,
          ...(includeEntries ? { entries: readEntriesInternal() } : {}),
          storageVersion,
        };
      });
    },
    mergeEntries(incoming, options = {}) {
      if (!Array.isArray(incoming)) throw tmStorageError('tm_invalid_content');
      for (const item of incoming) {
        assertValidSingleEntry(item);
      }
      const includeEntries = options.includeEntries ?? true;
      return withImmediateTransaction(() => {
        const stats = countAndBytesStmt.get();
        let cnt = stats.cnt;
        let rawBytes = stats.raw_bytes;
        let changed = false;

        for (const item of incoming) {
          const srcHash = sourceHash(item.source_text);
          const existing = selectByCandidateStmt.get(
            item.direction,
            srcHash,
            item.prev_source_hash ?? '',
            item.next_source_hash ?? '',
            item.target_text,
          );
          if (existing) {
            const oldBytes = entryRawBytes(existing);
            const nextEntry = mergeTmEntryPair(existing, item);
            rawBytes += entryRawBytes(nextEntry) - oldBytes;
            updateMergedByIdStmt.run(
              nextEntry.origin,
              nextEntry.terms_db_revision,
              nextEntry.game_version,
              nextEntry.note,
              nextEntry.use_count,
              nextEntry.created_at,
              nextEntry.updated_at,
              existing.id,
            );
            changed = true;
          } else {
            if (cnt >= MAX_TM_ENTRIES) {
              throw tmStorageError('tm_too_many_entries', `${cnt + 1} entries`);
            }
            insertStmt.run(
              item.direction,
              item.source_text,
              srcHash,
              normalizeSource(item.source_text),
              numericMask(item.source_text),
              item.target_text,
              item.prev_source_hash ?? null,
              item.next_source_hash ?? null,
              item.origin,
              item.terms_db_revision ?? null,
              item.game_version ?? null,
              item.note ?? '',
              item.use_count,
              item.created_at,
              item.updated_at,
            );
            cnt += 1;
            rawBytes += entryRawBytes(item);
            changed = true;
          }
        }

        if (changed && !withinMaxBytesFast(cnt, rawBytes)) {
          assertValidEntriesForStorage(readEntriesInternal());
        }
        const storageVersion = changed ? bumpVersionInternal() : readVersionInternal();
        return {
          ...(includeEntries ? { entries: readEntriesInternal() } : {}),
          storageVersion,
        };
      });
    },
    deleteEntry(identity, options = {}) {
      if (!identity || typeof identity !== 'object') throw new Error('tm_invalid_content');
      if (!VALID_DIRECTIONS.has(identity.direction)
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
          sourceHash(identity.source_text),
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
