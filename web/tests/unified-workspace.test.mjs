// The one document workspace: its mode rules, quick translation through the shared document, redo in the snapshot, IME
// composition against the base semantic state, and the runtime store that reads pool, capabilities and meta once per page.
import assert from 'node:assert/strict';
import test from 'node:test';
import { materializeDraft } from '../lib/draft-ownership.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { RuntimeStore } from '../lib/runtime-store.ts';
import { addSegmentResult, emptySemantic, placedOccurrence, semanticSegmentViews } from '../lib/semantic-state.js';
import { revisionOf } from '../lib/review-report.js';
import { directionOf } from '../lib/direction.js';
import { buildSegmentStatusRows } from '../lib/workbench-segment-filter.ts';
import { documentRoute } from './helpers/document-fake.mjs';

const quiet = { setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {} };
const clock = (now = 1_700_000_000_000) => ({ now: () => now, ...quiet });
function controller(options = {}) {
  return createWorkbenchController({ clock: clock(), onPoolRefresh: () => {}, fetchCapabilities: async () => [], ...options });
}
function load(doc, draft) {
  doc.replaceWithWorkfile({ draft, choices: [], reports: [], semantic: emptySemantic(), importedBody: null });
}

test('a new workspace opens in quick mode with automatic direction', () => {
  const doc = controller();
  const s = doc.getSnapshot();
  assert.equal(s.workspaceMode, 'quick');
  assert.equal(s.draft.direction, null);
  assert.equal(s.redoCount, 0);
  doc.dispose();
});

test('typing past the one-request limit switches to manuscript in place, keeps the text and history, and never switches back', () => {
  const doc = controller();
  doc.editText('source', '短句。');
  const long = '甲'.repeat(2001);
  doc.editText('source', long);
  let s = doc.getSnapshot();
  assert.equal(s.workspaceMode, 'manuscript');
  assert.equal(s.notice, 'switchedToManuscript');
  assert.equal(s.draft.source, long);
  assert.equal(s.history.length, 2);
  // Quick cannot hold a long document.
  assert.equal(doc.setWorkspaceMode('quick'), false);
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  // Shortening it does not switch back on its own; the user may.
  doc.undo();
  s = doc.getSnapshot();
  assert.equal(s.draft.source, '短句。');
  assert.equal(s.workspaceMode, 'manuscript');
  assert.equal(doc.setWorkspaceMode('quick'), true);
  assert.equal(doc.getSnapshot().workspaceMode, 'quick');
  doc.dispose();
});

test('a long translation side also switches, and an imported manuscript opens in manuscript mode', () => {
  const doc = controller();
  doc.editText('target', 'a'.repeat(2001));
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  doc.setWorkspaceMode('quick');
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  const other = controller();
  load(other, { source: '今汐。', target: 'Jinhsi.', direction: 'en', alignments: null });
  assert.equal(other.getSnapshot().workspaceMode, 'manuscript');
  assert.equal(other.getSnapshot().notice, 'imported');
  doc.dispose();
  other.dispose();
});

test('quick translation with automatic direction sends no target language and adopts the detected one in the same undo step', async () => {
  const route = documentRoute(() => '今汐', { kind: 'exact', requestId: 'req-1' });
  const doc = controller({ streamPost: route.streamPost });
  doc.editText('source', 'Jinhsi');
  await doc.translateInReview();
  assert.deepEqual(route.calls.map(({ path, body }) => [path, body.source, body.to]), [['/api/documents/translations', 'Jinhsi', undefined]]);
  let s = doc.getSnapshot();
  assert.equal(s.draft.target, '今汐');
  assert.equal(directionOf(s.draft), 'zh');
  assert.deepEqual(s.quickReply, { kind: 'exact', direction: 'zh', dictionaryMiss: false, requestId: 'req-1' });
  assert.equal(s.workspaceMode, 'quick');
  // One undo removes the translation; the detected direction was never stored as a pick.
  doc.undo();
  s = doc.getSnapshot();
  assert.equal(s.draft.target, '');
  assert.equal(s.draft.direction, null);
  assert.equal(s.redoCount, 1);
  doc.redo();
  s = doc.getSnapshot();
  assert.equal(s.draft.target, '今汐');
  assert.equal(directionOf(s.draft), 'zh');
  assert.equal(s.redoCount, 0);
  doc.dispose();
});

test('an identical import or hand edit owns no previous reply, but undo restores its attribution', async () => {
  const route = documentRoute(() => 'Jinhsi.', { kind: 'llm', requestId: 'named' });
  const doc = controller({ streamPost: route.streamPost });
  doc.editText('source', '今汐。');
  await doc.translateInReview();
  const reply = () => doc.getSnapshot().quickReply?.requestId;
  assert.equal(reply(), 'named');
  load(doc, { source: '今汐。', target: 'Jinhsi.', direction: 'en', alignments: null });
  assert.equal(reply(), undefined);
  assert.equal(doc.holdsFinishedTranslation(), false);
  assert.equal(doc.retranslationNeedsConfirm(), true);
  doc.undo();
  assert.equal(reply(), 'named');
  doc.editText('target', 'Jinhsi!', { coalesce: false });
  doc.editText('target', 'Jinhsi.', { coalesce: false });
  assert.equal(doc.holdsFinishedTranslation(), false);
  assert.equal(doc.retranslationNeedsConfirm(), true);
  doc.undo();
  doc.undo();
  assert.equal(reply(), 'named');
  doc.redo();
  doc.redo();
  assert.equal(reply(), undefined);
  assert.equal(route.calls.length, 1);
  doc.dispose();
});

test('an explicit quick direction and manuscript mode send the target language', async () => {
  const route = documentRoute(() => 'Hello.', { extra: { dictionary_miss: true } });
  const doc = controller({ streamPost: route.streamPost });
  doc.setQuickDirection('en');
  doc.editText('source', '你好。');
  await doc.translateInReview();
  doc.setQuickDirection('auto');
  doc.setWorkspaceMode('manuscript');
  doc.editText('source', '你好！');
  await doc.translateInReview();
  assert.deepEqual(route.calls.map(({ body }) => [body.source, body.to]), [['你好。', 'en'], ['你好！', 'en']]);
  assert.equal(doc.getSnapshot().quickReply.dictionaryMiss, true);
  doc.dispose();
});

test('redo depth is part of the snapshot and a new edit clears it', () => {
  const doc = controller();
  doc.editText('source', 'A');
  doc.editText('target', 'B');
  doc.undo();
  doc.undo();
  assert.equal(doc.getSnapshot().redoCount, 2);
  doc.redo();
  assert.equal(doc.getSnapshot().redoCount, 1);
  doc.editText('source', 'AC');
  assert.equal(doc.getSnapshot().redoCount, 0);
  doc.dispose();
});

test('an editor reporting the same text again adds no undo step', () => {
  const doc = controller();
  doc.editText('source', 'Alpha');
  const depth = doc.getSnapshot().history.length;
  doc.editText('source', 'Alpha');
  doc.editText('source', 'Alpha', { composing: true });
  assert.equal(doc.getSnapshot().history.length, depth);
  doc.dispose();
});

test('a composition that ends where it began leaves semantic issues live, though an intermediate state crossed them', async () => {
  const source = 'Alpha beta.';
  const target = '甲乙丙。丁戊。';
  const span = (text, start, end) => ({ start, end, text: Array.from(text).slice(start, end).join('') });
  const result = {
    id: 'r1', direction: 'zh', sentSource: source, sentTarget: target, imported: false,
    report: { term_basis: { dictionary_revision: 'a'.repeat(64), matcher_revision: 'a'.repeat(64) }, issues: [] },
    doc: { source, target, sourceRevision: await revisionOf(source), targetRevision: await revisionOf(target) },
    region: { source: { start: 0, end: Array.from(source).length }, target: { start: 0, end: Array.from(target).length } },
  };
  const issue = {
    id: '1'.repeat(32), fingerprint: '2'.repeat(32), category: 'meaning_shift', segment_index: 0,
    source_span: span(source, 0, 5), target_span: span(target, 4, 6), suggestion: null, suggestion_withheld: null, alternatives: [],
  };
  const placed = {
    id: 'r1:1', resultId: 'r1', issue, occurrence: placedOccurrence(result, issue), stale: false,
    live: { source_span: issue.source_span, target_span: issue.target_span, suggestion_span: null },
  };
  const semantic = addSegmentResult(emptySemantic(), result, [placed], [{ revision: result.doc.targetRevision, text: target }]);
  const doc = controller();
  doc.replaceWithWorkfile({ draft: { source, target, direction: 'en', alignments: null }, choices: [], reports: [], semantic, importedBody: null });
  const before = doc.getSnapshot().semantic;
  // An intermediate candidate replaces the period and 丁, which on its own would lose the issue's target span…
  doc.editText('target', '甲乙丙X戊。', { composing: true });
  assert.equal(doc.getSnapshot().semantic.placed[0].stale, true);
  // …and the composition is cancelled back to the original text.
  doc.editText('target', target, { composing: true });
  doc.editText('target', target);
  const after = doc.getSnapshot().semantic;
  assert.equal(after.placed[0].stale, false);
  assert.deepEqual(after.placed[0].live, before.placed[0].live);
  assert.deepEqual(after.results[0].region, before.results[0].region);
  doc.dispose();
});

function fakeFetch(routes) {
  const calls = [];
  const fetch = async (path, init) => {
    calls.push(path);
    const route = routes[path];
    if (!route) throw new Error('unexpected ' + path);
    return route(init);
  };
  return { calls, fetch };
}
const json = body => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
const POOL = {
  status: 'available', translation_enabled: true,
  terms: { used: 0, limit: 100, remaining: 100 }, translations: { used: 0, limit: 100, remaining: 100 },
  characters: { used: 0, limit: 10000, remaining: 10000 }, reviews: { used: 0, limit: 60, remaining: 60 },
  reset_at: '2099-01-01T00:00:00Z',
};
const META = { schema_version: '3.6', source_commit: 'abc123', game_version: '2.4', resource_version: null, changelist: null, term_count: 12, request_id: 'm-1' };
const tick = () => new Promise(resolve => setTimeout(resolve, 0));

test('the runtime store reads the pool once per page and capabilities once for every caller', async () => {
  const { calls, fetch } = fakeFetch({
    '/api/pool': async () => json(POOL),
    '/api/capabilities': async () => json({ capabilities: ['semantic-review-v1', 7], request_id: 'c' }),
  });
  const store = new RuntimeStore({ fetch });
  store.start();
  store.start();
  const [a, b] = await Promise.all([store.capabilities(), store.capabilities()]);
  await tick();
  assert.deepEqual(a, ['semantic-review-v1']);
  assert.equal(a, b);
  assert.deepEqual(calls.sort(), ['/api/capabilities', '/api/pool']);
  const s = store.getSnapshot();
  assert.equal(s.pool.kind, 'success');
  assert.deepEqual(s.capabilities, ['semantic-review-v1']);
  assert.equal(s.meta.kind, 'idle');
});

test('a newer pool read replaces one in flight; a page without the pool never reads it', async () => {
  let first;
  const gate = new Promise(resolve => { first = resolve; });
  let n = 0;
  const { calls, fetch } = fakeFetch({
    '/api/pool': async init => {
      n += 1;
      if (n === 1) { await gate; if (init.signal.aborted) throw new DOMException('aborted', 'AbortError'); }
      return json({ ...POOL, reviews: { used: n, limit: 60, remaining: 60 - n } });
    },
  });
  const store = new RuntimeStore({ fetch });
  store.start();
  store.refreshPool();
  await tick();
  first();
  await tick();
  assert.equal(calls.length, 2);
  assert.equal(store.getSnapshot().pool.data.reviews.remaining, 58);
  const off = new RuntimeStore({ fetch: async () => { throw new Error('no read expected'); }, pool: false });
  off.start();
  off.refreshPool();
  assert.equal(off.getSnapshot().pool.kind, 'off');
});

test('dictionary provenance is read only on request, joined while in flight, kept, and read again only when forced', async () => {
  let release;
  const metaHandler = async () => { await new Promise(resolve => { release = resolve; }); return json(META); };
  const { calls, fetch } = fakeFetch({ '/api/meta': metaHandler, '/api/meta?refresh=1': metaHandler });
  const store = new RuntimeStore({ fetch, pool: false });
  store.start();
  assert.deepEqual(calls, []);
  const one = store.loadMeta();
  const two = store.loadMeta();
  assert.equal(one, two);
  await tick();
  release();
  await one;
  assert.equal(store.getSnapshot().meta.kind, 'success');
  await store.loadMeta();
  assert.equal(calls.length, 1);
  const again = store.loadMeta(true);
  await tick();
  release();
  await again;
  assert.deepEqual(calls, ['/api/meta', '/api/meta?refresh=1']);
  const bad = new RuntimeStore({ fetch: async () => json({ ...META, extra: 1 }), pool: false });
  await bad.loadMeta();
  assert.equal(bad.getSnapshot().meta.kind, 'error');
});

test('a long source keeps the automatic direction and translates by segment; only an untouched quick result is replaced without asking', async () => {
  const route = documentRoute((_text, _body, n) => `译文${n}。`);
  const sent = route.calls;
  const doc = controller({ streamPost: route.streamPost });
  const settled = async () => {
    for (let i = 0; i < 200 && doc.getSnapshot().run.items.some(item => item.status !== 'done'); i += 1) await new Promise(setImmediate);
  };
  // A quick result is on screen, then a long English article is pasted over its source.
  doc.editText('source', 'Jinhsi');
  await doc.translateInReview();
  doc.editText('source', 'A synthetic sentence. '.repeat(100));
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  assert.equal(directionOf(doc.getSnapshot().draft), 'zh');
  assert.equal(doc.retranslationNeedsConfirm(), false);
  await doc.translateInReview();
  await settled();
  assert.equal(sent.length, 3);
  assert.deepEqual(sent.slice(1).map(({ body }) => body.to), ['zh', 'zh']);
  const translated = doc.getSnapshot().draft.target;
  assert.match(translated, /^译文2。\s*译文3。\s*$/u);

  // That translation may have been worked on: the same button leaves it alone until the replacement is confirmed.
  assert.equal(doc.retranslationNeedsConfirm(), true);
  await doc.translateInReview();
  assert.equal(sent.length, 3);
  assert.equal(doc.getSnapshot().draft.target, translated);
  await doc.replaceTranslationByRun();
  await settled();
  assert.match(doc.getSnapshot().draft.target, /^译文4。\s*译文5。\s*$/u);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.target, translated);
  doc.dispose();
});

test('translating again asks first, and says how many, where that replaces confirmed or changed paragraphs', async () => {
  const { translateSeparately } = await import('./helpers/paired.mjs');
  for (const [words, blocks] of [['', 1], ['，灯火渐渐亮起'.repeat(150), 3]]) {
    const { calls, streamPost } = documentRoute(text => text.replace(/第(\d)句[^\n]*/g, 'Line $1.'));
    const doc = controller({ initialMode: 'manuscript', streamPost });
    const views = () => semanticSegmentViews(doc.getSnapshot().draft, doc.getSnapshot().semantic, null).items;
    const settled = async () => {
      for (let i = 0; i < 200 && doc.getSnapshot().run.items.some(item => item.status !== 'done'); i += 1) await new Promise(setImmediate);
    };
    doc.editText('source', [1, 2, 3].map(n => `第${n}句${words}。`).join('\n\n'));
    await translateSeparately(doc);
    assert.equal(views().length, blocks);
    assert.equal(doc.retranslationReplaces(), 0);
    if (blocks === 1) assert.equal(doc.retranslationNeedsConfirm(), false, 'only this page wrote it');

    doc.recordConfirmedTargetProtection([buildSegmentStatusRows({ draft: doc.getSnapshot().draft })[1]]);
    assert.deepEqual([doc.retranslationNeedsConfirm(), doc.retranslationReplaces()], [true, 1]);
    const { target } = doc.getSnapshot().draft;
    doc.editText('target', target.replace('Line 3.', 'Line three.'));
    assert.deepEqual([doc.retranslationNeedsConfirm(), doc.retranslationReplaces()], [true, 2]);
    // One part of the review: the same question, for what stands in it.
    assert.deepEqual(views().map(view => [doc.retranslationNeedsConfirm(view), doc.retranslationReplaces(view)]),
      blocks === 1 ? [[true, 2]] : [[false, 0], [true, 1], [true, 1]]);

    await doc.retranslate();
    await settled();
    assert.equal(doc.getSnapshot().draft.target.trim(), target.trim());
    assert.equal(doc.retranslationReplaces(), 0);
    doc.undo();
    assert.equal(doc.retranslationReplaces(), 2);

    // Whatever changed between the question and the answer: nothing is sent, and no word of it is lost.
    const asked = views()[0];
    const sent = calls.length;
    const after = (side, text) => () => {
      const at = Array.from(doc.getSnapshot().draft[side]);
      doc.editText(side, [...at.slice(0, asked.pair[side].core_end), text, ...at.slice(asked.pair[side].core_end)].join(''));
    };
    for (const [what, change] of Object.entries({
      'a source paragraph above': () => doc.editText('source', `第0句。\n\n${doc.getSnapshot().draft.source}`),
      'more source at its end': after('source', '还有一句。'),
      'more translation at its end': after('target', ' And more.'),
      'another line of translation': after('target', '\nOne more line.'),
      'another paragraph of translation': after('target', '\n\nOne more paragraph.'),
      'the direction': () => doc.setDirection('zh'),
      'an alignment by hand': () => {
        const { draft } = doc.getSnapshot();
        const first = side => { const text = draft[side].split('\n\n')[0]; return { start: 0, end: Array.from(text).length, text }; };
        assert.ok(doc.recordAlignment(blocks === 1 ? first('source') : { ...first('source'), end: 4, text: '第1句，' }, first('target')));
      },
    })) {
      const before = doc.getSnapshot().draft;
      const beforeText = materializeDraft(before);
      change();
      const { draft } = doc.getSnapshot();
      assert.notEqual(draft, before, what);
      await doc.translatePair(asked, before);
      assert.deepEqual([calls.length, doc.getSnapshot().notice], [sent, 'sem:segmentChanged'], what);
      assert.equal(doc.getSnapshot().draft, draft, what);
      doc.undo();
      assert.deepEqual(materializeDraft(doc.getSnapshot().draft), beforeText, what);
    }
    await doc.translatePair(asked, doc.getSnapshot().draft);
    assert.equal(calls.length, sent + 1, 'nothing changed');

    // A translation of the person's own that no machine wrote before asks too; a machine's does not, whatever its source is now.
    doc.editText('source', `我的。${words}\n\n第2句${words}。`);
    doc.editText('target', '');
    doc.editText('target', 'My own 😀😀😀.');
    const first = `我的。${words}`;
    assert.ok(doc.recordAlignment(
      { start: 0, end: Array.from(first).length, text: first },
      { start: 0, end: Array.from('My own 😀😀😀.').length, text: 'My own 😀😀😀.' },
    ));
    await doc.startTranslateRun();
    await settled();
    const ask = () => views().map(view => doc.retranslationNeedsConfirm(view));
    assert.deepEqual(ask(), blocks === 3 ? [true, false] : [true]);
    doc.editText('source', doc.getSnapshot().draft.source.replace('第2句', '第二句'));
    assert.deepEqual(ask(), blocks === 3 ? [true, false] : [true]);
    doc.dispose();
  }

  // One translation may stand in two parts: changing a word in one is no reason to ask about the other.
  const doc = controller({ initialMode: 'manuscript', streamPost: documentRoute(text => text.replace(/第(\d)句[^\n]*/g, 'Line $1.')).streamPost });
  doc.editText('source', [1, 2].map(n => `第${n}句${'，灯火渐渐亮起'.repeat(130)}。`).join('\n\n'));
  await translateSeparately(doc);
  doc.editText('target', doc.getSnapshot().draft.target.replace('Line 1.', 'Line one.'));
  const { draft, semantic } = doc.getSnapshot();
  assert.deepEqual(semanticSegmentViews(draft, semantic, null).items.map(view => doc.retranslationNeedsConfirm(view)), [true, false]);
  doc.dispose();
});

test('a request that never got a response is a network failure, for one translation and for a run', async () => {
  const realFetch = globalThis.fetch;
  globalThis.fetch = async () => { throw new TypeError('fetch failed'); };
  try {
    const doc = controller();
    doc.editText('source', '今汐。');
    await doc.translateInReview();
    assert.equal(doc.getSnapshot().error?.code, 'networkFailed');
    doc.editText('source', '甲'.repeat(2001));
    await doc.translateInReview();
    for (let i = 0; i < 200 && doc.getSnapshot().run.phase === 'running'; i += 1) await new Promise(setImmediate);
    assert.equal(doc.getSnapshot().run.stopCode, 'networkFailed');
    doc.dispose();
  } finally {
    globalThis.fetch = realFetch;
  }
});

const effective = doc => directionOf(doc.getSnapshot().draft);
const picked = doc => doc.getSnapshot().draft.direction;
/** Select all in the source and put `value` in its place. */
function replaceSource(doc, value) {
  const base = doc.getSnapshot().draft.source;
  doc.editText('source', value, { typed: { base, ranges: [{ from: 0, to: base.length, insert: value }], pasted: true } });
}
function manuscript(source) {
  const doc = controller();
  doc.setWorkspaceMode('manuscript');
  doc.editText('source', source);
  return doc;
}

test('a draft stores only a picked direction; otherwise the source language decides', async () => {
  const route = documentRoute(() => '译文。');
  const doc = controller({ streamPost: route.streamPost });
  // Typed in quick translation and carried over untranslated.
  doc.editText('source', 'A synthetic sentence.');
  doc.setWorkspaceMode('manuscript');
  assert.deepEqual([picked(doc), effective(doc)], [null, 'zh']);
  doc.editText('source', '一个合成句子。');
  assert.equal(effective(doc), 'en');
  doc.replaceWithText('Another synthetic sentence.');
  assert.equal(effective(doc), 'zh');
  await doc.translateInReview();
  assert.deepEqual(route.calls.map(({ body }) => body.to), ['zh']);
  // A pick holds while this text is edited; replacing it all, importing another or clearing drops it.
  doc.setDirection('en');
  doc.editText('source', 'Another synthetic sentence, extended.');
  assert.equal(picked(doc), 'en');
  replaceSource(doc, 'One more pasted sentence.');
  assert.deepEqual([picked(doc), effective(doc)], [null, 'zh']);
  doc.setDirection('en');
  doc.replaceWithText('An imported synthetic sentence.');
  assert.equal(picked(doc), null);
  doc.setDirection('en');
  assert.equal(doc.clearDraft(), true);
  assert.equal(picked(doc), null);
  doc.dispose();
});

test('undo takes a picked direction back, and brings it back with its text', () => {
  const doc = manuscript('一个合成句子。');
  doc.setDirection('zh');
  doc.undo();
  assert.deepEqual([picked(doc), effective(doc)], [null, 'en']);
  doc.editText('source', 'A synthetic sentence.');
  assert.equal(effective(doc), 'zh');
  doc.setDirection('en');
  assert.equal(doc.clearDraft(), true);
  doc.undo();
  assert.equal(picked(doc), 'en');
  doc.dispose();
});

test('a source retyped beside an old translation follows its new language', () => {
  const doc = manuscript('一个合成句子。');
  doc.editText('target', 'A synthetic sentence.');
  // Cleared, then typed one character at a time.
  doc.editText('source', '');
  for (const value of ['N', 'Ne', 'New words.']) doc.editText('source', value);
  assert.equal(effective(doc), 'zh');
  // Selected and typed over, starting with a character that has no language.
  replaceSource(doc, '3');
  doc.editText('source', '3 个合成词。');
  assert.equal(effective(doc), 'en');
  doc.dispose();
});

test('a long translation pasted beside an English source still translates into Chinese', () => {
  const doc = controller();
  doc.editText('source', 'A synthetic sentence.');
  doc.editText('target', '一个合成句子。'.repeat(300));
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  assert.equal(effective(doc), 'zh');
  doc.dispose();
});

test('an explicit quick direction goes with the manuscript it opens, not with the next one', () => {
  const doc = controller();
  doc.setQuickDirection('en');
  doc.editText('source', '一个合成句子。'.repeat(300));
  assert.equal(doc.getSnapshot().workspaceMode, 'manuscript');
  assert.equal(picked(doc), 'en');
  assert.equal(doc.clearDraft(), true);
  doc.editText('source', 'A synthetic English sentence.');
  assert.deepEqual([picked(doc), effective(doc)], [null, 'zh']);
  doc.dispose();
});
