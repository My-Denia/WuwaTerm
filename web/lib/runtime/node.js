// This module is imported only by the Node startup hook, never by the public
// Cloudflare runtime. The database contains aggregate admission counters and the day's receipts only.
import { closeSync, constants, lstatSync, openSync } from 'node:fs';
import { isAbsolute } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { configuredUpstream } from '../wuwaterm-proxy.js';
import { openTmStore, tmDatabasePathForPool } from './tm-store.js';

export const NODE_ENVIRONMENT = Symbol.for('wuwaterm.node.environment');
const APPLICATION_ID = 0x5755544d;
const SCHEMA_VERSION = 1;
const BUSY_TIMEOUT_MS = 250;
const COLUMNS = [
  'id', 'second_key', 'minute_key', 'day_key', 'upstream_used',
  'translation_minute_used', 'terms_used', 'translation_used',
  'character_used', 'meta_used', 'review_used', 'receipts', 'resends_used',
];
const SCHEMA = `CREATE TABLE shared_pool (
  id INTEGER PRIMARY KEY NOT NULL CHECK(id=1),
  second_key INTEGER NOT NULL CHECK(second_key>=0),
  minute_key INTEGER NOT NULL CHECK(minute_key>=0),
  day_key INTEGER NOT NULL CHECK(day_key>=0),
  upstream_used INTEGER NOT NULL CHECK(upstream_used>=0),
  translation_minute_used INTEGER NOT NULL CHECK(translation_minute_used>=0),
  terms_used INTEGER NOT NULL CHECK(terms_used>=0),
  translation_used INTEGER NOT NULL CHECK(translation_used>=0),
  character_used INTEGER NOT NULL CHECK(character_used>=0),
  meta_used INTEGER NOT NULL CHECK(meta_used>=0),
  review_used INTEGER NOT NULL CHECK(review_used>=0)
)`;
// Added after the first release: a file without them gets them at startup.
const ADDED_COLUMNS = { receipts: "TEXT NOT NULL DEFAULT '{}'", resends_used: 'INTEGER NOT NULL DEFAULT 0 CHECK(resends_used>=0)' };

const LIMIT_NAMES = Object.freeze({
  upstreamPerMinute: 'WUWATERM_LOCAL_LIMIT_UPSTREAM_PER_MINUTE',
  translationsPerMinute: 'WUWATERM_LOCAL_LIMIT_TRANSLATIONS_PER_MINUTE',
  termsPerDay: 'WUWATERM_LOCAL_LIMIT_TERMS_PER_DAY',
  translationsPerDay: 'WUWATERM_LOCAL_LIMIT_TRANSLATIONS_PER_DAY',
  charactersPerDay: 'WUWATERM_LOCAL_LIMIT_CHARACTERS_PER_DAY',
  metaPerDay: 'WUWATERM_LOCAL_LIMIT_META_PER_DAY',
  reviewsPerDay: 'WUWATERM_LOCAL_LIMIT_REVIEWS_PER_DAY',
});

// A self-hosted instance spends its operator's own key, so it does not inherit the
// public pool's numbers. The per-minute windows are fixed calendar minutes, which
// admit up to twice the limit within 60 rolling seconds, so each is at most half of
// Core's default 30 (per-device requests and model calls). The workbench waits out a
// refusal from this Web and goes on, while one from Core stops or pauses a long
// manuscript, so this Web should refuse first. That holds for Core's request limit;
// a translation that needs retry calls can still reach Core's model-call budget.
// The daily counts bound a runaway script.
const SELFHOST_DEFAULT_LIMITS = Object.freeze({
  upstreamPerMinute: 15,
  translationsPerMinute: 12,
  termsPerDay: 5_000,
  translationsPerDay: 1_000,
  charactersPerDay: 500_000,
  metaPerDay: 1_000,
  reviewsPerDay: 2_000,
});

function invalidConfiguration() {
  // Do not include environment values, file paths or database errors in logs.
  return new Error('Invalid self-host runtime configuration or database');
}

function localLimits(source) {
  const limits = {};
  const knownNames = new Set(Object.values(LIMIT_NAMES));
  if (Object.keys(source).some(name => name.startsWith('WUWATERM_LOCAL_LIMIT_') && !knownNames.has(name))) throw invalidConfiguration();
  for (const [key, name] of Object.entries(LIMIT_NAMES)) {
    const value = source[name];
    if (value === undefined) {
      limits[key] = SELFHOST_DEFAULT_LIMITS[key];
      continue;
    }
    if (typeof value !== 'string' || !/^[1-9][0-9]*$/u.test(value)) throw invalidConfiguration();
    const parsed = Number(value);
    const max = key === 'charactersPerDay' ? 1_000_000_000 : 1_000_000;
    if (!Number.isSafeInteger(parsed) || parsed > max) throw invalidConfiguration();
    limits[key] = parsed;
  }
  return Object.freeze(limits);
}

function openPool(filename) {
  if (typeof filename !== 'string' || !isAbsolute(filename) || filename.includes('\0')) throw invalidConfiguration();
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
      // Tag and initialize together. An interrupted initialization leaves an
      // unrecognized file and fails closed on the next startup.
      sqlite.exec('BEGIN IMMEDIATE');
      sqlite.exec(SCHEMA);
      sqlite.exec(`PRAGMA application_id=${APPLICATION_ID}`);
      sqlite.exec(`PRAGMA user_version=${SCHEMA_VERSION}`);
      sqlite.exec('COMMIT');
    } else {
      const app = sqlite.prepare('PRAGMA application_id').get();
      const version = sqlite.prepare('PRAGMA user_version').get();
      if (app.application_id !== APPLICATION_ID || version.user_version !== SCHEMA_VERSION) throw invalidConfiguration();
    }
    const readColumns = () => sqlite.prepare('PRAGMA table_info(shared_pool)').all().map(column => column.name);
    const found = readColumns();
    for (const [name, type] of Object.entries(ADDED_COLUMNS)) if (!found.includes(name)) sqlite.exec(`ALTER TABLE shared_pool ADD COLUMN ${name} ${type}`);
    const columns = readColumns();
    if (columns.length !== COLUMNS.length || columns.some((name, i) => name !== COLUMNS[i])) throw invalidConfiguration();
    if (sqlite.prepare('PRAGMA quick_check(1)').get().quick_check !== 'ok') throw invalidConfiguration();
    sqlite.exec('PRAGMA journal_mode=WAL');
    sqlite.exec('PRAGMA synchronous=FULL');
  } catch {
    try { sqlite?.close(); } catch { /* startup fails closed */ }
    throw invalidConfiguration();
  }
  return {
    prepare(sql) {
      const statement = sqlite.prepare(sql);
      let values = [];
      const adapter = {
        bind(...args) { values = args; return adapter; },
        async first() {
          // D1 binds by ordinal; node:sqlite binds numbered placeholders by name.
          const bindings = Object.fromEntries(values.map((value, i) => [String(i + 1), value]));
          return (values.length ? statement.get(bindings) : statement.get()) ?? null;
        },
      };
      return adapter;
    },
    close() { sqlite.close(); },
  };
}

export function createNodeEnvironment(source = process.env) {
  if (source.WUWATERM_RUNTIME_MODE !== 'selfhost'
    || !['true', 'false'].includes(source.WUWATERM_TRANSLATION_ENABLED)) throw invalidConfiguration();
  const result = {
    WUWATERM_RUNTIME_MODE: 'selfhost',
    WUWATERM_TRANSLATION_ENABLED: source.WUWATERM_TRANSLATION_ENABLED,
    WUWATERM_API_BASE_URL: source.WUWATERM_API_BASE_URL,
    WUWATERM_API_ALLOWED_HOST: source.WUWATERM_API_ALLOWED_HOST,
    WUWATERM_SITE_DEVICE_TOKEN: source.WUWATERM_SITE_DEVICE_TOKEN,
    WUWATERM_LOCAL_LIMITS: localLimits(source),
  };
  if (!configuredUpstream(result)) throw invalidConfiguration();
  const db = openPool(source.WUWATERM_LOCAL_DB_PATH);
  let tmDb;
  try {
    tmDb = openTmStore(tmDatabasePathForPool(source.WUWATERM_LOCAL_DB_PATH));
  } catch (error) {
    try { db.close(); } catch { /* startup fails closed */ }
    throw error;
  }
  return { ...result, DB: db, TM_DB: tmDb };
}

export function initializeNodeEnvironment(source = process.env) {
  if (source.WUWATERM_RUNTIME_MODE !== 'selfhost') throw invalidConfiguration();
  if (globalThis[NODE_ENVIRONMENT]) return globalThis[NODE_ENVIRONMENT];
  const environment = createNodeEnvironment(source);
  globalThis[NODE_ENVIRONMENT] = environment;
  return environment;
}
