// Behavioral tests for incremental cross-segment `document_anchor.established_renderings`
// extraction, first-wins deduplication, scalar/count clamping, and per-segment propagation
// across `blank`, `partial_tail`, and `untranslated_pairs` translation flows.
import assert from 'node:assert/strict';
import test from 'node:test';
import {
  ESTABLISHED_RENDERINGS_POOL_LIMIT,
  SectionPathTracker,
  boundedSectionPath,
  createEstablishedRenderingAccumulator,
  extractDocumentAnchor,
  extractDocumentAnchorBase,
  extractEstablishedRenderings,
  extractSectionPath,
  finalizeDocumentAnchor,
  validateEntityProfileDraft,
} from '../lib/document-anchor.ts';
import {
  CAPABILITY_LONG_DOC_LEDGER,
  CAPABILITY_PROMPT_REFERENCES,
  CAPABILITY_USER_MEMORY_CONTEXT,
} from '../lib/knowledge-query.js';
import {
  CAPABILITY_TRANSLATION_CONTEXT,
  validTranslationContext,
} from '../lib/semantic-review.js';
import { CAPABILITY_STRUCTURE_CHECK } from '../lib/structure-check.js';
import { setSharedTextKernelClientOverride } from '../lib/structure-worker-client.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';

const REV_A = 'a'.repeat(64);

const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status,
  headers: { 'content-type': 'application/json' },
});

function promptRefsPayload(items) {
  return {
    calls: [{ index: 0, attempt_kind: 'initial', outcome: 'response_received', knowledge_revision: null }],
    items: items.map(item => ({
      kind: item.kind ?? 'dictionary_reference',
      source: item.source,
      zh: item.zh ?? item.source,
      en: item.en,
      category: item.category ?? null,
      entity_id: item.entity_id ?? null,
      entity_type: item.entity_type ?? null,
      trust_tier: item.trust_tier ?? null,
      retrieval_channel: item.retrieval_channel ?? null,
      gloss: item.gloss ?? null,
      call_indexes: [0],
    })),
    knowledge_revisions: [],
    truncated: false,
  };
}

async function waitRunDone(ctrl) {
  for (let i = 0; i < 60 && ctrl.getSnapshot().run.phase !== 'done'; i += 1) {
    await new Promise(r => setTimeout(r, 10));
  }
  assert.equal(ctrl.getSnapshot().run.phase, 'done');
}

test('extractEstablishedRenderings delegates to shared Rust WASM anchorExtract with first-wins deduplication and 6-pair / 60-scalar / 420-total bounds', async () => {
  // 1. Multi-signal extraction (verified prompt_references, speaker tags, book-title quotes,
  //    short headings) + first-wins deduplication (segment 0 wins over drifted segment 1).
  const extracted = await extractEstablishedRenderings(
    [
      {
        source: '## 乘霄山\n心：准备出发。\n我们先去《黑海岸》查看 Black Shores Archive。\n秧秧：随后调查“鸣式”。',
        target: '## Mt. Firmament\nHsin: Ready to depart.\nWe head to "Black Shores" to check Black Shores Archive.\nYangyang: Then investigate "Threnodian".',
        promptReferences: [
          { kind: 'dictionary_reference', source: '心', zh: '心', en: 'Hsin' },
          // Unmatched prompt reference (neither in source nor target) must be ignored.
          { kind: 'dictionary_reference', source: '未出现词', zh: '未出现词', en: 'Absent Term' },
          // Memory references are full sentences, never term renderings.
          { kind: 'memory_reference', source: '心', zh: '心', en: 'Memory Sentence' },
        ],
      },
      {
        // Later drift for 心 must NOT overwrite segment 0's established rendering;
        // a single book-title span on a separate line harvests `瑝珑 -> Huanglong`.
        source: '心：这里不是旧址。\n情报指向《瑝珑》。',
        target: 'Heart: This is not the old site.\nIntel points to "Huanglong".',
        promptReferences: [
          { kind: 'dictionary_reference', source: '心', zh: '心', en: 'Heart' },
        ],
      },
    ],
    { direction: 'en' },
  );

  // Core `document-anchor-extract-v1` never harvests single-word ordinary quotes
  // (`“鸣式”` / `"Threnodian"`), ordinary quotes after a speaker colon, or identical
  // self-pairs (`Black Shores Archive`).
  assert.deepEqual(extracted, [
    { source: '心', target: 'Hsin' },
    { source: '秧秧', target: 'Yangyang' },
    { source: '黑海岸', target: 'Black Shores' },
    { source: '乘霄山', target: 'Mt. Firmament' },
    { source: '瑝珑', target: 'Huanglong' },
  ]);

  // Core `document-anchor-extract-v1` requires a unique quoted span per line (never guesses
  // pairings on multi-quote lines) and treats ordinary quotes after a speaker colon as dialogue.
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        { source: '我们抵达《黑海岸》。', target: 'We arrived at "Black Shores".' },
        { source: '情报指向《黑海岸》附近的《瑝珑》。', target: 'Intel points to "Huanglong" near "Black Shores".' },
      ],
      { direction: 'en' },
    ),
    [{ source: '黑海岸', target: 'Black Shores' }],
  );
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        { source: '心：我们先去《黑海岸》。', target: 'Hsin: We head to "Black Shores" first.' },
      ],
      { direction: 'en' },
    ),
    [{ source: '心', target: 'Hsin' }],
  );

  // Regression (Blocker 2): multi-line segments NEVER fall back to cross-line quote pairing.
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        {
          source: '先去《黑海岸》。\n再去今州。',
          target: 'First visit Black Shores.\nThen visit "Jinzhou".',
        },
      ],
      { direction: 'en' },
    ),
    [],
  );

  // Regression (Blocker 3): never greedily swallow continuous Han clause text before `（Latin）`
  // or treat a parenthetical source gloss as verbatim preservation; bounded `Latin（Han）` still works.
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        {
          source: 'We arrived at Black Shores.',
          target: '我们抵达了黑海岸（Black Shores）。',
        },
      ],
      { direction: 'zh' },
    ),
    [],
  );
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        {
          source: 'We arrived at Black Shores.',
          target: '我们抵达了 Black Shores（黑海岸）。',
        },
      ],
      { direction: 'zh' },
    ),
    [{ source: 'Black Shores', target: '黑海岸' }],
  );
  // Annotated Latin names keep strict-Title-Case connectors: the full name
  // harvests, never just its tail word, and never as a verbatim self-pair.
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        {
          source: 'we went to City of Echoes.',
          target: '我们去了 City of Echoes（回音城）。',
        },
      ],
      { direction: 'zh' },
    ),
    [{ source: 'City of Echoes', target: '回音城' }],
  );
  // Sentence-initial capitalized function words bridged by a lowercase
  // connector must not swallow the following proper name: strip the leading
  // function words and harvest the exact remaining name (Core PR #523 parity).
  assert.deepEqual(
    await extractEstablishedRenderings(
      [{ source: 'In the Black Shores（黑海岸）, we met.', target: '我们在黑海岸相遇了。' }],
      { direction: 'zh' },
    ),
    [{ source: 'Black Shores', target: '黑海岸' }],
  );
  assert.deepEqual(
    await extractEstablishedRenderings(
      [{ source: 'From the Black Shores（黑海岸） we came.', target: '我们来自黑海岸。' }],
      { direction: 'zh' },
    ),
    [{ source: 'Black Shores', target: '黑海岸' }],
  );
  assert.deepEqual(
    await extractEstablishedRenderings(
      [{ source: 'The City of Echoes（回音城） fell silent.', target: '回音城陷入沉寂。' }],
      { direction: 'zh' },
    ),
    [{ source: 'City of Echoes', target: '回音城' }],
  );
  assert.deepEqual(
    await extractEstablishedRenderings(
      [{ source: 'In the City of Echoes（回音城）, we met.', target: '我们在回音城相遇了。' }],
      { direction: 'zh' },
    ),
    [{ source: 'City of Echoes', target: '回音城' }],
  );
  // Partial or trailing connectors are not names.
  assert.deepEqual(
    await extractEstablishedRenderings(
      [{ source: 'we went to City office.', target: '我们去了 City office（办公室）。' }],
      { direction: 'zh' },
    ),
    [],
  );
  assert.deepEqual(
    await extractEstablishedRenderings(
      [{ source: 'we went to City of.', target: '我们去了 City of（某地）。' }],
      { direction: 'zh' },
    ),
    [],
  );

  // Regression: padding inside book-title marks (`《 无冠者 》`) keeps 《》
  // evidence, because span coords point at the trimmed inner text.
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        {
          source: '他提到了《 无冠者 》。',
          target: 'He mentioned "Crownless".',
        },
      ],
      { direction: 'en' },
    ),
    [{ source: '无冠者', target: 'Crownless' }],
  );

  // Regression: a standalone whole-line ordinary quote is dialogue on both
  // sides, never an established name -- even as a strict two-word Title Case
  // span. (A 《》 title keeps its whole-line harvest; see oversizeSide below.)
  assert.deepEqual(
    await extractEstablishedRenderings(
      [
        {
          source: '“赶快离开”',
          target: '"Leave Quickly"',
        },
      ],
      { direction: 'en' },
    ),
    [],
  );

  // 2. Cap strictly at <= 6 pairs; when >6 candidates exist, currentSource relevance keeps matching pairs inside cap.
  const manySegments = Array.from({ length: 8 }, (_, i) => ({
    source: `《术语${i}》出现在本段。`,
    target: `"Term ${i}" appears in this segment.`,
  }));
  const cappedDefault = await extractEstablishedRenderings(manySegments, { direction: 'en' });
  assert.equal(cappedDefault.length, 6);
  assert.equal(cappedDefault[0].source, '术语0');
  assert.equal(cappedDefault[5].source, '术语5');

  const cappedRelevant = await extractEstablishedRenderings(manySegments, {
    direction: 'en',
    currentSource: '本段再次提到术语7与术语0。',
  });
  assert.equal(cappedRelevant.length, 6);
  assert.deepEqual(cappedRelevant.slice(0, 2).map(p => p.source), ['术语0', '术语7']);

  // 3. Per-side <= 60 scalars and total anchor <= 420 scalars are strictly enforced.
  const oversizeSide = await extractEstablishedRenderings(
    [
      {
        source: `提到了《${'长'.repeat(65)}》。`,
        target: `Mentioned "${'L'.repeat(65)}".`,
      },
      {
        source: '提到了《短词》。',
        target: 'Mentioned "Short Term".',
      },
    ],
    { direction: 'en' },
  );
  assert.deepEqual(oversizeSide, [{ source: '短词', target: 'Short Term' }]);

  const explicitOversize = Array.from({ length: 6 }, (_, i) => ({
    source: `S${i}${'甲'.repeat(55)}`,
    target: `T${i}${'A'.repeat(55)}`,
  }));
  const boundedAnchor = extractDocumentAnchor(
    [`# ${'标'.repeat(100)}\n## ${'节'.repeat(100)}\n段落一`, '段落二'],
    1,
    await extractEstablishedRenderings([], { direction: 'en', explicit: explicitOversize }),
  );
  assert.ok(boundedAnchor);
  assert.equal(validTranslationContext({ document_anchor: boundedAnchor }), true);
  assert.ok((boundedAnchor.established_renderings?.length ?? 0) <= 6);
  for (const pair of boundedAnchor.established_renderings ?? []) {
    assert.ok(Array.from(pair.source).length <= 60);
    assert.ok(Array.from(pair.target).length <= 60);
  }
  const totalScalars = Array.from(boundedAnchor.topic).length
    + Array.from(boundedAnchor.section_heading).length
    + boundedAnchor.active_entities.reduce((n, e) => n + Array.from(e).length, 0)
    + (boundedAnchor.established_renderings ?? []).reduce((n, p) => n + Array.from(p.source).length + Array.from(p.target).length, 0);
  assert.ok(totalScalars <= 420, `expected totalScalars <= 420, got ${totalScalars}`);
});

test('extractDocumentAnchorBase keeps punctuation shells out of the topic and stops at the head', () => {
  const topicOf = (segments, index) => extractDocumentAnchorBase(segments, index)?.topic ?? '';

  // A narrative paragraph that opens with a standalone ellipsis is not a
  // title, and the dialogue after it must not become one either -- not in
  // the same segment and not from a later segment of the head.
  assert.equal(topicOf(['……\n\n前情提要。', '「你终于来了。」她轻声说。', '他点了点头。'], 2), '');
  assert.equal(topicOf(['...\n\n「谁？」', '他点头。'], 1), '');

  // Rules, empty shells and template fields are formatting, not a title.
  for (const head of ['---', '***', '[]', '【】', '{{title}}', '{name}', '%s', '%1$s', '%１$s', '<p>', '<!-- note -->']) {
    assert.equal(topicOf([`${head}\n\n正文。`, '下一段。'], 1), '', head);
  }

  // A real heading or a real first line is still the topic, and a decorative
  // shell heading does not hide the heading after it.
  assert.equal(topicOf(['# 鸣潮攻略\n\n正文。', '下一段。'], 1), '鸣潮攻略');
  assert.equal(topicOf(['鸣潮攻略\n\n正文。', '下一段。'], 1), '鸣潮攻略');
  assert.equal(topicOf(['# ...\n# 鸣潮攻略\n\n正文。', '下一段。'], 1), '鸣潮攻略');

  // Bracketed phrases without assignment structure are titles, not
  // tags: the bracketed heading itself is the topic, verbatim, even
  // beside a following heading or a placeholder.
  assert.equal(topicOf(['# <鸣潮攻略>\n# 第二章\n\n正文。', '下一段。'], 1), '<鸣潮攻略>');
  assert.equal(topicOf(['# <My Title> {name}\n\n正文。', '下一段。'], 1), '<My Title> {name}');

  // Clearly structured format headings are skipped for the next real
  // heading; a real title inside a tag pair is still the topic.
  for (const shell of ['<p>', '<!-- note -->', '<color=#FFD700>{0}</color>']) {
    assert.equal(topicOf([`# ${shell}\n# 鸣潮攻略\n\n正文。`, '下一段。'], 1), '鸣潮攻略', shell);
  }
  assert.equal(topicOf(['# <div>鸣潮攻略</div>\n\n正文。', '下一段。'], 1), '<div>鸣潮攻略</div>');

  // Lone CR / U+2028 are line boundaries here too (Core splitlines):
  // the narrative head is rejected on its own line, never glued to the
  // dialogue after it, and headings after them are still found.
  for (const sep of ['\r', '\u2028']) {
    assert.equal(topicOf([`……${sep}前情提要。`, '「你终于来了。」她轻声说。', '他点了点头。'], 2), '', sep);
  }
  assert.equal(extractDocumentAnchorBase(['铺垫\r## 第二章\n\n正文。', '下一段。'], 1)?.sectionHeading, '第二章');
  const tracker = new SectionPathTracker();
  tracker.feed('铺垫\u2028## 第二章');
  assert.deepEqual(tracker.path, ['第二章']);
});

test('WorkbenchController incrementally propagates document_anchor.established_renderings across blank, partial_tail, and untranslated_pairs flows without altering TM skip or empty-rendering payload shapes', async () => {
  const padA = '甲'.repeat(1_050);
  const padB = '乙'.repeat(1_050);
  const padC = '丙'.repeat(1_050);

  // --- Flow 1: blank multi-segment translation ---
  {
    const posted = [];
    const replies = [
      {
        text: 'Hsin: Ready.\nWe head to "Black Shores" first.',
        prompt_references: promptRefsPayload([
          { kind: 'locked_term', source: '心', zh: '心', en: 'Hsin' },
        ]),
      },
      {
        // Deliberate drift in segment 1 output ("Heart"): segment 2 must still receive first-wins "心 -> Hsin".
        text: 'Heart looked back at "Threnodian".',
        prompt_references: promptRefsPayload([
          { kind: 'dictionary_reference', source: '心', zh: '心', en: 'Heart' },
        ]),
      },
      {
        text: 'Hsin sealed the "Threnodian" inside "Black Shores".',
        prompt_references: promptRefsPayload([]),
      },
    ];
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_PROMPT_REFERENCES,
      ],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        const idx = posted.length;
        posted.push(body);
        const r = replies[idx];
        const reply = {
          kind: 'llm',
          text: r.text,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-blank-${idx}`,
          prompt_references: r.prompt_references,
        };
        return { response: json(reply), value: reply };
      },
    });
    const seg0 = `心：准备。\n我们先去《黑海岸》。${padA}`;
    const seg1 = `心回头看向《鸣式》。${padB}`;
    const seg2 = `心在《黑海岸》封印了《鸣式》。${padC}`;
    ctrl.edit({ source: `${seg0}\n\n${seg1}\n\n${seg2}`, target: '', direction: 'en', alignments: null });

    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    assert.equal(posted.length, 3);
    assert.equal(posted[0].context.document_anchor, undefined);
    assert.deepEqual(posted[1].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Hsin' },
      { source: '黑海岸', target: 'Black Shores' },
    ]);
    assert.deepEqual(posted[2].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Hsin' },
      { source: '黑海岸', target: 'Black Shores' },
      { source: '鸣式', target: 'Threnodian' },
    ]);
    assert.equal(validTranslationContext(posted[1].context), true);
    assert.equal(validTranslationContext(posted[2].context), true);
    ctrl.dispose();
  }

  // --- Flow 2: partial_tail resume (already-translated prefix paragraph -> tail segments) ---
  {
    const posted = [];
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_PROMPT_REFERENCES,
      ],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        const idx = posted.length;
        posted.push(body);
        const text = idx === 0
          ? 'Yangyang mentioned "Threnodian" nearby.'
          : 'Hsin and Yangyang arrived.';
        const reply = {
          kind: 'llm',
          text,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-partial-${idx}`,
          prompt_references: promptRefsPayload([]),
        };
        return { response: json(reply), value: reply };
      },
    });
    const seg0 = `心：准备。\n我们前往《黑海岸》。${padA}`;
    const seg1 = `秧秧提到了附近的《鸣式》。${padB}`;
    const seg2 = `心和秧秧抵达现场。${padC}`;
    ctrl.edit({
      source: `${seg0}\n\n${seg1}\n\n${seg2}`,
      target: 'Hsin: Ready.\nWe head to "Black Shores".',
      direction: 'en',
      alignments: null,
    });

    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    assert.equal(posted.length, 2);
    assert.deepEqual(posted[0].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Hsin' },
      { source: '黑海岸', target: 'Black Shores' },
    ]);
    assert.deepEqual(posted[1].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Hsin' },
      { source: '黑海岸', target: 'Black Shores' },
      { source: '鸣式', target: 'Threnodian' },
    ]);
    assert.equal(validTranslationContext(posted[0].context), true);
    assert.equal(validTranslationContext(posted[1].context), true);
    ctrl.dispose();
  }

  // --- Flow 3: untranslated_pairs with verified_fresh TM auto-reuse (seg 0 skipped via TM, seg 1 & 2 call model with established_renderings) ---
  {
    const posted = [];
    const seg0 = '心：欢迎。\n我们抵达《黑海岸》。';
    const seg1 = '心继续向前走。';
    const seg2 = '纯叙述段落没有专名。';
    const { confirmTranslationMemoryEntry } = await import('../lib/translation-memory.ts');
    const confirmed = confirmTranslationMemoryEntry([], {
      sourceText: seg0,
      targetText: 'Hsin: Welcome.\nWe arrived at "Black Shores".',
      direction: 'en',
      prevSource: null,
      nextSource: seg1,
      origin: 'human_confirmed',
      termsDbRevision: REV_A,
      gameVersion: '3.7.0',
    });
    assert.equal(confirmed.status, 'added');

    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_PROMPT_REFERENCES,
        CAPABILITY_STRUCTURE_CHECK,
      ],
      initialMode: 'manuscript',
      getTmEntries: () => confirmed.entries,
      resolveTmAutoReuseBasis: async () => ({ currentTermsDbRevision: REV_A, currentGameVersion: '3.7.0' }),
      getTmServiceBasis: () => ({ currentTermsDbRevision: REV_A, currentGameVersion: '3.7.0' }),
      disableLocalStructureWorker: true,
      post: async (path, body) => {
        if (path === '/api/structure-checks') {
          const reply = {
            request_id: 'req-struct-1',
            check_version: 'structure-check-v1',
            checks: ['placeholders'],
            segments: body.segments.map(s => ({
              segment_id: s.segment_id,
              findings: [],
              omitted_findings: 0,
              layout: {
                source_lines: 1,
                target_lines: 1,
                source_blank_lines: 0,
                target_blank_lines: 0,
              },
            })),
          };
          return { response: json(reply), value: reply };
        }
        posted.push(body);
        const reply = {
          kind: 'llm',
          text: posted.length === 1 ? 'Hsin kept walking forward.' : 'Plain narration without proper nouns.',
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-tm-pair-${posted.length}`,
          prompt_references: promptRefsPayload([]),
        };
        return { response: json(reply), value: reply };
      },
    });
    ctrl.edit({ source: `${seg0}\n\n${seg1}\n\n${seg2}`, target: '', direction: 'en', alignments: null });

    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    // Only seg0 was skipped via context_exact + verified_fresh TM; seg1 & seg2 still called the model!
    assert.equal(ctrl.getSnapshot().tmReceipt?.reused, 1);
    assert.equal(ctrl.getSnapshot().tmReceipt?.modelCalls, 2);
    assert.equal(posted.length, 2);
    assert.deepEqual(posted[0].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Hsin' },
      { source: '黑海岸', target: 'Black Shores' },
    ]);
    assert.equal(validTranslationContext(posted[0].context), true);
    ctrl.dispose();
  }

  // --- Flow 4: when earlier segments yield no renderings, document_anchor omits established_renderings ---
  {
    const posted = [];
    const ctrl = createWorkbenchController({
      initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_USER_MEMORY_CONTEXT],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        posted.push(body);
        const reply = {
          kind: 'llm',
          text: `Plain sentence number ${posted.length}.`,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-empty-${posted.length}`,
        };
        return { response: json(reply), value: reply };
      },
    });
    ctrl.edit({
      source: `# 普通标题\n第一段普通描述。${padA}\n\n第二段普通描述。${padB}`,
      target: '',
      direction: 'en',
      alignments: null,
    });
    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    assert.equal(posted.length, 2);
    assert.ok(posted[1].context.document_anchor);
    assert.equal(Object.hasOwn(posted[1].context.document_anchor, 'established_renderings'), false);
    ctrl.dispose();
  }

  // --- Flow 5 (Blocker 6): clearPromptReferences clears cached promptReferences from baselines so later segments cannot read them back ---
  {
    const posted = [];
    const seg0 = `心在第一段出现。${padA}`;
    const seg1 = `心在第二段出现。${padB}`;
    const fullSource = `${seg0}\n\n${seg1}`;
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_PROMPT_REFERENCES,
      ],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        posted.push(body);
        const isFirst = posted.length === 1;
        const reply = {
          kind: 'llm',
          text: isFirst ? 'Hsin appears in segment one.' : 'Hsin appears in segment two.',
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-clear-refs-${posted.length}`,
          prompt_references: isFirst
            ? promptRefsPayload([{ kind: 'dictionary_reference', source: '心', zh: '心', en: 'Hsin' }])
            : promptRefsPayload([]),
        };
        return { response: json(reply), value: reply };
      },
    });
    ctrl.edit({
      source: fullSource,
      target: '',
      direction: 'en',
      alignments: [
        { source: { start: 0, end: Array.from(seg0).length, text: seg0 }, target: null },
        { source: { start: Array.from(seg0).length + 2, end: Array.from(fullSource).length, text: seg1 }, target: null },
      ],
    });
    await ctrl.translatePair(0);
    assert.equal(ctrl.getTranslationBaseline('en', seg0)?.promptReferences?.length, 1);

    // User clicks "Clear records": promptReferences are purged from both snapshot and baseline, while targetText stays intact.
    ctrl.clearPromptReferences();
    assert.equal(ctrl.getTranslationBaseline('en', seg0)?.targetText, 'Hsin appears in segment one.');
    assert.equal(ctrl.getTranslationBaseline('en', seg0)?.promptReferences, null);

    // Translating segment 1 must NOT resurrect the cleared `心 -> Hsin` prompt_reference in established_renderings.
    await ctrl.translatePair(1);
    assert.equal(posted.length, 2);
    assert.equal(posted[1].context.document_anchor?.established_renderings, undefined);
    ctrl.dispose();
  }
});

test('incremental accumulator matches full-scan extraction, harvests past 6-8 pairs up to 256, and prioritizes current-segment hits plus recency', async () => {
  const segments = Array.from({ length: 20 }, (_, i) => {
    const extra = i === 18 ? '角色0再次现身。' : '';
    return {
      source: `角色${i}：准备。\n我们前往《地点${i}》。${extra}`,
      target: `Role ${i}: Ready.\nWe head to "Place ${i}".${i === 18 ? ' Role 0 appears again.' : ''}`,
    };
  });

  const acc = createEstablishedRenderingAccumulator({ direction: 'en' });
  for (let i = 0; i < segments.length; i += 1) {
    await acc.addSegment(segments[i]);
    const currentSource = `本段提到角色2与地点17。`;
    assert.deepEqual(
      acc.project({ currentSource }),
      await extractEstablishedRenderings(segments.slice(0, i + 1), { direction: 'en', currentSource }),
      `incremental vs full-scan mismatch at segment ${i}`,
    );
    assert.deepEqual(
      acc.project(),
      await extractEstablishedRenderings(segments.slice(0, i + 1), { direction: 'en' }),
      `default projection mismatch at segment ${i}`,
    );
  }

  // Pool retains all 40 harvested pairs across 20 segments (never truncates at 6-8),
  // while projection strictly obeys the 6-pair / 420-scalar wire contract.
  assert.equal(acc.poolSize(), 40);
  const projected = acc.project({ currentSource: '本段提到角色2与地点17。' });
  assert.equal(projected.length, 6);
  // Hits on currentSource come first, followed by most recently appeared entries
  // (segment 19, and segment 18 where 角色0 re-appeared), never stale segment 1 entries.
  assert.deepEqual(projected.map(p => p.source), [
    '角色2',
    '地点17',
    '地点19',
    '角色19',
    '地点18',
    '角色18',
  ]);

  // Recency refresh brings an early protagonist re-mentioned in segment 18 ahead of dormant mid-manuscript terms.
  const withoutLateHits = acc.project({ currentSource: '纯叙述段落。' });
  assert.deepEqual(withoutLateHits.map(p => p.source), [
    '地点19',
    '角色19',
    '地点18',
    '角色18',
    '角色0',
    '地点17',
  ]);

  // Pool cap enforces ESTABLISHED_RENDERINGS_POOL_LIMIT (256) cleanly without throwing or overflowing.
  const bigAcc = createEstablishedRenderingAccumulator({ direction: 'en' });
  await bigAcc.addSegments(
    Array.from({ length: ESTABLISHED_RENDERINGS_POOL_LIMIT + 20 }, (_, i) => ({
      source: `《专名${i}》出现。`,
      target: `"Entity ${i}" appears.`,
    })),
  );
  assert.equal(bigAcc.poolSize(), ESTABLISHED_RENDERINGS_POOL_LIMIT);
  assert.equal(
    bigAcc.project({ currentSource: '本段提到专名12与专名255。' }).map(p => p.source)[0],
    '专名12',
  );
  assert.equal(
    bigAcc.project({ currentSource: '本段提到专名12与专名255。' }).map(p => p.source)[1],
    '专名255',
  );
});

test('WorkbenchController harvests late-segment terms across long runs and invalidates incremental cache when an earlier segment is edited', async () => {
  const pad = '甲'.repeat(1_050);
  const posted = [];
  const segSources = Array.from({ length: 12 }, (_, i) => (
    i === 11
      ? `角色0与《星炬学院》在尾段会合。${pad}`
      : i === 10
        ? `角色10：准备。\n我们抵达《星炬学院》。${pad}`
        : `角色${i}：准备。\n前往《地点${i}》。${pad}`
  ));

  const ctrl = createWorkbenchController({
    initialCapabilities: [
      CAPABILITY_TRANSLATION_CONTEXT,
      CAPABILITY_USER_MEMORY_CONTEXT,
      CAPABILITY_PROMPT_REFERENCES,
    ],
    initialMode: 'manuscript',
    post: async (_path, body) => {
      const idx = posted.length;
      posted.push(body);
      let text = `Role ${idx}: Ready.\nHeading to "Place ${idx}".`;
      let refs = [];
      if (idx === 0) {
        text = 'Hsin: Ready.\nHeading to "Black Shores".';
        refs = [{ kind: 'dictionary_reference', source: '角色0', zh: '角色0', en: 'Hsin' }];
      } else if (idx === 10) {
        text = 'Role 10: Ready.\nWe arrived at "Starlight Academy".';
      } else if (idx === 11) {
        text = 'Hsin met at "Starlight Academy".';
      } else if (idx === 12) {
        text = 'Xin met at "Starlight Academy".';
      }
      const reply = {
        kind: 'llm',
        text,
        direction: 'en',
        dictionary_miss: false,
        request_id: `req-long-${idx}`,
        prompt_references: promptRefsPayload(refs),
      };
      return { response: json(reply), value: reply };
    },
  });

  ctrl.edit({ source: segSources.join('\n\n'), target: '', direction: 'en', alignments: null });
  await ctrl.startTranslateRun();
  await waitRunDone(ctrl);

  assert.equal(posted.length, 12);
  // Segment 11 (after >8 segments and >20 established pairs) still harvests segment 10's
  // `星炬学院 -> Starlight Academy` and prioritizes both current-segment hits in document_anchor.
  const seg11Anchor = posted[11].context.document_anchor;
  assert.ok(seg11Anchor);
  assert.equal(validTranslationContext(posted[11].context), true);
  assert.equal(seg11Anchor.established_renderings.length, 6);
  assert.deepEqual(seg11Anchor.established_renderings.slice(0, 2), [
    { source: '角色0', target: 'Hsin' },
    { source: '星炬学院', target: 'Starlight Academy' },
  ]);

  // Now simulate explicit alignments (as after reviewing a manuscript) and edit segment 0's translation.
  const paraSources = segSources.map((s) => s);
  const paraTargets = posted.map((_, idx) => (
    idx === 0
      ? 'Hsin: Ready.\nHeading to "Black Shores".'
      : idx === 10
        ? 'Role 10: Ready.\nWe arrived at "Starlight Academy".'
        : idx === 11
          ? 'Hsin met at "Starlight Academy".'
          : `Role ${idx}: Ready.\nHeading to "Place ${idx}".`
  ));
  let srcCursor = 0;
  let tgtCursor = 0;
  const fullSource = paraSources.join('\n\n');
  const fullTarget = paraTargets.join('\n\n');
  const alignments = paraSources.map((s, idx) => {
    const t = paraTargets[idx];
    const sLen = Array.from(s).length;
    const tLen = Array.from(t).length;
    const entry = {
      source: { start: srcCursor, end: srcCursor + sLen, text: s },
      target: { start: tgtCursor, end: tgtCursor + tLen, text: t },
    };
    srcCursor += sLen + 2;
    tgtCursor += tLen + 2;
    return entry;
  });
  ctrl.edit({ source: fullSource, target: fullTarget, direction: 'en', alignments });

  // User revises segment 0's rendering (`Hsin` -> `Xin`). Re-translating segment 11 must invalidate
  // the incremental cache and emit `角色0 -> Xin` instead of the stale `Hsin`.
  const revised = ctrl.reviseSegmentText(0, 'Hsin: Ready.\nHeading to "Black Shores".', 'Xin: Ready.\nHeading to "Black Shores".');
  assert.equal(revised.applied, true);

  await ctrl.translatePair(11);
  assert.equal(posted.length, 13);
  const retranslatedAnchor = posted[12].context.document_anchor;
  assert.ok(retranslatedAnchor);
  assert.equal(validTranslationContext(posted[12].context), true);
  assert.deepEqual(retranslatedAnchor.established_renderings.slice(0, 2), [
    { source: '角色0', target: 'Xin' },
    { source: '星炬学院', target: 'Starlight Academy' },
  ]);
  ctrl.dispose();
});

test('SectionPathTracker mirrors Core depth stack (sibling reset, cross-level jump, 3-level/120-scalar clamp)', () => {
  const tracker = new SectionPathTracker();
  assert.deepEqual(tracker.path, []);

  // Sibling heading closes prior subtree rather than keeping it as parent.
  assert.deepEqual(tracker.feed('## 第一章\n### 小节一\n正文'), ['第一章', '小节一']);
  assert.deepEqual(tracker.feed('## 第二章\n正文'), ['第二章']);

  // Cross-level jump and >3 levels: full depth stack is retained so popping back restores root.
  const deep = new SectionPathTracker();
  deep.feed('# 瑝珑攻略\n### 特殊机制');
  assert.deepEqual(deep.path, ['瑝珑攻略', '特殊机制']);
  deep.feed('## 战斗循环\n### 协奏阶段\n#### 爆发窗口');
  assert.deepEqual(deep.path, ['战斗循环', '协奏阶段', '爆发窗口']);
  // Returning to ## closes ####, ###, and ## while keeping # 瑝珑攻略 on the stack.
  deep.feed('## 队伍搭配');
  assert.deepEqual(deep.path, ['瑝珑攻略', '队伍搭配']);

  // Breadcrumb exceeding 120 scalars drops outermost levels first; a single >120 heading clips cleanly.
  assert.deepEqual(
    boundedSectionPath(['外'.repeat(50), '中'.repeat(50), '内'.repeat(50)]),
    ['中'.repeat(50), '内'.repeat(50)],
  );
  assert.deepEqual(
    boundedSectionPath(['单'.repeat(130)]),
    ['单'.repeat(120)],
  );

  // Over 8 segments after a heading, extractSectionPath keeps the full chapter breadcrumb.
  const longSegments = [
    '# 总纲\n## 第一章\n### 首领战\n开篇内容。',
    ...Array.from({ length: 12 }, (_, i) => `普通过渡段落 ${i + 1}。`),
  ];
  const pathAt12 = extractSectionPath(longSegments, 12);
  assert.deepEqual(pathAt12, ['总纲', '第一章', '首领战']);

  // Long-doc mode sends section_path and omits section_heading; legacy mode falls back deepest level to section_heading.
  const longAnchor = extractDocumentAnchor(longSegments, 12, [], {
    longDocLedger: true,
    sectionPath: pathAt12,
  });
  assert.ok(longAnchor);
  assert.deepEqual(longAnchor.section_path, ['总纲', '第一章', '首领战']);
  assert.equal(Object.hasOwn(longAnchor, 'section_heading'), false);
  assert.equal(validTranslationContext({ document_anchor: longAnchor }), true);

  const legacyAnchor = extractDocumentAnchor(longSegments, 12, [], {
    longDocLedger: false,
    sectionPath: pathAt12,
  });
  assert.ok(legacyAnchor);
  assert.equal(legacyAnchor.section_heading, '首领战');
  assert.equal(Object.hasOwn(legacyAnchor, 'section_path'), false);
  assert.equal(validTranslationContext({ document_anchor: legacyAnchor }), true);
});

test('long-doc-ledger accumulator enforces 12-pair / 720-scalar bounds, human-over-auto override & priority, and recurrence support ranking', async () => {
  // 1. Same source: human overrides earlier auto (including quoted spans), while later auto never overwrites human.
  const acc = createEstablishedRenderingAccumulator({ direction: 'en' });
  await acc.addSegment({
    source: '心：准备。\n前往《黑海岸》。',
    target: 'Heart: Ready.\nHead to "Black Coast".',
    authority: 'auto',
  });
  await acc.addSegment({
    source: '心：确认。\n再次确认《黑海岸》。',
    target: 'Hsin: Confirmed.\nReconfirm "Black Shores".',
    authority: 'human',
  });
  await acc.addSegment({
    source: '心：漂移。\n模型再次漂移到《黑海岸》。',
    target: 'Core: Drifted.\nModel drifted to "Dark Shore".',
    authority: 'auto',
  });
  assert.deepEqual(acc.project({ longDocLedger: true }), [
    { source: '心', target: 'Hsin', authority: 'human' },
    { source: '黑海岸', target: 'Black Shores', authority: 'human' },
  ]);
  // Legacy projection omits authority.
  assert.deepEqual(acc.project({ longDocLedger: false }), [
    { source: '心', target: 'Hsin' },
    { source: '黑海岸', target: 'Black Shores' },
  ]);

  // 2. Human strictly outranks auto across 12 slots: 14 auto pairs + 2 late human pairs keep both human pairs first.
  const rankedAcc = createEstablishedRenderingAccumulator({ direction: 'en' });
  await rankedAcc.addSegments([
    ...Array.from({ length: 14 }, (_, i) => ({
      source: `《自动词${i}》出现在本段。`,
      target: `"AutoTerm ${i}" appears here.`,
      authority: 'auto',
    })),
    // Recurring auto term (自动词1 appears in 3 total segments) should outrank one-off guesses when slots are contended.
    {
      source: '本段再次提及自动词1，无新专名。',
      target: 'This segment mentions AutoTerm 1 again.',
      authority: 'auto',
    },
    {
      source: '本段第三次提及自动词1，并加入《人工词A》。',
      target: 'Third mention of AutoTerm 1 plus "HumanTerm A".',
      authority: 'human',
    },
    {
      source: '人工确认《人工词B》。',
      target: 'Human confirmed "HumanTerm B".',
      authority: 'human',
    },
  ]);

  const projectedLong = rankedAcc.project({
    currentSource: '当前段未命中任何专名。',
    longDocLedger: true,
  });
  assert.equal(projectedLong.length, 12);
  // Both human pairs come first (most recently seen human pair first).
  assert.deepEqual(projectedLong.slice(0, 2), [
    { source: '人工词B', target: 'HumanTerm B', authority: 'human' },
    { source: '人工词A', target: 'HumanTerm A', authority: 'human' },
  ]);
  // Recurring AutoTerm 1 (supportCount=3) outranks one-off auto terms.
  assert.equal(projectedLong[2].source, '自动词1');
  assert.equal(projectedLong[2].authority, 'auto');

  // 3. 720-scalar budget in longDocLedger mode vs 420-scalar budget in legacy mode.
  const widePairs = Array.from({ length: 12 }, (_, i) => ({
    source: `S${i}${'甲'.repeat(40)}`,
    target: `T${i}${'A'.repeat(40)}`,
    authority: i < 2 ? 'human' : 'auto',
  }));
  const longAnchor = extractDocumentAnchor(['# 标题\n段一', '段二'], 1, widePairs, {
    longDocLedger: true,
    sectionPath: ['标题'],
    entityProfiles: [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '小姐' }],
  });
  assert.ok(longAnchor);
  assert.equal(validTranslationContext({ document_anchor: longAnchor }), true);
  assert.ok((longAnchor.established_renderings?.length ?? 0) > 6);
  assert.ok((longAnchor.established_renderings?.length ?? 0) <= 12);
  assert.equal(longAnchor.established_renderings?.[0]?.authority, 'human');
  assert.deepEqual(longAnchor.entity_profiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '小姐' }]);

  const legacyAnchor = extractDocumentAnchor(['# 标题\n段一', '段二'], 1, widePairs, {
    longDocLedger: false,
    sectionPath: ['标题'],
    entityProfiles: [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '小姐' }],
  });
  assert.ok(legacyAnchor);
  assert.equal(validTranslationContext({ document_anchor: legacyAnchor }), true);
  assert.ok((legacyAnchor.established_renderings?.length ?? 0) <= 6);
  assert.ok(legacyAnchor.established_renderings?.every(p => !Object.hasOwn(p, 'authority')));
  assert.equal(Object.hasOwn(legacyAnchor, 'entity_profiles'), false);
});

test('entity_profiles validation, session clear on manuscript switch, and WorkbenchController long-doc-ledger-v1 end-to-end propagation vs legacy fallback', async () => {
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

  // 3. End-to-end WorkbenchController with long-doc-ledger-v1 enabled vs legacy Core (capability absent).
  const pad = '甲'.repeat(1_050);
  const sources = [
    `# 瑝珑纪事\n## 第一章\n### 序幕\n心：准备。\n前往《黑海岸》。${pad}`,
    ...Array.from({ length: 10 }, (_, i) => `角色${i + 1}：准备。\n探索《遗迹${i + 1}》。${pad}`),
    `心与《遗迹10》在终章相遇。${pad}`,
  ];

  const runScenario = async (withLongDocLedger) => {
    const posted = [];
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_PROMPT_REFERENCES,
        ...(withLongDocLedger ? [CAPABILITY_LONG_DOC_LEDGER] : []),
      ],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        const idx = posted.length;
        posted.push(body);
        const text = idx === 0
          ? '# Huanglong Chronicles\n## Chapter 1\n### Prologue\nHsin: Ready.\nHead to "Black Shores".'
          : idx <= 10
            ? `Role ${idx}: Ready.\nExplore "Ruins ${idx}".`
            : 'Hsin met at "Ruins 10".';
        const reply = {
          kind: 'llm',
          text,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-ledger-${withLongDocLedger ? 'new' : 'old'}-${idx}`,
          prompt_references: promptRefsPayload([]),
        };
        return { response: json(reply), value: reply };
      },
    });
    ctrl.edit({ source: sources.join('\n\n'), target: '', direction: 'en', alignments: null });
    assert.equal(
      ctrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Miss' }).ok,
      true,
    );
    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    // Edit segment 0 manually (removes it from untouchedMachineTargetSegments -> human authority),
    // then retranslate segment 11 to verify human vs auto authority distinction.
    const edited = ctrl.reviseSegmentText(
      0,
      '# Huanglong Chronicles\n## Chapter 1\n### Prologue\nHsin: Ready.\nHead to "Black Shores".',
      '# Huanglong Chronicles\n## Chapter 1\n### Prologue\nXin: Ready.\nHead to "Black Shores".',
    );
    assert.equal(edited.applied, true);
    await ctrl.translatePair(11);
    ctrl.dispose();
    return posted;
  };

  // New Core (long-doc-ledger-v1 enabled):
  const newPosted = await runScenario(true);
  assert.equal(newPosted.length, 13);
  // Segment 0 carries entity_profiles immediately.
  assert.deepEqual(newPosted[0].context.document_anchor?.entity_profiles, [
    { name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Miss' },
  ]);
  assert.equal(validTranslationContext(newPosted[0].context), true);

  // Segment 11 (11 segments after headings, past 8-segment window) keeps full section_path, 12-slot renderings, and entity_profiles.
  const seg11New = newPosted[11].context.document_anchor;
  assert.ok(seg11New);
  assert.deepEqual(seg11New.section_path, ['瑝珑纪事', '第一章', '序幕']);
  assert.equal(Object.hasOwn(seg11New, 'section_heading'), false);
  assert.equal(seg11New.established_renderings.length, 12);
  assert.ok(seg11New.established_renderings.every(item => item.authority === 'auto'));
  assert.deepEqual(seg11New.entity_profiles, [{ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Miss' }]);
  assert.equal(validTranslationContext(newPosted[11].context), true);

  // Retranslation of segment 11 after manual edit of ONLY `Hsin -> Xin` in segment 0 marks ONLY
  // the modified pair (`心 -> Xin`) as `human`; untouched pairs (`瑝珑纪事`, `黑海岸`) remain `auto`.
  const retrNew = newPosted[12].context.document_anchor;
  assert.ok(retrNew);
  assert.equal(validTranslationContext(newPosted[12].context), true);
  assert.equal(retrNew.established_renderings.length, 12);
  assert.deepEqual(retrNew.established_renderings[0], { source: '心', target: 'Xin', authority: 'human' });
  assert.ok(
    retrNew.established_renderings.slice(1).every(item => item.authority === 'auto'),
    `expected untouched pairs to remain auto, got ${JSON.stringify(retrNew.established_renderings.slice(0, 4))}`,
  );
  assert.equal(retrNew.established_renderings[1].source, '遗迹10');
  assert.equal(retrNew.established_renderings[1].authority, 'auto');

  // Old Core (without long-doc-ledger-v1): degrades cleanly to deepest section_heading, 6 pairs without authority, no entity_profiles.
  const oldPosted = await runScenario(false);
  assert.equal(oldPosted.length, 13);
  assert.equal(oldPosted[0].context.document_anchor, undefined);
  const seg11Old = oldPosted[11].context.document_anchor;
  assert.ok(seg11Old);
  assert.equal(seg11Old.section_heading, '序幕');
  assert.equal(Object.hasOwn(seg11Old, 'section_path'), false);
  assert.equal(Object.hasOwn(seg11Old, 'entity_profiles'), false);
  assert.equal(seg11Old.established_renderings.length, 6);
  assert.ok(seg11Old.established_renderings.every(item => !Object.hasOwn(item, 'authority')));
  assert.equal(validTranslationContext(oldPosted[11].context), true);

  // 4. Single-document translateInReview forwards entity_profiles only when long-doc-ledger-v1 is enabled.
  for (const enabled of [true, false]) {
    const singlePosted = [];
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        ...(enabled ? [CAPABILITY_LONG_DOC_LEDGER] : []),
      ],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        singlePosted.push(body);
        const reply = { kind: 'llm', text: 'Jinhsi arrived.', direction: 'en', dictionary_miss: false, request_id: 'req-single' };
        return { response: json(reply), value: reply };
      },
    });
    ctrl.edit({ source: '今汐到了。', target: '', direction: 'en', alignments: null });
    ctrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: '' });
    await ctrl.translateInReview();
    assert.equal(singlePosted.length, 1);
    if (enabled) {
      assert.deepEqual(singlePosted[0].context.document_anchor?.entity_profiles, [
        { name: '今汐', rendering: 'Jinhsi', pronoun: 'she' },
      ]);
      assert.equal(validTranslationContext(singlePosted[0].context), true);
    } else {
      assert.equal(singlePosted[0].context.document_anchor, undefined);
    }
    ctrl.dispose();
  }
});

test('PR #135 regressions: pair-level edit authority (including partial_tail), current-segment hits survive 12 unrelated human pairs, and exact remaining budget prevents tail-dropping current hits', async () => {
  // --- Regression 1 (Blocker 1): pair-level human authority on partial edits + partial_tail + explicit confirmation ---
  {
    const acc = createEstablishedRenderingAccumulator({ direction: 'en' });
    await acc.addSegment({
      source: '# 瑝珑纪事\n心：准备。\n前往《黑海岸》。',
      target: '# Huanglong Chronicles\nXin: Ready.\nHead to "Black Shores".',
      authority: 'human',
      baselineTarget: '# Huanglong Chronicles\nHsin: Ready.\nHead to "Black Shores".',
    });
    assert.deepEqual(acc.project({ longDocLedger: true }), [
      { source: '心', target: 'Xin', authority: 'human' },
      { source: '黑海岸', target: 'Black Shores', authority: 'auto' },
      { source: '瑝珑纪事', target: 'Huanglong Chronicles', authority: 'auto' },
    ]);

    // Newline-only alignment fix on a line-count-mismatched machine baseline must keep untouched
    // renderings `auto`, while actually renaming one rendering in the same edit upgrades only that pair.
    const newlineOnlyAcc = createEstablishedRenderingAccumulator({ direction: 'en' });
    await newlineOnlyAcc.addSegment({
      source: '心：你好。\n秧秧：你好。',
      target: 'Hsin: Hello.\nYangyang: Hello.',
      authority: 'human',
      baselineTarget: 'Hsin: Hello. Yangyang: Hello.',
    });
    assert.deepEqual(newlineOnlyAcc.project({ longDocLedger: true }), [
      { source: '心', target: 'Hsin', authority: 'auto' },
      { source: '秧秧', target: 'Yangyang', authority: 'auto' },
    ]);

    const newlinePlusRenameAcc = createEstablishedRenderingAccumulator({ direction: 'en' });
    await newlinePlusRenameAcc.addSegment({
      source: '心：你好。\n秧秧：你好。',
      target: 'Xin: Hello.\nYangyang: Hello.',
      authority: 'human',
      baselineTarget: 'Hsin: Hello. Yangyang: Hello.',
    });
    assert.deepEqual(newlinePlusRenameAcc.project({ longDocLedger: true }), [
      { source: '心', target: 'Xin', authority: 'human' },
      { source: '秧秧', target: 'Yangyang', authority: 'auto' },
    ]);

    // Official prompt reference pre-filtering must enforce word boundaries so `Star` never
    // false-matches inside a human edit `Starlight` (otherwise WASM substring match would emit `星 -> Star (auto)`).
    const boundaryAcc = createEstablishedRenderingAccumulator({ direction: 'en' });
    await boundaryAcc.addSegment({
      source: '星：出发。',
      target: 'Starlight: Go.',
      authority: 'human',
      baselineTarget: 'Star: Go.',
      promptReferences: [{ kind: 'dictionary_reference', source: '星', zh: '星', en: 'Star' }],
    });
    assert.deepEqual(boundaryAcc.project({ longDocLedger: true }), [
      { source: '星', target: 'Starlight', authority: 'human' },
    ]);

    // partial_tail: edited MT prefix promotes only the edited pair (`心 -> Xin`), while untouched
    // `黑海岸 -> Black Shores` remains `auto`; explicitly confirming seg0 in TM promotes all pairs to `human`.
    const pad = '甲'.repeat(1_050);
    const seg0 = `心：准备。\n前往《黑海岸》。${pad}`;
    const seg1 = `心与《黑海岸》在第二段登场。${pad}`;
    const partialPosted = [];
    const { confirmTranslationMemoryEntry } = await import('../lib/translation-memory.ts');
    let tmEntries = [];
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_LONG_DOC_LEDGER,
      ],
      initialMode: 'manuscript',
      getTmEntries: () => tmEntries,
      post: async (_path, body) => {
        partialPosted.push(body);
        const reply = {
          kind: 'llm',
          text: 'Xin and "Black Shores" appear in segment two.',
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-partial-auth-${partialPosted.length}`,
        };
        return { response: json(reply), value: reply };
      },
    });
    // Record MT baseline for seg0, then edit ONLY `Hsin -> Xin` in target prefix and run partial_tail.
    ctrl.recordTranslationBaseline('en', seg0, {
      targetText: 'Hsin: Ready.\nHead to "Black Shores".',
      promptReferences: null,
      origin: 'machine',
    });
    ctrl.edit({
      source: `${seg0}\n\n${seg1}`,
      target: 'Xin: Ready.\nHead to "Black Shores".',
      direction: 'en',
      alignments: null,
    });
    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    assert.equal(partialPosted.length, 1);
    assert.deepEqual(partialPosted[0].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Xin', authority: 'human' },
      { source: '黑海岸', target: 'Black Shores', authority: 'auto' },
    ]);
    assert.equal(validTranslationContext(partialPosted[0].context), true);

    // Explicitly confirming seg0 in TM invalidates incremental cache and promotes all pairs in seg0 to `human`.
    const confirmed = confirmTranslationMemoryEntry([], {
      sourceText: seg0,
      targetText: 'Xin: Ready.\nHead to "Black Shores".',
      direction: 'en',
      prevSource: null,
      nextSource: seg1,
      origin: 'human_confirmed',
      termsDbRevision: REV_A,
      gameVersion: '3.7.0',
    });
    assert.equal(confirmed.status, 'added');
    tmEntries = confirmed.entries;
    await ctrl.translatePair(1);
    assert.equal(partialPosted.length, 2);
    assert.deepEqual(partialPosted[1].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Xin', authority: 'human' },
      { source: '黑海岸', target: 'Black Shores', authority: 'human' },
    ]);
    ctrl.dispose();
  }

  // --- Regression 2 (Blocker 2): 12 unrelated historical human pairs must NOT starve a current-segment auto hit ---
  {
    const explicit = Array.from({ length: 12 }, (_, i) => ({
      source: `旧词${i}`,
      target: `OldTerm ${i}`,
      authority: 'human',
    }));
    const acc = createEstablishedRenderingAccumulator({ direction: 'en', explicit });
    await acc.addSegment({
      source: '心：你好。',
      target: 'Hsin: Hello.',
      authority: 'auto',
    });
    assert.equal(acc.poolSize(), 13);
    const projected = acc.project({
      currentSource: '心回来了。',
      longDocLedger: true,
    });
    assert.equal(projected.length, 12);
    assert.equal(projected.some(item => item.source === '心' && item.target === 'Hsin' && item.authority === 'auto'), true);
    // Selected human pairs are emitted before selected auto pairs (Core authority output order).
    assert.deepEqual(
      projected.slice(0, 11).every(item => item.authority === 'human'),
      true,
    );
    assert.deepEqual(projected[11], { source: '心', target: 'Hsin', authority: 'auto' });
  }

  // --- Regression 3 (Blocker 3): exact remaining scalar budget prevents secondary blind tail truncation ---
  {
    const wide12 = Array.from({ length: 12 }, (_, i) => ({
      source: `名${i}`,
      target: `${'T'.repeat(49)}${i}`,
      authority: 'human',
    }));
    const topicText = '标'.repeat(100);
    const pathText = '节'.repeat(100);
    const segments = [`# ${topicText}\n## ${pathText}\n首段内容。`, '本段重点提及名11的去向。'];
    const sectionPath = [pathText];

    // 3a. Single-pass base budget -> accumulator.project(remainingRenderingScalars) -> finalizeDocumentAnchor.
    const base = extractDocumentAnchorBase(segments, 1, { longDocLedger: true, sectionPath });
    assert.ok(base);
    assert.equal(base.baseUsedScalars, 200);
    assert.equal(base.remainingRenderingScalars, 520);
    const acc = createEstablishedRenderingAccumulator({ direction: 'en', explicit: wide12 });
    const projected = acc.project({
      currentSource: segments[1],
      longDocLedger: true,
      maxTotalScalars: base.remainingRenderingScalars,
    });
    assert.equal(projected.some(item => item.source === '名11'), true);
    const anchorFromBase = finalizeDocumentAnchor(base, projected, {
      longDocLedger: true,
      currentSource: segments[1],
    });
    assert.ok(anchorFromBase);
    assert.equal(anchorFromBase.established_renderings?.some(item => item.source === '名11'), true);
    assert.equal(validTranslationContext({ document_anchor: anchorFromBase }), true);

    // 3b. Direct extractDocumentAnchor call with raw 12 pairs also preserves the current-segment hit `名11`.
    const anchorDirect = extractDocumentAnchor(segments, 1, wide12, {
      longDocLedger: true,
      sectionPath,
    });
    assert.ok(anchorDirect);
    assert.equal(anchorDirect.established_renderings?.some(item => item.source === '名11'), true);
    assert.equal(validTranslationContext({ document_anchor: anchorDirect }), true);
    const totalDirectScalars = Array.from(anchorDirect.topic).length
      + (anchorDirect.section_path ?? []).reduce((n, l) => n + Array.from(l).length, 0)
      + anchorDirect.active_entities.reduce((n, e) => n + Array.from(e).length, 0)
      + (anchorDirect.established_renderings ?? []).reduce((n, p) => n + Array.from(p.source).length + Array.from(p.target).length, 0);
    assert.ok(totalDirectScalars <= 720, `expected <= 720 scalars, got ${totalDirectScalars}`);

    // 3c. End-to-end WorkbenchController with large heading + section_path + entity_profiles still keeps current-segment hit `名11`.
    const pad = '甲'.repeat(1_050);
    const posted = [];
    const ctrl = createWorkbenchController({
      initialCapabilities: [
        CAPABILITY_TRANSLATION_CONTEXT,
        CAPABILITY_USER_MEMORY_CONTEXT,
        CAPABILITY_LONG_DOC_LEDGER,
      ],
      initialMode: 'manuscript',
      post: async (_path, body) => {
        const idx = posted.length;
        posted.push(body);
        const text = idx === 0
          ? `# ${'A'.repeat(40)}\n## ${'B'.repeat(40)}\n${Array.from({ length: 12 }, (_, i) => `Saw "${'T'.repeat(38)}${String(i).padStart(2, '0')}" here.`).join('\n')}`
          : 'Mentioning Name11 again.';
        const reply = {
          kind: 'llm',
          text,
          direction: 'en',
          dictionary_miss: false,
          request_id: `req-budget-${idx}`,
        };
        return { response: json(reply), value: reply };
      },
    });
    const seg0Lines = [
      `# ${topicText}`,
      `## ${pathText}`,
      ...Array.from({ length: 12 }, (_, i) => `提到了《专名术语${i}》。`),
    ].join('\n') + pad;
    const seg1Text = `本段再次提到专名术语11。${pad}`;
    ctrl.edit({ source: `${seg0Lines}\n\n${seg1Text}`, target: '', direction: 'en', alignments: null });
    ctrl.upsertEntityProfile({ name: '今汐', rendering: 'Jinhsi', pronoun: 'she', address: 'Miss' });
    await ctrl.startTranslateRun();
    await waitRunDone(ctrl);

    assert.equal(posted.length, 2);
    const seg1Anchor = posted[1].context.document_anchor;
    assert.ok(seg1Anchor);
    assert.equal(validTranslationContext(posted[1].context), true);
    // Scalar budget (720 - base 200 - profile 15 = 505) forces trimming below 12 pairs, yet 专名术语11 survives!
    assert.ok((seg1Anchor.established_renderings?.length ?? 0) < 12);
    assert.equal(
      seg1Anchor.established_renderings?.some(item => item.source === '专名术语11'),
      true,
      `expected 专名术语11 to survive exact remaining budget, got ${JSON.stringify(seg1Anchor.established_renderings?.map(p => p.source))}`,
    );
    ctrl.dispose();
  }
});

test('async WASM anchorExtract failure degrades safely without poisoning cache, and mid-flight draft edits discard stale translatePair', async () => {
  const pad = '甲'.repeat(1_050);
  const seg0 = `心：准备。${pad}`;
  const seg1 = `心继续向前走。${pad}`;
  const fullSource = `${seg0}\n\n${seg1}`;
  const alignments = [
    { source: { start: 0, end: Array.from(seg0).length, text: seg0 }, target: { start: 0, end: 'Hsin: Ready.'.length, text: 'Hsin: Ready.' } },
    { source: { start: Array.from(seg0).length + 2, end: Array.from(fullSource).length, text: seg1 }, target: null },
  ];

  // 1. Temporary Worker failure degrades established_renderings without failing translation or poisoning cache.
  const posted = [];
  const ctrl = createWorkbenchController({
    initialCapabilities: [
      CAPABILITY_TRANSLATION_CONTEXT,
      CAPABILITY_USER_MEMORY_CONTEXT,
      CAPABILITY_LONG_DOC_LEDGER,
    ],
    initialMode: 'manuscript',
    post: async (_path, body) => {
      posted.push(body);
      const reply = { kind: 'llm', text: 'Hsin kept moving.', direction: 'en', dictionary_miss: false, request_id: `req-deg-${posted.length}` };
      return { response: json(reply), value: reply };
    },
  });
  ctrl.edit({ source: fullSource, target: 'Hsin: Ready.', direction: 'en', alignments });
  setSharedTextKernelClientOverride({
    anchorExtract: async () => ({ ok: false, reason: 'wasm_load_failed' }),
  });
  try {
    await ctrl.translatePair(1);
    assert.equal(posted.length, 1);
    assert.equal(posted[0].context.document_anchor?.established_renderings, undefined);
  } finally {
    setSharedTextKernelClientOverride(null);
  }

  // After kernel recovers, retranslating segment 1 extracts `心 -> Hsin` cleanly (cache was not poisoned).
  await ctrl.translatePair(1);
  assert.equal(posted.length, 2);
  assert.deepEqual(posted[1].context.document_anchor?.established_renderings, [
    { source: '心', target: 'Hsin', authority: 'auto' },
  ]);
  ctrl.dispose();

  // 2. Editing the draft while async WASM anchorExtract is in flight aborts/discards the stale translatePair call.
  const racePosted = [];
  let releaseExtract;
  const raceCtrl = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_USER_MEMORY_CONTEXT],
    initialMode: 'manuscript',
    post: async (_path, body) => {
      racePosted.push(body);
      const reply = { kind: 'llm', text: 'Should never post', direction: 'en', dictionary_miss: false, request_id: 'req-stale' };
      return { response: json(reply), value: reply };
    },
  });
  raceCtrl.edit({ source: fullSource, target: 'Hsin: Ready.', direction: 'en', alignments });
  setSharedTextKernelClientOverride({
    anchorExtract: () => new Promise(resolve => {
      releaseExtract = () => resolve({ ok: true, result: { ok: true, data: [{ headings: [], renderings: [['心', 'Hsin']], bounded: [['心', 'Hsin']] }] } });
    }),
  });
  try {
    const inflight = raceCtrl.translatePair(1);
    raceCtrl.editText('target', 'Xin: Ready.', { coalesce: false });
    releaseExtract();
    await inflight;
    assert.equal(racePosted.length, 0);
    assert.equal(raceCtrl.getSnapshot().pairTranslating, null);
    assert.equal(raceCtrl.getSnapshot().draft.target, 'Xin: Ready.');
  } finally {
    setSharedTextKernelClientOverride(null);
    raceCtrl.dispose();
  }

  // 3. Revoking personal reference sharing consent while async WASM anchorExtract is in flight
  //    must strip user_glossary_references and memory_references before POST.
  //    The TM pair stays under the 400-scalar few-shot cap, so it really is attached when consent
  //    is on: a longer segment would make the empty values below pass even if the revocation broke.
  const consentSeg1 = '心继续向前走。';
  const consentSource = `${seg0}\n\n${consentSeg1}`;
  const consentAlignments = [
    { source: { start: 0, end: Array.from(seg0).length, text: seg0 }, target: { start: 0, end: 'Hsin: Ready.'.length, text: 'Hsin: Ready.' } },
    { source: { start: Array.from(seg0).length + 2, end: Array.from(consentSource).length, text: consentSeg1 }, target: null },
  ];
  const consentPosted = [];
  let releaseConsentExtract;
  const consentCtrl = createWorkbenchController({
    initialCapabilities: [CAPABILITY_TRANSLATION_CONTEXT, CAPABILITY_USER_MEMORY_CONTEXT],
    initialMode: 'manuscript',
    getTermbaseEntries: () => [{
      id: 'tb-privacy',
      source: '心',
      target: 'Hsin',
      direction: 'en',
      kind: 'preferred_term',
      note: 'test-note',
      updated_at: '2026-12-14T00:00:00Z',
    }],
    getTmEntries: () => [{
      id: 'tm-privacy',
      direction: 'en',
      source_text: consentSeg1,
      target_text: 'Hsin kept moving forward.',
      origin: 'human_confirmed',
      updated_at: '2026-12-14T00:00:00Z',
    }],
    post: async (_path, body) => {
      consentPosted.push(body);
      const reply = { kind: 'llm', text: 'Hsin kept moving.', direction: 'en', dictionary_miss: false, request_id: 'req-consent' };
      return { response: json(reply), value: reply };
    },
  });
  consentCtrl.setSendUserMemoryReferences(true);
  consentCtrl.edit({ source: consentSource, target: 'Hsin: Ready.', direction: 'en', alignments: consentAlignments });
  setSharedTextKernelClientOverride({
    anchorExtract: () => new Promise(resolve => {
      releaseConsentExtract = () => resolve({ ok: true, result: { ok: true, data: [{ headings: [], renderings: [['心', 'Hsin']], bounded: [['心', 'Hsin']] }] } });
    }),
  });
  try {
    const inflight = consentCtrl.translatePair(1);
    consentCtrl.setSendUserMemoryReferences(false);
    releaseConsentExtract();
    await inflight;
    assert.equal(consentPosted.length, 1);
    assert.equal(consentPosted[0].context.user_glossary_references, undefined);
    assert.equal(consentPosted[0].context.memory_references, undefined);
    assert.deepEqual(consentPosted[0].context.document_anchor?.established_renderings, [
      { source: '心', target: 'Hsin' },
    ]);
  } finally {
    setSharedTextKernelClientOverride(null);
    consentCtrl.dispose();
  }
});
