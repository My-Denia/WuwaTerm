import { memorySlots } from '../lib/tm-segment.ts';
import { projection, planOf, readSlice, sourceChars, summary, targetChars } from '../lib/draft-ownership.ts';

function pairText(controller, s, t, action) {
  const { source, target } = controller.getSnapshot().draft;
  const span = (body, text) => {
    const start = Array.from(body.slice(0, body.indexOf(text))).length;
    return { start, end: start + Array.from(text).length, text };
  };
  assert.equal(controller.recordAlignment(span(source, s), span(target, t), action), true);
}
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { MAX_UNDO, canonicalOf, createWorkbenchController, isRunActive } from '../lib/workbench-controller.ts';
import {
  computeReviewAttention,
  hasNonTypingReviewChange,
  hasPairingOverviewChange,
  pairingOverviewSummary,
  selectDocumentPromptReference,
  selectEditorPaneSnapshot,
  selectTranslateRun,
  selectWorkspaceCore,
  shallowEqual,
  shouldDebouncePairingOverview,
  shouldDebounceReviewAttention,
  shouldImmediateReviewAttention,
  syncSettledSlice,
} from '../lib/workbench-selector.ts';
import { NetworkError } from '../lib/workbench-transport.ts';
import { recordView, segmentInputs } from '../lib/long-review.ts';
import {
  canonicalDigest, makeChoice, sanitizeDuplicateChoices, serializeWorkfile,
} from '../lib/manuscript.js';
import { emptySemantic, issueStatus, semanticSegmentViews } from '../lib/semantic-state.js';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import { admitRequest, chargeCharacters } from '../lib/shared-pool.js';
import { translationNumber } from '../lib/translation-number.ts';
import { matchingSave } from '../lib/workbench-store.ts';
import { makeDraftFile } from '../lib/local-draft.ts';
import { proxyDocumentTranslationRequest } from '../lib/wuwaterm-proxy.js';
import { documentResponse, documentRoute, doneTexts, frame, frames, plan, SSE_HEADERS } from './helpers/document-fake.mjs';
import { createPool, fixtureEnvironment } from './helpers/pool-fixture.mjs';
import { FRESH_MATCHER_REVISION, fixture, freshApiReport } from './fixtures/manuscript.mjs';
import { defaultSemanticResponse, semanticResponse } from './helpers/semantic-fixture.mjs';

/** Load `draft` as a new document through the public replacement path (one protected undo step, fresh semantic state). */
function load(doc, draft) {
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null });
}

/** Types at the end of the translation, as the editors report the keyboard. */
function typeInto(doc, text) {
  for (const insert of text) {
    const base = doc.getSnapshot().draft.target;
    doc.editText('target', base + insert, { typed: { base, ranges: [{ from: base.length, to: base.length, insert }], hand: true } });
  }
}

function makeClock(start = 1_700_000_000_000) {
  let current = start;
  let nextId = 1;
  const timers = new Map();
  return {
    now: () => current,
    setTimeout(fn, ms) {
      const id = nextId++;
      timers.set(id, { id, fn, at: current + Math.max(0, ms), interval: null });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    setInterval(fn, ms) {
      const id = nextId++;
      const step = Math.max(1, ms);
      timers.set(id, { id, fn, at: current + step, interval: step });
      return id;
    },
    clearInterval(id) { timers.delete(id); },
    activeCount() { return timers.size; },
    async advance(ms) {
      const target = current + ms;
      for (;;) {
        const due = [...timers.values()]
          .filter(t => t.at <= target)
          .sort((a, b) => a.at - b.at || a.id - b.id);
        if (!due.length) break;
        const next = due[0];
        current = next.at;
        if (next.interval === null) timers.delete(next.id);
        else next.at += next.interval;
        next.fn();
        await flushMicrotasks();
      }
      current = target;
      await flushMicrotasks();
    },
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function flushMicrotasks(turns = 10) {
  for (let i = 0; i < turns; i += 1) {
    await new Promise(resolve => queueMicrotask(resolve));
  }
}

function jsonResponse(body, status = 200, headers = {}) {
  return {
    response: new Response(JSON.stringify(body), {
      status,
      headers: { 'content-type': 'application/json', ...headers },
    }),
    value: body,
  };
}

function reviewReportFor(body, matcherRevision = FRESH_MATCHER_REVISION) {
  return {
    ...freshApiReport(fixture(body.source, body.target, body.direction).report),
    matcher_revision: matcherRevision,
  };
}

function fileFromText(name, text) {
  const bytes = new TextEncoder().encode(text);
  return {
    name,
    size: bytes.byteLength,
    arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  };
}

async function waitUntil(predicate, limit = 80) {
  for (let i = 0; i < limit; i += 1) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 1));
  }
  assert.fail('condition did not settle in time');
}

test('getSnapshot reference is stable and subscribe notifies only on state changes', () => {
  const clock = makeClock();
  const doc = createWorkbenchController({ clock, onPoolRefresh: () => {} });
  const initial = doc.getSnapshot();
  assert.equal(doc.getSnapshot(), initial);

  let notifications = 0;
  const unsubscribe = doc.subscribe(() => { notifications += 1; });
  doc.setLang('zh'); // unchanged
  assert.equal(notifications, 0);
  assert.equal(doc.getSnapshot(), initial);

  doc.editText('source', '今汐');
  assert.equal(notifications, 1);
  const afterEdit = doc.getSnapshot();
  assert.notEqual(afterEdit, initial);
  assert.equal(afterEdit.draft.source, '今汐');
  assert.equal(doc.getSnapshot(), afterEdit);

  unsubscribe();
  doc.editText('target', 'Jinhsi');
  assert.equal(notifications, 1);
  doc.dispose();
});

test('document review start, abort, stale generation guard, commit, undo and export', async () => {
  const clock = makeClock();
  const calls = [];
  const gate1 = deferred();
  let poolRefreshes = 0;
  const doc = createWorkbenchController({
    clock,
    onPoolRefresh: () => { poolRefreshes += 1; },
    post: async (path, body, options) => {
      calls.push({ path, body, signal: options?.signal, reviewFeatures: options?.reviewFeatures });
      if (calls.length === 1) {
        await gate1.promise;
        return jsonResponse(reviewReportFor(body));
      }
      return jsonResponse(reviewReportFor(body));
    },
  });

  doc.editText('source', '今汐');
  doc.editText('target', 'Jinhsi');
  const firstCheck = doc.check();
  assert.equal(doc.getSnapshot().phase, 'loading');
  assert.equal(doc.getSnapshot().inFlight, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, '/api/reviews');
  assert.equal(calls[0].reviewFeatures, true);
  assert.equal(calls[0].signal.aborted, false);

  // Editing while in flight aborts the first request and bumps generation.
  doc.editText('target', 'Jinhsi updated');
  assert.equal(calls[0].signal.aborted, true);
  assert.equal(doc.getSnapshot().phase, 'idle');
  assert.equal(doc.getSnapshot().inFlight, false);

  // Even if the first transport promise resolves late, it cannot commit to reports.
  gate1.resolve();
  await firstCheck;
  assert.equal(doc.getSnapshot().reports.length, 0);
  assert.equal(doc.getSnapshot().phase, 'idle');

  // Fresh check commits cleanly and updates pool.
  await doc.check();
  const afterCommit = doc.getSnapshot();
  assert.equal(afterCommit.phase, 'success');
  assert.equal(afterCommit.notice, 'checked');
  assert.equal(afterCommit.reports.length, 1);
  assert.equal(afterCommit.reports[0].trusted, true);
  assert.equal(poolRefreshes, 1);

  // Save, exportResult, exportMarkdown and undo work without DOM.
  const saved = doc.save();
  assert.ok(saved);
  assert.equal(saved.filename, 'wuwaterm-manuscript.json');
  assert.equal(doc.getSnapshot().downloadedCanonical, canonicalDigest(saved.content));

  const exported = doc.exportResult();
  assert.equal(exported.filename, 'wuwaterm-result.json');
  assert.equal(JSON.parse(exported.content).report_is_current, true);

  const markdown = doc.exportMarkdown('en');
  assert.equal(markdown.filename, 'wuwaterm-report.md');
  assert.match(markdown.content, /Jinhsi updated/u);

  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi');
  doc.dispose();
});

test('a scoped review follows the original duplicate and never buys a whole pass on its first live basis', async () => {
  const s = '今汐。' + '文'.repeat(1065);
  const t = 'Jinhsi.' + 'x'.repeat(1035);
  for (const action of ['unchanged', 'paste', 'delete', 'neighbour', 'direction', 'semantic']) {
    const answer = deferred();
    let calls = 0;
    const doc = createWorkbenchController({
      initialCapabilities: ['semantic-review-v1'],
      post: async (path, body) => {
        calls++;
        await answer.promise;
        return jsonResponse(path === '/api/reviews' ? reviewReportFor(body) : await defaultSemanticResponse(body));
      },
    });
    const draft = { source: [s, s, s].join('\n\n'), target: [t, t, t].join('\n\n'), direction: 'en', alignments: null };
    load(doc, draft);
    if (action === 'semantic') {
      const snapshot = doc.getSnapshot();
      doc.startSemanticRun(semanticSegmentViews(snapshot.draft, snapshot.semantic, null).items.slice(0, 1));
    } else doc.startTermRun([0]);
    await waitUntil(() => calls === 1);
    function change(side, from, to, insert) {
      const state = doc.getSnapshot();
      const base = state.draft[side];
      doc.editText(side, base.slice(0, from) + insert + base.slice(to), {
        typed: { base, ranges: [{ from, to, insert }], pasted: true },
      });
    }
    if (action === 'paste' || action === 'semantic') {
      change('source', 0, 0, s + '\n\n');
      change('target', 0, 0, t + '\n\n');
    } else if (action === 'delete') {
      change('source', 0, s.length + 2, '');
      change('target', 0, t.length + 2, '');
    } else if (action === 'neighbour') change('source', s.length + 15, s.length + 17, '落下');
    else if (action === 'direction') doc.setDirection('zh');
    answer.resolve();
    await waitUntil(() => doc.getSnapshot().run.phase === 'done');
    const { semantic } = doc.getSnapshot();
    assert.equal(calls, 1, action);
    if (action === 'semantic') {
      assert.deepEqual(semantic.results.map(r => r.region.source.start), [s.length + 2]);
      const checked = () => semanticSegmentViews(doc.getSnapshot().draft, doc.getSnapshot().semantic, null)
        .items.flatMap((v, i) => v.result ? [i] : []);
      const saved = () => JSON.parse(doc.save().content).semantic_history?.at(-1)?.segments.map(r => r.segment_index) ?? [];
      assert.deepEqual(saved(), [1]);
      // A file can predate the ordinal fix. The exact window still identifies
      // this copy. A report for different text stays historical.
      const file = JSON.parse(doc.save().content);
      const previous = file.semantic_history.at(-1).segments[0];
      previous.segment_index = 0;
      const reopen = async () => {
        const bytes = new TextEncoder().encode(JSON.stringify(file));
        const other = createWorkbenchController({ initialMode: 'manuscript' });
        const outcome = await other.importFile({ name: 'draft.json', size: bytes.length, arrayBuffer: async () => bytes.buffer });
        assert.equal(outcome.status, 'imported');
        const { draft, semantic } = other.getSnapshot();
        const imported = semanticSegmentViews(draft, semantic, null).items.flatMap((v, i) => v.result?.imported ? [i] : []);
        other.dispose();
        return imported;
      };
      assert.deepEqual(await reopen(), [1]);
      previous.report.target_revision = '0'.repeat(64);
      assert.deepEqual(await reopen(), []);
      change('source', s.length + 2, s.length + 2, s + '\n\n');
      change('target', t.length + 2, t.length + 2, t + '\n\n');
      assert.deepEqual(checked(), [2]);
      assert.deepEqual(saved(), [2]);
      change('source', 2 * (s.length + 2), 3 * (s.length + 2), '');
      change('target', 2 * (t.length + 2), 3 * (t.length + 2), '');
      assert.deepEqual(checked(), []);
      assert.deepEqual(saved(), []);
    } else {
      const expected = action === 'delete' || action === 'direction' ? [] : [action === 'paste' ? 1 : 0];
      assert.deepEqual(semantic.long.records.filter(r => r.result).map(r => r.index), expected, action);
    }
    doc.dispose();
  }
});

test('reopened v3/v4 manuscript: live-basis probe -> term check -> extend on changed basis -> semantic check -> waiting backoff -> stop/reset', async () => {
  const clock = makeClock(1_700_000_000_000);
  const v3Text = readFileSync(fileURLToPath(new URL('../contracts/manuscript-v3/valid-v3-all-parts.json', import.meta.url)), 'utf8');
  const v4Text = readFileSync(fileURLToPath(new URL('../contracts/manuscript-v4/valid-v4-segment-reason-only.json', import.meta.url)), 'utf8');

  const reviewCalls = [];
  const semanticCalls = [];
  let semanticAttempt = 0;
  let heldSemantic = null;
  let matcherRevision = '9'.repeat(64); // Different from saved v3 basis -> extends run to re-check saved record too!

  const doc = createWorkbenchController({
    clock,
    initialCapabilities: ['semantic-review-v1', 'translation-context-v1'],
    onPoolRefresh: () => {},
    post: async (path, body, options) => {
      if (path === '/api/reviews') {
        reviewCalls.push({ body, signal: options?.signal });
        return jsonResponse(reviewReportFor(body, matcherRevision));
      }
      if (path === '/api/semantic-reviews') {
        semanticAttempt += 1;
        semanticCalls.push({ body, signal: options?.signal, attempt: semanticAttempt });
        if (semanticAttempt === 2) {
          return jsonResponse({ status: 'unavailable', reason: 'shared_pool_busy', retry_after_seconds: 5 }, 429, { 'retry-after': '5' });
        }
        if (heldSemantic && semanticAttempt >= 4) {
          await heldSemantic.promise;
        }
        return jsonResponse(await defaultSemanticResponse(body));
      }
      throw new Error(`unexpected path: ${path}`);
    },
  });

  // 1. Reopen v4 manuscript first to verify v4 import sets basis=null and keeps saved records.
  const v4Outcome = await doc.importFile(fileFromText('v4.json', v4Text));
  assert.equal(v4Outcome.status, 'imported');
  assert.equal(doc.getSnapshot().basis, null);
  assert.equal(doc.getSnapshot().notice, 'imported');
  assert.ok(doc.getSnapshot().semantic.long.records.length > 0);

  // 2. Reopen v3 manuscript (3 segments: 0 pending, 1 saved, 2 stale).
  const v3Outcome = await doc.importFile(fileFromText('v3.json', v3Text));
  assert.equal(v3Outcome.status, 'imported');
  const opened = doc.getSnapshot();
  assert.equal(opened.basis, null);
  assert.equal(recordView(opened.semantic.long, 0, { draft: opened.draft, basis: opened.basis }).state, 'pending');
  assert.equal(recordView(opened.semantic.long, 1, { draft: opened.draft, basis: opened.basis }).state, 'saved');
  assert.equal(recordView(opened.semantic.long, 2, { draft: opened.draft, basis: opened.basis }).state, 'stale');

  // 3. Term check: probe establishes changed live basis -> extends run to include segment 1 too (all 3 checked).
  doc.startTermRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  const afterTerms = doc.getSnapshot();
  assert.equal(afterTerms.basis.matcher_revision, matcherRevision);
  assert.equal(reviewCalls.length, 3);
  assert.deepEqual(
    [0, 1, 2].map(i => recordView(afterTerms.semantic.long, i, { draft: afterTerms.draft, basis: afterTerms.basis }).state),
    ['current', 'current', 'current'],
  );

  // 4. Semantic check: call 1 succeeds, call 2 gets 429 shared_pool_busy (5s wait) -> fake clock ticks & resumes!
  doc.startSemanticRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'waiting');
  const waitingSnap = doc.getSnapshot();
  assert.equal(waitingSnap.run.phase, 'waiting');
  assert.equal(waitingSnap.run.waitUntil, 1_700_000_005_000);
  assert.equal(waitingSnap.now, 1_700_000_000_000);
  assert.equal(semanticCalls.length, 2);
  assert.ok(clock.activeCount() > 0);

  // Advance 2s: countdown ticks `now`, still waiting, no resend yet.
  await clock.advance(2000);
  assert.equal(doc.getSnapshot().run.phase, 'waiting');
  assert.equal(doc.getSnapshot().now, 1_700_000_002_000);
  assert.equal(semanticCalls.length, 2);

  // Hold the 4th semantic call (segment 3) so we can verify stop/reset aborts cleanly.
  heldSemantic = deferred();
  await clock.advance(3000); // reaches waitUntil -> resumes and retries segment 2 (call 3), then starts segment 3 (call 4)
  await waitUntil(() => semanticCalls.length === 4);
  assert.equal(doc.getSnapshot().run.phase, 'running');
  assert.equal(doc.getSnapshot().semantic.results.length, 2);
  assert.equal(semanticCalls[3].signal.aborted, false);

  // Stop/reset aborts the in-flight semantic call and resets run to idle.
  doc.stopRun();
  assert.equal(semanticCalls[3].signal.aborted, true);
  assert.equal(doc.getSnapshot().run.phase, 'idle');
  assert.equal(doc.getSnapshot().run.kind, null);
  assert.equal(clock.activeCount(), 0);

  heldSemantic.resolve();
  await flushMicrotasks();
  assert.equal(doc.getSnapshot().semantic.results.length, 2);
  doc.dispose();
});

test('unchanged delivery is a local approval, survives reopening and never resumes or confirms a different draft', async () => {
  const route = documentRoute(text => text);
  const make = () => createWorkbenchController({ initialMode: 'manuscript', streamPost: route.streamPost });
  const doc = make();
  const line = '他跟着守卫走过潮湿的暗巷。'.repeat(96);
  doc.editText('source', line + '\n\n' + line);
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  const hint = c => projection(c.getSnapshot().draft).info.unchanged;
  assert.equal(hint(doc).index, 0);
  assert.equal(doc.resumableTranslate(), null);
  const shown = doc.getSnapshot().draft;
  doc.recordConfirmedTargetProtection({ reviewDraft: shown });
  assert.equal(hint(doc).index, 1);
  doc.recordConfirmedTargetProtection({ reviewDraft: shown });
  doc.undo();
  assert.equal(hint(doc).index, 0);
  doc.redo();
  const other = make();
  const opened = await other.importFile(fileFromText('check.json', doc.save().content));
  assert.equal(opened.status, 'imported');
  assert.deepEqual(hint(other), hint(doc));
  assert.equal(hint(other).index, 1);
  assert.deepEqual(memorySlots(other.getSnapshot().draft).map(row => row.protected), [true, false]);
  other.recordConfirmedTargetProtection({ reviewDraft: other.getSnapshot().draft });
  assert.equal(hint(other), undefined);
  assert.equal(other.getSnapshot().draft.target, shown.target);
  assert.equal(route.calls.length, 2);
  other.dispose();
  doc.dispose();
});

test('piece translation, pair translation with epoch guard, and clean dispose()', async () => {
  const clock = makeClock(1_700_000_000_000);
  let heldCall = null;
  const route = documentRoute(async text => {
    if (heldCall) {
      const currentGate = heldCall;
      heldCall = null;
      await currentGate.promise;
    }
    return `EN(${text.slice(0, 12)})`;
  });

  const doc = createWorkbenchController({ clock, onPoolRefresh: () => {}, streamPost: route.streamPost });

  // 1. Piece translation over a 2-paragraph blank-target long manuscript (>2000 scalars).
  const p1 = `第一段${'甲'.repeat(1100)}。`;
  const p2 = `第二段${'乙'.repeat(1100)}。`;
  doc.editText('source', `${p1}\n\n${p2}`);
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  assert.equal(route.calls.length, 2);
  assert.equal(route.calls[0].body.done, undefined);
  assert.deepEqual(doneTexts(route.calls[1].body).map(text => text.trim()), [p1]);
  assert.ok(route.calls[1].body.done[0].target.startsWith('EN('));
  assert.equal(doc.getSnapshot().notice, 'sem:translateRunDone');
  assert.ok(doc.getSnapshot().draft.target.includes('\n\n'));

  // One undo returns to the blank target before the generated translation.
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, '');

  // 2. Pair translation succeeds on an untranslated pair, and epoch guard blocks stale writes on replacement.
  load(doc, { source: '她看见三只鸟。', target: '', direction: 'en', alignments: null });
  await doc.translatePair(0);
  assert.equal(doc.getSnapshot().pairTranslating, null);
  assert.equal(doc.getSnapshot().draft.target, 'EN(她看见三只鸟。)');
  assert.equal(doc.getSnapshot().notice, 'sem:translated');

  load(doc, { source: '另一段待译文本。', target: '', direction: 'en', alignments: null });
  const epochBefore = doc.getSnapshot().documentEpoch;
  const pairGate = deferred();
  heldCall = pairGate;
  const sentBefore = route.calls.length;
  const pairPromise = doc.translatePair(0);
  assert.equal(doc.getSnapshot().pairTranslating, 0);
  assert.equal(isRunActive(doc.getSnapshot().run, doc.getSnapshot().pairTranslating), true);
  await waitUntil(() => route.calls.length === sentBefore + 1);

  // Install a brand-new manuscript while pair translation is in flight.
  // The epoch guard drops the late response without mutating the new manuscript.
  load(doc, { source: '新稿件。', target: 'New draft.', direction: 'en', alignments: null });
  assert.equal(doc.getSnapshot().documentEpoch, epochBefore + 1);
  assert.equal(doc.getSnapshot().pairTranslating, null);

  assert.equal(route.calls.at(-1).signal.aborted, true);
  pairGate.resolve();
  await pairPromise;
  assert.equal(doc.getSnapshot().draft.target, 'New draft.');
  assert.equal(doc.getSnapshot().notice, 'imported');

  // 3. Clean dispose() while waiting timer and requests are active: aborts signals, clears timers, silences listeners.
  const reviewGate = deferred();
  const waitClock = makeClock(1_700_000_000_000);
  const disposeSignals = [];
  let callsAfterDispose = 0;
  let disposedFlag = false;
  const doc2 = createWorkbenchController({
    clock: waitClock,
    initialCapabilities: ['semantic-review-v1'],
    onPoolRefresh: () => {},
    post: async (path, body, options) => {
      disposeSignals.push(options?.signal);
      if (path === '/api/reviews') {
        await reviewGate.promise;
        return jsonResponse(reviewReportFor(body));
      }
      if (path === '/api/semantic-reviews') {
        return jsonResponse({ status: 'unavailable', reason: 'shared_pool_busy', retry_after_seconds: 10 }, 429, { 'retry-after': '10' });
      }
      throw new Error(`unexpected ${path}`);
    },
  });
  doc2.subscribe(() => { if (disposedFlag) callsAfterDispose += 1; });
  doc2.editText('source', '今汐。');
  doc2.editText('target', 'Jinhsi.');
  const inFlightCheck = doc2.check();
  doc2.startSemanticRun();
  await waitUntil(() => doc2.getSnapshot().run.phase === 'waiting');
  assert.ok(waitClock.activeCount() > 0);
  assert.equal(disposeSignals[0].aborted, false);

  disposedFlag = true;
  doc2.dispose();
  assert.equal(disposeSignals[0].aborted, true);
  assert.equal(waitClock.activeCount(), 0);

  reviewGate.resolve();
  await inFlightCheck;
  await waitClock.advance(20_000);
  assert.equal(callsAfterDispose, 0);
});

test('React workbench views do not assemble commit/commitLong/reconcile/domain mutations directly', () => {
  const forbidden = [
    /\bcommitLong\s*\(/u,
    /\bdoc\.commit\s*\(/u,
    /\breconcileState\b/u,
    /\bmakeSemanticDecision\b/u,
    /\bapplySemanticSuggestion\b/u,
    /\bupsertDecision\b/u,
    /\bremoveDecision\b/u,
    /\bspliceTargetSpan\b/u,
    /\breviseSegmentTarget\b/u,
    /\breconfirmChoice\b/u,
    /\brestoreHistoryEntry\b/u,
    /\bremoveHistoryEntry\b/u,
    /\bsetFinished\b/u,
    /\binsertParagraphBreak\b/u,
    /\bmergeParagraphs\b/u,
    /\blinesToParagraphs\b/u,
  ];
  const workspaceDir = fileURLToPath(new URL('../app/components/workspace', import.meta.url));
  const workspaceSubmodules = readdirSync(workspaceDir, { withFileTypes: true })
    .filter(entry => entry.isFile() && /\.(ts|tsx)$/u.test(entry.name))
    .map(entry => `app/components/workspace/${entry.name}`)
    .sort();
  assert.ok(workspaceSubmodules.length > 0, 'expected workspace submodules under app/components/workspace');
  const workspaceFiles = [
    'app/components/semantic-workbench.tsx',
    'app/components/document-workspace.tsx',
    ...workspaceSubmodules,
  ];
  for (const name of workspaceFiles) {
    const src = readFileSync(fileURLToPath(new URL(`../${name}`, import.meta.url)), 'utf8');
    for (const pattern of forbidden) {
      assert.equal(pattern.test(src), false, `${name} must not match ${pattern}`);
    }
  }
});

test('re-pairing invalidates a checked passage even if neither editor changed, and undo restores it', async () => {
  const doc = createWorkbenchController({
    initialCapabilities: ['semantic-review-v1'],
    post: async (_, body) => jsonResponse(await semanticResponse(body, [{
      category: 'meaning_shift', source: [0, 2], target: [0, 5], confidence: 'high',
      suggestion: { target: [0, 5], replacement: 'Dawn', term_effect: 'none' },
    }])),
  });
  const target = 'Night.\nMist.';
  load(doc, { source: '黎明。\n晨雾。', target, alignments: null, direction: 'en' });
  doc.startSemanticRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  const placedId = doc.getSnapshot().semantic.placed[0].id;
  assert.ok(doc.confirmOrder(doc.getSnapshot().draft));
  assert.equal(doc.getSnapshot().semantic.placed[0].stale, false);
  for (const action of ['release', 'omit', 'pending', 'align']) {
    pairText(doc, '黎明。', 'Mist.', action);
    assert.equal(doc.getSnapshot().semantic.placed[0].stale, true);
    for (const kind of ['accepted', 'adjusted']) {
      const answer = await doc.applySemanticDecision({ placedId, kind, text: 'Daybreak' });
      assert.equal(answer.applied, false);
    }
    assert.equal(doc.getSnapshot().draft.target, target);
    assert.equal(doc.getSnapshot().semantic.decisions.length, 0);
    doc.undo();
    assert.equal(doc.getSnapshot().semantic.placed[0].stale, false);
  }
  const choices = await Promise.all(['ignored', 'accepted'].map(kind => doc.applySemanticDecision({ placedId, kind })));
  assert.equal(choices.filter(answer => answer.applied).length, 1);
  assert.equal((await doc.applySemanticDecision({ placedId, kind: 'accepted' })).applied, false);
  assert.equal(doc.getSnapshot().semantic.decisions.length, 1);
  doc.dispose();
});

test('semantic decision commands: accept, adjust, ignore, precedent toggle, undo and reconcileState atomicity', async () => {
  const clock = makeClock(1_700_000_000_000);
  const semanticBodies = [];
  const doc = createWorkbenchController({
    clock,
    initialCapabilities: ['semantic-review-v1', 'translation-context-v1'],
    onPoolRefresh: () => {},
    post: async (path, body) => {
      assert.equal(path, '/api/semantic-reviews');
      semanticBodies.push(body);
      return jsonResponse(await semanticResponse(body, [
        {
          category: 'meaning_shift',
          source: [0, 2],
          target: [0, 5],
          confidence: 'high',
          suggestion: { target: [0, 5], replacement: 'Dawn', term_effect: 'none' },
          alternative: 'Daybreak',
        },
        {
          category: 'omission',
          source: [3, 5],
          target: [6, 11],
          confidence: 'low',
          suggestion: null,
        },
      ]));
    },
  });

  doc.editText('source', '黎明 和晨雾。');
  doc.editText('target', 'Night mists.');
  doc.startSemanticRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');

  const initialSnap = doc.getSnapshot();
  assert.equal(initialSnap.semantic.placed.length, 2);
  const [firstPlaced, secondPlaced] = initialSnap.semantic.placed;
  const canonicalBeforeDecision = canonicalOf(
    initialSnap.draft, initialSnap.choices, initialSnap.reports, initialSnap.semantic, initialSnap.basis,
  );

  // 1. Accept with alternative splices target, records decision, tracks lastSemanticAction, keeps notice sem:accepted (1 remaining).
  const acceptOut = await doc.applySemanticDecision({
    placedId: firstPlaced.id,
    kind: 'accepted',
    useAlternative: true,
  });
  assert.equal(acceptOut.applied, true);
  assert.equal(acceptOut.allHandled, false);
  const afterAccept = doc.getSnapshot();
  assert.equal(afterAccept.draft.target, 'Daybreak mists.');
  assert.equal(afterAccept.notice, 'sem:accepted');
  assert.equal(afterAccept.semantic.decisions.length, 1);
  assert.equal(afterAccept.semantic.decisions[0].decision, 'accepted');
  assert.equal(afterAccept.semantic.decisions[0].applied_text, 'Daybreak');
  assert.equal(afterAccept.lastSemanticAction?.placedId, firstPlaced.id);
  assert.equal(doc.canUndoSemanticDecision(firstPlaced.id), true);
  assert.notEqual(
    canonicalOf(afterAccept.draft, afterAccept.choices, afterAccept.reports, afterAccept.semantic, afterAccept.basis),
    canonicalBeforeDecision,
  );

  // If another edit sits on top of the undo stack, direct semantic undo is blocked until that edit is undone.
  doc.editText('target', 'Daybreak mists!');
  assert.equal(doc.canUndoSemanticDecision(firstPlaced.id), false);
  assert.equal(doc.undoSemanticDecision(firstPlaced.id), false);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, 'Daybreak mists.');
  assert.equal(doc.canUndoSemanticDecision(firstPlaced.id), true);

  // Undo the accepted semantic decision atomically restores target, decisions, canonical hash, and clears lastSemanticAction.
  assert.equal(doc.undoSemanticDecision(firstPlaced.id), true);
  const afterUndoAccept = doc.getSnapshot();
  assert.equal(afterUndoAccept.draft.target, 'Night mists.');
  assert.equal(afterUndoAccept.semantic.decisions.length, 0);
  assert.equal(afterUndoAccept.lastSemanticAction, null);
  assert.equal(
    canonicalOf(afterUndoAccept.draft, afterUndoAccept.choices, afterUndoAccept.reports, afterUndoAccept.semantic, afterUndoAccept.basis),
    canonicalBeforeDecision,
  );

  // 2. Invalid adjust (blank) rejects cleanly with sem:needsReconfirm and does not push undo history.
  const historyBeforeInvalid = doc.getSnapshot().history.length;
  const badAdjust = await doc.applySemanticDecision({ placedId: firstPlaced.id, kind: 'adjusted', text: '   ' });
  assert.deepEqual(badAdjust, { applied: false, reason: 'needs_reconfirm' });
  assert.equal(doc.getSnapshot().notice, 'sem:needsReconfirm');
  assert.equal(doc.getSnapshot().history.length, historyBeforeInvalid);

  // Valid adjust updates target text and records adjusted decision.
  const adjustOut = await doc.applySemanticDecision({ placedId: firstPlaced.id, kind: 'adjusted', text: 'Sunrise' });
  assert.equal(adjustOut.applied, true);
  assert.equal(doc.getSnapshot().draft.target, 'Sunrise mists.');
  assert.equal(doc.getSnapshot().semantic.decisions[0].decision, 'adjusted');
  assert.equal(doc.getSnapshot().semantic.decisions[0].applied_text, 'Sunrise');
  assert.equal(doc.undoSemanticDecision(firstPlaced.id), true);
  assert.equal(doc.getSnapshot().draft.target, 'Night mists.');

  // 3. Ignore second issue, then edit unrelated target tail and re-review:
  // the new target revision forces reconcileState to carry the older ignored decision into outcomes!
  const ignoreOut = await doc.applySemanticDecision({ placedId: secondPlaced.id, kind: 'ignored' });
  assert.equal(ignoreOut.applied, true);
  assert.equal(ignoreOut.allHandled, false);
  assert.equal(doc.getSnapshot().notice, 'sem:ignored');

  // Add a second line so the first line remains an identical, unique block for recoverSpan while target_revision changes.
  doc.editText('target', 'Night mists.\nExtra.');
  const beforeRereviewResultId = doc.getSnapshot().semantic.results[0].id;
  doc.startSemanticRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done'
    && doc.getSnapshot().semantic.results[0].id !== beforeRereviewResultId);
  const afterRereview = doc.getSnapshot();
  const rePlacedSecond = afterRereview.semantic.placed.find(p => p.issue.category === 'omission');
  assert.ok(rePlacedSecond);
  await waitUntil(() => doc.getSnapshot().semantic.outcomes.length === 1
    && issueStatus(doc.getSnapshot().semantic, rePlacedSecond).status === 'ignored');
  assert.equal(doc.getSnapshot().semantic.outcomes[0].status, 'carried');
  assert.equal(doc.canUndoSemanticDecision(rePlacedSecond.id), true);

  // Undoing a carried ignored decision removes both decision and carried outcome atomically!
  assert.equal(doc.undoSemanticDecision(rePlacedSecond.id), true);
  assert.equal(doc.getSnapshot().notice, 'sem:undone');
  assert.equal(doc.getSnapshot().semantic.decisions.length, 0);
  assert.equal(doc.getSnapshot().semantic.outcomes.length, 0);
  assert.equal(issueStatus(doc.getSnapshot().semantic, rePlacedSecond).status, 'pending');

  // Global undo restores the carried ignored decision and outcome!
  doc.undo();
  assert.equal(doc.getSnapshot().semantic.decisions.length, 1);
  assert.equal(doc.getSnapshot().semantic.outcomes.length, 1);
  assert.equal(issueStatus(doc.getSnapshot().semantic, rePlacedSecond).status, 'ignored');

  // Accepting the remaining issue now handles all remaining issues -> notice is sem:allHandled.
  const rePlacedFirst = doc.getSnapshot().semantic.placed.find(p => p.issue.category === 'meaning_shift');
  assert.ok(rePlacedFirst);
  const finalAccept = await doc.applySemanticDecision({ placedId: rePlacedFirst.id, kind: 'accepted' });
  assert.equal(finalAccept.applied, true);
  assert.equal(finalAccept.allHandled, true);
  assert.equal(doc.getSnapshot().notice, 'sem:allHandled');
  assert.equal(doc.getSnapshot().draft.target, 'Dawn mists.\nExtra.');

  // 4. Toggle usePrecedents controls snapshot state.
  assert.equal(doc.getSnapshot().usePrecedents, true);
  doc.toggleUsePrecedents();
  assert.equal(doc.getSnapshot().usePrecedents, false);
  doc.toggleUsePrecedents();
  assert.equal(doc.getSnapshot().usePrecedents, true);

  doc.dispose();
});

test('a retranslated segment tells Core which terms the user decided', async () => {
  const route = documentRoute(() => 'Again.');
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  await doc.importFile(fileFromText('v3.json', readFileSync(fileURLToPath(new URL('../contracts/manuscript-v3/valid-v3-all-parts.json', import.meta.url)), 'utf8')));
  await doc.translatePair(2);
  assert.equal(route.calls.length, 0, 'a legacy review window has no write permission');
  assert.ok(doc.confirmOrder(doc.getSnapshot().draft));
  await doc.translatePair(2);
  assert.ok(route.calls[0].body.choices.some(c => c.choice === 'official_pair' && c.rendering));
  assert.ok(route.calls[0].body.choices.some(c => c.choice === 'not_a_term'));
  doc.dispose();
});

test('long-manuscript term occurrence actions, segment finish toggle, reviseSegmentText, history and undo atomicity', async () => {
  const clock = makeClock(1_700_000_000_000);
  const v3Text = readFileSync(fileURLToPath(new URL('../contracts/manuscript-v3/valid-v3-all-parts.json', import.meta.url)), 'utf8');
  const doc = createWorkbenchController({
    clock,
    onPoolRefresh: () => {},
    post: async () => { throw new Error('unexpected network call'); },
  });

  const outcome = await doc.importFile(fileFromText('v3.json', v3Text));
  assert.equal(outcome.status, 'imported');
  const opened = doc.getSnapshot();
  const baseCanonical = canonicalOf(opened.draft, opened.choices, opened.reports, opened.semantic, opened.basis);

  // Segment 1 has 3 findings and 3 choices (including an unconfirmed choice at [16,19] and confirmed ones at [0,3], [6,9]).
  const seg1Record = opened.semantic.long.records[1];
  const finding1 = seg1Record.result.findings[1]; // 示例物 [6,9] with candidates Sample Item, Sample Object
  const candidateObj = finding1.candidates[1]; // Sample Object

  // 1. Adopt candidate on finding1 replaces the existing not_a_term choice at [6,9] and updates canonical hash.
  assert.equal(doc.applyTermOccurrenceAction({
    type: 'adopt',
    segmentIndex: 1,
    finding: finding1,
    candidate: candidateObj,
  }), true);
  const afterAdopt = doc.getSnapshot();
  assert.equal(afterAdopt.notice, 'sem:longChoiceRecorded');
  const adoptedChoice = afterAdopt.semantic.long.records[1].choices.find(c => c.source_span.start === 6 && c.source_span.end === 9);
  assert.equal(adoptedChoice.choice, 'official_pair');
  assert.equal(adoptedChoice.candidate.en, 'Sample Object');
  assert.notEqual(
    canonicalOf(afterAdopt.draft, afterAdopt.choices, afterAdopt.reports, afterAdopt.semantic, afterAdopt.basis),
    baseCanonical,
  );

  // Undo restores exact prior canonical hash and choice state.
  doc.undo();
  const afterUndoAdopt = doc.getSnapshot();
  assert.equal(
    canonicalOf(afterUndoAdopt.draft, afterUndoAdopt.choices, afterUndoAdopt.reports, afterUndoAdopt.semantic, afterUndoAdopt.basis),
    baseCanonical,
  );

  // 2. Mark not_a_term on finding 0 ([0,3]) and clear_choice removes it.
  const finding0 = seg1Record.result.findings[0];
  assert.equal(doc.applyTermOccurrenceAction({
    type: 'not_a_term',
    segmentIndex: 1,
    finding: finding0,
  }), true);
  assert.equal(
    doc.getSnapshot().semantic.long.records[1].choices.find(c => c.source_span.start === 0 && c.source_span.end === 3).choice,
    'not_a_term',
  );
  assert.equal(doc.applyTermOccurrenceAction({
    type: 'clear_choice',
    at: { index: 1, start: 0, end: 3 },
  }), true);
  assert.equal(
    doc.getSnapshot().semantic.long.records[1].choices.find(c => c.source_span.start === 0 && c.source_span.end === 3),
    undefined,
  );
  doc.undo();
  doc.undo();

  // 3. Replace single occurrence in target text; stale span fails without pushing undo.
  const base = segmentInputs(opened.draft).items[1].range.target_start;
  const docTargetSpan = {
    start: base + finding0.target[0],
    end: base + finding0.target[1],
    text: 'Sample Name',
  };
  const historyBeforeStale = doc.getSnapshot().history.length;
  assert.equal(doc.applyTermOccurrenceAction({
    type: 'replace',
    docTarget: { ...docTargetSpan, text: 'Wrong Text' },
    candidate: { ...finding0.candidates[0], en: 'Official Name' },
  }), false);
  assert.equal(doc.getSnapshot().notice, 'sem:longReplaceStale');
  assert.equal(doc.getSnapshot().history.length, historyBeforeStale);

  assert.equal(doc.applyTermOccurrenceAction({
    type: 'replace',
    docTarget: docTargetSpan,
    candidate: { ...finding0.candidates[0], en: 'Official Name' },
  }), true);
  assert.equal(doc.getSnapshot().notice, 'sem:longTargetReplaced');
  assert.ok(doc.getSnapshot().draft.target.includes('Official Name met the Sample Item, and Sample Name returned'));
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, opened.draft.target);

  // 4. Toggle segment finished/unfinished (and verify pending segment 0 without result is a no-op).
  assert.equal(doc.toggleSegmentFinished(0, true), false);
  assert.deepEqual(doc.getSnapshot().semantic.long.progress.completed, [1, 2]);
  assert.equal(doc.toggleSegmentFinished(1), true);
  assert.deepEqual(doc.getSnapshot().semantic.long.progress.completed, [2]);
  assert.equal(doc.toggleSegmentFinished(1, false), false); // already false -> no-op
  assert.equal(doc.toggleSegmentFinished(1, true), true);
  assert.deepEqual(doc.getSnapshot().semantic.long.progress.completed, [1, 2]);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().semantic.long.progress.completed, [2]);
  doc.undo();
  assert.deepEqual(doc.getSnapshot().semantic.long.progress.completed, [1, 2]);

  // 5. Revise segment target text with validation and undo atomicity.
  const seg0Base = doc.segmentTargetCore(0);
  assert.ok(seg0Base && seg0Base.startsWith('The Sample Place was quiet.'));
  const noopRevise = doc.reviseSegmentText(0, seg0Base, seg0Base);
  assert.deepEqual(noopRevise, { applied: false, error: 'noop' });
  const badRevise = doc.reviseSegmentText(0, 'wrong base', 'Updated');
  assert.deepEqual(badRevise, { applied: false, error: 'core_mismatch' });
  assert.equal(doc.getSnapshot().notice, 'sem:longReviseInvalid');

  const revisedCore = seg0Base.replace('The Sample Place was quiet.', 'The Sample Place stood quiet.');
  assert.deepEqual(doc.reviseSegmentText(0, seg0Base, revisedCore), { applied: true });
  assert.equal(doc.getSnapshot().notice, 'sem:longSegmentRevised');
  assert.equal(doc.segmentTargetCore(0), revisedCore);
  doc.undo();
  assert.equal(doc.segmentTargetCore(0), seg0Base);

  // 6. Remove history entry, and restore + reconfirm a history entry after round-tripping through short mode.
  assert.equal(doc.getSnapshot().semantic.long.history.length, 1);
  assert.equal(doc.removeTermHistoryEntry(0), true);
  assert.equal(doc.getSnapshot().semantic.long.history.length, 0);
  doc.undo();
  assert.equal(doc.getSnapshot().semantic.long.history.length, 1);

  // Import a v3 file with an unconfirmed choice matching finding 0 in segment 1 and a restorable history entry for segment 2.
  const customV3 = JSON.parse(v3Text);
  customV3.segments[1].choices[0].confirmed = false;
  customV3.segment_choice_history.push({
    source_hash: customV3.segments[2].source_hash,
    source_span: customV3.segments[2].choices[0].source_span,
    choice: customV3.segments[2].choices[0].choice,
    candidate: customV3.segments[2].choices[0].candidate,
    offered: [],
  });
  customV3.segments[2].choices = [];
  const customOutcome = await doc.importFile(fileFromText('v3-reconfirm.json', JSON.stringify(customV3)));
  assert.equal(customOutcome.status, 'imported');
  assert.equal(doc.getSnapshot().semantic.long.records[1].choices[0].confirmed, false);
  assert.equal(doc.applyTermOccurrenceAction({ type: 'reconfirm', at: { index: 1, start: 0, end: 3 } }), true);
  assert.equal(doc.getSnapshot().notice, 'sem:longChoiceRecorded');
  assert.equal(doc.getSnapshot().semantic.long.records[1].choices[0].confirmed, true);

  assert.equal(doc.getSnapshot().semantic.long.records[2].choices.length, 0);
  assert.equal(doc.restoreTermHistoryEntry(1), true);
  assert.equal(doc.getSnapshot().semantic.long.records[2].choices.length, 1);
  assert.equal(doc.getSnapshot().semantic.long.records[2].choices[0].confirmed, false);
  doc.undo();
  assert.equal(doc.getSnapshot().semantic.long.records[2].choices.length, 0);

  doc.dispose();
});

test('manual paragraph repair commands and document-level target revision / choice confirmation', async () => {
  const clock = makeClock(1_700_000_000_000);
  const doc = createWorkbenchController({
    clock,
    onPoolRefresh: () => {},
    post: async (path, body) => {
      assert.equal(path, '/api/reviews');
      return jsonResponse(reviewReportFor(body));
    },
  });

  // 1. Manual split, merge, and convertLinesToParagraphs with single-step undo.
  doc.editText('source', '第一句。第二句。\n第三句。');
  doc.editText('target', 'First. Second.\nThird.');
  assert.equal(doc.convertLinesToParagraphs(), true);
  assert.equal(doc.getSnapshot().notice, 'sem:lines');
  assert.equal(doc.getSnapshot().draft.source, '第一句。第二句。\n\n第三句。');
  assert.equal(doc.getSnapshot().draft.target, 'First. Second.\n\nThird.');

  assert.equal(doc.splitParagraphs([
    { side: 'source', offset: 4 },
    { side: 'target', offset: 6 },
  ]), true);
  assert.equal(doc.getSnapshot().notice, 'sem:split');
  assert.equal(doc.getSnapshot().draft.source, '第一句。\n\n第二句。\n\n第三句。');
  assert.equal(doc.getSnapshot().draft.target, 'First.\n\nSecond.\n\nThird.');

  // Single undo reverts both paired cuts atomically.
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '第一句。第二句。\n\n第三句。');
  assert.equal(doc.getSnapshot().draft.target, 'First. Second.\n\nThird.');

  assert.equal(doc.mergeParagraphsAt('target', 14, 16), true);
  assert.equal(doc.getSnapshot().notice, 'sem:merged');
  assert.equal(doc.getSnapshot().draft.target, 'First. Second. Third.');

  // 2. Document-level target revision and choice confirmation.
  load(doc, { source: '今汐在今州。', target: 'Someone is in Jinzhou.', direction: 'en', alignments: null });
  await doc.check();
  const snap = doc.getSnapshot();
  const latest = snap.reports.at(-1);
  const missingTargetFinding = latest.report.findings.find(f => f.source_span.text === '今汐' && f.target_span === null);
  assert.ok(missingTargetFinding);
  const candidate = missingTargetFinding.candidates[0];
  assert.equal(doc.isRevisionEligible(missingTargetFinding, candidate), true);

  // Stale generation rejects with revisionStale notice.
  const staleResult = doc.applyTargetRevision({
    snapshot: latest,
    generation: snap.generation - 1,
    draft: snap.draft,
    choices: snap.choices,
    imported: snap.imported,
    finding: missingTargetFinding,
    candidate,
    fragment: 'Someone',
    selected: { start: 0, end: 7, text: 'Someone' },
  });
  assert.deepEqual(staleResult, { status: 'stale' });
  assert.equal(doc.getSnapshot().notice, 'revisionStale');

  // Fresh revision applies cleanly and updates target text.
  const appliedResult = doc.applyTargetRevision({
    snapshot: latest,
    generation: snap.generation,
    draft: snap.draft,
    choices: snap.choices,
    imported: snap.imported,
    finding: missingTargetFinding,
    candidate,
    fragment: 'Someone',
    selected: { start: 0, end: 7, text: 'Someone' },
  });
  assert.equal(appliedResult.status, 'applied');
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi is in Jinzhou.');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, 'Someone is in Jinzhou.');

  // Imported choice confirmation via controller.
  doc.choose(missingTargetFinding, candidate);
  const saved = doc.save();
  assert.ok(saved);
  const reopened = await doc.importFile(fileFromText('reopened.json', saved.content));
  assert.equal(reopened.status, 'needs_confirm_workfile');
  doc.replaceWithWorkfile(reopened.pendingWorkfile);
  await doc.check(false);
  assert.equal(doc.canConfirmChoice(0), true);
  assert.equal(doc.confirmChoice(0), true);
  assert.equal(doc.getSnapshot().notice, 'choiceStaged');

  doc.dispose();
});

test('localized target edits, reopened batch resume, ready retranslate and undo preserve explicit alignments', async () => {
  const clock = makeClock();
  let again = '';
  const route = documentRoute(text => `[${text.slice(0, 6)}]${again}`);
  const doc = createWorkbenchController({
    clock,
    onPoolRefresh: () => {},
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION, 'review-v2'],
    streamPost: route.streamPost,
    post: async (path, body) => {
      if (path === '/api/semantic-reviews') {
        return jsonResponse(await semanticResponse(body, [
          {
            category: 'meaning_shift',
            source: [0, 2],
            target: [0, 5],
            confidence: 'high',
            suggestion: { target: [0, 5], replacement: 'Dawn!', term_effect: 'none' },
          },
        ]));
      }
      if (path === '/api/reviews') {
        return jsonResponse(reviewReportFor(body));
      }
      throw new Error(`unexpected path ${path}`);
    },
  });

  // 1. Reopened explicit untranslated manuscript: batch resume fills regions & keeps alignments, 1 undo reverts all.
  const p1 = `甲一。${'文'.repeat(980)}`;
  const p2 = `甲二。${'文'.repeat(980)}`;
  const p3 = `甲三。${'文'.repeat(980)}`;
  const src3 = `${p1}\n\n${p2}\n\n${p3}`;
  const t1Init = `Alpha one.${'x'.repeat(980)}`;
  const s1End = Array.from(p1).length;
  const s2Start = s1End + 2;
  const s2End = s2Start + Array.from(p2).length;
  const s3Start = s2End + 2;
  const s3End = s3Start + Array.from(p3).length;
  const resumedFile = serializeWorkfile({
    source: src3,
    target: t1Init,
    direction: 'en',
    alignments: [
      { source: { start: 0, end: s1End, text: p1 }, target: { start: 0, end: Array.from(t1Init).length, text: t1Init } },
      { source: { start: s2Start, end: s2End, text: p2 }, target: null },
      { source: { start: s3Start, end: s3End, text: p3 }, target: null },
    ],
    choices: [],
    history: [],
  });
  await doc.importFile(fileFromText('resume.json', resumedFile));
  assert.equal(doc.resumableTranslate(), 'known');
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  assert.equal(route.calls.length, 2);
  const afterBatch = doc.getSnapshot().draft;
  assert.equal(afterBatch.target, `${t1Init}\n\n[甲二。文文文]\n\n[甲三。文文文]`);
  assert.equal(memorySlots(afterBatch).length, 3);
  assert.equal(memorySlots(afterBatch)[0].targetSpan?.text, t1Init);
  assert.equal(memorySlots(afterBatch)[1].targetSpan?.text, '[甲二。文文文]');
  assert.equal(memorySlots(afterBatch)[2].targetSpan?.text, '[甲三。文文文]');

  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, t1Init);
  assert.equal(memorySlots(doc.getSnapshot().draft)[1].targetSpan, null);

  // Re-run batch then test single-segment retranslate of ready pair 0 + Undo.
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  await doc.translatePair(0);
  const afterRetrans = doc.getSnapshot().draft;
  assert.equal(doc.getSnapshot().notice, 'sem:retranslated');
  assert.equal(afterRetrans.target, '[甲一。文文文]\n\n[甲二。文文文]\n\n[甲三。文文文]');
  assert.equal(memorySlots(afterRetrans)[0].targetSpan?.text, '[甲一。文文文]');
  assert.equal(memorySlots(afterRetrans)[1].targetSpan?.text, '[甲二。文文文]');
  assert.equal(memorySlots(afterRetrans)[2].targetSpan?.text, '[甲三。文文文]');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, `${t1Init}\n\n[甲二。文文文]\n\n[甲三。文文文]`);
  assert.equal(memorySlots(doc.getSnapshot().draft)[0].targetSpan?.text, t1Init);

  // A segment translated again reads differently: it stays the model's, in the next request too.
  again = ' again';
  await doc.translatePair(1);
  doc.editText('source', `${doc.getSnapshot().draft.source}\n\n甲四。`);
  route.calls.length = 0;
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  assert.ok(route.calls[0].body.done.some(item => item.target.endsWith('again')));
  assert.equal(route.calls[0].body.done.find(item => item.target.endsWith('again')).origin, 'machine');
  again = '';

  // 2. Fewer paragraphs in the translation than in the source: which are missing is asked, however short the manuscript,
  // and nothing is sent before it is answered. Undone, the answer can be given again.
  load(doc, { source: '第一段。\n\n第二段。', target: '已有译文', direction: 'en', alignments: null });
  assert.equal(doc.resumableTranslate(), null);
  assert.equal(doc.retranslationNeedsConfirm(), true, 'nothing says a machine wrote it');
  for (const [linked, sent] of [['第二段。', '第一段。'], ['第一段。', '第二段。']]) {
    route.calls.length = 0;
    await doc.startTranslateRun();
    assert.equal(route.calls.length, 0);
    pairText(doc, linked, '已有译文');
    await doc.startTranslateRun();
    await waitUntil(() => doc.getSnapshot().run.phase === 'done');
    assert.deepEqual(route.calls.map(call => plan(call.body).text), [sent]);
    for (let step = 0; step < 3 && !planOf(doc.getSnapshot().draft).unresolved.length; step++) doc.undo();
    assert.equal(doc.getSnapshot().draft.target, '已有译文');
    assert.ok(planOf(doc.getSnapshot().draft).unresolved.length);
  }

  // A released pair cannot silently inherit another occurrence or lose
  // its target. An explicit undo restores the prior pending range.
  const three = '甲地。\n\n乙地。\n\n丙地。';
  const two = 'One.\n\nThree.';
  const rows = [
    { source: { start: 0, end: 3, text: '甲地。' }, target: { start: 0, end: 4, text: 'One.' } },
    { source: { start: 10, end: 13, text: '丙地。' }, target: { start: 6, end: 12, text: 'Three.' } },
  ];
  load(doc, { source: three, target: two, direction: 'en', alignments: rows });
  assert.equal(doc.resumableTranslate(), 'known');
  assert.ok(doc.recordAlignment(rows[1].source, null, 'release'));
  assert.equal(doc.getSnapshot().draft.target, two);
  assert.equal(memorySlots(doc.getSnapshot().draft)[2].targetSpan, null);
  doc.undo();
  assert.equal(doc.resumableTranslate(), 'known');
  route.calls.length = 0;
  await doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  assert.deepEqual(route.calls.map(call => plan(call.body).text), ['乙地。']);
  route.calls.length = 0;
  // What is left is more than one unit holds.
  const long = paragraph => `${paragraph}${'文'.repeat(120)}`;
  load(doc, { source: [p1, long(p2), long(p3)].join('\n\n'), target: 'Prefix one.', direction: 'en', alignments: null });
  assert.equal(doc.resumableTranslate(), null);
  pairText(doc, p1, 'Prefix one.');
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  assert.deepEqual(route.calls.map(call => plan(call.body).text), [long(p2), long(p3)]);
  assert.deepEqual(route.calls.map(call => call.body.done.map(item => item.target)),
    [['Prefix one.'], ['Prefix one.', '[甲二。文文文]']]);
  assert.equal(doc.getSnapshot().draft.target, 'Prefix one.\n\n[甲二。文文文]\n\n[甲三。文文文]');

  // 3. Localized semantic decision, reviseSegmentText, term occurrence replace, and applyTargetRevision preserve shifted alignments.
  const sA = `今汐在今州。${'文'.repeat(980)}`;
  const sB = `声骸。${'文'.repeat(980)}`;
  const tA = `Night is in Jinzhou.${'x'.repeat(980)}`;
  const tB = `Echo.${'x'.repeat(980)}`;
  const tBOrigStart = Array.from(tA).length + 2;
  load(doc, {
    source: `${sA}\n\n${sB}`,
    target: `${tA}\n\n${tB}`,
    direction: 'en',
    alignments: [
      { source: { start: 0, end: Array.from(sA).length, text: sA }, target: { start: 0, end: Array.from(tA).length, text: tA } },
      {
        source: { start: Array.from(sA).length + 2, end: Array.from(sA).length + 2 + Array.from(sB).length, text: sB },
        target: { start: tBOrigStart, end: tBOrigStart + Array.from(tB).length, text: tB },
      },
    ],
  });
  doc.startSemanticRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  const placedId = doc.getSnapshot().semantic.placed[0].id;
  await doc.applySemanticDecision({ placedId, kind: 'accepted' });
  const tADawn = `Dawn! is in Jinzhou.${'x'.repeat(980)}`;
  assert.equal(doc.getSnapshot().draft.target, `${tADawn}\n\n${tB}`);
  assert.equal(memorySlots(doc.getSnapshot().draft)[0].targetSpan?.text, tADawn);
  assert.equal(memorySlots(doc.getSnapshot().draft)[1].targetSpan?.text, tB);

  doc.reviseSegmentText(0, tADawn, tA);
  assert.equal(memorySlots(doc.getSnapshot().draft)[0].targetSpan?.text, tA);
  assert.equal(memorySlots(doc.getSnapshot().draft)[1].targetSpan?.text, tB);
  assert.equal(memorySlots(doc.getSnapshot().draft)[1].targetSpan?.start, tBOrigStart);

  doc.startTermRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  const jinhsiFinding = fixture(sA, tA, 'en').report.findings[0].candidates[0];
  assert.equal(doc.applyTermOccurrenceAction({
    type: 'replace',
    segmentIndex: 0,
    docTarget: { start: 0, end: 5, text: 'Night' },
    candidate: jinhsiFinding,
  }), true);
  const tAJinhsi = `Jinhsi is in Jinzhou.${'x'.repeat(980)}`;
  assert.equal(doc.getSnapshot().draft.target, `${tAJinhsi}\n\n${tB}`);
  assert.equal(memorySlots(doc.getSnapshot().draft)[0].targetSpan?.text, tAJinhsi);
  assert.equal(memorySlots(doc.getSnapshot().draft)[1].targetSpan?.text, tB);
  assert.equal(memorySlots(doc.getSnapshot().draft)[1].targetSpan?.start, tBOrigStart + 1);

  // Short-doc applyTargetRevision preserves explicit alignments too.
  load(doc, {
    source: '今汐在今州。',
    target: 'Someone is in Jinzhou.',
    direction: 'en',
    alignments: [{ source: { start: 0, end: 6, text: '今汐在今州。' }, target: { start: 0, end: 22, text: 'Someone is in Jinzhou.' } }],
  });
  await doc.check();
  const revSnap = doc.getSnapshot();
  const revReport = revSnap.reports.at(-1);
  const revFinding = revReport.report.findings.find(f => f.source_span.text === '今汐' && f.target_span === null);
  const revOut = doc.applyTargetRevision({
    snapshot: revReport,
    generation: revSnap.generation,
    draft: revSnap.draft,
    choices: revSnap.choices,
    imported: revSnap.imported,
    finding: revFinding,
    candidate: revFinding.candidates[0],
    fragment: 'Someone',
    selected: { start: 0, end: 7, text: 'Someone' },
  });
  assert.equal(revOut.status, 'applied');
  assert.equal(memorySlots(doc.getSnapshot().draft)[0].targetSpan?.text, 'Jinhsi is in Jinzhou.');

  // replaceTerm preserves explicit alignments cleanly.
  await doc.check();
  const repSnap = doc.getSnapshot();
  const repFinding = repSnap.reports.at(-1).report.findings.find(f => f.source_span.text === '今汐' && f.target_span);
  assert.ok(repFinding);
  doc.replaceTerm(repFinding, { ...repFinding.candidates[0], en: 'Jinhsi!' });
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi! is in Jinzhou.');
  assert.equal(memorySlots(doc.getSnapshot().draft)[0].targetSpan?.text, 'Jinhsi! is in Jinzhou.');

  // One merged response owns a single range. It makes no claim about internal boundaries.
  load(doc, {
    source: '甲一。\n\n甲二。',
    target: 'One.\n\nTwo.',
    direction: 'en',
    alignments: [
      { source: { start: 0, end: 3, text: '甲一。' }, target: { start: 0, end: 4, text: 'One.' } },
      { source: { start: 5, end: 8, text: '甲二。' }, target: { start: 6, end: 10, text: 'Two.' } },
    ],
  });
  await doc.translatePair(0);
  const final = doc.getSnapshot().draft;
  assert.deepEqual(memorySlots(final).map(r => [r.sourceText, r.targetText]), [[final.source, final.target]]);
  assert.equal(doc.getSnapshot().notice, 'sem:retranslated');

  doc.dispose();
});

test('workfile import guard protects unsaved edits, coalesces typing undo, keeps eviction-immune checkpoint, and resolves duplicate save conflicts', async () => {
  const clock = makeClock(1_700_000_000_000);
  const doc = createWorkbenchController({ clock, onPoolRefresh: () => {} });

  // 1. JSON import over unsaved edits after save requires confirmation and keeps edits intact until confirmed.
  const sourceDraft = 'alpha\nbeta\ngamma\ndelta\nepsilon\nzeta';
  doc.editText('source', sourceDraft);
  doc.editText('target', 'initial target');
  const saved = doc.save();
  assert.ok(saved);
  doc.editText('target', 'initial target + unsaved edit');

  const gatedOutcome = await doc.importFile(fileFromText('saved.json', saved.content));
  assert.equal(gatedOutcome.status, 'needs_confirm_workfile');
  assert.equal(doc.getSnapshot().draft.target, 'initial target + unsaved edit');

  doc.replaceWithWorkfile(gatedOutcome.pendingWorkfile);
  assert.equal(doc.getSnapshot().draft.target, 'initial target');
  assert.ok(doc.getSnapshot().documentCheckpoint);

  // 2. Typing 25 sequential characters after import coalesces into 1 typing undo transaction: 2 undos reach pre-import draft.
  const beforeTypingCount = doc.getSnapshot().history.length;
  for (let i = 1; i <= 25; i++) {
    doc.editText('target', `initial target${'!'.repeat(i)}`);
  }
  assert.equal(doc.getSnapshot().history.length, beforeTypingCount + 1);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, 'initial target');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, 'initial target + unsaved edit');

  // 3. Even if >MAX_UNDO separate typing transactions evict the replace record from history, documentCheckpoint restores pre-import work.
  const confirmOutcome = await doc.importFile(fileFromText('saved.json', saved.content));
  assert.equal(confirmOutcome.status, 'needs_confirm_workfile');
  doc.replaceWithWorkfile(confirmOutcome.pendingWorkfile);
  for (let i = 1; i <= MAX_UNDO + 10; i++) {
    await clock.advance(2000);
    doc.editText('target', `burst-${i}`);
  }
  assert.equal(doc.getSnapshot().history.length, MAX_UNDO);
  assert.equal(doc.getSnapshot().history.some(u => u.kind === 'replace'), false);
  assert.ok(doc.getSnapshot().documentCheckpoint);
  assert.equal(doc.restoreDocumentCheckpoint(), true);
  assert.equal(doc.getSnapshot().draft.target, 'initial target + unsaved edit');
  assert.equal(doc.getSnapshot().notice, 'restoredCheckpoint');

  // 4. Duplicate-choice save failure sets saveConflict and the combined action clears choices only on success.
  const f1 = fixture('beta', '译文');
  const s1 = 'alpha\nbeta';
  const collidingA = makeChoice({
    source: 'alpha\nbeta\none',
    direction: 'en',
    alignments: null,
    report: { ...f1.report, findings: [{ ...f1.report.findings[0], source_span: { start: 6, end: 10, text: 'beta' }, id: '6:10:beta' }] },
    finding: { ...f1.report.findings[0], source_span: { start: 6, end: 10, text: 'beta' }, id: '6:10:beta' },
    candidate: null,
  });
  const collidingB = makeChoice({
    source: 'alpha\nbeta\ntwo',
    direction: 'en',
    alignments: null,
    report: { ...f1.report, findings: [{ ...f1.report.findings[0], source_span: { start: 6, end: 10, text: 'beta' }, id: '6:10:beta' }] },
    finding: { ...f1.report.findings[0], source_span: { start: 6, end: 10, text: 'beta' }, id: '6:10:beta' },
    candidate: null,
  });
  const docConflict = createWorkbenchController({ clock, onPoolRefresh: () => {} });
  load(docConflict, { source: s1, target: '阿尔法', direction: 'en', alignments: null });
  docConflict['setState']({ choices: [collidingA, collidingB] });
  assert.equal(docConflict.save(), null);
  assert.equal(docConflict.getSnapshot().error?.code, 'workfile_duplicate_choices');
  assert.equal(docConflict.getSnapshot().error?.saveConflict, true);

  const sanitized = sanitizeDuplicateChoices({ source: s1, direction: 'en', choices: [collidingA, collidingB] });
  assert.equal(sanitized.dropped, 2);

  const prose = docConflict.exportProseTxt();
  assert.equal(prose.filename, 'wuwaterm-prose.txt');
  assert.equal(prose.content, `${s1}\n\n---\n\n阿尔法`);

  const beforeGen = docConflict.getSnapshot().generation;
  docConflict['setState']({ phase: 'loading', translating: true, inFlight: true });
  const beforeFailure = docConflict.getSnapshot();
  assert.equal(docConflict.save({ resolveConflicts: true, download() { throw new Error('no file'); } }), null);
  const failed = docConflict.getSnapshot();
  for (const key of ['choices', 'semantic', 'history', 'generation', 'phase', 'translating', 'inFlight', 'downloadedCanonical']) {
    assert.equal(failed[key], beforeFailure[key], key);
  }
  assert.equal(failed.notice, null);
  assert.equal(failed.error?.code, 'saveFailed');
  assert.equal(failed.error?.saveConflict, true);
  const resolvedSave = docConflict.save({ resolveConflicts: true });
  assert.ok(resolvedSave);
  const afterSnap = docConflict.getSnapshot();
  assert.equal(afterSnap.choices.length, 0);
  assert.equal(afterSnap.draft.source, s1);
  assert.equal(afterSnap.notice, 'resolvedConflictsSaved');
  assert.equal(afterSnap.generation, beforeGen + 1);
  assert.equal(afterSnap.phase, 'idle');
  assert.equal(afterSnap.translating, false);
  assert.equal(afterSnap.inFlight, false);

  docConflict.undo();
  assert.equal(docConflict.getSnapshot().choices.length, 2);
  docConflict.dispose();
  doc.dispose();
});

test('local edits remap the source identities and clearing their targets leaves them pending', () => {
  const doc = createWorkbenchController({});
  function pairBoth() {
    doc.editText('source', 'Alpha Beta');
    doc.editText('target', '甲 乙');
    pairText(doc, 'Alpha', '甲');
    pairText(doc, 'Beta', '乙');
  }
  pairBoth();

  const units = () => memorySlots(doc.getSnapshot().draft);
  const ids = units().map(u => u.id);
  doc.editText('source', '00 Alpha Beta');
  assert.equal(units().at(-1).id, ids[1]);
  assert.equal(units().at(-1).targetText, '乙');
  const before = units().map(u => u.id);
  doc.editText('target', '');
  assert.deepEqual(units().map(u => u.id), before);
  assert.ok(units().every(u => u.targetSpan === null));

  // R4: clearing a single-span confirmed translation keeps the source anchor.
  doc.editText('source', '今汐。');
  doc.editText('target', 'Jinhsi.');
  pairText(doc, '今汐。', 'Jinhsi.');
  doc.editText('target', '');
  assert.deepEqual(units().map(u => [u.sourceText, u.targetSpan]), [['今汐。', null]]);

  // R3: deleting the only aligned source text invalidates the only entry, so every alignment is lost.
  doc.editText('source', '');
  assert.deepEqual(units(), []);

  pairBoth();
  // R4: deleting the first target span in full keeps it as untranslated and shifts the second.
  doc.editText('target', ' 乙');
  assert.deepEqual(units().map(u => [u.sourceText, u.targetText]), [['Alpha', ''], ['Beta', '乙']]);
  assert.equal(units()[1].targetSpan.start, 1);
  // R3: an edit across the Alpha/Beta source boundary invalidates both crossed entries only; nothing else is left here.
  doc.undo();
  doc.editText('source', 'AlphXeta');
  assert.ok(units().every(u => !u.targetSpan));
  assert.ok(planOf(doc.getSnapshot().draft).unresolved.length);
  doc.dispose();
});

test('subscribeSelector notifies only when the selected slice changes under isEqual', () => {
  const doc = createWorkbenchController({ clock: makeClock(), onPoolRefresh: () => {}, fetchCapabilities: async () => [] });
  let modeCalls = 0;
  let draftCalls = 0;
  const unsubMode = doc.subscribeSelector(
    s => ({ mode: s.workspaceMode, pick: s.draft.direction }),
    () => { modeCalls += 1; },
    (a, b) => a.mode === b.mode && a.pick === b.pick,
  );
  const unsubDraft = doc.subscribeSelector(
    s => s.draft.source,
    () => { draftCalls += 1; },
  );

  doc.editText('source', '今汐。');
  doc.editText('source', '今汐和声骸。');
  assert.equal(draftCalls, 2);
  assert.equal(modeCalls, 0, 'unrelated draft edits must not notify mode selector');

  doc.setWorkspaceMode('manuscript');
  assert.equal(modeCalls, 1);
  assert.equal(draftCalls, 2, 'mode switch must not notify draft.source selector');

  unsubMode();
  unsubDraft();
  doc.editText('source', '已退订');
  assert.equal(draftCalls, 2);
  doc.dispose();
});

// A manuscript of two pieces over the real Site proxy and shared pool, with Core stubbed behind the document route.
// `spent` uses up that many full-size translations of today's pool first; `refused` is Core's answer to the first send;
// `stream` is the body Core answers with; `site` stands in for the Site's route as the browser reaches it.
const PIECES = [`第一段${'甲'.repeat(1100)}。`, `第二段${'乙'.repeat(1100)}。`];

async function manuscript({ spent = 0, refused, stream, site } = {}) {
  const DB = createPool();
  const environment = fixtureEnvironment(DB);
  for (let i = 0; i < spent; i += 1) {
    assert.ok((await admitRequest(environment, 'translations', 2000)).ok);
    assert.ok((await chargeCharacters(environment, 2000)).ok);
    DB.advance(60);
  }
  const clock = makeClock();
  const sent = [];
  let refusal = refused;
  const fetchImpl = async (url, init) => {
    const respond = (body, status = 200, headers = {}) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json', ...headers } });
    if (url.pathname.endsWith('v1/capabilities')) return respond({ api_version: 'v1', capabilities: [CAPABILITY_DOCUMENT_TRANSLATION], request_id: 'caps' });
    const body = JSON.parse(init.body);
    sent.push(body);
    const id = `req-${sent.length}`;
    if (stream) return new Response(stream(id, body), { headers: SSE_HEADERS });
    const error = refusal;
    refusal = undefined;
    // Core refuses before the stream opens, or, once it has, with an `error` event.
    if (error && !error.inStream) return respond({ error: { code: error.code, message: 'no' }, request_id: id }, error.status, error.headers);
    if (error) {
      return new Response(frames(body, '', { requestId: id })[0]
        + frame('error', { request_id: id, code: error.code, message: 'no', retryable: true, usage: { model_calls: 0 } }), { headers: SSE_HEADERS });
    }
    return documentResponse(body, text => `EN ${text.slice(0, 3)}`, { requestId: id });
  };
  const doc = createWorkbenchController({
    clock,
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    onPoolRefresh: () => {},
    streamPost: site ?? (async (_path, input, options) => proxyDocumentTranslationRequest({ environment, input, run: options?.run, fetchImpl, signal: options?.signal })),
  });
  return { doc, DB, clock, sent, environment, fetchImpl };
}

test('a manuscript run is charged, paced and refused through the Site proxy', async () => {
  const run = async scenario => {
    const { doc, DB, clock, sent } = await manuscript(scenario);
    doc.editText('source', PIECES.join('\n\n'));
    doc.startTranslateRun();
    const log = [];
    for (let step = 0; step < 3; step += 1) {
      await waitUntil(() => !['idle', 'running'].includes(doc.getSnapshot().run.phase), 2000);
      const { phase, stopCode, stopRequestId, stopRetryAfter, waitUntil: until } = doc.getSnapshot().run;
      log.push({ phase, stopCode, stopRequestId, stopRetryAfter, waitFor: until && until - clock.now(), pool: DB.row(), target: doc.getSnapshot().draft.target });
      if (phase === 'done') break;
      DB.advance(60);
      if (phase === 'waiting') await clock.advance(60_000);
      else doc.resumeRun();
    }
    doc.dispose();
    DB.close();
    return { log, sent };
  };
  // Multi-unit stream translates all units in one request; mid-stream exhaustion pauses at the unit boundary with exact billing.
  const scenarios = [
    [{}, { phase: 'done', stopCode: null }, 1],
    [{ spent: 6 }, { phase: 'paused', stopCode: 'translation_pool_exhausted' }, 0],
    [{ spent: 5 }, { phase: 'paused', stopCode: 'translation_pool_exhausted', target: 'EN 第一段\n\n' }, 1],
    [{ refused: { code: 'rate_limited', status: 429, headers: { 'retry-after': '7' } } }, { phase: 'stopped', stopCode: 'upstream_rate_limited', stopRequestId: 'req-1', stopRetryAfter: 7 }, 2],
    [{ refused: { code: 'llm_unavailable', status: 503, inStream: true } }, { phase: 'stopped', stopCode: 'llm_unavailable', stopRequestId: 'req-1' }, 2],
    [{ refused: { code: 'llm_budget_exhausted', status: 503, inStream: true } }, { phase: 'paused', stopCode: 'llm_budget_exhausted', stopRequestId: 'req-1' }, 2],
  ];
  for (const [scenario, expected, sends] of scenarios) {
    const { log, sent } = await run(scenario);
    for (const [key, value] of Object.entries(expected)) assert.equal(log[0][key], value, key);
    if (scenario.spent === 5) {
      assert.equal(log[0].pool.character_used, 10_000 + Array.from(PIECES[0]).length);
      assert.equal(sent.length, 1, 'remaining single unit is refused at admission before touching Core');
      continue;
    }
    assert.equal(sent.length, sends, expected.stopCode ?? 'multi-unit');
    if (sends) {
      assert.equal(log.at(-1).phase, 'done');
      assert.equal(log.at(-1).target, 'EN 第一段\n\nEN 第二段');
      assert.ok(sent.every(body => body.max_units > 1));
      assert.equal(log.at(-1).pool.character_used, Array.from(PIECES.join('')).length);
    }
  }
  // Core lost the route after the unit was admitted: the run stops instead of asking again.
  const gone = await run({ refused: { code: 'not_found', status: 404 } });
  assert.equal(gone.log[0].stopCode, 'upstream_not_found');
  assert.equal(gone.log[0].pool.translation_used, 1);
  assert.equal(gone.log[0].pool.character_used, 0);
  // The short-text path has the same rule.
  const short = await manuscript({ refused: { code: 'not_found', status: 404 } });
  short.doc.editText('source', '短句。');
  await short.doc.translateInReview();
  assert.equal(short.sent.length, 1);
  assert.equal(short.doc.getSnapshot().error?.reason, 'upstream_not_found');
  assert.equal(short.DB.row().translation_used, 1);
  short.doc.dispose();
  short.DB.close();
});

/** A Core stream the test drives: `next` hands out the one that opened, to draft, fail or finish it. */
function scriptedStreams() {
  let channel;
  const stream = (id, body) => new ReadableStream({
    start(controller) {
      const push = text => controller.enqueue(new TextEncoder().encode(text));
      const reply = value => frames(body, value, { requestId: id });
      push(reply('').slice(0, 2).join(''));
      const { unit } = plan(body);
      channel = {
        body,
        draft: value => push(frame('draft', { start: unit.start, text: value })),
        fail: () => { push(frame('error', { request_id: id, code: 'llm_unavailable', message: 'no', retryable: true, usage: { model_calls: 1 } })); controller.close(); },
        finish: value => { push(reply(value).slice(2).join('')); controller.close(); },
        cut: () => controller.close(),
      };
    },
  });
  const next = async () => { await waitUntil(() => channel, 500); const current = channel; channel = undefined; return current; };
  return { stream, next };
}

test('a draft stays out of the manuscript and the saved file until its segment replaces it', async () => {
  const { stream, next } = scriptedStreams();
  const { doc, DB, clock, sent } = await manuscript({ stream });
  // Publishes `value` as the draft and checks that nothing but the draft slot took it.
  const show = async (open, value) => {
    const before = doc.getSnapshot();
    open.draft(value);
    await waitUntil(() => doc.getSnapshot().segmentDraft?.text === value, 500);
    assert.equal(doc.getSnapshot().draft, before.draft);
    assert.equal(doc.getSnapshot().history, before.history);
    assert.ok(!doc.save().content.includes('PROVISIONAL'));
  };
  const kept = () => {
    assert.equal(doc.getSnapshot().draft.target, 'Final one.\n\n');
    assert.equal(doc.getSnapshot().segmentDraft, null);
  };

  doc.editText('source', PIECES.join('\n\n'));
  doc.startTranslateRun();
  const first = await next();
  await show(first, 'PROVISIONAL, longer than what follows.');
  await show(first, 'PROVISIONAL.');
  first.finish('Final one.');
  await waitUntil(() => doc.getSnapshot().run.phase === 'waiting', 500);
  kept();
  DB.advance(60);
  await clock.advance(60_000);
  const second = await next();
  await show(second, 'PROVISIONAL two.');
  second.fail();
  await waitUntil(() => doc.getSnapshot().run.phase === 'stopped', 500);
  kept();

  // Sent again by the user, then stopped while its draft shows.
  DB.advance(60);
  doc.resumeRun();
  await show(await next(), 'PROVISIONAL again.');
  doc.resetRun();
  await waitUntil(() => doc.getSnapshot().segmentDraft === null, 500);
  kept();

  // The short-text path takes the same drafts, also over an older translation.
  doc.editText('target', '');
  for (const [source, final] of [['短句。', 'Short final.'], ['另一句。', 'Second short.']]) {
    DB.advance(60);
    doc.editText('source', source);
    const older = doc.getSnapshot().draft.target;
    const translating = doc.translateInReview();
    const short = await next();
    await show(short, 'PROVISIONAL short.');
    assert.equal(doc.getSnapshot().segmentDraft.at, 0);
    assert.equal(doc.getSnapshot().draft.target, older);
    short.finish(final);
    await translating;
    assert.equal(doc.getSnapshot().draft.target, final);
    assert.equal(doc.getSnapshot().segmentDraft, null);
  }
  assert.equal(sent.every(body => body.include_drafts === true), true);
  doc.dispose();
  DB.close();

  // The browser loses the Site itself: no `error` event arrives, only a stream that ends or breaks.
  for (const [lose, code] of [[c => c.close(), 'requestFailed'], [c => c.error(new TypeError('terminated')), 'networkFailed']]) {
    let line;
    const site = async (_path, body) => new Response(new ReadableStream({
      start(controller) {
        line = controller;
        const opening = frames(body, '', { drafts: ['PROVISIONAL.'] }).slice(0, 3).join('');
        controller.enqueue(new TextEncoder().encode(opening));
      },
    }), { headers: SSE_HEADERS });
    const { doc, DB } = await manuscript({ site });
    doc.editText('source', PIECES.join('\n\n'));
    doc.startTranslateRun();
    await waitUntil(() => doc.getSnapshot().segmentDraft, 500);
    lose(line);
    await waitUntil(() => doc.getSnapshot().run.phase === 'stopped', 500);
    assert.equal(doc.getSnapshot().run.stopCode, code);
    assert.equal(doc.getSnapshot().segmentDraft, null);
    assert.equal(doc.getSnapshot().draft.target, '');
    assert.equal(doc.getSnapshot().run.items[0].status, 'queued');
    doc.dispose();
    DB.close();
  }

  // Lost after a `segment`: the delivered unit is kept, the run stops on the broken stream, and resuming finishes from the next unit.
  const asked = [];
  const site = async (_path, body) => {
    asked.push(body);
    const upToSegment = frames(body, `Done ${asked.length}.`).slice(0, -1).join('');
    let delivered = false;
    return new Response(new ReadableStream({
      pull(controller) {
        if (delivered) controller.error(new TypeError('terminated'));
        else controller.enqueue(new TextEncoder().encode(upToSegment));
        delivered = true;
      },
    }), { headers: SSE_HEADERS });
  };
  const paid = await manuscript({ site });
  paid.doc.editText('source', PIECES.join('\n\n'));
  paid.doc.startTranslateRun();
  await waitUntil(() => paid.doc.getSnapshot().run.phase === 'stopped', 500);
  assert.equal(paid.doc.getSnapshot().run.stopCode, 'networkFailed');
  assert.equal(paid.doc.getSnapshot().draft.target, 'Done 1.\n\n');
  paid.doc.resumeRun();
  await waitUntil(() => paid.doc.getSnapshot().run.phase === 'done', 500);
  assert.equal(paid.doc.getSnapshot().draft.target, 'Done 1.\n\nDone 2.');
  assert.equal(asked.length, 2);
  paid.doc.dispose();
  paid.DB.close();
});

function tabStorage(stored = new Map()) {
  return {
    get length() { return stored.size; },
    key: i => [...stored.keys()][i] ?? null,
    getItem: key => stored.get(key) ?? null,
    setItem: (key, value) => stored.set(key, value),
    removeItem: key => stored.delete(key),
  };
}

function browserStorage(t) {
  const stored = new Map();
  const localStorage = tabStorage(stored);
  globalThis.window = Object.assign(new EventTarget(), { localStorage });
  t.after(() => { delete globalThis.window; });
  return stored;
}

function loseFirstDelivery(pool, options) {
  const runs = [];
  const open = () => createWorkbenchController({
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    ...options,
    streamPost: async (_path, input, { run }) => {
      runs.push(run);
      pool.DB.advance(60);
      const response = await proxyDocumentTranslationRequest({ ...pool, input, run });
      if (runs.length !== 1) return response;
      assert.match(await response.text(), /event: segment/u);
      throw new TypeError('lost after settlement');
    },
  });
  return { runs, open };
}

test('an interrupted retranslation follows only the same saved occurrence after other edits', async t => {
  const stored = browserStorage(t);
  const pool = await manuscript();
  const { runs, open } = loseFirstDelivery(pool, { onPoolRefresh() {} });
  let doc = open();
  t.after(() => { doc.dispose(); pool.doc.dispose(); pool.DB.close(); });
  const slots = () => memorySlots(doc.getSnapshot().draft);
  load(doc, { source: '今汐\n\n今汐', target: 'Jinhsi\n\nJinhsi', direction: 'en', alignments: null });
  doc.confirmOrder(doc.getSnapshot().draft);
  await doc.translatePair(slots()[1]);
  assert.equal(pool.DB.row().character_used, 2);
  assert.equal(stored.size, 1);
  assert.doesNotMatch(JSON.stringify([...stored]), /今汐|Jinhsi/u);
  doc.editText('target', 'A 🌙\n\nJinhsi');
  doc.editText('source', '秧秧来了。\n\n今汐');
  const saved = doc.save().content;
  assert.ok(!saved.includes(runs[0]));
  doc.dispose();
  doc = open();
  assert.equal((await doc.importFile(makeDraftFile(saved), { localDraft: true })).status, 'imported');
  const poolView = { kind: 'success', data: { translation_enabled: true, translations: { remaining: 0 }, characters: { remaining: 0 } } };
  assert.equal(doc.translationClosed(poolView), true);
  assert.equal(doc.translationClosed(poolView, slots()[0]), true);
  assert.equal(doc.translationClosed(poolView, slots()[1]), false);
  assert.equal(doc.translationClosed({ ...poolView, data: { ...poolView.data, translation_enabled: false } }, slots()[1]), true);
  await doc.translatePair(slots()[1]);
  assert.equal(doc.getSnapshot().draft.target, 'A 🌙\n\nEN 今汐');
  assert.equal(runs[0], runs[1]);
  assert.equal(pool.DB.row().character_used, 2);
  assert.equal(pool.DB.row().translation_used, 1);
  assert.equal(pool.DB.row().resends_used, 1);
  assert.equal(stored.size, 0);
  await doc.translatePair(slots()[1]);
  assert.notEqual(runs[1], runs[2]);
  assert.equal(pool.DB.row().character_used, 4);
  assert.equal(pool.DB.row().translation_used, 2);
});

test('a translation that did not arrive is not charged again by a page opened later, and one that did is', async t => {
  const stored = browserStorage(t);
  const characters = Array.from(PIECES.join('')).length;

  // Everything is charged for, and the browser gets none of it.
  const tickets = [];
  const lost = await manuscript({ site: async (_path, input, options) => {
    tickets.push(options.run);
    await (await proxyDocumentTranslationRequest({ ...lost, input, run: options.run })).text();
    throw new TypeError('network error');
  } });
  lost.doc.editText('source', PIECES.join('\n\n'));
  lost.doc.startTranslateRun();
  await waitUntil(() => lost.doc.getSnapshot().run.phase === 'stopped', 500);
  assert.equal(lost.DB.row().character_used, characters);
  lost.doc.dispose();
  assert.equal(stored.size, 1);
  assert.ok([...stored.values()][0].startsWith(tickets[0] + '.'));
  assert.doesNotMatch(JSON.stringify([...stored]), /第一段|第二段/u);

  const site = async (_path, input, options) => {
    tickets.push(options.run);
    lost.DB.advance(60);
    return proxyDocumentTranslationRequest({ ...lost, input, run: options.run });
  };
  const { doc } = await manuscript({ site });
  const translated = () => waitUntil(() => doc.getSnapshot().run.phase === 'done' && doc.getSnapshot().draft.target === 'EN 第一段\n\nEN 第二段', 500);
  doc.editText('source', PIECES.join('\n\n'));
  doc.startTranslateRun();
  await translated();
  assert.equal(tickets[1], tickets[0]);
  assert.equal(lost.DB.row().character_used, characters);
  assert.equal(stored.size, 0, 'nothing is left in the browser once all of it has arrived');
  doc.editText('target', '');
  doc.startTranslateRun();
  await translated();
  assert.notEqual(tickets.at(-1), tickets[0]);
  assert.equal(lost.DB.row().character_used, 2 * characters, 'asked for anew');
  doc.dispose();

  lost.DB.close();
});

test('a different manuscript with identical text cannot collect or retire a lost delivery', async t => {
  const stored = browserStorage(t);
  const pool = await manuscript();
  const { runs, open } = loseFirstDelivery(pool);
  let doc = open();
  t.after(() => { doc.dispose(); pool.doc.dispose(); pool.DB.close(); });
  const source = '今汐';
  doc.replaceWithText(source);
  const saved = doc.save().content;
  await doc.translateInReview();
  assert.equal(doc.getSnapshot().draft.target, '');
  const empty = { kind: 'success', data: { translation_enabled: true, translations: { remaining: 0 }, characters: { remaining: 0 } } };
  assert.equal(doc.translationClosed(empty), false);
  doc.dispose();
  doc = open();
  doc.replaceWithText(source);
  assert.equal(doc.translationClosed(empty), true);
  await doc.translateInReview();
  assert.equal(doc.getSnapshot().draft.target, 'EN 今汐');
  assert.equal(pool.DB.row().character_used, 4);
  assert.equal(stored.size, 1);
  doc.dispose();
  doc = open();
  assert.equal((await doc.importFile(makeDraftFile(saved), { localDraft: true })).status, 'imported');
  assert.equal(doc.translationClosed(empty), false);
  await doc.translateInReview();
  assert.equal(doc.getSnapshot().draft.target, 'EN 今汐');
  assert.equal(pool.DB.row().translation_used, 2);
  assert.equal(pool.DB.row().resends_used, 1);
  await doc.retranslate();
  assert.deepEqual(runs.map(n => runs.indexOf(n)), [0, 1, 0, 3]);
  assert.equal(pool.DB.row().character_used, 6);
  assert.equal(stored.size, 0);
});

test('new and cleared editors get independent native identities, undo restores the first', t => {
  const doc = createWorkbenchController();
  const other = createWorkbenchController();
  t.after(() => { doc.dispose(); other.dispose(); });
  const id = d => JSON.parse(d.save().content).translation_state.document;
  for (const d of [doc, other]) d.editText('source', '今汐');
  const first = id(doc);
  assert.ok(doc.clearDraft());
  doc.editText('source', '今汐');
  const last = id(doc);
  assert.equal(new Set([first, id(other), last]).size, 3);
  doc.undo();
  doc.undo();
  assert.equal(id(doc), first);
  doc.redo();
  doc.redo();
  assert.equal(id(doc), last);
});

function partialDelivery(pool, deliveredCount) {
  return async (_path, input, options) => {
    pool.DB.advance(60);
    const events = (await (await proxyDocumentTranslationRequest({ ...pool, input, run: options.run })).text()).split(/(?<=\n\n)/u);
    const ends = events.flatMap((event, at) => (event.startsWith('event: segment') ? [at + 1] : []));
    const arrives = deliveredCount();
    if (arrives >= ends.length) return new Response(events.join(''), { headers: SSE_HEADERS });
    const seen = [events.slice(0, arrives ? ends[arrives - 1] : 1).join('')];
    return new Response(new ReadableStream({
      pull(controller) {
        if (seen.length) controller.enqueue(new TextEncoder().encode(seen.pop()));
        else controller.error(new TypeError('terminated'));
      },
    }), { headers: SSE_HEADERS });
  };
}

test('translating again over a translation is charged, also on a page that finds the number of an earlier one', async t => {
  const stored = browserStorage(t);
  const pool = await manuscript();
  const used = () => pool.DB.row().character_used;
  // Everything asked for is charged; `arrives` is how many units reach the page before the connection is lost.
  let arrives;
  const site = partialDelivery(pool, () => arrives);
  const open = async (source, target = '') => {
    const { doc } = await manuscript({ site });
    doc.editText('source', source);
    if (target) doc.editText('target', target);
    return doc;
  };
  const [one, both] = [PIECES[0], PIECES.join('')].map(text => Array.from(text).length);

  // A long manuscript, saved with its first part translated and opened in a new page.
  arrives = 1;
  let doc = await open(PIECES.join('\n\n'));
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'stopped', 500);
  assert.equal(doc.getSnapshot().draft.target, 'EN 第一段\n\n');
  assert.equal(used(), both);
  assert.equal(stored.size, 1);
  doc.dispose();
  arrives = Infinity;
  doc = await open(PIECES.join('\n\n'), 'EN 第一段');
  await doc.retranslate();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done', 500);
  assert.equal(used(), 2 * both);
  doc.dispose();

  // A short text. What was charged for on this page and did not arrive is still free the next time.
  arrives = 0;
  doc = await open(PIECES[0]);
  await doc.translateInReview();
  assert.equal(used(), 2 * both + one);
  assert.equal(stored.size, 2, 'the earlier manuscript can still collect its lost second part');
  doc.dispose();
  doc = await open(PIECES[0], 'An older translation.');
  await doc.retranslate();
  assert.equal(used(), 2 * both + 2 * one);
  assert.equal(doc.getSnapshot().draft.target, 'An older translation.');
  arrives = Infinity;
  await doc.retranslate();
  assert.equal(doc.getSnapshot().draft.target, 'EN 第一段');
  assert.equal(used(), 2 * both + 2 * one);
  assert.equal(stored.size, 2, 'the successful retranslation owns neither interrupted original');
  doc.dispose();
  pool.doc.dispose();
  pool.DB.close();
});

test('continuing translation after restoring a local draft reuses the unfinished number without charging again', async t => {
  const stored = browserStorage(t);
  const pool = await manuscript();
  const used = () => pool.DB.row().character_used;
  let arrives = 1;
  const site = partialDelivery(pool, () => arrives);
  const both = Array.from(PIECES.join('')).length;

  const first = (await manuscript({ site })).doc;
  first.editText('source', PIECES.join('\n\n'));
  first.startTranslateRun();
  await waitUntil(() => first.getSnapshot().run.phase === 'stopped', 500);
  assert.equal(used(), both);
  assert.equal(stored.size, 1);
  const saved = first.save();
  assert.ok(saved);
  first.dispose();

  arrives = Infinity;
  const restored = (await manuscript({ site })).doc;
  assert.equal((await restored.importFile(makeDraftFile(saved.content), { localDraft: true })).status, 'imported');
  restored.startTranslateRun();
  await waitUntil(() => restored.getSnapshot().run.phase === 'done', 500);
  assert.equal(restored.getSnapshot().draft.target, 'EN 第一段\n\nEN 第二段');
  assert.equal(used(), both, 'continuing a restored draft must reuse the unfinished number and not charge again');
  assert.equal(stored.size, 0, 'finishing the resumed translation removes the stored number');
  restored.dispose();
  pool.doc.dispose();
  pool.DB.close();
});

test('a connection lost while paused leaves the unit on its way untranslated instead of failing it', async () => {
  // An event the page cannot read is no lost connection: the pause stays, and the failure still shows.
  const unreadable = c => c.enqueue(new TextEncoder().encode('event: bogus\ndata: {}\n\n'));
  for (const [lose, stopCode] of [[c => c.close(), null], [c => c.error(new TypeError('network error')), null], [unreadable, 'requestFailed']]) {
    const asked = [];
    let line;
    // The first stream delivers one unit and drafts the next; the second answers in full.
    const site = async (_path, body) => {
      asked.push(body);
      const all = frames(body, text => `EN ${text.slice(0, 3)}`, { drafts: ['PROVISIONAL.'] });
      if (asked.length > 1) return new Response(all.join(''), { headers: SSE_HEADERS });
      return new Response(new ReadableStream({
        start(controller) {
          line = controller;
          controller.enqueue(new TextEncoder().encode(all.slice(0, 6).join('')));
        },
      }), { headers: SSE_HEADERS });
    };
    const { doc, DB } = await manuscript({ site });
    doc.editText('source', PIECES.join('\n\n'));
    doc.startTranslateRun();
    await waitUntil(() => doc.getSnapshot().run.progress?.done === 1 && doc.getSnapshot().segmentDraft, 500);
    doc.pauseRun();
    lose(line);
    await waitUntil(() => doc.getSnapshot().run.items[0].status === 'queued', 500);
    const { run, draft, segmentDraft } = doc.getSnapshot();
    assert.deepEqual([run.phase, run.stopCode, run.progress.done, draft.target, segmentDraft], ['paused', stopCode, 1, 'EN 第一段\n\n', null]);
    const session = doc.session;
    session.beginGroup();
    session.endGroup();
    doc.resumeRun();
    await waitUntil(() => doc.getSnapshot().run.phase === 'done', 500);
    assert.equal(doc.getSnapshot().draft.target, 'EN 第一段\n\nEN 第二段');
    assert.deepEqual(asked.map(body => body.done?.length ?? 0), [0, 1]);
    doc.dispose();
    DB.close();
  }
});

test('a paragraph pasted while a manuscript is translated stops the run at once, and which it is is asked', async () => {
  const below = { sent: 4, target: 'New 1.\n\nPasted.', edit: doc => doc.editText('target', 'New 1.\n\nPasted.') };
  const pasted = {
    'before the first unit is written': { sent: 3, target: 'Pasted.', edit: doc => doc.editText('target', 'Pasted.') },
    'before the second unit is asked for': below,
    'before the connection is lost': { ...below, lost: true },
    'after the source changed too': {
      sent: 3, target: 'Pasted.',
      edit: doc => { doc.editText('source', `${LONG_PARAGRAPHS.join('\n\n')}完。`); doc.editText('target', 'Pasted.'); },
    },
  };
  for (const [when, { sent, target, edit, lost }] of Object.entries(pasted)) {
    const requests = [];
    const streamPost = async (path, body) => new Response(new ReadableStream({
      start(controller) {
        const events = frames(body, (text, unit, n) => `New ${n + 1}.`, { drafts: ['PROVISIONAL.'] });
        requests.push({
          open: true,
          send: count => controller.enqueue(new TextEncoder().encode(events.splice(0, count).join(''))),
          left: () => events.length,
          lose() { this.open = false; controller.close(); },
        });
      },
      cancel() { requests.at(-1).open = false; },
    }), { headers: SSE_HEADERS });
    const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost });
    const shown = () => doc.getSnapshot();
    doc.editText('source', LONG_PARAGRAPHS.join('\n\n'));
    doc.startTranslateRun();
    await waitUntil(() => requests.length, 500);
    requests[0].send(sent); // start, the first unit, its draft, and perhaps its translation
    await waitUntil(() => (sent < 4 ? shown().segmentDraft : shown().draft.target), 500);
    edit(doc);
    if (lost) requests[0].lose();
    else requests[0].send(1); // one event more, and the server does not end the stream
    await waitUntil(() => shown().run.phase === 'stopped', 500);
    assert.deepEqual([requests[0].open, shown().draft.target, shown().run.stopCode, shown().notice, doc.resumableTranslate()],
      [false, target, 'translateTargetChanged', 'sem:translateTargetChanged', null], when);
    assert.ok(planOf(shown().draft).unresolved.length);

    if (when === 'before the first unit is written') {
      pairText(doc, LONG_PARAGRAPHS[1], 'Pasted.');
      doc.startTranslateRun();
      await waitUntil(() => requests.length === 2, 500);
      requests[1].send(requests[1].left());
      await waitUntil(() => shown().run.phase === 'done', 500);
      assert.deepEqual([shown().draft.target, shown().notice], ['New 1.\n\nPasted.\n\nNew 2.', 'sem:translateRunDone']);
    }
    doc.dispose();
  }
});

test('a retranslation can be undone at every stage and never mixes with the previous translation', async () => {
  const { stream, next } = scriptedStreams();
  const { doc, DB, clock } = await manuscript({ stream });
  // One paragraph, like the text after one written segment: the paragraph count alone cannot tell them apart.
  const previous = 'Old only.';
  const source = `${PIECES.join('\n\n')}完。`;
  const state = () => { const { draft, run, segmentDraft } = doc.getSnapshot(); return [draft.source, draft.target, run.kind, segmentDraft]; };
  const phase = wanted => waitUntil(() => doc.getSnapshot().run.phase === wanted, 500);
  const showDraft = async open => { open.draft('PROVISIONAL.'); await waitUntil(() => doc.getSnapshot().segmentDraft, 500); };
  const retranslate = async () => { DB.advance(60); await doc.replaceTranslationByRun(); return next(); };
  // The run paces itself before its second segment.
  const second = async () => { await phase('waiting'); DB.advance(60); await clock.advance(60_000); return next(); };
  doc.editText('source', PIECES.join('\n\n'));
  doc.editText('target', previous);
  doc.editText('source', source);

  // Undo while the first draft shows takes back the retranslation, not the edit before it.
  await showDraft(await retranslate());
  assert.equal(doc.getSnapshot().segmentDraft.at, 0);
  doc.undo();
  await waitUntil(() => doc.getSnapshot().segmentDraft === null, 500);
  assert.deepEqual(state(), [source, previous, null, null]);

  // Cut off before anything was written: the previous translation stays, and editing it offers no way to append to it.
  const first = await retranslate();
  await showDraft(first);
  first.cut();
  await phase('stopped');
  assert.deepEqual(state(), [source, previous, 'translate', null]);
  doc.editText('target', 'Old, edited.');
  assert.notEqual(doc.resumableTranslate(), 'known');
  doc.undo();

  // A complete first answer belongs to the retry, never to the old file.
  DB.advance(60);
  doc.resumeRun();
  (await next()).finish('New one.');
  const interrupted = await second();
  interrupted.cut();
  await phase('stopped');
  assert.deepEqual(state(), [source, previous, 'translate', null]);
  assert.equal(JSON.parse(doc.save().content).target, previous);
  DB.advance(60);
  doc.resumeRun();
  const resumed = await next();
  assert.deepEqual(resumed.body.scope, interrupted.body.scope);
  assert.ok(resumed.body.scope[0].start > 0);
  resumed.finish('New two.');
  await phase('done');
  assert.equal(doc.getSnapshot().draft.target, 'New one.\n\nNew two.');
  // A check started afterwards is not the run this undo ends.
  doc.startSemanticRun([]);
  doc.undo();
  assert.deepEqual([doc.getSnapshot().draft.target, doc.getSnapshot().run.kind], [previous, 'semantic']);
  doc.dispose();
  DB.close();
});

/** A manuscript whose paragraphs are one unit each. */
const LONG_PARAGRAPHS = ['甲', '乙', '丙'].map(mark => `${mark}段${mark.repeat(1100)}。`);

test('after a whole retranslation is undone, the next request still names the restored translation as the model\'s', async () => {
  let round = 'Old';
  const route = documentRoute(text => `${round} ${text.slice(0, 2)}.`);
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  const settled = () => waitUntil(() => doc.getSnapshot().run.phase === 'done', 500);
  doc.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  doc.startTranslateRun();
  await settled();
  const restored = doc.getSnapshot().draft.target;
  round = 'New';
  await doc.replaceTranslationByRun();
  await settled();
  assert.match(doc.getSnapshot().draft.target, /^New /u);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, restored);

  doc.editText('source', `${LONG_PARAGRAPHS.join('\n\n')}\n\n丁段${'丁'.repeat(1100)}。`);
  route.calls.length = 0;
  doc.startTranslateRun();
  await settled();
  // Nobody touched the restored translation: none of it may go out as the user's.
  assert.deepEqual(route.calls[0].body.done.map(item => [item.target, item.origin]), restored.split('\n\n').map(target => [target, 'machine']));
  doc.dispose();
});

test('a typo fixed while a manuscript is being translated is undone after the units written since, not with them', async () => {
  const gates = [];
  const route = documentRoute(() => new Promise(resolve => gates.push(resolve)));
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  const write = async (unit, translation) => {
    await waitUntil(() => gates.length === unit, 500);
    gates[unit - 1](translation);
  };
  const target = () => doc.getSnapshot().draft.target;
  doc.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  doc.startTranslateRun();
  await write(1, 'Frist.');
  await waitUntil(() => gates.length === 2, 500);
  doc.editText('target', target().replace('Frist', 'First'));
  await write(2, 'Second.');
  await write(3, 'Third.');
  await waitUntil(() => doc.getSnapshot().run.phase === 'done', 500);
  // The next unit is told what the user changed and what the model had written.
  assert.deepEqual(route.calls[2].body.done.map(item => [item.target, item.origin, item.baseline]),
    [['First.', 'human', 'Frist.'], ['Second.', 'machine', undefined]]);
  assert.equal(target(), 'First.\n\nSecond.\n\nThird.');

  doc.undo();
  assert.equal(target().trim(), 'First.', 'the machine writes go first');
  doc.undo();
  assert.equal(target().trim(), 'Frist.', 'then the fix');
  doc.dispose();

  // A typo fixed while a multi-unit stream is still arriving produces zero extra requests and keeps undo order.
  let pushNext;
  let requests = 0;
  const liveSite = async (_path, body) => {
    requests += 1;
    const { all, pending, direction } = plan(body);
    const enc = new TextEncoder();
    return new Response(new ReadableStream({
      start(controller) {
        const push = text => controller.enqueue(enc.encode(text));
        push(frame('start', { request_id: 'req-multi', direction, units: all.length, remaining: pending.length }));
        let idx = 0;
        pushNext = text => {
          const u = pending[idx++];
          push(frame('unit', u));
          push(frame('segment', { ...u, text, kind: 'llm', dictionary_miss: false }));
          if (idx === pending.length) {
            push(frame('complete', { status: 'done', usage: { model_calls: pending.length } }));
            controller.close();
          }
        };
      },
    }), { headers: SSE_HEADERS });
  };
  const streamed = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: liveSite });
  streamed.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  streamed.startTranslateRun();
  await waitUntil(() => pushNext, 500);
  pushNext('Frist.');
  await waitUntil(() => streamed.getSnapshot().draft.target.includes('Frist.'), 500);
  streamed.editText('target', streamed.getSnapshot().draft.target.replace('Frist', 'First'));
  pushNext('Second.');
  pushNext('Third.');
  await waitUntil(() => streamed.getSnapshot().run.phase === 'done', 500);
  assert.equal(requests, 1, 'editing paragraph 1 mid-stream sends zero extra requests');
  assert.equal(streamed.getSnapshot().draft.target, 'First.\n\nSecond.\n\nThird.');
  streamed.undo();
  assert.equal(streamed.getSnapshot().draft.target.trim(), 'First.');
  streamed.undo();
  assert.equal(streamed.getSnapshot().draft.target.trim(), 'Frist.');
  streamed.dispose();
});

test('source edits mid-stream keep unchanged segments, cap requests under continuous typing, and continue with a scope', async () => {
  const gates = [];
  const route = documentRoute(() => new Promise(resolve => gates.push(resolve)));
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  doc.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  doc.startTranslateRun();
  await waitUntil(() => gates.length === 1, 500);
  doc.editText('source', `${doc.getSnapshot().draft.source}又一句。`);
  gates[0]('First.');
  await waitUntil(() => gates.length === 2, 500);
  // Core cuts only the ranges named, so `done` need not match how the edited text would be cut afresh.
  const { scope, done } = route.calls[1].body;
  assert.ok(scope?.length, 'the ranges to translate are named');
  assert.ok(done.every(part => scope.every(range => part.end <= range.start || part.start >= range.end)));
  doc.pauseRun();
  doc.dispose();

  // Continuous typing on paragraph 1 skips only that stale unit while untouched units still land;
  // a follow-up stream where 0 segments land due to continued typing stops with translateSourceChanged instead of looping.
  let typingReqs = 0;
  const typingCtrl = createWorkbenchController({
    onPoolRefresh: () => {},
    streamPost: async (_p, body) => {
      typingReqs += 1;
      const all = frames(body, text => `TR-${text.slice(0, 2)}.`);
      const enc = new TextEncoder();
      return new Response(new ReadableStream({
        async start(ctl) {
          ctl.enqueue(enc.encode(all.slice(0, 2).join('')));
          await new Promise(r => setTimeout(r, 10));
          // User keeps typing in paragraph 0 on every request while it is in flight.
          const parts = typingCtrl.getSnapshot().draft.source.split('\n\n');
          parts[0] += '增';
          typingCtrl.editText('source', parts.join('\n\n'));
          ctl.enqueue(enc.encode(all.slice(2).join('')));
          ctl.close();
        },
      }), { headers: SSE_HEADERS });
    },
  });
  typingCtrl.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  typingCtrl.startTranslateRun();
  await waitUntil(() => typingCtrl.getSnapshot().run.phase === 'stopped', 1000);
  assert.equal(typingReqs, 2, 'request count is bounded and does not grow with keystrokes');
  assert.equal(typingCtrl.getSnapshot().run.stopCode, 'translateSourceChanged');
  assert.equal(typingCtrl.getSnapshot().notice, 'sem:translateSourceChanged');
  assert.ok(typingCtrl.getSnapshot().draft.target.includes(`TR-${LONG_PARAGRAPHS[1].slice(0, 2)}.`));
  assert.ok(typingCtrl.getSnapshot().draft.target.includes(`TR-${LONG_PARAGRAPHS[2].slice(0, 2)}.`));
  typingCtrl.dispose();

  // Skipping paragraph 0 after a typed edit, then undoing that edit back to the original source, leaves a leading gap
  // before translated paragraphs: the continuation request must carry `scope` so paragraph 0 finishes instead of looping.
  let gapReqs = 0;
  let gapSent = [];
  let releaseSkip;
  const skipHold = new Promise(r => { releaseSkip = r; });
  const gapCtrl = createWorkbenchController({
    onPoolRefresh: () => {},
    streamPost: async (_p, body) => {
      const n = ++gapReqs;
      gapSent.push(body);
      const all = frames(body, text => `GAP-${text.slice(0, 2)}.`);
      const enc = new TextEncoder();
      return new Response(new ReadableStream({
        async start(ctl) {
          ctl.enqueue(enc.encode(all.slice(0, 2).join('')));
          if (n === 1) {
            await skipHold;
            ctl.enqueue(enc.encode(all[2]));
            await new Promise(r => setTimeout(r, 20));
            gapCtrl.undo();
            ctl.enqueue(enc.encode(all.slice(3).join('')));
          } else {
            ctl.enqueue(enc.encode(all.slice(2).join('')));
          }
          ctl.close();
        },
      }), { headers: SSE_HEADERS });
    },
  });
  gapCtrl.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  gapCtrl.startTranslateRun();
  await waitUntil(() => gapReqs === 1, 500);
  await new Promise(r => setTimeout(r, 10));
  const baseSrc = gapCtrl.getSnapshot().draft.source;
  gapCtrl.editText('source', `${baseSrc.slice(0, 2)}错${baseSrc.slice(2)}`, { typed: { base: baseSrc, ranges: [{ from: 2, to: 2, insert: '错' }] } });
  releaseSkip();
  await waitUntil(() => gapCtrl.getSnapshot().run.phase === 'done', 1000);
  assert.equal(gapReqs, 2);
  assert.ok(Array.isArray(gapSent[1].scope) && gapSent[1].scope.length === 1, 'leading gap continuation must carry scope');
  assert.equal(gapCtrl.getSnapshot().draft.target, `GAP-${LONG_PARAGRAPHS[0].slice(0, 2)}.\n\nGAP-${LONG_PARAGRAPHS[1].slice(0, 2)}.\n\nGAP-${LONG_PARAGRAPHS[2].slice(0, 2)}.`);
  gapCtrl.dispose();

  // Editing or deleting a later paragraph, or editing the in-flight paragraph once, keeps unchanged segments and finishes cleanly.
  for (const [label, mutate, expectedTarget] of [
    ['edit-later', s => s.replace(LONG_PARAGRAPHS[2].slice(0, 6), '改后段落开头'), `EN-${LONG_PARAGRAPHS[0].slice(0, 2)}.\n\nEN-${LONG_PARAGRAPHS[1].slice(0, 2)}.\n\nEN-改后.`],
    ['delete-later', () => LONG_PARAGRAPHS.slice(0, 2).join('\n\n'), `EN-${LONG_PARAGRAPHS[0].slice(0, 2)}.\n\nEN-${LONG_PARAGRAPHS[1].slice(0, 2)}.`],
    ['edit-inflight', s => s.replace(LONG_PARAGRAPHS[0].slice(0, 6), '首段修改开头'), `EN-首段.\n\nEN-${LONG_PARAGRAPHS[1].slice(0, 2)}.\n\nEN-${LONG_PARAGRAPHS[2].slice(0, 2)}.`],
  ]) {
    let reqs = 0;
    let releaseFirst;
    const hold = new Promise(r => { releaseFirst = r; });
    const site = async (_p, body) => {
      const n = ++reqs;
      const all = frames(body, text => `EN-${text.slice(0, 2)}.`);
      return new Response(new ReadableStream({
        async start(ctl) {
          const enc = new TextEncoder();
          ctl.enqueue(enc.encode(all.slice(0, 2).join('')));
          if (n === 1) await hold;
          ctl.enqueue(enc.encode(all.slice(2).join('')));
          ctl.close();
        },
      }), { headers: SSE_HEADERS });
    };
    const ctrl = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: site });
    ctrl.editText('source', LONG_PARAGRAPHS.join('\n\n'));
    ctrl.startTranslateRun();
    await waitUntil(() => reqs === 1, 500);
    await new Promise(r => setTimeout(r, 10));
    ctrl.editText('source', mutate(ctrl.getSnapshot().draft.source));
    releaseFirst();
    await waitUntil(() => ctrl.getSnapshot().run.phase === 'done', 1000);
    assert.equal(ctrl.getSnapshot().run.stopCode, null, label);
    assert.equal(ctrl.getSnapshot().draft.target, expectedTarget, label);
    ctrl.dispose();
  }
});

test('pause keeps already-arrived chunked segments, resumed retry resets after next unit lands, and a late error after the final segment finishes done', async () => {
  // Pause with all SSE frames already enqueued as separate chunks (as the proxy emits them) lands every segment without double-requesting.
  let release;
  const hold = new Promise(r => { release = r; });
  let burstReqs = 0;
  const burst = createWorkbenchController({
    onPoolRefresh: () => {},
    streamPost: async (_p, body) => {
      burstReqs += 1;
      const all = frames(body, (_t, _u, i) => `B-${i}.`);
      const enc = new TextEncoder();
      await hold;
      return new Response(new ReadableStream({
        start(ctl) {
          for (const f of all) ctl.enqueue(enc.encode(f));
          ctl.close();
        },
      }), { headers: SSE_HEADERS });
    },
  });
  burst.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  burst.startTranslateRun();
  await waitUntil(() => burstReqs === 1, 500);
  burst.pauseRun();
  release();
  await waitUntil(() => burst.getSnapshot().run.phase === 'done', 500);
  assert.equal(burstReqs, 1);
  assert.equal(burst.getSnapshot().draft.target, 'B-0.\n\nB-1.\n\nB-2.');
  burst.dispose();

  // Resuming after an error shows retrying (attempt 2) for the retried unit, then resets to running (attempt 1) once a unit lands;
  // a late error event after the final segment still settles as done.
  let reqs = 0;
  let releaseUnit;
  const unitGate = new Promise(r => { releaseUnit = r; });
  let releaseTail;
  const tailGate = new Promise(r => { releaseTail = r; });
  const retryDoc = createWorkbenchController({
    onPoolRefresh: () => {},
    streamPost: async (_p, body) => {
      const n = ++reqs;
      const all = frames(body, (_t, _u, i) => `R-${n}-${i}.`);
      const enc = new TextEncoder();
      if (n === 1) {
        const err = frame('error', { request_id: 'r1', code: 'llm_unavailable', message: 'no', retryable: true, usage: { model_calls: 1 } });
        return new Response(all.slice(0, 3).join('') + err, { headers: SSE_HEADERS });
      }
      return new Response(new ReadableStream({
        async start(ctl) {
          ctl.enqueue(enc.encode(all.slice(0, 2).join('')));
          await unitGate;
          ctl.enqueue(enc.encode(all.slice(2, 4).join('')));
          await tailGate;
          const lateErr = frame('error', { request_id: 'r2', code: 'internal', message: 'late', retryable: true, usage: { model_calls: 2 } });
          ctl.enqueue(enc.encode(all.slice(4, -1).join('') + lateErr));
          ctl.close();
        },
      }), { headers: SSE_HEADERS });
    },
  });
  retryDoc.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  retryDoc.startTranslateRun();
  await waitUntil(() => retryDoc.getSnapshot().run.phase === 'stopped', 500);
  retryDoc.resumeRun();
  await waitUntil(() => reqs === 2, 500);
  assert.equal(retryDoc.getSnapshot().run.items[0].attempt, 2);
  releaseUnit();
  await waitUntil(() => retryDoc.getSnapshot().run.progress?.done === 2, 500);
  assert.equal(retryDoc.getSnapshot().run.items[0].attempt, 1);
  releaseTail();
  await waitUntil(() => retryDoc.getSnapshot().run.phase === 'done', 500);
  assert.equal(retryDoc.getSnapshot().run.stopCode, null);
  retryDoc.dispose();
});

test('a paused translation continues with a scope once a sentence was paired by hand', async () => {
  const gates = [];
  const route = documentRoute(() => new Promise(resolve => gates.push(resolve)));
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  doc.editText('source', ['甲', '乙', '丙', '丁', '戊'].map(mark => `${mark}段${mark.repeat(1100)}。`).join('\n\n'));
  // A pause lets the unit already asked for arrive.
  const pauseAfterIt = async () => {
    doc.pauseRun();
    const at = gates.length;
    gates.at(-1)(`Part ${at}.`);
    await waitUntil(() => doc.getSnapshot().draft.target.includes(`Part ${at}.`), 500);
  };
  const resume = async () => {
    const [calls, asked] = [route.calls.length, gates.length];
    doc.resumeRun();
    await waitUntil(() => gates.length > asked, 500);
    return route.calls[calls].body;
  };
  doc.startTranslateRun();
  await waitUntil(() => gates.length === 1, 500);
  await pauseAfterIt();
  await resume();
  await pauseAfterIt();
  // A sentence picked out of a waiting paragraph is no unit of Core's, so the ranges around it are named apart.
  const { source, target } = doc.getSnapshot().draft;
  const at = source.indexOf('丙段');
  const from = target.indexOf('Part 2.');
  assert.equal(doc.recordAlignment({ start: at, end: at + 4, text: source.slice(at, at + 4) },
    { start: from, end: from + 7, text: 'Part 2.' }), true);
  const { scope, done } = await resume();
  assert.ok(scope?.length, 'the ranges to translate are named');
  assert.ok(done.every(part => scope.every(range => part.end <= range.start || part.start >= range.end)));
  doc.pauseRun();
  doc.dispose();
});

test('receipts follow edits: a rename translates nothing, a corrected machine paragraph retranslates (and undoes), a removed translation goes back in place', async () => {
  const route = documentRoute(text => `The ${text.slice(0, 1)} hall.${text.includes('又一句') ? ' Again.' : ''} Jinhsi returns.`);
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  const draft = () => doc.getSnapshot().draft;
  // What the editor hands over: the changes it made, in offsets of the text before them.
  const type = (side, ranges) => {
    const base = draft()[side];
    const text = ranges.reduceRight((out, { from, to, insert }) => out.slice(0, from) + insert + out.slice(to), base);
    doc.editText(side, text, { typed: { base, ranges } });
  };
  const goOn = async () => {
    await doc.startTranslateRun();
    await waitUntil(() => !isRunActive(doc.getSnapshot().run), 500);
  };
  doc.editText('source', LONG_PARAGRAPHS.join('\n\n'));
  await goOn();
  const written = draft().target;
  const [, second, third] = written.split('\n\n');

  type('target', [...written.matchAll(/Jinhsi/g)].map(({ index }) => ({ from: index, to: index + 6, insert: 'Jin Hsi' })));
  assert.equal(doc.resumableTranslate(), null, 'renamed in three places');
  doc.undo();
  // More typed on the line of a machine-translated paragraph offers to retranslate it and writes over only that paragraph.
  const lineEnd = draft().source.indexOf('\n');
  type('source', [{ from: lineEnd, to: lineEnd, insert: '又一句。' }]);
  assert.equal(doc.resumableTranslate(), 'known', 'corrected machine paragraph can be retranslated');
  await goOn();
  assert.equal(draft().target.split('\n\n')[0], 'The 甲 hall. Again. Jinhsi returns.');
  assert.equal(draft().target.split('\n\n')[1], second);
  assert.equal(route.calls.length, 4);
  // Undo restores the previous translation before retranslation, then restores the source edit.
  doc.undo();
  assert.equal(draft().target, written);
  doc.undo();

  type('target', [{ from: written.indexOf(second), to: written.indexOf(third), insert: '' }]);
  assert.equal(doc.resumableTranslate(), 'known');
  await goOn();
  assert.equal(draft().target, written);
  assert.equal(route.calls.length, 5);

  const end = draft().source.length;
  type('source', [{ from: end, to: end, insert: '\n\n新的一段。' }]);
  await goOn();
  assert.equal(draft().target, `${written}\n\nThe 新 hall. Jinhsi returns.`);
  assert.equal(route.calls.length, 6);
  doc.dispose();
});

test('pairing a typed translation survives reopening and one unresolved stretch does not block another', async () => {
  const route = documentRoute(text => `[${text}]`);
  const typing = createWorkbenchController();
  const doc = createWorkbenchController({ streamPost: route.streamPost });
  const finish = async () => {
    route.calls.length = 0;
    doc.startTranslateRun();
    await waitUntil(() => doc.getSnapshot().run.phase === 'done');
    return route.calls.map(call => plan(call.body).text).join('|');
  };
  typing.editText('source', '甲。\n\n乙。\n\n丙。\n\n丁。');
  typeInto(typing, 'A.');
  assert.equal(typing.resumableTranslate(), null);
  pairText(typing, '甲。', 'A.');
  assert.equal(typing.resumableTranslate(), 'known');
  // The file holds which paragraph that is, not how it was written.
  await doc.importFile(fileFromText('typed.json', typing.save().content));
  assert.equal(doc.resumableTranslate(), 'known');
  assert.equal(await finish(), '乙。\n\n丙。\n\n丁。');
  assert.equal(doc.getSnapshot().draft.target, 'A.\n\n[乙。\n\n丙。\n\n丁。]');
  assert.equal(doc.getSnapshot().notice, 'sem:translateRunDone');

  load(doc, {
    source: '甲。\n\n乙。\n\n丙。\n\n丁。\n\n戊。', target: 'A.\n\nC.\n\nE.', direction: 'en',
    alignments: [{ source: { start: 8, end: 10, text: '丙。' }, target: { start: 4, end: 6, text: 'C.' } }],
  });
  pairText(doc, '甲。', 'A.');
  assert.equal(await finish(), '乙。');
  assert.ok(planOf(doc.getSnapshot().draft).unresolved.length);
  assert.notEqual(doc.getSnapshot().notice, 'sem:translateRunDone');
  pairText(doc, '戊。', 'E.');
  assert.equal(await finish(), '丁。');
  assert.deepEqual([doc.resumableTranslate(), doc.getSnapshot().notice], [null, 'sem:translateRunDone']);
});

test('receipts follow edits: a paragraph typed inside a unit is translated alone, and a rename along one line keeps both units', async () => {
  const route = documentRoute(text => text.split('\n\n').map(line => `The ${line.slice(0, 1)} hall. Jinhsi returns.`).join('\n\n'));
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  const draft = () => doc.getSnapshot().draft;
  const type = (side, ranges) => {
    const base = draft()[side];
    const text = ranges.reduceRight((out, { from, to, insert }) => out.slice(0, from) + insert + out.slice(to), base);
    doc.editText(side, text, { typed: { base, ranges } });
  };
  const goOn = async () => {
    await doc.startTranslateRun();
    await waitUntil(() => !isRunActive(doc.getSnapshot().run), 500);
  };
  // Three short paragraphs travel as one unit.
  doc.editText('source', '甲地。\n\n乙地。\n\n丙地。');
  await goOn();
  assert.equal(memorySlots(draft()).length, 1);
  pairText(doc, draft().source, draft().target, 'order');
  const firstEnd = draft().source.indexOf('\n');
  type('source', [{ from: firstEnd, to: firstEnd, insert: '\n\n丁地。' }]);
  await goOn();
  assert.deepEqual(draft().target.split('\n\n').map(line => line.slice(4, 5)), ['甲', '丁', '乙', '丙']);
  assert.equal(route.calls.length, 2);

  doc.replaceWithText(LONG_PARAGRAPHS.slice(0, 2).join('\n\n'));
  await goOn();
  const gap = draft().target.indexOf('\n\n');
  type('target', [{ from: gap, to: gap + 2, insert: ' ' }]);
  // A batch change that only adds characters, at several places of that one line, the last at its very end.
  type('target', [...draft().target.matchAll(/\./g)].map(({ index }) => ({ from: index + 1, to: index + 1, insert: ' (sic)' })));
  const renamed = draft().target;
  assert.equal(doc.resumableTranslate(), null, 'both units still have their translation');
  await goOn();
  assert.equal(draft().target, renamed);
  assert.equal(route.calls.length, 4);

  // A short text translated whole, then added to: going on asks for the added paragraph only.
  doc.replaceWithText('甲地。\n\n乙地。');
  await doc.translateInReview();
  doc.editText('source', '甲地。\n\n乙地。\n\n丙地。');
  assert.equal(doc.resumableTranslate(), 'known');
  await goOn();
  assert.deepEqual(draft().target.split('\n\n').map(line => line.slice(4, 5)), ['甲', '乙', '丙']);
  assert.equal(route.calls.length, 6);
  doc.dispose();
});

test('unknown-origin and human-edited translations are never auto-replaced, and a grouped reply never overwrites or auto-pairs concurrent typing', async () => {
  // 1. Unknown origin (two existing texts loaded side by side): editing source warns rewrite and never auto-replaces.
  const doc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: documentRoute().streamPost });
  load(doc, { source: '甲地。\n\n乙地。', target: 'User A.\n\nUser B.', direction: 'en', alignments: null });
  doc.editText('source', '甲地改。\n\n乙地。');
  assert.equal(doc.resumableTranslate(), null);
  doc.dispose();

  // 2. The response gives no per-paragraph boundaries.
  let release;
  const waiting = new Promise(resolve => { release = resolve; });
  const route = documentRoute(async text => {
    await waiting;
    return text.split('\n\n').map(line => `Model(${line})`).join('\n\n');
  });
  const liveDoc = createWorkbenchController({ onPoolRefresh: () => {}, streamPost: route.streamPost });
  liveDoc.editText('source', '甲。\n\n乙。\n\n丙。');
  await liveDoc.startTranslateRun();
  await waitUntil(() => route.calls.length === 1, 500);
  // User types a translation for the first paragraph while the whole 3-paragraph unit is in flight.
  typeInto(liveDoc, 'My first.');
  release();
  await waitUntil(() => !isRunActive(liveDoc.getSnapshot().run), 500);
  assert.equal(liveDoc.getSnapshot().run.phase, 'stopped');
  assert.equal(liveDoc.getSnapshot().draft.target, 'My first.');
  pairText(liveDoc, '甲。', 'My first.');
  await liveDoc.startTranslateRun();
  await waitUntil(() => liveDoc.getSnapshot().run.phase === 'done', 500);
  assert.deepEqual(route.calls.map(call => plan(call.body).text), ['甲。\n\n乙。\n\n丙。', '乙。\n\n丙。']);
  assert.equal(liveDoc.getSnapshot().draft.target, 'My first.\n\nModel(乙。)\n\nModel(丙。)');
  liveDoc.dispose();
});

test('reloading a tab keeps its own unfinished charge after another tab finishes', t => {
  const browser = browserStorage(t);
  const first = tabStorage();
  const other = tabStorage();
  const draft = { source: '今汐', target: '', direction: 'en', alignments: null };
  window.sessionStorage = first;
  const lost = translationNumber(true).take(draft, 1);
  window.sessionStorage = other;
  const second = translationNumber(true);
  const denied = second.take(draft, 1);
  denied.declined();
  assert.equal(denied.number, lost.number);
  assert.equal(browser.size, 1, 'a refusal cannot erase a previous undelivered result');
  const independent = second.take({ ...draft }, 1);
  assert.notEqual(independent.number, lost.number);
  independent.finish();
  assert.equal(browser.size, 1);
  const copy = second.take(draft, 1);
  assert.equal(copy.number, lost.number);
  copy.arrived();
  copy.finish();
  assert.equal(browser.size, 0);
  window.sessionStorage = first;
  const restored = translationNumber(true).take(draft, 1);
  assert.equal(restored.number, lost.number);
  restored.finish();
  assert.equal(translationNumber(true).pending(draft, 1), false);
});

test('manual correspondence binds the confirmed occurrence to the same scope on review, save and export in either direction', async () => {
  for (const [source, target] of [['今汐', 'Jinhsi'], ['Jinhsi', '今汐']]) {
    const requests = [];
    const doc = createWorkbenchController({ post: async (_, body) => {
      requests.push(body);
      return jsonResponse(reviewReportFor(body));
    } });
    doc.editText('source', source);
    doc.editText('target', target);
    const span = text => ({ start: 0, end: text.length, text });
    doc.recordAlignment(span(source), span(target));
    await doc.check();
    const finding = doc.getSnapshot().reports[0].report.findings[0];
    doc.choose(finding, finding.candidates[0]);
    await doc.check();
    const pair = [{ source: span(source), target: span(target) }];
    assert.deepEqual(requests[1].alignments, pair);
    assert.equal(requests[1].resolutions[0].mention_id, finding.id);
    assert.deepEqual(JSON.parse(doc.save().content).history.at(-1).alignments, pair);
    const result = JSON.parse(doc.exportResult().content);
    assert.deepEqual(result.alignments, pair);
    assert.equal(result.report_is_current, true);
    doc.recordAlignment(span(source), null, 'release');
    await doc.check();
    assert.equal(requests[2].resolutions, undefined);
    doc.dispose();
  }
});

test('a stream longer than native history can be undone, redone and switched out', async () => {
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    streamPost: async (_, body) => documentResponse(body, (_, unit, i) => 'Answer ' + i),
  });
  const source = Array.from({ length: MAX_UNDO + 2 }, (_, i) => '段' + i + '甲'.repeat(990) + '。').join('\n\n');
  doc.editText('source', source);
  const state = () => doc.session.saveStateJson(true);
  const start = state();
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done', 500);
  assert.equal(projection(doc.getSnapshot().draft).step, 2);
  const end = state();
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, '');
  assert.equal(state(), start);
  assert.equal(doc.redo(), true);
  assert.equal(state(), end);
  doc.replaceWithText('Other');
  doc.undo();
  assert.equal(state(), end);
  doc.undo();
  assert.equal(state(), start);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '');
  doc.dispose();
});

test('55 streamed units keep all 49 previous edits in the same native journal', async t => {
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    streamPost: async (_, body) => documentResponse(body, (_, unit, i) => 'Answer ' + i),
  });
  const current = () => projection(doc.getSnapshot().draft);
  const handle = doc.session;
  const save = t.mock.method(handle, 'saveStateJson');
  const source = Array.from({ length: 55 }, (_, i) => '段' + i + '甲'.repeat(990) + '。').join('\n\n');
  for (let i = 0; i < MAX_UNDO - 1; i++) doc.editText('source', i === MAX_UNDO - 2 ? source : String(i), { coalesce: false });
  doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done', 500);
  assert.equal(doc.getSnapshot().draft.target.split('\n\n').length, 55);
  assert.equal(current().step, MAX_UNDO);
  for (let i = MAX_UNDO - 1; i >= 0; i--) {
    doc.undo();
    assert.equal(doc.session, handle);
    assert.equal(current().step, i);
    assert.equal(doc.getSnapshot().draft.target, '');
  }
  assert.equal(doc.getSnapshot().draft.source, '');
  assert.equal(save.mock.callCount(), 0);
  doc.dispose();
});

test('a cancelled review and blocked translations send no requests while capabilities settle', async () => {
  const gate = deferred();
  const requests = [];
  const unexpected = async path => { requests.push(path); throw new Error('unexpected request'); };
  const doc = createWorkbenchController({ fetchCapabilities: () => gate.promise, post: unexpected, streamPost: unexpected });
  await doc.translateInReview();
  assert.equal(doc.getSnapshot().phase, 'idle');
  doc.editText('source', '今汐');
  doc.editText('target', 'Jinhsi');
  doc.setSendUserMemoryReferences(true);
  const caps = doc.loadCapabilities();
  const review = doc.check();
  assert.equal(doc.getSnapshot().phase, 'loading');
  // A translation that starts by mistake would itself wait for the capabilities gate.
  const translation = doc.translateInReview();
  assert.equal(doc.getSnapshot().translating, false);
  await translation;
  assert.equal(doc.getSnapshot().phase, 'loading');
  // Revoking consent aborts the request without invalidating the document generation.
  const generation = doc.getSnapshot().generation;
  doc.setSendUserMemoryReferences(false);
  assert.equal(doc.getSnapshot().generation, generation);
  assert.equal(doc.getSnapshot().inFlight, false);
  gate.resolve([]);
  await Promise.all([caps, review]);
  assert.deepEqual(requests, []);
  doc.dispose();
});

test('a stale report cannot confirm a choice, revise a missing span or replace a still matching target', async () => {
  const doc = createWorkbenchController({ post: async (_, body) => jsonResponse(reviewReportFor(body)) });
  load(doc, { source: '今汐与声骸', target: 'Jinhsi and something', direction: 'en', alignments: null });
  await doc.check();
  const [found, missing] = doc.getSnapshot().reports.at(-1).report.findings;
  const replacement = { ...found.candidates[0], en: 'Changed' };
  assert.equal(doc.isRevisionEligible(found, found.candidates[0]), false);
  assert.equal(doc.isRevisionEligible(missing, missing.candidates[0]), true);
  doc.choose(found, found.candidates[0]);
  assert.equal(doc.canConfirmChoice(0), true);
  assert.equal(doc.canConfirmChoice(1), false);
  doc.editText('source', '今汐与声骸。');
  assert.equal(doc.confirmChoice(0), false);
  assert.equal(doc.isRevisionEligible(missing, missing.candidates[0]), false);
  doc.replaceTerm(found, replacement);
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi and something');
  doc.undo();
  doc.editText('target', 'Jinhsi and something else');
  doc.replaceTerm(found, replacement);
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi and something else');
  doc.dispose();
});

test('checkDocument distinguishes NetworkError (networkFailed) from generic thrown failures (requestFailed)', async () => {
  let cause = new NetworkError('offline');
  let refreshes = 0;
  const doc = createWorkbenchController({
    post: async () => { throw cause; },
    onPoolRefresh: () => { refreshes += 1; },
  });
  doc.editText('source', '今汐。');
  doc.editText('target', 'Jinhsi.');

  await doc.check();
  assert.equal(doc.getSnapshot().phase, 'error');
  assert.deepEqual(doc.getSnapshot().error, { code: 'networkFailed' });
  assert.equal(refreshes, 1);

  cause = new Error('unexpected parse failure');
  await doc.check();
  assert.equal(doc.getSnapshot().phase, 'error');
  assert.deepEqual(doc.getSnapshot().error, { code: 'requestFailed' });
  assert.equal(refreshes, 2);
  doc.dispose();
});

test('narrow root/editor/translate selectors stay silent and draft text stays unmaterialized across continuous CM6 keystrokes', async () => {
  const srt = Array.from({ length: 24 }, (_, i) => {
    const start = `00:00:${String(i * 2).padStart(2, '0')},000`;
    const end = `00:00:${String(i * 2 + 1).padStart(2, '0')},500`;
    return `${i + 1}\n${start} --> ${end}\n第${i + 1}段：${'今汐守护今州城。'.repeat(16)}`;
  }).join('\n\n');
  const doc = createWorkbenchController({ clock: makeClock(), onPoolRefresh: () => {}, fetchCapabilities: async () => [] });
  const imported = await doc.importFile({
    name: 'episode.srt',
    size: Buffer.byteLength(srt),
    arrayBuffer: async () => Buffer.from(srt),
  });
  assert.equal(imported.status, 'imported');
  const initialSource = doc.getSnapshot().draft.source;
  const initialTarget = initialSource.replaceAll('今汐守护今州城。', 'Jinhsi guards Jinzhou. ');
  doc.editText('target', initialTarget);

  let coreCalls = 0;
  let editorPaneCalls = 0;
  let translateRunCalls = 0;
  let nonTypingCalls = 0;
  let prevSnap = doc.getSnapshot();

  const u1 = doc.subscribeSelector(selectWorkspaceCore, () => { coreCalls += 1; }, shallowEqual);
  const u2 = doc.subscribeSelector(selectEditorPaneSnapshot, () => { editorPaneCalls += 1; }, shallowEqual);
  const u3 = doc.subscribeSelector(s => selectTranslateRun(doc, s), () => { translateRunCalls += 1; }, shallowEqual);
  const u4 = doc.subscribe(() => {
    const next = doc.getSnapshot();
    if (hasNonTypingReviewChange(prevSnap, next)) nonTypingCalls += 1;
    prevSnap = next;
  });

  // Prime first edit so history/canUndo transitions once if needed, then verify continuous typing is completely silent.
  doc.editText('source', { ranges: [{ from: 10, to: 10, insert: '甲' }] });
  let srtReadTextCalls = 0;
  const origSrtReadText = doc.session.readText.bind(doc.session);
  doc.session.readText = side => {
    srtReadTextCalls += 1;
    return origSrtReadText(side);
  };
  coreCalls = 0;
  editorPaneCalls = 0;
  translateRunCalls = 0;
  nonTypingCalls = 0;
  prevSnap = doc.getSnapshot();

  for (let i = 0; i < 12; i += 1) {
    doc.editText('source', { ranges: [{ from: 11 + i, to: 11 + i, insert: '字' }] });
  }
  assert.equal(srtReadTextCalls, 0, 'structured SRT continuous typing must not call session.readText');
  assert.equal(coreCalls, 0, 'OpenWorkspace core selector must not fire during continuous CM6 typing');
  assert.equal(editorPaneCalls, 0, 'WorkspaceEditorPane selector must not fire during continuous CM6 typing');
  assert.equal(translateRunCalls, 0, 'TranslateRun selector must not fire during continuous CM6 typing');
  assert.equal(nonTypingCalls, 0, 'hasNonTypingReviewChange must remain false during continuous CM6 typing');

  // Verify the edited draft stays an unmaterialized LiveDraft with own enumerable getters.
  const latestDraft = doc.getSnapshot().draft;
  assert.equal(typeof Object.getOwnPropertyDescriptor(latestDraft, 'source')?.get, 'function', 'CM6 direct edit must keep draft.source unmaterialized');
  // Undo and redo directly from an unmaterialized LiveDraft must replay the exact pre/post-edit text.
  doc.editText('source', { ranges: [{ from: 23, to: 23, insert: '尾' }] }, { coalesce: false });
  assert.equal(typeof Object.getOwnPropertyDescriptor(doc.getSnapshot().draft, 'source')?.get, 'function');
  doc.undo();
  const expectedAfterTwelve = `${initialSource.slice(0, 10)}甲${'字'.repeat(12)}${initialSource.slice(10)}`;
  assert.equal(doc.getSnapshot().draft.source, expectedAfterTwelve);
  doc.redo();
  assert.equal(doc.getSnapshot().draft.source, `${initialSource.slice(0, 10)}甲${'字'.repeat(12)}尾${initialSource.slice(10)}`);
  assert.throws(() => latestDraft.source, /superseded or freed/u, 'superseded LiveDraft fails closed instead of replaying stale text');

  u1(); u2(); u3(); u4();
  doc.dispose();
});

test('continuous CM6 typing after long translation triggers zero session.readText calls across all mounted selectors', async () => {
  const route = documentRoute(text => `EN(${text.slice(0, 16)})`);
  const doc = createWorkbenchController({ initialMode: 'manuscript', streamPost: route.streamPost, onPoolRefresh: () => {} });
  const longSource = Array.from({ length: 16 }, (_, i) => `第${i + 1}段：${'今汐在今州城巡查共鸣异常并记录数据。'.repeat(60)}`).join('\n\n');
  assert.ok(longSource.length > 17_000);
  doc.editText('source', longSource);
  await doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');
  assert.equal(doc.translateRunMatches(), true);
  assert.equal(doc.holdsFinishedTranslation(), true);

  let readTextCalls = 0;
  const origReadText = doc.session.readText.bind(doc.session);
  doc.session.readText = side => {
    readTextCalls += 1;
    return origReadText(side);
  };

  let prevSnap = doc.getSnapshot();
  const unsubs = [
    doc.subscribeSelector(selectWorkspaceCore, () => {}, shallowEqual),
    doc.subscribeSelector(selectEditorPaneSnapshot, () => {}, shallowEqual),
    doc.subscribeSelector(s => selectTranslateRun(doc, s), () => {}, shallowEqual),
    doc.subscribeSelector(s => matchingSave(s, s.importedCanonical, s.downloadedCanonical, null), () => {}),
    doc.subscribeSelector(() => doc.canResumeTranslateRun(), () => {}),
    doc.subscribeSelector(() => doc.holdsFinishedTranslation(), () => {}),
    doc.subscribeSelector(s => ({ s: sourceChars(s.draft), t: targetChars(s.draft) }), () => {}, shallowEqual),
    doc.subscribe(() => {
      const live = doc.getSnapshot();
      hasNonTypingReviewChange(prevSnap, live);
      prevSnap = live;
    }),
  ];

  // Type 12 characters into the translated manuscript (both target and source edits).
  for (let i = 0; i < 6; i += 1) {
    doc.editText('target', { ranges: [{ from: 5 + i, to: 5 + i, insert: 'x' }] });
  }
  for (let i = 0; i < 6; i += 1) {
    doc.editText('source', { ranges: [{ from: 10 + i, to: 10 + i, insert: '字' }] });
  }
  assert.equal(readTextCalls, 0, 'session.readText must not be called during continuous typing after long translation');
  assert.equal(doc.translateRunMatches(), false);
  assert.equal(doc.holdsFinishedTranslation(), false);
  assert.equal(readTextCalls, 0);

  for (const unsub of unsubs) unsub();
  doc.dispose();
});

test('exhausted quota translationClosed selector updates on equal-length target edits and blocks live retranslate', async () => {
  const emptyPool = {
    kind: 'success',
    data: {
      translation_enabled: true,
      translations: { remaining: 0, limit: 60 },
      characters: { remaining: 0, limit: 50_000 },
      reviews: { remaining: 60, limit: 60 },
    },
  };
  let calls = 0;
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    streamPost: async () => {
      calls += 1;
      throw new NetworkError('interrupted mid-replace');
    },
  });
  const src = '今汐守望今州。';
  const tgt = 'Jinhsi watches Jinzhou.';
  doc.editText('source', src);
  doc.editText('target', tgt);
  // Start an explicit replacement that fails mid-flight, leaving an owed replacement receipt for `(src, tgt)`.
  await doc.retranslate();
  assert.equal(calls, 1);
  assert.equal(doc.translationClosed(emptyPool), false, 'owed replacement receipt keeps retry open even when pool is empty');

  const states = [];
  const unsub = doc.subscribeSelector(() => doc.translationClosed(emptyPool), next => states.push(next));

  // Equal-length edit to target invalidates the owed replacement receipt even though hasTarget/length stay unchanged.
  doc.editText('target', { ranges: [{ from: 0, to: 1, insert: 'j' }] });
  assert.deepEqual(states, [true], 'boolean translationClosed selector must fire on equal-length edit');
  assert.equal(doc.translationClosed(emptyPool), true);

  // Live re-evaluation at click time prevents any request when quota is closed.
  await doc.retranslate({ translationClosed: doc.translationClosed(emptyPool) });
  assert.equal(calls, 1);

  unsub();
  doc.dispose();
});

test('async copy receipt ignores stale clipboard resolution and boolean copy selector stays silent on source typing', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.editText('source', '今汐。');
  doc.editText('target', 'Jinhsi.');

  // Race 1: target changes while clipboard write is in flight -> late resolution must not install stale receipt.
  let copy = null;
  const startRev = doc.getSnapshot().targetRevision;
  const pendingClipboard = deferred();
  const copyPromise = (async () => {
    await pendingClipboard.promise;
    if (doc.getSnapshot().targetRevision === startRev) copy = { targetRevision: startRev, result: 'done' };
  })();
  doc.editText('target', 'Jinhsi updated.');
  pendingClipboard.resolve();
  await copyPromise;
  assert.equal(copy, null, 'stale async clipboard completion must not record copied receipt');

  // Race 2: valid copy receipt stays active across source edits with zero selector fires, then clears once on target edit.
  const rev2 = doc.getSnapshot().targetRevision;
  let selectorFires = 0;
  let latestMatches = true;
  const unsub = doc.subscribeSelector(
    s => s.targetRevision === rev2,
    matches => {
      selectorFires += 1;
      latestMatches = matches;
    },
  );
  doc.editText('source', { ranges: [{ from: 1, to: 1, insert: '甲' }] });
  doc.editText('source', { ranges: [{ from: 2, to: 2, insert: '乙' }] });
  assert.equal(selectorFires, 0, 'source typing must not fire copy-match selector');
  assert.equal(latestMatches, true);

  doc.editText('target', { ranges: [{ from: 0, to: 0, insert: 'A ' }] });
  assert.equal(selectorFires, 1, 'first target edit clears copy-match selector once');
  assert.equal(latestMatches, false);

  doc.editText('target', { ranges: [{ from: 0, to: 0, insert: 'B ' }] });
  assert.equal(selectorFires, 1, 'subsequent target edits must not re-fire copy-match selector');

  unsub();
  doc.dispose();
});

test('5,000 cross-side CM6 edits never nest unedited-side lazy getters or overflow stack on save/read', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  doc.editText('source', '今汐。');
  doc.editText('source', { ranges: [{ from: 0, to: 0, insert: '甲' }] });
  for (let i = 0; i < 5000; i += 1) {
    void doc.getSnapshot().draft.target;
    doc.editText('target', { ranges: [{ from: i, to: i, insert: '译' }] }, { coalesce: false });
  }
  const saved = doc.save();
  assert.notEqual(saved, null, 'save() must succeed after 5,000 cross-side edits');
  assert.equal(doc.getSnapshot().draft.source, '甲今汐。');
  assert.equal(doc.getSnapshot().draft.target, '译'.repeat(5000));

  // Alternating unmaterialized edits on both sides must also respect per-side depth caps independently.
  const alt = createWorkbenchController({ initialMode: 'manuscript' });
  alt.editText('source', 'A');
  alt.editText('target', 'B');
  for (let i = 0; i < 300; i += 1) {
    alt.editText('source', { ranges: [{ from: 1 + i, to: 1 + i, insert: 's' }] }, { coalesce: false });
    alt.editText('target', { ranges: [{ from: 1 + i, to: 1 + i, insert: 't' }] }, { coalesce: false });
  }
  assert.equal(alt.getSnapshot().draft.source, `A${'s'.repeat(300)}`);
  assert.equal(alt.getSnapshot().draft.target, `B${'t'.repeat(300)}`);

  doc.dispose();
  alt.dispose();
});

test('selectDocumentPromptReference checks revisions with zero draft.source/target reads', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  doc.editText('source', '今汐守望今州。');
  doc.editText('target', 'Jinhsi watches Jinzhou.');
  const live = doc.getSnapshot();
  let draftReads = 0;
  const guardedDraft = {
    direction: live.draft.direction,
    alignments: live.draft.alignments,
    get source() { draftReads += 1; return '今汐守望今州。'; },
    get target() { draftReads += 1; return 'Jinhsi watches Jinzhou.'; },
  };
  const docRef = {
    scope: 'document',
    segmentIndex: null,
    entryKind: 'single',
    translationKind: 'llm',
    sourceText: '今汐守望今州。',
    targetText: 'Jinhsi watches Jinzhou.',
    sourceRevision: live.sourceRevision,
    targetRevision: live.targetRevision,
    references: { calls: [], items: [], knowledge_revisions: [], truncated: false },
    requestId: 'req-1',
  };
  const current = selectDocumentPromptReference({ ...live, draft: guardedDraft, documentPromptReference: docRef });
  assert.deepEqual(current, { docRef, stale: false });
  assert.equal(draftReads, 0, 'matching revisions must not materialize draft.source or draft.target');

  const stale = selectDocumentPromptReference({
    ...live,
    draft: guardedDraft,
    targetRevision: live.targetRevision + 1,
    documentPromptReference: docRef,
  });
  assert.deepEqual(stale, { docRef, stale: true });
  assert.equal(draftReads, 0, 'mismatched revisions must not materialize draft.source or draft.target');
  doc.dispose();
});

test('collapsed Pairing overview skips session.overview during typing and refreshes on structural or stale transitions', async () => {
  const route = documentRoute(text => `EN(${text.slice(0, 8)})`);
  const doc = createWorkbenchController({ initialMode: 'manuscript', streamPost: route.streamPost, onPoolRefresh: () => {} });
  doc.editText('source', '第一段。\n\n第二段。\n\n第三段。');
  await doc.startTranslateRun();
  await waitUntil(() => doc.getSnapshot().run.phase === 'done');

  const { session } = projection(doc.getSnapshot().draft);
  let overviewCalls = 0;
  const origOverview = session.overview.bind(session);
  session.overview = () => { overviewCalls += 1; return origOverview(); };

  let prev = doc.getSnapshot();
  assert.deepEqual(pairingOverviewSummary(prev.draft), { proposed: 0, unresolved: 0, omitted: 0 });
  assert.equal(overviewCalls, 0, 'fully linked clean draft resolves overview from stats without calling session.overview');

  // Continuous typing inside a linked target paragraph must not trigger immediate or debounced overview refresh.
  for (let i = 0; i < 8; i += 1) {
    doc.editText('target', { ranges: [{ from: 3 + i, to: 3 + i, insert: 'a' }] });
    const next = doc.getSnapshot();
    assert.equal(hasPairingOverviewChange(prev, next), false, `linked target keystroke ${i} must not trigger immediate overview`);
    assert.equal(shouldDebouncePairingOverview(prev, next), false, `linked target keystroke ${i} must not schedule debounced overview`);
    prev = next;
  }
  assert.equal(overviewCalls, 0);

  // Confirming and then editing source makes the unit stale once; subsequent keystrokes in that stale unit stay silent.
  const confirmed = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  confirmed.editText('source', '第一段。\n\n第二段。\n\n第三段。');
  confirmed.editText('target', 'First.\n\nSecond.\n\nThird.');
  assert.equal(confirmed.confirmOrder(confirmed.getSnapshot().draft), true);
  const confirmedSession = projection(confirmed.getSnapshot().draft).session;
  let confirmedOverviewCalls = 0;
  const origConfirmedOverview = confirmedSession.overview.bind(confirmedSession);
  confirmedSession.overview = () => { confirmedOverviewCalls += 1; return origConfirmedOverview(); };
  prev = confirmed.getSnapshot();
  confirmed.editText('source', { ranges: [{ from: 1, to: 1, insert: '甲' }] });
  let next = confirmed.getSnapshot();
  assert.equal(hasPairingOverviewChange(prev, next), true, 'transitioning a confirmed unit to stale must refresh overview');
  assert.equal(pairingOverviewSummary(next.draft).unresolved, 1);
  const callsAfterStale = confirmedOverviewCalls;
  prev = next;

  confirmed.editText('source', { ranges: [{ from: 2, to: 2, insert: '乙' }] });
  next = confirmed.getSnapshot();
  assert.equal(hasPairingOverviewChange(prev, next), false, 'further typing inside an already-stale linked unit must not re-scan overview');
  assert.equal(shouldDebouncePairingOverview(prev, next), false);
  assert.equal(confirmedOverviewCalls, callsAfterStale);
  confirmed.dispose();

  // Unlinked document: typing 'T' after trailing blank line ("One.\n\n") starts paragraph 2 and must schedule refresh (proposed 0 -> 2).
  const unlinked = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  unlinked.editText('source', '甲。\n\n乙。');
  unlinked.editText('target', 'One.\n\n');
  prev = unlinked.getSnapshot();
  assert.equal(pairingOverviewSummary(prev.draft).proposed, 0);
  unlinked.editText('target', { ranges: [{ from: 6, to: 6, insert: 'T' }] });
  next = unlinked.getSnapshot();
  assert.equal(shouldDebouncePairingOverview(prev, next), true, 'typing first char of new unlinked target paragraph must schedule overview refresh');
  assert.equal(pairingOverviewSummary(next.draft).proposed, 2);

  // Source typing inside an existing unlinked paragraph must not schedule target-driven overview debounce.
  prev = next;
  unlinked.editText('source', { ranges: [{ from: 1, to: 1, insert: '字' }] });
  next = unlinked.getSnapshot();
  assert.equal(hasPairingOverviewChange(prev, next), false);
  assert.equal(shouldDebouncePairingOverview(prev, next), false);

  doc.dispose();
  unlinked.dispose();
});

test('computeReviewAttention and its triggers cover closed-panel badge, askedToCheck clear, quickReply, and 2000-char isLong boundary', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  const p = '今汐在今州城巡查共鸣异常。'.repeat(65);
  doc.editText('source', `${p}\n\n${p}\n\n${p}`);
  doc.editText('target', 'One.\n\nTwo.\n\nThree.\n\nFour.');
  const snap = doc.getSnapshot();
  const baseOpts = {
    consistencyState: null,
    scanRetry: 0,
    termbaseEntries: [],
    lookupMatches: [],
    askedToCheck: null,
  };

  // Before the user opens review, badge shows 1 while editor mismatch notice stays hidden.
  assert.deepEqual(computeReviewAttention(doc, snap, baseOpts), {
    count: 1,
    manualSplits: 0,
    manualDetail: null,
  });

  // Once the user asks to check this draft info, mismatch notice shows paragraph counts when closed.
  const askedInfo = projection(snap.draft).info;
  const asked = computeReviewAttention(doc, snap, { ...baseOpts, askedToCheck: askedInfo });
  assert.deepEqual(asked, {
    count: 1,
    manualSplits: 1,
    manualDetail: { kind: 'counts', sp: 3, tp: 4 },
  });

  // Typing after askedToCheck invalidates `askedInfo` immediately so the mismatch banner collapses without waiting.
  doc.editText('target', { ranges: [{ from: 0, to: 0, insert: '!' }] });
  const afterType = doc.getSnapshot();
  assert.equal(shouldImmediateReviewAttention(snap, afterType, askedInfo), true);
  assert.deepEqual(computeReviewAttention(doc, afterType, { ...baseOpts, askedToCheck: askedInfo }), {
    count: 1,
    manualSplits: 0,
    manualDetail: null,
  });

  // Crossing the 2,000-char isLong boundary or changing quickReply triggers immediate badge recomputation.
  const border = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  border.editText('source', '甲'.repeat(2000));
  const at2000 = border.getSnapshot();
  border.editText('source', { ranges: [{ from: 2000, to: 2000, insert: '乙' }] });
  const at2001 = border.getSnapshot();
  assert.equal(shouldImmediateReviewAttention(at2000, at2001, null), true, 'crossing isLong boundary must recompute immediately');
  assert.equal(
    shouldImmediateReviewAttention({ ...at2000, quickReply: { kind: 'llm', direction: 'en', dictionaryMiss: false, requestId: null } }, at2000, null),
    true,
    'quickReply transitions must recompute immediately',
  );
  assert.equal(shouldDebounceReviewAttention(at2000, at2001, null), false, 'blank-target typing without active checks stays silent in debounce');

  doc.dispose();
  border.dispose();
});

test('syncSettledSlice prevents freed-session leaks across document replacement', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  doc.editText('source', '今汐在今州。');
  doc.editText('target', 'Jinhsi in Jinzhou.');

  // Load a second document (epoch 1), edit it so it holds a live native session, and close the review panel.
  load(doc, { source: '椿在黑海岸。', target: 'Camellya at the Black Shores.', direction: 'en', alignments: null });
  doc.editText('target', 'Camellya at the Black Shores!');
  const epoch1 = doc.getSnapshot();
  assert.ok(summary(epoch1.draft), 'active draft holds a live native session');
  let settled = syncSettledSlice({ snap: epoch1, value: epoch1, active: true }, epoch1, false, s => s, Object.is);
  assert.equal(settled.active, false);
  assert.equal(settled.snap, epoch1);

  // Undo back past the replacement and edit to drop epoch1 from redo future, freeing epoch1.draft's native session.
  doc.undo();
  doc.undo();
  doc.editText('source', '长离在乘霄山。');
  const liveAfterRelease = doc.getSnapshot();
  assert.notEqual(liveAfterRelease.documentEpoch, epoch1.documentEpoch);
  assert.throws(() => projection(epoch1.draft).overview, /freed/u, 'evicted document draft must hold a freed native session');
  assert.ok(summary(liveAfterRelease.draft), 'current document draft must hold a live native session');

  // While closed, syncSettledSlice does not call `read` and never touches freed epoch1.draft.
  let readCalls = 0;
  const stillClosed = syncSettledSlice(settled, liveAfterRelease, false, s => { readCalls += 1; return s; }, Object.is);
  assert.equal(stillClosed, settled);
  assert.equal(readCalls, 0);

  // Reopening the panel synchronously aligns to the live epoch on the first active render with zero reads on epoch1.draft.
  settled = syncSettledSlice(settled, liveAfterRelease, true, s => { readCalls += 1; return s; }, Object.is);
  assert.equal(readCalls, 1);
  assert.equal(settled.active, true);
  assert.equal(settled.snap, liveAfterRelease);
  assert.equal(settled.value, liveAfterRelease);
  assert.doesNotThrow(() => projection(settled.value.draft).overview, 'reopened panel immediately reads the live session');
  assert.throws(() => projection(epoch1.draft).overview, /freed/u, 'freed draft session must remain untouched without reopening');

  // Active panel across another replacement also aligns synchronously to the new epoch.
  load(doc, { source: '守岸人在泰缇斯。', target: 'Shorekeeper in Tethys.', direction: 'en', alignments: null });
  const epochNext = doc.getSnapshot();
  assert.notEqual(epochNext.documentEpoch, settled.snap.documentEpoch);
  const aligned = syncSettledSlice(settled, epochNext, true, s => s, Object.is);
  assert.equal(aligned.snap, epochNext);
  assert.equal(aligned.value, epochNext);

  // Active panel also aligns synchronously when same-epoch typing supersedes settled.snap.draft.
  doc.editText('source', { ranges: [{ from: 0, to: 0, insert: '✨' }] });
  const typedLive = doc.getSnapshot();
  assert.equal(typedLive.documentEpoch, aligned.snap.documentEpoch);
  const resynced = syncSettledSlice(aligned, typedLive, true, s => s, Object.is);
  assert.equal(resynced.snap, typedLive);
  assert.doesNotThrow(() => resynced.value.draft.source);

  doc.dispose();
});

test('Clean-2 regressions: checkpoint eviction preserves linked ownership, enumerable LiveDraft clones, long select+CM6 typing, omit invalidates staged resume, and readSlice clamps bounds', async () => {
  // 1. Evicted checkpoint saves manuscript before materializing and releases old session without leaking.
  const cpDoc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {}, fetchCapabilities: async () => [] });
  cpDoc.editText('source', '今汐。\n\n长离。');
  cpDoc.editText('target', 'Jinhsi.\n\nChangli.');
  assert.equal(cpDoc.confirmOrder(cpDoc.getSnapshot().draft), true);
  assert.equal(projection(cpDoc.getSnapshot().draft).info.linked, true);
  cpDoc.replaceWithText('第二份稿件。');
  const cpEntry = cpDoc.getSnapshot().documentCheckpoint?.entry;
  assert.ok(cpEntry);
  for (let i = 0; i < MAX_UNDO + 5; i += 1) {
    cpDoc.editText('source', `第二份稿件 ${i}`, { coalesce: false });
  }
  assert.equal(summary(cpEntry.draft), undefined, 'evicted checkpoint draft must be plain materialized data with no leaked session');
  assert.equal(cpDoc.restoreDocumentCheckpoint(), true);
  assert.equal(projection(cpDoc.getSnapshot().draft).info.linked, true, 'restored checkpoint must keep linked ownership');

  // 2. LiveDraft own enumerable getters preserve source/target across spread, Object.assign, JSON.stringify and structuredClone.
  cpDoc.editText('source', { ranges: [{ from: 0, to: 0, insert: '✨' }] });
  const live = cpDoc.getSnapshot().draft;
  assert.equal(typeof Object.getOwnPropertyDescriptor(live, 'source')?.get, 'function');
  assert.equal({ ...live }.source, '✨今汐。\n\n长离。');
  assert.equal(Object.assign({}, live).target, 'Jinhsi.\n\nChangli.');
  assert.equal(JSON.parse(JSON.stringify(live)).source, '✨今汐。\n\n长离。');
  assert.equal(structuredClone(live).target, 'Jinhsi.\n\nChangli.');
  cpDoc.dispose();

  // 3. >2,000-char Chinese manuscript with selectLongSegment(0) followed by direct CM6 keystroke does not throw.
  const longDoc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {}, fetchCapabilities: async () => [] });
  longDoc.editText('source', `${'今汐守护今州城。'.repeat(280)}`);
  longDoc.selectLongSegment(0);
  assert.doesNotThrow(() => longDoc.editText('source', { ranges: [{ from: 0, to: 0, insert: '新' }] }));
  assert.equal(longDoc.getSnapshot().draft.source.startsWith('新今汐'), true);
  longDoc.dispose();

  // 4. recordAlignment(..., 'omit') invalidates paused staged translate run despite unchanged text revisions.
  let releaseFirst;
  let calls = 0;
  const omitDoc = createWorkbenchController({
    initialMode: 'manuscript',
    initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION],
    onPoolRefresh: () => {},
    streamPost: async (_path, body, signal) => {
      calls += 1;
      if (calls === 1) {
        await new Promise((resolve, reject) => {
          releaseFirst = resolve;
          signal?.addEventListener('abort', () => reject(Object.assign(new Error('aborted'), { name: 'AbortError' })), { once: true });
        });
      }
      return documentRoute(t => `EN(${t})`).streamPost(_path, body, signal);
    },
  });
  const p1 = `甲一${'字'.repeat(1100)}。`;
  const p2 = `乙二${'字'.repeat(1100)}。`;
  omitDoc.editText('source', `${p1}\n\n${p2}`);
  omitDoc.editText('target', 'One.\n\nTwo.');
  assert.equal(omitDoc.confirmOrder(omitDoc.getSnapshot().draft), true);
  void omitDoc.retranslate();
  await waitUntil(() => omitDoc.getSnapshot().run.phase === 'running');
  omitDoc.pauseRun();
  releaseFirst?.();
  await waitUntil(() => omitDoc.getSnapshot().run.phase === 'paused' && !isRunActive(omitDoc.getSnapshot().run));
  assert.equal(omitDoc.canResumeTranslateRun(), true);
  assert.equal(omitDoc.recordAlignment({ start: 0, end: p1.length, text: p1 }, null, 'omit'), true);
  assert.equal(omitDoc.canResumeTranslateRun(), false, 'omitting a unit must invalidate paused staged retranslate');
  omitDoc.undo();
  assert.equal(omitDoc.canResumeTranslateRun(), true, 'undoing back to the staged baseline restores resumability via stateDigest');
  omitDoc.dispose();

  // 5. readSlice clamps out-of-bounds and inverted spans cleanly on both live session and plain drafts.
  const sliceDoc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {}, fetchCapabilities: async () => [] });
  sliceDoc.editText('source', '😀今汐');
  const liveSlice = sliceDoc.getSnapshot().draft;
  assert.equal(readSlice(liveSlice, 'source', 0, 99), '😀今汐');
  assert.equal(readSlice(liveSlice, 'source', 10, 20), '');
  assert.equal(readSlice(liveSlice, 'source', 2, 1), '');
  assert.equal(readSlice(liveSlice, 'source', -5, 2), '😀今');
  assert.equal(readSlice({ source: '😀今汐', target: '', direction: null, alignments: null }, 'source', 10, 20), '');
  sliceDoc.dispose();
});

test('checkDocument maps thrown NetworkError and plain Error to networkFailed and requestFailed', async () => {
  const errors = [new NetworkError('offline'), new Error('boom')];
  const doc = createWorkbenchController({
    initialCapabilities: ['review-v2'],
    onPoolRefresh: () => {},
    post: async path => {
      assert.equal(path, '/api/reviews');
      throw errors.shift();
    },
  });
  doc.editText('source', '今汐在今州。');
  doc.editText('target', 'Jinhsi is in Jinzhou.');

  await doc.check();
  assert.equal(doc.getSnapshot().phase, 'error');
  assert.equal(doc.getSnapshot().inFlight, false);
  assert.deepEqual(doc.getSnapshot().error, { code: 'networkFailed' });

  await doc.check();
  assert.equal(doc.getSnapshot().phase, 'error');
  assert.equal(doc.getSnapshot().inFlight, false);
  assert.deepEqual(doc.getSnapshot().error, { code: 'requestFailed' });

  doc.dispose();
});
