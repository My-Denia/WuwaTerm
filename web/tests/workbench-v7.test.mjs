import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { createCanonicalComputer } from '../lib/canonical-worker-client.ts';
import { resolveEntityProfileEditIndex } from '../lib/document-anchor.ts';
import {
  CAPABILITY_LONG_DOC_LEDGER,
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_USER_MEMORY_CONTEXT,
} from '../lib/knowledge-query.js';
import {
  MAX_V7_WORKFILE_BYTES,
  WORKFILE_FORMAT_V6,
  WORKFILE_FORMAT_V7,
  entityProfileNameKey,
  leaveGuardActive,
  manuscriptSaveView,
  parseWorkfile,
} from '../lib/manuscript.js';
import { msg } from '../lib/messages.ts';
import { CAPABILITY_TRANSLATION_CONTEXT } from '../lib/semantic-review.js';
import { canonicalOf, createWorkbenchController, workPresent } from '../lib/workbench-controller.ts';

const fileOf = (name, text) => {
  const bytes = new TextEncoder().encode(text);
  return { name, size: bytes.byteLength, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
};

const readV7Fixture = name => readFileSync(new URL(`../contracts/manuscript-v7/${name}`, import.meta.url), 'utf8');
const readV6Fixture = name => readFileSync(new URL(`../contracts/manuscript-v6/${name}`, import.meta.url), 'utf8');
const readV2Fixture = name => readFileSync(new URL(`../contracts/manuscript-v2/${name}`, import.meta.url), 'utf8');

function saveViewOf(ctrl) {
  const s = ctrl.getSnapshot();
  const canonical = canonicalOf(s.draft, s.choices, s.reports, s.semantic, s.basis, {
    formatEnvelope: s.formatEnvelope,
    paragraphProtection: s.paragraphProtection,
    entityProfiles: s.entityProfiles,
  });
  const holdsWork = workPresent(s.draft, s.choices, s.reports, s.semantic, s.paragraphProtection, s.formatEnvelope, s.entityProfiles);
  return manuscriptSaveView({
    holdsWork,
    canonical,
    importedCanonical: s.importedCanonical,
    downloadedCanonical: s.downloadedCanonical,
  });
}

test('v7 round-trip preserves CSV skeleton, paragraph protection, semantic state, and entity profiles with lossless export', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  const csv = 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n';
  assert.equal((await doc.importFile(fileOf('table.csv', csv))).status, 'imported');
  doc.editText('target', 'Jinhsi the Magistrate\n\nEcho the construct');
  assert.equal(doc.recordConfirmedTargetProtection(0, '今汐'), true);
  assert.equal(
    doc.upsertEntityProfile({ name: ' \u0085今汐 ', rendering: ' Jinhsi\u001c', pronoun: 'she', address: ' 令尹 ' }).ok,
    true,
  );
  assert.equal(
    doc.upsertEntityProfile({ name: '漂泊者', rendering: 'Rover', pronoun: 'they', address: '' }).ok,
    true,
  );

  // Also inject a valid semantic decision + history from the v2 fixture into a v7 save to prove semantic state survives v7 import.
  const saved = doc.save();
  assert.ok(saved);
  const v7 = JSON.parse(saved.content);
  assert.equal(v7.format, WORKFILE_FORMAT_V7);
  assert.equal(Object.keys(v7).length, 17);
  assert.deepEqual(v7.entity_profiles, [
    { name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '令尹' },
    { name: '漂泊者', rendering: 'Rover', pronoun: 'they', address: '' },
  ]);
  assert.equal(v7.format_envelope.kind, 'csv');
  assert.equal(v7.paragraph_protection.length, 2);

  const exportedCsv = await doc.exportStructured();
  assert.ok(exportedCsv);
  assert.equal(exportedCsv.content.includes('entity_profiles'), false);
  assert.equal(exportedCsv.content.includes('令尹'), false);

  const reopened = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await reopened.importFile(fileOf('wuwaterm-manuscript.json', saved.content))).status, 'imported');
  const snap = reopened.getSnapshot();
  assert.deepEqual(snap.entityProfiles, v7.entity_profiles);
  assert.deepEqual(snap.formatEnvelope, v7.format_envelope);
  assert.deepEqual(snap.paragraphProtection, v7.paragraph_protection);
  assert.equal(snap.structuredFormat?.kind, 'csv');
  assert.equal(saveViewOf(reopened), 'matches-import');
  assert.equal(reopened.replacementNeedsConfirm(), false);
  assert.equal(reopened.save().content, saved.content, 'unchanged reopen + save produces exact bytes');
  assert.equal((await reopened.exportStructured()).content, exportedCsv.content, 'CSV export stays lossless');
  assert.equal(reopened.exportTxt().content.includes('令尹'), false);
  assert.equal(reopened.exportProseTxt().content.includes('令尹'), false);

  // Verify semantic decisions and history also survive v7 import (withSemantic covers WORKFILE_FORMAT_V7).
  const v2 = JSON.parse(readV2Fixture('valid-all-parts.json'));
  const v7WithSemantic = JSON.stringify({
    ...parseWorkfile(readV7Fixture('valid-v7-one-profile.json')),
    source: v2.source,
    target: v2.target,
    direction: v2.direction,
    alignments: v2.alignments,
    choices: v2.choices,
    history: v2.history,
    semantic_decisions: v2.semantic_decisions,
    semantic_texts: v2.semantic_texts,
    semantic_history: v2.semantic_history,
    segments: [],
    segment_choice_history: [],
    progress: { current: null, completed: [] },
    review_features: [],
  });
  const semCtrl = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await semCtrl.importFile(fileOf('wuwaterm-manuscript.json', v7WithSemantic))).status, 'imported');
  assert.equal(semCtrl.getSnapshot().semantic.decisions.length, v2.semantic_decisions.length);
  assert.equal(semCtrl.getSnapshot().entityProfiles.length, 1);
  assert.equal(saveViewOf(semCtrl), 'matches-import');
  doc.dispose();
  reopened.dispose();
  semCtrl.dispose();
});

test('editing only entityProfiles marks the manuscript dirty, participates in undo/redo and checkpoints, and updates canonical worker', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  const fixture = readV7Fixture('valid-v7-one-profile.json');
  assert.equal((await doc.importFile(fileOf('wuwaterm-manuscript.json', fixture))).status, 'imported');
  assert.equal(saveViewOf(doc), 'matches-import');
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Add a profile -> dirty, undoable, redoable.
  assert.equal(doc.upsertEntityProfile({ name: '长离', rendering: 'Changli', pronoun: 'she', address: '' }).ok, true);
  assert.equal(saveViewOf(doc), 'diverged');
  assert.equal(doc.replacementNeedsConfirm(), true);
  assert.equal(doc.getSnapshot().entityProfiles.length, 2);

  // No-op edit with identical values must not push a redundant undo entry.
  const historyBeforeNoop = doc.getSnapshot().history.length;
  assert.equal(doc.upsertEntityProfile({ name: '长离', rendering: 'Changli', pronoun: 'she', address: '' }, 1).ok, true);
  assert.equal(doc.getSnapshot().history.length, historyBeforeNoop);

  // Edit profile -> undo -> redo.
  assert.equal(doc.upsertEntityProfile({ name: '长离', rendering: 'Changli', pronoun: 'she', address: '师父' }, 1).ok, true);
  assert.equal(doc.getSnapshot().entityProfiles[1].address, '师父');
  doc.undo();
  assert.equal(doc.getSnapshot().entityProfiles[1].address, '');
  doc.undo();
  assert.equal(doc.getSnapshot().entityProfiles.length, 1);
  assert.equal(saveViewOf(doc), 'matches-import');
  assert.equal(doc.replacementNeedsConfirm(), false);

  assert.equal(doc.redo(), true);
  assert.equal(doc.getSnapshot().entityProfiles.length, 2);
  assert.equal(saveViewOf(doc), 'diverged');

  // Remove and clear profiles are undoable too.
  assert.equal(doc.removeEntityProfile(1), true);
  assert.equal(doc.getSnapshot().entityProfiles.length, 1);
  doc.undo();
  assert.equal(doc.getSnapshot().entityProfiles.length, 2);
  doc.clearEntityProfiles();
  assert.deepEqual(doc.getSnapshot().entityProfiles, []);
  doc.undo();
  assert.equal(doc.getSnapshot().entityProfiles.length, 2);

  // Canonical computer synchronous fallback path (`disableWorker: true`) includes entityProfiles in compute() and computeSync().
  const computer = createCanonicalComputer({ disableWorker: true });
  const snap = doc.getSnapshot();
  const input = {
    draft: snap.draft,
    choices: snap.choices,
    reports: snap.reports,
    semantic: snap.semantic,
    basis: snap.basis,
    formatEnvelope: snap.formatEnvelope,
    paragraphProtection: snap.paragraphProtection,
    entityProfiles: snap.entityProfiles,
  };
  const fallbackCanonical = await computer.compute(input);
  assert.equal(fallbackCanonical, computer.computeSync(input));
  assert.equal(JSON.parse(fallbackCanonical).format, WORKFILE_FORMAT_V7);
  assert.equal(JSON.parse(fallbackCanonical).entity_profiles.length, 2);
  computer.dispose();

  // Canonical computer Worker offload path forwards entityProfiles in the postMessage payload.
  const postedToWorker = [];
  const offloadComputer = createCanonicalComputer({
    offloadCharThreshold: 0,
    workerFactory: () => {
      const listeners = new Map();
      return {
        addEventListener(type, fn) { listeners.set(type, fn); },
        postMessage(payload) {
          postedToWorker.push(payload);
          const canonical = canonicalOf(payload.draft, payload.choices, payload.reports, payload.semantic, payload.basis, {
            formatEnvelope: payload.formatEnvelope,
            paragraphProtection: payload.paragraphProtection,
            entityProfiles: payload.entityProfiles,
          });
          listeners.get('message')?.({ data: { id: payload.id, canonical } });
        },
        terminate() {},
      };
    },
  });
  const workerCanonical = await offloadComputer.compute(input);
  assert.equal(postedToWorker.length, 1);
  assert.deepEqual(postedToWorker[0].entityProfiles, snap.entityProfiles);
  assert.equal(workerCanonical, fallbackCanonical);
  offloadComputer.dispose();

  // A blank document with ONLY entityProfiles still counts as workPresent and supports clear + checkpoint restore.
  const profileOnly = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal(profileOnly.replacementNeedsConfirm(), false);
  assert.equal(profileOnly.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }).ok, true);
  assert.equal(saveViewOf(profileOnly), 'page-only');
  assert.equal(profileOnly.replacementNeedsConfirm(), true);
  assert.equal(profileOnly.clearDraft(), true);
  assert.deepEqual(profileOnly.getSnapshot().entityProfiles, []);
  assert.equal(saveViewOf(profileOnly), 'empty');
  assert.equal(profileOnly.replacementNeedsConfirm(), false);
  assert.equal(profileOnly.restoreDocumentCheckpoint(), true);
  assert.deepEqual(profileOnly.getSnapshot().entityProfiles, [
    { name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' },
  ]);

  doc.dispose();
  profileOnly.dispose();
});

test('entity profile edit target relocates by identity across undo/redo and refuses stale overwrite when card disappears or mutates', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal(doc.upsertEntityProfile({ name: 'Alice', rendering: 'A', pronoun: 'she', address: '' }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: 'Bob', rendering: 'B', pronoun: 'he', address: '' }).ok, true);

  // Repro: [Alice, Bob] -> delete Alice -> start editing Bob (index 0) -> undo delete ([Alice, Bob]) -> relocate to index 1.
  assert.equal(doc.removeEntityProfile(0), true);
  const bAtStart = doc.getSnapshot().entityProfiles[0];
  assert.equal(bAtStart.name, 'Bob');
  const editTarget = { nameKey: entityProfileNameKey(bAtStart.name), snapshot: { ...bAtStart } };

  doc.undo();
  const afterUndo = doc.getSnapshot().entityProfiles;
  assert.deepEqual(afterUndo.map(p => p.name), ['Alice', 'Bob']);
  const relocatedIndex = resolveEntityProfileEditIndex(afterUndo, editTarget);
  assert.equal(relocatedIndex, 1, 'relocates Bob from stale index 0 to live index 1');
  assert.equal(doc.upsertEntityProfile({ name: 'Bob2', rendering: 'B2', pronoun: 'he', address: '' }, relocatedIndex).ok, true);
  assert.deepEqual(
    doc.getSnapshot().entityProfiles.map(p => p.name),
    ['Alice', 'Bob2'],
    'Alice at index 0 is preserved intact',
  );

  // When the edited card is removed underneath the open form (e.g. undo add), relocation fails closed with null.
  assert.equal(doc.upsertEntityProfile({ name: 'Carol', rendering: 'C', pronoun: 'she', address: '' }).ok, true);
  const cCard = doc.getSnapshot().entityProfiles[2];
  const cTarget = { nameKey: entityProfileNameKey(cCard.name), snapshot: { ...cCard } };
  doc.undo();
  assert.equal(resolveEntityProfileEditIndex(doc.getSnapshot().entityProfiles, cTarget), null);

  // When the edited card itself was modified underneath the form, snapshot mismatch fails closed with null.
  const aCard = doc.getSnapshot().entityProfiles[0];
  const aTarget = { nameKey: entityProfileNameKey(aCard.name), snapshot: { ...aCard } };
  assert.equal(doc.upsertEntityProfile({ name: 'Alice', rendering: 'A-updated', pronoun: 'she', address: '' }, 0).ok, true);
  assert.equal(resolveEntityProfileEditIndex(doc.getSnapshot().entityProfiles, aTarget), null);

  // Defensive: duplicate matching name keys never pick an arbitrary index.
  assert.equal(resolveEntityProfileEditIndex([aCard, aCard], aTarget), null);
  doc.dispose();
});

test('undoing and redoing entity profile edits preserves sourceDirtyForTranslation when source is unchanged', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.replaceWithText('今汐出发。');
  doc.editText('target', 'Jinhsi departs.');
  assert.equal(doc.getSnapshot().sourceDirtyForTranslation, false);

  // Editing source while target is non-empty sets sourceDirtyForTranslation = true.
  doc.editText('source', '今汐立即出发。');
  assert.equal(doc.getSnapshot().sourceDirtyForTranslation, true);

  // Add/edit/remove profile + undo/redo must keep sourceDirtyForTranslation = true while source stays modified.
  assert.equal(doc.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }).ok, true);
  assert.equal(doc.getSnapshot().sourceDirtyForTranslation, true);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().entityProfiles, []);
  assert.equal(doc.getSnapshot().sourceDirtyForTranslation, true, 'undoing profile add must not clear sourceDirtyForTranslation');
  assert.equal(doc.redo(), true);
  assert.equal(doc.getSnapshot().entityProfiles.length, 1);
  assert.equal(doc.getSnapshot().sourceDirtyForTranslation, true, 'redoing profile add must not clear sourceDirtyForTranslation');

  // Undoing back past the source edit restores sourceDirtyForTranslation = false.
  doc.undo();
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '今汐出发。');
  assert.equal(doc.getSnapshot().sourceDirtyForTranslation, false);
  doc.dispose();
});

test('clearing the last profile on an imported or saved profile-only v7 manuscript still triggers dirty confirmation while a brand-new blank page stays empty', async () => {
  // Brand-new blank workbench: empty, no guard.
  const blank = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal(saveViewOf(blank), 'empty');
  assert.equal(leaveGuardActive({ view: saveViewOf(blank) }), false);
  assert.equal(blank.replacementNeedsConfirm(), false);

  // Build a valid profile-only v7 manuscript (empty source and target, one entity profile).
  const maker = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal(maker.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }).ok, true);
  const savedProfileOnly = maker.save();
  assert.ok(savedProfileOnly);
  assert.equal(JSON.parse(savedProfileOnly.content).format, WORKFILE_FORMAT_V7);

  // Saving then clearing the last profile diverges from downloadedCanonical and stays guarded.
  maker.clearEntityProfiles();
  assert.equal(saveViewOf(maker), 'diverged');
  assert.equal(leaveGuardActive({ view: saveViewOf(maker) }), true);
  assert.equal(maker.replacementNeedsConfirm(), true);

  // Importing the profile-only v7 file starts clean, then removing/clearing the last profile diverges and triggers confirmation.
  const opened = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await opened.importFile(fileOf('profiles-only.json', savedProfileOnly.content))).status, 'imported');
  assert.equal(saveViewOf(opened), 'matches-import');
  assert.equal(opened.replacementNeedsConfirm(), false);

  assert.equal(opened.removeEntityProfile(0), true);
  assert.deepEqual(opened.getSnapshot().entityProfiles, []);
  assert.equal(saveViewOf(opened), 'diverged');
  assert.equal(leaveGuardActive({ view: saveViewOf(opened) }), true);
  assert.equal(opened.replacementNeedsConfirm(), true);

  // Undo restores the imported profile -> back to clean matches-import.
  opened.undo();
  assert.equal(saveViewOf(opened), 'matches-import');
  assert.equal(opened.replacementNeedsConfirm(), false);

  // Path 1: undo import -> redo import preserves importedCanonical so deleting the last profile still diverges.
  opened.undo();
  assert.equal(saveViewOf(opened), 'empty');
  assert.equal(opened.replacementNeedsConfirm(), false);
  assert.equal(opened.redo(), true);
  assert.equal(saveViewOf(opened), 'matches-import');
  assert.equal(opened.removeEntityProfile(0), true);
  assert.equal(saveViewOf(opened), 'diverged');
  assert.equal(opened.replacementNeedsConfirm(), true);
  opened.undo();
  assert.equal(saveViewOf(opened), 'matches-import');

  // Path 2: explicit clearDraft -> undo clear restores importedCanonical so deleting the last profile still diverges.
  assert.equal(opened.clearDraft(), true);
  assert.equal(saveViewOf(opened), 'empty');
  assert.equal(opened.replacementNeedsConfirm(), false);
  opened.undo();
  assert.equal(saveViewOf(opened), 'matches-import');
  assert.equal(opened.removeEntityProfile(0), true);
  assert.equal(saveViewOf(opened), 'diverged');
  assert.equal(opened.replacementNeedsConfirm(), true);
  opened.undo();
  assert.equal(saveViewOf(opened), 'matches-import');

  // Path 3: explicit clearDraft -> restoreDocumentCheckpoint restores importedCanonical so deleting the last profile still diverges.
  assert.equal(opened.clearDraft(), true);
  assert.equal(saveViewOf(opened), 'empty');
  assert.equal(opened.replacementNeedsConfirm(), false);
  assert.equal(opened.restoreDocumentCheckpoint(), true);
  assert.equal(saveViewOf(opened), 'matches-import');
  assert.equal(opened.removeEntityProfile(0), true);
  assert.equal(saveViewOf(opened), 'diverged');
  assert.equal(opened.replacementNeedsConfirm(), true);

  blank.dispose();
  maker.dispose();
  opened.dispose();
});

test('clearing entityProfiles downgrades saved format to v6 or lower, and switching/clearing/opening v1-v6 resets profiles', async () => {
  // v7 with CSV skeleton + protection -> clear profiles -> saves as v6.
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  await doc.importFile(fileOf('table.csv', 'id,zh,en\n1,今汐,Jinhsi\n'));
  doc.editText('target', 'Jinhsi edited');
  doc.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
  assert.equal(JSON.parse(doc.save().content).format, WORKFILE_FORMAT_V7);
  doc.clearEntityProfiles();
  const downgradedV6 = JSON.parse(doc.save().content);
  assert.equal(downgradedV6.format, WORKFILE_FORMAT_V6);
  assert.equal(Object.hasOwn(downgradedV6, 'entity_profiles'), false);
  assert.equal(downgradedV6.format_envelope.kind, 'csv');
  assert.equal(downgradedV6.paragraph_protection.length, 1);

  // Plain manuscript with profiles -> clear profiles -> saves as v1 (lowest expressible format).
  const plain = createWorkbenchController({ initialMode: 'manuscript' });
  plain.replaceWithText('今汐出发。');
  plain.editText('target', 'Jinhsi departs.');
  plain.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
  assert.equal(JSON.parse(plain.save().content).format, WORKFILE_FORMAT_V7);
  plain.clearEntityProfiles();
  const downgradedV1 = JSON.parse(plain.save().content);
  assert.equal(downgradedV1.format, 'wuwaterm-manuscript-v1');
  assert.equal(Object.hasOwn(downgradedV1, 'entity_profiles'), false);

  // Opening a v6 workfile resets entityProfiles to [], and undoing restores them.
  plain.upsertEntityProfile({ name: '长离', rendering: 'Changli', pronoun: 'she', address: '' });
  const outcome = await plain.importFile(fileOf('v6.json', readV6Fixture('valid-v6-protected.json')));
  assert.equal(outcome.status, 'needs_confirm_workfile');
  plain.replaceWithWorkfile(outcome.pendingWorkfile);
  assert.deepEqual(plain.getSnapshot().entityProfiles, []);
  plain.undo();
  assert.deepEqual(plain.getSnapshot().entityProfiles, [
    { name: '长离', rendering: 'Changli', pronoun: 'she', address: '' },
  ]);

  // replaceWithText and clearDraft reset entityProfiles to [].
  plain.replaceWithText('换一篇新稿');
  assert.deepEqual(plain.getSnapshot().entityProfiles, []);
  plain.upsertEntityProfile({ name: '忌炎', rendering: 'Jiyan', pronoun: 'he', address: '' });
  assert.equal(plain.clearDraft(), true);
  assert.deepEqual(plain.getSnapshot().entityProfiles, []);

  doc.dispose();
  plain.dispose();
});

test('importing a corrupt/invalid v7 file leaves the open manuscript untouched, and over-44-MiB save fails closed', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  await doc.importFile(fileOf('table.csv', 'id,zh,en\n1,今汐,Jinhsi\n2,声骸,Echo\n'));
  doc.editText('target', 'Jinhsi edited\n\nEcho edited');
  doc.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
  const before = doc.getSnapshot();
  const beforeSave = doc.save().content;

  for (const [fixture, expectedCode] of [
    ['invalid-v7-seven-profiles.json', 'workfile_too_many_entries'],
    ['invalid-v7-duplicate-name.json', 'workfile_invalid_content'],
    ['invalid-v7-untrimmed-name.json', 'workfile_invalid_content'],
    ['invalid-v7-budget-181.json', 'workfile_invalid_content'],
    ['invalid-v7-unknown-top-level.json', 'workfile_unsupported_format'],
  ]) {
    const outcome = await doc.importFile(fileOf('bad-v7.json', readV7Fixture(fixture)));
    assert.equal(outcome.status, 'error', fixture);
    const after = doc.getSnapshot();
    assert.equal(after.error?.code, expectedCode, fixture);
    for (const key of ['draft', 'choices', 'reports', 'semantic', 'formatEnvelope', 'paragraphProtection', 'entityProfiles']) {
      assert.deepEqual(after[key], before[key], `${fixture}:${key}`);
    }
    assert.equal(doc.save().content, beforeSave, `${fixture}: saved bytes unchanged`);
  }

  // Over 44 MiB save fails closed without dropping entityProfiles, formatEnvelope, or paragraphProtection.
  const huge = createWorkbenchController({ initialMode: 'manuscript' });
  huge.replaceWithWorkfile({
    draft: { source: 'a'.repeat(MAX_V7_WORKFILE_BYTES), target: 'b', direction: 'en', alignments: null },
    choices: [],
    reports: [],
    semantic: huge.getSnapshot().semantic,
    importedBody: null,
    structuredFormat: null,
    formatEnvelope: before.formatEnvelope,
    paragraphProtection: before.paragraphProtection,
    entityProfiles: [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }],
    notice: null,
  });
  const savedHuge = huge.save();
  assert.equal(savedHuge, null);
  const afterHuge = huge.getSnapshot();
  assert.equal(afterHuge.error?.code, 'workfile_too_large');
  assert.equal(afterHuge.downloadedCanonical, null);
  assert.equal(afterHuge.entityProfiles.length, 1);
  assert.equal(afterHuge.formatEnvelope?.kind, 'csv');
  assert.equal(afterHuge.paragraphProtection.length, 2);

  doc.dispose();
  huge.dispose();
});

test('v7->v6 compatible copy keeps skeleton and protection while stripping entity_profiles without dirtying save state', async () => {
  const maker = createWorkbenchController({ initialMode: 'manuscript' });
  await maker.importFile(fileOf('table.csv', 'id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n'));
  maker.editText('target', 'Jinhsi edited\n\nEcho edited');
  maker.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '令尹' });
  const savedV7 = maker.save().content;

  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await doc.importFile(fileOf('wuwaterm-manuscript.json', savedV7))).status, 'imported');
  assert.equal(saveViewOf(doc), 'matches-import');
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Export v6 compatible copy: keeps skeleton + protection, removes entity_profiles, keeps live state & saveView untouched.
  const v6Copy = doc.saveCompatibleCopy({ target: 'v6' });
  assert.ok(v6Copy);
  assert.equal(v6Copy.filename, 'wuwaterm-manuscript-v6-compatible.json');
  const parsedV6 = JSON.parse(v6Copy.content);
  assert.equal(parsedV6.format, WORKFILE_FORMAT_V6);
  assert.equal(Object.hasOwn(parsedV6, 'entity_profiles'), false);
  assert.equal(parsedV6.format_envelope.kind, 'csv');
  assert.equal(parsedV6.paragraph_protection.length, 2);
  assert.equal(doc.getSnapshot().notice, 'savedCompatibleCopyV6');
  assert.equal(doc.getSnapshot().entityProfiles.length, 1, 'live profiles untouched');
  assert.equal(saveViewOf(doc), 'matches-import');
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Export legacy v5 compatible copy: strips skeleton, protection, and entity_profiles, keeps save state untouched.
  const v5Copy = doc.saveCompatibleCopy();
  assert.ok(v5Copy);
  assert.equal(v5Copy.filename, 'wuwaterm-manuscript-compatible.json');
  const parsedV5 = JSON.parse(v5Copy.content);
  assert.equal(parsedV5.format === WORKFILE_FORMAT_V6 || parsedV5.format === WORKFILE_FORMAT_V7, false);
  assert.equal(Object.hasOwn(parsedV5, 'format_envelope'), false);
  assert.equal(Object.hasOwn(parsedV5, 'paragraph_protection'), false);
  assert.equal(Object.hasOwn(parsedV5, 'entity_profiles'), false);
  assert.equal(doc.getSnapshot().notice, 'savedCompatibleCopy');
  assert.equal(doc.getSnapshot().entityProfiles.length, 1);
  assert.equal(saveViewOf(doc), 'matches-import');
  assert.equal(doc.save().content, savedV7, 'normal save still emits the original v7 bytes');

  maker.dispose();
  doc.dispose();
});

test('conflict-resolution save preserves entityProfiles in the saved v7 workfile', async () => {
  const basis = {
    rule_version: 'review-v2',
    dictionary: { schema_version: '2', source_commit: 'c0ffee', term_count: 5, revision: 'd'.repeat(64) },
    matcher_revision: 'e'.repeat(64),
  };
  const collidingChoice = text => ({
    source: text,
    direction: 'en',
    source_span: { start: 0, end: 2, text: '今汐' },
    scope: 'positional',
    choice: 'not_a_term',
    candidate: null,
    basis,
  });
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.replaceWithWorkfile({
    draft: { source: '今汐出发。', target: 'Jinhsi leaves.', direction: 'en', alignments: null },
    choices: [collidingChoice('今汐出发。'), collidingChoice('今汐出发。\n旧段')],
    reports: [],
    semantic: doc.getSnapshot().semantic,
    importedBody: null,
    structuredFormat: null,
    formatEnvelope: null,
    paragraphProtection: [],
    entityProfiles: [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }],
    notice: null,
  });

  // Normal save fails with workfile_duplicate_choices.
  assert.equal(doc.save(), null);
  assert.equal(doc.getSnapshot().error?.code, 'workfile_duplicate_choices');
  assert.equal(doc.getSnapshot().error?.saveConflict, true);

  // Resolving conflicting choices and saving retains entityProfiles in v7.
  const resolved = doc.resolveConflictingChoicesAndSave();
  assert.ok(resolved);
  const parsed = JSON.parse(resolved.content);
  assert.equal(parsed.format, WORKFILE_FORMAT_V7);
  assert.deepEqual(parsed.entity_profiles, [
    { name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' },
  ]);
  assert.equal(saveViewOf(doc), 'matches-download');
  doc.dispose();
});

test('SPEC name identity validation and projection isolation keep Straße/STRASSE and Σ/σ intact', async () => {
  const posted = [];
  const doc = createWorkbenchController({
    initialCapabilities: [
      CAPABILITY_TRANSLATION_CONTEXT,
      CAPABILITY_USER_MEMORY_CONTEXT,
      CAPABILITY_PROMPT_REFERENCES,
      CAPABILITY_LONG_DOC_LEDGER,
    ],
    initialMode: 'manuscript',
    post: async (_path, body) => {
      posted.push(body);
      return {
        response: new Response(JSON.stringify({ text: 'Translated text.' }), { status: 200, headers: { 'content-type': 'application/json' } }),
        value: { text: 'Translated text.' },
      };
    },
  });

  // Frozen file key: inner blank runs + ASCII A-Z collide, non-ASCII case pairs stay distinct.
  assert.equal(doc.upsertEntityProfile({ name: 'Alice  Smith', rendering: 'Alice', pronoun: 'she', address: '' }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: 'alice\u3000smith', rendering: 'Dup' }).code, 'duplicate_name');
  assert.equal(doc.upsertEntityProfile({ name: 'Straße', rendering: 'Strasse-1', pronoun: '', address: '' }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: 'STRASSE', rendering: 'Strasse-2', pronoun: '', address: '' }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: 'Σ', rendering: 'Sigma-Upper', pronoun: '', address: '' }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: 'σ', rendering: 'Sigma-Lower', pronoun: '', address: '' }).ok, true);

  const expectedProfiles = [
    { name: 'Alice  Smith', rendering: 'Alice', pronoun: 'she', address: '' },
    { name: 'Straße', rendering: 'Strasse-1', pronoun: '', address: '' },
    { name: 'STRASSE', rendering: 'Strasse-2', pronoun: '', address: '' },
    { name: 'Σ', rendering: 'Sigma-Upper', pronoun: '', address: '' },
    { name: 'σ', rendering: 'Sigma-Lower', pronoun: '', address: '' },
  ];
  assert.deepEqual(doc.getSnapshot().entityProfiles, expectedProfiles);

  // Translate: anchor projection uses toLowerCase() (so Σ and σ collide in prompt payload, keeping Σ only),
  // yet the saved profiles in memory and in the v7 file must stay completely untouched.
  doc.editText('source', 'Straße, STRASSE, Σ and σ walk with Alice.');
  await doc.translateInReview();
  assert.equal(posted.length, 1);
  const sentProfiles = posted[0].context?.document_anchor?.entity_profiles ?? [];
  assert.deepEqual(sentProfiles.map(p => p.name), ['Alice  Smith', 'Straße', 'STRASSE', 'Σ']);
  assert.deepEqual(doc.getSnapshot().entityProfiles, expectedProfiles, 'projection never writes back to controller state');

  const saved = doc.save();
  assert.ok(saved);
  assert.deepEqual(JSON.parse(saved.content).entity_profiles, expectedProfiles, 'saved v7 file keeps all original cards verbatim');
  doc.dispose();
});

test('entityProfiles and v6 compatible-copy catalog entries reflect .wuwaterm v7 persistence across both locales', () => {
  for (const lang of ['zh', 'en']) {
    const catalog = msg(lang);
    const ep = catalog.entityProfiles;
    assert.ok(ep.sessionNote.includes('.wuwaterm') && /\bv7\b/iu.test(ep.sessionNote), `${lang}: sessionNote mentions .wuwaterm v7`);
    assert.ok(ep.unsupportedNotice.includes(lang === 'zh' ? '不使用人物档案' : 'does not use character profiles'), `${lang}: unsupportedNotice says translation skips the profiles`);
    assert.ok(catalog.review.saveCompatibleV6.length > 0, `${lang}: saveCompatibleV6 label present`);
    assert.ok(catalog.review.saveCompatibleV6Hint.includes('v6'), `${lang}: saveCompatibleV6Hint names v6`);
    assert.ok(catalog.notices.savedCompatibleCopyV6.includes('v6'), `${lang}: savedCompatibleCopyV6 notice names v6`);
  }
});
