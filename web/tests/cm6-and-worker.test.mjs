import { changesOf, documentOf } from '../lib/draft-ownership.ts';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { flushCm6Observer } from '../lib/cm6-observer-adapter.ts';
import { buildWorkspaceHighlights } from '../app/components/workspace/workspace-highlights.ts';
import {
  createCompositionTracker,
  offsets,
  pastedArticle,
  scalarLength,
  scalarToRawUtf16,
  utf16Span,
  utf16ToScalar,
} from '../lib/editor-coords.ts';
import { highlightSegments, scalarToUtf16 } from '../lib/review-report.js';
import {
  createCanonicalComputer,
  needsCanonicalCheck,
  shouldOffloadCanonicalToWorker,
  WORKER_OFFLOAD_CHAR_THRESHOLD,
} from '../lib/canonical-worker-client.ts';
import { canonicalOf, createWorkbenchController, EMPTY_DRAFT } from '../lib/workbench-controller.ts';
import { canonicalDigest, makeChoice, serializeWorkfile, WORKFILE_FORMAT_V2, WORKFILE_FORMAT_V3, WORKFILE_FORMAT_V7, WORKFILE_FORMAT_V8 } from '../lib/manuscript.js';
import { sha256Hex } from '../lib/review-report.js';
import { reconcileSemanticDecisions } from '../lib/semantic-decisions.js';
import { semanticIssueId } from '../lib/semantic-review.js';
import { emptySemantic, issueStatus } from '../lib/semantic-state.js';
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

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const outcome = await doc.importFile({
    name: 'legacy-crlf.json',
    size: Buffer.byteLength(workfile),
    arrayBuffer: async () => Buffer.from(workfile),
  });
  assert.equal(outcome.status, 'imported');
  const snap = doc.getSnapshot();
  assert.equal(snap.draft.source, '  😀前\n今汐。\n声骸。  ');
  assert.equal(snap.draft.target, ' 😀prefix\nJinhsi.\nEcho. ');
  assert.equal(snap.sourceEol, '\r\n');
  assert.equal(snap.targetEol, '\r\n');
  assert.equal(snap.notice, 'imported');
  const sliceScalars = (text, [a, b]) => Array.from(text).slice(a, b).join('');
  const mem = documentOf(snap.draft).query({ op: 'memory' });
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
  const reopened = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await reopened.importFile({
    name: 'reopened.json',
    size: Buffer.byteLength(savedStr),
    arrayBuffer: async () => Buffer.from(savedStr),
  })).status, 'imported');
  const reopenedMem = documentOf(reopened.getSnapshot().draft).query({ op: 'memory' });
  assert.equal(reopenedMem.filter(u => u.target !== null).length, 2);
  assert.equal(reopenedMem.filter(u => u.target === null).length, 3);
  reopened.dispose();
  doc.dispose();
});

test('v2 CRLF workfile remaps semantic_history issues/suggestions/revisions and semantic_decisions so save() succeeds and ignored decisions carry', async () => {
  const rawSource = '甲一。\r\n\r\n甲二。';
  const rawTarget = 'One.\r\n\r\nTwo.';
  const rawSrcRev = sha256Hex(rawSource);
  const rawTgtRev = sha256Hex(rawTarget);
  const sourceSpan = { start: 7, end: 10, text: '甲二。' };
  const targetSpan = { start: 8, end: 12, text: 'Two.' };
  const issueId = await semanticIssueId('meaning_shift', rawSrcRev, rawTgtRev, sourceSpan, targetSpan);
  const dictRev = 'a'.repeat(64);
  const matchRev = 'b'.repeat(64);
  const fingerprint = 'c'.repeat(32);
  const v2 = JSON.stringify({
    format: WORKFILE_FORMAT_V2,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [{
      issue_id: issueId,
      fingerprint,
      category: 'meaning_shift',
      segment_index: 0,
      source_revision: rawSrcRev,
      target_revision: rawTgtRev,
      source_span: sourceSpan,
      target_span: targetSpan,
      decision: 'ignored',
      applied_text: null,
      basis: { review_version: 'semantic-review-v1', term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev } },
    }],
    semantic_texts: [],
    semantic_history: [{
      source: rawSource,
      target: rawTarget,
      direction: 'en',
      segments: [{
        segment_index: 0,
        source_start: 0,
        source_end: rawSource.length,
        target_start: 0,
        target_end: rawTarget.length,
        report: {
          request_id: 'sem-v2-crlf',
          review_version: 'semantic-review-v1',
          source_revision: rawSrcRev,
          target_revision: rawTgtRev,
          term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev },
          status: 'complete',
          status_reason: null,
          dropped_unanchored: 0,
          checked: ['meaning_shift'],
          truncated: false,
          truncated_reason: null,
          omitted_issues: 0,
          issues: [{
            id: issueId,
            fingerprint,
            category: 'meaning_shift',
            origin: 'model',
            confidence: 'high',
            source_span: sourceSpan,
            target_span: targetSpan,
            source_excerpt: sourceSpan.text,
            target_excerpt: targetSpan.text,
            rationale: 'Mismatch.',
            suggestion: { target_span: targetSpan, replacement: 'Second.', term_effect: 'none' },
            suggestion_withheld: null,
            alternatives: [],
          }],
        },
      }],
    }],
  });

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const outcome = await doc.importFile({
    name: 'v2-crlf.json',
    size: Buffer.byteLength(v2),
    arrayBuffer: async () => Buffer.from(v2),
  });
  assert.equal(outcome.status, 'imported');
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
    const doc = createWorkbenchController({ onPoolRefresh: () => {} });
    const outcome = await doc.importFile({
      name: `v8-state-v${stateVersion}-crlf.json`,
      size: Buffer.byteLength(payload),
      arrayBuffer: async () => Buffer.from(payload),
    });
    assert.equal(outcome.status, 'imported');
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

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const outcome = await doc.importFile({
    name: 'long-v3-crlf.json',
    size: Buffer.byteLength(v3),
    arrayBuffer: async () => Buffer.from(v3),
  });
  assert.equal(outcome.status, 'imported');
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

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const outcome = await doc.importFile({
    name: 'corrupted-v8-crlf.json',
    size: Buffer.byteLength(craftedCrlfV8),
    arrayBuffer: async () => Buffer.from(craftedCrlfV8),
  });
  assert.equal(outcome.status, 'imported');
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

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  const outcome = await doc.importFile({
    name: 'v7-mixed-eol-protection.json',
    size: Buffer.byteLength(v7),
    arrayBuffer: async () => Buffer.from(v7),
  });
  assert.equal(outcome.status, 'imported');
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

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await doc.importFile({
    name: 'v7-relocate-mixed-eol.json',
    size: Buffer.byteLength(v7),
    arrayBuffer: async () => Buffer.from(v7),
  })).status, 'imported');
  const savedArtifact = doc.save();
  assert.notEqual(savedArtifact, null);
  const saved = JSON.parse(savedArtifact.content);
  assert.equal(saved.translation_state.units.length, 2);
  assert.equal(saved.translation_state.units[0].record.confirmed, undefined);
  assert.equal(saved.translation_state.units[1].record.confirmed, 'zh-en');

  const reopened = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await reopened.importFile({
    name: 'v7-relocate-reopened.json',
    size: Buffer.byteLength(savedArtifact.content),
    arrayBuffer: async () => Buffer.from(savedArtifact.content),
  })).status, 'imported');
  const resaved = JSON.parse(reopened.save().content);
  assert.equal(resaved.translation_state.units[0].record.confirmed, undefined);
  assert.equal(resaved.translation_state.units[1].record.confirmed, 'zh-en');
  reopened.dispose();
  doc.dispose();
});

test('v2 CRLF+LF dual semantic_decisions preserve live status in both directions with real revisions and zero fake-hash zombies', async () => {
  const rawSource = '甲一。\r\n\r\n甲二。';
  const rawTarget = 'One.\r\n\r\nTwo.';
  const lfSource = '甲一。\n\n甲二。';
  const lfTarget = 'One.\n\nTwo.';
  const rawSrcRev = sha256Hex(rawSource);
  const rawTgtRev = sha256Hex(rawTarget);
  const lfSrcRev = sha256Hex(lfSource);
  const lfTgtRev = sha256Hex(lfTarget);
  const dictRev = 'a'.repeat(64);
  const matchRev = 'b'.repeat(64);
  const fingerprint = 'c'.repeat(32);
  const basis = { review_version: 'semantic-review-v1', term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev } };
  const lfSpanS = { start: 5, end: 8, text: '甲二。' };
  const lfSpanT = { start: 6, end: 10, text: 'Two.' };
  const crlfSpanS = { start: 7, end: 10, text: '甲二。' };
  const crlfSpanT = { start: 8, end: 12, text: 'Two.' };
  const lfIssueId = await semanticIssueId('meaning_shift', lfSrcRev, lfTgtRev, lfSpanS, lfSpanT);
  const crlfIssueId = await semanticIssueId('meaning_shift', rawSrcRev, rawTgtRev, crlfSpanS, crlfSpanT);

  for (const { histDecision, liveDecision } of [
    { histDecision: 'accepted', liveDecision: 'ignored' },
    { histDecision: 'ignored', liveDecision: 'accepted' },
  ]) {
    const v2 = JSON.stringify({
      format: WORKFILE_FORMAT_V2,
      source: rawSource,
      target: rawTarget,
      direction: 'en',
      alignments: null,
      choices: [],
      history: [],
      semantic_decisions: [
        {
          issue_id: lfIssueId,
          fingerprint,
          category: 'meaning_shift',
          segment_index: 0,
          source_revision: lfSrcRev,
          target_revision: lfTgtRev,
          source_span: lfSpanS,
          target_span: lfSpanT,
          decision: histDecision,
          applied_text: histDecision === 'ignored' ? null : 'Second.',
          basis,
        },
        {
          issue_id: crlfIssueId,
          fingerprint,
          category: 'meaning_shift',
          segment_index: 0,
          source_revision: rawSrcRev,
          target_revision: rawTgtRev,
          source_span: crlfSpanS,
          target_span: crlfSpanT,
          decision: liveDecision,
          applied_text: liveDecision === 'ignored' ? null : 'Second.',
          basis,
        },
      ],
      semantic_texts: [
        { revision: lfSrcRev, text: lfSource },
        { revision: lfTgtRev, text: lfTarget },
      ],
      semantic_history: [{
        source: rawSource,
        target: rawTarget,
        direction: 'en',
        segments: [{
          segment_index: 0,
          source_start: 0,
          source_end: rawSource.length,
          target_start: 0,
          target_end: rawTarget.length,
          report: {
            request_id: `sem-v2-dual-${histDecision}-${liveDecision}`,
            review_version: 'semantic-review-v1',
            source_revision: rawSrcRev,
            target_revision: rawTgtRev,
            term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev },
            status: 'complete',
            status_reason: null,
            dropped_unanchored: 0,
            checked: ['meaning_shift'],
            truncated: false,
            truncated_reason: null,
            omitted_issues: 0,
            issues: [{
              id: crlfIssueId,
              fingerprint,
              category: 'meaning_shift',
              origin: 'model',
              confidence: 'high',
              source_span: crlfSpanS,
              target_span: crlfSpanT,
              source_excerpt: crlfSpanS.text,
              target_excerpt: crlfSpanT.text,
              rationale: 'Mismatch.',
              suggestion: { target_span: crlfSpanT, replacement: 'Second.', term_effect: 'none' },
              suggestion_withheld: null,
              alternatives: [],
            }],
          },
        }],
      }],
    });

    const doc = createWorkbenchController({ onPoolRefresh: () => {} });
    const outcome = await doc.importFile({
      name: `v2-dual-eol-${histDecision}-${liveDecision}.json`,
      size: Buffer.byteLength(v2),
      arrayBuffer: async () => Buffer.from(v2),
    });
    assert.equal(outcome.status, 'imported');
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

    const reopened = createWorkbenchController({ onPoolRefresh: () => {} });
    assert.equal((await reopened.importFile({
      name: `reopened-dual-eol-${histDecision}-${liveDecision}.json`,
      size: Buffer.byteLength(savedArtifact.content),
      arrayBuffer: async () => Buffer.from(savedArtifact.content),
    })).status, 'imported');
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
  const rawSource = '甲一。\r\n\r\n甲二。';
  const rawTarget = 'One.\r\n\r\nTwo.';
  const lfSource = '甲一。\n\n甲二。';
  const lfTarget = 'One.\n\nTwo.';
  const rawSrcRev = sha256Hex(rawSource);
  const rawTgtRev = sha256Hex(rawTarget);
  const lfSrcRev = sha256Hex(lfSource);
  const lfTgtRev = sha256Hex(lfTarget);
  const dictRev = 'a'.repeat(64);
  const matchRev = 'b'.repeat(64);
  const fingerprint = 'c'.repeat(32);
  const basis = { review_version: 'semantic-review-v1', term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev } };
  const lfSpanS = { start: 5, end: 8, text: '甲二。' };
  const lfSpanT = { start: 6, end: 10, text: 'Two.' };
  const crlfSpanS = { start: 7, end: 10, text: '甲二。' };
  const crlfSpanT = { start: 8, end: 12, text: 'Two.' };
  const lfIssueId = await semanticIssueId('meaning_shift', lfSrcRev, lfTgtRev, lfSpanS, lfSpanT);
  const crlfIssueId = await semanticIssueId('meaning_shift', rawSrcRev, rawTgtRev, crlfSpanS, crlfSpanT);
  const v2 = JSON.stringify({
    format: WORKFILE_FORMAT_V2,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [{
      issue_id: lfIssueId,
      fingerprint,
      category: 'meaning_shift',
      segment_index: 0,
      source_revision: lfSrcRev,
      target_revision: lfTgtRev,
      source_span: lfSpanS,
      target_span: lfSpanT,
      decision: 'ignored',
      applied_text: null,
      basis,
    }],
    semantic_texts: [
      { revision: lfSrcRev, text: lfSource },
      { revision: lfTgtRev, text: lfTarget },
    ],
    semantic_history: [{
      source: rawSource,
      target: rawTarget,
      direction: 'en',
      segments: [{
        segment_index: 0,
        source_start: 0,
        source_end: rawSource.length,
        target_start: 0,
        target_end: rawTarget.length,
        report: {
          request_id: 'sem-v2-hist-only-ignored',
          review_version: 'semantic-review-v1',
          source_revision: rawSrcRev,
          target_revision: rawTgtRev,
          term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev },
          status: 'complete',
          status_reason: null,
          dropped_unanchored: 0,
          checked: ['meaning_shift'],
          truncated: false,
          truncated_reason: null,
          omitted_issues: 0,
          issues: [{
            id: crlfIssueId,
            fingerprint,
            category: 'meaning_shift',
            origin: 'model',
            confidence: 'high',
            source_span: crlfSpanS,
            target_span: crlfSpanT,
            source_excerpt: crlfSpanS.text,
            target_excerpt: crlfSpanT.text,
            rationale: 'Mismatch.',
            suggestion: { target_span: crlfSpanT, replacement: 'Second.', term_effect: 'none' },
            suggestion_withheld: null,
            alternatives: [],
          }],
        },
      }],
    }],
  });

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await doc.importFile({
    name: 'v2-hist-ignored-only.json',
    size: Buffer.byteLength(v2),
    arrayBuffer: async () => Buffer.from(v2),
  })).status, 'imported');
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

  const reopened = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await reopened.importFile({
    name: 'reopened-hist-ignored-only.json',
    size: Buffer.byteLength(savedArtifact.content),
    arrayBuffer: async () => Buffer.from(savedArtifact.content),
  })).status, 'imported');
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
  const rawSource = '甲一。\r\n\r\n甲二。';
  const rawTarget = 'first\r\n\r\nsecond';
  const lfSource = '甲一。\n\n甲二。';
  const lfTarget = 'first\n\nsecond';
  const rawSrcRev = sha256Hex(rawSource);
  const rawTgtRev = sha256Hex(rawTarget);
  const lfSrcRev = sha256Hex(lfSource);
  const lfTgtRev = sha256Hex(lfTarget);
  const dictRev = 'a'.repeat(64);
  const matchRev = 'b'.repeat(64);
  const fingerprint = 'c'.repeat(32);
  const basis = { review_version: 'semantic-review-v1', term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev } };
  const lfSpanS = { start: 5, end: 8, text: '甲二。' };
  const lfSpanT = { start: 7, end: 13, text: 'second' };
  const crlfSpanS = { start: 7, end: 10, text: '甲二。' };
  const crlfSpanT = { start: 9, end: 15, text: 'second' };
  const lfIssueId = await semanticIssueId('meaning_shift', lfSrcRev, lfTgtRev, lfSpanS, lfSpanT);
  const crlfIssueId = await semanticIssueId('meaning_shift', rawSrcRev, rawTgtRev, crlfSpanS, crlfSpanT);
  const v2 = JSON.stringify({
    format: WORKFILE_FORMAT_V2,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [{
      issue_id: lfIssueId,
      fingerprint,
      category: 'meaning_shift',
      segment_index: 0,
      source_revision: lfSrcRev,
      target_revision: lfTgtRev,
      source_span: lfSpanS,
      target_span: lfSpanT,
      decision: 'accepted',
      applied_text: 'second',
      basis,
    }],
    semantic_texts: [
      { revision: lfSrcRev, text: lfSource },
      { revision: lfTgtRev, text: lfTarget },
    ],
    semantic_history: [{
      source: rawSource,
      target: rawTarget,
      direction: 'en',
      segments: [{
        segment_index: 0,
        source_start: 0,
        source_end: rawSource.length,
        target_start: 0,
        target_end: rawTarget.length,
        report: {
          request_id: 'sem-v2-hist-only-accepted',
          review_version: 'semantic-review-v1',
          source_revision: rawSrcRev,
          target_revision: rawTgtRev,
          term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev },
          status: 'complete',
          status_reason: null,
          dropped_unanchored: 0,
          checked: ['meaning_shift'],
          truncated: false,
          truncated_reason: null,
          omitted_issues: 0,
          issues: [{
            id: crlfIssueId,
            fingerprint,
            category: 'meaning_shift',
            origin: 'model',
            confidence: 'high',
            source_span: crlfSpanS,
            target_span: crlfSpanT,
            source_excerpt: crlfSpanS.text,
            target_excerpt: crlfSpanT.text,
            rationale: 'Mismatch.',
            suggestion: { target_span: crlfSpanT, replacement: 'third', term_effect: 'none' },
            suggestion_withheld: null,
            alternatives: [],
          }],
        },
      }],
    }],
  });

  const doc = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await doc.importFile({
    name: 'v2-hist-accepted-only.json',
    size: Buffer.byteLength(v2),
    arrayBuffer: async () => Buffer.from(v2),
  })).status, 'imported');
  const snap = doc.getSnapshot();
  assert.equal(snap.semantic.placed.length, 1);
  assert.notEqual(issueStatus(snap.semantic, snap.semantic.placed[0]).status, 'accepted');

  // Save before applying so we can verify both the migrated session and the reopened saved file.
  const savedArtifact = doc.save();
  assert.notEqual(savedArtifact, null);

  const directApply = await doc.applySemanticDecision({ placedId: snap.semantic.placed[0].id, kind: 'accepted' });
  assert.equal(directApply.applied, true);
  assert.equal(doc.getSnapshot().draft.target, 'first\n\nthird');

  const reopened = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await reopened.importFile({
    name: 'reopened-hist-accepted-only.json',
    size: Buffer.byteLength(savedArtifact.content),
    arrayBuffer: async () => Buffer.from(savedArtifact.content),
  })).status, 'imported');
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
  const rawSource = '甲一。\r\n\r\n甲二。';
  const rawTarget = 'first\r\n\r\nsecond';
  const lfSource = '甲一。\n\n甲二。';
  const lfTarget = 'first\n\nsecond';
  const rawSrcRev = sha256Hex(rawSource);
  const rawTgtRev = sha256Hex(rawTarget);
  const lfSrcRev = sha256Hex(lfSource);
  const lfTgtRev = sha256Hex(lfTarget);
  const dictRev = 'a'.repeat(64);
  const matchRev = 'b'.repeat(64);
  const fp1 = 'c'.repeat(32);
  const fp2 = 'd'.repeat(32);
  const basis = { review_version: 'semantic-review-v1', term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev } };
  const lfP1S = { start: 0, end: 3, text: '甲一。' };
  const lfP1T = { start: 0, end: 5, text: 'first' };
  const lfP2S = { start: 5, end: 8, text: '甲二。' };
  const lfP2T = { start: 7, end: 13, text: 'second' };
  const crlfP2S = { start: 7, end: 10, text: '甲二。' };
  const crlfP2T = { start: 9, end: 15, text: 'second' };
  const lfP1Id = await semanticIssueId('meaning_shift', lfSrcRev, lfTgtRev, lfP1S, lfP1T);
  const lfP2Id = await semanticIssueId('meaning_shift', lfSrcRev, lfTgtRev, lfP2S, lfP2T);
  const crlfP2Id = await semanticIssueId('meaning_shift', rawSrcRev, rawTgtRev, crlfP2S, crlfP2T);

  // Case 1: No semantic_history at all — historical LF accepted decision must be retained across save and reopen.
  const noHistoryV2 = JSON.stringify({
    format: WORKFILE_FORMAT_V2,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [{
      issue_id: lfP2Id,
      fingerprint: fp2,
      category: 'meaning_shift',
      segment_index: 0,
      source_revision: lfSrcRev,
      target_revision: lfTgtRev,
      source_span: lfP2S,
      target_span: lfP2T,
      decision: 'accepted',
      applied_text: 'second',
      basis,
    }],
    semantic_texts: [
      { revision: lfSrcRev, text: lfSource },
      { revision: lfTgtRev, text: lfTarget },
    ],
    semantic_history: [],
  });
  const doc1 = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await doc1.importFile({
    name: 'v2-no-history-accepted.json',
    size: Buffer.byteLength(noHistoryV2),
    arrayBuffer: async () => Buffer.from(noHistoryV2),
  })).status, 'imported');
  const saved1 = doc1.save();
  assert.notEqual(saved1, null);
  assert.equal(JSON.parse(saved1.content).semantic_decisions.length, 1);
  const reopened1 = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await reopened1.importFile({
    name: 'reopened-no-history-accepted.json',
    size: Buffer.byteLength(saved1.content),
    arrayBuffer: async () => Buffer.from(saved1.content),
  })).status, 'imported');
  assert.equal(reopened1.getSnapshot().semantic.decisions.length, 1);
  reopened1.dispose();
  doc1.dispose();

  // Case 2: Live report on paragraph 2; paragraph 1 historical LF accepted decision must be retained while
  // colliding paragraph 2 historical LF accepted decision does not block applying `second -> third`.
  const otherParaV2 = JSON.stringify({
    format: WORKFILE_FORMAT_V2,
    source: rawSource,
    target: rawTarget,
    direction: 'en',
    alignments: null,
    choices: [],
    history: [],
    semantic_decisions: [
      {
        issue_id: lfP1Id,
        fingerprint: fp1,
        category: 'meaning_shift',
        segment_index: 0,
        source_revision: lfSrcRev,
        target_revision: lfTgtRev,
        source_span: lfP1S,
        target_span: lfP1T,
        decision: 'accepted',
        applied_text: 'first',
        basis,
      },
      {
        issue_id: lfP2Id,
        fingerprint: fp2,
        category: 'meaning_shift',
        segment_index: 0,
        source_revision: lfSrcRev,
        target_revision: lfTgtRev,
        source_span: lfP2S,
        target_span: lfP2T,
        decision: 'accepted',
        applied_text: 'second',
        basis,
      },
    ],
    semantic_texts: [
      { revision: lfSrcRev, text: lfSource },
      { revision: lfTgtRev, text: lfTarget },
    ],
    semantic_history: [{
      source: rawSource,
      target: rawTarget,
      direction: 'en',
      segments: [{
        segment_index: 0,
        source_start: 0,
        source_end: rawSource.length,
        target_start: 0,
        target_end: rawTarget.length,
        report: {
          request_id: 'sem-v2-other-para-accepted',
          review_version: 'semantic-review-v1',
          source_revision: rawSrcRev,
          target_revision: rawTgtRev,
          term_basis: { dictionary_revision: dictRev, matcher_revision: matchRev },
          status: 'complete',
          status_reason: null,
          dropped_unanchored: 0,
          checked: ['meaning_shift'],
          truncated: false,
          truncated_reason: null,
          omitted_issues: 0,
          issues: [{
            id: crlfP2Id,
            fingerprint: fp2,
            category: 'meaning_shift',
            origin: 'model',
            confidence: 'high',
            source_span: crlfP2S,
            target_span: crlfP2T,
            source_excerpt: crlfP2S.text,
            target_excerpt: crlfP2T.text,
            rationale: 'Mismatch.',
            suggestion: { target_span: crlfP2T, replacement: 'third', term_effect: 'none' },
            suggestion_withheld: null,
            alternatives: [],
          }],
        },
      }],
    }],
  });
  const doc2 = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await doc2.importFile({
    name: 'v2-other-para-accepted.json',
    size: Buffer.byteLength(otherParaV2),
    arrayBuffer: async () => Buffer.from(otherParaV2),
  })).status, 'imported');
  const saved2 = doc2.save();
  assert.notEqual(saved2, null);
  const saved2Json = JSON.parse(saved2.content);
  assert.equal(saved2Json.semantic_decisions.length, 1);
  assert.deepEqual(saved2Json.semantic_decisions[0].target_span, lfP1T);
  const reopened2 = createWorkbenchController({ onPoolRefresh: () => {} });
  assert.equal((await reopened2.importFile({
    name: 'reopened-other-para-accepted.json',
    size: Buffer.byteLength(saved2.content),
    arrayBuffer: async () => Buffer.from(saved2.content),
  })).status, 'imported');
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
  //    text (`Alpha你`), never double-applying `!` into `Alpha你!!`.
  doc.editText('source', 'Alpha');
  let docText = 'Alpha';
  let liveViewDoc = 'Alpha';
  const ecTracker = createCompositionTracker({
    scheduleFallback(onFire) {
      scheduledFallback = onFire;
      return () => {
        if (scheduledFallback === onFire) scheduledFallback = null;
      };
    },
    onFinalize(syncFromView) {
      if (syncFromView && docText !== liveViewDoc) {
        docText = liveViewDoc;
      }
      doc.editText('source', docText, { composing: false });
    },
  });
  const simulateEcUpdate = (domChange, nextViewDoc, viewComposing, isComposeEvent) => {
    liveViewDoc = nextViewDoc;
    if (ecTracker.isComposing() && !ecTracker.isPendingEnd() && !viewComposing && !isComposeEvent) {
      ecTracker.closeBeforeNewEdit();
    }
    const nextText = docText.slice(0, domChange.fromA) + domChange.inserted + docText.slice(domChange.toA);
    docText = nextText;
    const composing = ecTracker.onLocalDocChange(viewComposing, isComposeEvent);
    doc.editText('source', nextText, { composing });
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
  docText = 'Alpha';
  liveViewDoc = 'Alpha';
  ecTracker.begin();
  simulateEcUpdate({ fromA: 5, toA: 5, inserted: 'n' }, 'Alphan', true, true);
  simulateEcUpdate({ fromA: 5, toA: 6, inserted: 'ni' }, 'Alphani', true, true);
  simulateEcUpdate({ fromA: 5, toA: 7, inserted: '你' }, 'Alpha你', true, true);
  // No compositionend event fired; CM6 internally cleared view.composing and dispatched '!'.
  simulateEcUpdate({ fromA: 6, toA: 6, inserted: '!' }, 'Alpha你!', false, false);
  assert.equal(docText, 'Alpha你!');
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
      assert.equal(scalarToRawUtf16(text, s), refUtf16);
      assert.equal(utf16ToScalar(text, refUtf16), s);
    }
    assert.equal(scalarToRawUtf16(text, -1), null);
    assert.equal(scalarToRawUtf16(text, scalars.length + 1), null);
    assert.equal(utf16ToScalar(text, -1), null);
    assert.equal(utf16ToScalar(text, text.length + 1), null);
    assert.equal(utf16Span(text, 0, 0), null);
    if (text.length > 0) {
      assert.deepEqual(utf16Span(text, 0, text.length), { start: 0, end: scalars.length, text });
    }
  }
});

test('blank SSE translation runs emit incremental target splices that project cleanly onto CodeMirror from an empty document', async () => {
  const source = '🌙今汐出发。\n\n长离应战。\n\n声骸共鸣。';
  const seg1Start = 0;
  const seg1End = Array.from('🌙今汐出发。').length;
  const seg2Start = Array.from('🌙今汐出发。\n\n').length;
  const seg2End = seg2Start + Array.from('长离应战。').length;
  const seg3Start = Array.from('🌙今汐出发。\n\n长离应战。\n\n').length;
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
  let priorText = '';
  const unsubscribe = doc.subscribe(() => {
    const snap = doc.getSnapshot();
    if (snap.draft.target === priorText) return;
    const write = snap.editorWrite;
    assert.ok(write?.edits.target?.length, 'blank SSE segment must emit incremental target splices');
    assert.equal(write.base.target, priorText);
    const at = offsets(write.base.target);
    const changes = [];
    for (const { start, oldEnd, inserted } of changesOf(write.edits.target, snap.draft.target) ?? []) {
      changes.push({ from: at.unit(start), to: at.unit(oldEnd), insert: inserted });
    }
    assert.equal(changes.length, 1);
    const { from, to, insert } = changes[0];
    assert.ok(from >= 0 && to >= from && to <= domDoc.length);
    const prevLen = domDoc.length;
    domDoc = domDoc.slice(0, from) + insert + domDoc.slice(to);
    assert.equal(domDoc, snap.draft.target);
    writes.push({ from, to, prevLen, inserted: insert });
    priorText = snap.draft.target;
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
