import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';
import { canonicalManuscript, parseWorkfile, serializeWorkfile } from '../lib/manuscript.js';
import { noticesToSay, planOf } from '../lib/draft-ownership.ts';
import { Document } from '../lib/ownership.ts';
import { decodeState, encodeState } from '../lib/ownership-state.ts';
import { createWorkbenchController, isRunActive } from '../lib/workbench-controller.ts';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import { semanticSegmentViews } from '../lib/semantic-state.js';
import { confirmTranslationMemoryEntry } from '../lib/translation-memory.ts';
import { documentRoute, refusal } from './helpers/document-fake.mjs';
import { padContent } from '../scripts/build-manuscript-v3-fixtures.mjs';
import { validateJsonSchema } from '../scripts/validate-json-schema.mjs';

// contracts/manuscript-v8/SPEC.md: the shared fixtures, the shipped reader and writer, both JSON Schemas, and what a
// saved manuscript still knows when a new page opens it.

const dir = new URL('../contracts/manuscript-v8/', import.meta.url);
const root = new URL('../', import.meta.url);
const read = name => readFileSync(new URL(name, dir), 'utf8');
const cases = JSON.parse(read('cases.json'));
const contentOf = c => (c.pad_to_bytes ? padContent(read(c.file), c.pad_to_bytes) : read(c.file));
const codeOf = content => { try { parseWorkfile(content); return null; } catch (error) { return error.code; } };
const json = name => JSON.parse(readFileSync(new URL(name, root), 'utf8'));
const fileOf = content => new File([content], 'wuwaterm-manuscript.json', { type: 'application/json' });

test('cases.json indexes the current and frozen legacy files', () => {
  const onDisk = readdirSync(dir).filter(n => n.endsWith('.json') && !['cases.json', 'schema.json'].includes(n)).sort();
  const listed = new Set([...cases.valid, ...cases.invalid].map(c => c.file));
  assert.deepEqual([...listed].sort(), onDisk);
});

test('every accepted v8 file saves with stable state v3 and every invalid case gets its code', () => {
  for (const c of cases.valid) {
    const parsed = parseWorkfile(contentOf(c));
    const saved = serializeWorkfile(parsed);
    const upgraded = parseWorkfile(saved);
    assert.equal(upgraded.translation_state.version, 3, c.file);
    assert.deepEqual({ ...upgraded, translation_state: parsed.translation_state }, parsed, c.file);
    if (parsed.translation_state.version === 3) assert.equal(saved, read(c.canonical), c.file);
    assert.equal(serializeWorkfile(upgraded), saved, c.file);
  }
  for (const c of cases.invalid) assert.equal(codeOf(contentOf(c)), c.error, c.file);
});

test('legacy states migrate once, current states round-trip exactly, damaged metadata is set aside', () => {
  for (const c of cases.valid.filter(c => !c.pad_to_bytes)) {
    const { source, target, translation_state: state } = parseWorkfile(read(c.file));
    const found = decodeState(state, source, target);
    if (c.state === 'ignored') assert.equal(found, null, c.file);
    else {
      assert.ok(found, c.file);
      const upgraded = encodeState(found, false);
      if (state.version === 3) assert.equal(JSON.stringify(upgraded), JSON.stringify(state), c.file);
      const next = decodeState(upgraded, source, target);
      assert.deepEqual(encodeState(next, false), upgraded, c.file);
    }
  }
});

test('a state with a key the schema does not list is set aside', () => {
  const { source, target, translation_state: state } = parseWorkfile(read('valid-v8-basic.json'));
  assert.ok(decodeState(state, source, target));
  assert.equal(decodeState({ ...state, later: 0 }, source, target), null);
});

test('the v1-v8 and v8 schemas accept every valid case; the v7 schema rejects a v8 file', () => {
  const [full, own, older] = [json('contracts/schemas/manuscript.schema.json'), json('contracts/manuscript-v8/schema.json'),
    json('contracts/manuscript-v7/schema.json')];
  for (const c of cases.valid.filter(c => !c.pad_to_bytes)) {
    const value = JSON.parse(read(c.file));
    assert.equal(validateJsonSchema(full, value).valid, true, `${c.file}: v1-v8 schema`);
    assert.equal(validateJsonSchema(own, value).valid, true, `${c.file}: v8 schema`);
    assert.equal(validateJsonSchema(older, value).valid, false, `${c.file}: v7 schema`);
  }
});

test('a bare payload becomes compact v8 with valid native state and no invented translations', () => {
  const { source, target, direction, choices, history } = parseWorkfile(read('valid-v8-basic.json'));
  const bare = { source, target, direction, alignments: null, choices, history };
  const content = serializeWorkfile(bare);
  const saved = parseWorkfile(content);
  assert.equal(saved.format, 'wuwaterm-manuscript-v8');
  assert.equal(Object.keys(saved).length, 18);
  assert.equal(content, JSON.stringify(saved));
  assert.equal(validateJsonSchema(json('contracts/manuscript-v8/schema.json'), saved).valid, true);
  assert.equal(saved.translation_state.version, 3);
  assert.deepEqual(decodeState(saved.translation_state, source, target).planned.done, []);
  assert.equal(canonicalManuscript(saved), content);
  const damaged = { version: 3, digest: 'broken' };
  const repaired = parseWorkfile(serializeWorkfile({ ...bare, translation_state: damaged }));
  assert.ok(decodeState(repaired.translation_state, source, target));
  assert.throws(() => serializeWorkfile({ ...bare, translation_state: { ...damaged, constructor: {} } }),
    { code: 'workfile_forbidden_field' });
});

test('standalone migration preserves explicit links, checked ranges and loose paragraph protection', () => {
  const aligned = json('contracts/manuscript-v3/valid-v3-explicit-alignments.json');
  const content = serializeWorkfile(aligned);
  assert.equal(canonicalManuscript(structuredClone(aligned)), content);
  const upgraded = parseWorkfile(content);
  assert.deepEqual(upgraded.alignments, aligned.alignments);
  assert.deepEqual(upgraded.progress, aligned.progress);
  assert.deepEqual(upgraded.translation_state.units.map(u => u.record.origin), ['imported', 'hand', 'hand']);

  const loose = json('contracts/manuscript-v6/valid-v6-protected.json');
  const saved = parseWorkfile(serializeWorkfile(loose));
  assert.notEqual(saved.translation_state.document, upgraded.translation_state.document);
  assert.deepEqual(saved.paragraph_protection, loose.paragraph_protection);
  assert.deepEqual(decodeState(saved.translation_state, loose.source, loose.target).planned.done, []);
});

/** What a page knows of the translation of its draft. */
function known(controller) {
  const { draft } = controller.getSnapshot();
  const { pending, done, notices, proposed, unresolved } = planOf(draft);
  return { source: draft.source, target: draft.target, pending, done, notices, proposed, unresolved, resume: controller.resumableTranslate() };
}

/** `controller`, saved and opened by a new page: both must know the same, and save the same bytes. */
async function reopened(controller) {
  const before = known(controller);
  const { content } = controller.save();
  const next = createWorkbenchController({ initialMode: 'manuscript' });
  assert.equal((await next.importFile(fileOf(content))).status, 'imported');
  assert.deepEqual(known(next), before);
  assert.equal(next.save().content, content);
  next.dispose();
  return before;
}

/** A v8 file of a translation whose paragraphs were each translated by a run. */
function translatedFile(source, target) {
  const unitsOf = text => {
    let from = 0;
    return text.split('\n\n').map(line => {
      const start = from;
      from += [...line].length + 2;
      return [start, start + [...line].length];
    });
  };
  const made = unitsOf(target);
  const units = unitsOf(source).map(([start, end], i) => ({ start, end, left: made[i][0], right: made[i][1], drafted: true }));
  return serializeWorkfile({
    source, target, direction: 'en', alignments: null, choices: [], history: [],
    translation_state: encodeState(Document.seed(source, target, units), false),
  });
}

/** A manuscript of two paragraphs with the first translated, one that is not, and a page to open them in. */
const TWO = '第一段。\n\n第二段。';
const partly = {
  source: TWO, target: 'One.', direction: 'en', choices: [], history: [],
  alignments: [
    { source: { start: 0, end: 4, text: '第一段。' }, target: { start: 0, end: 4, text: 'One.' } },
    { source: { start: 6, end: 10, text: '第二段。' }, target: null },
  ],
};
const untranslated = { ...partly, target: '', alignments: null };
const another = { ...untranslated, source: '另一份稿子。', target: 'Another.' };
async function opened(held, options) {
  const controller = createWorkbenchController({
    initialMode: 'manuscript', initialCapabilities: [CAPABILITY_DOCUMENT_TRANSLATION], ...options,
  });
  assert.equal((await controller.importFile(fileOf(serializeWorkfile(held)))).status, 'imported');
  return controller;
}

test('what is typed or translated while a file is being worked through goes on, and the file is not opened over it', async () => {
  const views = c => semanticSegmentViews(c.getSnapshot().draft, c.getSnapshot().semantic, null).items;
  const { entries } = confirmTranslationMemoryEntry([], {
    sourceText: '第一段。', targetText: 'One.', direction: 'en', prevSource: null, nextSource: '第二段。', termsDbRevision: null, gameVersion: null,
  });
  for (const [what, held, act, memory = []] of [
    ['typing', partly, c => c.editText('source', '我刚写的。')],
    ['the rest', partly, c => c.startTranslateRun()],
    ['one part', partly, c => c.translatePair(views(c)[1])],
    ['all of a short text', untranslated, c => c.translateInReview()],
    ['all, with the memory looked up first', untranslated, c => c.translateInReview(), entries],
    ['a paused run', untranslated, c => c.resumeRun()],
  ]) {
    // Opening a file lets the page answer twice before it takes the place of what is there.
    for (const pauses of [1, 2]) {
      const at = `${what}, pause ${pauses}`;
      const paused = what === 'a paused run';
      let answer;
      const waits = value => new Promise(resolve => { answer = () => resolve(value); });
      const route = documentRoute((text, body, n) => (paused && n === 1 ? refusal(429, 'translation_pool_exhausted') : waits('Two.')));
      const controller = await opened(held, { streamPost: route.streamPost, getTmEntries: () => memory, resolveTmAutoReuseBasis: () => waits({}) });
      if (paused) {
        await controller.startTranslateRun();
        while (isRunActive(controller.getSnapshot().run)) await new Promise(setImmediate);
        assert.ok(controller.canResumeTranslateRun());
        controller.save();
      }

      const file = fileOf(serializeWorkfile(another));
      const read = file.arrayBuffer.bind(file);
      const actAfter = left => setTimeout(() => (left > 1 ? actAfter(left - 1) : void act(controller)));
      file.arrayBuffer = async () => {
        const bytes = await read();
        actAfter(pauses);
        return bytes;
      };
      assert.deepEqual(await controller.importFile(file), { status: 'ignored' }, at);
      const { notice, draft, tmPreparing } = controller.getSnapshot();
      assert.deepEqual([notice, tmPreparing], ['importChangedDuringRead', !!memory.length], at);
      assert.equal(draft.source, what === 'typing' ? '我刚写的。' : TWO, at);
      for (let i = 0; what !== 'typing' && !/Two\./u.test(controller.getSnapshot().draft.target); i += 1) {
        assert.ok(i < 100, at);
        answer();
        await new Promise(setImmediate);
      }
      controller.dispose();
    }
  }
});

test('a file opened while a translation is already running takes its place', async () => {
  const route = documentRoute(() => new Promise(() => {}));
  const controller = await opened(partly, { streamPost: route.streamPost });
  void controller.startTranslateRun();
  assert.deepEqual(await controller.importFile(fileOf(serializeWorkfile(another))), { status: 'imported' });
  assert.equal(controller.getSnapshot().draft.source, another.source);
  assert.equal(route.calls[0].signal.aborted, true);
  controller.dispose();
});

test('opposite deletions leave a disputed pair, never a vacancy or a translation on reopen', async () => {
  const controller = createWorkbenchController({ initialMode: 'manuscript' });
  await controller.importFile(fileOf(translatedFile('第一段原文。\n\n第二段原文。', 'First paragraph.\n\nSecond paragraph.')));
  controller.editText('source', '第二段原文。');
  controller.editText('target', 'First paragraph.');
  const held = await reopened(controller);
  assert.deepEqual(held.pending, []);
  assert.deepEqual(held.done, []);
  assert.deepEqual(held.unresolved, [[0, 6]]);
  assert.equal(held.resume, null);
  assert.equal(controller.recordAlignment({ start: 0, end: 6, text: held.source }, null, 'pending'), true);
  assert.equal((await reopened(controller)).resume, 'known');
  controller.dispose();
});

test('an unsure pairing stays unsure in a new page instead of being paired in order', async () => {
  const controller = createWorkbenchController({ initialMode: 'manuscript' });
  const source = '甲地很远。\n\n乙地很近。\n\n丙地下雨。';
  const target = 'Far.\n\nRain.';
  await controller.importFile(fileOf(serializeWorkfile({
    source, target, direction: 'en', choices: [], history: [],
    alignments: [{ source: { start: 0, end: 5, text: '甲地很远。' }, target: { start: 0, end: 4, text: 'Far.' } }],
  })));
  const held = await reopened(controller);
  assert.deepEqual([held.notices.map(notice => notice.kind), held.done.map(row => row.target), held.resume], [['short'], ['Far.'], null]);
  controller.dispose();
});

test('right after a translation, a paragraph left waiting by hand is offered like in a new page', async () => {
  const route = documentRoute(text => text.split('\n\n').map(line => `T(${line})`).join('\n\n'));
  const controller = createWorkbenchController({ initialMode: 'manuscript', streamPost: route.streamPost });
  controller.editText('source', '甲地。\n\n乙地。\n\n丙地。');
  await controller.translateInReview();
  const draft = controller.getSnapshot().draft;
  assert.equal(planOf(draft).done.length, 1, 'one reply for the whole text');
  const span = side => ({ start: 0, end: draft[side].length, text: draft[side] });
  assert.ok(controller.recordAlignment(span('source'), span('target'), 'order'));
  const split = await reopened(controller);
  assert.deepEqual(split.done.map(row => row.target), ['T(甲地。)', 'T(乙地。)', 'T(丙地。)']);
  assert.equal(route.calls.length, 1, 'splitting is local');
  controller.undo();
  assert.equal((await reopened(controller)).done.length, 1);
  controller.redo();
  // Reassignment displaces the third occurrence. A missing answer cannot
  // be inferred while another target is still in the manuscript.
  assert.ok(controller.recordAlignment({ start: 5, end: 8, text: '乙地。' }, { start: 16, end: 22, text: 'T(丙地。)' }));
  assert.deepEqual((await reopened(controller)).unresolved, [[10, 13]]);
  assert.ok(controller.recordAlignment({ start: 10, end: 13, text: '丙地。' }, null, 'pending'));
  assert.equal((await reopened(controller)).resume, 'known');
  controller.undo();
  controller.undo();
  controller.editText('source', '甲地。\n\n乙地。\n\n丙地。\n\n丁地。');
  assert.equal((await reopened(controller)).resume, 'known');
  controller.dispose();
});

test('a file read from its paragraphs is saved as not yet said, and a new page still says it', async () => {
  const controller = createWorkbenchController({ initialMode: 'manuscript' });
  await controller.importFile(fileOf(serializeWorkfile({
    source: '甲地很远。\n\n乙地很近。', target: 'Far.', direction: 'en', alignments: null, choices: [], history: [],
  })));
  assert.equal(JSON.parse(controller.save().content).translation_state.flags & 4, 4);
  await reopened(controller);
  controller.dispose();
});

test('rewording a leftover translation does not bind it to a new source until confirmed', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  const draft = () => doc.getSnapshot().draft;
  await doc.importFile(fileOf(translatedFile('甲地。\n\n乙地。', '甲。\n\n乙。')));
  doc.editText('source', '甲地。');
  doc.editText('source', '甲地。\n\n丁村有塔。');
  doc.editText('target', '甲。\n\n乙。 又改');
  const held = await reopened(doc);
  assert.deepEqual(held.done.map(row => row.target), ['甲。']);
  assert.deepEqual(held.pending, []);
  assert.deepEqual(held.unresolved, [[5, 10]]);
  assert.ok(doc.recordAlignment({ start: 5, end: 10, text: '丁村有塔。' },
    { start: 4, end: draft().target.length, text: '乙。 又改' }));
  assert.deepEqual((await reopened(doc)).done.map(row => row.target), ['甲。', '乙。 又改']);
  doc.dispose();
});

test('two pasted texts say where their paragraphs stopped lining up', () => {
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const said = () => noticesToSay(doc.getSnapshot().draft).map(({ kind, first, last }) => `${kind}:${first}-${last}`);
  doc.editText('source', '甲地。\n\n乙地。丙山。');
  doc.editText('target', 'A.\n\nB. Hill.');
  doc.editText('target', 'A.\n\nB.\n\nHill.');
  doc.editText('source', '甲地。\n\n乙地。\n\n丙山。');
  // Equal counts offer a preview only. The text in each row is still unchecked.
  assert.deepEqual(said(), ['counted:1-5']);
  assert.equal(planOf(doc.getSnapshot().draft).proposed.length, 3);
  assert.deepEqual(planOf(doc.getSnapshot().draft).done, []);
  doc.editText('target', 'A.\n\nHill.');
  assert.deepEqual(said(), ['short:1-5']);
  assert.deepEqual(planOf(doc.getSnapshot().draft).proposed, []);
  doc.dispose();
});

test('re-pair arbitrary spans outside the old ordered list, skip, unlink and resume after a file handoff', async () => {
  const source = '甲\n\n乙\n\n丙\n\n丁';
  const target = 'C\n\nA\n\nB';
  const doc = await opened({ ...another, source, target });
  const s = (start, end) => ({ start, end, text: source.slice(start, end) });
  const t = (start, end) => ({ start, end, text: target.slice(start, end) });
  const draft = () => doc.getSnapshot().draft;
  const plan = () => planOf(draft());
  const initial = draft();
  assert.equal(doc.recordAlignment(s(0, 4), t(3, 7)), true);
  assert.equal(doc.recordAlignment(s(6, 7), t(0, 1)), true);
  assert.equal(doc.recordAlignment(s(9, 10), null, 'omit'), true);
  assert.equal(doc.confirmOrder(initial), false);
  assert.equal(doc.recordAlignment(s(0, 4), { ...t(3, 7), text: 'changed' }), false);
  assert.deepEqual(plan().omitted, [[9, 10]]);
  assert.deepEqual(plan().done.map(r => r.target), ['A\n\nB', 'C']);
  const file = doc.save().content;
  doc.recordAlignment(s(3, 4), t(6, 7));
  assert.deepEqual(plan().unresolved, [[0, 1]]);
  assert.deepEqual(plan().done.map(r => r.target), ['B', 'C']);
  doc.undo();
  assert.equal(doc.save().content, file);
  doc.redo();
  assert.deepEqual(plan().unresolved, [[0, 1]]);
  doc.recordAlignment(s(3, 4), null, 'release');
  assert.deepEqual(plan().done.map(r => r.target), ['C']);
  assert.equal(draft().target, target);
  const other = await opened(parseWorkfile(file));
  assert.equal(other.save().content, file);
  const here = () => planOf(other.getSnapshot().draft);
  assert.deepEqual(here().omitted, [[9, 10]]);
  assert.deepEqual(here().pending, []);
  other.recordAlignment(s(9, 10), null, 'pending');
  assert.equal(here().pending.length, 1);
  assert.deepEqual(here().done.map(r => r.target), ['A\n\nB', 'C']);
  assert.equal(other.getSnapshot().draft.target, target);
  other.dispose();
  doc.dispose();
});
