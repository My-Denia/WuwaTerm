// Workfile import, save, conflict resolution, and TXT/JSON/Markdown export
// operations for WorkbenchController. Zero React imports.
import type { ConsistencyScanResult } from './consistency-lqa.ts';
import { readTranslationState } from './draft-ownership.ts';
import { longFromWorkfile, recordView, segmentInputs } from './long-review.ts';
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
  compareReports,
  leaveGuardActive,
  manuscriptSaveView,
  parseWorkfile,
  reconcileChoices,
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
import { formatEnvelopeOf, restoreFormatEnvelope, restoreParagraphProtection } from './workbench-protection.ts';
import type { EntityProfile } from './entity-profiles.ts';
import type {
  CompatibleCopyTarget, Draft, ExportArtifact, ImportFileLike, ImportOutcome, PendingStructuredImport, PendingWorkfile,
  Report, Resolution, SemanticState, Snapshot,
} from './workbench-model.ts';
import { semanticExport, semanticFromWorkfile } from './workbench-persistence.ts';
import {
  canonicalOf,
  cleanSnapshot,
  effectiveSubtitleQaPreset,
  emptySubtitleQa,
  errorFrom,
  manuscriptBody,
  snapshotMatchesDocument,
  workPresent,
  type WorkbenchHost,
} from './workbench-store.ts';
import {
  isSegmentRowSnapshotCurrent,
  type SegmentRowSnapshotStamp,
} from './workbench-segment-filter.ts';
import { directionOf } from './direction.js';

export function shouldConfirmImport(host: WorkbenchHost): boolean {
  const { draft, choices, reports, semantic, basis, importedCanonical, downloadedCanonical, formatEnvelope, paragraphProtection, entityProfiles } = host.getState();
  const canonical = canonicalOf(draft, choices, reports, semantic, basis, workfileExtras(formatEnvelope, paragraphProtection, entityProfiles));
  const holdsWork = workPresent(draft, choices, reports, semantic, paragraphProtection, formatEnvelope, entityProfiles);
  const saveView = manuscriptSaveView({ holdsWork, canonical, importedCanonical, downloadedCanonical });
  return leaveGuardActive({ view: saveView });
}

/** The v6/v7 fields the canonical payload carries; manuscriptBody anchors protection and trims profiles. */
function workfileExtras(
  formatEnvelope: import('./workbench-model.ts').FormatEnvelopeV6 | null,
  paragraphProtection: readonly import('./workbench-model.ts').ParagraphProtectionEntry[],
  entityProfiles: readonly EntityProfile[],
) {
  return { formatEnvelope, paragraphProtection, entityProfiles };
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

export async function importFile(host: WorkbenchHost, file?: ImportFileLike): Promise<ImportOutcome> {
  if (!file) return { status: 'ignored' };
  const attempt = ++host.rt.importAttempt;
  host.rt.columnChangeAttempt += 1;
  const curr = host.getState().error;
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
  try {
    const bytes = await file.arrayBuffer();
    if (host.rt.disposed || host.rt.importAttempt !== attempt) return { status: 'ignored' };
    if (host.rt.docGeneration !== mine) {
      host.setState({ notice: 'importChangedDuringRead' });
      return { status: 'ignored' };
    }
    const rawTextWithBom = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
    const text = rawTextWithBom.charCodeAt(0) === 0xfeff ? rawTextWithBom.slice(1) : rawTextWithBom;
    if (isPlainText) {
      if (isMarkdownReportExport(text)) {
        host.setState({ error: { code: 'importReportExport' } });
        return { status: 'error' };
      }
      if (shouldConfirmImport(host)) {
        return { status: 'needs_confirm_text', pendingText: text };
      }
      replaceWithText(host, text);
      return { status: 'imported' };
    }
    if (isStructuredText) {
      const parsed = await parseStructuredFile(file.name, rawTextWithBom);
      if (host.rt.disposed || host.rt.importAttempt !== attempt) return { status: 'ignored' };
      if (host.rt.docGeneration !== mine) {
        host.setState({ notice: 'importChangedDuringRead' });
        return { status: 'ignored' };
      }
      warmupTextKernel();
      const pendingStructured: PendingStructuredImport = {
        envelope: parsed.envelope,
        formatEnvelope: formatEnvelopeOf(parsed.envelope, rawTextWithBom),
        source: parsed.source,
        target: parsed.target,
        alignments: parsed.alignments,
        notice: structuredImportNotice(parsed.envelope.kind),
      };
      if (shouldConfirmImport(host)) {
        return { status: 'needs_confirm_structured', pendingStructured };
      }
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
        if (host.rt.disposed || host.rt.importAttempt !== attempt) return { status: 'ignored' };
        if (host.rt.docGeneration !== mine) {
          host.setState({ notice: 'importChangedDuringRead' });
          return { status: 'ignored' };
        }
        warmupTextKernel();
        const pendingStructured: PendingStructuredImport = {
          envelope: parsed.envelope,
          formatEnvelope: formatEnvelopeOf(parsed.envelope, rawTextWithBom),
          source: parsed.source,
          target: parsed.target,
          alignments: parsed.alignments,
          notice: structuredImportNotice('json'),
        };
        if (shouldConfirmImport(host)) {
          return { status: 'needs_confirm_structured', pendingStructured };
        }
        replaceWithStructured(host, pendingStructured);
        return { status: 'imported' };
      }
    }
    let value;
    try {
      value = parseWorkfile(text);
    } catch (cause) {
      if ((cause as { code?: unknown } | null)?.code === 'workfile_unsupported_format'
        && /^\s*\{\s*"format"\s*:\s*"wuwaterm-result-v2"/u.test(text.slice(0, 256))) {
        host.setState({ error: { code: 'importReportExport' } });
        return { status: 'error' };
      }
      throw cause;
    }
    const nextDraft: Draft = { source: value.source, target: value.target, direction: value.direction, alignments: value.alignments };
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
    const nextSemantic: SemanticState = {
      ...(withSemantic ? await semanticFromWorkfile(value) : emptySemantic() as SemanticState),
      long: longFromWorkfile(value, nextDraft),
    };
    if (host.rt.disposed || host.rt.importAttempt !== attempt) return { status: 'ignored' };
    if (host.rt.docGeneration !== mine) {
      host.setState({ notice: 'importChangedDuringRead' });
      return { status: 'ignored' };
    }
    const hasV7Fields = value.format === WORKFILE_FORMAT_V7 || value.format === WORKFILE_FORMAT_V8;
    const hasV6Fields = value.format === WORKFILE_FORMAT_V6 || hasV7Fields;
    // v6 and later: restore the skeleton only when it reproduces exactly; a damaged one costs the skeleton, never the translation.
    let structuredFormat: import('./workbench-model.ts').PendingWorkfile['structuredFormat'] = null;
    let formatEnvelope: import('./workbench-model.ts').FormatEnvelopeV6 | null = null;
    let v6Notice: string | null = null;
    if (hasV6Fields) {
      const restored = await restoreFormatEnvelope(value.format_envelope ?? null);
      if (host.rt.disposed || host.rt.importAttempt !== attempt) return { status: 'ignored' };
      if (host.rt.docGeneration !== mine) {
        host.setState({ notice: 'importChangedDuringRead' });
        return { status: 'ignored' };
      }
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
    const paragraphProtection = hasV6Fields
      ? restoreParagraphProtection(value.paragraph_protection ?? [], value.target)
      : [];
    // v7 and v8: restore entity_profiles verbatim (never through anchor projection); v1–v6 reset to [].
    const entityProfiles: EntityProfile[] = hasV7Fields
      ? (value.entity_profiles ?? []).map(profile => ({
          name: profile.name,
          rendering: profile.rendering,
          pronoun: profile.pronoun,
          address: profile.address,
        }))
      : [];
    const importedBody = canonicalOf(nextDraft, nextChoices, nextReports, nextSemantic, null,
      workfileExtras(formatEnvelope, paragraphProtection, entityProfiles));
    const pendingWorkfile: PendingWorkfile = {
      draft: nextDraft,
      choices: nextChoices,
      reports: nextReports,
      semantic: nextSemantic,
      importedBody,
      structuredFormat,
      formatEnvelope,
      paragraphProtection,
      entityProfiles,
      notice: stateNotice ?? v6Notice,
    };
    if (shouldConfirmImport(host)) {
      return { status: 'needs_confirm_workfile', pendingWorkfile };
    }
    replaceWithWorkfile(host, pendingWorkfile);
    return { status: 'imported' };
  } catch (cause) {
    if (!host.rt.disposed && host.rt.importAttempt === attempt && host.rt.docGeneration === mine) {
      host.setState({ error: errorFrom(cause, 'importInvalid') });
    }
    return { status: 'error' };
  }
}

/** The notice of a save, with a second one when the file has no room for all check results. */
const saveNotice = (notice: string, { checks_left_out }: { checks_left_out?: true }): string => (
  checks_left_out ? `${notice}+someChecks` : notice);

export function saveWorkfile(host: WorkbenchHost): ExportArtifact | null {
  const { draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles } = host.getState();
  try {
    const body = manuscriptBody(draft, choices, reports, semantic, basis,
      workfileExtras(formatEnvelope, paragraphProtection, entityProfiles));
    const content = serializeWorkfile(body);
    host.rt.activeTypingTx = null;
    host.setState({ downloadedCanonical: content, error: null, notice: saveNotice('saved', body) });
    return { filename: 'wuwaterm-manuscript.json', content, mimeType: 'application/json' };
  } catch (cause) {
    const parsed = errorFrom(cause, 'saveFailed');
    host.setState({
      error: parsed?.code === 'workfile_duplicate_choices' ? { ...parsed, saveConflict: true } : parsed,
    });
    return null;
  }
}

export function resolveConflictingChoicesAndSave(host: WorkbenchHost): ExportArtifact | null {
  const state = host.getState();
  const { draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles } = state;
  const cleaned = sanitizeDuplicateChoices({
    source: draft.source,
    direction: directionOf(draft),
    choices,
    semantic_decisions: semantic.decisions,
    segments: semantic.long.records,
  });
  if (cleaned.dropped <= 0) {
    return saveWorkfile(host);
  }
  const { history } = host.pushUndo();
  const nextSemantic: SemanticState = {
    ...semantic,
    decisions: cleaned.semantic_decisions,
    long: { ...semantic.long, records: cleaned.segments },
  };
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  try {
    const body = manuscriptBody(draft, cleaned.choices, reports, nextSemantic, basis,
      workfileExtras(formatEnvelope, paragraphProtection, entityProfiles));
    const content = serializeWorkfile(body);
    host.setState({
      history,
      phase: 'idle',
      translating: false,
      inFlight: false,
      generation: host.rt.docGeneration,
      choices: cleaned.choices,
      imported: state.imported.filter(c => cleaned.choices.includes(c)),
      semantic: nextSemantic,
      downloadedCanonical: content,
      error: null,
      notice: saveNotice('resolvedConflictsSaved', body),
    });
    return { filename: 'wuwaterm-manuscript.json', content, mimeType: 'application/json' };
  } catch (cause) {
    const parsed = errorFrom(cause, 'saveFailed');
    host.setState({
      history,
      phase: 'idle',
      translating: false,
      inFlight: false,
      generation: host.rt.docGeneration,
      choices: cleaned.choices,
      imported: state.imported.filter(c => cleaned.choices.includes(c)),
      semantic: nextSemantic,
      error: parsed?.code === 'workfile_duplicate_choices' ? { ...parsed, saveConflict: true } : parsed,
    });
    return null;
  }
}

/**
 * A compatible copy of the manuscript for older clients: no format of theirs holds the translation state, so which part
 * is translated and what a person changed are not in it.
 * - `target: 'v6'`: keeps the v6 skeleton and paragraph protection while omitting v7 `entity_profiles`.
 * - `target: 'v5'` (default): omits v7 `entity_profiles` as well as the v6 skeleton and protection.
 * Uses its own file name and does not touch the current save state: the page still holds the live document.
 */
export function saveCompatibleCopy(
  host: WorkbenchHost,
  options: { target?: CompatibleCopyTarget } = {},
): ExportArtifact | null {
  const { draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection } = host.getState();
  const keepV6 = options.target === 'v6';
  try {
    const extras = keepV6 ? { formatEnvelope, paragraphProtection } : {};
    const body = manuscriptBody(draft, choices, reports, semantic, basis, { ...extras, translationState: null });
    const content = serializeWorkfile(body);
    host.setState({ error: null, notice: saveNotice(keepV6 ? 'savedCompatibleCopyV6' : 'savedCompatibleCopy', body) });
    return {
      filename: keepV6 ? 'wuwaterm-manuscript-v6-compatible.json' : 'wuwaterm-manuscript-compatible.json',
      content,
      mimeType: 'application/json',
    };
  } catch (cause) {
    host.setState({ error: errorFrom(cause, 'saveFailed') });
    return null;
  }
}

export function exportProseTxt(host: WorkbenchHost): ExportArtifact {
  const { source, target } = host.getState().draft;
  const content = target ? `${source}\n\n---\n\n${target}` : source;
  host.setState({ notice: 'exportProseTxt' });
  return { filename: 'wuwaterm-prose.txt', content, mimeType: 'text/plain;charset=utf-8' };
}

export function exportTxt(host: WorkbenchHost): ExportArtifact {
  host.setState({ notice: 'exportTxt' });
  return { filename: 'wuwaterm-translation.txt', content: host.getState().draft.target, mimeType: 'text/plain;charset=utf-8' };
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
      alignments: draft.alignments,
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
      alignments: draft.alignments,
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
      alignments: draft.alignments,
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
  const { draft, choices, imported, reports, semantic, basis, phase } = host.getState();
  const latest = reports.at(-1) ?? null;
  const previous = reports.at(-2) ?? null;
  const reconciled = reconcileChoices(choices, draft, latest, imported);
  const ready = reconciled.flatMap(item => (item.resolution ? [item.resolution] : []));
  const current = !!latest?.trusted && phase === 'success' && snapshotMatchesDocument(latest, draft, ready);
  const comparison = latest && previous ? compareReports(previous, latest) : null;
  const strip = (items: { label: string; reason: string }[]) => items.map(({ label, reason }) => ({ label, reason }));
  const long = segmentInputs(draft).long;
  const resultCurrent = long ? longResultsCurrent(host) : current;
  const content = JSON.stringify({
    format: 'wuwaterm-result-v2',
    ...draft,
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
  const { draft, choices, imported, reports, semantic, basis, phase } = host.getState();
  const latest = reports.at(-1) ?? null;
  const previous = reports.at(-2) ?? null;
  const reconciled = reconcileChoices(choices, draft, latest, imported);
  const ready = reconciled.flatMap(item => (item.resolution ? [item.resolution] : []));
  const current = !!latest?.trusted && phase === 'success' && snapshotMatchesDocument(latest, draft, ready);
  const comparison = latest && previous ? compareReports(previous, latest) : null;
  const long = segmentInputs(draft).long;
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
