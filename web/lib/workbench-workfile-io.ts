// Workfile import, save, conflict resolution, and TXT/JSON/Markdown export
// operations for WorkbenchController. Zero React imports.
import { sha256 } from '@noble/hashes/sha2.js';
import { bytesToHex } from '@noble/hashes/utils.js';
import type { ConsistencyScanResult } from './consistency-lqa.ts';
import { readTranslationState, releaseSession } from './draft-ownership.ts';
import { saveManuscript } from './workbench-document-ops.ts';
import { bisectRight, offsets, query } from './ownership.ts';
import { decodeState, encodeState } from './ownership-state.ts';
import { isLong, longFromWorkfile, recordView, segmentInputs } from './long-review.ts';
import { sha256Hex } from './review-report.js';
import { excerptOf } from './semantic-review.js';
import { segmentParagraphs } from './tm-segment.ts';
import {
  MAX_V3_WORKFILE_BYTES,
  MAX_WORKFILE_BYTES,
  WORKFILE_FORMAT_V2,
  WORKFILE_FORMAT_V3,
  WORKFILE_FORMAT_V4,
  WORKFILE_FORMAT_V5,
  WORKFILE_FORMAT_V6,
  WORKFILE_FORMAT_V7,
  WORKFILE_FORMAT_V8,
  canonicalDigest,
  canonicalDigestAsync,
  compareReports,
  leaveGuardActive,
  manuscriptSaveView,
  mentionId,
  parseWorkfile,
  sanitizeDuplicateChoices,
  serializeWorkfile,
} from './manuscript.js';
import { isMarkdownReportExport, renderMarkdownReport, type MarkdownCurrency } from './markdown-report.ts';
import { emptySemantic } from './semantic-state.js';
import { structureViews, type StructureView } from './structure-layer.ts';
import {
  buildProofsheetSegmentNotes,
  exportProofsheetDocument,
  exportStructuredDocument,
  isReservedWuwaTermJson,
  parseStructuredFile,
  parseStructuredJson,
  runSubtitleQaDocument,
  type ProofsheetDelimiter,
  type ProofsheetHeaderLocale,
  type SrtQaData,
  type SrtQaPreset,
  type SrtQaThresholdOverrides,
  type StructuredFormatKind,
} from './structured-formats.ts';
import { warmupTextKernel } from './structure-worker-client.ts';
import type { UiLanguage } from './ui-language.ts';
import { replaceWithStructured, replaceWithText, replaceWithWorkfile } from './workbench-document-ops.ts';
import { formatEnvelopeOf, openProtection, restoreFormatEnvelope } from './workbench-protection.ts';
import type { EntityProfile } from './entity-profiles.ts';
import { scalarOffset } from './workbench-model.ts';
import type {
  Alignment, Draft, ExportArtifact, ImportFileLike, ImportOutcome, LineEnding, PendingStructuredImport, PendingWorkfile,
  Report, Resolution, SemanticState, Snapshot, Span,
} from './workbench-model.ts';
import { semanticExport, semanticFromWorkfile } from './workbench-persistence.ts';
import {
  applyEol,
  canonicalOf, matchingSave, rememberSave, saveMarker, saveSnapshot,
  cleanSnapshot,
  detectEol,
  effectiveSubtitleQaPreset,
  emptySubtitleQa,
  errorFrom,
  manuscriptBody,
  reviewSelection,
  toLf,
  workPresent,
  type WorkbenchHost,
  type WorkbenchSnapshot,
} from './workbench-store.ts';
import {
  isSegmentRowSnapshotCurrent,
  type SegmentRowSnapshotStamp,
} from './workbench-segment-filter.ts';
import { directionOf } from './direction.js';

type ImportOwnerRefs = Pick<
  WorkbenchSnapshot,
  'draft' | 'choices' | 'formatEnvelope' | 'entityProfiles'
>;

type CanonicalStateRefs = ImportOwnerRefs & Pick<
  WorkbenchSnapshot,
  'reports' | 'semantic' | 'basis' | 'importedCanonical' | 'downloadedCanonical'
>;

function sameImportOwnerState(a: ImportOwnerRefs, b: ImportOwnerRefs): boolean {
  return a.draft === b.draft
    && a.choices === b.choices
    && a.formatEnvelope === b.formatEnvelope
    && a.entityProfiles === b.entityProfiles;
}

function sameCanonicalState(a: CanonicalStateRefs, b: CanonicalStateRefs): boolean {
  return sameImportOwnerState(a, b)
    && a.reports === b.reports
    && a.semantic === b.semantic
    && a.basis === b.basis
    && a.importedCanonical === b.importedCanonical
    && a.downloadedCanonical === b.downloadedCanonical;
}

function importConfirmState(host: WorkbenchHost, cachedCanonicalHash?: string | null) {
  const state = host.getState();
  const { draft, choices, reports, semantic, basis, importedCanonical, downloadedCanonical, formatEnvelope, entityProfiles } = state;
  const holdsWork = workPresent(draft, choices, reports, semantic, formatEnvelope, entityProfiles);
  if (importedCanonical === null) return { done: true as const, needsConfirm: holdsWork || downloadedCanonical !== null };
  const judge = (canonical: string | null) => leaveGuardActive({
    view: manuscriptSaveView({ holdsWork, canonical, importedCanonical, downloadedCanonical }),
  });
  const matched = cachedCanonicalHash?.length === 64 ? cachedCanonicalHash : matchingSave(state, importedCanonical, downloadedCanonical, null);
  if (matched) return { done: true as const, needsConfirm: judge(matched) };
  return {
    done: false as const,
    canonicalText: () => canonicalOf(draft, choices, reports, semantic, basis, { formatEnvelope, entityProfiles }),
    judge,
  };
}

export function shouldConfirmImport(host: WorkbenchHost, cachedCanonicalHash?: string | null): boolean {
  const check = importConfirmState(host, cachedCanonicalHash);
  return check.done ? check.needsConfirm : check.judge(canonicalDigest(check.canonicalText()));
}

async function shouldConfirmImportAsync(host: WorkbenchHost, cachedCanonicalHash?: string | null): Promise<boolean> {
  const check = importConfirmState(host, cachedCanonicalHash);
  return check.done ? check.needsConfirm : check.judge(await canonicalDigestAsync(check.canonicalText()));
}

const PLAIN_TEXT_EXT = /\.(txt|md)$/iu;
const STRUCTURED_TEXT_EXT = /\.(srt|csv|tsv)$/iu;
const JSON_EXT = /\.json$/iu;

function structuredImportNotice(kind: StructuredFormatKind): string {
  if (kind === 'srt') return 'importedStructuredSrt';
  if (kind === 'csv') return 'importedStructuredCsv';
  if (kind === 'tsv') return 'importedStructuredTsv';
  return 'importedStructuredJson';
}

type ParsedWorkfile = ReturnType<typeof parseWorkfile>;
type ScalarMapper = (scalar: number) => number;
type LfMap = { text: string; eol: LineEnding; map: ScalarMapper };

function buildLfMap(raw: string): LfMap {
  const eol = detectEol(raw);
  if (!raw.includes('\r')) return { text: raw, eol, map: s => s };
  const at = offsets(raw);
  const dropped: number[] = [];
  for (let i = raw.indexOf('\r\n'); i >= 0; i = raw.indexOf('\r\n', i + 2)) dropped.push(at.point(i));
  return { text: toLf(raw), eol, map: s => s - bisectRight(dropped, s - 1) };
}

const remapSpan = (span: Span, map: ScalarMapper): Span => ({ start: scalarOffset(map(span.start)), end: scalarOffset(map(span.end)), text: toLf(span.text) });
const remapAlignments = (items: Alignment[] | null, sMap: ScalarMapper, tMap: ScalarMapper): Alignment[] | null =>
  items ? items.map(a => ({ source: remapSpan(a.source, sMap), target: a.target ? remapSpan(a.target, tMap) : null })) : null;
const semanticIssueIdSync = (cat: string, sRev: string, tRev: string, s: Span | null, t: Span | null) =>
  sha256Hex(JSON.stringify([cat, sRev, tRev, s && [s.start, s.end], t && [t.start, t.end]])).slice(0, 32);
const flipHexHash = (h: string): string => `${((parseInt(h[0]!, 16) + 1) & 0xf).toString(16)}${h.slice(1)}`;
const remapVerifiedHash = (stored: string, rawText: string): string => {
  if (!rawText.includes('\r')) return stored;
  const lfHash = sha256Hex(toLf(rawText));
  if (stored === sha256Hex(rawText)) return lfHash;
  return stored === lfHash ? flipHexHash(lfHash) : stored;
};
const decisionOccurrenceKey = (d: { category: string; source_revision: string; target_revision: string; source_span: Span | null; target_span: Span | null }) =>
  JSON.stringify([d.category, d.source_revision, d.target_revision, d.source_span && [d.source_span.start, d.source_span.end], d.target_span && [d.target_span.start, d.target_span.end]]);

function translationStateDigest(source: string, target: string): string {
  const enc = new TextEncoder();
  const hash = sha256.create();
  for (const body of [source, target]) {
    const bytes = enc.encode(body);
    const len = new Uint8Array(8);
    new DataView(len.buffer).setBigUint64(0, BigInt(bytes.byteLength), true);
    hash.update(len).update(bytes);
  }
  return bytesToHex(hash.digest());
}

/** One-time LF normalization for legacy v1-v8 workfiles containing `\r`; never touches `format_envelope.raw`. */
function normalizeWorkfileToLf(raw: ParsedWorkfile): { value: ParsedWorkfile; sourceEol: LineEnding; targetEol: LineEnding } {
  if (!raw.source.includes('\r') && !raw.target.includes('\r')) return { value: raw, sourceEol: '\n', targetEol: '\n' };
  const src = buildLfMap(raw.source), tgt = buildLfMap(raw.target);
  const srcAt = offsets(raw.source), tgtAt = offsets(raw.target);
  const sourceEol = src.eol, targetEol = raw.target ? tgt.eol : src.eol;
  // Restore legacy v1/v2 protection & confirmations on original text/version before upgrading to v3 & LF.
  // If decoding fails on the original texts, discard translation_state so it is never re-tried against LF texts.
  let translation_state = raw.translation_state;
  if (raw.format === WORKFILE_FORMAT_V8 && raw.translation_state) {
    const opened = decodeState(raw.translation_state, raw.source, raw.target);
    if (opened) {
      try {
        const origVersion = typeof (raw.translation_state as { version?: unknown }).version === 'number'
          ? (raw.translation_state as { version: number }).version : null;
        const restored = raw.paragraph_protection?.length
          ? opened.change({ op: 'restore_protection', entries: raw.paragraph_protection, version: origVersion })
          : opened;
        const v3 = encodeState(restored, false);
        translation_state = {
          ...v3, digest: translationStateDigest(src.text, tgt.text),
          units: v3.units.map(u => ({
            s: [src.map(u.s[0]), src.map(u.s[1])] as [number, number],
            t: u.t ? [tgt.map(u.t[0]), tgt.map(u.t[1])] as [number, number] : null,
            record: {
              ...u.record,
              ...(u.record.draft !== undefined ? { draft: toLf(u.record.draft) } : {}),
              ...(u.record.before !== undefined ? { before: toLf(u.record.before) } : {}),
            },
          })),
          orphans: v3.orphans.map(([a, b]) => [tgt.map(a), tgt.map(b)] as [number, number]),
        };
      } finally { opened.free(); }
    } else {
      translation_state = null;
    }
  }
  const rawProtection = raw.paragraph_protection;
  const paragraph_protection = rawProtection && rawProtection.length ? (() => {
    const rawTgtSegs = segmentParagraphs(raw.target);
    const rawTgtUnique = new Map<string, (typeof rawTgtSegs)[number] | null>();
    for (const seg of rawTgtSegs) {
      const rh = sha256Hex(seg.text);
      rawTgtUnique.set(rh, rawTgtUnique.has(rh) ? null : seg);
    }
    const rawSrcToLf = new Map<string, string>();
    const lfSrcOnly = new Set<string>();
    for (const t of [...segmentParagraphs(raw.source).map(p => p.text), ...(raw.alignments ?? []).map(a => a.source.text)]) {
      const rh = sha256Hex(t), lfh = sha256Hex(toLf(t));
      rawSrcToLf.set(rh, lfh);
      if (t.includes('\r')) lfSrcOnly.add(lfh);
    }
    const byIndex = new Map<number, (typeof rawProtection)[number]>();
    for (const e of rawProtection) {
      const atPos = rawTgtSegs[e.target_index];
      let matchedSeg: (typeof rawTgtSegs)[number] | null = null;
      let target_index = e.target_index;
      let target_hash = e.target_hash;
      let origin = e.origin;
      let source_hash = e.source_hash;
      let direction = e.direction;
      if (atPos !== undefined && sha256Hex(atPos.text) === e.target_hash) {
        matchedSeg = atPos;
        target_hash = sha256Hex(toLf(atPos.text));
      } else {
        const relocated = rawTgtUnique.get(e.target_hash) ?? null;
        if (relocated) {
          matchedSeg = relocated;
          target_index = relocated.index;
          target_hash = sha256Hex(toLf(relocated.text));
        } else if (atPos !== undefined) {
          target_hash = sha256Hex(toLf(atPos.text));
          origin = 'manual';
          source_hash = null;
          direction = null;
        } else {
          continue;
        }
      }
      if (source_hash !== null) {
        const seg = matchedSeg;
        const paired = seg && raw.alignments?.find(a => a.target && a.target.start === seg.coreStart && a.target.end === seg.coreEnd);
        if (paired) {
          source_hash = remapVerifiedHash(source_hash, paired.source.text.trim());
        } else {
          source_hash = rawSrcToLf.get(source_hash) ?? (lfSrcOnly.has(source_hash) ? flipHexHash(source_hash) : source_hash);
        }
      }
      const next = { target_index, target_hash, origin, source_hash, direction };
      const prev = byIndex.get(target_index);
      if (!prev || next.origin === 'confirmed') byIndex.set(target_index, next);
    }
    return [...byIndex.values()].sort((a, b) => a.target_index - b.target_index);
  })() : rawProtection;
  const choices = raw.choices.map(c => {
    const cSrc = c.source === raw.source ? src : buildLfMap(c.source);
    let scope = c.scope;
    if (scope.startsWith('{')) {
      try {
        const p = JSON.parse(scope) as { source?: Span; target?: Span | null };
        if (p.source) scope = JSON.stringify({ source: remapSpan(p.source, cSrc.map), target: p.target ? remapSpan(p.target, tgt.map) : p.target ?? null });
      } catch { /* keep original */ }
    }
    return { ...c, source: cSrc.text, source_span: remapSpan(c.source_span, cSrc.map), scope };
  });
  const history = raw.history.map(h => {
    const hSrc = h.source === raw.source ? src : buildLfMap(h.source);
    const hTgt = h.target === raw.target ? tgt : buildLfMap(h.target);
    const idMap = new Map<string, string>();
    const findings = h.report.findings.map(f => {
      const source_span = remapSpan(f.source_span, hSrc.map);
      const id = mentionId(source_span);
      idMap.set(f.id, id);
      return { ...f, id, source_span, target_span: f.target_span ? remapSpan(f.target_span, hTgt.map) : null };
    });
    return {
      ...h, source: hSrc.text, target: hTgt.text, alignments: remapAlignments(h.alignments, hSrc.map, hTgt.map),
      report: { ...h.report, findings },
      ...(h.resolutions ? { resolutions: h.resolutions.map(r => ({ ...r, mention_id: idMap.get(r.mention_id) ?? r.mention_id })) } : {}),
    };
  });
  // Verify original segment hashes before recomputing LF hashes so invalid records are never promoted.
  const segSrcHashes = new Map<string, { map: ScalarMapper; hash: string }>();
  const segments = raw.segments?.map(r => {
    const source_start = scalarOffset(src.map(r.source_start)), source_end = scalarOffset(src.map(r.source_end));
    const target_start = scalarOffset(tgt.map(r.target_start)), target_end = scalarOffset(tgt.map(r.target_end));
    const relS: ScalarMapper = p => src.map(r.source_start + p) - source_start;
    const relT: ScalarMapper = p => tgt.map(r.target_start + p) - target_start;
    const rawSegSrc = raw.source.slice(srcAt.unit(r.source_start), srcAt.unit(r.source_end));
    const rawSegTgt = raw.target.slice(tgtAt.unit(r.target_start), tgtAt.unit(r.target_end));
    const source_hash = remapVerifiedHash(r.source_hash, rawSegSrc);
    const target_hash = remapVerifiedHash(r.target_hash, rawSegTgt);
    if (rawSegSrc.includes('\r') && r.source_hash === sha256Hex(rawSegSrc)) segSrcHashes.set(r.source_hash, { map: relS, hash: source_hash });
    let alignment_input = r.alignment_input;
    if (alignment_input && alignment_input !== 'automatic' && raw.alignments?.length) {
      const within = raw.alignments.filter(a => a.source.start >= r.source_start && a.source.end <= r.source_end
        && (!a.target || (a.target.start >= r.target_start && a.target.end <= r.target_end)));
      const rawLocal = JSON.stringify(within.map(a => ({
        source: { start: a.source.start - r.source_start, end: a.source.end - r.source_start, text: a.source.text },
        target: a.target ? { start: a.target.start - r.target_start, end: a.target.end - r.target_start, text: a.target.text } : null,
      })));
      const lfLocal = JSON.stringify(within.map(a => ({
        source: remapSpan(a.source, p => src.map(p) - source_start),
        target: a.target ? remapSpan(a.target, p => tgt.map(p) - target_start) : null,
      })));
      if (rawLocal !== lfLocal) {
        const lfHash = sha256Hex(lfLocal);
        if (sha256Hex(rawLocal) === alignment_input) alignment_input = lfHash;
        else if (alignment_input === lfHash) alignment_input = flipHexHash(lfHash);
      }
    }
    return {
      ...r, source_start, source_end, target_start, target_end, source_hash, target_hash, alignment_input,
      choices: r.choices.map(c => ({ ...c, source_span: remapSpan(c.source_span, relS) })),
      result: r.result ? {
        ...r.result,
        findings: r.result.findings.map(f => ({
          ...f, source: [scalarOffset(relS(f.source[0])), scalarOffset(relS(f.source[1]))] as [ReturnType<typeof scalarOffset>, ReturnType<typeof scalarOffset>],
          target: f.target ? [scalarOffset(relT(f.target[0])), scalarOffset(relT(f.target[1]))] as [ReturnType<typeof scalarOffset>, ReturnType<typeof scalarOffset>] : null,
        })),
      } : null,
    };
  });
  const segment_choice_history = raw.segment_choice_history?.map(e => {
    const mapped = segSrcHashes.get(e.source_hash);
    return mapped ? { ...e, source_hash: mapped.hash, source_span: remapSpan(e.source_span, mapped.map) } : e;
  });
  // Remap semantic_history (inner issues, suggestions, revisions, ids), semantic_texts, and semantic_decisions.
  const revMap = new Map<string, { rawText: string; lf: LfMap; rev: string }>();
  const rawSrcRev = sha256Hex(raw.source), rawTgtRev = sha256Hex(raw.target);
  const lfSrcRev = sha256Hex(src.text), lfTgtRev = sha256Hex(tgt.text);
  if (raw.source.includes('\r')) revMap.set(rawSrcRev, { rawText: raw.source, lf: src, rev: lfSrcRev });
  if (raw.target.includes('\r')) revMap.set(rawTgtRev, { rawText: raw.target, lf: tgt, rev: lfTgtRev });
  for (const entry of raw.semantic_texts ?? []) {
    if (entry.text.includes('\r') && sha256Hex(entry.text) === entry.revision && !revMap.has(entry.revision)) {
      const lf = buildLfMap(entry.text);
      revMap.set(entry.revision, { rawText: entry.text, lf, rev: sha256Hex(lf.text) });
    }
  }
  const issueIdMap = new Map<string, string>();
  const liveReportKeys = new Set<string>();
  const semantic_history = raw.semantic_history?.map((sh, idx, list) => {
    if (!sh.source.includes('\r') && !sh.target.includes('\r')) return sh;
    const shSrc = sh.source === raw.source ? src : buildLfMap(sh.source);
    const shTgt = sh.target === raw.target ? tgt : buildLfMap(sh.target);
    const shSrcAt = sh.source === raw.source ? srcAt : offsets(sh.source);
    const shTgtAt = sh.target === raw.target ? tgtAt : offsets(sh.target);
    const isLiveSnap = idx === list.length - 1 && sh.source === raw.source && sh.target === raw.target && sh.direction === raw.direction;
    return {
      ...sh, source: shSrc.text, target: shTgt.text,
      segments: sh.segments.map(seg => {
        const source_start = scalarOffset(shSrc.map(seg.source_start)), source_end = scalarOffset(shSrc.map(seg.source_end));
        const target_start = scalarOffset(shTgt.map(seg.target_start)), target_end = scalarOffset(shTgt.map(seg.target_end));
        const relS: ScalarMapper = p => shSrc.map(seg.source_start + p) - source_start;
        const relT: ScalarMapper = p => shTgt.map(seg.target_start + p) - target_start;
        const rawSegS = sh.source.slice(shSrcAt.unit(seg.source_start), shSrcAt.unit(seg.source_end));
        const rawSegT = sh.target.slice(shTgtAt.unit(seg.target_start), shTgtAt.unit(seg.target_end));
        const srcRev = remapVerifiedHash(seg.report.source_revision, rawSegS);
        const tgtRev = remapVerifiedHash(seg.report.target_revision, rawSegT);
        const issues = seg.report.issues.map(issue => {
          const source_span = issue.source_span ? remapSpan(issue.source_span, relS) : null;
          const target_span = issue.target_span ? remapSpan(issue.target_span, relT) : null;
          const suggestion = issue.suggestion
            ? { ...issue.suggestion, target_span: remapSpan(issue.suggestion.target_span, relT), replacement: toLf(issue.suggestion.replacement) }
            : null;
          const oldId = semanticIssueIdSync(issue.category, seg.report.source_revision, seg.report.target_revision, issue.source_span, issue.target_span);
          const id = issue.id === oldId ? semanticIssueIdSync(issue.category, srcRev, tgtRev, source_span, target_span) : issue.id;
          issueIdMap.set(issue.id, id);
          if (isLiveSnap) {
            liveReportKeys.add(decisionOccurrenceKey({
              category: issue.category, source_revision: lfSrcRev, target_revision: lfTgtRev,
              source_span: source_span && { ...source_span, start: scalarOffset(source_span.start + source_start), end: scalarOffset(source_span.end + source_start) },
              target_span: target_span && { ...target_span, start: scalarOffset(target_span.start + target_start), end: scalarOffset(target_span.end + target_start) },
            }));
          }
          return {
            ...issue, id, source_span, target_span, suggestion,
            source_excerpt: source_span === null ? null : excerptOf(source_span.text),
            target_excerpt: target_span === null ? null : excerptOf(target_span.text),
          };
        });
        return { ...seg, source_start, source_end, target_start, target_end, report: { ...seg.report, source_revision: srcRev, target_revision: tgtRev, issues } };
      }),
    };
  });
  const keepOriginalRevs = new Set<string>();
  const rawDecisions = raw.semantic_decisions;
  const semantic_decisions = rawDecisions ? (() => {
    const usedKeys = new Set<string>();
    const plans = rawDecisions.map((d, index) => {
      const sm = revMap.get(d.source_revision), tm = revMap.get(d.target_revision);
      const origKey = decisionOccurrenceKey(d);
      const live = d.source_revision === rawSrcRev && d.target_revision === rawTgtRev;
      const candidate = sm || tm ? {
        ...d,
        issue_id: issueIdMap.get(d.issue_id) ?? d.issue_id,
        source_revision: sm ? sm.rev : d.source_revision,
        target_revision: tm ? tm.rev : d.target_revision,
        source_span: d.source_span && sm ? remapSpan(d.source_span, sm.lf.map) : d.source_span,
        target_span: d.target_span && tm ? remapSpan(d.target_span, tm.lf.map) : d.target_span,
      } : d;
      return { index, orig: d, origKey, candidate, candKey: decisionOccurrenceKey(candidate), changeable: Boolean(sm || tm), live };
    });
    const out: Array<(typeof rawDecisions)[number] | null> = plans.map(() => null);
    // 1) Decisions bound to the live document take priority for the normalized LF occurrence key.
    for (const p of plans.filter(x => x.live)) {
      if (!usedKeys.has(p.candKey)) {
        out[p.index] = p.candidate;
        usedKeys.add(p.candKey);
      } else if (!usedKeys.has(p.origKey)) {
        out[p.index] = p.orig;
        usedKeys.add(p.origKey);
        if (revMap.has(p.orig.source_revision)) keepOriginalRevs.add(p.orig.source_revision);
        if (revMap.has(p.orig.target_revision)) keepOriginalRevs.add(p.orig.target_revision);
      }
    }
    // 2) Historical non-remapped decisions stay intact unless superseded by a live decision on the same LF key
    //    or an accepted/adjusted historical decision collides with an actual live report occurrence (ADR 0019).
    const hijacksLive = (d: (typeof rawDecisions)[number], key: string) =>
      d.decision !== 'ignored' && liveReportKeys.has(key);
    for (const p of plans.filter(x => !x.live && !x.changeable)) {
      if (!usedKeys.has(p.origKey) && !hijacksLive(p.orig, p.origKey)) {
        out[p.index] = p.orig;
        usedKeys.add(p.origKey);
      }
    }
    // 3) Remaining historical decisions remap only when collision-free and non-hijacking, else keep original revision/raw text.
    const histChangeable = plans.filter(x => !x.live && x.changeable);
    const pendingOrigKeys = new Set(histChangeable.map(p => p.origKey));
    for (const p of histChangeable) {
      pendingOrigKeys.delete(p.origKey);
      if (!usedKeys.has(p.candKey) && !pendingOrigKeys.has(p.candKey) && !hijacksLive(p.candidate, p.candKey)) {
        out[p.index] = p.candidate;
        usedKeys.add(p.candKey);
      } else if (!usedKeys.has(p.origKey)) {
        out[p.index] = p.orig;
        usedKeys.add(p.origKey);
        if (revMap.has(p.orig.source_revision)) keepOriginalRevs.add(p.orig.source_revision);
        if (revMap.has(p.orig.target_revision)) keepOriginalRevs.add(p.orig.target_revision);
      }
    }
    return out.filter((d): d is (typeof rawDecisions)[number] => d !== null);
  })() : undefined;
  const rawTexts = raw.semantic_texts;
  const semantic_texts = rawTexts !== undefined ? (() => {
    const seen = new Set<string>();
    const out: { revision: string; text: string }[] = [];
    const push = (entry: { revision: string; text: string }) => {
      if (!seen.has(entry.revision)) { seen.add(entry.revision); out.push(entry); }
    };
    for (const rev of keepOriginalRevs) {
      const info = revMap.get(rev);
      if (info) push({ revision: rev, text: info.rawText });
    }
    for (const entry of rawTexts) {
      const mapped = revMap.get(entry.revision);
      push(mapped ? { revision: mapped.rev, text: mapped.lf.text } : entry);
    }
    return out;
  })() : undefined;
  return {
    value: {
      ...raw, source: src.text, target: tgt.text, alignments: remapAlignments(raw.alignments, src.map, tgt.map), choices, history,
      ...(segments !== undefined ? { segments } : {}),
      ...(segment_choice_history !== undefined ? { segment_choice_history } : {}),
      ...(semantic_decisions !== undefined ? { semantic_decisions } : {}),
      ...(semantic_texts !== undefined ? { semantic_texts } : {}),
      ...(semantic_history !== undefined ? { semantic_history } : {}),
      ...(paragraph_protection !== undefined ? { paragraph_protection } : {}),
      ...(raw.format === WORKFILE_FORMAT_V8 ? { translation_state } : {}),
    },
    sourceEol, targetEol,
  };
}

/** Lets the page answer between two steps that each take a while with a long manuscript. */
const breath = () => new Promise<void>(resolve => { setTimeout(resolve); });

/** Whether a run or one part is being translated. A paused run is not, and `translateInReview` starts a new `docGeneration`. */
const translating = (host: WorkbenchHost): boolean => {
  const { tmPreparing, pairTranslating, run } = host.getState();
  return tmPreparing || pairTranslating !== null
    || (run.kind === 'translate' && (run.phase === 'running' || run.phase === 'waiting'));
};

export async function importFile(
  host: WorkbenchHost,
  file?: ImportFileLike,
  options: { localDraft?: boolean; cachedCanonicalHash?: string | null } = {},
): Promise<ImportOutcome> {
  if (!file) return { status: 'ignored' };
  const attempt = ++host.rt.importAttempt;
  host.rt.columnChangeAttempt += 1;
  const startState = host.getState();
  const curr = startState.error;
  const liveCachedHash = () => (
    typeof options.cachedCanonicalHash === 'string' && sameCanonicalState(host.getState(), startState)
      ? options.cachedCanonicalHash
      : null
  );
  if (
    curr
    && (
      curr.code === 'importInvalid'
      || curr.code === 'importReportExport'
      || curr.code === 'importTermbaseInManuscript'
      || curr.code === 'importTmInManuscript'
      || curr.code?.startsWith('workfile_')
      || curr.code?.startsWith('structured_')
    )
  ) {
    host.setState({ error: null });
  }
  const isPlainText = PLAIN_TEXT_EXT.test(file.name);
  const isStructuredText = STRUCTURED_TEXT_EXT.test(file.name);
  const maxBytes = isPlainText || isStructuredText ? MAX_WORKFILE_BYTES : MAX_V3_WORKFILE_BYTES;
  if (file.size > maxBytes) {
    if (!host.rt.disposed && host.rt.importAttempt === attempt) {
      host.setState({ error: { code: isStructuredText ? 'structured_too_large' : 'workfile_too_large' } });
    }
    return { status: 'error' };
  }
  const mine = host.rt.docGeneration;
  const wasTranslating = translating(host);
  /**
   * Whether the page has gone on without this import while it was waiting. A manuscript that was changed, or whose translation
   * was started or continued, is kept, and that is said.
   */
  const overtaken = () => {
    if (host.rt.disposed || host.rt.importAttempt !== attempt) return true;
    if (
      host.rt.docGeneration === mine
      && (wasTranslating || !translating(host))
      && sameImportOwnerState(host.getState(), startState)
    ) {
      return false;
    }
    host.setState({ notice: 'importChangedDuringRead' });
    return true;
  };
  const confirmIfNeeded = async (): Promise<'overtaken' | boolean> => {
    for (;;) {
      const beforeConfirm = host.getState();
      const needs = await shouldConfirmImportAsync(host, liveCachedHash());
      if (overtaken()) return 'overtaken';
      // Re-evaluate if background review results (reports/semantic/basis) landed
      // while hashing, without aborting the user's import.
      if (sameCanonicalState(host.getState(), beforeConfirm)) return needs;
    }
  };
  let preview: Draft | undefined;
  try {
    const bytes = await file.arrayBuffer();
    if (overtaken()) return { status: 'ignored' };
    const rawTextWithBom = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
    const text = rawTextWithBom.charCodeAt(0) === 0xfeff ? rawTextWithBom.slice(1) : rawTextWithBom;
    if (isPlainText) {
      if (isMarkdownReportExport(text)) {
        host.setState({ error: { code: 'importReportExport' } });
        return { status: 'error' };
      }
      const confirm = await confirmIfNeeded();
      if (confirm === 'overtaken') return { status: 'ignored' };
      if (confirm) return { status: 'needs_confirm_text', pendingText: text };
      replaceWithText(host, text);
      return { status: 'imported' };
    }
    if (isStructuredText) {
      const parsed = await parseStructuredFile(file.name, rawTextWithBom);
      if (overtaken()) return { status: 'ignored' };
      warmupTextKernel();
      const pendingStructured: PendingStructuredImport = {
        ...parsed,
        formatEnvelope: formatEnvelopeOf(parsed.envelope, rawTextWithBom),
        notice: structuredImportNotice(parsed.envelope.kind),
      };
      const confirm = await confirmIfNeeded();
      if (confirm === 'overtaken') return { status: 'ignored' };
      if (confirm) return { status: 'needs_confirm_structured', pendingStructured };
      replaceWithStructured(host, pendingStructured);
      return { status: 'imported' };
    }
    if (JSON_EXT.test(file.name) && bytes.byteLength <= MAX_WORKFILE_BYTES) {
      let rawJson: unknown;
      try {
        rawJson = JSON.parse(text);
      } catch {
        throw Object.assign(new Error('not json'), { code: 'workfile_not_json' });
      }
      const reservedFormat = isReservedWuwaTermJson(rawJson);
      if (reservedFormat !== null) {
        if (/^wuwaterm-result-/iu.test(reservedFormat)) {
          host.setState({ error: { code: 'importReportExport' } });
          return { status: 'error' };
        }
        if (/^wuwaterm-termbase-/iu.test(reservedFormat)) {
          host.setState({ error: { code: 'importTermbaseInManuscript' } });
          return { status: 'error' };
        }
        if (/^wuwaterm-tm-/iu.test(reservedFormat)) {
          host.setState({ error: { code: 'importTmInManuscript' } });
          return { status: 'error' };
        }
      } else {
        const parsed = await parseStructuredJson(rawTextWithBom, file.name);
        if (overtaken()) return { status: 'ignored' };
        warmupTextKernel();
        const pendingStructured: PendingStructuredImport = {
          ...parsed,
          formatEnvelope: formatEnvelopeOf(parsed.envelope, rawTextWithBom),
          notice: structuredImportNotice('json'),
        };
        const confirm = await confirmIfNeeded();
        if (confirm === 'overtaken') return { status: 'ignored' };
        if (confirm) return { status: 'needs_confirm_structured', pendingStructured };
        replaceWithStructured(host, pendingStructured);
        return { status: 'imported' };
      }
    }
    let parsedWorkfile: ParsedWorkfile;
    try {
      parsedWorkfile = parseWorkfile(text);
    } catch (cause) {
      if ((cause as { code?: unknown } | null)?.code === 'workfile_unsupported_format'
        && /^\s*\{\s*"format"\s*:\s*"wuwaterm-result-v2"/u.test(text.slice(0, 256))) {
        host.setState({ error: { code: 'importReportExport' } });
        return { status: 'error' };
      }
      throw cause;
    }
    const { value, sourceEol, targetEol } = normalizeWorkfileToLf(parsedWorkfile);
    const nextDraft: Draft = { source: value.source, target: value.target, direction: value.direction, alignments: value.alignments };
    preview = nextDraft;
    const nextChoices = value.choices;
    const nextReports: Snapshot[] = value.history.map((s: Draft & { direction: 'en' | 'zh'; report: Report; resolutions?: Resolution[] }) => ({
      ...s, resolutions: s.resolutions ?? null, trusted: false,
    }));
    const withSemantic = value.format === WORKFILE_FORMAT_V2 || value.format === WORKFILE_FORMAT_V3 || value.format === WORKFILE_FORMAT_V4
      || value.format === WORKFILE_FORMAT_V5 || value.format === WORKFILE_FORMAT_V6 || value.format === WORKFILE_FORMAT_V7
      || value.format === WORKFILE_FORMAT_V8;
    await breath();
    if (overtaken()) return { status: 'ignored' };
    const hasV7Fields = value.format === WORKFILE_FORMAT_V7 || value.format === WORKFILE_FORMAT_V8;
    const hasV6Fields = value.format === WORKFILE_FORMAT_V6 || hasV7Fields;
    // v6 and later: restore the skeleton only when it reproduces exactly; a damaged one costs the skeleton, never the translation.
    let structuredFormat: import('./workbench-model.ts').PendingWorkfile['structuredFormat'] = null;
    let formatEnvelope: import('./workbench-model.ts').FormatEnvelopeV6 | null = null;
    let v6Notice: string | null = null;
    if (hasV6Fields) {
      const restored = await restoreFormatEnvelope(value.format_envelope ?? null);
      if (overtaken()) return { status: 'ignored' };
      if (restored.status === 'restored') {
        structuredFormat = restored.structured;
        formatEnvelope = restored.envelope;
        warmupTextKernel();
      } else if (restored.status === 'kernel_unavailable') {
        // Keep the verified v6 envelope intact so saving never destroys it while the local kernel is unavailable.
        structuredFormat = null;
        formatEnvelope = restored.envelope;
        v6Notice = 'manuscriptSkeletonKernelUnavailable';
      } else if (restored.status === 'rejected') {
        v6Notice = 'manuscriptSkeletonRejected';
      }
    }
    // Review and legacy protection both consult the session. A retained but
    // unavailable skeleton is for saving only until it can be verified.
    const verifiedEnvelope = structuredFormat ? formatEnvelope : null;
    const stateRead = readTranslationState(nextDraft, value.translation_state, verifiedEnvelope);
    const stateNotice = value.format === WORKFILE_FORMAT_V8 && !stateRead ? 'manuscriptStateUnreadable' : null;
    const nextSemantic: SemanticState = {
      ...(withSemantic ? await semanticFromWorkfile(value, nextDraft) : emptySemantic() as SemanticState),
      long: longFromWorkfile(value, nextDraft),
    };
    openProtection(nextDraft, hasV6Fields ? value.paragraph_protection ?? [] : [],
      stateRead ? (value.translation_state as { version: number }).version : null, nextSemantic.long, verifiedEnvelope);
    // v7 and v8: restore entity_profiles verbatim (never through anchor projection); v1–v6 reset to [].
    const entityProfiles: EntityProfile[] = hasV7Fields
      ? (value.entity_profiles ?? []).map(profile => ({
          name: profile.name,
          rendering: profile.rendering,
          pronoun: profile.pronoun,
          address: profile.address,
        }))
      : [];
    await breath();
    if (overtaken()) return { status: 'ignored' };
    // Recovery never establishes an imported-file baseline.
    const opened = options.localDraft ? null : saveSnapshot({ draft: nextDraft, choices: nextChoices,
      reports: nextReports, semantic: nextSemantic, basis: null, formatEnvelope, entityProfiles });
    const importedBody = opened?.capExceeded ? null : await canonicalDigestAsync(opened?.canonical);
    if (overtaken()) return { status: 'ignored' };
    const pendingWorkfile: PendingWorkfile = {
      draft: nextDraft,
      choices: nextChoices,
      reports: nextReports,
      semantic: nextSemantic,
      importedBody,
      structuredFormat,
      formatEnvelope,
      entityProfiles,
      notice: stateNotice ?? v6Notice,
      sourceEol,
      targetEol,
      ...(options.localDraft ? { fromLocalDraft: true } : {}),
    };
    const confirm = await confirmIfNeeded();
    if (confirm === 'overtaken') return { status: 'ignored' };
    if (confirm) {
      pendingWorkfile.manuscript = saveManuscript(nextDraft);
      releaseSession(nextDraft);
      preview = undefined;
      return { status: 'needs_confirm_workfile', pendingWorkfile };
    }
    replaceWithWorkfile(host, pendingWorkfile);
    preview = undefined;
    return { status: 'imported' };
  } catch (cause) {
    if (!host.rt.disposed && host.rt.importAttempt === attempt && host.rt.docGeneration === mine && sameImportOwnerState(host.getState(), startState)) {
      host.setState({ error: errorFrom(cause, 'importInvalid') });
    }
    return { status: 'error' };
  } finally {
    if (preview) releaseSession(preview);
  }
}

/** The notice of a save, with a second one when the file has no room for all check results. */
const saveNotice = (notice: string, { checks_left_out }: { checks_left_out?: true }): string => (
  checks_left_out ? `${notice}+someChecks` : notice);

export function saveWorkfile(host: WorkbenchHost, options: {
  resolveConflicts?: boolean;
  download?: (filename: string, content: string, mimeType: string) => void;
  cachedCanonicalHash?: string | null;
  asyncDigest?: boolean;
} = {}): ExportArtifact | null {
  const state = host.getState();
  const { draft, reports, basis, formatEnvelope, entityProfiles } = state;
  let cleaned = options.resolveConflicts ? sanitizeDuplicateChoices({
    source: draft.source,
    direction: directionOf(draft),
    choices: state.choices,
    semantic_decisions: state.semantic.decisions,
    segments: state.semantic.long.records,
  }) : null;
  if (cleaned?.dropped === 0) cleaned = null;
  const choices = cleaned ? cleaned.choices : state.choices;
  const semantic: SemanticState = cleaned ? {
    ...state.semantic,
    decisions: cleaned.semantic_decisions,
    long: { ...state.semantic.long, records: cleaned.segments },
  } : state.semantic;

  // Validate and hand off the file before touching decisions, undo history
  // or a running check. The browser cannot confirm a write to disk.
  let file: ExportArtifact;
  let notice: string;
  try {
    const body = manuscriptBody(draft, choices, reports, semantic, basis, { formatEnvelope, entityProfiles });
    file = { filename: 'wuwaterm-manuscript.json', content: serializeWorkfile(body, { fromEditor: true }), mimeType: 'application/json' };
    notice = saveNotice(cleaned ? 'resolvedConflictsSaved' : 'saved', body);
    options.download?.(file.filename, file.content, file.mimeType);
  } catch (cause) {
    const error = errorFrom(cause, 'saveFailed');
    host.setState({
      error: cleaned || error?.code === 'workfile_duplicate_choices' ? { ...error, saveConflict: true } : error,
      notice: null,
    });
    return null;
  }

  const digestSeq = ++host.rt.saveDigestSeq;
  const reusedDigest = !cleaned && options.cachedCanonicalHash?.length === 64
    ? options.cachedCanonicalHash
    : null;
  const deferDigest = reusedDigest === null && options.asyncDigest === true;
  const saved = {
    ...(deferDigest ? {} : { downloadedCanonical: reusedDigest ?? canonicalDigest(file.content) }),
    error: null,
    notice,
  };
  if (cleaned) {
    const { history } = host.pushUndo({ choices: state.choices, imported: state.imported, semantic: state.semantic });
    host.rt.docAbort?.abort();
    host.rt.docAbort = null;
    host.rt.docGeneration += 1;
    host.setState({
      ...saved, history, choices, semantic,
      phase: 'idle', translating: false, inFlight: false, generation: host.rt.docGeneration,
      imported: state.imported.filter(c => choices.includes(c)),
    });
  } else {
    host.endTyping();
    host.setState(saved);
  }
  const written = host.getState();
  const matches = saveMarker(written);
  if (!deferDigest) rememberSave(written, 'download', written.downloadedCanonical, matches);
  if (deferDigest) {
    const epoch = host.rt.documentEpoch;
    void canonicalDigestAsync(file.content).then(digest => {
      if (!host.rt.disposed && host.rt.documentEpoch === epoch && host.rt.saveDigestSeq === digestSeq) {
        rememberSave(written, 'download', digest, matches);
        host.setState({ downloadedCanonical: digest });
      }
    });
  }
  return file;
}

export function exportProseTxt(host: WorkbenchHost): ExportArtifact {
  const { draft: { source, target }, sourceEol, targetEol } = host.getState();
  const eol = sourceEol === '\r\n' || targetEol === '\r\n' ? '\r\n' : '\n';
  const content = applyEol(target ? `${source}\n\n---\n\n${target}` : source, eol);
  host.setState({ notice: 'exportProseTxt' });
  return { filename: 'wuwaterm-prose.txt', content, mimeType: 'text/plain;charset=utf-8' };
}

export function exportTxt(host: WorkbenchHost): ExportArtifact {
  const { draft: { target }, targetEol } = host.getState();
  host.setState({ notice: 'exportTxt' });
  return { filename: 'wuwaterm-translation.txt', content: applyEol(target, targetEol), mimeType: 'text/plain;charset=utf-8' };
}

export async function exportStructured(
  host: WorkbenchHost,
  options: { bilingual?: boolean } = {},
): Promise<ExportArtifact | null> {
  const { structuredFormat, draft } = host.getState();
  if (!structuredFormat) return null;
  const mineGen = host.rt.docGeneration;
  const mineEpoch = host.rt.documentEpoch;
  try {
    const result = await exportStructuredDocument(structuredFormat, draft.target, {
      sourceText: draft.source,
      alignments: query(host.session, { op: 'slots' }),
      bilingual: options.bilingual === true,
    });
    const live = host.getState();
    if (
      host.rt.disposed
      || host.rt.docGeneration !== mineGen
      || host.rt.documentEpoch !== mineEpoch
      || live.draft !== draft
      || live.structuredFormat !== structuredFormat
    ) {
      return null;
    }
    host.setState({
      error: null,
      notice: options.bilingual === true ? 'exportStructuredBilingual' : 'exportStructured',
    });
    return {
      filename: result.filename,
      content: result.content,
      mimeType: result.mimeType,
    };
  } catch (cause) {
    const live = host.getState();
    if (
      !host.rt.disposed
      && host.rt.docGeneration === mineGen
      && host.rt.documentEpoch === mineEpoch
      && live.structuredFormat === structuredFormat
    ) {
      host.setState({
        error: errorFrom(cause, 'structured_export_alignment_mismatch'),
        notice: null,
      });
    }
    return null;
  }
}

export type RunSubtitleQaOptions = {
  preset?: SrtQaPreset;
  thresholds?: SrtQaThresholdOverrides | null;
  reportUntranslated?: boolean;
  signal?: AbortSignal;
};

export async function runSubtitleQa(
  host: WorkbenchHost,
  options: RunSubtitleQaOptions = {},
): Promise<SrtQaData | null> {
  const state = host.getState();
  const { structuredFormat, draft } = state;
  if (!structuredFormat || structuredFormat.kind !== 'srt') {
    host.rt.subtitleQaAbort?.abort();
    host.rt.subtitleQaAbort = null;
    host.rt.subtitleQaSeq += 1;
    if (state.subtitleQa.phase !== 'idle' || state.subtitleQa.data !== null || state.subtitleQa.errorCode !== null) {
      host.setState({ subtitleQa: emptySubtitleQa() });
    }
    return null;
  }
  if (host.rt.disposed || options.signal?.aborted) return null;

  host.rt.subtitleQaAbort?.abort();
  const abort = new AbortController();
  host.rt.subtitleQaAbort = abort;
  const seq = ++host.rt.subtitleQaSeq;
  const onExternalAbort = () => abort.abort();
  options.signal?.addEventListener('abort', onExternalAbort, { once: true });

  const startEffectivePreset = effectiveSubtitleQaPreset(state);
  const preset = options.preset ?? startEffectivePreset;
  const mineEpoch = host.rt.documentEpoch;
  const mineSourceRev = state.sourceRevision;
  const mineTargetRev = state.targetRevision;
  host.setState({
    subtitleQa: {
      ...emptySubtitleQa(),
      phase: 'running',
      preset,
      structuredFormat,
      documentEpoch: mineEpoch,
      sourceRevision: mineSourceRev,
      targetRevision: mineTargetRev,
      draft,
    },
  });

  const isQaStillCurrent = (): boolean => {
    const live = host.getState();
    return !host.rt.disposed
      && !abort.signal.aborted
      && host.rt.subtitleQaSeq === seq
      && host.rt.documentEpoch === mineEpoch
      && live.structuredFormat === structuredFormat
      && live.draft === draft
      && effectiveSubtitleQaPreset(live) === startEffectivePreset;
  };

  try {
    const data = await runSubtitleQaDocument(structuredFormat, draft.target, {
      sourceText: draft.source,
      alignments: query(host.session, { op: 'slots' }),
      preset,
      ...(options.thresholds !== undefined ? { thresholds: options.thresholds } : {}),
      ...(options.reportUntranslated !== undefined ? { reportUntranslated: options.reportUntranslated } : {}),
      signal: abort.signal,
    });
    if (!isQaStillCurrent()) {
      return null;
    }
    host.setState({
      subtitleQa: {
        phase: 'ready',
        preset,
        data,
        errorCode: null,
        documentEpoch: mineEpoch,
        sourceRevision: mineSourceRev,
        targetRevision: mineTargetRev,
        draft,
        structuredFormat,
      },
    });
    return data;
  } catch (cause) {
    if (!isQaStillCurrent()) {
      return null;
    }
    const parsedError = errorFrom(cause, 'structured_kernel_unavailable');
    host.setState({
      subtitleQa: {
        phase: 'error',
        preset,
        data: null,
        errorCode: parsedError?.code ?? 'structured_kernel_unavailable',
        documentEpoch: mineEpoch,
        sourceRevision: mineSourceRev,
        targetRevision: mineTargetRev,
        draft,
        structuredFormat,
      },
    });
    return null;
  } finally {
    options.signal?.removeEventListener('abort', onExternalAbort);
    if (host.rt.subtitleQaAbort === abort) {
      host.rt.subtitleQaAbort = null;
    }
  }
}

export type ExportProofsheetControllerOptions = {
  delimiter?: ProofsheetDelimiter;
  includeBom?: boolean;
  eol?: '\r\n' | '\n';
  headerLocale?: ProofsheetHeaderLocale;
  neutralizeFormulas?: boolean;
  qaPreset?: SrtQaPreset | null;
  qaThresholds?: SrtQaThresholdOverrides | null;
  consistencyScan?: ConsistencyScanResult | null;
  layer1?: readonly StructureView[] | null;
  /** When true or when `notesStamp` no longer matches live state, drop stale consistency notes and recompute Layer 1 views for the live draft. */
  notesStale?: boolean;
  notesStamp?: SegmentRowSnapshotStamp | null;
  segmentNotes?: Readonly<Record<number, string>> | null;
  lang?: UiLanguage;
  signal?: AbortSignal;
};

export async function exportProofsheet(
  host: WorkbenchHost,
  options: ExportProofsheetControllerOptions = {},
): Promise<ExportArtifact | null> {
  const state = host.getState();
  const { structuredFormat, draft } = state;
  if (!structuredFormat || host.rt.disposed || options.signal?.aborted) return null;

  host.rt.proofsheetExportAbort?.abort();
  const abort = new AbortController();
  host.rt.proofsheetExportAbort = abort;
  const seq = ++host.rt.proofsheetExportSeq;
  const onExternalAbort = () => abort.abort();
  options.signal?.addEventListener('abort', onExternalAbort, { once: true });

  const mineGen = host.rt.docGeneration;
  const mineEpoch = host.rt.documentEpoch;
  const lang = options.lang ?? state.lang;
  const delimiter: ProofsheetDelimiter = options.delimiter ?? ',';
  const includeBom = options.includeBom ?? (delimiter === ',');
  const headerLocale: ProofsheetHeaderLocale = options.headerLocale ?? (lang === 'zh' ? 'zh' : 'en');
  const neutralizeFormulas = options.neutralizeFormulas ?? true;
  const deferredNotesStale = options.notesStale === true
    || (options.notesStamp !== undefined && options.notesStamp !== null && !isSegmentRowSnapshotCurrent(state, options.notesStamp));
  const segmentNotes = options.segmentNotes !== undefined
    ? options.segmentNotes
    : buildProofsheetSegmentNotes({
        slotCount: structuredFormat.slotCount,
        consistencyScan: deferredNotesStale ? null : options.consistencyScan,
        layer1: deferredNotesStale || !options.layer1 ? structureViews(draft, state.structure) : options.layer1,
        lang,
      });
  const startEffectivePreset = effectiveSubtitleQaPreset(state);
  const usedPreset = structuredFormat.kind === 'srt' && options.qaPreset !== null
    ? (options.qaPreset ?? startEffectivePreset)
    : null;
  const qaConfig = usedPreset !== null
    ? {
        preset: usedPreset,
        ...(options.qaThresholds !== undefined ? { thresholds: options.qaThresholds } : {}),
      }
    : undefined;

  const isExportStillCurrent = (): boolean => {
    const live = host.getState();
    if (
      host.rt.disposed
      || abort.signal.aborted
      || options.signal?.aborted
      || host.rt.proofsheetExportSeq !== seq
      || host.rt.docGeneration !== mineGen
      || host.rt.documentEpoch !== mineEpoch
      || live.draft !== draft
      || live.structuredFormat !== structuredFormat
    ) {
      return false;
    }
    if (usedPreset !== null && effectiveSubtitleQaPreset(live) !== startEffectivePreset) {
      return false;
    }
    return true;
  };

  try {
    const result = await exportProofsheetDocument(structuredFormat, draft.target, {
      sourceText: draft.source,
      alignments: query(host.session, { op: 'slots' }),
      segmentNotes,
      delimiter,
      includeBom,
      ...(options.eol !== undefined ? { eol: options.eol } : {}),
      headerLocale,
      neutralizeFormulas,
      ...(qaConfig !== undefined ? { qaConfig } : {}),
      signal: abort.signal,
    });
    if (!isExportStillCurrent()) {
      return null;
    }
    host.setState({
      error: null,
      notice: delimiter === '\t' ? 'exportProofsheetTsv' : 'exportProofsheetCsv',
    });
    return {
      filename: result.filename,
      content: result.content,
      mimeType: result.mimeType,
    };
  } catch (cause) {
    if (isExportStillCurrent()) {
      host.setState({
        error: errorFrom(cause, 'structured_export_alignment_mismatch'),
        notice: null,
      });
    }
    return null;
  } finally {
    options.signal?.removeEventListener('abort', onExternalAbort);
    if (host.rt.proofsheetExportAbort === abort) {
      host.rt.proofsheetExportAbort = null;
    }
  }
}

function longResultsCurrent(host: WorkbenchHost): boolean {
  const { draft, semantic } = host.getState();
  const ctx = host.longCtx();
  const { long, items } = segmentInputs(draft);
  return long && items.length > 0 && items.every((item, i) => item.pair.status === 'ready'
    && recordView(semantic.long, i, ctx)?.state === 'current');
}

export function exportResult(host: WorkbenchHost): ExportArtifact {
  const { draft, choices, reports, semantic, basis } = host.getState();
  const { latest, submitted, reconciled, current } = reviewSelection(host.getState());
  const previous = reports.at(-2) ?? null;
  const comparison = latest && previous ? compareReports(previous, latest) : null;
  const strip = (items: { label: string; reason: string }[]) => items.map(({ label, reason }) => ({ label, reason }));
  const long = isLong(draft);
  const resultCurrent = long ? longResultsCurrent(host) : current;
  const content = JSON.stringify({
    format: 'wuwaterm-result-v2',
    ...submitted,
    direction: directionOf(draft),
    status: resultCurrent ? 'current_terminology_check' : 'requires_recheck',
    sentence_meaning_evaluated: false,
    report: latest && !long ? cleanSnapshot(latest) : null,
    report_is_current: resultCurrent,
    choices: choices.map((choice, i) => ({ ...choice, status: reconciled[i].status, reason: reconciled[i].reason })),
    changes: current && comparison ? {
      new: strip(comparison.new), resolved: strip(comparison.resolved),
      pending: strip(comparison.pending), incomparable: strip(comparison.incomparable),
    } : null,
    verified_stamp: { valid: false },
    ...semanticExport(draft, semantic, basis, host.reviewFeatures()).result,
  }, null, 2);
  host.setState({ notice: resultCurrent ? 'exportCurrent' : 'exportStale' });
  return { filename: 'wuwaterm-result.json', content, mimeType: 'application/json' };
}

export function exportMarkdown(host: WorkbenchHost, lang: UiLanguage = host.getState().lang): ExportArtifact {
  const { draft, choices, reports, semantic, basis } = host.getState();
  const { latest, reconciled, current } = reviewSelection(host.getState());
  const previous = reports.at(-2) ?? null;
  const comparison = latest && previous ? compareReports(previous, latest) : null;
  const long = isLong(draft);
  const parts = semanticExport(draft, semantic, basis, host.reviewFeatures());
  const currency: MarkdownCurrency = long
    ? (!parts.segmentTerms?.length ? 'none' : longResultsCurrent(host) ? 'current' : 'stale')
    : !latest ? 'none' : current ? 'current' : latest.trusted ? 'stale' : 'imported';
  const strip = (snapshot: Snapshot) => ({
    source: snapshot.source, target: snapshot.target, direction: snapshot.direction,
    report: snapshot.report, resolutions: snapshot.resolutions,
  });
  const content = renderMarkdownReport({
    draft: { source: draft.source, target: draft.target, direction: directionOf(draft) },
    latest: latest && !long ? strip(latest) : null,
    previous: previous && !long ? strip(previous) : null,
    currency,
    choices,
    reconciled,
    comparison: long ? null : comparison,
    semantic: parts.markdown,
    segmentTerms: parts.segmentTerms,
  }, lang);
  host.setState({ notice: 'exportMarkdown' });
  return { filename: 'wuwaterm-report.md', content, mimeType: 'text/markdown;charset=utf-8' };
}
