import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { createCanonicalComputer, shouldGuard } from '../lib/canonical-worker-client.ts';
import { resolveEntityProfileEditIndex } from '../lib/entity-profiles.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import {
  MAX_V7_WORKFILE_BYTES,
  WORKFILE_FORMAT_V8,
  canonicalDigest,
  entityProfileNameKey,
  leaveGuardActive,
  manuscriptSaveView,
  parseWorkfile,
} from '../lib/manuscript.js';
import { msg } from '../lib/messages.ts';
import { limitsMsg } from '../app/limits/messages.ts';
import { canonicalOf, createWorkbenchController, workPresent } from '../lib/workbench-controller.ts';
import { buildSegmentStatusRows } from '../lib/workbench-segment-filter.ts';
import { documentRoute } from './helpers/document-fake.mjs';

const fileOf = (name, text) => new File([text], name);
const readFixture = (v, name) => readFileSync(new URL(`../contracts/manuscript-v${v}/${name}`, import.meta.url), 'utf8');
const jinhsi = Object.freeze({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
const changli = Object.freeze({ name: '长离', rendering: 'Changli', pronoun: 'she', address: '' });
const manuscript = () => createWorkbenchController({ initialMode: 'manuscript' });

async function open(text, name = 'wuwaterm-manuscript.json') {
  const doc = manuscript();
  assert.equal((await doc.importFile(fileOf(name, text))).status, 'imported', name);
  return doc;
}

function saveViewOf(ctrl) {
  const s = ctrl.getSnapshot();
  const canonical = canonicalOf(s.draft, s.choices, s.reports, s.semantic, s.basis, s);
  const holdsWork = workPresent(s.draft, s.choices, s.reports, s.semantic, s.formatEnvelope, s.entityProfiles);
  return manuscriptSaveView({
    holdsWork,
    canonical: canonicalDigest(canonical),
    importedCanonical: s.importedCanonical,
    downloadedCanonical: s.downloadedCanonical,
  });
}

test('v8 round-trip keeps a cleared CSV translation empty on export', async () => {
  const doc = await open('id,zh,en\n1,今汐,Old\n', 'table.csv');
  assert.equal(doc.getSnapshot().draft.target, 'Old');
  doc.editText('target', '');

  const saved = doc.save();
  assert.equal(JSON.parse(saved.content).format, WORKFILE_FORMAT_V8);
  const reopened = await open(saved.content, saved.filename);
  assert.equal((await reopened.exportStructured())?.content, 'id,zh,en\n1,今汐,\n');
  doc.dispose();
  reopened.dispose();
});

test('only a verified CSV or TSV slot claims a typed prefix after reimport and v8 reopen', async () => {
  function typePrefix(doc) {
    assert.equal(doc.getSnapshot().draft.target, 'OldTwo');
    let from = 0;
    for (const insert of 'NewOne\n\n') {
      const base = doc.getSnapshot().draft.target;
      doc.editText('target', base.slice(0, from) + insert + base.slice(from), {
        typed: { base, ranges: [{ from, to: from, insert }], hand: true },
      });
      from++;
    }
    assert.equal(doc.getSnapshot().draft.target, 'NewOne\n\nOldTwo');
    return buildSegmentStatusRows({ draft: doc.getSnapshot().draft });
  }

  for (const [kind, delimiter] of [['csv', ','], ['tsv', '\t']]) {
    const raw = 'source,target\r\n甲一,OldOne\r\n乙二,OldTwo\r\n'.replaceAll(',', delimiter);
    const name = 'table.' + kind;
    const original = await open(raw, name);
    original.editText('target', '\n\nOldTwo');
    const cleared = await original.exportStructured();
    assert.equal(cleared.content, raw.replace('OldOne', ''));
    original.dispose();

    const imported = await open(cleared.content, name);
    const saved = imported.save().content;
    const file = JSON.parse(saved);
    assert.equal(file.format, WORKFILE_FORMAT_V8);
    assert.equal(file.translation_state.units[0].t, null);
    const reopened = await open(saved);
    for (const doc of [imported, reopened]) {
      const rows = typePrefix(doc);
      assert.deepEqual(rows.map(row => row.targetText), ['NewOne', 'OldTwo']);
      assert.equal(rows[0].confirmable, true);
      assert.equal((await doc.exportStructured()).content, raw.replace('OldOne', 'NewOne'));
      doc.dispose();
    }

    // Keep the exact same texts, links and unit identities, dropping only the file skeleton.
    const plain = await open(JSON.stringify({ ...file, format_envelope: null }));
    const [first, second] = typePrefix(plain);
    assert.equal(second.targetText, 'OldTwo');
    assert.equal(first.aligned, false);
    assert.equal(first.confirmable, false);
    assert.equal(first.eligibleForBatchConfirm, false);
    assert.deepEqual(plain.session.plan().unresolved, [[0, 2]]);
    assert.equal(plain.applyMemorySuggestion(0, 'Replacement'), false);
    assert.equal(plain.getSnapshot().draft.target, 'NewOne\n\nOldTwo');
    plain.dispose();
  }
});

test('v8 round-trip preserves CSV skeleton, paragraph protection, semantic state, and entity profiles with lossless export', async () => {
  const doc = await open('id,zh,en\r\n1,今汐,Jinhsi\r\n2,声骸,Echo\r\n', 'table.csv');
  // Edit each known CSV cell. A whole-side paste would discard the file's mapping.
  doc.editText('target', 'Jinhsi the Magistrate\n\nEcho');
  doc.editText('target', 'Jinhsi the Magistrate\n\nEcho the construct');
  doc.recordConfirmedTargetProtection([{ index: 0, sourceText: '今汐', targetText: 'Jinhsi the Magistrate' }]);
  assert.equal(doc.upsertEntityProfile({ name: ' \u0085今汐 ', rendering: ' Jinhsi\u001c', pronoun: 'she', address: ' 令尹 ' }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: '漂泊者', rendering: 'Rover', pronoun: 'they', address: '' }).ok, true);

  const saved = doc.save();
  assert.ok(saved);
  const file = JSON.parse(saved.content);
  assert.equal(file.format, WORKFILE_FORMAT_V8);
  assert.equal(Object.keys(file).length, 18);
  assert.deepEqual(file.entity_profiles, [
    { name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '令尹' },
    { name: '漂泊者', rendering: 'Rover', pronoun: 'they', address: '' },
  ]);
  assert.equal(file.format_envelope.kind, 'csv');
  assert.deepEqual(file.paragraph_protection, []);
  assert.equal(file.translation_state.units[0].record.confirmed, 'zh-en');

  const exportedCsv = await doc.exportStructured();
  assert.ok(exportedCsv);
  assert.equal(exportedCsv.content.includes('entity_profiles'), false);
  assert.equal(exportedCsv.content.includes('令尹'), false);

  const reopened = await open(saved.content);
  const snap = reopened.getSnapshot();
  assert.deepEqual(snap.entityProfiles, file.entity_profiles);
  assert.deepEqual(snap.formatEnvelope, file.format_envelope);
  assert.equal(snap.structuredFormat?.kind, 'csv');
  assert.equal(saveViewOf(reopened), 'matches-import');
  assert.equal(reopened.replacementNeedsConfirm(), false);
  assert.equal(reopened.save().content, saved.content, 'unchanged reopen + save produces exact bytes');
  assert.equal((await reopened.exportStructured()).content, exportedCsv.content, 'CSV export stays lossless');
  assert.equal(reopened.exportTxt().content.includes('令尹'), false);
  assert.equal(reopened.exportProseTxt().content.includes('令尹'), false);

  // Verify semantic decisions and history also survive v7 import (withSemantic covers WORKFILE_FORMAT_V7).
  const v2 = JSON.parse(readFixture(2, 'valid-all-parts.json'));
  const v7WithSemantic = JSON.stringify({
    ...parseWorkfile(readFixture(7, 'valid-v7-one-profile.json')),
    ...v2,
    format: 'wuwaterm-manuscript-v7',
    segments: [],
    segment_choice_history: [],
    progress: { current: null, completed: [] },
    review_features: [],
  });
  const semCtrl = await open(v7WithSemantic);
  assert.equal(semCtrl.getSnapshot().semantic.decisions.length, v2.semantic_decisions.length);
  assert.equal(semCtrl.getSnapshot().entityProfiles.length, 1);
  assert.equal(saveViewOf(semCtrl), 'matches-import');
  doc.dispose();
  reopened.dispose();
  semCtrl.dispose();
});

test('editing only entityProfiles marks the manuscript dirty, participates in undo/redo and checkpoints, and updates canonical worker', async () => {
  const doc = await open(readFixture(7, 'valid-v7-one-profile.json'));
  assert.equal(saveViewOf(doc), 'matches-import');
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Add a profile -> dirty, undoable, redoable.
  assert.equal(doc.upsertEntityProfile(changli).ok, true);
  assert.equal(saveViewOf(doc), 'diverged');
  assert.equal(doc.replacementNeedsConfirm(), true);
  assert.equal(doc.getSnapshot().entityProfiles.length, 2);

  // No-op edit with identical values must not push a redundant undo entry.
  const historyBeforeNoop = doc.getSnapshot().history.length;
  assert.equal(doc.upsertEntityProfile(changli, 1).ok, true);
  assert.equal(doc.getSnapshot().history.length, historyBeforeNoop);

  // Edit profile -> undo -> redo.
  assert.equal(doc.upsertEntityProfile({ ...changli, address: '师父' }, 1).ok, true);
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
  const { draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles } = doc.getSnapshot();
  const input = { draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles };
  const fallbackCanonical = (await computer.computeResult(input)).canonical;
  assert.equal(fallbackCanonical, computer.computeSync(input).canonical);
  assert.equal(JSON.parse(fallbackCanonical).format, WORKFILE_FORMAT_V8);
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
          if (payload instanceof WebAssembly.Module) return;
          postedToWorker.push(payload);
          const { draft, choices, reports, semantic, basis } = payload;
          const canonical = canonicalOf(draft, choices, reports, semantic, basis, payload);
          listeners.get('message')?.({ data: { id: payload.id, canonical } });
        },
        terminate() {},
      };
    },
  });
  const workerCanonical = (await offloadComputer.computeResult(input)).canonical;
  assert.equal(postedToWorker.length, 1);
  assert.deepEqual(postedToWorker[0].entityProfiles, input.entityProfiles);
  assert.equal(workerCanonical, fallbackCanonical);
  offloadComputer.dispose();

  // A blank document with ONLY entityProfiles still counts as workPresent and supports clear + checkpoint restore.
  const profileOnly = manuscript();
  assert.equal(profileOnly.replacementNeedsConfirm(), false);
  assert.equal(profileOnly.upsertEntityProfile(jinhsi).ok, true);
  assert.equal(saveViewOf(profileOnly), 'page-only');
  assert.equal(profileOnly.replacementNeedsConfirm(), true);
  assert.equal(profileOnly.clearDraft(), true);
  assert.deepEqual(profileOnly.getSnapshot().entityProfiles, []);
  assert.equal(saveViewOf(profileOnly), 'empty');
  assert.equal(profileOnly.replacementNeedsConfirm(), false);
  assert.equal(profileOnly.restoreDocumentCheckpoint(), true);
  assert.deepEqual(profileOnly.getSnapshot().entityProfiles, [jinhsi]);

  doc.dispose();
  profileOnly.dispose();
});

test('entity profile edit target relocates by identity across undo/redo and refuses stale overwrite when card disappears or mutates', () => {
  const doc = manuscript();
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

test('profile edits and history preserve the changed unit without relinking it by position', () => {
  const doc = manuscript();
  doc.replaceWithText('今汐出发。');
  doc.editText('target', 'Jinhsi departs.');
  assert.equal(doc.confirmOrder(doc.getSnapshot().draft), true);
  const cell = () => doc.session.request({ op: 'layout' })[0][0].kind;
  assert.equal(cell(), 'linked');
  doc.editText('source', '今汐立即出发。');
  assert.equal(cell(), 'changed');
  assert.equal(doc.upsertEntityProfile(jinhsi).ok, true);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().entityProfiles, []);
  assert.equal(cell(), 'changed');
  assert.equal(doc.redo(), true);
  assert.equal(cell(), 'changed');
  doc.undo();
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '今汐出发。');
  assert.equal(cell(), 'linked');
  doc.dispose();
});

test('clearing the last profile on an imported or saved profile-only v8 manuscript still triggers dirty confirmation while a brand-new blank page stays empty', async () => {
  function checkGuard(doc, view, guarded) {
    const actual = saveViewOf(doc);
    assert.equal(actual, view);
    assert.equal(leaveGuardActive({ view: actual }), guarded);
    assert.equal(doc.replacementNeedsConfirm(), guarded);
  }

  const maker = manuscript();
  checkGuard(maker, 'empty', false);
  assert.equal(maker.upsertEntityProfile(jinhsi).ok, true);
  const saved = maker.save();
  assert.ok(saved);
  assert.equal(JSON.parse(saved.content).format, WORKFILE_FORMAT_V8);
  maker.clearEntityProfiles();
  checkGuard(maker, 'diverged', true);

  const opened = await open(saved.content, 'profiles-only.json');
  checkGuard(opened, 'matches-import', false);
  assert.equal(opened.removeEntityProfile(0), true);
  assert.deepEqual(opened.getSnapshot().entityProfiles, []);
  checkGuard(opened, 'diverged', true);
  // Each route must restore the import baseline, even after the last card is deleted again.
  const clear = () => assert.equal(opened.clearDraft(), true);
  const undo = () => opened.undo();
  for (const [leave, restore] of [
    [undo, () => assert.equal(opened.redo(), true)],
    [clear, undo],
    [clear, () => assert.equal(opened.restoreDocumentCheckpoint(), true)],
  ]) {
    opened.undo();
    checkGuard(opened, 'matches-import', false);
    leave();
    checkGuard(opened, 'empty', false);
    restore();
    checkGuard(opened, 'matches-import', false);
    assert.equal(opened.removeEntityProfile(0), true);
    checkGuard(opened, 'diverged', true);
  }
  maker.dispose();
  opened.dispose();
});

test('cleared entityProfiles leave the saved file, and switching/clearing/opening v1-v6 resets profiles', async () => {
  // CSV skeleton + protection -> clear profiles -> the save has no profiles.
  const doc = await open('id,zh,en\n1,今汐,Jinhsi\n', 'table.csv');
  doc.editText('target', 'Jinhsi edited');
  doc.upsertEntityProfile(jinhsi);
  assert.equal(JSON.parse(doc.save().content).entity_profiles.length, 1);
  doc.clearEntityProfiles();
  const cleared = JSON.parse(doc.save().content);
  assert.equal(cleared.format, WORKFILE_FORMAT_V8);
  assert.deepEqual(cleared.entity_profiles, []);
  assert.equal(cleared.format_envelope.kind, 'csv');
  assert.deepEqual(cleared.paragraph_protection, []);

  // Plain manuscript with profiles -> clear profiles.
  const plain = manuscript();
  plain.replaceWithText('今汐出发。');
  plain.editText('target', 'Jinhsi departs.');
  plain.upsertEntityProfile(jinhsi);
  assert.equal(JSON.parse(plain.save().content).entity_profiles.length, 1);
  plain.clearEntityProfiles();
  assert.deepEqual(JSON.parse(plain.save().content).entity_profiles, []);

  // Opening a v6 workfile resets entityProfiles to [], and undoing restores them.
  plain.upsertEntityProfile(changli);
  const outcome = await plain.importFile(fileOf('v6.json', readFixture(6, 'valid-v6-protected.json')));
  assert.equal(outcome.status, 'needs_confirm_workfile');
  plain.replaceWithWorkfile(outcome.pendingWorkfile);
  assert.deepEqual(plain.getSnapshot().entityProfiles, []);
  plain.undo();
  assert.deepEqual(plain.getSnapshot().entityProfiles, [changli]);

  // replaceWithText and clearDraft reset entityProfiles to [].
  plain.replaceWithText('换一篇新稿');
  assert.deepEqual(plain.getSnapshot().entityProfiles, []);
  plain.upsertEntityProfile({ name: '忌炎', rendering: 'Jiyan', pronoun: 'he', address: '' });
  assert.equal(plain.clearDraft(), true);
  assert.deepEqual(plain.getSnapshot().entityProfiles, []);

  doc.dispose();
  plain.dispose();
});

test('before the Worker replies an over-cap snapshot guards even a matching import', () => {
  const canonical = '{"source":"今汐"}';
  const saved = {
    holdsWork: true, importedCanonical: canonicalDigest(canonical),
    downloadedCanonical: null, localDraftSavedCanonical: null,
  };
  assert.equal(shouldGuard({ canonical, capExceeded: false }, saved), false);
  assert.equal(shouldGuard({ canonical, capExceeded: true }, saved), true);
});

function profileWorkfile(doc, source, target, extra) {
  return {
    draft: { source, target, direction: 'en', alignments: null },
    choices: [], reports: [], semantic: doc.getSnapshot().semantic,
    importedBody: null, structuredFormat: null, formatEnvelope: null, notice: null,
    entityProfiles: [{ ...jinhsi }],
    ...extra,
  };
}

test('importing a corrupt/invalid v7 file leaves the open manuscript untouched, and over-44-MiB save fails closed', async () => {
  const doc = await open('id,zh,en\n1,今汐,Jinhsi\n2,声骸,Echo\n', 'table.csv');
  doc.editText('target', 'Jinhsi edited\n\nEcho edited');
  doc.upsertEntityProfile(jinhsi);
  const before = doc.getSnapshot();
  const beforeSave = doc.save().content;

  for (const [fixture, expectedCode] of [
    ['invalid-v7-seven-profiles.json', 'workfile_too_many_entries'],
    ['invalid-v7-duplicate-name.json', 'workfile_invalid_content'],
    ['invalid-v7-untrimmed-name.json', 'workfile_invalid_content'],
    ['invalid-v7-budget-181.json', 'workfile_invalid_content'],
    ['invalid-v7-unknown-top-level.json', 'workfile_unsupported_format'],
  ]) {
    const outcome = await doc.importFile(fileOf('bad-v7.json', readFixture(7, fixture)));
    assert.equal(outcome.status, 'error', fixture);
    const after = doc.getSnapshot();
    assert.equal(after.error?.code, expectedCode, fixture);
    for (const key of ['draft', 'choices', 'reports', 'semantic', 'formatEnvelope', 'entityProfiles']) {
      assert.deepEqual(after[key], before[key], `${fixture}:${key}`);
    }
    assert.equal(doc.save().content, beforeSave, `${fixture}: saved bytes unchanged`);
  }

  // Over 44 MiB save fails closed without dropping entityProfiles or formatEnvelope.
  const huge = manuscript();
  huge.replaceWithWorkfile(profileWorkfile(huge, 'a'.repeat(MAX_V7_WORKFILE_BYTES), 'b', { formatEnvelope: before.formatEnvelope }));
  const savedHuge = huge.save();
  assert.equal(savedHuge, null);
  const afterHuge = huge.getSnapshot();
  assert.equal(afterHuge.error?.code, 'workfile_too_large');
  assert.equal(afterHuge.downloadedCanonical, null);
  assert.equal(afterHuge.entityProfiles.length, 1);
  assert.equal(afterHuge.formatEnvelope?.kind, 'csv');

  // Navigation before the Worker replies must see the restore limit even
  // when the comparison bytes are valid and match an imported baseline.
  const computer = createCanonicalComputer();
  const sync = computer.computeSync(afterHuge);
  assert.equal(sync.capExceeded, true);
  assert.ok(sync.canonical.length > MAX_V7_WORKFILE_BYTES);
  computer.dispose();

  doc.dispose();
  huge.dispose();
});

test('conflict-resolution save preserves entityProfiles in the saved v8 workfile', async () => {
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
  const doc = manuscript();
  doc.replaceWithWorkfile(profileWorkfile(doc, '今汐出发。', 'Jinhsi leaves.', {
    choices: [collidingChoice('今汐出发。'), collidingChoice('今汐出发。\n旧段')],
  }));

  // Normal save fails with workfile_duplicate_choices.
  assert.equal(doc.save(), null);
  assert.equal(doc.getSnapshot().error?.code, 'workfile_duplicate_choices');
  assert.equal(doc.getSnapshot().error?.saveConflict, true);

  // Resolving conflicting choices and saving retains entityProfiles in v8.
  const resolved = doc.save({ resolveConflicts: true });
  assert.ok(resolved);
  const parsed = JSON.parse(resolved.content);
  assert.equal(parsed.format, WORKFILE_FORMAT_V8);
  assert.deepEqual(parsed.entity_profiles, [jinhsi]);
  assert.equal(saveViewOf(doc), 'matches-download');
  doc.dispose();
});

test('SPEC name identity validation and projection isolation keep Straße/STRASSE and Σ/σ intact', async () => {
  const route = documentRoute();
  const doc = createWorkbenchController({
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    initialMode: 'manuscript',
    streamPost: route.streamPost,
  });

  // Inner blanks and ASCII case fold together. Non-ASCII case pairs stay distinct.
  const expectedProfiles = [
    { name: 'Alice  Smith', rendering: 'Alice', pronoun: 'she', address: '' },
    { name: 'Straße', rendering: 'Strasse-1', pronoun: '', address: '' },
    { name: 'STRASSE', rendering: 'Strasse-2', pronoun: '', address: '' },
    { name: 'Σ', rendering: 'Sigma-Upper', pronoun: '', address: '' },
    { name: 'σ', rendering: 'Sigma-Lower', pronoun: '', address: '' },
  ];
  for (const profile of expectedProfiles) assert.equal(doc.upsertEntityProfile({ ...profile }).ok, true);
  assert.equal(doc.upsertEntityProfile({ name: 'alice\u3000smith', rendering: 'Dup' }).code, 'duplicate_name');
  assert.deepEqual(doc.getSnapshot().entityProfiles, expectedProfiles);

  // Translate: the request drops names that collide under toLowerCase() (Σ and σ, keeping Σ), yet the profiles in
  // memory and in the v8 file stay untouched.
  doc.editText('source', 'Straße, STRASSE, Σ and σ walk with Alice.');
  await doc.translateInReview();
  assert.equal(route.calls.length, 1);
  const sentProfiles = route.calls[0].body.profiles ?? [];
  assert.deepEqual(sentProfiles.map(p => p.name), ['Alice  Smith', 'Straße', 'STRASSE', 'Σ']);
  assert.deepEqual(doc.getSnapshot().entityProfiles, expectedProfiles, 'projection never writes back to controller state');

  const saved = doc.save();
  assert.ok(saved);
  assert.deepEqual(JSON.parse(saved.content).entity_profiles, expectedProfiles, 'saved v8 file keeps all original cards verbatim');
  doc.dispose();
});

test('entityProfiles and resume help describe manuscript persistence across both locales', () => {
  for (const lang of ['zh', 'en']) {
    const catalog = msg(lang);
    const ep = catalog.entityProfiles;
    assert.ok(/\bv7\b/iu.test(ep.sessionNote), `${lang}: sessionNote mentions v7`);
    assert.ok(limitsMsg(lang).s3p1.includes('wuwaterm-manuscript.json'), `${lang}: resume help names the download`);
  }
});
