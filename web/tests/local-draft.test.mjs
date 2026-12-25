import assert from 'node:assert/strict';
import test from 'node:test';

import {
  LOCAL_DRAFT_ENABLED_KEY,
  LOCAL_DRAFT_TAB_ID_KEY,
  createLocalDraftSession,
  decideRecoveryAction,
  draftPreview,
  makeDraftFile,
} from '../lib/local-draft.ts';
import { MAX_V3_WORKFILE_BYTES } from '../lib/manuscript.js';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

function memoryStorage({ throwOnSet = null } = {}) {
  const map = new Map();
  return {
    map,
    getItem: key => (map.has(key) ? map.get(key) : null),
    setItem: (key, value) => {
      if (throwOnSet) throw throwOnSet;
      map.set(key, String(value));
    },
    removeItem: key => { map.delete(key); },
  };
}

function memoryDb({ failPut = null, failRead = null } = {}) {
  const rows = new Map();
  let deletedCount = 0;
  let openedCount = 0;
  return {
    rows,
    get deletedCount() { return deletedCount; },
    get openedCount() { return openedCount; },
    async readAll() {
      openedCount += 1;
      if (failRead) throw failRead;
      return [...rows.values()].sort((a, b) => b.updatedAt - a.updatedAt);
    },
    async put(record) {
      openedCount += 1;
      if (failPut) throw failPut;
      rows.set(record.id, { ...record });
    },
    async remove(id) {
      openedCount += 1;
      rows.delete(id);
    },
    async deleteDatabase() {
      rows.clear();
      deletedCount += 1;
    },
    close() {},
  };
}

function memoryLocks() {
  const held = new Set();
  return {
    verified: true,
    held,
    async acquire(id) {
      if (held.has(id)) return null;
      held.add(id);
      return () => { held.delete(id); };
    },
    async heldIds() {
      return new Set(held);
    },
  };
}

function memoryChannelHub() {
  const listeners = new Set();
  return {
    connect() {
      const own = new Set();
      return {
        post(message) {
          for (const listener of listeners) {
            if (!own.has(listener)) listener(message);
          }
        },
        subscribe(listener) {
          own.add(listener);
          listeners.add(listener);
          return () => {
            own.delete(listener);
            listeners.delete(listener);
          };
        },
        close() {
          for (const listener of own) listeners.delete(listener);
          own.clear();
        },
      };
    },
  };
}

test('default off touches zero browser storage; opt-in saves canonical manuscript and turning off deletes immediately', async () => {
  const local = memoryStorage();
  const sessionStore = memoryStorage();
  const db = memoryDb();
  const locks = memoryLocks();
  const session = createLocalDraftSession({
    localStorage: local,
    sessionStorage: sessionStore,
    db,
    locks,
    channel: null,
    now: () => 1_700_000_000_000,
    uid: () => 'tab-1',
  });

  // Default OFF: loadRecoverable never even opens IndexedDB.
  assert.equal(session.isEnabled(), false);
  const initial = await session.loadRecoverable();
  assert.deepEqual(initial, { own: null, others: [] });
  assert.equal(db.openedCount, 0);
  assert.equal(local.map.size, 0);
  assert.equal(sessionStore.map.size, 0);

  // Opt in and save exact manuscript output from controller.
  assert.deepEqual(await session.enable(), { ok: true });
  assert.equal(local.getItem(LOCAL_DRAFT_ENABLED_KEY), 'true');

  const doc = createWorkbenchController({ disableLocalStructureWorker: true });
  doc.editText('source', '今汐在今州城巡视。');
  doc.editText('target', 'Jinhsi patrols Jinzhou City.');
  doc.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '令尹' });
  const savedArtifact = doc.save();
  assert.ok(savedArtifact);

  const putResult = await session.save(savedArtifact.content, draftPreview(doc.getSnapshot().draft.source, doc.getSnapshot().draft.target));
  assert.equal(putResult.ok, true);
  assert.equal(db.rows.size, 1);
  assert.equal(db.rows.get('tab-1')?.content, savedArtifact.content);

  // Turning off deletes flag, tab id, records, and database immediately.
  await session.disable();
  assert.equal(session.isEnabled(), false);
  assert.equal(local.map.size, 0);
  assert.equal(sessionStore.map.size, 0);
  assert.equal(db.rows.size, 0);
  assert.equal(db.deletedCount, 1);
  assert.equal(locks.held.size, 0);

  doc.dispose();
  session.dispose();
});

test('local draft restores through open-manuscript path, excludes standalone termbase and TM, and keeps in-manuscript profiles', async () => {
  const local = memoryStorage();
  const db = memoryDb();
  const locks = memoryLocks();

  const doc1 = createWorkbenchController({ disableLocalStructureWorker: true });
  // Populate standalone personal termbase and TM entries: neither may enter the local draft.
  doc1.setTermbaseEntries([{
    id: 'tb-secret-1',
    source: '主C',
    target: 'SECRET_TERMBASE_MARKER',
    direction: 'en',
    kind: 'community_term',
    note: 'SECRET_TB_NOTE',
    updated_at: '2026-12-25T00:00:00Z',
  }]);
  doc1.setTmEntries([{
    id: 'tm-secret-1',
    source: '另一句记忆原文',
    target: 'SECRET_TM_MEMORY_MARKER',
    direction: 'en',
    created_at: '2026-12-25T00:00:00Z',
    updated_at: '2026-12-25T00:00:00Z',
    confirmed_count: 1,
    dictionary_revision: null,
    game_version: null,
  }]);
  doc1.editText('source', '今汐在今州城巡视。');
  doc1.editText('target', 'Jinhsi patrols Jinzhou City.');
  doc1.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' });

  const artifact = doc1.save();
  assert.ok(artifact);
  assert.equal(artifact.content.includes('SECRET_TERMBASE_MARKER'), false);
  assert.equal(artifact.content.includes('SECRET_TB_NOTE'), false);
  assert.equal(artifact.content.includes('SECRET_TM_MEMORY_MARKER'), false);
  assert.equal(artifact.content.includes('Magistrate'), true);

  const s1 = createLocalDraftSession({
    localStorage: local,
    sessionStorage: memoryStorage(),
    db,
    locks,
    channel: null,
    uid: () => 'tab-restore',
  });
  await s1.enable();
  await s1.save(artifact.content, draftPreview(doc1.getSnapshot().draft.source, doc1.getSnapshot().draft.target));
  s1.dispose();

  // Restore into a fresh controller via the exact open-manuscript importFile() path.
  const doc2 = createWorkbenchController({ disableLocalStructureWorker: true });
  const stored = db.rows.get('tab-restore');
  assert.ok(stored);
  const outcome = await doc2.importFile(makeDraftFile(stored.content), { localDraft: true });
  assert.equal(outcome.status, 'imported');
  assert.equal(doc2.getSnapshot().draft.source, '今汐在今州城巡视。');
  assert.equal(doc2.getSnapshot().draft.target, 'Jinhsi patrols Jinzhou City.');
  assert.deepEqual(doc2.getSnapshot().entityProfiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' }]);
  // Restoring from browser draft does not claim it matches an imported file on disk.
  assert.equal(doc2.getSnapshot().importedCanonical, null);
  assert.equal(doc2.getSnapshot().notice, 'restoredLocalDraft');

  // When the page already holds unsaved work, importFile asks for confirmation instead of silently overwriting.
  const doc3 = createWorkbenchController({ disableLocalStructureWorker: true });
  doc3.editText('source', '页面上已有内容。');
  const confirmOutcome = await doc3.importFile(makeDraftFile(stored.content), { localDraft: true });
  assert.equal(confirmOutcome.status, 'needs_confirm_workfile');
  assert.equal(doc3.getSnapshot().draft.source, '页面上已有内容。');

  // Corrupted stored payload is rejected cleanly without touching open work.
  const corruptOutcome = await doc3.importFile(makeDraftFile('{not-valid-json'), { localDraft: true });
  assert.equal(corruptOutcome.status, 'error');
  assert.equal(doc3.getSnapshot().draft.source, '页面上已有内容。');

  doc1.dispose();
  doc2.dispose();
  doc3.dispose();
});

test('two tabs editing simultaneously never clobber each other, duplicated tabs split ids, and each tab reloads its own draft', async () => {
  const local = memoryStorage();
  const db = memoryDb();
  const locks = memoryLocks();
  const hub = memoryChannelHub();
  let seq = 0;
  const uid = () => `tab-${++seq}`;
  let clock = 1000;
  const now = () => (clock += 100);

  const sessionAStorage = memoryStorage();
  const sessionBStorage = memoryStorage();

  const tabA = createLocalDraftSession({
    localStorage: local,
    sessionStorage: sessionAStorage,
    db,
    locks,
    channel: hub.connect(),
    uid,
    now,
    retryLockDelayMs: 0,
  });
  await tabA.enable();
  const docA = createWorkbenchController({ disableLocalStructureWorker: true });
  docA.editText('source', '第一章原文');
  docA.editText('target', 'Chapter 1 target');
  const contentA = docA.save().content;
  await tabA.save(contentA, '第一章原文');

  // Tab B opens while Tab A is live: must NOT see Tab A's active draft as unclaimed, and writes to its own slot.
  const tabB = createLocalDraftSession({
    localStorage: local,
    sessionStorage: sessionBStorage,
    db,
    locks,
    channel: hub.connect(),
    uid,
    now,
    retryLockDelayMs: 0,
  });
  const loadedB = await tabB.loadRecoverable();
  assert.equal(loadedB.own, null);
  assert.deepEqual(loadedB.others, []);

  const docB = createWorkbenchController({ disableLocalStructureWorker: true });
  docB.editText('source', '第二章原文');
  docB.editText('target', 'Chapter 2 target');
  const contentB = docB.save().content;
  await tabB.save(contentB, '第二章原文');

  assert.notEqual(tabA.currentTabId(), tabB.currentTabId());
  assert.equal(db.rows.size, 2);

  // Duplicated tab starts with Tab A's sessionStorage id while Tab A is still open: allocates a fresh id instead of stealing Tab A's slot.
  const dupStorage = memoryStorage();
  dupStorage.setItem(LOCAL_DRAFT_TAB_ID_KEY, sessionAStorage.getItem(LOCAL_DRAFT_TAB_ID_KEY));
  const dupTab = createLocalDraftSession({
    localStorage: local,
    sessionStorage: dupStorage,
    db,
    locks,
    channel: hub.connect(),
    uid,
    now,
    retryLockDelayMs: 0,
  });
  const dupLoaded = await dupTab.loadRecoverable();
  assert.equal(dupLoaded.own, null);
  assert.deepEqual(dupLoaded.others, []);
  assert.notEqual(dupTab.currentTabId(), tabA.currentTabId());
  dupTab.dispose();

  // Clearing in Tab A does not eat Tab B's actively locked draft.
  await tabA.clearOwnAndUnclaimed();
  assert.equal(db.rows.has(tabA.currentTabId()), false);
  assert.equal(db.rows.get(tabB.currentTabId())?.content, contentB);

  // Save Tab A again, then simulate both tabs reloading independently.
  await tabA.save(contentA, '第一章原文');
  tabA.dispose();
  tabB.dispose();

  const tabAReloaded = createLocalDraftSession({
    localStorage: local,
    sessionStorage: sessionAStorage,
    db,
    locks,
    channel: hub.connect(),
    uid,
    now,
    retryLockDelayMs: 0,
  });
  const tabBReloaded = createLocalDraftSession({
    localStorage: local,
    sessionStorage: sessionBStorage,
    db,
    locks,
    channel: hub.connect(),
    uid,
    now,
    retryLockDelayMs: 0,
  });
  const recA = await tabAReloaded.loadRecoverable();
  const recB = await tabBReloaded.loadRecoverable();
  assert.equal(recA.own?.content, contentA);
  assert.equal(recB.own?.content, contentB);

  // Disabling in Tab A notifies Tab B and wipes the entire database.
  let bNotifiedDisabled = false;
  tabBReloaded.subscribeChannel(msg => {
    if (msg.type === 'disabled') {
      bNotifiedDisabled = true;
      tabBReloaded.handleExternalDisable();
    }
  });
  await tabAReloaded.disable();
  assert.equal(bNotifiedDisabled, true);
  assert.equal(db.rows.size, 0);
  assert.equal(sessionBStorage.map.size, 0);

  docA.dispose();
  docB.dispose();
  tabAReloaded.dispose();
  tabBReloaded.dispose();
});

test('recovery decision refuses auto-overwrite when page has work, URL has ?q=, or multiple crashed drafts exist', () => {
  const draft1 = { id: 'd1', updatedAt: 200, content: '{}', byteLength: 2, preview: 'Draft 1' };
  const draft2 = { id: 'd2', updatedAt: 100, content: '{}', byteLength: 2, preview: 'Draft 2' };

  assert.equal(
    decideRecoveryAction({ own: draft1, others: [], hasUrlQuery: false, pageHasWork: false, locksVerified: true }).kind,
    'auto',
  );
  assert.equal(
    decideRecoveryAction({ own: null, others: [draft1], hasUrlQuery: false, pageHasWork: false, locksVerified: true }).kind,
    'auto',
  );
  // Existing page content or URL query ?q= must prompt, never auto-overwrite or hijack lookup mode.
  assert.equal(
    decideRecoveryAction({ own: draft1, others: [], hasUrlQuery: true, pageHasWork: false, locksVerified: true }).kind,
    'prompt',
  );
  assert.equal(
    decideRecoveryAction({ own: draft1, others: [], hasUrlQuery: false, pageHasWork: true, locksVerified: true }).kind,
    'prompt',
  );
  // Two crashed drafts or unverified cross-tab locks must prompt rather than guessing.
  assert.equal(
    decideRecoveryAction({ own: null, others: [draft1, draft2], hasUrlQuery: false, pageHasWork: false, locksVerified: true }).kind,
    'prompt',
  );
  assert.equal(
    decideRecoveryAction({ own: null, others: [draft1], hasUrlQuery: false, pageHasWork: false, locksVerified: false }).kind,
    'prompt',
  );
});

test('quota full, blocked storage, and oversize payloads report explicit failures instead of pretending saved', async () => {
  const blockedLocal = memoryStorage({ throwOnSet: Object.assign(new Error('blocked'), { name: 'SecurityError' }) });
  const blockedSession = createLocalDraftSession({
    localStorage: blockedLocal,
    sessionStorage: null,
    db: memoryDb(),
    locks: memoryLocks(),
    channel: null,
  });
  assert.deepEqual(await blockedSession.enable(), { ok: false, reason: 'unavailable' });

  const local = memoryStorage();
  const quotaDb = memoryDb({ failPut: Object.assign(new Error('full'), { name: 'QuotaExceededError' }) });
  const quotaSession = createLocalDraftSession({
    localStorage: local,
    sessionStorage: memoryStorage(),
    db: quotaDb,
    locks: memoryLocks(),
    channel: null,
  });
  await quotaSession.enable();
  assert.deepEqual(await quotaSession.save('{"format":"wuwaterm-manuscript-v1"}', 'x'), { ok: false, reason: 'quota' });

  const okDb = memoryDb();
  const sizeSession = createLocalDraftSession({
    localStorage: local,
    sessionStorage: memoryStorage(),
    db: okDb,
    locks: memoryLocks(),
    channel: null,
  });
  await sizeSession.enable();
  const oversize = 'a'.repeat(MAX_V3_WORKFILE_BYTES + 1);
  assert.deepEqual(await sizeSession.save(oversize, 'huge'), { ok: false, reason: 'too_large' });
  assert.equal(okDb.rows.size, 0);

  blockedSession.dispose();
  quotaSession.dispose();
  sizeSession.dispose();
});
