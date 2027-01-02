import assert from 'node:assert/strict';
import test from 'node:test';

import { draftSnippet, draftWriteAction, isLocalDraftEnabled, localDraftSupported, makeDraftFile, readRecoverableDrafts } from '../lib/local-draft.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

test('drafts require IndexedDB, both lock operations and readable storage', t => {
  function install(name, value) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, name, previous);
      else delete globalThis[name];
    });
    Object.defineProperty(globalThis, name, { configurable: true, writable: true, value });
  }
  const localStorage = { getItem: () => 'true' };
  const locks = { request() {}, query() {} };
  install('window', { localStorage });
  install('navigator', { locks });
  install('indexedDB', {});
  assert.equal(localDraftSupported(), true);
  assert.equal(isLocalDraftEnabled(), true);
  for (const key of ['request', 'query']) {
    globalThis.navigator.locks = { ...locks, [key]: undefined };
    assert.equal(localDraftSupported(), false, key);
  }
  globalThis.navigator.locks = locks;
  globalThis.indexedDB = undefined;
  assert.equal(localDraftSupported(), false, 'missing IndexedDB');
  globalThis.indexedDB = {};
  assert.equal(localDraftSupported(), true);
  localStorage.getItem = () => { throw new Error('storage blocked'); };
  assert.equal(isLocalDraftEnabled(), false);
});

test('makeDraftFile restores through importFile, keeps in-manuscript profiles, leaves importedCanonical null, and guards overwrite', async () => {
  const doc1 = createWorkbenchController();
  doc1.editText('source', '今汐在今州城巡视。');
  doc1.editText('target', 'Jinhsi patrols Jinzhou City.');
  doc1.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' });

  const artifact = doc1.save();
  assert.ok(artifact);

  const doc2 = createWorkbenchController();
  const restored = await doc2.importFile(makeDraftFile(artifact.content), { localDraft: true });
  assert.equal(restored.status, 'imported');
  assert.equal(doc2.getSnapshot().draft.source, '今汐在今州城巡视。');
  assert.equal(doc2.getSnapshot().draft.target, 'Jinhsi patrols Jinzhou City.');
  assert.deepEqual(doc2.getSnapshot().entityProfiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' }]);
  assert.equal(doc2.getSnapshot().importedCanonical, null);
  assert.equal(doc2.getSnapshot().notice, 'restoredLocalDraft');

  const doc3 = createWorkbenchController();
  doc3.editText('source', '页面已有内容。');
  assert.equal((await doc3.importFile(makeDraftFile(artifact.content), { localDraft: true })).status, 'needs_confirm_workfile');
  assert.equal((await doc3.importFile(makeDraftFile('{broken'), { localDraft: true })).status, 'error');
  assert.equal(doc3.getSnapshot().draft.source, '页面已有内容。');

  doc1.dispose();
  doc2.dispose();
  doc3.dispose();
});

test('over-cap comparisons never admit draft writes and a failed digest waits for retry or edits', () => {
  const large = { digest: 'oversize', capExceeded: true };
  assert.equal(draftWriteAction(large, 'saved'), 'too_large');
  assert.equal(draftWriteAction(large, large.digest), 'skip');
  const failed = { digest: 'quota' };
  assert.equal(draftWriteAction(failed, failed.digest), 'skip');
  assert.equal(draftWriteAction(failed, null), 'write');
  assert.equal(draftWriteAction({ digest: 'edit' }, failed.digest), 'write');
});

test('draft previews count Unicode scalars, fold whitespace and stop after the first extra character', () => {
  assert.equal(draftSnippet(' \r\n', '\t 一  二 '), '一 二');
  const prefix = '😀'.repeat(48);
  assert.equal(draftSnippet(prefix + '   ', ''), prefix);
  assert.equal(draftSnippet(prefix + '一'.repeat(1_000_000), ''), prefix + '…');
  assert.equal(draftSnippet('a'.repeat(47) + '\r\n b', ''), 'a'.repeat(47) + ' …');
});

test('readRecoverableDrafts unpacks target-only legacy records and reuses precomputed snippets without JSON.parse', async t => {
  function install(name, value) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    t.after(() => {
      if (previous) Object.defineProperty(globalThis, name, previous);
      else delete globalThis[name];
    });
    Object.defineProperty(globalThis, name, { configurable: true, writable: true, value });
  }
  const rows = [
    { id: 'legacy-target-only', savedAt: 1000, text: JSON.stringify({ source: '', target: '仅译文预览' }) },
    { id: 'empty-precomputed', savedAt: 1500, text: JSON.stringify({ source: '不应解析', target: '' }), snippet: '' },
    { id: 'precomputed-snippet', savedAt: 2000, text: 'not-json{placeholder', snippet: '预存摘要' },
  ];
  install('window', { localStorage: { getItem: () => 'true' } });
  install('navigator', { locks: { query: async () => ({ held: [] }), request: async () => {} } });
  install('indexedDB', {
    open() {
      const openReq = {
        result: {
          objectStoreNames: { contains: () => true },
          transaction() {
            const tx = {
              objectStore() {
                return {
                  getAll() {
                    const req = { result: rows, onsuccess: null };
                    queueMicrotask(() => {
                      req.onsuccess?.();
                      tx.oncomplete?.();
                    });
                    return req;
                  },
                };
              },
              oncomplete: null,
              onabort: null,
            };
            return tx;
          },
          close() {},
        },
        onupgradeneeded: null,
        onerror: null,
        onsuccess: null,
      };
      queueMicrotask(() => openReq.onsuccess?.());
      return openReq;
    },
  });

  const summaries = await readRecoverableDrafts();
  assert.deepEqual(summaries, [
    { id: 'precomputed-snippet', savedAt: 2000, snippet: '预存摘要' },
    { id: 'empty-precomputed', savedAt: 1500, snippet: '' },
    { id: 'legacy-target-only', savedAt: 1000, snippet: '仅译文预览' },
  ]);
});
