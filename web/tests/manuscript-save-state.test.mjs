import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { createCanonicalResultCoalescer, dropCanonicalValue } from '../lib/canonical-worker-client.ts';
import { MAX_WORKFILE_BYTES, canonicalDigest, canonicalManuscript, leaveGuardActive, makeChoice, manuscriptSaveView, parseWorkfile, recoverableWorkPresent, serializeWorkfile } from '../lib/manuscript.js';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { candidate, fixture } from './fixtures/manuscript.mjs';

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
  const payload = fullPayload();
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

test('a compact import under 1 MiB whose indented form would exceed it saves as v3 and stays the baseline', () => {
  const hash = value => createHash('sha256').update(value).digest('hex');
  const source = '今汐。'.repeat(32);
  const target = 'Jinhsi.'.repeat(32);
  const dictionary = { schema_version: '2', source_commit: 'synthetic-fixture', term_count: 1, revision: hash('dictionary-v1') };
  const payloadFor = pad => {
    const sources = Array.from({ length: 8 }, (_, index) => ({ source_file: 'f'.repeat(pad), source_id: `s${index}` }));
    const cand = { zh: '今汐', en: 'Jinhsi', category: 'character', sources, candidate_id: hash('candidate-jinhsi') };
    const findings = Array.from({ length: 32 }, (_, index) => {
      const start = index * 3;
      const targetStart = index * 7;
      const text = '今汐';
      return {
        id: `${start}:${start + 2}:${text}`, rule_id: 'review.term_pair', verdict: 'verified_constraint',
        source_span: { start, end: start + 2, text },
        target_span: { start: targetStart, end: targetStart + 6, text: 'Jinhsi' },
        candidates: Array.from({ length: 8 }, () => cand), candidates_truncated: false,
      };
    });
    const report = {
      request_id: 'size-window', source_revision: hash(source), target_revision: hash(target),
      rule_version: 'review-v2', dictionary,
      coverage: { evaluated: findings.length, not_evaluated: 0, rules: ['review.term_pair'] },
      findings, truncated: false,
    };
    const snapshot = { source, target, direction: 'en', alignments: null, report, resolutions: [] };
    return { source, target, direction: 'en', alignments: null, choices: [], history: [snapshot, snapshot] };
  };
  const bytes = value => new TextEncoder().encode(value).length;
  let low = 1;
  let high = 4096;
  let pad = 0;
  while (low <= high) {
    const mid = Math.floor((low + high) / 2);
    const compact = bytes(JSON.stringify({ format: 'wuwaterm-manuscript-v1', ...payloadFor(mid) }));
    if (compact <= MAX_WORKFILE_BYTES) { pad = mid; low = mid + 1; }
    else high = mid - 1;
  }
  const payload = payloadFor(pad);
  const compact = JSON.stringify({ format: 'wuwaterm-manuscript-v1', ...payload });
  assert.ok(bytes(compact) <= MAX_WORKFILE_BYTES);
  const parsed = parseWorkfile(compact);
  // manuscript-v3 SPEC "Writing", rule 2: the indented v1 form would exceed 1 MiB, so the save writes v3 instead of failing.
  assert.ok(bytes(JSON.stringify({ format: 'wuwaterm-manuscript-v1', ...payload }, null, 2)) > MAX_WORKFILE_BYTES);
  const saved = serializeWorkfile(parsed);
  assert.equal(JSON.parse(saved).format, 'wuwaterm-manuscript-v3');
  assert.deepEqual(parseWorkfile(saved).history, parsed.history);
  const canonical = canonicalManuscript(parsed);
  assert.equal(canonical, saved);
  const view = manuscriptSaveView({ holdsWork: true, canonical, importedCanonical: canonical });
  assert.equal(view, 'matches-import');
  assert.equal(leaveGuardActive({ view }), false);
  const edited = canonicalManuscript({ ...parsed, target: `${parsed.target}啊` });
  assert.notEqual(edited, canonical);
  assert.equal(manuscriptSaveView({ holdsWork: true, canonical: edited, importedCanonical: canonical }), 'diverged');
  assert.equal(leaveGuardActive({ view: 'diverged' }), true);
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

test('dropCanonicalValue releases cached body while keeping input and digest, and coalescer deduplicates same-input full requests', async () => {
  const inputA = { draft: { source: 'a', target: 'b', direction: 'en', alignments: null }, choices: [], reports: [], semantic: {}, basis: null };
  const inputB = { ...inputA, draft: { ...inputA.draft, target: 'c' } };
  const digestA = canonicalDigest('{"a":1}');
  const cachedWithBody = { input: inputA, value: '{"a":1}', digest: digestA };

  assert.equal(dropCanonicalValue(null), null);
  const stripped = dropCanonicalValue(cachedWithBody);
  assert.deepEqual(stripped, { input: inputA, value: null, digest: digestA });
  assert.equal(stripped.input, inputA);
  // Already stripped entries return the exact same object reference so React state does not loop.
  assert.equal(dropCanonicalValue(stripped), stripped);

  const coalescer = createCanonicalResultCoalescer();
  let callsA = 0;
  let resolveA;
  const computeA = () => {
    callsA += 1;
    return new Promise(resolve => { resolveA = resolve; });
  };
  const first = coalescer.run(inputA, computeA);
  const second = coalescer.run(inputA, computeA);
  assert.equal(first, second);
  assert.equal(callsA, 1);

  // A different input starts its own request without being blocked by inputA.
  let callsB = 0;
  let resolveB;
  const third = coalescer.run(inputB, () => {
    callsB += 1;
    return new Promise(resolve => { resolveB = resolve; });
  });
  assert.notEqual(third, first);
  assert.equal(callsB, 1);

  const resultA = { canonical: '{"a":1}', digest: digestA };
  const resultB = { canonical: '{"b":2}', digest: canonicalDigest('{"b":2}') };
  resolveA(resultA);
  resolveB(resultB);
  assert.deepEqual(await first, resultA);
  assert.deepEqual(await second, resultA);
  assert.deepEqual(await third, resultB);

  // After completion, a new request for inputA runs fresh instead of returning a stale cached promise.
  const fourth = await coalescer.run(inputA, async () => {
    callsA += 1;
    return { canonical: '{"a":2}', digest: canonicalDigest('{"a":2}') };
  });
  assert.equal(callsA, 2);
  assert.equal(fourth.canonical, '{"a":2}');
});
