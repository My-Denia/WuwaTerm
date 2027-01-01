import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  MAX_CHOICES, MAX_V4_CHOICES, MAX_V4_WORKFILE_BYTES, MAX_V3_WORKFILE_BYTES, REASON_VALUES, REPORT_V4, WORKFILE_FORMAT_V3, WORKFILE_FORMAT_V4,
  parseWorkfile, validReport,
} from '../lib/manuscript.js';
import { padContent } from './helpers/manuscript-fixture.mjs';

const REFERENCE_REASONS = ['not_a_term', 'ordinary_word', 'no_target_region', 'found_outside_region', 'ambiguous_repeat'];

const read = name => readFileSync(new URL(`../contracts/manuscript-v4/${name}`, import.meta.url), 'utf8');
const codeOf = fn => { try { fn(); return null; } catch (error) { return error.code ?? error; } };
const hasReason = f => Object.hasOwn(f, 'reason');

test('lib: exports the v4 format, the 128 limit, the 44 MiB cap and the reason values; the v1 to v3 limit stays 32', () => {
  assert.equal(WORKFILE_FORMAT_V4, 'wuwaterm-manuscript-v4');
  assert.equal(MAX_V4_CHOICES, 128);
  assert.equal(MAX_CHOICES, 32);
  assert.equal(MAX_V4_WORKFILE_BYTES, 44 * 1_048_576);
  assert.equal(MAX_V4_WORKFILE_BYTES, MAX_V3_WORKFILE_BYTES);
  assert.deepEqual([...REASON_VALUES], REFERENCE_REASONS);
  assert.deepEqual({ ...REPORT_V4 }, { items: 128, reason: true });
});

test('lib: v1, v2 and v3 keep their 32-item limits and refuse a reason, whatever the content', () => {
  const dense = parseWorkfile(read('valid-v4-document-dense.json'));
  const relabel = (x, format, drop = []) => { const y = { ...x, format }; for (const key of drop) delete y[key]; return JSON.stringify(y); };
  const noSegments = ['segments', 'segment_choice_history', 'progress'];
  // v2: 33 choices (invalid content), and a reason in a history report (an extra key).
  assert.equal(codeOf(() => parseWorkfile(relabel({ ...dense, history: [] }, 'wuwaterm-manuscript-v2', noSegments))), 'workfile_invalid_content');
  assert.equal(codeOf(() => parseWorkfile(relabel({ ...dense, choices: [] }, 'wuwaterm-manuscript-v2', noSegments))), 'workfile_invalid_content');
  // v3: 33 findings or resolutions in a document report, 40 choices, and a reason.
  assert.equal(codeOf(() => parseWorkfile(relabel({ ...dense, history: [] }, WORKFILE_FORMAT_V3))), 'workfile_invalid_content');
  assert.equal(codeOf(() => parseWorkfile(relabel({ ...dense, choices: [] }, WORKFILE_FORMAT_V3))), 'workfile_invalid_content');
  // The report's own validity at each limit.
  const report = dense.history[0].report;
  assert.equal(validReport(report, dense.source, dense.target), false, 'default limits: 40 findings and reasons');
  assert.equal(validReport(report, dense.source, dense.target, REPORT_V4), true);
  assert.equal(validReport({ ...report, findings: report.findings.filter(f => !hasReason(f)).slice(0, 32) }, dense.source, dense.target), true);
  assert.equal(validReport({ ...report, findings: report.findings.filter(f => !hasReason(f)) }, dense.source, dense.target), false, '35 findings');
  assert.equal(validReport({ ...report, findings: report.findings.filter(f => !hasReason(f)) }, dense.source, dense.target, { items: 32, reason: true }), false);
  assert.equal(validReport({ ...report, findings: report.findings.filter(f => !hasReason(f)) }, dense.source, dense.target, { items: 128, reason: false }), true);
  // reason: allowed only where the limits say so, only on not_evaluated, only with a known value.
  const reasoned = report.findings.find(hasReason);
  const swap = f => ({ ...report, findings: [f] });
  assert.equal(validReport(swap(reasoned), dense.source, dense.target, { items: 128, reason: false }), false);
  assert.equal(validReport(swap({ ...reasoned, verdict: 'needs_review' }), dense.source, dense.target, REPORT_V4), false);
  assert.equal(validReport(swap({ ...reasoned, reason: null }), dense.source, dense.target, REPORT_V4), false);
  assert.equal(validReport(swap({ ...reasoned, reason: 'unknown' }), dense.source, dense.target, REPORT_V4), false);
  for (const reason of REASON_VALUES) assert.equal(validReport(swap({ ...reasoned, reason }), dense.source, dense.target, REPORT_V4), true, reason);
  const { reason, ...bare } = reasoned; void reason;
  assert.equal(validReport(swap(bare), dense.source, dense.target, REPORT_V4), true, 'a not_evaluated finding without a reason stays valid');
});

test('lib: a v4 file at the 44 MiB cap, and a byte over', () => {
  const baseCase = JSON.parse(read('cases.json')).valid.find(c => c.pad_to_bytes === 1_048_577);
  assert.equal(parseWorkfile(padContent(read(baseCase.file), baseCase.pad_to_bytes)).format, WORKFILE_FORMAT_V4);
  const base = read('valid-v4-document-dense.json');
  assert.doesNotThrow(() => parseWorkfile(padContent(base, MAX_V4_WORKFILE_BYTES)));
  assert.equal(codeOf(() => parseWorkfile(padContent(base, MAX_V4_WORKFILE_BYTES + 1))), 'workfile_too_large');
});
