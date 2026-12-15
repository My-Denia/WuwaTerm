import assert from 'node:assert/strict';
import test from 'node:test';
import {
  DEFAULT_CONCORDANCE_LIMIT,
  MAX_CONCORDANCE_QUERY_SCALARS,
  buildConcordanceIndex,
  extractOfficialExamplesFromKnowledge,
  findConcordanceSpans,
  searchConcordance,
  splitTextBySpans,
} from '../lib/concordance.ts';

function makeTmEntry(overrides = {}) {
  return {
    direction: 'en',
    source_text: '高频共鸣波动引发残象潮。',
    target_text: 'High-frequency resonance fluctuations trigger a Tacet Discord outbreak.',
    prev_source_hash: null,
    next_source_hash: null,
    origin: 'human_confirmed',
    terms_db_revision: null,
    game_version: null,
    note: '',
    use_count: 1,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
    ...overrides,
  };
}

test('concordance searches source and target case-insensitively with whitespace normalization and exact highlight spans', () => {
  const entries = [
    makeTmEntry({
      source_text: '高频  共鸣\n波动 正在加剧',
      target_text: 'High-Frequency   Resonance\r\nFluctuation is intensifying.',
      use_count: 3,
    }),
    makeTmEntry({
      direction: 'zh',
      source_text: 'Resonance Liberation deals Spectro DMG.',
      target_text: '共鸣解放造成衍射伤害。',
      use_count: 2,
    }),
  ];
  const index = buildConcordanceIndex(entries);

  // Whitespace-normalized CJK source search spanning a newline.
  const zhHit = searchConcordance(index, '  共鸣 波动 ', { scope: 'source' });
  assert.equal(zhHit.totalMatches, 1);
  assert.equal(zhHit.matches[0].matchedIn, 'source');
  assert.equal(zhHit.matches[0].targetSpans.length, 0);
  const srcSpan = zhHit.matches[0].sourceSpans[0];
  assert.equal(entries[0].source_text.slice(srcSpan.start, srcSpan.end), '共鸣\n波动');

  // Case-insensitive English target search spanning multiple spaces + CRLF.
  const enHit = searchConcordance(index, 'resonance fluctuation', { scope: 'target' });
  assert.equal(enHit.totalMatches, 1);
  assert.equal(enHit.matches[0].matchedIn, 'target');
  const tgtSpan = enHit.matches[0].targetSpans[0];
  assert.equal(entries[0].target_text.slice(tgtSpan.start, tgtSpan.end), 'Resonance\r\nFluctuation');

  // Scope 'both' finds hits across both source and target regardless of direction when direction='all'.
  const bothHits = searchConcordance(index, 'resonance', { scope: 'both', direction: 'all' });
  assert.equal(bothHits.totalMatches, 2);
  assert.deepEqual(
    bothHits.matches.map(m => m.matchedIn).sort(),
    ['source', 'target'],
  );

  // Direction filter restricts cleanly.
  const onlyZhDir = searchConcordance(index, 'resonance', { scope: 'both', direction: 'zh' });
  assert.equal(onlyZhDir.totalMatches, 1);
  assert.equal(onlyZhDir.matches[0].entry.direction, 'zh');
});

test('findConcordanceSpans and splitTextBySpans preserve astral characters and multiple occurrences losslessly', () => {
  const text = '🔥 \u{20BB7}高能 共鸣，\u{20BB7}高能  共鸣！';
  const spans = findConcordanceSpans(text, '\u{20BB7}高能 共鸣');
  assert.equal(spans.length, 2);
  assert.equal(text.slice(spans[0].start, spans[0].end), '\u{20BB7}高能 共鸣');
  assert.equal(text.slice(spans[1].start, spans[1].end), '\u{20BB7}高能  共鸣');

  const segments = splitTextBySpans(text, spans);
  assert.equal(segments.map(s => s.text).join(''), text);
  assert.deepEqual(
    segments.filter(s => s.highlight).map(s => s.text),
    ['\u{20BB7}高能 共鸣', '\u{20BB7}高能  共鸣'],
  );
});

test('concordance ranks exact > prefix > substring, breaks ties by use_count and recency, and caps results cleanly', () => {
  const entries = [
    makeTmEntry({ source_text: '这是一段包含残象潮的长句子。', target_text: 'A long sentence.', use_count: 10, updated_at: '2026-12-10T00:00:00Z' }),
    makeTmEntry({ source_text: '残象潮', target_text: 'Tacet Discord Outbreak', use_count: 1, updated_at: '2026-12-01T00:00:00Z' }),
    makeTmEntry({ source_text: '残象潮来袭预警', target_text: 'Outbreak warning (older)', use_count: 2, updated_at: '2026-12-02T00:00:00Z' }),
    makeTmEntry({ source_text: '残象潮来袭预警', target_text: 'Outbreak warning (newer)', use_count: 2, updated_at: '2026-12-09T00:00:00Z' }),
  ];
  const index = buildConcordanceIndex(entries);
  const res = searchConcordance(index, '残象潮', { scope: 'source' });
  assert.equal(res.totalMatches, 4);
  assert.equal(res.matches[0].entry.source_text, '残象潮');
  assert.equal(res.matches[1].entry.target_text, 'Outbreak warning (newer)');
  assert.equal(res.matches[2].entry.target_text, 'Outbreak warning (older)');
  assert.equal(res.matches[3].entry.source_text, '这是一段包含残象潮的长句子。');

  // Guardrails: overly long or malformed queries fail cleanly without throwing.
  const tooLong = searchConcordance(index, 'a'.repeat(MAX_CONCORDANCE_QUERY_SCALARS + 1));
  assert.equal(tooLong.queryTooLong, true);
  assert.deepEqual(tooLong.matches, []);
  assert.deepEqual(searchConcordance(index, 'a\u0000b').matches, []);
  assert.deepEqual(searchConcordance(index, '\uD800').matches, []);
});

test('concordance aligns casefolding between index matching and highlight spans for Greek final sigma and length-changing Unicode', () => {
  const entries = [
    makeTmEntry({
      direction: 'zh',
      source_text: 'ΟΔΥΣΣΕΥΣ  ΤΡΟΙΑ',
      target_text: 'Odysseus Troy',
    }),
    makeTmEntry({
      direction: 'zh',
      source_text: 'İSTANBUL  ΟΔΥΣΣΕΥΣ',
      target_text: 'Istanbul Odysseus',
    }),
  ];
  const index = buildConcordanceIndex(entries);

  const greek = searchConcordance(index, 'οδυσσευς τροια', { scope: 'source' });
  assert.equal(greek.totalMatches, 1);
  assert.equal(greek.matches[0].sourceSpans.length, 1);
  const gSpan = greek.matches[0].sourceSpans[0];
  assert.equal(entries[0].source_text.slice(gSpan.start, gSpan.end), 'ΟΔΥΣΣΕΥΣ  ΤΡΟΙΑ');

  const mixed = searchConcordance(index, 'i\u0307stanbul οδυσσευς', { scope: 'source' });
  assert.equal(mixed.totalMatches, 1);
  assert.equal(mixed.matches[0].sourceSpans.length, 1);
  const mSpan = mixed.matches[0].sourceSpans[0];
  assert.equal(entries[1].source_text.slice(mSpan.start, mSpan.end), 'İSTANBUL  ΟΔΥΣΣΕΥΣ');
});

test('concordance searches 10,000 TM entries accurately and bounds output to Top 50', () => {
  const entries = Array.from({ length: 10_000 }, (_, i) => makeTmEntry({
    source_text: i % 100 === 0
      ? `第 ${i} 段：高频共鸣波动触发了第 ${i} 号共鸣信标。`
      : `普通剧情对话片段编号 ${i}，描述今州城日常巡逻记录。`,
    target_text: i % 100 === 0
      ? `Segment ${i}: High-frequency resonance fluctuation triggered beacon #${i}.`
      : `Routine patrol log segment ${i} across Jinzhou city districts.`,
    use_count: (i % 7) + 1,
    updated_at: `2026-12-${String((i % 28) + 1).padStart(2, '0')}T00:00:00Z`,
  }));

  const index = buildConcordanceIndex(entries);

  const selective = searchConcordance(index, '高频共鸣波动');
  assert.equal(selective.totalMatches, 100);
  assert.equal(selective.matches.length, DEFAULT_CONCORDANCE_LIMIT);
  assert.equal(selective.truncated, true);
  assert.ok(selective.matches.every(m => m.sourceSpans.length > 0));

  const broad = searchConcordance(index, 'Jinzhou');
  assert.equal(broad.totalMatches, 9900);
  assert.equal(broad.matches.length, DEFAULT_CONCORDANCE_LIMIT);
  assert.equal(broad.truncated, true);
  assert.ok(broad.matches.every(m => m.targetSpans.length > 0));
});

test('extractOfficialExamplesFromKnowledge deduplicates bilingual contexts and degrades cleanly when absent', () => {
  const hits = [
    {
      entity_id: 'e1',
      zh: '残象潮',
      en: 'Tacet Discord Outbreak',
      contexts: [
        {
          context_kind: 'dialogue',
          source_file: 'story.json',
          text_key: 'k1',
          zh_text: '残象潮即将逼近防线。',
          en_text: 'A Tacet Discord Outbreak is closing in on the defense line.',
          truncated: false,
        },
        {
          context_kind: 'dialogue',
          source_file: 'story.json',
          text_key: 'k1',
          zh_text: '残象潮即将逼近防线。',
          en_text: 'A Tacet Discord Outbreak is closing in on the defense line.',
          truncated: false,
        },
      ],
    },
    {
      entity_id: 'e2',
      zh: '今汐',
      en: 'Jinhsi',
      // No contexts attached
    },
  ];
  const examples = extractOfficialExamplesFromKnowledge(hits);
  assert.equal(examples.length, 1);
  assert.equal(examples[0].entityZh, '残象潮');
  assert.equal(examples[0].enText, 'A Tacet Discord Outbreak is closing in on the defense line.');
  assert.deepEqual(extractOfficialExamplesFromKnowledge([{ entity_id: 'e3', zh: '声骸', en: 'Echo' }]), []);
});
