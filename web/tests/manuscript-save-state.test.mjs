import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { canonicalDigest, canonicalDigestAsync, canonicalManuscript, leaveGuardActive, makeChoice, manuscriptSaveView, parseWorkfile, recoverableWorkPresent, serializeWorkfile } from '../lib/manuscript.js';
import { sha256Hex, sha256HexAsync } from '../lib/review-report.js';
import { canonicalOf, createWorkbenchController } from '../lib/workbench-controller.ts';
import { candidate, fixture, freshApiReport } from './fixtures/manuscript.mjs';

const blank = { source: '', target: '', direction: 'en', alignments: null, choices: [], history: [] };

function fullPayload() {
  const draft = fixture('今汐。', 'Jinhsi.', 'en');
  const choice = makeChoice({ source: draft.source, direction: draft.direction, alignments: null, report: draft.report, finding: draft.report.findings[0], candidate });
  const history = [{ source: draft.source, target: draft.target, direction: draft.direction, alignments: null, report: draft.report, resolutions: [] }];
  return { source: draft.source, target: draft.target, direction: draft.direction, alignments: null, choices: [choice], history };
}

test('blank workbench is empty and does not guard', () => {
  const canonical = canonicalManuscript(blank);
  assert.equal(typeof canonical, 'string');
  assert.equal(recoverableWorkPresent({ ...blank, reports: [] }), false);
  const view = manuscriptSaveView({ holdsWork: false, canonical, importedCanonical: null, downloadedCanonical: null });
  assert.equal(view, 'empty');
  assert.equal(leaveGuardActive({ view }), false);
});

test('work with no reference is page-only and guarded', () => {
  const payload = fullPayload();
  const canonical = canonicalManuscript(payload);
  assert.ok(canonical);
  const view = manuscriptSaveView({ holdsWork: true, canonical });
  assert.equal(view, 'page-only');
  assert.equal(leaveGuardActive({ view }), true);
});

test('import match wins over an identical download and is not guarded until a check is in flight', () => {
  const canonical = canonicalManuscript(fullPayload());
  const view = manuscriptSaveView({ holdsWork: true, canonical, importedCanonical: canonical, downloadedCanonical: canonical });
  assert.equal(view, 'matches-import');
  assert.equal(leaveGuardActive({ view }), false);
  assert.equal(leaveGuardActive({ view, checkInFlight: true }), true);
});

test('download match stays guarded because the write was not observed', () => {
  const canonical = canonicalManuscript(fullPayload());
  const view = manuscriptSaveView({ holdsWork: true, canonical, downloadedCanonical: canonical });
  assert.equal(view, 'matches-download');
  assert.equal(leaveGuardActive({ view }), true);
});

test('full manuscript leaves import match when the choice or the report changes, and returns when restored', () => {
  const payload = parseWorkfile(serializeWorkfile(fullPayload()));
  const imported = canonicalManuscript(payload);
  const matched = () => manuscriptSaveView({ holdsWork: true, canonical: canonicalManuscript(payload), importedCanonical: imported });
  assert.equal(matched(), 'matches-import');

  const originalChoice = payload.choices[0].scope;
  payload.choices[0] = { ...payload.choices[0], scope: originalChoice + '-edited' };
  assert.equal(matched(), 'diverged');
  payload.choices[0] = { ...payload.choices[0], scope: originalChoice };
  assert.equal(matched(), 'matches-import');

  const originalRequest = payload.history[0].report.request_id;
  payload.history[0] = { ...payload.history[0], report: { ...payload.history[0].report, request_id: originalRequest + '-2' } };
  assert.equal(matched(), 'diverged');
  payload.history[0] = { ...payload.history[0], report: { ...payload.history[0].report, request_id: originalRequest } };
  assert.equal(matched(), 'matches-import');
});

test('a reference that no longer matches is diverged', () => {
  const imported = canonicalManuscript(fullPayload());
  const edited = canonicalManuscript({ ...fullPayload(), target: 'Jinhsi!' });
  assert.equal(manuscriptSaveView({ holdsWork: true, canonical: edited, importedCanonical: imported }), 'diverged');
});

test('opening v1–v7 stays clean through the first save and migrates without changing the text', async () => {
  for (const [dir, name] of [
    [3, 'valid-v1'], [2, 'valid-all-parts'], [3, 'valid-v3-explicit-alignments'],
    [4, 'valid-v4-document-dense'], [5, 'valid-v5-segments-ambiguous'],
    [6, 'valid-v6-protected'], [7, 'valid-v7-one-profile'],
  ]) {
    const bytes = readFileSync(new URL(`../contracts/manuscript-v${dir}/${name}.json`, import.meta.url));
    const original = parseWorkfile(bytes.toString());
    const doc = createWorkbenchController({ initialMode: 'manuscript' });
    assert.equal((await doc.importFile(new File([bytes], 'old.json'))).status, 'imported', name);
    const { draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles, importedCanonical } = doc.getSnapshot();
    const canonical = canonicalOf(draft, choices, reports, semantic, basis, { formatEnvelope, entityProfiles });
    const view = manuscriptSaveView({ holdsWork: true, canonical: canonicalDigest(canonical), importedCanonical });
    assert.equal(view, 'matches-import', name);
    assert.equal(leaveGuardActive({ view }), false, name);
    assert.equal(doc.replacementNeedsConfirm(), false, name);
    const { content } = doc.save();
    assert.equal(content, canonical, name);
    const saved = parseWorkfile(content);
    assert.equal(saved.format, 'wuwaterm-manuscript-v8');
    assert.equal(saved.translation_state.version, 3);
    assert.equal(saved.alignments, null);
    assert.deepEqual([saved.source, saved.target], [original.source, original.target], name);
    assert.equal(doc.replacementNeedsConfirm(), false, name);
    doc.dispose();
  }
});

test('unserializable work is guarded and is not described as a download match', () => {
  const view = manuscriptSaveView({ holdsWork: true, canonical: null, downloadedCanonical: 'stale' });
  assert.equal(view, 'not-serializable');
  assert.equal(leaveGuardActive({ view }), true);
  assert.equal(recoverableWorkPresent({ source: '\uD800', target: '', choices: [], alignments: null, reports: [] }), true);
  assert.equal(canonicalManuscript({ ...blank, source: '\uD800' }), null);
});

test('controller stores 64-char SHA-256 digests for imported and downloaded baselines while keeping dirty, undo, and dual-baseline semantics', async () => {
  assert.equal(canonicalDigest(null), null);
  assert.equal(canonicalDigest(undefined), null);
  assert.equal(canonicalDigest(''), '');

  const payload = fullPayload();
  const raw = serializeWorkfile(payload);
  assert.ok(raw.length > 64);
  assert.equal(canonicalDigest(raw), createHash('sha256').update(raw).digest('hex'));

  const fileOf = (name, text) => {
    const bytes = new TextEncoder().encode(text);
    return { name, size: bytes.byteLength, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
  };

  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  const outcome = await doc.importFile(fileOf('baseline.json', raw));
  assert.equal(outcome.status, 'imported');
  const importedSnap = doc.getSnapshot();
  assert.match(importedSnap.importedCanonical, /^[0-9a-f]{64}$/u);
  assert.equal(importedSnap.downloadedCanonical, null);
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Re-saving unchanged matches the canonical imported digest (note: v1 raw imports canonicalize to the current format on save).
  const canonicalSaved = doc.save();
  assert.ok(canonicalSaved);
  const canonicalImportDigest = createHash('sha256').update(canonicalSaved.content).digest('hex');
  assert.equal(importedSnap.importedCanonical, canonicalImportDigest);
  assert.equal(doc.getSnapshot().downloadedCanonical, canonicalImportDigest);
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Editing marks dirty; undoing back to exact imported text returns clean.
  doc.editText('target', 'Jinhsi edited.');
  assert.equal(doc.replacementNeedsConfirm(), true);
  doc.undo();
  assert.equal(doc.replacementNeedsConfirm(), false);

  // Saving after an edit creates a second distinct digest baseline while returning full JSON in artifact content.
  doc.editText('target', 'Jinhsi saved.');
  const saved = doc.save();
  assert.ok(saved);
  assert.ok(saved.content.length > 64);
  const afterSave = doc.getSnapshot();
  const expectedDownloadDigest = createHash('sha256').update(saved.content).digest('hex');
  assert.match(afterSave.downloadedCanonical, /^[0-9a-f]{64}$/u);
  assert.equal(afterSave.downloadedCanonical, expectedDownloadDigest);
  assert.notEqual(afterSave.downloadedCanonical, afterSave.importedCanonical);
  assert.equal(
    manuscriptSaveView({
      holdsWork: true,
      canonical: expectedDownloadDigest,
      importedCanonical: afterSave.importedCanonical,
      downloadedCanonical: afterSave.downloadedCanonical,
    }),
    'matches-download',
  );
  assert.equal(
    manuscriptSaveView({
      holdsWork: true,
      canonical: canonicalImportDigest,
      importedCanonical: afterSave.importedCanonical,
      downloadedCanonical: afterSave.downloadedCanonical,
    }),
    'matches-import',
  );
  assert.equal(
    manuscriptSaveView({
      holdsWork: true,
      canonical: canonicalDigest(saved.content + ' '),
      importedCanonical: afterSave.importedCanonical,
      downloadedCanonical: afterSave.downloadedCanonical,
    }),
    'diverged',
  );
  // A matching download still guards overwrite/leave because write-to-disk is unobserved.
  assert.equal(doc.replacementNeedsConfirm(), true);
  doc.undo();
  assert.equal(doc.replacementNeedsConfirm(), false);

  doc.dispose();
});

test('streaming 64 KiB sha256Hex and native canonicalDigestAsync match node:crypto across chunk, padding, UTF-8, and surrogate boundaries', async t => {
  assert.equal(await canonicalDigestAsync(null), null);
  assert.equal(await canonicalDigestAsync(undefined), null);
  assert.equal(await canonicalDigestAsync(''), '');

  const samples = [
    '',
    'a'.repeat(55),
    'a'.repeat(56),
    'a'.repeat(63),
    'a'.repeat(64),
    'a'.repeat(65),
    // Straddle the 65,536-byte streaming chunk boundary with 2-byte, 3-byte (CJK), and 4-byte (emoji) UTF-8 sequences.
    `${'x'.repeat(65533)}今汐😀${'y'.repeat(100)}`,
    `${'x'.repeat(65534)}😀今汐${'z'.repeat(65535)}é😀`,
    `${'今汐😀'.repeat(12000)}\uD800tail\uDC00`,
  ];
  const encoder = new TextEncoder();
  for (const sample of samples) {
    const expected = createHash('sha256').update(encoder.encode(sample)).digest('hex');
    assert.equal(sha256Hex(sample), expected);
    assert.equal(await sha256HexAsync(sample), expected);
    if (sample !== '') assert.equal(await canonicalDigestAsync(sample), expected);
  }
  const binary = encoder.encode(`${'binary-chunk-'.repeat(6000)}今汐😀`);
  const binaryExpected = createHash('sha256').update(binary).digest('hex');
  assert.equal(sha256Hex(binary), binaryExpected);
  assert.equal(await sha256HexAsync(binary), binaryExpected);

  // save() reuses a supplied cachedCanonicalHash or backfills downloadedCanonical asynchronously when asyncDigest is set.
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.editText('source', '今汐。');
  doc.editText('target', 'Jinhsi.');
  const subtle = globalThis.crypto.subtle;
  const digest = subtle.digest.bind(subtle);
  const pending = [];
  t.mock.method(subtle, 'digest', (...args) => {
    const gate = Promise.withResolvers();
    pending.push(async () => {
      gate.resolve(await digest(...args));
      // Drain the digest and its save continuation before checking the snapshot.
      await new Promise(resolve => setImmediate(resolve));
    });
    return gate.promise;
  });
  const asyncArtifact = doc.save({ asyncDigest: true });
  assert.ok(asyncArtifact);
  const expectedDigest = createHash('sha256').update(asyncArtifact.content).digest('hex');
  assert.equal(doc.getSnapshot().downloadedCanonical, null);
  await pending.shift()();
  assert.equal(doc.getSnapshot().downloadedCanonical, expectedDigest);

  // Passing cachedCanonicalHash sets downloadedCanonical immediately without recomputing.
  doc.editText('target', 'Jinhsi!');
  const cachedProbe = 'f'.repeat(64);
  const reusedArtifact = doc.save({ cachedCanonicalHash: cachedProbe, asyncDigest: true });
  assert.ok(reusedArtifact);
  assert.equal(doc.getSnapshot().downloadedCanonical, cachedProbe);
  assert.equal(pending.length, 0);

  // Clearing the document before an async save digest settles must not leak the old digest onto the new epoch.
  doc.editText('target', 'Jinhsi?');
  assert.ok(doc.save({ asyncDigest: true }));
  assert.equal(pending.length, 1);
  doc.clearDraft();
  await pending.shift()();
  assert.equal(doc.getSnapshot().downloadedCanonical, null);
  doc.dispose();
});

test('importFile aborts instead of overwriting when entityProfiles change during async confirmation digest', async () => {
  const fileOf = (name, text) => {
    const bytes = new TextEncoder().encode(text);
    return { name, size: bytes.byteLength, arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) };
  };

  // Build and import a clean v7+ baseline with 1 entity profile so replacement confirmation has to hash the live state.
  const maker = createWorkbenchController({ initialMode: 'manuscript' });
  maker.editText('source', '今汐。');
  maker.editText('target', 'Jinhsi.');
  assert.equal(maker.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' }).ok, true);
  const savedV7 = maker.save();
  assert.ok(savedV7);
  maker.dispose();

  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await doc.importFile(fileOf('baseline.json', savedV7.content))).status, 'imported');
  assert.equal(doc.getSnapshot().entityProfiles.length, 1);

  const subtle = globalThis.crypto.subtle;
  const origDigest = subtle.digest.bind(subtle);
  let releaseGate;
  let gateEntered;
  const enteredPromise = new Promise(resolve => { gateEntered = resolve; });
  const gatePromise = new Promise(resolve => { releaseGate = resolve; });

  subtle.digest = async (...args) => {
    gateEntered();
    await gatePromise;
    return origDigest(...args);
  };

  try {
    const importPromise = doc.importFile(fileOf('replacement.txt', '全新原文。'));
    await enteredPromise;

    // Mutate entityProfiles while canonicalDigestAsync is in flight (does not bump docGeneration).
    assert.equal(
      doc.upsertEntityProfile({ name: '长离', rendering: 'Changli', pronoun: 'she', address: '' }).ok,
      true,
    );
    assert.equal(doc.getSnapshot().entityProfiles.length, 2);

    releaseGate();
    const outcome = await importPromise;
    assert.equal(outcome.status, 'ignored');
    assert.equal(doc.getSnapshot().notice, 'importChangedDuringRead');
    assert.equal(doc.getSnapshot().entityProfiles.length, 2);
    assert.equal(doc.getSnapshot().draft.source, '今汐。');
  } finally {
    subtle.digest = origDigest;
    doc.dispose();
  }
});

test('background review completing during pending file read or async confirmation digest does not trigger importChangedDuringRead and preserves reports on undo', async () => {
  const fileOf = (name, text, gate) => {
    const bytes = new TextEncoder().encode(text);
    return {
      name,
      size: bytes.byteLength,
      arrayBuffer: async () => {
        if (gate) await gate;
        return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
      },
    };
  };

  const reviewed = fixture('今汐。', 'Jinhsi.', 'en');
  const apiReport = freshApiReport(reviewed.report);
  let releaseCheck;
  const post = async () => {
    await new Promise(resolve => { releaseCheck = resolve; });
    return { response: new Response(null, { status: 200 }), value: apiReport };
  };

  // Case 1: in-flight review completes and user saves a backup (updating downloadedCanonical) while file.arrayBuffer() is pending.
  const doc1 = createWorkbenchController({ initialMode: 'manuscript', post });
  doc1.editText('source', reviewed.source);
  doc1.editText('target', reviewed.target);
  const checkPromise = doc1.check();
  let releaseRead;
  const readGate = new Promise(resolve => { releaseRead = resolve; });
  const incomingJson = serializeWorkfile({
    source: '长离。', target: 'Changli.', direction: 'en', alignments: null, choices: [], history: [],
  });
  const importPromise = doc1.importFile(fileOf('file-b.json', incomingJson, readGate));

  // Wait until check() is waiting on post, then let review finish and save a backup copy before file read completes.
  for (let i = 0; i < 20 && !releaseCheck; i += 1) await new Promise(resolve => setTimeout(resolve, 5));
  assert.ok(releaseCheck);
  releaseCheck();
  await checkPromise;
  assert.equal(doc1.getSnapshot().reports.length, 1);
  assert.ok(doc1.save());
  assert.match(doc1.getSnapshot().downloadedCanonical, /^[0-9a-f]{64}$/u);

  releaseRead();
  const outcome1 = await importPromise;
  assert.equal(outcome1.status, 'needs_confirm_workfile');
  assert.notEqual(doc1.getSnapshot().notice, 'importChangedDuringRead');
  doc1.replaceWithWorkfile(outcome1.pendingWorkfile);
  assert.equal(doc1.getSnapshot().draft.source, '长离。');
  doc1.undo();
  assert.equal(doc1.getSnapshot().draft.source, '今汐。');
  assert.equal(doc1.getSnapshot().reports.length, 1);
  doc1.dispose();

  // Case 2: in-flight review completes during async canonicalDigestAsync() on an otherwise clean imported baseline.
  let releaseCheck2;
  const post2 = async () => {
    await new Promise(resolve => { releaseCheck2 = resolve; });
    return { response: new Response(null, { status: 200 }), value: apiReport };
  };
  const doc2 = createWorkbenchController({ initialMode: 'manuscript', post: post2 });
  const cleanBaseline = serializeWorkfile({
    source: reviewed.source, target: reviewed.target, direction: 'en', alignments: null, choices: [], history: [],
  });
  assert.equal((await doc2.importFile(fileOf('baseline.json', cleanBaseline))).status, 'imported');
  assert.equal(doc2.getSnapshot().reports.length, 0);

  const subtle = globalThis.crypto.subtle;
  const origDigest = subtle.digest.bind(subtle);
  let releaseDigest;
  let digestEntered;
  let gateActive = true;
  const digestEnteredPromise = new Promise(resolve => { digestEntered = resolve; });
  const digestGate = new Promise(resolve => { releaseDigest = resolve; });
  subtle.digest = async (...args) => {
    if (gateActive) {
      gateActive = false;
      digestEntered();
      await digestGate;
    }
    return origDigest(...args);
  };

  try {
    const checkPromise2 = doc2.check();
    for (let i = 0; i < 20 && !releaseCheck2; i += 1) await new Promise(resolve => setTimeout(resolve, 5));
    assert.ok(releaseCheck2);

    const importPromise2 = doc2.importFile(fileOf('next.txt', '全新原文。'));
    await digestEnteredPromise;

    // Review finishes while canonicalDigestAsync() is paused.
    releaseCheck2();
    await checkPromise2;
    assert.equal(doc2.getSnapshot().reports.length, 1);

    releaseDigest();
    const outcome2 = await importPromise2;
    assert.equal(outcome2.status, 'needs_confirm_text');
    assert.notEqual(doc2.getSnapshot().notice, 'importChangedDuringRead');
    doc2.replaceWithText(outcome2.pendingText);
    assert.equal(doc2.getSnapshot().draft.source, '全新原文。');
    doc2.undo();
    assert.equal(doc2.getSnapshot().draft.source, reviewed.source);
    assert.equal(doc2.getSnapshot().reports.length, 1);
  } finally {
    subtle.digest = origDigest;
    doc2.dispose();
  }
});
