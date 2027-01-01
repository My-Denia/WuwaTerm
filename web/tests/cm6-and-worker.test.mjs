import { changesOf, documentOf } from '../lib/draft-ownership.ts';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { flushCm6Observer } from '../lib/cm6-observer-adapter.ts';
import { buildWorkspaceHighlights } from '../app/components/workspace/workspace-highlights.ts';
import {
  applyDomChangesToRaw,
  createCompositionTracker,
  createRawTextMapper,
  diffDomChange,
  domOffset,
  domUtf16ToScalar,
  normalizeLineBreaks,
  pastedArticle,
  rawOffset,
  rawSpanFromDomRange,
  scalarLength,
  scalarToDomUtf16,
  scalarToRawUtf16,
} from '../lib/editor-coords.ts';
import { highlightSegments, scalarToUtf16 } from '../lib/review-report.js';
import {
  createCanonicalComputer,
  needsCanonicalCheck,
  shouldOffloadCanonicalToWorker,
  WORKER_OFFLOAD_CHAR_THRESHOLD,
} from '../lib/canonical-worker-client.ts';
import { canonicalOf, createWorkbenchController, EMPTY_DRAFT } from '../lib/workbench-controller.ts';
import { canonicalDigest, serializeWorkfile } from '../lib/manuscript.js';
import { emptySemantic } from '../lib/semantic-state.js';

test('editor-coords round-trips CRLF, CR, CJK, and astral emoji scalar/UTF-16/DOM coordinates losslessly', () => {
  const raw = '  😀前\r\n今汐。\r声骸。  ';
  assert.equal(normalizeLineBreaks(raw), '  😀前\n今汐。\n声骸。  ');

  // '今汐' starts after '  ' (2) + '😀' (1 scalar, 2 UTF-16) + '前' (1) + '\r' (1) + '\n' (1) = scalar 6
  const scalarStart = Array.from(raw.slice(0, raw.indexOf('今汐'))).length;
  const scalarEnd = scalarStart + 2;
  const domStart = scalarToDomUtf16(raw, scalarStart);
  const domEnd = scalarToDomUtf16(raw, scalarEnd);
  assert.notEqual(domStart, null);
  assert.notEqual(domEnd, null);
  assert.equal(normalizeLineBreaks(raw).slice(domStart, domEnd), '今汐');
  assert.equal(domUtf16ToScalar(raw, domStart), scalarStart);
  assert.equal(domUtf16ToScalar(raw, domEnd), scalarEnd);

  // Full range selection preserves raw CRLF and CR bytes
  const norm = normalizeLineBreaks(raw);
  const full = rawSpanFromDomRange(raw, 0, norm.length);
  assert.deepEqual(full, { start: 0, end: Array.from(raw).length, text: raw });

  // Boundary guards
  assert.equal(rawOffset(raw, -1), null);
  assert.equal(rawOffset(raw, norm.length + 1), null);
  assert.equal(rawSpanFromDomRange(raw, 3, 3), null);
  assert.equal(domOffset(raw, raw.indexOf('声骸')), norm.indexOf('声骸'));
});

test('applyDomChangesToRaw preserves CRLF bytes on untouched paragraphs and keeps all 3 alignments intact', async () => {
  const rawSource = '甲一。\r\n\r\n甲二。\r\n\r\n甲三。';
  const rawTarget = 'One.\r\n\r\nTwo.\r\n\r\nThree.';
  const s1 = { start: 0, end: 3, text: '甲一。' };
  const s2 = { start: 7, end: 10, text: '甲二。' };
  const s3 = { start: 14, end: 17, text: '甲三。' };
  const t1 = { start: 0, end: 4, text: 'One.' };
  const t2 = { start: 8, end: 12, text: 'Two.' };
  const t3 = { start: 16, end: 22, text: 'Three.' };

  // Appending '!' at the end of the LF-normalized CM6 document must keep every untouched \r\n\r\n intact.
  const domEnd = normalizeLineBreaks(rawSource).length;
  const nextRaw = applyDomChangesToRaw(rawSource, [{ fromA: domEnd, toA: domEnd, inserted: '!' }]);
  assert.equal(nextRaw, '甲一。\r\n\r\n甲二。\r\n\r\n甲三。!');

  // Applying that edit through the workbench controller keeps all 3 alignments and preserves CRLF on save.
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const workfile = serializeWorkfile({
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: [
      { source: s1, target: t1 },
      { source: s2, target: t2 },
      { source: s3, target: t3 },
    ],
    choices: [],
    history: [],
  });
  await doc.importFile({ name: 'crlf.json', size: Buffer.byteLength(workfile), arrayBuffer: async () => Buffer.from(workfile) });
  assert.equal(documentOf(doc.getSnapshot().draft).query({ op: 'memory' }).length, 3);
  doc.editText('source', nextRaw);
  const after = doc.getSnapshot();
  assert.equal(after.draft.source, '甲一。\r\n\r\n甲二。\r\n\r\n甲三。!');
  const units = documentOf(after.draft).query({ op: 'memory' });
  assert.equal(units.length, 3);
  const saved = JSON.parse(doc.save().content);
  assert.equal(saved.source, '甲一。\r\n\r\n甲二。\r\n\r\n甲三。!');
  assert.equal(saved.translation_state.units.length, 3);
  doc.dispose();
});

test('source and target revisions move exactly with their own text through edit, no-op, undo and redo', () => {
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  doc.editText('source', '甲一。\n\n甲二。');
  doc.editText('target', 'One.\n\nTwo.');
  const revisions = () => { const snap = doc.getSnapshot(); return [snap.sourceRevision, snap.targetRevision]; };
  const seen = { ...doc.getSnapshot().draft };
  let expected = revisions();
  // A revision may only move when its own text moves: a bump without a change invalidates the editor's range hint
  // for text that did not change, and a missing bump lets a hint computed for older text match the live revision.
  const inStep = label => {
    const { draft } = doc.getSnapshot();
    expected = [
      expected[0] + (draft.source === seen.source ? 0 : 1),
      expected[1] + (draft.target === seen.target ? 0 : 1),
    ];
    seen.source = draft.source;
    seen.target = draft.target;
    assert.deepEqual(revisions(), expected, label);
  };
  for (let round = 0; round < 25; round += 1) {
    const side = round % 2 === 0 ? 'target' : 'source';
    const before = seen[side];
    doc.editText(side, `${before}${round % 10}`);
    inStep(`round ${round}: ${side} edit`);
    doc.editText(side, doc.getSnapshot().draft[side]);
    inStep(`round ${round}: ${side} no-op`);
    doc.undo();
    inStep(`round ${round}: undo`);
    assert.equal(doc.getSnapshot().draft[side], before);
    doc.redo();
    inStep(`round ${round}: redo`);
    doc.undo();
    inStep(`round ${round}: second undo`);
  }
  doc.dispose();
});

test('applyDomChangesToRaw holds normalizeLineBreaks(result) === expectedDom across all CR/LF/CRLF boundaries', () => {
  const applyDom = (dom, changes) => {
    let out = '';
    let cur = 0;
    for (const c of changes) {
      out += dom.slice(cur, c.fromA) + c.inserted;
      cur = c.toA;
    }
    return out + dom.slice(cur);
  };

  // Explicit standalone-CR regression cases:
  // 1) Pressing Enter right after standalone \r in "A\rB" must not fuse into \r\n.
  const crEnter = applyDomChangesToRaw('A\rB', [{ fromA: 2, toA: 2, inserted: '\n' }]);
  assert.equal(normalizeLineBreaks(crEnter), 'A\n\nB');
  // 2) Deleting 'x' between \r and \n in "A\rx\nB" must not fuse into \r\n.
  const crDel = applyDomChangesToRaw('A\rx\nB', [{ fromA: 2, toA: 3, inserted: '' }]);
  assert.equal(normalizeLineBreaks(crDel), 'A\n\nB');
  // 3) Inserting '\n' after intact CRLF preserves the CRLF bytes and adds one newline.
  const crlfEnter = applyDomChangesToRaw('A\r\nB', [{ fromA: 2, toA: 2, inserted: '\n' }]);
  assert.equal(crlfEnter, 'A\r\n\nB');
  assert.equal(normalizeLineBreaks(crlfEnter), 'A\n\nB');

  // Combinatorial sweep over mixed \r / \n / \r\n / emoji texts with inserts, Enter, deletes, and multi-edits.
  const samples = [
    'A\rB',
    'A\nB',
    'A\r\nB',
    '\r\n',
    '\r\r\n\n',
    'A\rx\nB\r\nC\rD',
    '😀\r\n今汐\rx\n声骸\r',
  ];
  const inserts = ['', '!', '\n', '\n\n', 'x\n', '\nx'];
  for (const raw of samples) {
    const dom = normalizeLineBreaks(raw);
    assert.equal(diffDomChange(dom, dom), null);
    for (let fromA = 0; fromA <= dom.length; fromA += 1) {
      for (let toA = fromA; toA <= dom.length; toA += 1) {
        for (const inserted of inserts) {
          const changes = [{ fromA, toA, inserted }];
          const expectedDom = applyDom(dom, changes);
          const actualRaw = applyDomChangesToRaw(raw, changes);
          assert.notEqual(actualRaw, null);
          assert.equal(
            normalizeLineBreaks(actualRaw),
            expectedDom,
            `invariant violated for raw=${JSON.stringify(raw)} change=${JSON.stringify(changes)} -> ${JSON.stringify(actualRaw)}`,
          );
        }
      }
    }
  }
});

test('Android next-frame compositionend commit (ni -> 你), cancelled composition, and non-compose interruption each close cleanly in one undo step', async () => {
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  doc.editText('source', 'Alpha');

  let currentText = 'Alpha';
  let scheduledFallback = null;
  let cancelledCount = 0;
  const tracker = createCompositionTracker({
    scheduleFallback(onFire) {
      scheduledFallback = onFire;
      return () => {
        if (scheduledFallback === onFire) scheduledFallback = null;
        cancelledCount += 1;
      };
    },
    onFinalize() {
      doc.editText('source', currentText, { composing: false });
    },
  });

  const emitDocChange = (nextText, viewComposing, isComposeEvent = false) => {
    currentText = nextText;
    const composing = tracker.onLocalDocChange(viewComposing, isComposeEvent);
    doc.editText('source', nextText, { composing });
  };

  // 1) Android Chrome flow: compositionstart -> n -> ni -> compositionend -> microtasks drain ->
  //    next-frame flushSoon() commits ni -> 你. Must stay open across microtasks and fold into ONE undo step.
  tracker.begin();
  emitDocChange('Alphan', true, true);
  emitDocChange('Alphani', true, true);
  tracker.onCompositionEnd();
  assert.equal(tracker.isPendingEnd(), true);

  // Drain multiple microtasks (simulating the window before Android's next rAF flushSoon).
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(tracker.isPendingEnd(), true);
  assert.equal(tracker.isComposing(), true);

  // Next frame: CM6 flushSoon() runs with view.composing === false and commits 'Alpha你'.
  emitDocChange('Alpha你', false, false);
  assert.equal(tracker.isPendingEnd(), false);
  assert.equal(tracker.isComposing(), false);
  assert.equal(scheduledFallback, null);
  assert.equal(cancelledCount, 1);
  assert.equal(doc.getSnapshot().draft.source, 'Alpha你');

  // Single undo must restore 'Alpha' directly (never stop at 'Alphani').
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha');

  // 2) Cross-line selection deletion -> composition -> Android next-frame commit -> single undo.
  doc.editText('source', 'Line1\nLine2');
  currentText = 'Line1\nLine2';
  tracker.begin();
  emitDocChange('', false, false); // CM6 multi-line selection delete before view.composing flips
  emitDocChange('n', true, true);
  emitDocChange('ni', true, true);
  tracker.onCompositionEnd();
  await Promise.resolve();
  emitDocChange('你', false, false);
  assert.equal(doc.getSnapshot().draft.source, '你');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Line1\nLine2');

  // 3) Composition cancelled/unchanged with no trailing docChanged: cross-frame fallback closes cleanly.
  tracker.begin();
  emitDocChange('Line1\nLine2a', true, true);
  emitDocChange('Line1\nLine2', true, true);
  tracker.onCompositionEnd();
  assert.equal(tracker.isPendingEnd(), true);
  assert.notEqual(scheduledFallback, null);
  scheduledFallback();
  assert.equal(tracker.isPendingEnd(), false);
  assert.equal(tracker.isComposing(), false);

  // 4) Interleaved Android `compositionend -> blur -> next-frame flush`:
  //    In CM6, observer.flush() returns false while `delayedFlush >= 0`. Blur must NOT
  //    prematurely close the composition; when the next frame actually commits `Alpha你`,
  //    it folds into the same composition step so one undo directly restores `Alpha`.
  doc.editText('source', 'Alpha');
  currentText = 'Alpha';
  let delayedFlush = -1;
  let queuedNextFrameCommit = null;
  const mockObserver = {
    flush() {
      if (delayedFlush >= 0) return false;
      return false;
    },
  };
  const blurTracker = createCompositionTracker({
    scheduleFallback(onFire) {
      scheduledFallback = onFire;
      return () => {
        if (scheduledFallback === onFire) scheduledFallback = null;
      };
    },
    flushPendingObserver() {
      if (delayedFlush >= 0) return true;
      return mockObserver.flush() === false && delayedFlush >= 0;
    },
    onFinalize() {
      doc.editText('source', currentText, { composing: false });
    },
  });
  const emitBlurDocChange = (nextText, viewComposing, isComposeEvent = false) => {
    currentText = nextText;
    const composing = blurTracker.onLocalDocChange(viewComposing, isComposeEvent);
    doc.editText('source', nextText, { composing });
  };
  blurTracker.begin();
  emitBlurDocChange('Alphan', true, true);
  emitBlurDocChange('Alphani', true, true);
  blurTracker.onCompositionEnd();
  // Android flushSoon() scheduled a rAF (`delayedFlush >= 0`), so flush() returns false.
  delayedFlush = 42;
  queuedNextFrameCommit = () => {
    delayedFlush = -1;
    emitBlurDocChange('Alpha你', false, false);
  };
  // Blur fires before next frame -> must keep transaction open instead of closing early.
  assert.equal(mockObserver.flush(), false);
  blurTracker.onNonComposeEvent();
  assert.equal(blurTracker.isPendingEnd(), true);
  assert.equal(blurTracker.isComposing(), true);
  // Next animation frame lands `Alpha你` -> closes inside the exact same IME step.
  queuedNextFrameCommit();
  assert.equal(blurTracker.isPendingEnd(), false);
  assert.equal(blurTracker.isComposing(), false);
  assert.equal(doc.getSnapshot().draft.source, 'Alpha你');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha');
  blurTracker.dispose();

  // 5) Chromium EditContext: (a) explicit `compositionend` then `!`, AND (b) missed
  //    `compositionend` where CM6 already mutated `view.state.doc` to `Alpha你!` before
  //    entering updateListener — closing via `closeBeforeNewEdit()` must use pre-change
  //    raw text (`Alpha你`), never double-applying `!` into `Alpha你!!`.
  doc.editText('source', 'Alpha');
  let latestRaw = 'Alpha';
  let liveViewDoc = 'Alpha';
  const ecTracker = createCompositionTracker({
    scheduleFallback(onFire) {
      scheduledFallback = onFire;
      return () => {
        if (scheduledFallback === onFire) scheduledFallback = null;
      };
    },
    onFinalize(syncFromView) {
      if (syncFromView && normalizeLineBreaks(latestRaw) !== liveViewDoc) {
        latestRaw = liveViewDoc;
      }
      doc.editText('source', latestRaw, { composing: false });
    },
  });
  const simulateEcUpdate = (domChange, nextViewDoc, viewComposing, isComposeEvent) => {
    liveViewDoc = nextViewDoc;
    if (ecTracker.isComposing() && !ecTracker.isPendingEnd() && !viewComposing && !isComposeEvent) {
      ecTracker.closeBeforeNewEdit();
    }
    const nextRaw = applyDomChangesToRaw(latestRaw, [domChange]);
    latestRaw = nextRaw;
    const composing = ecTracker.onLocalDocChange(viewComposing, isComposeEvent);
    doc.editText('source', nextRaw, { composing });
  };
  // (a) Explicit EditContext compositionend then `!`.
  ecTracker.begin();
  simulateEcUpdate({ fromA: 5, toA: 5, inserted: 'n' }, 'Alphan', true, true);
  simulateEcUpdate({ fromA: 5, toA: 6, inserted: 'ni' }, 'Alphani', true, true);
  simulateEcUpdate({ fromA: 5, toA: 7, inserted: '你' }, 'Alpha你', true, true);
  ecTracker.finalizeNow();
  simulateEcUpdate({ fromA: 6, toA: 6, inserted: '!' }, 'Alpha你!', false, false);
  assert.equal(doc.getSnapshot().draft.source, 'Alpha你!');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha你');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha');

  // (b) Missed EditContext compositionend: `!` arrives while liveViewDoc is ALREADY 'Alpha你!'.
  latestRaw = 'Alpha';
  liveViewDoc = 'Alpha';
  ecTracker.begin();
  simulateEcUpdate({ fromA: 5, toA: 5, inserted: 'n' }, 'Alphan', true, true);
  simulateEcUpdate({ fromA: 5, toA: 6, inserted: 'ni' }, 'Alphani', true, true);
  simulateEcUpdate({ fromA: 5, toA: 7, inserted: '你' }, 'Alpha你', true, true);
  // No compositionend event fired; CM6 internally cleared view.composing and dispatched '!'.
  simulateEcUpdate({ fromA: 6, toA: 6, inserted: '!' }, 'Alpha你!', false, false);
  assert.equal(latestRaw, 'Alpha你!');
  assert.equal(doc.getSnapshot().draft.source, 'Alpha你!');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha你');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, 'Alpha');
  ecTracker.dispose();

  tracker.dispose();
  doc.dispose();
});

test('idle checks skip proven text changes but verify possible matches and review conflicts', () => {
  const input = {
    draft: { ...EMPTY_DRAFT, source: '今汐。', target: 'Jinhsi.' },
    choices: [], reports: [], semantic: emptySemantic(), basis: null,
  };
  const saved = { input, value: 'import' };
  const edit = { ...input, draft: { ...input.draft, target: 'Jinhsi!' } };
  assert.equal(needsCanonicalCheck(edit, null, null, null), false);
  assert.equal(needsCanonicalCheck(edit, saved, 'import', null), false);
  assert.equal(needsCanonicalCheck(edit, saved, null, 'import'), false);
  // A second baseline could match this edit. Identical text can also
  // have a new ownership snapshot, including after undo.
  assert.equal(needsCanonicalCheck(edit, saved, 'import', 'download'), true);
  assert.equal(needsCanonicalCheck({ ...input, draft: { ...input.draft } }, saved, 'import', null), true);
  assert.equal(needsCanonicalCheck({ ...edit, choices: [{}] }, saved, 'import', null), true);
  assert.equal(needsCanonicalCheck({ ...edit, draft: { ...edit.draft, target: '\ud800' } }, null, null, null), true);
});

test('createCanonicalComputer keeps small drafts off Worker (before and after Worker spawn) and falls back on async Worker error', async t => {
  const smallInput = {
    draft: { ...EMPTY_DRAFT, source: '今汐。', target: 'Jinhsi.' },
    choices: [],
    reports: [],
    semantic: emptySemantic(),
    basis: null,
  };
  assert.equal(shouldOffloadCanonicalToWorker(smallInput), false);

  let spawned = 0;
  let posted = 0;
  let messageListener = null;
  let errorListener = null;
  let terminated = 0;
  let failNextPost = false;
  // Connect the client to the actual worker entry point across a structured-clone boundary.
  const originalSelf = globalThis.self;
  t.after(() => {
    if (originalSelf === undefined) delete globalThis.self;
    else globalThis.self = originalSelf;
  });
  let receive;
  let reply;
  globalThis.self = {
    addEventListener(type, fn) {
      if (type === 'message') receive = fn;
    },
    postMessage(data) {
      reply = structuredClone(data);
      messageListener({ data: reply });
    },
  };
  await import('../lib/canonical.worker.ts');
  assert.equal(typeof receive, 'function');
  const mockWorker = {
    addEventListener(type, fn) {
      if (type === 'message') messageListener = fn;
      if (type === 'error') errorListener = fn;
    },
    postMessage(payload) {
      if (payload instanceof WebAssembly.Module) return receive({ data: structuredClone(payload) });
      posted += 1;
      if (failNextPost) {
        queueMicrotask(() => errorListener?.(new Event('error')));
        return;
      }
      void receive({ data: structuredClone(payload) });
    },
    terminate() {
      terminated += 1;
    },
  };

  const computer = createCanonicalComputer({
    workerFactory: () => {
      spawned += 1;
      return mockWorker;
    },
  });

  // Small draft must NOT spawn a Worker (zero static worker network fetch in quick mode).
  const expectedSmall = canonicalOf(smallInput.draft, smallInput.choices, smallInput.reports, smallInput.semantic, smallInput.basis);
  assert.deepEqual(computer.computeSync(smallInput), { canonical: expectedSmall, capExceeded: false });
  assert.equal((await computer.computeResult(smallInput)).canonical, expectedSmall);
  assert.equal(spawned, 0);
  assert.equal(posted, 0);

  // Large draft crosses offload threshold -> spawns Worker and posts once.
  const largeInput = {
    draft: { ...EMPTY_DRAFT, source: '今汐。'.repeat(Math.ceil(WORKER_OFFLOAD_CHAR_THRESHOLD / 3) + 10), target: 'Jinhsi. '.repeat(200) },
    choices: [],
    reports: [],
    semantic: emptySemantic(),
    basis: null,
  };
  assert.equal(shouldOffloadCanonicalToWorker(largeInput), true);
  const expectedLarge = canonicalOf(largeInput.draft, largeInput.choices, largeInput.reports, largeInput.semantic, largeInput.basis);
  assert.notEqual(expectedLarge, null);
  const digest = createHash('sha256').update(expectedLarge).digest('hex');
  assert.deepEqual(await computer.computeResult(largeInput), { canonical: expectedLarge, digest });
  assert.deepEqual(reply, { id: 1, canonical: expectedLarge, digest, capExceeded: false });
  const saved = JSON.parse(reply.canonical);
  assert.equal(saved.source, largeInput.draft.source);
  assert.equal(saved.target, largeInput.draft.target);
  assert.equal(spawned, 1);
  assert.equal(posted, 1);

  // Returning to a small draft after Worker creation must bypass postMessage and run locally.
  assert.equal((await computer.computeResult(smallInput)).canonical, expectedSmall);
  assert.equal(posted, 1);

  // Async Worker `error` while a large request is in flight must resolve with real canonicalOf() (never null!).
  failNextPost = true;
  const resolved = await computer.computeResult(largeInput);
  assert.equal(resolved.canonical, expectedLarge);
  assert.equal(spawned, 1);
  assert.equal(posted, 2);
  assert.equal(terminated, 1);

  // Subsequent call uses fallback without spawning a second broken Worker.
  assert.equal((await computer.computeResult(largeInput)).canonical, expectedLarge);
  assert.equal(spawned, 1);

  computer.dispose();
  assert.equal((await computer.computeResult(smallInput)).canonical, null);
});

test('createCanonicalComputer computeResult returns digest without retaining canonical when includeCanonical is false', async () => {
  const input = {
    draft: { ...EMPTY_DRAFT, source: '今汐。'.repeat(Math.ceil(WORKER_OFFLOAD_CHAR_THRESHOLD / 3) + 10), target: 'Jinhsi. '.repeat(200) },
    choices: [],
    reports: [],
    semantic: emptySemantic(),
    basis: null,
  };
  const expectedCanonical = canonicalOf(input.draft, input.choices, input.reports, input.semantic, input.basis);
  const expectedDigest = canonicalDigest(expectedCanonical);
  assert.match(expectedDigest, /^[0-9a-f]{64}$/u);

  const posted = [];
  const workerComputer = createCanonicalComputer({
    workerFactory: () => {
      let messageListener = null;
      return {
        addEventListener(type, fn) {
          if (type === 'message') messageListener = fn;
        },
        postMessage(payload) {
          if (payload instanceof WebAssembly.Module) return;
          posted.push(payload);
          const { draft, choices, reports, semantic, basis, includeCanonical = true, ...extras } = structuredClone(payload);
          const canonical = canonicalOf(draft, choices, reports, semantic, basis, extras);
          const digest = canonicalDigest(canonical);
          queueMicrotask(() => messageListener?.({ data: { id: payload.id, canonical: includeCanonical ? canonical : null, digest } }));
        },
        terminate() {},
      };
    },
  });

  const digestOnly = await workerComputer.computeResult(input, { includeCanonical: false });
  assert.deepEqual(digestOnly, { canonical: null, digest: expectedDigest });
  assert.equal(posted[0].includeCanonical, false);

  const withBody = await workerComputer.computeResult(input, { includeCanonical: true });
  assert.deepEqual(withBody, { canonical: expectedCanonical, digest: expectedDigest });
  assert.equal(posted[1].includeCanonical, true);

  workerComputer.dispose();

  // Synchronous fallback honours includeCanonical and returns the exact digest.
  const fallbackComputer = createCanonicalComputer({ disableWorker: true });
  assert.deepEqual(await fallbackComputer.computeResult(input, { includeCanonical: false }), {
    canonical: null,
    digest: expectedDigest,
  });
  assert.deepEqual(await fallbackComputer.computeResult(input, { includeCanonical: true }), {
    canonical: expectedCanonical,
    digest: expectedDigest,
  });
  fallbackComputer.dispose();

  // Concurrent same-input requests coalesce to one Worker postMessage (e.g. idle guard + visibilitychange/max-wait draft save).
  const coalescedPosts = [];
  const pendingReplies = [];
  const coalescingComputer = createCanonicalComputer({
    offloadCharThreshold: 0,
    workerFactory: () => {
      let messageListener = null;
      return {
        addEventListener(type, fn) {
          if (type === 'message') messageListener = fn;
        },
        postMessage(payload) {
          if (payload instanceof WebAssembly.Module) return;
          coalescedPosts.push(payload);
          pendingReplies.push(() => {
            const { draft, choices, reports, semantic, basis, includeCanonical = true, ...extras } = structuredClone(payload);
            const canonical = canonicalOf(draft, choices, reports, semantic, basis, extras);
            const digest = canonicalDigest(canonical);
            messageListener?.({ data: { id: payload.id, canonical: includeCanonical ? canonical : null, digest } });
          });
        },
        terminate() {},
      };
    },
  });
  const otherInput = { ...input, draft: { ...input.draft, target: `${input.draft.target}!` } };
  const pFullA1 = coalescingComputer.computeResult(input, { includeCanonical: true });
  const pFullA2 = coalescingComputer.computeResult(input, { includeCanonical: true });
  const pDigestA = coalescingComputer.computeResult(input, { includeCanonical: false });
  const pFullB = coalescingComputer.computeResult(otherInput, { includeCanonical: true });
  assert.equal(pFullA1, pFullA2);
  assert.equal(coalescedPosts.length, 2);
  for (const flush of pendingReplies) flush();
  assert.deepEqual(await pFullA1, { canonical: expectedCanonical, digest: expectedDigest });
  assert.deepEqual(await pFullA2, { canonical: expectedCanonical, digest: expectedDigest });
  assert.deepEqual(await pDigestA, { canonical: null, digest: expectedDigest });
  assert.ok((await pFullB).canonical);

  // After settling, a subsequent call for the same input starts a fresh request.
  const pFresh = coalescingComputer.computeResult(input, { includeCanonical: true });
  assert.equal(coalescedPosts.length, 3);
  pendingReplies[2]();
  assert.deepEqual(await pFresh, { canonical: expectedCanonical, digest: expectedDigest });
  coalescingComputer.dispose();
});

test('workbench controller, model, editor and worker modules have zero React imports', () => {
  const files = [
    '../lib/workbench-controller.ts',
    '../lib/workbench-model.ts',
    '../lib/workbench-store.ts',
    '../lib/workbench-document-ops.ts',
    '../lib/workbench-long-ops.ts',
    '../lib/workbench-batch-runner.ts',
    '../lib/workbench-tm-translate.ts',
    '../lib/workbench-workfile-io.ts',
    '../lib/editor-coords.ts',
    '../lib/cm6-observer-adapter.ts',
    '../lib/canonical.worker.ts',
    '../lib/canonical-worker-client.ts',
    '../lib/structure-kernel.worker.ts',
    '../lib/structure-worker-client.ts',
    '../lib/structure-check-runner.ts',
  ];
  for (const rel of files) {
    const src = readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');
    assert.equal(/\bfrom\s+['"]react['"]/u.test(src), false, `${rel} must not import react`);
    assert.equal(/\brequire\(\s*['"]react['"]\s*\)/u.test(src), false, `${rel} must not require react`);
  }
});

test('flushCm6Observer centralizes private CM6 observer access, preserves call order, and fails closed on missing/mismatched fields', () => {
  // Missing view or observer fails closed.
  assert.equal(flushCm6Observer(null), false);
  assert.equal(flushCm6Observer(undefined), false);
  assert.equal(flushCm6Observer({}), false);
  assert.equal(flushCm6Observer({ observer: null }), false);
  assert.equal(flushCm6Observer({ observer: 'not-an-object' }), false);

  // Missing or mismatched private fields must return false without invoking flush().
  let badFlushCalls = 0;
  const badObservers = [
    { delayedFlush: -1, delayedAndroidKey: null }, // missing flush
    { flush: 'not-a-fn', delayedFlush: -1, delayedAndroidKey: null },
    { flush: () => { badFlushCalls += 1; return true; }, delayedAndroidKey: null }, // missing delayedFlush
    { flush: () => { badFlushCalls += 1; return true; }, delayedFlush: -1 }, // missing delayedAndroidKey
    { flush: () => { badFlushCalls += 1; return true; }, delayedFlush: '0', delayedAndroidKey: null },
    { flush: () => { badFlushCalls += 1; return true; }, delayedFlush: Number.NaN, delayedAndroidKey: null },
    { flush: () => { badFlushCalls += 1; return true; }, delayedFlush: Number.POSITIVE_INFINITY, delayedAndroidKey: null },
    { flush: () => { badFlushCalls += 1; return true; }, delayedFlush: -1, delayedAndroidKey: 123 },
    { flush: () => { badFlushCalls += 1; return true; }, delayedFlush: -1, delayedAndroidKey: true },
  ];
  for (const observer of badObservers) {
    assert.equal(flushCm6Observer({ observer }), false);
  }
  assert.equal(badFlushCalls, 0);

  // Active delayedFlush (>= 0, including 0) returns true without calling flush().
  let deferredFlushCalls = 0;
  assert.equal(
    flushCm6Observer({
      observer: {
        delayedFlush: 0,
        delayedAndroidKey: null,
        flush() { deferredFlushCalls += 1; return false; },
      },
    }),
    true,
  );
  assert.equal(
    flushCm6Observer({
      observer: {
        delayedFlush: 42,
        delayedAndroidKey: null,
        flush() { deferredFlushCalls += 1; return false; },
      },
    }),
    true,
  );
  // Active delayedAndroidKey returns true without calling flush().
  assert.equal(
    flushCm6Observer({
      observer: {
        delayedFlush: -1,
        delayedAndroidKey: { key: 'Enter', keyCode: 13, force: true },
        flush() { deferredFlushCalls += 1; return false; },
      },
    }),
    true,
  );
  assert.equal(deferredFlushCalls, 0);

  // Idle observer calls flush() bound to observer; returns false when flushed or still idle.
  let boundCorrectly = false;
  let flushCalls = 0;
  const idleObserver = {
    delayedFlush: -1,
    delayedAndroidKey: null,
    flush() {
      boundCorrectly = this === idleObserver;
      flushCalls += 1;
      return true;
    },
  };
  assert.equal(flushCm6Observer({ observer: idleObserver }), false);
  assert.equal(boundCorrectly, true);
  assert.equal(flushCalls, 1);

  // flush() returning false while still idle returns false.
  const idleFalseObserver = {
    delayedFlush: -1,
    delayedAndroidKey: null,
    flush() { return false; },
  };
  assert.equal(flushCm6Observer({ observer: idleFalseObserver }), false);

  // flush() returning false after scheduling delayedFlush or delayedAndroidKey returns true.
  const schedulesDelayed = {
    delayedFlush: -1,
    delayedAndroidKey: null,
    flush() {
      this.delayedFlush = 9;
      return false;
    },
  };
  assert.equal(flushCm6Observer({ observer: schedulesDelayed }), true);

  const schedulesAndroidKey = {
    delayedFlush: -1,
    delayedAndroidKey: null,
    flush() {
      this.delayedAndroidKey = { key: 'Backspace', keyCode: 8, force: false };
      return false;
    },
  };
  assert.equal(flushCm6Observer({ observer: schedulesAndroidKey }), true);

  // Verify the locked @codemirror/view release still exposes the expected DOMObserver contract.
  const cm6Pkg = JSON.parse(readFileSync(fileURLToPath(new URL('../node_modules/@codemirror/view/package.json', import.meta.url)), 'utf8'));
  const cm6Bundle = readFileSync(fileURLToPath(new URL('../node_modules/@codemirror/view/dist/index.js', import.meta.url)), 'utf8');
  assert.match(cm6Pkg.version, /^6\./u);
  assert.match(cm6Bundle, /this\.delayedFlush\s*=\s*-1\b/u);
  assert.match(cm6Bundle, /this\.delayedAndroidKey\s*=\s*null\b/u);
  assert.match(cm6Bundle, /flush\(readSelection\s*=\s*true\)\s*\{[\s\S]{0,400}if\s*\(this\.delayedFlush\s*>=\s*0\s*\|\|\s*this\.delayedAndroidKey\)\s*return\s+false;/u);
});

test('buildWorkspaceHighlights distinguishes null (deferred stale/out-of-order) from [] (quick mode or genuinely empty)', () => {
  const baseDraft = { source: '今汐在今州。', target: 'Jinhsi in Jinzhou.', direction: 'en', alignments: null };
  const baseSnap = {
    source: baseDraft.source,
    target: baseDraft.target,
    current: false,
    judged: null,
    latest: null,
    termRows: [],
    layer1: [],
    placed: [
      {
        id: 'p1',
        resultId: 'r1',
        occurrence: 'occ-1',
        stale: false,
        issue: { category: 'meaning_shift' },
        live: {
          source_span: { start: 0, end: 2, text: '今汐' },
          target_span: { start: 0, end: 6, text: 'Jinhsi' },
          suggestion_span: null,
        },
      },
    ],
    activeSemanticId: null,
  };
  const labels = { rules: {}, categories: { meaning_shift: '语义偏移' } };

  // Matching text returns computed highlights.
  const matched = buildWorkspaceHighlights(baseSnap, false, baseDraft.source, baseDraft.target, labels);
  assert.equal(matched.sourceHighlights?.length, 1);
  assert.equal(matched.targetHighlights?.length, 1);
  assert.equal(matched.sourceHighlights[0].title, '语义偏移');

  // Deferred snapshot lagging behind currentSource or currentTarget (including out-of-order older text) returns null, never [].
  const staleSource = buildWorkspaceHighlights(baseSnap, false, '今汐在今州！', baseDraft.target, labels);
  assert.deepEqual(staleSource, { sourceHighlights: null, targetHighlights: null, omittedHighlights: 0 });
  const staleTarget = buildWorkspaceHighlights(baseSnap, false, baseDraft.source, 'Jinhsi in Jinzhou!', labels);
  assert.deepEqual(staleTarget, { sourceHighlights: null, targetHighlights: null, omittedHighlights: 0 });

  // Quick mode always returns [] (even when deferred text lags).
  assert.deepEqual(buildWorkspaceHighlights(baseSnap, true, 'changed', baseDraft.target, labels), {
    sourceHighlights: [],
    targetHighlights: [],
    omittedHighlights: 0,
  });

  // Genuinely empty (matching text, no highlights) returns [], never null.
  const emptySnap = { ...baseSnap, placed: [] };
  assert.deepEqual(buildWorkspaceHighlights(emptySnap, false, baseDraft.source, baseDraft.target, labels), {
    sourceHighlights: [],
    targetHighlights: [],
    omittedHighlights: 0,
  });
});

test('createRawTextMapper and scalarLength match scalarToUtf16/highlightSegments across CRLF, CR, emoji, lone surrogates, and >256-scalar blocks', () => {
  const samples = [
    '',
    'A\r\nB\r\r\nC\nD',
    '😀今汐\r\n\uD800x\uDC00\r声骸😁',
    `${'今汐😀\r\n'.repeat(120)}尾段\r声骸\r\n`,
  ];
  for (const raw of samples) {
    const scalars = Array.from(raw);
    assert.equal(scalarLength(raw), scalars.length);
    const mapper = createRawTextMapper(raw);
    assert.equal(mapper.totalScalars, scalars.length);
    for (let s = 0; s <= scalars.length; s += 1) {
      const refUtf16 = scalars.slice(0, s).join('').length;
      assert.equal(scalarToUtf16(raw, s), refUtf16);
      const refDom = raw.slice(0, refUtf16).replace(/\r\n?/g, '\n').length;
      assert.equal(scalarToRawUtf16(raw, s), refUtf16);
      assert.equal(mapper.scalarToRawUtf16(s), refUtf16);
      assert.equal(scalarToDomUtf16(raw, s), refDom);
      assert.equal(mapper.scalarToDomUtf16(s), refDom);
    }
    assert.equal(mapper.scalarToRawUtf16(-1), null);
    assert.equal(mapper.scalarToRawUtf16(scalars.length + 1), null);
    if (scalars.length >= 4) {
      const start = Math.floor(scalars.length / 2) - 1;
      const end = start + 3;
      const text = scalars.slice(start, end).join('');
      assert.equal(mapper.matchesSpan(start, end, text), highlightSegments(raw, { start, end, text }) !== null);
      assert.equal(mapper.matchesSpan(start, end, `${text}!`), false);
      assert.deepEqual(mapper.locateDomSpan(start, end, text), {
        from: scalarToDomUtf16(raw, start),
        to: scalarToDomUtf16(raw, end),
      });
    }
  }
});

test('every raw and CM6 boundary survives adjacent CRLF and surrogate pairs', () => {
  const raw = '🐉🐉\r\n\r\n今汐\r\ud800x\udc00\n'.repeat(25);
  const normalized = raw.replace(/\r\n?/g, '\n');
  for (let i = 0; i <= raw.length; i++) {
    const prefix = raw.slice(0, i);
    assert.equal(scalarLength(raw, i), Array.from(prefix).length);
    assert.equal(domOffset(raw, i), prefix.replace(/\r\n?/g, '\n').length);
  }
  for (let i = 0; i <= normalized.length; i++) {
    const end = rawOffset(raw, i);
    assert.equal(raw.slice(0, end).replace(/\r\n?/g, '\n'), normalized.slice(0, i));
    assert.notEqual(raw.slice(end - 1, end + 1), '\r\n');
  }
});

test('blank SSE translation runs emit incremental target splices that project cleanly onto CodeMirror from an empty document', async () => {
  const source = '🌙今汐出发。\r\n\r\n长离应战。\r\n\r\n声骸共鸣。';
  const seg1Start = 0;
  const seg1End = Array.from('🌙今汐出发。').length;
  const seg2Start = Array.from('🌙今汐出发。\r\n\r\n').length;
  const seg2End = seg2Start + Array.from('长离应战。').length;
  const seg3Start = Array.from('🌙今汐出发。\r\n\r\n长离应战。\r\n\r\n').length;
  const seg3End = Array.from(source).length;

  const events = [
    `event: start\ndata: ${JSON.stringify({ request_id: 'req-blank-1', direction: 'en', units: 3, remaining: 3 })}\n\n`,
    `event: segment\ndata: ${JSON.stringify({ start: seg1Start, end: seg1End, core_start: seg1Start, core_end: seg1End, text: '🌙Jinhsi departs.', kind: 'llm', dictionary_miss: false })}\n\n`,
    `event: segment\ndata: ${JSON.stringify({ start: seg2Start, end: seg2End, core_start: seg2Start, core_end: seg2End, text: 'Changli answers.', kind: 'llm', dictionary_miss: false })}\n\n`,
    `event: segment\ndata: ${JSON.stringify({ start: seg3Start, end: seg3End, core_start: seg3Start, core_end: seg3End, text: 'Echo resonates.', kind: 'llm', dictionary_miss: false })}\n\n`,
    `event: complete\ndata: ${JSON.stringify({ status: 'done', usage: { model_calls: 1 } })}\n\n`,
  ];

  const encoder = new TextEncoder();
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: ['document-translation-v1'],
    streamPost: async () => new Response(new ReadableStream({
      start(controller) {
        for (const frame of events) controller.enqueue(encoder.encode(frame));
        controller.close();
      },
    }), { status: 200, headers: { 'content-type': 'text/event-stream' } }),
  });

  doc.editText('source', source);
  const writes = [];
  let domDoc = '';
  let priorRaw = '';
  const unsubscribe = doc.subscribe(() => {
    const snap = doc.getSnapshot();
    if (snap.draft.target === priorRaw) return;
    const write = snap.editorWrite;
    assert.ok(write?.edits.target?.length, 'blank SSE segment must emit incremental target splices');
    assert.equal(write.base.target, priorRaw);
    const mapper = createRawTextMapper(write.base.target);
    const changes = [];
    for (const { start, oldEnd, inserted } of changesOf(write.edits.target, snap.draft.target) ?? []) {
      const range = mapper.locateDomSpan(start, oldEnd);
      assert.ok(range, 'splice scalar range must map onto DOM coordinates');
      changes.push({ ...range, insert: normalizeLineBreaks(inserted) });
    }
    assert.equal(changes.length, 1);
    const { from, to, insert } = changes[0];
    assert.ok(from >= 0 && to >= from && to <= domDoc.length);
    const prevLen = domDoc.length;
    domDoc = domDoc.slice(0, from) + insert + domDoc.slice(to);
    assert.equal(domDoc, normalizeLineBreaks(snap.draft.target));
    writes.push({ from, to, prevLen, inserted: insert });
    priorRaw = snap.draft.target;
  });

  await doc.startTranslateRun();
  for (let i = 0; i < 40 && doc.getSnapshot().run.phase !== 'done'; i += 1) {
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  unsubscribe();

  assert.equal(doc.getSnapshot().run.phase, 'done');
  assert.equal(writes.length, 3);
  assert.deepEqual(writes[0], { from: 0, to: 0, prevLen: 0, inserted: '🌙Jinhsi departs.' });
  // Segments 2 and 3 append incrementally at the previous end instead of replacing [0, prevLen].
  assert.equal(writes[1].from, writes[1].prevLen);
  assert.equal(writes[1].to, writes[1].prevLen);
  assert.equal(writes[1].inserted, '\n\nChangli answers.');
  assert.equal(writes[2].from, writes[2].prevLen);
  assert.equal(writes[2].to, writes[2].prevLen);
  assert.equal(writes[2].inserted, '\n\nEcho resonates.');
  assert.equal(domDoc, '🌙Jinhsi departs.\n\nChangli answers.\n\nEcho resonates.');
  doc.dispose();
});

test('one CM6 keystroke skips normalization and diff, while an article still goes to the start', () => {
  const base = '甲\r\n乙\r'.repeat(100_000);
  const next = base + '字';
  const typed = { base, ranges: [{ from: base.length, to: base.length, insert: '字' }] };
  const original = String.prototype.indexOf;
  let scans = 0;
  try {
    String.prototype.indexOf = function (...args) {
      if (this === base || this === next) scans++;
      return original.apply(this, args);
    };
    assert.equal(pastedArticle(base, next, typed), false);
    assert.equal(scans, 0);
  } finally {
    String.prototype.indexOf = original;
  }
  const article = '一段文字。\r\n'.repeat(500);
  assert.equal(pastedArticle(base, article, { base, ranges: [{ from: 0, to: base.length, insert: article }] }), true);
  assert.equal(pastedArticle('', article, typed), true);
  assert.equal(pastedArticle('', article), true);
});
