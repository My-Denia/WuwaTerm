// Behavioral tests for extracting a single clear lexical edit on TM confirmation
// and promoting it into the local in-memory termbase (`wuwaterm-termbase-v1`)
// without polluting official dictionary terms or showing noise on full rewrites.
import assert from 'node:assert/strict';
import test from 'node:test';
import { materializeDraft } from '../lib/draft-ownership.ts';
import { memorySlots } from '../lib/tm-segment.ts';
import {
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_USER_MEMORY_CONTEXT,
} from '../lib/knowledge-query.js';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../lib/document-wire.js';
import {
  matchTermbase,
  promoteTermbaseEntry,
  selectUserGlossaryReferences,
} from '../lib/termbase.ts';
import { extractTmLexicalTermCandidate } from '../lib/tm-term-promote.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { documentRoute } from './helpers/document-fake.mjs';

const STAMP = '2026-12-01T00:00:00Z';

function existingEntry(over = {}) {
  return {
    id: 'tb-001',
    source: '黑海岸',
    target: 'Black Shores',
    direction: 'en',
    kind: 'preferred_term',
    note: '',
    updated_at: STAMP,
    ...over,
  };
}

test('extractTmLexicalTermCandidate extracts single lexical edits from prompt references, quotes, speakers, short terms, and keep-as-written edits while rejecting whole-sentence rewrites, scattered edits, blanks, punctuation-only tweaks, and duplicate termbase entries', () => {
  // Positive 1: Single term replacement aligned via prompt_references (even when only one word inside a multi-word term changed).
  const fromPromptRef = extractTmLexicalTermCandidate({
    sourceText: '今汐作为主C，在队伍中承担核心输出。',
    beforeTarget: 'Jinhsi, as the main carry, handles core damage in the team.',
    afterTarget: 'Jinhsi, as the main DPS, handles core damage in the team.',
    direction: 'en',
    promptReferences: [
      { kind: 'user_glossary', source: '主C', zh: '主C', en: 'main carry' },
    ],
  });
  assert.deepEqual(fromPromptRef, {
    source: '主C',
    target: 'main DPS',
    direction: 'en',
    kind: 'preferred_term',
    beforeTargetFragment: 'main carry',
    action: 'add',
  });

  // Positive 2: Quoted / book-title proper noun edited inside a sentence.
  const fromQuoted = extractTmLexicalTermCandidate({
    sourceText: '我们决定先前往《黑海岸》集合。',
    beforeTarget: 'We decided to gather at "Dark Coast" first.',
    afterTarget: 'We decided to gather at "Black Shores" first.',
    direction: 'en',
  });
  assert.deepEqual(fromQuoted, {
    source: '黑海岸',
    target: 'Black Shores',
    direction: 'en',
    kind: 'preferred_term',
    beforeTargetFragment: 'Dark Coast',
    action: 'add',
  });

  // Positive 3: Speaker tag edited from drifted translation to preferred rendering.
  const fromSpeaker = extractTmLexicalTermCandidate({
    sourceText: '心：我们已经准备好了。',
    beforeTarget: 'Heart: We are ready.',
    afterTarget: 'Hsin: We are ready.',
    direction: 'en',
  });
  assert.deepEqual(fromSpeaker, {
    source: '心',
    target: 'Hsin',
    direction: 'en',
    kind: 'preferred_term',
    beforeTargetFragment: 'Heart',
    action: 'add',
  });

  // Positive 4: Concise short-phrase / standalone term segment with shared lexical core.
  const fromShortTerm = extractTmLexicalTermCandidate({
    sourceText: '共鸣回路',
    beforeTarget: 'Resonance Circuit',
    afterTarget: 'Forte Circuit',
    direction: 'en',
  });
  assert.deepEqual(fromShortTerm, {
    source: '共鸣回路',
    target: 'Forte Circuit',
    direction: 'en',
    kind: 'preferred_term',
    beforeTargetFragment: 'Resonance Circuit',
    action: 'add',
  });

  // Positive 5: Keep-as-written (`do_not_translate`) when user restores original English term into zh target.
  const fromKeepAsWritten = extractTmLexicalTermCandidate({
    sourceText: 'Jinhsi enters Forte state during combat.',
    beforeTarget: '今汐在战斗中进入强音状态。',
    afterTarget: '今汐在战斗中进入Forte状态。',
    direction: 'zh',
  });
  assert.deepEqual(fromKeepAsWritten, {
    source: 'Forte',
    target: 'Forte',
    direction: 'zh',
    kind: 'do_not_translate',
    beforeTargetFragment: '强音',
    action: 'add',
  });

  // Positive 6: Existing termbase entry refined to a new rendering proposes an in-place update
  // of the first matching entry so `selectUserGlossaryReferences` immediately returns the new target
  // while preserving any secondary same-source entries and their notes intact.
  const existingMainCarry = [
    existingEntry({ id: 'tb-001', source: '主C', target: 'Main Carry', note: 'primary role' }),
    existingEntry({ id: 'tb-002', source: '主C', target: 'Main Attacker', note: 'alt phrasing' }),
  ];
  const fromRefinedEntry = extractTmLexicalTermCandidate({
    sourceText: '今汐作为主C出场。',
    beforeTarget: 'Jinhsi enters as Main Carry.',
    afterTarget: 'Jinhsi enters as Main DPS.',
    direction: 'en',
    existingTermbase: existingMainCarry,
  });
  assert.deepEqual(fromRefinedEntry, {
    source: '主C',
    target: 'Main DPS',
    direction: 'en',
    kind: 'preferred_term',
    beforeTargetFragment: 'Main Carry',
    action: 'update',
    existingTarget: 'Main Carry',
  });
  const updatedTermbase = promoteTermbaseEntry(
    existingMainCarry,
    { ...fromRefinedEntry, replaceSameSource: fromRefinedEntry.action === 'update' },
    new Date('2026-12-02T00:00:00Z'),
  );
  assert.equal(updatedTermbase.status, 'updated');
  assert.equal(updatedTermbase.previousTarget, 'Main Carry');
  assert.equal(updatedTermbase.entries.length, 2);
  assert.deepEqual(updatedTermbase.entries[1], existingMainCarry[1]);
  assert.deepEqual(selectUserGlossaryReferences(updatedTermbase.entries, '今汐作为主C出场。', 'en'), [
    {
      id: 'tb-001',
      source: '主C',
      target: 'Main DPS',
      direction: 'en',
      kind: 'preferred_term',
      note: 'primary role',
    },
  ]);

  // Negative 1: Whole-sentence rewrite and short-sentence full rewrite (Blocker 5) must return null.
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '今汐在空中释放技能，对前方造成高额伤害。',
      beforeTarget: 'Jinhsi casts her skill in mid-air, dealing high damage ahead.',
      afterTarget: 'While airborne, Jinhsi unleashes a burst that heavily strikes enemies in front of her.',
      direction: 'en',
    }),
    null,
  );
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '我想回家',
      beforeTarget: 'I want to go home',
      afterTarget: 'Take me back',
      direction: 'en',
    }),
    null,
  );
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '今天天气不错',
      beforeTarget: 'The weather is nice today',
      afterTarget: 'Lovely day outside',
      direction: 'en',
    }),
    null,
  );

  // Negative 2: Two scattered edits across a sentence must return null.
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '我们去《黑海岸》寻找线索。',
      beforeTarget: 'We travel to "Dark Coast" to search for old clues.',
      afterTarget: 'They sail to "Black Shores" to search for new clues.',
      direction: 'en',
    }),
    null,
  );

  // Negative 3: Blank / unchanged / whitespace-or-punctuation-only edits must return null.
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '共鸣技能',
      beforeTarget: 'Resonance Skill',
      afterTarget: '   ',
      direction: 'en',
    }),
    null,
  );
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '共鸣技能',
      beforeTarget: 'Resonance Skill',
      afterTarget: 'Resonance Skill.',
      direction: 'en',
    }),
    null,
  );

  // Negative 4: Duplicate already present in existingTermbase must return null.
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '我们决定先前往《黑海岸》集合。',
      beforeTarget: 'We decided to gather at "Dark Coast" first.',
      afterTarget: 'We decided to gather at "Black Shores" first.',
      direction: 'en',
      existingTermbase: [existingEntry()],
    }),
    null,
  );

  // Negative 5: Oversized replacement phrase exceeding lexical cap must return null.
  assert.equal(
    extractTmLexicalTermCandidate({
      sourceText: '我们决定先前往《黑海岸》集合。',
      beforeTarget: 'We decided to gather at "Dark Coast" first.',
      afterTarget: `We decided to gather at "${'Black Shores Extended '.repeat(4).trim()}" first.`,
      direction: 'en',
    }),
    null,
  );
});

test('promoting an extracted TM lexical edit writes a non-binding local termbase entry usable in subsequent translation context without polluting official dictionary data', async () => {
  const promptReferences = {
    calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: null }],
    items: [
      {
        kind: 'dictionary_reference',
        source: '黑海岸',
        zh: '黑海岸',
        en: 'Dark Coast',
        category: 'location',
        entity_id: null,
        entity_type: null,
        trust_tier: null,
        retrieval_channel: null,
        gloss: null,
        call_indexes: [0],
      },
    ],
    knowledge_revisions: [],
    truncated: false,
  };
  const route = documentRoute(() => 'We gathered at "Dark Coast" first.', { extra: { prompt_references: promptReferences } });
  const ctrl = createWorkbenchController({
    initialCapabilities: [
      CAPABILITY_DOCUMENT_TRANSLATION,
      CAPABILITY_USER_MEMORY_CONTEXT,
      CAPABILITY_PROMPT_REFERENCES,
    ],
    initialMode: 'quick',
    streamPost: route.streamPost,
  });

  // 1. Model translates source; controller records the pre-edit baseline and prompt_references in page memory only.
  const source = '我们先在《黑海岸》集合。';
  ctrl.edit({ source, target: '', direction: 'en', alignments: null });
  await ctrl.translateInReview();

  const result = ctrl.getSnapshot();
  const [unit] = memorySlots(result.draft);
  assert.equal(unit.previous, null);
  assert.equal(unit.receipt, result.documentPromptReference.receipt);
  const refs = result.documentPromptReference.references.items;
  assert.equal(refs.length, 1);

  const editedTarget = 'We gathered at "Black Shores" first.';
  ctrl.edit(materializeDraft(result.draft, { target: editedTarget }));
  const [edited] = memorySlots(ctrl.getSnapshot().draft);
  assert.equal(edited.id, unit.id);
  assert.equal(edited.receipt, unit.receipt);
  assert.equal(edited.previous, 'We gathered at "Dark Coast" first.');
  const candidate = extractTmLexicalTermCandidate({
    sourceText: source,
    beforeTarget: edited.previous,
    afterTarget: editedTarget,
    direction: 'en',
    promptReferences: refs,
    existingTermbase: [],
  });
  assert.deepEqual(candidate, {
    source: '黑海岸',
    target: 'Black Shores',
    direction: 'en',
    kind: 'preferred_term',
    beforeTargetFragment: 'Dark Coast',
    action: 'add',
  });

  const promoted = promoteTermbaseEntry([], candidate, new Date('2026-12-01T00:00:00Z'));
  assert.equal(promoted.status, 'added');
  assert.equal(promoted.entries.length, 1);
  assert.equal(promoted.entry.kind, 'preferred_term');
  assert.equal(promoted.entry.source, '黑海岸');
  assert.equal(promoted.entry.target, 'Black Shores');

  // Promoting the same pair again reports duplicate rather than adding a second entry.
  const duplicate = promoteTermbaseEntry(promoted.entries, candidate, new Date('2026-12-01T00:00:00Z'));
  assert.equal(duplicate.status, 'duplicate');

  // Local termbase matches as non-binding user glossary reference; manuscript choices/reports remain untouched.
  assert.equal(matchTermbase(promoted.entries, source, 'en').matches.length, 1);
  assert.deepEqual(selectUserGlossaryReferences(promoted.entries, source, 'en'), [
    {
      id: 'tb-001',
      source: '黑海岸',
      target: 'Black Shores',
      direction: 'en',
      kind: 'preferred_term',
      note: '',
    },
  ]);
  assert.deepEqual(ctrl.getSnapshot().choices, []);
  assert.deepEqual(ctrl.getSnapshot().reports, []);

  // Subsequent translation carries the promoted local term as the user's glossary, which is not a user choice.
  ctrl.setTermbaseEntries(promoted.entries);
  ctrl.setSendUserMemoryReferences(true);
  ctrl.edit({ source: '黑海岸的信号再次亮起。', target: '', direction: 'en', alignments: null });
  await ctrl.translateInReview();
  assert.equal(route.calls.length, 2);
  assert.equal(route.calls[1].body.choices, undefined);
  assert.deepEqual(route.calls[1].body.glossary, [
    {
      id: 'tb-001',
      source: '黑海岸',
      target: 'Black Shores',
      direction: 'en',
      kind: 'preferred_term',
      note: '',
    },
  ]);

  // Replacing the document clears session-only translation baselines.
  ctrl.replaceWithText('新文档');
  assert.equal(memorySlots(ctrl.getSnapshot().draft)[0].previous, null);
  ctrl.dispose();
});
