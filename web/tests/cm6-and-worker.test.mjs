import { projection, summary } from '../lib/draft-ownership.ts';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { ChangeSet, EditorSelection, EditorState } from '@codemirror/state';
import { attachLeaveGuardListeners } from '../app/components/workspace/use-canonical-guard.ts';
import {
  buildWorkspaceHighlights,
  resolveCm6Highlights,
  resolveCm6Span,
  scalarToUtf16InSession,
} from '../app/components/workspace/workspace-highlights.ts';
import {
  pastedArticle,
  scalarLength,
  utf16Span,
  utf16ToScalar,
} from '../lib/text-offsets.js';
import { highlightSegments, scalarToUtf16 } from '../lib/review-report.js';
import { matchingSave, rememberSave, saveMarker } from '../lib/workbench-store.ts';
import { createWorkbenchController } from '../lib/workbench-controller.ts';
import { makeChoice, serializeWorkfile, WORKFILE_FORMAT_V2, WORKFILE_FORMAT_V3, WORKFILE_FORMAT_V7, WORKFILE_FORMAT_V8 } from '../lib/manuscript.js';
import { sha256Hex } from '../lib/review-report.js';
import { reconcileSemanticDecisions } from '../lib/semantic-decisions.js';
import { semanticIssueId } from '../lib/semantic-review.js';
import { issueStatus } from '../lib/semantic-state.js';
import { paragraphProtectionOf, protectedParagraphs } from '../lib/workbench-protection.ts';
import { fixture as manuscriptFixture } from './fixtures/manuscript.mjs';

test('document-level EOL round-trip: CRLF plain text imports as LF, exports CRLF, and resets on clear/replace with undo', async () => {
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const crlfTxt = '第一段。\r\n\r\n第二段。';
  const res = await doc.importFile({
    name: 'chapter.txt',
    size: Buffer.byteLength(crlfTxt),
    arrayBuffer: async () => Buffer.from(crlfTxt),
  });
  assert.equal(res.status, 'imported');
  assert.equal(doc.getSnapshot().draft.source, '第一段。\n\n第二段。');
  assert.equal(doc.getSnapshot().sourceEol, '\r\n');
  assert.equal(doc.getSnapshot().targetEol, '\r\n');

  doc.editText('target', 'First.\n\nSecond.');
  assert.equal(doc.exportTxt().content, 'First.\r\n\r\nSecond.');
  assert.equal(doc.exportProseTxt().content, '第一段。\r\n\r\n第二段。\r\n\r\n---\r\n\r\nFirst.\r\n\r\nSecond.');

  // Clearing resets EOL to LF; undo restores CRLF memory.
  assert.equal(doc.clearDraft(), true);
  assert.equal(doc.getSnapshot().sourceEol, '\n');
  assert.equal(doc.getSnapshot().targetEol, '\n');
  doc.undo();
  assert.equal(doc.getSnapshot().sourceEol, '\r\n');
  assert.equal(doc.exportTxt().content, 'First.\r\n\r\nSecond.');

  // Replacing with an LF plain-text document resets EOL to LF.
  doc.replaceWithText('LF only\nline 2');
  assert.equal(doc.getSnapshot().sourceEol, '\n');
  assert.equal(doc.getSnapshot().targetEol, '\n');
  doc.editText('target', 'Line 1\nLine 2');
  assert.equal(doc.exportTxt().content, 'Line 1\nLine 2');

  // Clipboard paste carrying CRLF (normalized to LF by CM6/textarea, with `{ eol: '\r\n' }`) restores CRLF on plain-text export,
  // while `.wuwaterm` v8 save preserves the frozen 18-key schema with LF text.
  doc.clearDraft();
  doc.editText('source', 'a\nb', { eol: '\r\n' });
  doc.editText('target', 'A\nB');
  assert.equal(doc.getSnapshot().sourceEol, '\r\n');
  assert.equal(doc.getSnapshot().targetEol, '\r\n');
  assert.equal(doc.exportTxt().content, 'A\r\nB');
  assert.equal(doc.exportProseTxt().content, 'a\r\nb\r\n\r\n---\r\n\r\nA\r\nB');
  const savedV8 = JSON.parse(doc.save().content);
  assert.equal(savedV8.format, WORKFILE_FORMAT_V8);
  assert.equal(Object.keys(savedV8).length, 18);
  assert.equal(savedV8.source, 'a\nb');
  assert.equal(savedV8.target, 'A\nB');
  doc.dispose();
});

test('legacy CRLF workfile migrates once to LF, remaps alignments/choices/findings/v8 units, and restores CRLF on exportTxt', async () => {
  const rawSource = '  😀前\r\n今汐。\r\n声骸。  ';
  const rawTarget = ' 😀prefix\r\nJinhsi.\r\nEcho. ';
  const report = manuscriptFixture(rawSource, rawTarget, 'en').report;
  const alignments = [
    { source: report.findings[0].source_span, target: report.findings[0].target_span },
    { source: report.findings[1].source_span, target: report.findings[1].target_span },
  ];
  const choice = makeChoice({
    source: rawSource, direction: 'en', alignments, report,
    finding: report.findings[0], candidate: report.findings[0].candidates[0],
  });
  const workfile = serializeWorkfile({
    source: rawSource, target: rawTarget, direction: 'en', alignments,
    choices: [choice],
    history: [{ source: rawSource, target: rawTarget, direction: 'en', alignments, report, resolutions: [] }],
  });

  const doc = await openWorkfile('legacy-crlf.json', workfile);
  const snap = doc.getSnapshot();
  assert.equal(snap.draft.source, '  😀前\n今汐。\n声骸。  ');
  assert.equal(snap.draft.target, ' 😀prefix\nJinhsi.\nEcho. ');
  assert.equal(snap.sourceEol, '\r\n');
  assert.equal(snap.targetEol, '\r\n');
  assert.equal(snap.notice, 'imported');
  const sliceScalars = (text, [a, b]) => Array.from(text).slice(a, b).join('');
  const mem = projection(snap.draft).query({ op: 'memory' });
  const paired = mem.filter(u => u.target !== null);
  const pending = mem.filter(u => u.target === null);
  assert.equal(paired.length, 2);
  assert.equal(pending.length, 3);
  assert.deepEqual(
    paired.map(u => [sliceScalars(snap.draft.source, u.source), sliceScalars(snap.draft.target, u.target)]),
    [['今汐', 'Jinhsi'], ['声骸', 'Echo']],
  );
  assert.deepEqual(pending.map(u => sliceScalars(snap.draft.source, u.source)), ['😀前', '。', '。']);
  // Remapped findings and choices validate against the LF buffer.
  for (const f of snap.reports[0].report.findings) {
    assert.ok(highlightSegments(snap.draft.source, f.source_span));
    assert.ok(highlightSegments(snap.draft.target, f.target_span));
  }
  assert.ok(highlightSegments(snap.draft.source, snap.choices[0].source_span));
  assert.equal(doc.exportTxt().content, rawTarget);
  const savedStr = doc.save().content;
  const saved = JSON.parse(savedStr);
  assert.equal(saved.source, snap.draft.source);
  assert.equal(saved.target, snap.draft.target);
  const savedPaired = saved.translation_state.units.filter(u => u.t !== null);
  const savedPending = saved.translation_state.units.filter(u => u.t === null);
  assert.equal(savedPaired.length, 2);
  assert.equal(savedPending.length, 3);
  assert.deepEqual(
    savedPaired.map(u => [sliceScalars(saved.source, u.s), sliceScalars(saved.target, u.t)]),
    [['今汐', 'Jinhsi'], ['声骸', 'Echo']],
  );
  // Reopening the saved LF workfile reproduces the exact same 2 paired + 3 pending units.
  const reopened = await openWorkfile('reopened.json', savedStr);
  const reopenedMem = projection(reopened.getSnapshot().draft).query({ op: 'memory' });
  assert.equal(reopenedMem.filter(u => u.target !== null).length, 2);
  assert.equal(reopenedMem.filter(u => u.target === null).length, 3);
  reopened.dispose();
  doc.dispose();
});

async function openWorkfile(name, text) {
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const outcome = await doc.importFile({ name, size: Buffer.byteLength(text), arrayBuffer: async () => Buffer.from(text) });
  assert.equal(outcome.status, 'imported');
  return doc;
}

// Keep the raw and LF locations explicit, independent of the migration code.
async function semanticWorkfile({ historical, live, revised = false, otherParagraph = false, report = true }) {
  const source = '甲一。\r\n\r\n甲二。';
  const target = revised ? 'first\r\n\r\nsecond' : 'One.\r\n\r\nTwo.';
  const lfSource = '甲一。\n\n甲二。';
  const lfTarget = revised ? 'first\n\nsecond' : 'One.\n\nTwo.';
  const lfSrcRev = sha256Hex(lfSource), lfTgtRev = sha256Hex(lfTarget);
  const basis = {
    review_version: 'semantic-review-v1',
    term_basis: { dictionary_revision: 'a'.repeat(64), matcher_revision: 'b'.repeat(64) },
  };
  const fingerprint = (otherParagraph || !report ? 'd' : 'c').repeat(32);
  async function occurrence(src, tgt, source_span, target_span, fp = fingerprint) {
    const source_revision = sha256Hex(src), target_revision = sha256Hex(tgt);
    const issue_id = await semanticIssueId('meaning_shift', source_revision, target_revision, source_span, target_span);
    return { issue_id, fingerprint: fp, category: 'meaning_shift', segment_index: 0,
      source_revision, target_revision, source_span, target_span };
  }
  const raw = await occurrence(source, target, { start: 7, end: 10, text: '甲二。' },
    revised ? { start: 9, end: 15, text: 'second' } : { start: 8, end: 12, text: 'Two.' });
  const lf = await occurrence(lfSource, lfTarget, { start: 5, end: 8, text: '甲二。' },
    revised ? { start: 7, end: 13, text: 'second' } : { start: 6, end: 10, text: 'Two.' });
  const decisions = [];
  function add(location, decision, applied = revised ? 'second' : 'Second.') {
    decisions.push({ ...location, decision, applied_text: decision === 'ignored' ? null : applied, basis });
  }
  if (otherParagraph) {
    add(await occurrence(lfSource, lfTarget, { start: 0, end: 3, text: '甲一。' },
      { start: 0, end: 5, text: 'first' }, 'c'.repeat(32)), 'accepted', 'first');
  }
  if (historical) add(lf, historical);
  if (live) add(raw, live);
  const v2 = JSON.stringify({
    format: WORKFILE_FORMAT_V2, source, target, direction: 'en', alignments: null, choices: [], history: [],
    semantic_decisions: decisions,
    semantic_texts: historical ? [{ revision: lfSrcRev, text: lfSource }, { revision: lfTgtRev, text: lfTarget }] : [],
    semantic_history: report ? [{
      source, target, direction: 'en',
      segments: [{
        segment_index: 0, source_start: 0, source_end: source.length, target_start: 0, target_end: target.length,
        report: {
          request_id: 'sem-v2-crlf', ...basis, source_revision: raw.source_revision, target_revision: raw.target_revision,
          status: 'complete', status_reason: null, dropped_unanchored: 0, checked: ['meaning_shift'],
          truncated: false, truncated_reason: null, omitted_issues: 0,
          issues: [{
            id: raw.issue_id, fingerprint, category: 'meaning_shift', origin: 'model', confidence: 'high',
            source_span: raw.source_span, target_span: raw.target_span,
            source_excerpt: raw.source_span.text, target_excerpt: raw.target_span.text, rationale: 'Mismatch.',
            suggestion: { target_span: raw.target_span, replacement: revised ? 'third' : 'Second.', term_effect: 'none' },
            suggestion_withheld: null, alternatives: [],
          }],
        },
      }],
    }] : [],
  });
  return { v2, fingerprint, lfSrcRev, lfTgtRev };
}

test('v2 CRLF workfile remaps semantic_history issues/suggestions/revisions and semantic_decisions so save() succeeds and ignored decisions carry', async () => {
  const { v2 } = await semanticWorkfile({ live: 'ignored' });
  const doc = await openWorkfile('v2-crlf.json', v2);
  const snap = doc.getSnapshot();
  assert.equal(snap.draft.source, '甲一。\n\n甲二。');
  assert.equal(snap.draft.target, 'One.\n\nTwo.');
  assert.equal(snap.semantic.placed.length, 1);
  assert.deepEqual(snap.semantic.placed[0].live.source_span, { start: 5, end: 8, text: '甲二。' });
  assert.deepEqual(snap.semantic.placed[0].live.target_span, { start: 6, end: 10, text: 'Two.' });

  // save() must succeed (non-null) and produce a valid v8 workfile.
  const saved = doc.save();
  assert.notEqual(saved, null);
  assert.equal(doc.getSnapshot().error, null);

  // Ignored decision must carry cleanly (never degraded to old_text_unavailable).
  const reconciled = await reconcileSemanticDecisions({
    decisions: snap.semantic.decisions,
    texts: snap.semantic.texts,
    source: snap.draft.source,
    target: snap.draft.target,
    issues: snap.semantic.placed.map(p => ({ ...p.issue, source_span: p.live.source_span, target_span: p.live.target_span })),
  });
  assert.equal(reconciled.results[0].status, 'carried');
  assert.notEqual(reconciled.results[0].code, 'old_text_unavailable');
  doc.dispose();
});

test('v8 CRLF workfiles with legacy v1 and v2 translation_state preserve confirmed paragraph protection', async () => {
  const rawSource = '甲一。\r\n甲二。';
  const rawTarget = 'One.\r\nTwo.';
  const protection = [{
    target_index: 0,
    target_hash: sha256Hex(rawTarget),
    origin: 'confirmed',
    source_hash: sha256Hex(rawSource),
    direction: 'zh-en',
  }];
  const baseV8 = JSON.parse(serializeWorkfile({
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    paragraph_protection: protection,
  }));
  for (const stateVersion of [1, 2]) {
    const legacyState = {
      version: stateVersion,
      flags: 0,
      source: [rawSource.length, 1],
      target: [rawTarget.length, 1],
      attrs: [[0], [1, 0]],
      owners: [0],
      units: [[[0, rawSource.length], [0, rawTarget.length], [0, rawTarget.length], 0, 1, 1, []]],
      removed_source: [],
      removed_target: [],
    };
    const payload = JSON.stringify({ ...baseV8, paragraph_protection: protection, translation_state: legacyState });
    const doc = await openWorkfile(`v8-state-v${stateVersion}-crlf.json`, payload);
    const snap = doc.getSnapshot();
    assert.equal(snap.notice, 'imported', `state v${stateVersion} must not report unreadable`);
    assert.equal(snap.draft.source, '甲一。\n甲二。');
    assert.equal(snap.draft.target, 'One.\nTwo.');
    assert.equal(protectedParagraphs(snap.draft), 1, `state v${stateVersion} must preserve protected count`);
    const saved = JSON.parse(doc.save().content);
    assert.equal(saved.translation_state.units[0].record.confirmed, 'zh-en', `state v${stateVersion} must preserve confirmed direction`);
    doc.dispose();
  }
});

test('v3 long CRLF/CR segments rehash only verified raw segments so valid done records and confirmed choices survive while bad-hash records stay untrusted', async () => {
  const seg0Src = `${'甲'.repeat(1300)}\r\n今汐。`;
  const seg0Tgt = `${'a'.repeat(1300)}\r\nJinhsi.`;
  const seg1Src = `${'乙'.repeat(1300)}\r声骸。`;
  const seg1Tgt = `${'b'.repeat(1300)}\rEcho.`;
  const rawSource = `${seg0Src}\r\n\r\n${seg1Src}`;
  const rawTarget = `${seg0Tgt}\r\n\r\n${seg1Tgt}`;
  const basis = JSON.parse(readFileSync(new URL('../contracts/manuscript-v3/valid-v3-all-parts.json', import.meta.url), 'utf8')).segments[1].basis;
  const cand = { candidate_id: '1'.repeat(64), zh: '今汐', en: 'Jinhsi', category: 'character' };
  const s0Start = 0, s0End = seg0Src.length;
  const t0Start = 0, t0End = seg0Tgt.length;
  const s1Start = seg0Src.length + 4, s1End = rawSource.length;
  const t1Start = seg0Tgt.length + 4, t1End = rawTarget.length;
  const termStart = 1302, termEnd = 1304; // '今汐' after 1300 '甲' + '\r\n'
  const v3 = JSON.stringify({
    format: WORKFILE_FORMAT_V3,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [],
    semantic_texts: [],
    semantic_history: [],
    segments: [
      {
        index: 0,
        segmentation_version: 'segmentation-v1',
        source_start: s0Start,
        source_end: s0End,
        target_start: t0Start,
        target_end: t0End,
        source_hash: sha256Hex(seg0Src),
        target_hash: sha256Hex(seg0Tgt),
        status: 'done',
        direction: 'en',
        alignment_input: 'automatic',
        basis,
        result: {
          truncated: false,
          evaluated: 1,
          not_evaluated: 0,
          findings: [{ verdict: 'verified_constraint', source: [termStart, termEnd], target: [1302, 1308], candidates: [cand], candidates_truncated: false }],
        },
        choices: [{ source_span: { start: termStart, end: termEnd, text: '今汐' }, choice: 'official_pair', candidate: cand, offered: [], confirmed: true }],
      },
      {
        index: 1,
        segmentation_version: 'segmentation-v1',
        source_start: s1Start,
        source_end: s1End,
        target_start: t1Start,
        target_end: t1End,
        // Intentionally set to the post-LF hash (invalid for raw `\r` text!): must NEVER be falsely promoted to done!
        source_hash: sha256Hex(seg1Src.replace(/\r/g, '\n')),
        target_hash: sha256Hex(seg1Tgt.replace(/\r/g, '\n')),
        status: 'done',
        direction: 'en',
        alignment_input: 'automatic',
        basis,
        result: { truncated: false, evaluated: 1, not_evaluated: 0, findings: [] },
        choices: [],
      },
    ],
    segment_choice_history: [],
    progress: { current: 0, completed: [0, 1] },
  });

  const doc = await openWorkfile('long-v3-crlf.json', v3);
  const { long } = doc.getSnapshot().semantic;
  assert.equal(long.records[0].status, 'done');
  assert.equal(long.records[0].choices[0].confirmed, true);
  assert.deepEqual(long.records[0].choices[0].source_span, { start: 1301, end: 1303, text: '今汐' });
  assert.deepEqual(long.progress.completed, [0]);
  // Segment 1's raw hash was invalid (coincidentally matching LF hash): must stay pending and save cleanly.
  assert.equal(long.records[1].status, 'pending');
  assert.notEqual(doc.save(), null);
  doc.dispose();
});

test('corrupted v8 CRLF translation_state failing original decode is discarded instead of re-decoded on LF text', async () => {
  const rawSource = '甲一。\r\n甲二。';
  const rawTarget = 'One.\r\nTwo.';
  const lfSource = '甲一。\n甲二。';
  const lfTarget = 'One.\nTwo.';
  // Build a v3 translation_state valid ONLY for the LF texts (with confirmed: 'zh-en'), then plant it in a CRLF v8 file.
  const lfFile = JSON.parse(serializeWorkfile({
    source: lfSource,
    target: lfTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
  }));
  lfFile.translation_state.units[0].record.confirmed = 'zh-en';
  const craftedCrlfV8 = JSON.stringify({
    ...lfFile,
    source: rawSource,
    target: rawTarget,
    paragraph_protection: [],
  });

  const doc = await openWorkfile('corrupted-v8-crlf.json', craftedCrlfV8);
  const snap = doc.getSnapshot();
  assert.equal(snap.notice, 'manuscriptStateUnreadable');
  // Unreadable v8 state discards pairings/confirmations; baseline protection still guards unpaired target prose as manual (never confirmed).
  assert.equal(protectedParagraphs(snap.draft), 1);
  assert.deepEqual(paragraphProtectionOf(snap.draft).map(e => ({ origin: e.origin, direction: e.direction })), [
    { origin: 'manual', direction: null },
  ]);
  const saved = JSON.parse(doc.save().content);
  assert.notEqual(saved.translation_state.document, lfFile.translation_state.document);
  assert.equal(saved.translation_state.flags, 4);
  assert.ok(saved.translation_state.units.every(u => u.t === null && u.record.confirmed === undefined));
  doc.dispose();
});

test('v7 mixed CRLF+LF workfile preserves confirmed paragraph protection on an LF paragraph sharing normalized text with an earlier CRLF paragraph', async () => {
  const s1 = '甲一。\r\n甲二。', s2 = '乙一。\n乙二。';
  const t1 = 'A\r\nB', t2 = 'A\nB';
  const rawSource = `${s1}\n\n${s2}`;
  const rawTarget = `${t1}\n\n${t2}`;
  const v7 = JSON.stringify({
    format: WORKFILE_FORMAT_V7,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: [
      { source: { start: 0, end: s1.length, text: s1 }, target: { start: 0, end: t1.length, text: t1 } },
      { source: { start: s1.length + 2, end: rawSource.length, text: s2 }, target: { start: t1.length + 2, end: rawTarget.length, text: t2 } },
    ],
    choices: [],
    history: [],
    semantic_decisions: [],
    semantic_texts: [],
    semantic_history: [],
    segments: [],
    segment_choice_history: [],
    progress: { current: null, completed: [] },
    review_features: [],
    format_envelope: null,
    paragraph_protection: [{
      target_index: 1,
      target_hash: sha256Hex(t2),
      origin: 'confirmed',
      source_hash: sha256Hex(s2),
      direction: 'zh-en',
    }],
    entity_profiles: [],
  });

  const doc = await openWorkfile('v7-mixed-eol-protection.json', v7);
  const saved = JSON.parse(doc.save().content);
  assert.equal(saved.translation_state.units.length, 2);
  assert.equal(saved.translation_state.units[0].record.confirmed, undefined);
  assert.equal(saved.translation_state.units[1].record.confirmed, 'zh-en');
  doc.dispose();
});

test('v7 mixed CRLF+LF unique paragraph_protection relocation updates target_index and confirms paragraph 1 across save and reopen', async () => {
  const s = '甲一。';
  const t1 = 'A\r\nB', t2 = 'A\nB';
  const rawSource = `${s}\n\n${s}`;
  const rawTarget = `${t1}\n\n${t2}`;
  const v7 = JSON.stringify({
    format: WORKFILE_FORMAT_V7,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: [
      { source: { start: 0, end: s.length, text: s }, target: { start: 0, end: t1.length, text: t1 } },
      { source: { start: s.length + 2, end: rawSource.length, text: s }, target: { start: t1.length + 2, end: rawTarget.length, text: t2 } },
    ],
    choices: [],
    history: [],
    semantic_decisions: [],
    semantic_texts: [],
    semantic_history: [],
    segments: [],
    segment_choice_history: [],
    progress: { current: null, completed: [] },
    review_features: [],
    format_envelope: null,
    paragraph_protection: [{
      target_index: 0,
      target_hash: sha256Hex(t2),
      origin: 'confirmed',
      source_hash: sha256Hex(s),
      direction: 'zh-en',
    }],
    entity_profiles: [],
  });

  const doc = await openWorkfile('v7-relocate-mixed-eol.json', v7);
  const savedArtifact = doc.save();
  assert.notEqual(savedArtifact, null);
  const saved = JSON.parse(savedArtifact.content);
  assert.equal(saved.translation_state.units.length, 2);
  assert.equal(saved.translation_state.units[0].record.confirmed, undefined);
  assert.equal(saved.translation_state.units[1].record.confirmed, 'zh-en');

  const reopened = await openWorkfile('v7-relocate-reopened.json', savedArtifact.content);
  const resaved = JSON.parse(reopened.save().content);
  assert.equal(resaved.translation_state.units[0].record.confirmed, undefined);
  assert.equal(resaved.translation_state.units[1].record.confirmed, 'zh-en');
  reopened.dispose();
  doc.dispose();
});

test('v2 CRLF+LF dual semantic_decisions preserve live status in both directions with real revisions and zero fake-hash zombies', async () => {
  for (const { histDecision, liveDecision } of [
    { histDecision: 'accepted', liveDecision: 'ignored' },
    { histDecision: 'ignored', liveDecision: 'accepted' },
  ]) {
    const { v2, lfSrcRev, lfTgtRev } = await semanticWorkfile({ historical: histDecision, live: liveDecision });
    const doc = await openWorkfile(`v2-dual-eol-${histDecision}-${liveDecision}.json`, v2);
    const snap = doc.getSnapshot();
    assert.equal(snap.semantic.placed.length, 1);
    assert.equal(issueStatus(snap.semantic, snap.semantic.placed[0]).status, liveDecision);
    assert.equal(snap.semantic.outcomes.some(o => o.code === 'old_text_unavailable'), false);

    const savedArtifact = doc.save();
    assert.notEqual(savedArtifact, null, 'save() must not fail with workfile_duplicate_choices');
    assert.equal(doc.getSnapshot().error, null);
    const saved = JSON.parse(savedArtifact.content);
    assert.equal(saved.semantic_decisions.length, 1);
    assert.equal(saved.semantic_decisions[0].decision, liveDecision);
    assert.equal(saved.semantic_decisions[0].source_revision, lfSrcRev);
    assert.equal(saved.semantic_decisions[0].target_revision, lfTgtRev);

    const reopened = await openWorkfile(`reopened-dual-eol-${histDecision}-${liveDecision}.json`, savedArtifact.content);
    const reopenedSnap = reopened.getSnapshot();
    assert.equal(reopenedSnap.semantic.placed.length, 1);
    assert.equal(issueStatus(reopenedSnap.semantic, reopenedSnap.semantic.placed[0]).status, liveDecision);
    assert.equal(reopenedSnap.semantic.decisions.length, 1);
    assert.equal(reopenedSnap.semantic.outcomes.some(o => o.code === 'old_text_unavailable'), false);
    reopened.dispose();
    doc.dispose();
  }
});

test('v2 CRLF report without live decision retains historical LF ignored decision as carried across migration, save, and reopen', async () => {
  const { v2, fingerprint } = await semanticWorkfile({ historical: 'ignored' });
  const doc = await openWorkfile('v2-hist-ignored-only.json', v2);
  const snap = doc.getSnapshot();
  assert.equal(snap.semantic.decisions.length, 1);
  assert.equal(snap.semantic.placed.length, 1);
  assert.equal(issueStatus(snap.semantic, snap.semantic.placed[0]).status, 'ignored');
  const migratedReconcile = await reconcileSemanticDecisions({
    decisions: snap.semantic.decisions,
    texts: snap.semantic.texts,
    source: snap.draft.source,
    target: snap.draft.target,
    issues: [{
      id: snap.semantic.placed[0].id,
      fingerprint,
      category: 'meaning_shift',
      source_span: snap.semantic.placed[0].live.source_span,
      target_span: snap.semantic.placed[0].live.target_span,
    }],
  });
  assert.equal(migratedReconcile.results[0].status, 'carried');

  const savedArtifact = doc.save();
  assert.notEqual(savedArtifact, null);
  const saved = JSON.parse(savedArtifact.content);
  assert.equal(saved.semantic_decisions.length, 1);
  assert.equal(saved.semantic_decisions[0].decision, 'ignored');

  const reopened = await openWorkfile('reopened-hist-ignored-only.json', savedArtifact.content);
  const reopenedSnap = reopened.getSnapshot();
  assert.equal(reopenedSnap.semantic.decisions.length, 1);
  assert.equal(reopenedSnap.semantic.placed.length, 1);
  assert.equal(issueStatus(reopenedSnap.semantic, reopenedSnap.semantic.placed[0]).status, 'ignored');
  const reopenedReconcile = await reconcileSemanticDecisions({
    decisions: reopenedSnap.semantic.decisions,
    texts: reopenedSnap.semantic.texts,
    source: reopenedSnap.draft.source,
    target: reopenedSnap.draft.target,
    issues: [{
      id: reopenedSnap.semantic.placed[0].id,
      fingerprint,
      category: 'meaning_shift',
      source_span: reopenedSnap.semantic.placed[0].live.source_span,
      target_span: reopenedSnap.semantic.placed[0].live.target_span,
    }],
  });
  assert.equal(reopenedReconcile.results[0].status, 'carried');
  reopened.dispose();
  doc.dispose();
});

test('v2 CRLF report without live decision does not let historical LF accepted decision block applySemanticDecision across migration, save, and reopen', async () => {
  const { v2 } = await semanticWorkfile({ historical: 'accepted', revised: true });
  const doc = await openWorkfile('v2-hist-accepted-only.json', v2);
  const snap = doc.getSnapshot();
  assert.equal(snap.semantic.placed.length, 1);
  assert.notEqual(issueStatus(snap.semantic, snap.semantic.placed[0]).status, 'accepted');

  // Save before applying so we can verify both the migrated session and the reopened saved file.
  const savedArtifact = doc.save();
  assert.notEqual(savedArtifact, null);

  const directApply = await doc.applySemanticDecision({ placedId: snap.semantic.placed[0].id, kind: 'accepted' });
  assert.equal(directApply.applied, true);
  assert.equal(doc.getSnapshot().draft.target, 'first\n\nthird');

  const reopened = await openWorkfile('reopened-hist-accepted-only.json', savedArtifact.content);
  const reopenedSnap = reopened.getSnapshot();
  assert.equal(reopenedSnap.semantic.placed.length, 1);
  assert.notEqual(issueStatus(reopenedSnap.semantic, reopenedSnap.semantic.placed[0]).status, 'accepted');
  const reopenedApply = await reopened.applySemanticDecision({ placedId: reopenedSnap.semantic.placed[0].id, kind: 'accepted' });
  assert.equal(reopenedApply.applied, true);
  assert.equal(reopened.getSnapshot().draft.target, 'first\n\nthird');
  reopened.dispose();
  doc.dispose();
});

test('v2 CRLF migration retains historical LF accepted decisions when no live report collides (no history or different paragraph)', async () => {
  const lfP1T = { start: 0, end: 5, text: 'first' };
  const accepted = { historical: 'accepted', revised: true };
  const { v2: noHistoryV2 } = await semanticWorkfile({ ...accepted, report: false });
  const doc1 = await openWorkfile('v2-no-history-accepted.json', noHistoryV2);
  const saved1 = doc1.save();
  assert.notEqual(saved1, null);
  assert.equal(JSON.parse(saved1.content).semantic_decisions.length, 1);
  const reopened1 = await openWorkfile('reopened-no-history-accepted.json', saved1.content);
  assert.equal(reopened1.getSnapshot().semantic.decisions.length, 1);
  reopened1.dispose();
  doc1.dispose();

  // Case 2: Live report on paragraph 2; paragraph 1 historical LF accepted decision must be retained while
  // colliding paragraph 2 historical LF accepted decision does not block applying `second -> third`.
  const { v2: otherParaV2 } = await semanticWorkfile({ ...accepted, otherParagraph: true });
  const doc2 = await openWorkfile('v2-other-para-accepted.json', otherParaV2);
  const saved2 = doc2.save();
  assert.notEqual(saved2, null);
  const saved2Json = JSON.parse(saved2.content);
  assert.equal(saved2Json.semantic_decisions.length, 1);
  assert.deepEqual(saved2Json.semantic_decisions[0].target_span, lfP1T);
  const reopened2 = await openWorkfile('reopened-other-para-accepted.json', saved2.content);
  const reopened2Snap = reopened2.getSnapshot();
  assert.equal(reopened2Snap.semantic.decisions.length, 1);
  assert.deepEqual(reopened2Snap.semantic.decisions[0].target_span, lfP1T);
  assert.equal((await reopened2.applySemanticDecision({ placedId: reopened2Snap.semantic.placed[0].id, kind: 'accepted' })).applied, true);
  assert.equal(reopened2.getSnapshot().draft.target, 'first\n\nthird');
  reopened2.dispose();
  doc2.dispose();
});

test('source and target revisions move exactly with their own text through edit, no-op, undo and redo', () => {
  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  doc.editText('source', '甲一。\n\n甲二。');
  doc.editText('target', 'One.\n\nTwo.');
  const revisions = () => { const snap = doc.getSnapshot(); return [snap.sourceRevision, snap.targetRevision]; };
  const { source: s0, target: t0 } = doc.getSnapshot().draft;
  const seen = { source: s0, target: t0 };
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

test('a coalesced edit cannot reuse a saved step and equal-length, IME, and undo/redo dirty checks never request stateDigest', () => {
  const doc = createWorkbenchController();
  doc.editText('source', { ranges: [{ from: 0, to: 0, insert: '今' }] });
  const saved = doc.getSnapshot();
  rememberSave(saved, 'local', 'saved');
  const { session } = projection(saved.draft);
  const digest = session.stateDigest.bind(session);
  let calls = 0;
  session.stateDigest = () => { calls++; return digest(); };
  assert.equal(session.isDirty(), false);
  assert.equal(matchingSave(saved, null, null, 'saved'), 'saved');

  // Typing immediately after save breaks coalescing so Undo returns cleanly to the save point.
  doc.editText('source', { ranges: [{ from: 1, to: 1, insert: '汐' }] });
  assert.equal(session.isDirty(), true);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), null);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '今');
  assert.equal(session.isDirty(), false);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), 'saved');

  // Equal-length replacement marks dirty in O(1) and restores clean on undo / dirty on redo.
  doc.editText('source', { ranges: [{ from: 0, to: 1, insert: '甲' }] });
  assert.equal(session.isDirty(), true);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), null);
  doc.undo();
  assert.equal(session.isDirty(), false);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), 'saved');
  doc.redo();
  assert.equal(session.isDirty(), true);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), null);
  doc.undo();
  assert.equal(session.isDirty(), false);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), 'saved');

  // Chinese IME composition cancel and commit track dirty state and undo back to the save point cleanly.
  doc.editText('source', '今n', { composing: true });
  assert.equal(session.isDirty(), true);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), null);
  doc.editText('source', '今', { composing: false });
  assert.equal(session.isDirty(), false);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), 'saved');
  doc.editText('source', '今ni', { composing: true });
  doc.editText('source', '今你', { composing: false });
  assert.equal(session.isDirty(), true);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), null);
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '今');
  assert.equal(session.isDirty(), false);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), 'saved');

  // Clearing the saved marker clears Rust saved state.
  rememberSave(doc.getSnapshot(), 'local', null);
  assert.equal(session.isDirty(), true);
  assert.equal(matchingSave(doc.getSnapshot(), null, null, 'saved'), null);
  assert.equal(calls, 0);
  doc.dispose();
});

test('multi-slot save markers keep Rust saved_state_rev accurate when clearing or undoing across slots', () => {
  // 1. local@rev1 + download@rev2 (live): clearing local must not clear download's live saved mark.
  const doc1 = createWorkbenchController();
  doc1.editText('source', { ranges: [{ from: 0, to: 0, insert: '甲' }] });
  const { session: s1 } = projection(doc1.getSnapshot().draft);
  rememberSave(doc1.getSnapshot(), 'local', 'local-1');
  assert.equal(s1.isDirty(), false);
  doc1.editText('source', { ranges: [{ from: 1, to: 1, insert: '乙' }] });
  rememberSave(doc1.getSnapshot(), 'download', 'dl-2');
  assert.equal(s1.isDirty(), false);
  rememberSave(doc1.getSnapshot(), 'local', null);
  assert.equal(s1.isDirty(), false);
  assert.equal(matchingSave(doc1.getSnapshot(), null, 'dl-2', 'local-1'), 'dl-2');
  doc1.dispose();

  // 2. import@rev0 + local@rev1: undoing back to rev0 and clearing local must re-anchor saved_state_rev to rev0.
  const doc2 = createWorkbenchController();
  const { session: s2 } = projection(doc2.getSnapshot().draft);
  rememberSave(doc2.getSnapshot(), 'import', 'imp-0');
  assert.equal(s2.isDirty(), false);
  doc2.editText('source', { ranges: [{ from: 0, to: 0, insert: '今' }] });
  rememberSave(doc2.getSnapshot(), 'local', 'local-1');
  assert.equal(s2.isDirty(), false);
  doc2.undo();
  assert.equal(matchingSave(doc2.getSnapshot(), 'imp-0', null, 'local-1'), 'imp-0');
  rememberSave(doc2.getSnapshot(), 'local', null);
  assert.equal(s2.isDirty(), false);
  assert.equal(matchingSave(doc2.getSnapshot(), 'imp-0', null, 'local-1'), 'imp-0');
  doc2.dispose();

  // 3. download@rev1 + local@rev2 -> edit to rev3 -> clear download -> undo to rev2 must stay clean.
  const doc3 = createWorkbenchController();
  doc3.editText('source', { ranges: [{ from: 0, to: 0, insert: '一' }] });
  const { session: s3 } = projection(doc3.getSnapshot().draft);
  rememberSave(doc3.getSnapshot(), 'download', 'dl-1');
  doc3.editText('source', { ranges: [{ from: 1, to: 1, insert: '二' }] });
  rememberSave(doc3.getSnapshot(), 'local', 'local-2');
  doc3.editText('source', { ranges: [{ from: 2, to: 2, insert: '三' }] });
  assert.equal(s3.isDirty(), true);
  rememberSave(doc3.getSnapshot(), 'download', null);
  assert.equal(s3.isDirty(), true);
  doc3.undo();
  assert.equal(s3.isDirty(), false);
  assert.equal(matchingSave(doc3.getSnapshot(), null, 'dl-1', 'local-2'), 'local-2');

  // 4. Overwriting the sole holder of markedRev with a non-live marker clears Rust saved_state_rev.
  const staleMarker = saveMarker(doc3.getSnapshot());
  doc3.editText('source', { ranges: [{ from: 2, to: 2, insert: '四' }] });
  rememberSave(doc3.getSnapshot(), 'local', 'local-3');
  assert.equal(s3.isDirty(), false);
  doc3.editText('source', { ranges: [{ from: 3, to: 3, insert: '五' }] });
  rememberSave(doc3.getSnapshot(), 'local', 'local-stale', staleMarker);
  doc3.undo();
  assert.equal(s3.isDirty(), true);
  doc3.dispose();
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
    '../lib/text-offsets.js',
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

test('scalar/UTF-16 helpers round-trip astral emoji, lone surrogates, and >256-scalar LF blocks accurately', () => {
  const samples = [
    '',
    'A\nB\n\nC\nD',
    '😀今汐\n\uD800x\uDC00\n声骸😁',
    `${'今汐😀\n'.repeat(120)}尾段\n声骸\n`,
  ];
  for (const text of samples) {
    const scalars = Array.from(text);
    assert.equal(scalarLength(text), scalars.length);
    for (let s = 0; s <= scalars.length; s += 1) {
      const refUtf16 = scalars.slice(0, s).join('').length;
      assert.equal(scalarToUtf16(text, s), refUtf16);
      assert.equal(utf16ToScalar(text, refUtf16), s);
    }
    assert.equal(scalarToUtf16(text, -1), null);
    assert.equal(scalarToUtf16(text, scalars.length + 1), null);
    assert.equal(utf16ToScalar(text, -1), null);
    assert.equal(utf16ToScalar(text, text.length + 1), null);
    assert.equal(utf16Span(text, 0, 0), null);
    if (text.length > 0) {
      assert.deepEqual(utf16Span(text, 0, text.length), { start: 0, end: scalars.length, text });
    }
  }
});

test('native undo and redo replay the typed occurrence and grouped scalar ranges in CodeMirror', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript' });
  const base = '🌙aaaa🌙b';
  doc.editText('source', base);
  const replay = (expected, ranges) => {
    const { editorSplices: { base, edits }, draft } = doc.getSnapshot();
    assert.ok(edits.every(e => e.side === 'source'));
    const state = EditorState.create({ doc: base.source });
    let changes = ChangeSet.empty(state.doc.length);
    for (const { from_u16: from, to_u16: to, text: insert } of projection(draft).utf16) {
      changes = changes.compose(ChangeSet.of({ from, to, insert }, changes.newLength));
    }
    const actual = [];
    changes.iterChanges((from, to, _a, _b, text) => actual.push([from, to, text.toString()]));
    assert.deepEqual(actual, ranges);
    assert.equal(changes.apply(state.doc).toString(), expected);
    assert.equal(draft.source, expected);
  };
  doc.editText('source', '🌙aaaaa🌙b', { typed: { base, ranges: [{ from: 2, to: 2, insert: 'a' }] } });
  doc.undo();
  replay(base, [[2, 3, '']]);
  doc.redo();
  replay('🌙aaaaa🌙b', [[2, 2, 'a']]);
  doc.undo();
  const candidate = '🌙xaaaa🌙b';
  doc.editText('source', candidate, { composing: true, typed: { base, ranges: [{ from: 2, to: 2, insert: 'x' }] } });
  doc.editText('source', '🌙aaaaa🌙b', { typed: { base: candidate, ranges: [{ from: 2, to: 3, insert: 'a' }] } });
  doc.undo();
  replay(base, [[2, 3, '']]);
  doc.editText('source', '🌙🌙aa🌙!', { typed: { base, ranges: [
    { from: 2, to: 4, insert: '🌙' }, { from: 8, to: 9, insert: '!' },
  ] } });
  doc.undo();
  replay(base, [[2, 4, 'aa'], [8, 9, 'b']]);
  doc.redo();
  replay('🌙🌙aa🌙!', [[2, 4, '🌙'], [8, 9, '!']]);
  doc.dispose();
});

test('one CM6 keystroke skips full diff scan, while an article still goes to the start', () => {
  const base = '甲\n乙\n'.repeat(100_000);
  const next = base + '字';
  const typed = { base, ranges: [{ from: base.length, to: base.length, insert: '字' }] };
  assert.equal(pastedArticle(base, next, typed), false);
  const article = '一段文字。\n'.repeat(500);
  assert.equal(pastedArticle(base, article, { base, ranges: [{ from: 0, to: base.length, insert: article }] }), true);
  assert.equal(pastedArticle('', article, typed), true);
  assert.equal(pastedArticle('', article), true);
});

test('CM6 setComposition pauses translation delivery without triggering textarea IME undo rollback on same-side edits', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  doc.editText('source', '第一句。');
  doc.editText('source', '第一句。第二句。', { coalesce: false });
  assert.equal(doc.getSnapshot().draft.source, '第一句。第二句。');

  // CM6 opens local composition without pushing an intermediate edit.
  doc.setComposition('source', true);
  // A same-side programmatic edit while CM6 composition is open must NOT call session.undo() and wipe '第二句。'.
  doc.editText('source', { ranges: [{ from: 8, to: 8, insert: '第三句。' }] });
  assert.equal(doc.getSnapshot().draft.source, '第一句。第二句。第三句。');
  doc.setComposition('source', false);

  // Textarea intermediate composition still rolls back its intermediate candidate step cleanly.
  doc.editText('source', '第一句。第二句。第三句。ni', { composing: true });
  doc.editText('source', '第一句。第二句。第三句。你', { composing: false });
  assert.equal(doc.getSnapshot().draft.source, '第一句。第二句。第三句。你');
  doc.undo();
  assert.equal(doc.getSnapshot().draft.source, '第一句。第二句。第三句。');
  doc.dispose();
});

test('CM6 setComposition pauses async translation run landing until composition finishes', async () => {
  let released = false;
  const doc = createWorkbenchController({
    initialMode: 'manuscript',
    onPoolRefresh: () => {},
    fetchCapabilities: async () => ['document-translation-v1'],
    streamPost: async () => {
      const chunks = [
        `event: start\ndata: ${JSON.stringify({ request_id: 'r1', direction: 'en', units: 1, remaining: 1 })}\n\n`,
        `event: segment\ndata: ${JSON.stringify({ start: 0, end: 3, core_start: 0, core_end: 3, text: 'Jinhsi.', kind: 'llm', dictionary_miss: false })}\n\n`,
        `event: complete\ndata: ${JSON.stringify({ done: true })}\n\n`,
      ];
      return new Response(new ReadableStream({
        start(controller) {
          for (const chunk of chunks) controller.enqueue(new TextEncoder().encode(chunk));
          controller.close();
        },
      }), { status: 200, headers: { 'content-type': 'text/event-stream' } });
    },
  });
  doc.editText('source', '今汐。');
  doc.setComposition('target', true);
  void doc.startTranslateRun();
  await new Promise(resolve => setTimeout(resolve, 60));
  assert.equal(doc.getSnapshot().draft.target, '', 'translation must wait while CM6 local composition is active');
  doc.setComposition('target', false);
  for (let i = 0; i < 30; i += 1) {
    if (doc.getSnapshot().run.phase === 'done') { released = true; break; }
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  assert.equal(released, true);
  assert.equal(doc.getSnapshot().draft.target, 'Jinhsi.');
  doc.dispose();
});

test('attachLeaveGuardListeners ignores modifier/middle/prevented clicks and removes its capture listener on cleanup', () => {
  const clickListeners = [];
  const winListeners = [];
  const fakeDoc = {
    addEventListener(type, fn, capture) { clickListeners.push({ type, fn, capture }); },
    removeEventListener(type, fn, capture) {
      const idx = clickListeners.findIndex(item => item.type === type && item.fn === fn && item.capture === capture);
      if (idx >= 0) clickListeners.splice(idx, 1);
    },
  };
  const fakeWin = {
    addEventListener(type, fn) { winListeners.push({ type, fn }); },
    removeEventListener(type, fn) {
      const idx = winListeners.findIndex(item => item.type === type && item.fn === fn);
      if (idx >= 0) winListeners.splice(idx, 1);
    },
  };
  const blocked = [];
  const cleanup = attachLeaveGuardListeners({
    doc: fakeDoc,
    win: fakeWin,
    baseHref: () => 'https://wuwaterm.test/',
    shouldGuard: () => true,
    isBypassed: () => false,
    onBlock: url => blocked.push(url),
    onPageShow: () => {},
  });
  assert.equal(clickListeners.length, 1);
  assert.equal(clickListeners[0].capture, true);

  const makeAnchor = (href, resolvedHref = href === null ? '' : `https://wuwaterm.test${href}`) => ({
    href: resolvedHref,
    target: '',
    hasAttribute: () => false,
    getAttribute: name => (name === 'href' ? href : null),
  });
  const dispatchClick = (overrides = {}, anchor = makeAnchor('/privacy')) => {
    let prevented = false;
    let stopped = false;
    const event = {
      defaultPrevented: false,
      button: 0,
      metaKey: false,
      ctrlKey: false,
      shiftKey: false,
      altKey: false,
      target: { closest: selector => (selector === 'a' ? anchor : null) },
      preventDefault() { prevented = true; },
      stopPropagation() { stopped = true; },
      ...overrides,
    };
    for (const { fn } of [...clickListeners]) fn(event);
    return { prevented, stopped };
  };

  // Anchors without an href attribute and in-page hash links must neither throw nor be intercepted.
  for (const anchor of [
    makeAnchor(null, ''),
    makeAnchor('#sec', 'https://wuwaterm.test/#sec'),
    makeAnchor('#sec', 'https://wuwaterm.test/other#sec'),
  ]) {
    const res = dispatchClick({}, anchor);
    assert.equal(res.prevented, false);
    assert.equal(res.stopped, false);
  }
  assert.deepEqual(blocked, []);

  // Ctrl+Click, Cmd+Click, Shift+Click, Alt+Click, middle-click, and already prevented clicks must not be intercepted.
  for (const mod of [
    { ctrlKey: true },
    { metaKey: true },
    { shiftKey: true },
    { altKey: true },
    { button: 1 },
    { defaultPrevented: true },
  ]) {
    const res = dispatchClick(mod);
    assert.equal(res.prevented, false);
    assert.equal(res.stopped, false);
  }
  assert.deepEqual(blocked, []);

  // Plain left-click IS intercepted and records the target URL.
  const plain = dispatchClick({});
  assert.equal(plain.prevented, true);
  assert.equal(plain.stopped, true);
  assert.deepEqual(blocked, ['https://wuwaterm.test/privacy']);

  // Cleanup must unregister the capture=true listener so clicks after unmount are never intercepted.
  cleanup();
  assert.equal(clickListeners.length, 0);
  assert.equal(winListeners.length, 0);
  const afterCleanup = dispatchClick({});
  assert.equal(afterCleanup.prevented, false);
  assert.equal(blocked.length, 1);
});

test('CM6 highlight, reveal, caret and linked-scroll helpers use native session coordinates with zero draft materialization or offsets() scans', async () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  doc.editText('source', '😀今汐\n\n🌙声骸');
  doc.editText('target', '😀Jinhsi\n\n🌙Echo');
  assert.equal(doc.confirmOrder(doc.getSnapshot().draft), true);

  // Direct CM6 edit keeps draft as a lightweight session-backed LiveDraft with own enumerable getter.
  doc.editText('source', { ranges: [{ from: 0, to: 0, insert: '✨' }] });
  const snap = doc.getSnapshot();
  const { session, info } = projection(snap.draft);
  assert.equal(info.linked, true);
  assert.equal(typeof Object.getOwnPropertyDescriptor(snap.draft, 'source')?.get, 'function');
  assert.equal(Object.getOwnPropertyDescriptor(snap.draft, 'source')?.enumerable, true);

  let readTextCalls = 0;
  let mapCoordsCalls = 0;
  const origReadText = session.readText.bind(session);
  const origMapCoords = session.mapCoords.bind(session);
  session.readText = side => { readTextCalls += 1; return origReadText(side); };
  session.mapCoords = (side, dir, coords) => { mapCoordsCalls += 1; return origMapCoords(side, dir, coords); };

  const cmDoc = EditorState.create({ doc: '✨😀今汐\n\n🌙声骸' }).doc;
  // Scalars: 0:'✨'(u16 0..1), 1:'😀'(u16 1..3), 2:'今'(u16 3..4), 3:'汐'(u16 4..5), 4:'\n', 5:'\n', 6:'🌙'(u16 7..9), 7:'声'(u16 9..10), 8:'骸'(u16 10..11)
  const resolved = resolveCm6Highlights(cmDoc, session, 'source', [
    { start: 2, end: 4, kind: 'term-verified', expectedText: '今汐' },
    { start: 7, end: 9, kind: 'term-conflict', expectedText: '声骸' },
    { start: 7, end: 9, kind: 'structure', expectedText: 'MISMATCH' },
    { start: 1.5, end: 3, kind: 'structure' },
    { start: Number.NaN, end: 3, kind: 'structure' },
    { start: -1, end: 2, kind: 'structure' },
    { start: 0, end: 99, kind: 'structure' },
  ]);
  assert.deepEqual(resolved.map(r => [r.index, r.from, r.to]), [
    [0, 3, 5],
    [1, 9, 11],
  ]);
  assert.equal(mapCoordsCalls, 1, 'non-BMP highlights must convert in one batch session.mapCoords call');
  assert.equal(readTextCalls, 0);

  assert.deepEqual(resolveCm6Span(cmDoc, session, 'source', { start: 7, end: 9, text: '声骸' }), [9, 11]);
  assert.equal(resolveCm6Span(cmDoc, session, 'source', { start: 7, end: 9, text: 'wrong' }), null);
  // Zero-length cursor spans (used by segment jump) are valid at start, after surrogate pairs, and at end.
  assert.deepEqual(resolveCm6Span(cmDoc, session, 'source', { start: 0, end: 0, text: '' }), [0, 0]);
  assert.deepEqual(resolveCm6Span(cmDoc, session, 'source', { start: 2, end: 2, text: '' }), [3, 3]);
  assert.deepEqual(resolveCm6Span(cmDoc, session, 'source', { start: 9, end: 9, text: '' }), [11, 11]);
  assert.equal(resolveCm6Span(cmDoc, session, 'source', { start: 2, end: 2, text: 'x' }), null);
  assert.equal(resolveCm6Span(cmDoc, session, 'source', { start: 3, end: 2, text: '' }), null);
  assert.equal(scalarToUtf16InSession(session, 'source', 7), 9);
  assert.equal(scalarToUtf16InSession(session, 'source', -1), null);
  assert.equal(scalarToUtf16InSession(session, 'source', 99), null);

  // Linked scroll uses session.utf16ToScalar + session.reading + session.mapCoords without touching draft getters.
  const at = session.utf16ToScalar('source', 9);
  assert.equal(at, 7);
  const pair = session.reading('source', at);
  assert.ok(pair);
  assert.deepEqual([...session.mapCoords('target', 'scalar_to_utf16', pair[1])], [10, 16]);
  assert.equal(readTextCalls, 0, 'highlights, reveal, caret and scroll sync must never call session.readText');
  assert.equal(typeof Object.getOwnPropertyDescriptor(snap.draft, 'source')?.get, 'function', 'draft.source must stay unmaterialized on LiveDraft');

  // Guard architectural invariants across CM6, scroll sync, closed Inspector, hidden SRT QA, and retired LazyCell.
  const cm6Src = readFileSync(fileURLToPath(new URL('../app/components/cm6-editor.tsx', import.meta.url)), 'utf8');
  for (const banned of [/\boffsets\s*\(/u, /(?<!\.)\bscalarToUtf16\s*\(/u, /(?<!\.)\butf16ToScalar\s*\(/u, /\bhighlightSegments\b/u]) {
    assert.equal(banned.test(cm6Src), false, `cm6-editor.tsx must not use JS full-text helper ${banned}`);
  }
  const workspaceSrc = readFileSync(fileURLToPath(new URL('../app/components/document-workspace.tsx', import.meta.url)), 'utf8');
  assert.equal(workspaceSrc.includes('{ ...draft, session:'), false, 'handleEditorScroll must not spread draft');
  assert.match(workspaceSrc, /reviewPanelOpen\s*=\s*!quick\s*&&\s*reviewOpen\s*&&\s*inspectorTab\s*===\s*'review'/u);
  assert.match(workspaceSrc, /if\s*\(!reviewPanelOpen\)\s*return\s*\(\)\s*=>\s*\{\s*cancel\(\);\s*\};/u, 'closed SRT panel must not subscribe to draft typing');
  const inspectorSrc = readFileSync(fileURLToPath(new URL('../app/components/workspace/workspace-inspector.tsx', import.meta.url)), 'utf8');
  assert.match(inspectorSrc, /if\s*\(!open\)\s*\{[\s\S]*?<aside\s+id="workspace-inspector"[\s\S]*?hidden\s*\/>/u, 'closed WorkspaceInspector must unmount heavy review subtrees');
  assert.match(inspectorSrc, /if\s*\(!live\.semantic\.placed\.length\)\s*return;/u, 'closed-panel j/k shortcut must verify live placed issues');
  const settledSrc = readFileSync(fileURLToPath(new URL('../lib/use-workbench-selector.ts', import.meta.url)), 'utf8');
  assert.match(settledSrc, /syncSettledSlice\(settled,\s*doc\.getSnapshot\(\),\s*active/u, 'useSettledSlice must synchronously resync across reveal and documentEpoch changes');
  for (const rel of ['../lib/workbench-document-ops.ts', '../lib/draft-ownership.ts', '../lib/ownership.ts']) {
    const src = readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');
    for (const retired of ['MAX_LAZY_DEPTH', 'attachLazyCell', 'LazyCell', 'sessionWriteEpoch']) {
      assert.equal(src.includes(retired), false, `${rel} must not retain retired ${retired}`);
    }
  }

  doc.dispose();
});

test('programmatic local edits populate utf16 splices and preserve unrelated CM6 selection across astral characters', () => {
  const doc = createWorkbenchController({ initialMode: 'manuscript', onPoolRefresh: () => {} });
  doc.editText('source', '甲乙丙。');
  doc.editText('target', '😀Alpha beta Alpha');
  const beforeDraft = doc.getSnapshot().draft;

  // Replace the first 'Alpha' (scalars 1..6, UTF-16 2..7) while CM6 selection sits on the second 'Alpha' (UTF-16 13..18).
  const res = doc.applyTargetSpansReplacement([{ start: 1, end: 6, text: 'Alpha' }], 'Omega');
  assert.equal(res.appliedCount, 1);
  const after = doc.getSnapshot();
  const utf16 = summary(after.draft)?.utf16;
  assert.deepEqual(utf16, [{ side: 'target', from_u16: 2, to_u16: 7, text: 'Omega' }]);

  const state = EditorState.create({
    doc: beforeDraft.target,
    selection: EditorSelection.range(13, 18),
  });
  let changes = ChangeSet.empty(state.doc.length);
  for (const { from_u16: from, to_u16: to, text: insert } of utf16) {
    changes = changes.compose(ChangeSet.of({ from, to, insert }, changes.newLength));
  }
  const updated = state.update({ changes }).state;
  assert.equal(updated.doc.toString(), '😀Omega beta Alpha');
  assert.equal(updated.sliceDoc(updated.selection.main.from, updated.selection.main.to), 'Alpha');

  // Multi-span replacement in one batch produces valid right-to-left UTF-16 splices that replay cleanly.
  const multiBefore = after.draft.target;
  const multi = doc.applyTargetSpansReplacement([
    { start: 1, end: 6, text: 'Omega' },
    { start: 12, end: 17, text: 'Alpha' },
  ], 'Z');
  assert.equal(multi.appliedCount, 2);
  const multiAfter = doc.getSnapshot();
  const multiUtf16 = summary(multiAfter.draft)?.utf16;
  assert.equal(multiUtf16?.length, 2);
  let multiChanges = ChangeSet.empty(multiBefore.length);
  for (const { from_u16: from, to_u16: to, text: insert } of multiUtf16) {
    multiChanges = multiChanges.compose(ChangeSet.of({ from, to, insert }, multiChanges.newLength));
  }
  assert.equal(multiChanges.apply(EditorState.create({ doc: multiBefore }).doc).toString(), multiAfter.draft.target);
  assert.equal(multiAfter.draft.target, '😀Z beta Z');
  doc.dispose();
});
