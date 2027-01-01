// Workfile import, save, conflict resolution, and TXT/JSON/Markdown export
// operations for WorkbenchController. Zero React imports.
import { sha256 } from '@noble/hashes/sha2.js';
import { bytesToHex } from '@noble/hashes/utils.js';
import type { ConsistencyScanResult } from './consistency-lqa.ts';
import { closeFile, documentOf, readTranslationState, releaseDocument } from './draft-ownership.ts';
import { bisectRight, offsets } from './ownership.ts';
import { decodeState, encodeState } from './ownership-state.ts';
import { isLong, longFromWorkfile, recordView, segmentInputs } from './long-review.ts';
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
  canonicalOf,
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
  const { draft, choices, reports, semantic, basis, importedCanonical, downloadedCanonical, formatEnvelope, entityProfiles } = host.getState();
  const holdsWork = workPresent(draft, choices, reports, semantic, formatEnvelope, entityProfiles);
  if (importedCanonical === null) return { done: true as const, needsConfirm: holdsWork || downloadedCanonical !== null };
  const judge = (canonical: string | null) => leaveGuardActive({
    view: manuscriptSaveView({ holdsWork, canonical, importedCanonical, downloadedCanonical }),
  });
  if (cachedCanonicalHash?.length === 64) return { done: true as const, needsConfirm: judge(cachedCanonicalHash) };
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
type LfMap = { text: string; eol: LineEnding; map: (scalar: number) => number };

function buildLfMap(raw: string): LfMap {
  const eol = detectEol(raw);
  if (!raw.includes('\r')) return { text: raw, eol, map: s => s };
  const at = offsets(raw);
  const dropped: number[] = [];
  for (let i = raw.indexOf('\r\n'); i >= 0; i = raw.indexOf('\r\n', i + 2)) dropped.push(at.point(i));
  return { text: toLf(raw), eol, map: s => s - bisectRight(dropped, s - 1) };
}

const remapSpan = (span: Span, lf: LfMap): Span => ({ start: scalarOffset(lf.map(span.start)), end: scalarOffset(lf.map(span.end)), text: toLf(span.text) });
const remapAlignments = (items: Alignment[] | null, src: LfMap, tgt: LfMap): Alignment[] | null =>
  items ? items.map(a => ({ source: remapSpan(a.source, src), target: a.target ? remapSpan(a.target, tgt) : null })) : null;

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
  const sourceEol = src.eol, targetEol = raw.target ? tgt.eol : src.eol;
  let translation_state = raw.translation_state;
  if (raw.format === WORKFILE_FORMAT_V8 && raw.translation_state) {
    const opened = decodeState(raw.translation_state, raw.source, raw.target);
    if (opened) {
      try {
        const v3 = encodeState(opened, false);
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
    }
  }
  const choices = raw.choices.map(c => {
    const cSrc = c.source === raw.source ? src : buildLfMap(c.source);
    let scope = c.scope;
    if (scope.startsWith('{')) {
      try {
        const p = JSON.parse(scope) as { source?: Span; target?: Span | null };
        if (p.source) scope = JSON.stringify({ source: remapSpan(p.source, cSrc), target: p.target ? remapSpan(p.target, tgt) : p.target ?? null });
      } catch { /* keep original */ }
    }
    return { ...c, source: cSrc.text, source_span: remapSpan(c.source_span, cSrc), scope };
  });
  const history = raw.history.map(h => {
    const hSrc = h.source === raw.source ? src : buildLfMap(h.source);
    const hTgt = h.target === raw.target ? tgt : buildLfMap(h.target);
    const idMap = new Map<string, string>();
    const findings = h.report.findings.map(f => {
      const source_span = remapSpan(f.source_span, hSrc);
      const id = mentionId(source_span);
      idMap.set(f.id, id);
      return { ...f, id, source_span, target_span: f.target_span ? remapSpan(f.target_span, hTgt) : null };
    });
    return {
      ...h, source: hSrc.text, target: hTgt.text, alignments: remapAlignments(h.alignments, hSrc, hTgt),
      report: { ...h.report, findings },
      ...(h.resolutions ? { resolutions: h.resolutions.map(r => ({ ...r, mention_id: idMap.get(r.mention_id) ?? r.mention_id })) } : {}),
    };
  });
  const segments = raw.segments?.map(r => {
    const source_start = scalarOffset(src.map(r.source_start)), source_end = scalarOffset(src.map(r.source_end));
    const target_start = scalarOffset(tgt.map(r.target_start)), target_end = scalarOffset(tgt.map(r.target_end));
    const relS = (p: number) => src.map(r.source_start + p) - source_start;
    const relT = (p: number) => tgt.map(r.target_start + p) - target_start;
    return {
      ...r, source_start, source_end, target_start, target_end,
      choices: r.choices.map(c => ({
        ...c, source_span: { start: scalarOffset(relS(c.source_span.start)), end: scalarOffset(relS(c.source_span.end)), text: toLf(c.source_span.text) },
      })),
      result: r.result ? {
        ...r.result,
        findings: r.result.findings.map(f => ({
          ...f, source: [scalarOffset(relS(f.source[0])), scalarOffset(relS(f.source[1]))] as [ReturnType<typeof scalarOffset>, ReturnType<typeof scalarOffset>],
          target: f.target ? [scalarOffset(relT(f.target[0])), scalarOffset(relT(f.target[1]))] as [ReturnType<typeof scalarOffset>, ReturnType<typeof scalarOffset>] : null,
        })),
      } : null,
    };
  });
  const semantic_history = raw.semantic_history?.map(sh => (
    sh.source === raw.source && sh.target === raw.target
      ? {
          ...sh, source: src.text, target: tgt.text,
          segments: sh.segments.map(seg => ({
            ...seg, source_start: scalarOffset(src.map(seg.source_start)), source_end: scalarOffset(src.map(seg.source_end)),
            target_start: scalarOffset(tgt.map(seg.target_start)), target_end: scalarOffset(tgt.map(seg.target_end)),
          })),
        }
      : sh
  ));
  return {
    value: {
      ...raw, source: src.text, target: tgt.text, alignments: remapAlignments(raw.alignments, src, tgt), choices, history,
      ...(segments !== undefined ? { segments } : {}),
      ...(semantic_history !== undefined ? { semantic_history } : {}),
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
    // v8 says who translated what; a state that does not fit the texts leaves the draft to be read from them.
    const stateNotice = value.format === WORKFILE_FORMAT_V8 && !readTranslationState(nextDraft, value.translation_state)
      ? 'manuscriptStateUnreadable' : null;
    const nextChoices = value.choices;
    const nextReports: Snapshot[] = value.history.map((s: Draft & { direction: 'en' | 'zh'; report: Report; resolutions?: Resolution[] }) => ({
      ...s, resolutions: s.resolutions ?? null, trusted: false,
    }));
    const withSemantic = value.format === WORKFILE_FORMAT_V2 || value.format === WORKFILE_FORMAT_V3 || value.format === WORKFILE_FORMAT_V4
      || value.format === WORKFILE_FORMAT_V5 || value.format === WORKFILE_FORMAT_V6 || value.format === WORKFILE_FORMAT_V7
      || value.format === WORKFILE_FORMAT_V8;
    await breath();
    if (overtaken()) return { status: 'ignored' };
    const nextSemantic: SemanticState = {
      ...(withSemantic ? await semanticFromWorkfile(value, nextDraft) : emptySemantic() as SemanticState),
      long: longFromWorkfile(value, nextDraft),
    };
    const hasV7Fields = value.format === WORKFILE_FORMAT_V7 || value.format === WORKFILE_FORMAT_V8;
    const hasV6Fields = value.format === WORKFILE_FORMAT_V6 || hasV7Fields;
    // v6 and later: restore the skeleton only when it reproduces exactly; a damaged one costs the skeleton, never the translation.
    let structuredFormat: import('./workbench-model.ts').PendingWorkfile['structuredFormat'] = null;
    let formatEnvelope: import('./workbench-model.ts').FormatEnvelopeV6 | null = null;
    let v6Notice: string | null = null;
    if (hasV6Fields) {
      const restored = await restoreFormatEnvelope(value.format_envelope ?? null);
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
    openProtection(nextDraft, hasV6Fields ? value.paragraph_protection ?? [] : [],
      value.format === WORKFILE_FORMAT_V8 && !stateNotice ? (value.translation_state as { version: number }).version : null,
      nextSemantic.long);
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
    const importedBody = options.localDraft ? null
      : await canonicalDigestAsync(canonicalOf(nextDraft, nextChoices, nextReports, nextSemantic, null, { formatEnvelope, entityProfiles }));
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
      closeFile(nextDraft, []);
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
    if (preview) releaseDocument(preview);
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
    const { history } = host.pushUndo();
    host.rt.docAbort?.abort();
    host.rt.docAbort = null;
    host.rt.docGeneration += 1;
    host.setState({
      ...saved, history, choices, semantic,
      phase: 'idle', translating: false, inFlight: false, generation: host.rt.docGeneration,
      imported: state.imported.filter(c => choices.includes(c)),
    });
  } else {
    host.rt.activeTypingTx = null;
    host.setState(saved);
  }
  if (deferDigest) {
    const epoch = host.rt.documentEpoch;
    void canonicalDigestAsync(file.content).then(digest => {
      if (!host.rt.disposed && host.rt.documentEpoch === epoch && host.rt.saveDigestSeq === digestSeq) {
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
      alignments: documentOf(draft).query({ op: 'slots' }),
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
      alignments: documentOf(draft).query({ op: 'slots' }),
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
      alignments: documentOf(draft).query({ op: 'slots' }),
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
