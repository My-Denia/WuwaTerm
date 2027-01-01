// Unit tests for Part 4: Self-hosted SQLite TM persistence (`tm.sqlite3`) and `/api/tm` route boundary.
import assert from 'node:assert/strict';
import { chmodSync, lstatSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { createNodeEnvironment, NODE_ENVIRONMENT } from '../lib/runtime/node.js';
import { openTmStore, TM_APPLICATION_ID, TM_SQLITE_SCHEMA_VERSION } from '../lib/runtime/tm-store.js';
import {
  buildTmLookupIndex,
  tmKeys,
  matchTmLookupIndex,
  MAX_TM_BYTES,
  serializeTranslationMemory,
  TM_FORMAT,
  TM_FRESHNESS_UNKNOWN,
  TM_FRESHNESS_VERIFIED,
  TM_MATCH_CONTEXT_EXACT,
  TM_SCHEMA_VERSION,
} from '../lib/translation-memory.ts';
import { GET as getTm, POST as postTm } from '../app/api/tm/route.ts';

const fixtureRoot = mkdtempSync(join(process.env.WUWATERM_TEST_TMPDIR || tmpdir(), 'wuwaterm-tm-sqlite-'));
test.after(() => {
  if (process.env.WUWATERM_TEST_KEEP_FIXTURES !== '1') rmSync(fixtureRoot, { recursive: true, force: true });
});

function selfhostConfig(subDir) {
  const dir = mkdtempSync(join(fixtureRoot, `${subDir}-`));
  return {
    dir,
    env: {
      WUWATERM_RUNTIME_MODE: 'selfhost',
      WUWATERM_LOCAL_DB_PATH: join(dir, 'pool.sqlite3'),
      WUWATERM_TRANSLATION_ENABLED: 'true',
      WUWATERM_API_BASE_URL: 'http://127.0.0.1:9000/',
      WUWATERM_SITE_DEVICE_TOKEN: 'SYNTHETIC_TM_NODE_TOKEN',
    },
  };
}

test('createNodeEnvironment opens hardened tm.sqlite3 beside pool.sqlite3 with mode 0600, PRAGMAs, indexes, and origin CHECK', () => {
  const { dir, env } = selfhostConfig('hardening');
  const runtime = createNodeEnvironment(env);
  try {
    const tmPath = join(dir, 'tm.sqlite3');
    const stat = lstatSync(tmPath);
    assert.equal(stat.isFile(), true);
    assert.equal(stat.mode & 0o777, 0o600);

    const inspect = new DatabaseSync(tmPath);
    try {
      assert.equal(inspect.prepare('PRAGMA application_id').get().application_id, TM_APPLICATION_ID);
      assert.equal(inspect.prepare('PRAGMA user_version').get().user_version, TM_SQLITE_SCHEMA_VERSION);
      assert.equal(String(inspect.prepare('PRAGMA journal_mode').get().journal_mode).toLowerCase(), 'wal');
      const schemaRows = Object.fromEntries(inspect.prepare('SELECT key, value FROM tm_schema').all().map(r => [r.key, r.value]));
      assert.deepEqual(schemaRows, { format: 'wuwaterm-tm-v1', schema_version: '1' });

      const indexes = inspect.prepare("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tm_entries'").all().map(r => r.name);
      assert.ok(indexes.includes('tm_entries_candidate'));
      assert.ok(indexes.includes('tm_entries_norm'));
      assert.ok(indexes.includes('tm_entries_masked'));

      // SQLite CHECK constraint must reject any unconfirmed origin directly at the DB layer!
      assert.throws(() => {
        inspect.prepare(
          `INSERT INTO tm_entries (
             direction, source_text, source_hash, source_norm, source_masked, target_text,
             prev_source_hash, next_source_hash, origin, terms_db_revision, game_version,
             note, use_count, created_at, updated_at
           ) VALUES ('en', '今汐', ?, '今汐', '今汐', 'Jinhsi', NULL, NULL, 'machine_translated', NULL, NULL, '', 1, '2026-11-27T00:00:00Z', '2026-11-27T00:00:00Z')`,
        ).run('a'.repeat(64));
      });
    } finally {
      inspect.close();
    }
  } finally {
    runtime.TM_DB.close();
    runtime.DB.close();
  }
});

test('openTmStore refuses foreign bytes and loose file permissions without altering foreign bytes', () => {
  const dir = mkdtempSync(join(fixtureRoot, 'foreign-'));
  const foreignPath = join(dir, 'tm.sqlite3');
  writeFileSync(foreignPath, 'unrelated foreign file', { mode: 0o600 });
  chmodSync(foreignPath, 0o600);
  const before = readFileSync(foreignPath);
  assert.throws(() => openTmStore(foreignPath), /Invalid self-host/);
  assert.deepEqual(readFileSync(foreignPath), before);

  const looseDir = mkdtempSync(join(fixtureRoot, 'loose-'));
  const loosePath = join(looseDir, 'tm.sqlite3');
  const created = openTmStore(loosePath);
  created.close();
  chmodSync(loosePath, 0o644);
  assert.throws(() => openTmStore(loosePath), /Invalid self-host/);
});

test('/api/tm route returns 404 memory_only in public mode and persists confirmed entries across reload in selfhost mode', async () => {
  const prevMode = process.env.WUWATERM_RUNTIME_MODE;
  const prevEnv = globalThis[NODE_ENVIRONMENT];
  try {
    // Public mode: 404 memory_only, zero DB access.
    delete process.env.WUWATERM_RUNTIME_MODE;
    delete globalThis[NODE_ENVIRONMENT];
    const pubGet = await getTm();
    assert.equal(pubGet.status, 404);
    assert.deepEqual(await pubGet.json(), { status: 'unavailable', mode: 'memory_only' });
    const pubPost = await postTm(new Request('https://site.test/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ action: 'clear' }),
    }));
    assert.equal(pubPost.status, 404);

    // Selfhost mode: full CRUD + validation + persistence across restart.
    const { env } = selfhostConfig('route');
    let runtime = createNodeEnvironment(env);
    process.env.WUWATERM_RUNTIME_MODE = 'selfhost';
    globalThis[NODE_ENVIRONMENT] = runtime;

    const initial = await (await getTm()).json();
    assert.deepEqual(initial, { mode: 'selfhost_sqlite', entries: [], storageVersion: '0' });

    // Confirm valid entry
    const rev = 'd'.repeat(64);
    const confirmRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: '今汐释放共鸣解放。',
          targetText: 'Jinhsi casts Resonance Liberation.',
          direction: 'en',
          prevSource: '战斗开始。',
          nextSource: '战斗结束。',
          origin: 'human_confirmed',
          termsDbRevision: rev,
          gameVersion: '3.7.0',
        },
      }),
    }));
    assert.equal(confirmRes.status, 200);
    const confirmed = await confirmRes.json();
    assert.equal(confirmed.status, 'added');
    assert.equal(confirmed.entries.length, 1);
    assert.equal(confirmed.entry.origin, 'human_confirmed');
    assert.equal(confirmed.entry.terms_db_revision, rev);
    assert.equal(confirmed.entry.game_version, '3.7.0');

    const repeat = async evidence => {
      const response = await postTm(new Request('https://site.test/api/tm', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ action: 'confirm', candidate: {
          sourceText: confirmed.entry.source_text, targetText: confirmed.entry.target_text,
          direction: 'en', prevSource: '战斗开始。', nextSource: '战斗结束。', ...evidence,
        } }),
      }));
      const body = await response.json();
      assert.equal(body.status, 'updated');
      return body.entry;
    };
    assert.equal((await repeat({})).terms_db_revision, rev);
    assert.equal((await repeat({ gameVersion: '3.8.0' })).terms_db_revision, null);
    assert.equal((await repeat({ gameVersion: null })).game_version, null);

    // Reject unconfirmed origin
    const badOrigin = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: '非法来源',
          targetText: 'Invalid origin',
          direction: 'en',
          origin: 'machine_translated',
        },
      }),
    }));
    assert.equal(badOrigin.status, 400);
    assert.equal((await badOrigin.json()).error, 'unconfirmed_origin');

    // Simulate process restart: close handles and reopen createNodeEnvironment against same data dir!
    runtime.TM_DB.close();
    runtime.DB.close();
    runtime = createNodeEnvironment(env);
    globalThis[NODE_ENVIRONMENT] = runtime;

    const reloaded = await (await getTm()).json();
    assert.equal(reloaded.entries.length, 1);
    assert.equal(reloaded.entries[0].source_text, '今汐释放共鸣解放。');
    assert.equal(reloaded.entries[0].target_text, 'Jinhsi casts Resonance Liberation.');

    // Merge imported entry without downgrading existing human_confirmed entry
    const mergeRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'merge',
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-27T00:00:00Z',
          entries: [
            { ...reloaded.entries[0], origin: 'imported_confirmed', use_count: 5 },
            {
              direction: 'en',
              source_text: '声骸技能冷却 10 秒。',
              target_text: 'Echo Skill cooldown is 10s.',
              prev_source_hash: null,
              next_source_hash: null,
              origin: 'imported_confirmed',
              terms_db_revision: rev,
              game_version: '3.7.0',
              note: '',
              use_count: 1,
              created_at: '2026-11-27T00:00:00Z',
              updated_at: '2026-11-27T00:00:00Z',
            },
          ],
        },
      }),
    }));
    assert.equal(mergeRes.status, 200);
    const merged = await mergeRes.json();
    assert.equal(merged.entries.length, 2);
    assert.equal(merged.entries[0].origin, 'human_confirmed', 'merge must never downgrade human_confirmed');
    assert.equal(merged.entries[0].use_count, 5);

    // Delete one entry
    const deleteEntry = () => postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'delete',
        entry: merged.entries[1],
      }),
    }));
    const delRes = await deleteEntry();
    assert.equal(delRes.status, 200);
    const afterDel = await delRes.json();
    assert.equal(afterDel.deleted, true);
    assert.equal(afterDel.entries.length, 1);
    assert.notEqual(afterDel.storageVersion, merged.storageVersion);
    const repeated = await deleteEntry();
    assert.equal(repeated.status, 200);
    assert.deepEqual(await repeated.json(), { ...afterDel, deleted: false });

    // Clear all entries
    const clearRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ action: 'clear' }),
    }));
    assert.equal(clearRes.status, 200);
    assert.deepEqual((await clearRes.json()).entries, []);

    // Finding #2: Leading-digit sources (e.g. "10% 暴击率", "100") must persist cleanly without NUL in source_masked!
    const digitRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: '10% 暴击率',
          targetText: '10% CRIT Rate',
          direction: 'en',
          prevSource: null,
          nextSource: null,
          origin: 'human_confirmed',
          termsDbRevision: rev,
          gameVersion: '3.7.0',
        },
      }),
    }));
    assert.equal(digitRes.status, 200);
    const digitBody = await digitRes.json();
    assert.equal(digitBody.status, 'added');
    assert.equal(digitBody.entries.length, 1);
    assert.equal(digitBody.entries[0].source_text, '10% 暴击率');
    assert.equal(typeof digitBody.storageVersion, 'string');

    // Also verify numeric-only source "100" imports cleanly and SQLite source_masked has no NUL byte.
    const digitMergeRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'merge',
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-27T00:00:00Z',
          entries: [{
            direction: 'en',
            source_text: '100',
            target_text: '100',
            prev_source_hash: null,
            next_source_hash: null,
            origin: 'imported_confirmed',
            terms_db_revision: rev,
            game_version: '3.7.0',
            note: '',
            use_count: 1,
            created_at: '2026-11-27T00:00:00Z',
            updated_at: '2026-11-27T00:00:00Z',
          }],
        },
      }),
    }));
    assert.equal(digitMergeRes.status, 200);
    const digitMerged = await digitMergeRes.json();
    assert.equal(digitMerged.entries.length, 2);

    // Inspect SQLite directly to verify length(source_masked) > 0 and no NUL bytes.
    const checkDb = new DatabaseSync(runtime.TM_DB.path, { readOnly: true });
    const maskedRows = checkDb.prepare('SELECT source_text, source_masked, length(source_masked) AS mlen FROM tm_entries ORDER BY id').all();
    checkDb.close();
    assert.equal(maskedRows.length, 2);
    for (const row of maskedRows) {
      assert.ok(row.mlen > 0, `source_masked length must be > 0 for ${row.source_text}`);
      assert.equal(row.source_masked.includes('\u0000'), false, `source_masked must not contain NUL for ${row.source_text}`);
    }

    // Finding #8: Unforced replace from a stale empty tab returns 409 Conflict with latest entries + storageVersion and preserves existing rows!
    const getBeforeConflict = await (await getTm()).json();
    assert.equal(getBeforeConflict.entries.length, 2);
    assert.equal(typeof getBeforeConflict.storageVersion, 'string');

    const conflictReplace = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'replace',
        forceReplace: false,
        expectedVersion: '0',
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-27T00:00:00Z',
          entries: [{
            direction: 'en',
            source_text: '单条覆盖',
            target_text: 'Single overwrite',
            prev_source_hash: null,
            next_source_hash: null,
            origin: 'imported_confirmed',
            terms_db_revision: null,
            game_version: null,
            note: '',
            use_count: 1,
            created_at: '2026-11-27T00:00:00Z',
            updated_at: '2026-11-27T00:00:00Z',
          }],
        },
      }),
    }));
    assert.equal(conflictReplace.status, 409);
    const conflictBody = await conflictReplace.json();
    assert.equal(conflictBody.status, 'conflict');
    assert.equal(conflictBody.code, 'tm_storage_conflict');
    assert.equal(conflictBody.entries.length, 2);
    assert.equal(conflictBody.storageVersion, getBeforeConflict.storageVersion);

    // Item #1: Even with forceReplace: true, a stale expectedVersion (Tab A vs Tab B race) or missing
    // expectedVersion on a non-empty store MUST return 409 Conflict and preserve Tab B's entry!
    const tabBConfirm = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: '标签页B新增段落。',
          targetText: 'Tab B added paragraph.',
          direction: 'en',
          prevSource: null,
          nextSource: null,
          origin: 'human_confirmed',
          termsDbRevision: rev,
          gameVersion: '3.7.0',
        },
      }),
    }));
    assert.equal(tabBConfirm.status, 200);
    const afterTabB = await tabBConfirm.json();
    assert.equal(afterTabB.entries.length, 3);

    const staleForceReplace = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'replace',
        forceReplace: true,
        expectedVersion: getBeforeConflict.storageVersion,
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-27T00:00:00Z',
          entries: [{
            direction: 'en',
            source_text: '单条覆盖',
            target_text: 'Single overwrite',
            prev_source_hash: null,
            next_source_hash: null,
            origin: 'imported_confirmed',
            terms_db_revision: null,
            game_version: null,
            note: '',
            use_count: 1,
            created_at: '2026-11-27T00:00:00Z',
            updated_at: '2026-11-27T00:00:00Z',
          }],
        },
      }),
    }));
    assert.equal(staleForceReplace.status, 409);
    const staleForceBody = await staleForceReplace.json();
    assert.equal(staleForceBody.code, 'tm_storage_conflict');
    assert.equal(staleForceBody.entries.length, 3, 'Tab B entry must be preserved on stale forceReplace');
    assert.equal(staleForceBody.storageVersion, afterTabB.storageVersion);

    // Explicit forceReplace: true with matching latest storageVersion succeeds and bumps storageVersion.
    const forcedReplace = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'replace',
        forceReplace: true,
        expectedVersion: staleForceBody.storageVersion,
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-27T00:00:00Z',
          entries: [{
            direction: 'en',
            source_text: '单条覆盖',
            target_text: 'Single overwrite',
            prev_source_hash: null,
            next_source_hash: null,
            origin: 'imported_confirmed',
            terms_db_revision: null,
            game_version: null,
            note: '',
            use_count: 1,
            created_at: '2026-11-27T00:00:00Z',
            updated_at: '2026-11-27T00:00:00Z',
          }],
        },
      }),
    }));
    assert.equal(forcedReplace.status, 200);
    const forcedBody = await forcedReplace.json();
    assert.equal(forcedBody.entries.length, 1);
    assert.equal(forcedBody.entries[0].source_text, '单条覆盖');
    assert.notEqual(forcedBody.storageVersion, staleForceBody.storageVersion);

    // Item #3: After clearing the store (entries === [], storageVersion > 0), omitting expectedVersion
    // on replace (even with forceReplace: true) MUST return 409 Conflict without writing; passing
    // the exact cleared storageVersion succeeds with 200!
    const clearAgain = await (await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ action: 'clear' }),
    }))).json();
    assert.deepEqual(clearAgain.entries, []);
    assert.ok(Number(clearAgain.storageVersion) > 0);

    const replacePayload = {
      format: 'wuwaterm-tm-v1',
      schema_version: 1,
      exported_at: '2026-11-27T00:00:00Z',
      entries: [{
        direction: 'en',
        source_text: '清空后导入',
        target_text: 'Import after clear',
        prev_source_hash: null,
        next_source_hash: null,
        origin: 'imported_confirmed',
        terms_db_revision: null,
        game_version: null,
        note: '',
        use_count: 1,
        created_at: '2026-11-27T00:00:00Z',
        updated_at: '2026-11-27T00:00:00Z',
      }],
    };
    const missingVersionAfterClear = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ action: 'replace', forceReplace: true, file: replacePayload }),
    }));
    assert.equal(missingVersionAfterClear.status, 409);
    const missingBody = await missingVersionAfterClear.json();
    assert.equal(missingBody.code, 'tm_storage_conflict');
    assert.deepEqual(missingBody.entries, []);
    assert.equal(missingBody.storageVersion, clearAgain.storageVersion);
    assert.deepEqual((await (await getTm()).json()).entries, [], '409 replace after clear must not write');

    const matchingVersionAfterClear = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'replace',
        forceReplace: true,
        expectedVersion: clearAgain.storageVersion,
        file: replacePayload,
      }),
    }));
    assert.equal(matchingVersionAfterClear.status, 200);
    const matchedBody = await matchingVersionAfterClear.json();
    assert.equal(matchedBody.entries.length, 1);
    assert.equal(matchedBody.entries[0].source_text, '清空后导入');
    assert.notEqual(matchedBody.storageVersion, clearAgain.storageVersion);

    runtime.TM_DB.close();
    runtime.DB.close();
  } finally {
    if (prevEnv === undefined) delete globalThis[NODE_ENVIRONMENT];
    else globalThis[NODE_ENVIRONMENT] = prevEnv;
    if (prevMode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
    else process.env.WUWATERM_RUNTIME_MODE = prevMode;
  }
});

function buildBulkEntries(count, rev = 'a'.repeat(64)) {
  const stamp = '2026-11-27T00:00:00Z';
  const entries = [];
  for (let i = 0; i < count; i += 1) {
    entries.push({
      direction: 'en',
      source_text: `批量测试源文本_${i}：共鸣效率提升 ${(i % 50) + 1}%`,
      target_text: `Bulk source segment ${i}: Energy Regen +${(i % 50) + 1}%`,
      prev_source_hash: null,
      next_source_hash: null,
      origin: i % 2 === 0 ? 'human_confirmed' : 'imported_confirmed',
      terms_db_revision: rev,
      game_version: '3.7.0',
      note: '',
      use_count: 1,
      created_at: stamp,
      updated_at: stamp,
    });
  }
  return entries;
}

test('incremental confirm/update/delete/merge on 3,000 TM entries touches only target row, preserves conflict checks and full replace', async () => {
  const prevMode = process.env.WUWATERM_RUNTIME_MODE;
  const prevEnv = globalThis[NODE_ENVIRONMENT];
  const revV1 = 'a'.repeat(64);
  const revV2 = 'b'.repeat(64);
  const COUNT = 3_000;
  const { env } = selfhostConfig('incremental-3k');
  const runtime = createNodeEnvironment(env);

  try {
    process.env.WUWATERM_RUNTIME_MODE = 'selfhost';
    globalThis[NODE_ENVIRONMENT] = runtime;

    // 1. Seed 3,000 entries via full replace.
    const bulk = buildBulkEntries(COUNT, revV1);
    const seeded = runtime.TM_DB.replaceEntries(bulk);
    assert.equal(seeded.entries.length, COUNT);
    const initialVersion = seeded.storageVersion;

    const inspectBefore = new DatabaseSync(runtime.TM_DB.path, { readOnly: true });
    const rowsBefore = inspectBefore.prepare('SELECT id, source_text, use_count, updated_at FROM tm_entries ORDER BY id ASC').all();
    inspectBefore.close();
    assert.equal(rowsBefore.length, COUNT);
    const idBySourceBefore = new Map(rowsBefore.map(r => [r.source_text, r.id]));

    // 2. Check incremental single confirm (ADD new entry #3001) via /api/tm and direct store.
    const addRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: '增量新增段落：今汐共鸣解放。',
          targetText: 'Incremental added: Jinhsi Resonance Liberation.',
          direction: 'en',
          prevSource: null,
          nextSource: null,
          origin: 'human_confirmed',
          termsDbRevision: revV1,
          gameVersion: '3.7.0',
        },
      }),
    }));
    assert.equal(addRes.status, 200);
    const addBody = await addRes.json();
    assert.equal(addBody.status, 'added');
    assert.equal(addBody.entries.length, COUNT + 1);
    assert.notEqual(addBody.storageVersion, initialVersion);

    // Confirm directly without returning the full list.
    const directAdd = runtime.TM_DB.confirmEntry({
      sourceText: '纯增量新增段落：忌炎重击。',
      targetText: 'Direct incremental added: Jiyan Heavy Attack.',
      direction: 'en',
      prevSource: null,
      nextSource: null,
      origin: 'human_confirmed',
      termsDbRevision: revV1,
      gameVersion: '3.7.0',
    }, { includeEntries: false });
    assert.equal(directAdd.status, 'added');
    assert.equal(Object.hasOwn(directAdd, 'entries'), false);

    // Verify ALL original 3,000 rows kept their EXACT SQLite primary key `id`s (no delete-all + re-insert!).
    const inspectAfterAdd = new DatabaseSync(runtime.TM_DB.path, { readOnly: true });
    const rowsAfterAdd = inspectAfterAdd.prepare('SELECT id, source_text FROM tm_entries ORDER BY id ASC').all();
    inspectAfterAdd.close();
    assert.equal(rowsAfterAdd.length, COUNT + 2);
    for (let i = 0; i < COUNT; i += 1) {
      assert.equal(rowsAfterAdd[i].id, rowsBefore[i].id, `row ${i} id must remain unchanged after incremental insert`);
      assert.equal(rowsAfterAdd[i].source_text, rowsBefore[i].source_text);
    }

    // 3. Single confirm (UPDATE existing middle row #1500) via /api/tm.
    const midTarget = bulk[1500];
    const updateRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: midTarget.source_text,
          targetText: midTarget.target_text,
          direction: 'en',
          prevSource: null,
          nextSource: null,
          origin: 'human_confirmed',
          termsDbRevision: revV2,
          gameVersion: '3.8.0',
          note: 'updated mid row',
        },
      }),
    }));
    assert.equal(updateRes.status, 200);
    const updateBody = await updateRes.json();
    assert.equal(updateBody.status, 'updated');
    assert.equal(updateBody.entry.use_count, 2);
    assert.equal(updateBody.entry.terms_db_revision, revV2);
    assert.equal(updateBody.entry.game_version, '3.8.0');
    assert.equal(updateBody.entry.note, 'updated mid row');
    assert.equal(updateBody.entries.length, COUNT + 2);

    const inspectAfterUpdate = new DatabaseSync(runtime.TM_DB.path, { readOnly: true });
    const rowsAfterUpdate = inspectAfterUpdate.prepare('SELECT id, source_text, use_count, updated_at FROM tm_entries ORDER BY id ASC').all();
    inspectAfterUpdate.close();
    for (let i = 0; i < COUNT; i += 1) {
      assert.equal(rowsAfterUpdate[i].id, rowsBefore[i].id);
      if (i === 1500) {
        assert.equal(rowsAfterUpdate[i].use_count, 2);
        assert.notEqual(rowsAfterUpdate[i].updated_at, rowsBefore[i].updated_at);
      } else {
        assert.equal(rowsAfterUpdate[i].use_count, 1, `untouched row ${i} use_count must not change`);
        assert.equal(rowsAfterUpdate[i].updated_at, rowsBefore[i].updated_at, `untouched row ${i} updated_at must not change`);
      }
    }

    // 4. Incremental delete removes ONLY target row and leaves remaining rows' IDs intact.
    const delRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'delete',
        entry: updateBody.entries[COUNT + 1],
      }),
    }));
    assert.equal(delRes.status, 200);
    const delBody = await delRes.json();
    assert.equal(delBody.deleted, true);
    assert.equal(delBody.entries.length, COUNT + 1);

    const inspectAfterDel = new DatabaseSync(runtime.TM_DB.path, { readOnly: true });
    const rowsAfterDel = inspectAfterDel.prepare('SELECT id, source_text FROM tm_entries ORDER BY id ASC').all();
    inspectAfterDel.close();
    assert.equal(rowsAfterDel[0].id, idBySourceBefore.get(rowsAfterDel[0].source_text));
    assert.equal(rowsAfterDel[2999].id, idBySourceBefore.get(rowsAfterDel[2999].source_text));

    // 5. Incremental merge updates 1 row without downgrading human_confirmed and adds 1 row without touching other 2,999 IDs.
    const mergeExisting = {
      ...bulk[0],
      origin: 'imported_confirmed',
      use_count: 7,
    };
    const mergeNew = {
      direction: 'en',
      source_text: '增量合并新增句段。',
      target_text: 'Incremental merge new segment.',
      prev_source_hash: null,
      next_source_hash: null,
      origin: 'imported_confirmed',
      terms_db_revision: revV2,
      game_version: '3.8.0',
      note: '',
      use_count: 1,
      created_at: '2026-11-28T00:00:00Z',
      updated_at: '2026-11-28T00:00:00Z',
    };
    const mergeRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'merge',
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-28T00:00:00Z',
          entries: [mergeExisting, mergeNew],
        },
      }),
    }));
    assert.equal(mergeRes.status, 200);
    const mergeBody = await mergeRes.json();
    assert.equal(mergeBody.entries.length, COUNT + 2);
    assert.equal(mergeBody.entries[0].origin, 'human_confirmed');
    assert.equal(mergeBody.entries[0].use_count, 7);

    const inspectAfterMerge = new DatabaseSync(runtime.TM_DB.path, { readOnly: true });
    const rowsAfterMerge = inspectAfterMerge.prepare('SELECT id, source_text FROM tm_entries ORDER BY id ASC').all();
    inspectAfterMerge.close();
    assert.equal(rowsAfterMerge[1].id, rowsBefore[1].id, 'untouched row 1 id must remain unchanged after incremental merge');

    // 6. Concurrency conflict check at 3,000+ entries: Tab A snapshot vs Tab B confirm -> Tab A replace gets 409 Conflict!
    const tabASnap = await (await getTm()).json();
    assert.equal(tabASnap.entries.length, COUNT + 2);

    const tabBConfirm = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: '并发标签页B确认句段。',
          targetText: 'Concurrent Tab B confirmed segment.',
          direction: 'en',
          prevSource: null,
          nextSource: null,
          origin: 'human_confirmed',
          termsDbRevision: revV2,
          gameVersion: '3.8.0',
        },
      }),
    }));
    assert.equal(tabBConfirm.status, 200);
    const afterTabB = await tabBConfirm.json();
    assert.equal(afterTabB.entries.length, COUNT + 3);

    const conflictReplace = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'replace',
        forceReplace: true,
        expectedVersion: tabASnap.storageVersion,
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-28T00:00:00Z',
          entries: [mergeNew],
        },
      }),
    }));
    assert.equal(conflictReplace.status, 409);
    const conflictBody = await conflictReplace.json();
    assert.equal(conflictBody.code, 'tm_storage_conflict');
    assert.equal(conflictBody.entries.length, COUNT + 3);
    assert.equal(conflictBody.storageVersion, afterTabB.storageVersion);

    // 7. Full replace with matching expectedVersion.
    const fullReplaceRes = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'replace',
        forceReplace: true,
        expectedVersion: afterTabB.storageVersion,
        file: {
          format: 'wuwaterm-tm-v1',
          schema_version: 1,
          exported_at: '2026-11-28T00:00:00Z',
          entries: bulk,
        },
      }),
    }));
    assert.equal(fullReplaceRes.status, 200);
    const fullReplaceBody = await fullReplaceRes.json();
    assert.equal(fullReplaceBody.entries.length, COUNT);
    assert.notEqual(fullReplaceBody.storageVersion, afterTabB.storageVersion);

    runtime.TM_DB.close();
    runtime.DB.close();
  } finally {
    if (prevEnv === undefined) delete globalThis[NODE_ENVIRONMENT];
    else globalThis[NODE_ENVIRONMENT] = prevEnv;
    if (prevMode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
    else process.env.WUWATERM_RUNTIME_MODE = prevMode;
  }
});

test('confirmEntry and mergeEntries reject invalid inputs and enforce bounds atomically without partial writes', () => {
  const dir = mkdtempSync(join(fixtureRoot, 'bounds-'));
  const store = openTmStore(join(dir, 'tm.sqlite3'));
  try {
    const rev = 'c'.repeat(64);
    const ok = store.confirmEntry({
      sourceText: '初始句段。',
      targetText: 'Initial segment.',
      direction: 'en',
      origin: 'human_confirmed',
      termsDbRevision: rev,
      gameVersion: '3.7.0',
    });
    assert.equal(ok.status, 'added');
    const before = store.getSnapshot();

    // Validation rejections must not bump storageVersion or alter rows.
    assert.deepEqual(store.confirmEntry({
      sourceText: '未确认',
      targetText: 'Machine',
      direction: 'en',
      origin: 'machine_translated',
    }), { status: 'invalid', error: 'unconfirmed_origin' });
    assert.deepEqual(store.confirmEntry({
      sourceText: '   ',
      targetText: 'Blank source',
      direction: 'en',
    }), { status: 'invalid', error: 'field_required', field: 'source' });
    assert.deepEqual(store.confirmEntry({
      sourceText: 'Valid',
      targetText: 'x'.repeat(2001),
      direction: 'en',
    }), { status: 'invalid', error: 'field_too_long', field: 'target', max: 2000 });
    assert.deepEqual(store.getSnapshot(), before);

    // Atomic rollback of mergeEntries when an invalid later entry fails validation (first valid entry must NOT persist).
    assert.throws(() => store.mergeEntries([
      {
        direction: 'en',
        source_text: '回滚测试第一条。',
        target_text: 'Rollback test 1.',
        prev_source_hash: null,
        next_source_hash: null,
        origin: 'imported_confirmed',
        terms_db_revision: null,
        game_version: null,
        note: '',
        use_count: 1,
        created_at: '2026-11-28T00:00:00Z',
        updated_at: '2026-11-28T00:00:00Z',
      },
      {
        direction: 'en',
        source_text: '回滚测试第二条。',
        target_text: 'Rollback test 2.',
        prev_source_hash: null,
        next_source_hash: null,
        origin: 'machine_translated',
        terms_db_revision: null,
        game_version: null,
        note: '',
        use_count: 1,
        created_at: '2026-11-28T00:00:00Z',
        updated_at: '2026-11-28T00:00:00Z',
      },
    ]), /tm_unconfirmed_origin/);
    assert.deepEqual(store.getSnapshot(), before);
  } finally {
    store.close();
  }
});

test('confirmEntry rejects re-confirming a use_count=9 entry (+1 byte to 10) when store is at exact 8 MiB MAX_TM_BYTES', async () => {
  const prevMode = process.env.WUWATERM_RUNTIME_MODE;
  const prevEnv = globalThis[NODE_ENVIRONMENT];
  const { env } = selfhostConfig('exact-8mib');
  const runtime = createNodeEnvironment(env);
  const stamp = '2026-11-28T00:00:00Z';
  const rev = 'a'.repeat(64);

  try {
    process.env.WUWATERM_RUNTIME_MODE = 'selfhost';
    globalThis[NODE_ENVIRONMENT] = runtime;

    // Build a valid store at EXACTLY MAX_TM_BYTES (8 * 1,048,576 = 8,388,608 bytes) with target entry at use_count=9.
    const measureBytes = (list) => Buffer.byteLength(JSON.stringify({
      format: TM_FORMAT,
      schema_version: TM_SCHEMA_VERSION,
      exported_at: stamp,
      entries: list,
    }, null, 2) + '\n', 'utf8');
    const makeBulkEntry = (i) => ({
      direction: 'en',
      source_text: `s_${i}_${'源'.repeat(600)}`,
      target_text: `t_${i}_${'a'.repeat(1800)}`,
      prev_source_hash: null,
      next_source_hash: null,
      origin: 'human_confirmed',
      terms_db_revision: rev,
      game_version: '3.7.0',
      note: '',
      use_count: i === 0 ? 9 : 1,
      created_at: stamp,
      updated_at: stamp,
    });
    const sampleSize = measureBytes([makeBulkEntry(0), makeBulkEntry(1)]) - measureBytes([makeBulkEntry(0)]);
    const approxCount = Math.floor((MAX_TM_BYTES - 4500) / sampleSize);
    const entries = Array.from({ length: approxCount }, (_, i) => makeBulkEntry(i));
    while (measureBytes(entries) + 1200 <= MAX_TM_BYTES) {
      entries.push(makeBulkEntry(entries.length));
    }
    while (measureBytes(entries) + 600 > MAX_TM_BYTES) {
      entries.pop();
    }
    const emptyBase = measureBytes([
      ...entries,
      {
        direction: 'en',
        source_text: 's',
        target_text: 't',
        prev_source_hash: null,
        next_source_hash: null,
        origin: 'human_confirmed',
        terms_db_revision: rev,
        game_version: '3.7.0',
        note: '',
        use_count: 1,
        created_at: stamp,
        updated_at: stamp,
      },
    ]);
    const extraBytes = MAX_TM_BYTES - emptyBase;
    assert.ok(extraBytes >= 0 && extraBytes <= 3998, `expected extraBytes in 0..3998, got ${extraBytes}`);
    const srcPad = Math.min(1999, extraBytes);
    const tgtPad = extraBytes - srcPad;
    entries.push({
      direction: 'en',
      source_text: 's'.repeat(1 + srcPad),
      target_text: 't'.repeat(1 + tgtPad),
      prev_source_hash: null,
      next_source_hash: null,
      origin: 'human_confirmed',
      terms_db_revision: rev,
      game_version: '3.7.0',
      note: '',
      use_count: 1,
      created_at: stamp,
      updated_at: stamp,
    });
    const exactBytes = Buffer.byteLength(serializeTranslationMemory({
      format: TM_FORMAT,
      schema_version: TM_SCHEMA_VERSION,
      exported_at: stamp,
      entries,
    }), 'utf8');
    assert.equal(exactBytes, MAX_TM_BYTES);

    const vBefore = runtime.TM_DB.replaceEntries(entries).storageVersion;

    // Re-confirming entry[0] with identical revision, gameVersion, and note bumps use_count 9 -> 10 (+1 byte) -> MUST reject 413 list_too_large!
    const res = await postTm(new Request('http://127.0.0.1/api/tm', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        action: 'confirm',
        candidate: {
          sourceText: entries[0].source_text,
          targetText: entries[0].target_text,
          direction: 'en',
          prevSource: null,
          nextSource: null,
          origin: 'human_confirmed',
          termsDbRevision: rev,
          gameVersion: '3.7.0',
          note: '',
        },
      }),
    }));
    assert.equal(res.status, 413);
    const body = await res.json();
    assert.equal(body.status, 'invalid');
    assert.equal(body.error, 'list_too_large');
    const after = runtime.TM_DB.getSnapshot();
    assert.equal(after.storageVersion, vBefore);
    assert.equal(after.entries[0].use_count, 9);

    // Export serialization must still succeed within MAX_TM_BYTES.
    const exported = serializeTranslationMemory({
      format: TM_FORMAT,
      schema_version: TM_SCHEMA_VERSION,
      exported_at: stamp,
      entries: after.entries,
    });
    assert.equal(Buffer.byteLength(exported, 'utf8'), MAX_TM_BYTES);

    runtime.TM_DB.close();
    runtime.DB.close();
  } finally {
    if (prevEnv === undefined) delete globalThis[NODE_ENVIRONMENT];
    else globalThis[NODE_ENVIRONMENT] = prevEnv;
    if (prevMode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
    else process.env.WUWATERM_RUNTIME_MODE = prevMode;
  }
});

test('SQLite mergeEntries keeps a single provenance witness, completes only within the same revision, is idempotent, and never fabricates verified_fresh', () => {
  const dir = mkdtempSync(join(fixtureRoot, 'provenance-merge-'));
  const store = openTmStore(join(dir, 'tm.sqlite3'));
  const stamp = '2026-11-27T00:00:00Z';
  const prev = '前一句。';
  const next = '后一句。';
  const prevHash = tmKeys(prev).context_hash;
  const nextHash = tmKeys(next).context_hash;
  try {
    // Local record: (null, 3.0) imported_confirmed.
    const added = store.confirmEntry({
      sourceText: '主C',
      targetText: 'main DPS',
      direction: 'en',
      prevSource: prev,
      nextSource: next,
      origin: 'imported_confirmed',
      termsDbRevision: null,
      gameVersion: '3.0',
    }, { now: new Date(stamp) });
    assert.equal(added.status, 'added');

    // Imported record: (r14, null) human_confirmed with note.
    const incoming = [{
      direction: 'en',
      source_text: '主C',
      target_text: 'main DPS',
      prev_source_hash: prevHash,
      next_source_hash: nextHash,
      origin: 'human_confirmed',
      terms_db_revision: 'r14',
      game_version: null,
      note: '人工',
      use_count: 1,
      created_at: stamp,
      updated_at: stamp,
    }];
    const once = store.mergeEntries(incoming);
    const twice = store.mergeEntries(incoming);
    assert.deepEqual(twice.entries, once.entries);
    assert.equal(once.entries.length, 1);
    assert.equal(once.entries[0].origin, 'human_confirmed');
    assert.equal(once.entries[0].use_count, 1);
    assert.equal(once.entries[0].terms_db_revision, 'r14');
    assert.equal(once.entries[0].game_version, null);
    assert.equal(once.entries[0].note, '人工');

    // Must NOT be classified as verified_fresh under live basis (r14, 3.0).
    const [hit] = matchTmLookupIndex(buildTmLookupIndex(once.entries), '主C', 'en', {
      prevSource: prev,
      nextSource: next,
      currentTermsDbRevision: 'r14',
      currentGameVersion: '3.0',
    });
    assert.equal(hit.matchKind, TM_MATCH_CONTEXT_EXACT);
    assert.equal(hit.freshness, TM_FRESHNESS_UNKNOWN);
    assert.equal(hit.needsRecheck, true);

    // Cross-revision (r15, 3.1) must not splice game_version onto local (r14, null).
    const cross = store.mergeEntries([{
      ...incoming[0],
      origin: 'imported_confirmed',
      terms_db_revision: 'r15',
      game_version: '3.1',
    }]);
    assert.equal(cross.entries[0].terms_db_revision, 'r14');
    assert.equal(cross.entries[0].game_version, null);

    // Same revision (r14, 3.0) completes missing game_version legitimately.
    const completed = store.mergeEntries([{
      ...incoming[0],
      origin: 'imported_confirmed',
      terms_db_revision: 'r14',
      game_version: '3.0',
    }]);
    assert.equal(completed.entries[0].terms_db_revision, 'r14');
    assert.equal(completed.entries[0].game_version, '3.0');
    const [verifiedHit] = matchTmLookupIndex(buildTmLookupIndex(completed.entries), '主C', 'en', {
      prevSource: prev,
      nextSource: next,
      currentTermsDbRevision: 'r14',
      currentGameVersion: '3.0',
    });
    assert.equal(verifiedHit.freshness, TM_FRESHNESS_VERIFIED);
    assert.equal(verifiedHit.needsRecheck, false);
  } finally {
    store.close();
  }
});

test('a TM snapshot reads the committed version while another connection holds the writer lock', () => {
  const { dir } = selfhostConfig('snapshot');
  const store = openTmStore(join(dir, 'tm.sqlite3'));
  const writer = new DatabaseSync(store.path);
  try {
    const before = store.getSnapshot();
    writer.exec('BEGIN IMMEDIATE');
    assert.deepEqual(store.getSnapshot(), before);
  } finally {
    writer.close();
    store.close();
  }
});

test('opening incompatible TM metadata or columns leaves the database intact', () => {
  for (const sql of [
    "UPDATE tm_schema SET value='other' WHERE key='format'",
    "UPDATE tm_schema SET value='2' WHERE key='schema_version'",
    'ALTER TABLE tm_entries RENAME COLUMN note TO memo',
    'ALTER TABLE tm_entries DROP COLUMN updated_at',
  ]) {
    const path = join(selfhostConfig('incompatible').dir, 'tm.sqlite3');
    openTmStore(path).close();
    const db = new DatabaseSync(path);
    try { db.exec(sql); } finally { db.close(); }
    const before = readFileSync(path);
    assert.throws(() => openTmStore(path), /Invalid self-host/, sql);
    assert.deepEqual(readFileSync(path), before);
  }
});
