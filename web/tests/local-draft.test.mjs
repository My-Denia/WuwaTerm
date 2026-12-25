import assert from 'node:assert/strict';
import test from 'node:test';

import { draftSnippet, isQuotaError, makeDraftFile } from '../lib/local-draft.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

test('draftSnippet extracts opening words from source or target and tolerates corrupted JSON', () => {
  assert.equal(draftSnippet(JSON.stringify({ source: '  今汐\n\n在今州城巡视。  ', target: 'Jinhsi.' })), '今汐 在今州城巡视。');
  assert.equal(draftSnippet(JSON.stringify({ source: '', target: 'Only target text' })), 'Only target text');
  assert.equal(draftSnippet(JSON.stringify({ source: 'a'.repeat(60) }), 10), `${'a'.repeat(10)}…`);
  assert.equal(draftSnippet('{not-json'), '');
});

test('isQuotaError detects browser quota errors and ignores ordinary failures', () => {
  assert.equal(isQuotaError(Object.assign(new Error('full'), { name: 'QuotaExceededError' })), true);
  assert.equal(isQuotaError({ code: 22 }), true);
  assert.equal(isQuotaError(new Error('boom')), false);
});

test('makeDraftFile restores through importFile, keeps in-manuscript profiles, excludes TB/TM, and guards overwrite', async () => {
  const doc1 = createWorkbenchController({ disableLocalStructureWorker: true });
  doc1.setTermbaseEntries([{
    id: 'tb-1', source: '主C', target: 'SECRET_TERMBASE_MARKER', direction: 'en',
    kind: 'community_term', note: '', updated_at: '2026-12-25T00:00:00Z',
  }]);
  doc1.setTmEntries([{
    id: 'tm-1', source: '另一句', target: 'SECRET_TM_MARKER', direction: 'en',
    created_at: '2026-12-25T00:00:00Z', updated_at: '2026-12-25T00:00:00Z',
    confirmed_count: 1, dictionary_revision: null, game_version: null,
  }]);
  doc1.editText('source', '今汐在今州城巡视。');
  doc1.editText('target', 'Jinhsi patrols Jinzhou City.');
  doc1.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' });

  const artifact = doc1.save();
  assert.ok(artifact);
  assert.equal(artifact.content.includes('SECRET_TERMBASE_MARKER'), false);
  assert.equal(artifact.content.includes('SECRET_TM_MARKER'), false);
  assert.equal(artifact.content.includes('Magistrate'), true);

  const doc2 = createWorkbenchController({ disableLocalStructureWorker: true });
  const restored = await doc2.importFile(makeDraftFile(artifact.content), { localDraft: true });
  assert.equal(restored.status, 'imported');
  assert.equal(doc2.getSnapshot().draft.source, '今汐在今州城巡视。');
  assert.equal(doc2.getSnapshot().draft.target, 'Jinhsi patrols Jinzhou City.');
  assert.deepEqual(doc2.getSnapshot().entityProfiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' }]);
  assert.equal(doc2.getSnapshot().importedCanonical, null);
  assert.equal(doc2.getSnapshot().notice, 'restoredLocalDraft');

  const doc3 = createWorkbenchController({ disableLocalStructureWorker: true });
  doc3.editText('source', '页面已有内容。');
  assert.equal((await doc3.importFile(makeDraftFile(artifact.content), { localDraft: true })).status, 'needs_confirm_workfile');
  assert.equal((await doc3.importFile(makeDraftFile('{broken'), { localDraft: true })).status, 'error');
  assert.equal(doc3.getSnapshot().draft.source, '页面已有内容。');

  doc1.dispose();
  doc2.dispose();
  doc3.dispose();
});
