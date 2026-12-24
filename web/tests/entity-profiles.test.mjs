// Character cards (entity profiles): what may be saved, how long they live, and that translation requests carry them.
import assert from 'node:assert/strict';
import test from 'node:test';
import { validateEntityProfileDraft } from '../lib/entity-profiles.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { documentRoute } from './helpers/document-fake.mjs';

test('entity_profiles validation, caps, and session clear on manuscript switch', () => {
  // 1. Validation matches BFF & Core bounds (trim Unicode edge whitespace, dedupe, 6-entry & 180-scalar caps).
  assert.equal(validateEntityProfileDraft({ name: '  \u0085  ' }, []).ok, false);
  assert.equal(validateEntityProfileDraft({ name: 'a\u0000b' }, []).ok, false);
  assert.equal(validateEntityProfileDraft({ name: 'a\uD800b' }, []).ok, false);
  assert.equal(validateEntityProfileDraft({ name: '今汐', pronoun: 'ze' }, []).ok, false);
  assert.equal(validateEntityProfileDraft({ name: '今汐', address: '称'.repeat(25) }, []).ok, false);
  const trimmed = validateEntityProfileDraft({
    name: ' \u0085今汐 ',
    rendering: ' Jinhsi\u001c',
    pronoun: 'she',
    address: ' 小姐 ',
  }, []);
  assert.equal(trimmed.ok, true);
  assert.deepEqual(trimmed.profile, { name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '小姐' });
  assert.equal(validateEntityProfileDraft({ name: '今汐' }, [trimmed.profile]).code, 'duplicate_name');

  // 2. Controller session state enforces caps and clears automatically on manuscript replacement/clear.
  const sessionCtrl = createWorkbenchController({ initialMode: 'manuscript' });
  for (let i = 0; i < 6; i += 1) {
    const res = sessionCtrl.upsertEntityProfile({ name: `角色${i}`, rendering: `Role ${i}`, pronoun: 'they', address: '' });
    assert.equal(res.ok, true);
  }
  assert.equal(sessionCtrl.getSnapshot().entityProfiles.length, 6);
  assert.equal(sessionCtrl.upsertEntityProfile({ name: '角色6' }).code, 'limit_reached');
  assert.equal(sessionCtrl.upsertEntityProfile({ name: '角色0', rendering: 'Lead 0', pronoun: 'she', address: '阁下' }, 0).ok, true);
  assert.equal(sessionCtrl.getSnapshot().entityProfiles[0].rendering, 'Lead 0');
  assert.equal(sessionCtrl.removeEntityProfile(5), true);
  assert.equal(sessionCtrl.getSnapshot().entityProfiles.length, 5);
  // 180-scalar total budget rejection.
  assert.equal(
    sessionCtrl.upsertEntityProfile({ name: '超'.repeat(60), rendering: 'R'.repeat(60), pronoun: 'they', address: 'A'.repeat(24) }).code,
    'budget_exceeded',
  );

  // Switching/clearing manuscript automatically clears session entityProfiles.
  sessionCtrl.replaceWithText('新稿件正文');
  assert.deepEqual(sessionCtrl.getSnapshot().entityProfiles, []);
  sessionCtrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
  assert.equal(sessionCtrl.getSnapshot().entityProfiles.length, 1);
  assert.equal(sessionCtrl.clearDraft(), true);
  assert.deepEqual(sessionCtrl.getSnapshot().entityProfiles, []);
  sessionCtrl.dispose();
});

test('every translation request carries the character cards', async t => {
  const route = documentRoute(() => 'Jinhsi arrived.');
  const ctrl = createWorkbenchController({ initialCapabilities: ['document-translation-v1'], initialMode: 'manuscript', streamPost: route.streamPost });
  t.after(() => ctrl.dispose());
  ctrl.edit({ source: `今汐到了。${'甲'.repeat(1_700)}\n\n今汐走了。${'乙'.repeat(1_700)}`, target: '', direction: 'en', alignments: null });
  ctrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
  await ctrl.startTranslateRun();
  for (let i = 0; i < 200 && ctrl.getSnapshot().run.phase !== 'done'; i += 1) await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(route.calls.length, 2);
  for (const { body } of route.calls) assert.deepEqual(body.profiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she' }]);

  ctrl.edit({ source: '今汐到了。', target: '', direction: 'en', alignments: null });
  ctrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
  await ctrl.translateInReview();
  assert.equal(route.calls.length, 3);
  assert.equal(route.calls[2].body.profiles.length, 1);
});
