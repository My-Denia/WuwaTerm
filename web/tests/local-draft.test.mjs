import assert from 'node:assert/strict';
import test from 'node:test';

import { makeDraftFile } from '../lib/local-draft.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

test('makeDraftFile restores through importFile, keeps in-manuscript profiles, leaves importedCanonical null, and guards overwrite', async () => {
  const doc1 = createWorkbenchController({ disableLocalStructureWorker: true });
  doc1.editText('source', '今汐在今州城巡视。');
  doc1.editText('target', 'Jinhsi patrols Jinzhou City.');
  doc1.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Magistrate' });

  const artifact = doc1.save();
  assert.ok(artifact);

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
