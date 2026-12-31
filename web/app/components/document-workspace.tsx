'use client';

import { FormEvent, Suspense, use, useCallback, useDeferredValue, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import {
  collectSessionOfficialTerms,
  scanConsistencyLqa,
  type ConsistencyScanResult,
  type OfficialTermIndex,
} from '../../lib/consistency-lqa';
import { documentOf, hasDocument } from '../../lib/draft-ownership';
import { prepareEditorKernel, warmupTextKernel } from '../../lib/structure-worker-client';
import { liveReferences, selectionReferences } from '../../lib/tm-segment';
import type { TermbaseEntry } from '../../lib/termbase';
import {
  FILTERS, filterFindings, findingVerdictCounts, reconcileActiveId,
} from '../../lib/review-navigation.js';
import { scalarToUtf16, summarizeReviewParts } from '../../lib/review-report.js';
import {
  basisOf, compareReports, reconcileChoices, sameBasis,
} from '../../lib/manuscript.js';
import { fill, msg } from '../../lib/messages';
import { downloadFile } from '../../lib/download-file';
import { scalarLength } from '../../lib/editor-coords';
import { isLong, sessionReviewFeatures } from '../../lib/long-review';
import { judgedReport, layerTwoCounts, layerTwoRows, structureSummary, structureViews } from '../../lib/structure-layer';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
} from '../../lib/knowledge-query.js';
import { CAPABILITY_KNOWLEDGE_INSPECT } from '../../lib/knowledge-inspect.js';
import { extractWordAtCaret } from '../../lib/content-intent';
import { filterExactLocalizedMatches } from '../../lib/localized-terms.js';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
} from '../../lib/semantic-review.js';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../../lib/document-wire.js';
import { useRuntime, useRuntimeStore } from '../../lib/runtime-provider';
import { numberLocale } from '../../lib/ui-language';
import { isSelfHosted } from '../../lib/ui-runtime';
import { resolveTmAutoReuseBasisFromRuntime, tmDisplayMatchBasis } from '../../lib/tm-live-provenance';
import { semanticSegmentViews } from '../../lib/semantic-state.js';
import { semanticMsg } from '../../lib/semantic-messages';
import type { ManualAttentionDetail } from './semantic-workbench';
import {
  createWorkbenchController,
  currentSubtitleQaView,
  effectiveSubtitleQaPreset,
  isRunActive,
  reviewSelection,
  workPresent,
  type WorkbenchSnapshot,
} from '../../lib/workbench-controller';
import { shallowEqual, useWorkbenchSelector } from '../../lib/use-workbench-selector';
import { buildSegmentStatusRows, captureSegmentRowSnapshotStamp, isSegmentRowSnapshotCurrent, type SegmentRowSnapshotStamp, type SegmentStatusRow } from '../../lib/workbench-segment-filter';
import { scalarOffset, type Draft, type Finding, type PairView, type TranslationPart, type PendingStructuredImport, type PendingWorkfile, type Resolution, type ScalarOffset, type Span } from '../../lib/workbench-model';
import {
  INITIAL_CONCORDANCE_PERSISTED,
  type ConcordancePersisted,
  type ConcordanceRequestManager,
  type ConcordanceSeed,
} from './concordance-panel';
import type { EditorEdit, EditorHighlightClickInfo, EditorSurfaceHandle } from './editor-surface';
import { INITIAL_KNOWLEDGE_PERSISTED, type KnowledgeLookupPersisted, type KnowledgeLookupRequestManager } from './knowledge-lookup';
import { INITIAL_MY_TERMS_PERSISTED, type MyTermsPersisted } from './my-terms';
import type { QuickTermLookupPersisted, QuickTermLookupRequestManager } from './quick-term-lookup';
import { RuntimeStatus } from './runtime-status';
import { useUiLanguage } from './ui-language-context';
import { useCanonicalAndLeaveGuard } from './workspace/use-canonical-guard';
import { useLocalDraft, useLocalDraftView } from './workspace/use-local-draft';
import { useRevisionDialog } from './workspace/use-revision-dialog';
import { useTermbaseWorkspace } from './workspace/use-termbase-workspace';
import { useTmWorkspace } from './workspace/use-tm-workspace';
import { ContextPopover, type ContextInspectTrigger } from './workspace/context-popover';
import { WorkspaceDialogs, type PendingReplacement } from './workspace/workspace-dialogs';
import { WorkspaceEditorPane } from './workspace/workspace-editor-pane';
import { buildWorkspaceHighlights } from './workspace/workspace-highlights';
import { WorkspaceInspector, WorkspaceQuickSide, type SharedToolsProps } from './workspace/workspace-inspector';
import { formatWorkspaceStatus } from './workspace/workspace-status';
import { WorkspaceTermTrack } from './workspace/workspace-term-track';
import { directionOf } from '../../lib/direction.js';

const EMPTY_LAYER1: ReturnType<typeof structureViews> = [];
const EMPTY_CONSISTENCY: ConsistencyScanResult = { issues: [], inconsistencies: [], termbaseDrifts: [], scannedSegments: 0 };
const EMPTY_LAYER2 = { listed: 0, pending: 0, high: 0, medium: 0, low: 0, covered: 0 };
const EMPTY_FINDINGS: Finding[] = [];
const EMPTY_RECONCILED: ReturnType<typeof reconcileChoices> = [];
const EMPTY_READY: Resolution[] = [];
const EMPTY_PAIR_VIEWS: PairView[] = [];
const EMPTY_SEGMENT_STATUS_ROWS: SegmentStatusRow[] = [];
const LARGE_DOC_CHAR_THRESHOLD = 20_000;

const selectWorkspaceCore = (s: WorkbenchSnapshot) => ({
  draft: s.draft,
  workspaceMode: s.workspaceMode,
  sourceRevision: s.sourceRevision,
  targetRevision: s.targetRevision,
  resetSignal: s.resetSignal,
  documentEpoch: s.documentEpoch,
  generation: s.generation,
  phase: s.phase,
  translating: s.translating,
  inFlight: s.inFlight,
  notice: s.notice,
  contextTrimmed: s.contextTrimmed,
  error: s.error,
});

const selectWorkspaceReview = (s: WorkbenchSnapshot) => ({
  choices: s.choices,
  imported: s.imported,
  reports: s.reports,
  semantic: s.semantic,
  basis: s.basis,
  capabilities: s.capabilities,
  structure: s.structure,
  run: s.run,
  pairTranslating: s.pairTranslating,
  importedCanonical: s.importedCanonical,
  downloadedCanonical: s.downloadedCanonical,
  formatEnvelope: s.formatEnvelope,
  entityProfiles: s.entityProfiles,
  structuredFormat: s.structuredFormat,
  documentPromptReference: s.documentPromptReference,
  segmentPromptReferences: s.segmentPromptReferences,
  autoPropagateOnConfirm: s.autoPropagateOnConfirm,
  subtitleQa: s.subtitleQa,
  subtitleQaPresetChoice: s.subtitleQaPresetChoice,
});

/**
 * The one document workspace. A single controller holds the draft, history, reports and semantic state; quick translation
 * and manuscript review are two layouts of that same document. The editors stay mounted across a mode switch, so moving to
 * manuscript mode (a long text, an imported manuscript, or the user's choice) keeps the texts, history, caret and IME state.
 */
export function DocumentWorkspace() {
  const { lang } = useUiLanguage();
  // Keep the server-rendered inputs live while the editor downloads. React hydrates
  // this boundary only after the first successful load, including a manual retry.
  const [ready] = useState(() => Promise.withResolvers<void>());
  return <>
    <EditorDownload onReady={ready.resolve} />
    <Suspense fallback={<p role="status">{lang === 'zh' ? '正在打开翻译工作台…' : 'Opening the translation workspace…'}</p>}>
      <OpenWorkspace ready={ready.promise} />
    </Suspense>
  </>;
}

function EditorDownload({ onReady }: { onReady: () => void }) {
  const { lang } = useUiLanguage();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (failed) return;
    let active = true;
    prepareEditorKernel().then(onReady, () => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [failed, onReady]);
  if (!failed) return null;
  return <section role="alert">
    <p>{lang === 'zh' ? '编辑器未能载入。保存的草稿仍在原处。' : 'The editor could not load. Your saved drafts are unchanged.'}</p>
    <button type="button" onClick={() => setFailed(false)}>{lang === 'zh' ? '重新打开' : 'Try again'}</button>
  </section>;
}

function OpenWorkspace({ ready: editorReady }: { ready: Promise<void> }) {
  if (typeof window !== 'undefined') use(editorReady);
  const { lang } = useUiLanguage();
  const runtime = useRuntimeStore();
  const { pool, capabilities: runtimeCapabilities } = useRuntime();
  const selfHosted = isSelfHosted();
  const [doc] = useState(() => createWorkbenchController({
    initialLang: lang,
    fetchCapabilities: () => runtime.capabilities(),
    onPoolRefresh: () => runtime.refreshPool(),
    resolveTmAutoReuseBasis: (liveLatest) => resolveTmAutoReuseBasisFromRuntime(runtime, liveLatest),
    getTmServiceBasis: (liveLatest) => {
      const live = runtime.getSnapshot();
      return tmDisplayMatchBasis(live.dictionary, live.meta, liveLatest);
    },
  }));
  const core = useWorkbenchSelector(doc, selectWorkspaceCore, shallowEqual);
  const review = useWorkbenchSelector(doc, selectWorkspaceReview, shallowEqual);
  const {
    draft, workspaceMode, sourceRevision, targetRevision, resetSignal,
    documentEpoch, generation, phase, translating, inFlight, notice, contextTrimmed, error,
  } = core;
  const {
    choices, imported, reports, semantic, basis, capabilities, structure,
    run, pairTranslating, importedCanonical, downloadedCanonical,
    formatEnvelope, entityProfiles, structuredFormat,
    documentPromptReference, segmentPromptReferences, autoPropagateOnConfirm,
    subtitleQa, subtitleQaPresetChoice,
  } = review;
  const { source, target } = draft;
  const direction = directionOf(draft);
  const quick = workspaceMode === 'quick';

  const [pendingImport, setPendingImport] = useState<PendingReplacement | null>(null);
  const subtitleQaPreset = effectiveSubtitleQaPreset({ draft, subtitleQaPresetChoice });
  const [waitTick, setWaitTick] = useState<{ since: number; now: number } | null>(null);
  useEffect(() => {
    if (!translating) return;
    const since = Date.now();
    const timer = setInterval(() => setWaitTick({ since, now: Date.now() }), 1000);
    return () => { clearInterval(timer); setWaitTick(null); };
  }, [translating]);
  const waitedSeconds = translating && waitTick ? Math.floor((waitTick.now - waitTick.since) / 1000) : 0;

  const importDialog = useRef<HTMLDialogElement>(null);
  const keepImportButton = useRef<HTMLButtonElement>(null);
  const [verdictFilter, setVerdictFilter] = useState<(typeof FILTERS)[number]['id']>('actionable');
  const [canonicalFindingId, setCanonicalFindingId] = useState<string | null>(null);
  const [copy, setCopy] = useState<{ targetRevision: number; result: 'done' | 'failed' } | null>(null);
  const [syncScroll, setSyncScroll] = useState(true);
  const [markdownPreview, setMarkdownPreview] = useState(false);
  const [pairingFor, setPairingFor] = useState<number | null>(null);
  const setPairing = useCallback((open: boolean) => {
    if (open) setMarkdownPreview(false);
    setPairingFor(open ? resetSignal : null);
  }, [resetSignal]);
  const reviewPairs = useCallback(() => setPairing(true), [setPairing]);
  const [editorLayout, setEditorLayout] = useState<'split' | 'stacked'>('split');
  const [inspectorTab, setInspectorTab] = useState<'review' | 'terms' | 'memory'>('review');
  const [inspectorOpen, setInspectorOpen] = useState({ epoch: -1, open: false });
  // What only the review panel computes: parts to split by hand and long-document places still to handle.
  const [panelAttention, setPanelAttention] = useState<{ manualSplits: number; openPlaces: number; manualDetail: ManualAttentionDetail }>({ manualSplits: 0, openPlaces: 0, manualDetail: null });
  const reportAttention = useCallback((manualSplits: number, openPlaces: number, manualDetail: ManualAttentionDetail = null) => setPanelAttention({ manualSplits, openPlaces, manualDetail }), []);
  const [askedToCheck, setAskedToCheck] = useState<object | null>(null);
  const showMismatch = !quick && panelAttention.manualSplits > 0 && (doc.holdsFinishedTranslation()
    || (askedToCheck !== null && hasDocument(draft) && askedToCheck === documentOf(draft).revision));
  if (inspectorOpen.epoch !== documentEpoch) {
    setInspectorOpen({
      epoch: documentEpoch,
      open: reports.length > 0 || choices.length > 0 || semantic.results.length > 0 || semantic.long.records.some(record => record?.result),
    });
  }
  const reviewOpen = inspectorOpen.epoch === documentEpoch && inspectorOpen.open;
  // A closed panel counts as the review tab, so what feeds the number on its button stays current.
  const activeTab = reviewOpen ? inspectorTab : 'review';
  const [activeSemanticId, setActiveSemanticId] = useState<string | null>(null);
  const [lookupPersisted, setLookupPersisted] = useState<QuickTermLookupPersisted>({ query: '', terms: { kind: 'idle' }, seeded: false });
  const lookupControllerRef = useRef<AbortController | null>(null);
  const lookupRequestManager = useMemo<QuickTermLookupRequestManager>(() => ({
    set(next) { lookupControllerRef.current?.abort(); lookupControllerRef.current = next; },
    isCurrent(controller) { return lookupControllerRef.current === controller; },
    clearIfCurrent(controller) { if (lookupControllerRef.current === controller) lookupControllerRef.current = null; },
  }), []);
  const [myTermsPersisted, setMyTermsPersisted] = useState<MyTermsPersisted>(INITIAL_MY_TERMS_PERSISTED);
  const [knowledgePersisted, setKnowledgePersisted] = useState<KnowledgeLookupPersisted>(INITIAL_KNOWLEDGE_PERSISTED);
  const knowledgeControllerRef = useRef<AbortController | null>(null);
  const knowledgeRequestManager = useMemo<KnowledgeLookupRequestManager>(() => ({
    set(next) { knowledgeControllerRef.current?.abort(); knowledgeControllerRef.current = next; },
    isCurrent(controller) { return knowledgeControllerRef.current === controller; },
    clearIfCurrent(controller) { if (knowledgeControllerRef.current === controller) knowledgeControllerRef.current = null; },
  }), []);
  const [concordanceOpen, setConcordanceOpen] = useState(false);
  const [concordanceSeed, setConcordanceSeed] = useState<ConcordanceSeed | null>(null);
  const concordanceSeedSeq = useRef(0);
  const [concordancePersisted, setConcordancePersisted] = useState<ConcordancePersisted>(INITIAL_CONCORDANCE_PERSISTED);
  const concordanceControllerRef = useRef<AbortController | null>(null);
  const concordanceRequestManager = useMemo<ConcordanceRequestManager>(() => ({
    set(next) { concordanceControllerRef.current?.abort(); concordanceControllerRef.current = next; },
    isCurrent(controller) { return concordanceControllerRef.current === controller; },
    clearIfCurrent(controller) { if (concordanceControllerRef.current === controller) concordanceControllerRef.current = null; },
  }), []);
  const lastSourceCaretRef = useRef<ScalarOffset | null>(null);
  const lastTargetCaretRef = useRef<ScalarOffset | null>(null);
  const [inspectState, setInspectState] = useState<{ trigger: ContextInspectTrigger; resetSignal: number } | null>(null);
  const inspectSeqRef = useRef(0);
  const activeInspectTrigger = inspectState?.resetSignal === resetSignal ? inspectState.trigger : null;
  useEffect(() => {
    lastSourceCaretRef.current = null;
    lastTargetCaretRef.current = null;
  }, [resetSignal]);
  useEffect(() => () => {
    lookupControllerRef.current?.abort();
    lookupControllerRef.current = null;
    knowledgeControllerRef.current?.abort();
    knowledgeControllerRef.current = null;
    concordanceControllerRef.current?.abort();
    concordanceControllerRef.current = null;
  }, []);

  const syncSuspended = useRef(false);
  const syncSuspendRaf = useRef<number | null>(null);
  const sourceEditor = useRef<EditorSurfaceHandle>(null);
  const targetEditor = useRef<EditorSurfaceHandle>(null);
  const fileBox = useRef<HTMLInputElement>(null);

  // Once mounted a reload can lose work, so a file that fails to load is only reported (lib/load-guard.ts).
  useEffect(() => {
    window.wuwatermStarted = true;
    doc.activate();
    void doc.loadCapabilities();
    return () => doc.dispose();
  }, [doc]);
  useEffect(() => { doc.setLang(lang); }, [doc, lang]);
  useEffect(() => { if (runtimeCapabilities !== null) doc.setCapabilities(runtimeCapabilities); }, [doc, runtimeCapabilities]);
  useEffect(() => () => { if (syncSuspendRaf.current !== null) cancelAnimationFrame(syncSuspendRaf.current); }, []);

  const suspendScrollSync = useCallback(() => {
    syncSuspended.current = true;
    if (syncSuspendRaf.current !== null) cancelAnimationFrame(syncSuspendRaf.current);
    syncSuspendRaf.current = requestAnimationFrame(() => {
      syncSuspendRaf.current = requestAnimationFrame(() => {
        syncSuspended.current = false;
        syncSuspendRaf.current = null;
      });
    });
  }, []);
  const handleEditorScroll = useCallback((origin: 'source' | 'target', ratio: number) => {
    if (!syncScroll || syncSuspended.current) return;
    const [owner, follower] = origin === 'source' ? [sourceEditor, targetEditor] : [targetEditor, sourceEditor];
    const draft = doc.getSnapshot().draft;
    const reading = hasDocument(draft) ? owner.current?.reading(documentOf(draft), origin) : undefined;
    follower.current?.setScrollRatio(ratio, reading);
  }, [doc, syncScroll]);

  const latest = reports.at(-1) ?? null;
  const previous = reports.at(-2) ?? null;
  const focusTargetEditor = useCallback(() => { targetEditor.current?.focus(); }, []);
  const showInspector = useCallback((tab: 'review' | 'terms' | 'memory') => {
    setInspectorOpen({ epoch: doc.getSnapshot().documentEpoch, open: true });
    setInspectorTab(tab);
  }, [doc]);
  const openTermsInspector = useCallback(() => { showInspector('terms'); }, [showInspector]);
  const revealTargetSpan = useCallback((span: Span) => {
    suspendScrollSync();
    targetEditor.current?.reveal(span);
  }, [suspendScrollSync]);
  const tm = useTmWorkspace({
    doc, draft, resetSignal, latest, selfHosted,
    onFocusTarget: focusTargetEditor,
  });
  const termbase = useTermbaseWorkspace({
    doc, lang, quick, direction,
    onOpenTermsInspector: openTermsInspector,
  });
  const rev = useRevisionDialog({
    doc, draft, choices, imported, reports, generation, inFlight,
    onRevealTarget: revealTargetSpan,
  });

  const reviewFeatures = useMemo(() => sessionReviewFeatures(capabilities), [capabilities]);
  const judged = useMemo(() => (latest ? judgedReport(latest.report) : null), [latest]);
  const visibleFindings = useMemo(
    () => (judged ? filterFindings(judged.report.findings, verdictFilter) : EMPTY_FINDINGS),
    [judged, verdictFilter],
  );
  const findingCounts = useMemo(
    () => findingVerdictCounts(judged?.report.findings ?? EMPTY_FINDINGS),
    [judged],
  );
  const activeFindingId = reconcileActiveId(canonicalFindingId, visibleFindings);
  const activeVisibleIndex = visibleFindings.findIndex(finding => finding.id === activeFindingId);

  const { reconciled, ready, current } = useMemo(
    () => latest || choices.length ? reviewSelection({ draft, choices, reports, imported, phase })
      : { reconciled: EMPTY_RECONCILED, ready: EMPTY_READY, current: false },
    [draft, choices, reports, latest, imported, phase],
  );
  const sourceLength = useMemo(() => scalarLength(source), [source]);
  const targetLength = useMemo(() => quick ? 0 : scalarLength(target), [quick, target]);
  const longDocument = isLong(draft);
  const validInput = useMemo(() => !longDocument && !!source.trim() && !!target.trim(),
    [longDocument, source, target]);
  const reviewsClosed = pool.kind === 'success' && pool.data.reviews.remaining === 0;
  const translationClosed = doc.translationClosed(pool);
  const sourceCompatible = !!latest?.trusted && latest.source === source && latest.direction === direction;
  const comparison = useMemo(() => (latest && previous ? compareReports(previous, latest) : null), [previous, latest]);
  const basisChanged = useMemo(
    () => !!latest?.trusted && choices.some(choice => !sameBasis(choice.basis, basisOf(latest.report))),
    [latest, choices],
  );
  const holdsWork = useMemo(
    () => workPresent(draft, choices, reports, semantic, formatEnvelope, entityProfiles),
    [draft, choices, reports, semantic, formatEnvelope, entityProfiles],
  );
  const semanticRunActive = isRunActive(run, pairTranslating);
  const checkInFlight = phase === 'loading' || translating || semanticRunActive;

  // Retain only dictionary pairs, never the query or Japanese/Korean surfaces. Clearing
  // the search field must not allow an already known official source to be overridden.
  const [lookupMatches, setLookupMatches] = useState<OfficialTermIndex['terms']>([]);
  const updateLookup = useCallback((next: QuickTermLookupPersisted) => {
    setLookupPersisted(next);
    const matches = next.mode === 'localized'
      ? next.localizedTerms?.kind === 'success' && !next.localizedTerms.stale
        ? filterExactLocalizedMatches(next.localizedTerms.data.matches) : null
      : next.terms.kind === 'success' && !next.terms.stale ? next.terms.data.matches : null;
    if (matches?.length) setLookupMatches(previous => {
      const combined = collectSessionOfficialTerms({ lookupMatches: [...previous, ...matches] }).terms;
      return combined.length === previous.length ? previous : combined;
    });
  }, []);
  const knownOfficialTerms = useMemo(() => collectSessionOfficialTerms({
    reports,
    longRecords: semantic.long.records,
    promptReferences: liveReferences(draft, documentPromptReference, segmentPromptReferences),
    lookupMatches,
  }), [draft, reports, semantic.long.records, documentPromptReference, segmentPromptReferences, lookupMatches]);

  const deferredInput = useMemo(() => ({
    draft,
    structure,
    semantic,
    basis,
    reviewFeatures,
    reportCurrent: current,
    judged,
    latest,
    longDocument,
    activeSemanticId,
    segmentPromptReferences,
    documentEpoch,
    sourceRevision,
    targetRevision,
  }), [draft, structure, semantic, basis, reviewFeatures, current, judged, latest, longDocument, activeSemanticId, segmentPromptReferences, documentEpoch, sourceRevision, targetRevision]);
  const deferred = useDeferredValue(deferredInput);
  const reviewTabActive = !quick && activeTab === 'review';
  const isLargeDraft = source.length > LARGE_DOC_CHAR_THRESHOLD || target.length > LARGE_DOC_CHAR_THRESHOLD;
  const deferredReviewDraft = useMemo<SegmentRowSnapshotStamp>(() => ({
    documentEpoch: deferred.documentEpoch, sourceRevision: deferred.sourceRevision, targetRevision: deferred.targetRevision,
    draft: deferred.draft,
  }), [deferred.documentEpoch, deferred.sourceRevision, deferred.targetRevision, deferred.draft]);
  const [settledReviewDraft, setSettledReviewDraft] = useState(deferredReviewDraft);
  useEffect(() => {
    if (!reviewTabActive || !isLargeDraft) return;
    const timer = setTimeout(() => setSettledReviewDraft(deferredReviewDraft), 150);
    return () => clearTimeout(timer);
  }, [reviewTabActive, isLargeDraft, deferredReviewDraft]);
  const effectiveReviewDraft = isLargeDraft || !reviewTabActive ? settledReviewDraft : deferredReviewDraft;
  const layer1 = useMemo(
    () => (quick ? EMPTY_LAYER1 : structureViews(deferred.draft, deferred.structure)),
    [quick, deferred.draft, deferred.structure],
  );
  const layer1Summary = useMemo(() => structureSummary(layer1), [layer1]);
  const [consistencyState, setConsistencyState] = useState<
    | {
        status: 'ready';
        documentEpoch: number;
        sourceRevision: number;
        targetRevision: number;
        draft: Draft;
        scanRetry: number;
        termbaseEntries: readonly TermbaseEntry[];
        officialTerms: OfficialTermIndex;
        result: ConsistencyScanResult;
      }
    | {
        status: 'error';
        documentEpoch: number;
        sourceRevision: number;
        targetRevision: number;
        draft: Draft;
        scanRetry: number;
        termbaseEntries: readonly TermbaseEntry[];
        officialTerms: OfficialTermIndex;
      }
    | null
  >(null);
  const [scanRetry, setScanRetry] = useState(0);
  const retryScan = useCallback(() => { setScanRetry(n => n + 1); }, []);
  const consistencySeqRef = useRef(0);
  const hasConsistencyContent = !quick && Boolean(draft.source.trim() && draft.target.trim());
  const shouldScheduleConsistency = reviewTabActive && Boolean(effectiveReviewDraft.draft.source.trim() && effectiveReviewDraft.draft.target.trim());

  useEffect(() => {
    if (!quick && (structuredFormat !== null || deferred.longDocument)) {
      warmupTextKernel();
    }
  }, [quick, structuredFormat, deferred.longDocument]);

  useEffect(() => {
    if (quick || structuredFormat?.kind !== 'srt') return;
    const abort = new AbortController();
    void doc.runSubtitleQa({ signal: abort.signal });
    return () => {
      abort.abort();
    };
  }, [
    quick,
    doc,
    structuredFormat,
    documentEpoch,
    deferred.draft,
    subtitleQaPreset,
  ]);

  useEffect(() => {
    if (!shouldScheduleConsistency) return;
    const seq = ++consistencySeqRef.current;
    const abort = new AbortController();
    const scanKey = {
      ...effectiveReviewDraft,
      scanRetry,
      termbaseEntries: termbase.termbaseEntries,
      officialTerms: knownOfficialTerms,
    };
    void scanConsistencyLqa(scanKey.draft, {
      termbaseEntries: scanKey.termbaseEntries,
      officialTerms: scanKey.officialTerms,
      signal: abort.signal,
    }).then(result => {
      if (abort.signal.aborted || consistencySeqRef.current !== seq) return;
      setConsistencyState({ status: 'ready', ...scanKey, result });
    }).catch(() => {
      if (abort.signal.aborted || consistencySeqRef.current !== seq) return;
      setConsistencyState({ status: 'error', ...scanKey });
    });
    return () => {
      abort.abort();
    };
  }, [
    shouldScheduleConsistency,
    scanRetry,
    effectiveReviewDraft,
    termbase.termbaseEntries,
    knownOfficialTerms,
  ]);

  const consistencyMatchesLive = consistencyState !== null
    && hasConsistencyContent
    && isSegmentRowSnapshotCurrent({ documentEpoch, sourceRevision, targetRevision, draft }, consistencyState)
    && consistencyState.scanRetry === scanRetry
    && consistencyState.termbaseEntries === termbase.termbaseEntries
    && consistencyState.officialTerms === knownOfficialTerms;
  const consistencyScan = consistencyMatchesLive && consistencyState.status === 'ready'
    ? consistencyState.result
    : EMPTY_CONSISTENCY;
  const consistencyScanError = consistencyMatchesLive && consistencyState.status === 'error';
  const consistencyScanReady = consistencyMatchesLive && consistencyState.status === 'ready';
  const deferredPairViews = useMemo(() => {
    if (quick) return EMPTY_PAIR_VIEWS;
    if (
      deferred.semantic.placed.length === 0
      && deferred.semantic.results.length === 0
      && deferred.semantic.long.records.length === 0
      && (!deferred.longDocument || !reviewOpen)
    ) {
      return EMPTY_PAIR_VIEWS;
    }
    return (semanticSegmentViews(
      deferred.draft,
      { results: deferred.semantic.results, long: deferred.semantic.long },
      deferred.basis,
      deferred.reviewFeatures,
    ) as { items: PairView[] }).items;
  }, [quick, deferred.draft, deferred.semantic, deferred.basis, deferred.reviewFeatures, deferred.longDocument, reviewOpen]);
  const layer2 = useMemo(() => {
    if (quick || deferred.semantic.placed.length === 0) return EMPTY_LAYER2;
    return layerTwoCounts(layerTwoRows(deferred.semantic, deferredPairViews, layer1));
  }, [quick, deferred.semantic, deferredPairViews, layer1]);
  const segmentStatusRows = useMemo(
    () => (quick || !reviewOpen || activeTab !== 'review'
      ? EMPTY_SEGMENT_STATUS_ROWS
      : buildSegmentStatusRows({
          draft: effectiveReviewDraft.draft,
          layer1,
          consistencyScan,
          latestReport: deferred.latest,
          semantic: deferred.semantic,
          pairViews: deferredPairViews,
          tmEntries: tm.tmEntries,
          pendingSource: doc.pendingTranslateSources(run),
        })),
    [quick, reviewOpen, activeTab, effectiveReviewDraft.draft, layer1, consistencyScan, deferred.latest, deferred.semantic, deferredPairViews, tm.tmEntries, doc, run],
  );
  const segmentRowStamp = effectiveReviewDraft;
  const segmentRowsStale = !isSegmentRowSnapshotCurrent(
    { documentEpoch, sourceRevision, targetRevision, draft },
    segmentRowStamp,
  );

  const sidebarUnsaved = useMemo(() => ({
    termbase: termbase.termbaseDirty,
    memory: tm.tmDirty,
    pendingReview: (lookupPersisted.pendingReview?.length ?? 0) > 0,
  }), [termbase.termbaseDirty, tm.tmDirty, lookupPersisted.pendingReview]);

  const draftView = useLocalDraftView();
  const [localDraftSavedCanonical, setLocalDraftSavedCanonical] = useState<string | null>(null);
  const { saveInput, canonical, canonicalHash, computeCanonicalAsync, saveView, setPendingLeaveUrl, leaveDialog, stayLeaveButton, leaveAnyway } = useCanonicalAndLeaveGuard({
    holdsWork, draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles,
    localDraftEnabled: draftView[0].enabled,
    importedCanonical, downloadedCanonical, localDraftSavedCanonical, resetSignal, checkInFlight, sidebarUnsaved,
  });
  const localDraft = useLocalDraft({
    doc, quick, documentEpoch, holdsWork, saveInput, canonical, canonicalHash, computeCanonicalAsync, saveView,
    onSavedCanonicalChange: setLocalDraftSavedCanonical,
    onNeedsConfirm: (workfile, localRecord) => setPendingImport({ kind: 'workfile', workfile, localRecord }),
  }, draftView);
  const manuscriptSavedLocally = localDraftSavedCanonical !== null && canonicalHash !== null && localDraftSavedCanonical === canonicalHash;

  const m = msg(lang);
  const w = m.workspace;
  const sm = semanticMsg(lang);
  const locale = numberLocale(lang);
  // Counts, not limits: a long text is split by itself, and an empty box has nothing to count.
  const charCountText = !(sourceLength || (!quick && targetLength)) ? ''
    : quick ? fill(m.translation.charCount, { n: sourceLength.toLocaleString(locale) })
    : fill(m.review.charCounts, { s: sourceLength.toLocaleString(locale), t: targetLength.toLocaleString(locale) });
  const { saveStateText, noticeText, errorTextValue, errorDetails } = formatWorkspaceStatus({
    lang, saveView, manuscriptSavedLocally, contextTrimmed, error, sourceLength,
    notice: reviewOpen && notice === 'sem:translateRunDone' ? null : notice,
  });

  const verdictFilterRef = useRef(verdictFilter);
  useEffect(() => { verdictFilterRef.current = verdictFilter; }, [verdictFilter]);
  useEffect(() => doc.subscribeSelector(
    s => s.reports.at(-1) ?? null,
    nextLatest => {
      const nextJudged = nextLatest ? judgedReport(nextLatest.report) : null;
      const allFindings = nextJudged?.report.findings ?? EMPTY_FINDINGS;
      const nextVisible = nextJudged ? filterFindings(allFindings, verdictFilterRef.current) : EMPTY_FINDINGS;
      setCanonicalFindingId(prev => {
        const nextActive = reconcileActiveId(prev, nextVisible);
        if (nextActive !== null) return nextActive;
        return prev !== null && allFindings.some(f => f.id === prev) ? prev : null;
      });
    },
  ), [doc]);
  const handleVerdictFilterChange = useCallback((nextFilter: (typeof FILTERS)[number]['id']) => {
    setVerdictFilter(nextFilter);
    setCanonicalFindingId(prev => {
      const nextVisible = judged ? filterFindings(judged.report.findings, nextFilter) : EMPTY_FINDINGS;
      const nextActive = reconcileActiveId(prev, nextVisible);
      return nextActive !== null ? nextActive : prev;
    });
  }, [judged]);
  useLayoutEffect(() => {
    if (latest) document.getElementById('inspector-panel-review')?.scrollTo(0, 0);
  }, [latest]);

  const selectFinding = useCallback((id: string) => {
    setCanonicalFindingId(id);
    const panel = document.getElementById('inspector-panel-review');
    const row = panel?.querySelector(`[data-mention-id="${CSS.escape(id)}"]`);
    if (!panel || !row) return;
    if (panel.scrollHeight <= panel.clientHeight) {
      row.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      return;
    }
    const bounds = panel.getBoundingClientRect();
    const item = row.getBoundingClientRect();
    if (item.top < bounds.top + 16 || item.bottom > bounds.bottom - 16) {
      panel.scrollBy(0, item.top - bounds.top - 16);
    }
  }, []);
  useEffect(() => {
    if (pendingImport !== null) {
      if (!importDialog.current?.open) importDialog.current?.showModal();
      keepImportButton.current?.focus();
    } else importDialog.current?.close();
  }, [pendingImport]);

  function toggleMarkdownPreview() {
    const sourceRatio = sourceEditor.current?.scrollRatio() ?? null;
    const targetRatio = targetEditor.current?.scrollRatio() ?? null;
    setMarkdownPreview(prev => !prev);
    requestAnimationFrame(() => {
      if (sourceRatio !== null) sourceEditor.current?.setScrollRatio(sourceRatio);
      if (targetRatio !== null) targetEditor.current?.setScrollRatio(targetRatio);
    });
  }
  const { setTmCursor } = tm;
  const jumpTo = useCallback((side: 'source' | 'target', span: Span) => {
    setTmCursor({ kind: 'offset', side, offset: span.start });
    suspendScrollSync();
    if (markdownPreview) {
      setMarkdownPreview(false);
      requestAnimationFrame(() => {
        suspendScrollSync();
        (side === 'source' ? sourceEditor : targetEditor).current?.reveal(span);
      });
      return;
    }
    (side === 'source' ? sourceEditor : targetEditor).current?.reveal(span);
  }, [setTmCursor, suspendScrollSync, markdownPreview]);
  const editSide = (side: 'source' | 'target') => (value: string, edit: EditorEdit) =>
    doc.editText(side, value, {
      ...(edit.composing ? { composing: true } : {}),
      ...(edit.typed ? { typed: edit.typed } : {}),
    });
  const insertTerm = useCallback((text: string) => {
    const cur = doc.getSnapshot().draft.source;
    doc.editText('source', cur ? cur + ' ' + text : text);
    sourceEditor.current?.focus();
  }, [doc]);
  const insertConcordanceTarget = useCallback((snippet: string) => {
    if (!snippet) return;
    const cur = doc.getSnapshot().draft.target;
    const selected = targetEditor.current?.selection() ?? null;
    let nextTarget: string;
    let nextCaretPrefix: string | null = null;
    if (selected) {
      const from = scalarToUtf16(cur, selected.start);
      const to = scalarToUtf16(cur, selected.end);
      if (from !== null && to !== null && from <= to) {
        const before = cur.slice(0, from);
        nextTarget = before + snippet + cur.slice(to);
        nextCaretPrefix = before + snippet;
      } else {
        nextTarget = cur ? `${cur} ${snippet}` : snippet;
        nextCaretPrefix = nextTarget;
      }
    } else if (lastTargetCaretRef.current !== null && cur.length > 0) {
      const at = scalarToUtf16(cur, lastTargetCaretRef.current);
      if (at !== null && at >= 0 && at <= cur.length) {
        const before = cur.slice(0, at);
        nextTarget = before + snippet + cur.slice(at);
        nextCaretPrefix = before + snippet;
      } else {
        nextTarget = `${cur} ${snippet}`;
        nextCaretPrefix = nextTarget;
      }
    } else if (!cur) {
      nextTarget = snippet;
      nextCaretPrefix = nextTarget;
    } else {
      const needsSpace = !/[\s\u3000]$/.test(cur) && !/^[\s\u3000]/.test(snippet) && /[A-Za-z0-9]$/.test(cur) && /^[A-Za-z0-9]/.test(snippet);
      nextTarget = needsSpace ? `${cur} ${snippet}` : `${cur}${snippet}`;
      nextCaretPrefix = nextTarget;
    }
    const nextCaret = nextCaretPrefix !== null ? scalarOffset(scalarLength(nextCaretPrefix)) : null;
    if (nextCaret !== null) {
      lastTargetCaretRef.current = nextCaret;
      targetEditor.current?.setCaret(nextCaret, nextTarget);
    }
    doc.editText('target', nextTarget, { coalesce: false });
    targetEditor.current?.focus();
  }, [doc]);
  const [lookupOrigin, setLookupOrigin] = useState<{ draft: Draft; side: 'source' | 'target'; span: Span } | null>(null);
  function lookupSelection(preferred: 'source' | 'target') {
    const spans = { source: sourceEditor.current?.selection(), target: targetEditor.current?.selection() };
    const side = spans[preferred] ? preferred : preferred === 'source' ? 'target' : 'source';
    const span = spans[side];
    const query = span?.text.trim() ?? '';
    const sourceLang = /[ぁ-ヿ]/u.test(query) ? 'ja' : /[가-힣]/u.test(query) ? 'ko'
      : /\p{Script=Han}/u.test(query) ? 'zh' : 'en';
    lookupRequestManager.set(null);
    setLookupOrigin(span ? { draft, side, span } : null);
    showInspector('terms');
    setLookupPersisted(prev => ({
      seeded: true, query, sourceLang, mode: localizedTermsOn ? 'localized' : 'bilingual',
      terms: { kind: 'idle' }, localizedTerms: { kind: 'idle' }, pendingReview: prev.pendingReview,
    }));
    requestAnimationFrame(() => {
      const input = document.querySelector<HTMLInputElement>('#term-query');
      input?.focus();
      if (query && input?.value === query && Array.from(query).length <= 200
        && (localizedTermsOn || sourceLang === 'zh' || sourceLang === 'en')) input.form?.requestSubmit();
    });
  }
  const openContextInspect = useCallback((input: {
    surface: string;
    side: 'source' | 'target';
    span: Span | null;
    anchorRect: ContextInspectTrigger['anchorRect'];
    targetSpan?: Span;
  }) => {
    const cleaned = input.surface.trim();
    if (!cleaned || Array.from(cleaned).length > 200) return;
    inspectSeqRef.current += 1;
    setInspectState({
      resetSignal,
      trigger: {
        key: inspectSeqRef.current,
        draft: doc.getSnapshot().draft,
        surface: cleaned,
        side: input.side,
        span: input.span,
        anchorRect: input.anchorRect,
        targetSpan: input.targetSpan,
      },
    });
  }, [doc, resetSignal]);
  const inspectSelection = useCallback((preferred: 'source' | 'target') => {
    const spans = { source: sourceEditor.current?.selection() ?? null, target: targetEditor.current?.selection() ?? null };
    const side = spans[preferred] ? preferred : (spans[preferred === 'source' ? 'target' : 'source'] ? (preferred === 'source' ? 'target' : 'source') : preferred);
    let span = spans[side];
    if (!span) {
      const liveDraft = doc.getSnapshot().draft;
      const sideText = side === 'source' ? liveDraft.source : liveDraft.target;
      const caret = side === 'source' ? lastSourceCaretRef.current : lastTargetCaretRef.current;
      // Explicit lookup at the end of a short name includes its spaces.
      // A selection always wins, including a single occurrence on the target.
      const text = sideText.trim();
      if (quick && side === 'source' && text && scalarLength(text) <= 32
        && (caret === null || caret === scalarLength(sideText)) && !/[。，,！？!?；;：:\n\r]/u.test(text)) {
        openContextInspect({ surface: text, side, span: null, anchorRect: null });
        return;
      }
      if (caret !== null) span = extractWordAtCaret(sideText, caret);
    }
    const surface = span?.text.trim() ?? '';
    if (!surface || scalarLength(surface) > 200) {
      if (quick) document.querySelector<HTMLInputElement>('#term-query')?.focus();
      return;
    }
    // Both selections are explicit. Use the target only for this preview,
    // never to infer an alignment or change the manuscript on lookup.
    const picked = side === 'source' && spans.source && spans.target;
    const targetSpan = picked && picked.end - picked.start <= 200 && !/[\r\n]/.test(picked.text)
      ? picked : undefined;
    openContextInspect({ surface, side, span, anchorRect: null, targetSpan });
  }, [doc, quick, openContextInspect]);
  const handleHighlightClick = useCallback((side: 'source' | 'target', info: EditorHighlightClickInfo) => {
    const surface = (info.highlight.expectedText ?? info.highlight.title ?? '').trim();
    if (!surface) return;
    openContextInspect({
      surface,
      side,
      span: { start: info.highlight.start, end: info.highlight.end, text: surface },
      anchorRect: info.anchorRect,
      targetSpan: deferred.draft === doc.getSnapshot().draft ? info.highlight.targetSpan : undefined,
    });
  }, [openContextInspect, doc, deferred.draft]);
  const openConcordanceFromSelection = useCallback(() => {
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
    const targetFocused = Boolean(activeEl && activeEl.closest?.('[data-editor-id="review-target"], #review-target'));
    const sourceSel = sourceEditor.current?.selection()?.text.trim() ?? '';
    const targetSel = targetEditor.current?.selection()?.text.trim() ?? '';
    let picked = '';
    let scope: 'both' | 'source' | 'target' | undefined;
    if (targetFocused && targetSel) {
      picked = targetSel;
      scope = 'target';
    } else if (sourceSel) {
      picked = sourceSel;
      scope = 'source';
    } else if (targetSel) {
      picked = targetSel;
      scope = 'target';
    } else if (typeof window !== 'undefined') {
      picked = window.getSelection()?.toString().trim() ?? '';
    }
    setConcordanceOpen(true);
    if (!quick) showInspector('memory');
    concordanceSeedSeq.current += 1;
    setConcordanceSeed({
      key: concordanceSeedSeq.current,
      query: picked,
      ...(scope ? { scope } : {}),
    });
  }, [quick, showInspector]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (document.querySelector('dialog[open]')) return;
      if (event.code === 'KeyK') {
        event.preventDefault();
        openConcordanceFromSelection();
      } else if (event.code === 'KeyI') {
        event.preventDefault();
        const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
        const preferred = activeEl && activeEl.closest?.('[data-editor-id="review-target"], #review-target') ? 'target' : 'source';
        inspectSelection(preferred);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [openConcordanceFromSelection, inspectSelection]);
  const moveQueryToSource = useCallback((text: string) => {
    if (!text.trim()) return;
    if (doc.replacementNeedsConfirm(canonicalHash)) { setPendingImport({ kind: 'query', text }); return; }
    doc.replaceWithText(text, 'movedQuery');
    sourceEditor.current?.focus();
  }, [doc, canonicalHash]);
  function replaceWithText(text: string, noticeValue?: string) {
    importDialog.current?.close(); setPendingImport(null); doc.replaceWithText(text, noticeValue);
  }
  function replaceWithWorkfile(workfile: PendingWorkfile) {
    importDialog.current?.close(); setPendingImport(null); doc.replaceWithWorkfile(workfile);
  }
  function replaceWithStructured(structured: PendingStructuredImport) {
    importDialog.current?.close(); setPendingImport(null); doc.replaceWithStructured(structured);
  }
  async function importFile(file?: File) {
    const outcome = await doc.importFile(file, { cachedCanonicalHash: canonicalHash });
    if (outcome.status === 'needs_confirm_text') setPendingImport({ kind: 'text', text: outcome.pendingText });
    else if (outcome.status === 'needs_confirm_workfile') setPendingImport({ kind: 'workfile', workfile: outcome.pendingWorkfile });
    else if (outcome.status === 'needs_confirm_structured') setPendingImport({ kind: 'structured', structured: outcome.pendingStructured });
  }
  async function copyTranslation() {
    try { await navigator.clipboard.writeText(target); setCopy({ targetRevision, result: 'done' }); } catch { setCopy({ targetRevision, result: 'failed' }); }
  }
  function save(resolveConflicts: boolean) {
    doc.save({
      resolveConflicts,
      download: downloadFile,
      cachedCanonicalHash: !resolveConflicts ? canonicalHash : null,
      asyncDigest: true,
    });
  }
  function exportProseTxt() { const out = doc.exportProseTxt(); downloadFile(out.filename, out.content, out.mimeType); }

  const summaryParts = useMemo(() => (judged ? summarizeReviewParts(judged.report) : null), [judged]);
  const semanticOn = !!capabilities?.includes('semantic-review-v1');
  const knowledgeOn = !!capabilities?.includes(CAPABILITY_KNOWLEDGE_RETRIEVAL);
  const knowledgeInspectOn = !!capabilities?.includes(CAPABILITY_KNOWLEDGE_INSPECT);
  const localizedTermsOn = !!capabilities?.includes(CAPABILITY_LOCALIZED_TERMS);
  const localizedTermsCandidatesOn = localizedTermsOn && !!capabilities?.includes(CAPABILITY_LOCALIZED_TERMS_CANDIDATES);
  const promptRefsOn = !!capabilities?.includes(CAPABILITY_PROMPT_REFERENCES);
  const inspectedReferences = useMemo(() => {
    const selection = activeInspectTrigger;
    return promptRefsOn && selection?.draft === draft
      ? selectionReferences(draft, selection.side, selection.span, selection.surface, direction,
        documentPromptReference, segmentPromptReferences) : null;
  }, [activeInspectTrigger, promptRefsOn, draft, direction, documentPromptReference, segmentPromptReferences]);
  const contextOn = !!capabilities?.includes(CAPABILITY_DOCUMENT_TRANSLATION);

  const { sourceHighlights, targetHighlights, omittedHighlights } = useMemo(
    () => buildWorkspaceHighlights({
      source: deferred.draft.source,
      target: deferred.draft.target,
      draft: deferred.draft,
      basis: deferred.basis,
      reviewFeatures: deferred.reviewFeatures,
      current: deferred.reportCurrent,
      judged: deferred.judged,
      latest: deferred.latest,
      longDocument: deferred.longDocument,
      long: deferred.semantic.long,
      layer1,
      placed: deferred.semantic.placed,
      activeSemanticId: deferred.activeSemanticId,
    }, quick, source, target, { rules: sm.layers.rules, categories: sm.categories }),
    [quick, deferred, layer1, source, target, sm.layers.rules, sm.categories],
  );

  const subtitleQaView = quick
    ? { status: 'hidden' as const }
    : currentSubtitleQaView({
        structuredFormat,
        documentEpoch,
        sourceRevision,
        targetRevision,
        draft,
        subtitleQa,
        subtitleQaPresetChoice,
      });
  const reviewBadgeCount = (subtitleQaView.status === 'ready' ? subtitleQaView.data.findings.length : 0)
    + (layer1Summary.findings + layer1Summary.omitted)
    + consistencyScan.issues.length
    + (longDocument ? 0 : findingCounts.actionable)
    + layer2.pending
    + reconciled.filter(item => item.status === 'pending').length
    + panelAttention.manualSplits + panelAttention.openPlaces;
  const { setTermbaseOpen } = termbase;
  const { setTmOpen } = tm;
  const selectInspectorTab = useCallback((tab: 'review' | 'terms' | 'memory') => {
    showInspector(tab);
    if (tab === 'terms') setTermbaseOpen(true);
    if (tab === 'memory') setTmOpen(true);
  }, [showInspector, setTermbaseOpen, setTmOpen]);
  // From the editor side: on a narrow screen the panel is below the manuscript, so bring it up.
  const openPanel = useCallback((tab: 'review' | 'terms' | 'memory') => {
    selectInspectorTab(tab);
    requestAnimationFrame(() => {
      const panel = document.getElementById('workspace-inspector');
      if (!panel || panel.hidden) return;
      const stacked = window.matchMedia('(max-width: 1039px)').matches;
      panel.scrollIntoView({ block: stacked ? 'start' : 'nearest' });
      if (stacked) panel.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus({ preventScroll: true });
    });
  }, [selectInspectorTab]);

  // Ensure skip-link and topbar `#terms-title` jumps always reveal and focus `#terms-title`
  // even in manuscript mode when `#inspector-panel-terms` is hidden behind another tab.
  useEffect(() => {
    const focusTermsTitle = () => {
      if (!quick) selectInspectorTab('terms');
      requestAnimationFrame(() => {
        const heading = document.getElementById('terms-title');
        heading?.scrollIntoView({ block: 'start', inline: 'nearest' });
        heading?.focus({ preventScroll: true });
      });
    };
    const onHashChange = () => {
      if (window.location.hash === '#terms-title') focusTermsTitle();
    };
    const onAnchorClick = (event: MouseEvent) => {
      if (!(event.target instanceof Element)) return;
      const anchor = event.target.closest('a[href="#terms-title"]');
      if (!anchor) return;
      focusTermsTitle();
    };
    window.addEventListener('hashchange', onHashChange);
    document.addEventListener('click', onAnchorClick);
    return () => {
      window.removeEventListener('hashchange', onHashChange);
      document.removeEventListener('click', onAnchorClick);
    };
  }, [quick, selectInspectorTab]);

  const onReturnToSelection = useMemo(() => (lookupOrigin?.draft === draft ? () => {
    lookupRequestManager.set(null);
    setLookupPersisted(prev => ({ ...prev, terms: prev.terms.kind === 'loading' ? { kind: 'idle' } : prev.terms,
      localizedTerms: prev.localizedTerms?.kind === 'loading' ? { kind: 'idle' } : prev.localizedTerms }));
    jumpTo(lookupOrigin.side, lookupOrigin.span);
    setLookupOrigin(null);
  } : undefined), [lookupOrigin, draft, lookupRequestManager, jumpTo]);
  const { loadSelfhostTm } = tm;
  const onRetryLoadTm = useMemo(
    () => (selfHosted ? () => { void loadSelfhostTm(); } : undefined),
    [selfHosted, loadSelfhostTm],
  );
  const onSelectTmSegment = useCallback(
    (index: number) => { setTmCursor({ kind: 'index', index }); },
    [setTmCursor],
  );
  const onAutoPropagateOnConfirmChange = useCallback(
    (enabled: boolean) => { doc.setAutoPropagateOnConfirm(enabled); },
    [doc],
  );

  const sharedTools = useMemo<SharedToolsProps>(() => ({
    source,
    effectiveTermbaseDirection: termbase.effectiveTermbaseDirection,
    localizedTermsOn, localizedTermsCandidatesOn,
    lookupPersisted, onLookupPersistedChange: updateLookup, lookupRequestManager,
    onReturnToSelection,
    onSeedLocalizedTermbase: termbase.seedLocalizedTermbaseDraft,
    knowledgeOn, knowledgePersisted, onKnowledgePersistedChange: setKnowledgePersisted, knowledgeRequestManager,
    onInsertTerm: insertTerm, onMoveQueryToSource: moveQueryToSource,
    termbaseEntries: termbase.termbaseEntries, onTermbaseEntriesChange: termbase.setTermbaseEntries,
    onTermbaseSavedBaseline: termbase.markTermbaseSaved,
    termbaseOpen: termbase.termbaseOpen, onTermbaseOpenChange: termbase.setTermbaseOpen,
    termbaseDraftSeed: termbase.termbaseDraftSeed, termbaseFeedback: termbase.termbaseFeedback,
    myTermsPersisted, onMyTermsPersistedChange: setMyTermsPersisted,
    knownOfficialTerms,
    activeTmSegment: tm.activeTmSegment, tmAlignmentStatus: tm.tmAlignmentStatus,
    reviewPairs: source && target ? reviewPairs : undefined,
    currentTermsDbRevision: tm.tmDisplayBasis.currentTermsDbRevision, currentGameVersion: tm.tmDisplayBasis.currentGameVersion,
    getDisplayTmBasis: tm.getDisplayTmBasis, getConfirmTmBasis: tm.getConfirmTmBasis,
    tmDictionaryStatus: tm.tmDictionaryStatus, selfHosted, tmStorageState: tm.tmStorageState,
    onRetryLoadTm,
    tmPersistence: tm.tmPersistence, tmEntries: tm.tmEntries, onTmEntriesChange: tm.setTmEntries,
    onTmSavedBaseline: tm.markTmSaved,
    onApplyMemorySuggestion: tm.applyMemorySuggestion, onSelectTmSegment,
    tmOpen: tm.tmOpen, onTmOpenChange: tm.setTmOpen,
    concordanceOpen, onConcordanceOpenChange: setConcordanceOpen,
    concordanceSeed, concordancePersisted, onConcordancePersistedChange: setConcordancePersisted,
    concordanceRequestManager, onInsertConcordanceTarget: insertConcordanceTarget,
    documentEpoch,
    getSnapshotStamp: tm.getSnapshotStamp,
    getTermPromoteContext: tm.getTermPromoteContext,
    onConfirmedTmSegment: tm.handleConfirmedSegment,
    autoPropagateOnConfirm,
    onAutoPropagateOnConfirmChange,
    onPromoteTerm: termbase.promoteToTermbase,
  }), [
    source,
    termbase.effectiveTermbaseDirection,
    localizedTermsOn, localizedTermsCandidatesOn,
    lookupPersisted, updateLookup, lookupRequestManager,
    onReturnToSelection,
    termbase.seedLocalizedTermbaseDraft,
    knowledgeOn, knowledgePersisted, knowledgeRequestManager,
    insertTerm, moveQueryToSource,
    termbase.termbaseEntries, termbase.setTermbaseEntries,
    termbase.markTermbaseSaved,
    termbase.termbaseOpen, termbase.setTermbaseOpen,
    termbase.termbaseDraftSeed, termbase.termbaseFeedback,
    myTermsPersisted,
    knownOfficialTerms,
    tm.activeTmSegment, tm.tmAlignmentStatus, reviewPairs, target,
    tm.tmDisplayBasis.currentTermsDbRevision, tm.tmDisplayBasis.currentGameVersion,
    tm.getDisplayTmBasis, tm.getConfirmTmBasis,
    tm.tmDictionaryStatus, selfHosted, tm.tmStorageState,
    onRetryLoadTm,
    tm.tmPersistence, tm.tmEntries, tm.setTmEntries,
    tm.markTmSaved,
    tm.applyMemorySuggestion, onSelectTmSegment,
    tm.tmOpen, tm.setTmOpen,
    concordanceOpen,
    concordanceSeed, concordancePersisted,
    concordanceRequestManager, insertConcordanceTarget,
    documentEpoch,
    tm.getSnapshotStamp,
    tm.getTermPromoteContext,
    tm.handleConfirmedSegment,
    autoPropagateOnConfirm,
    onAutoPropagateOnConfirmChange,
    termbase.promoteToTermbase,
  ]);

  const reviewTrackSourceLength = useMemo(
    () => scalarLength(effectiveReviewDraft.draft.source),
    [effectiveReviewDraft.draft.source],
  );
  const reviewTrackTargetLength = useMemo(
    () => scalarLength(effectiveReviewDraft.draft.target),
    [effectiveReviewDraft.draft.target],
  );
  const reviewDirection = directionOf(effectiveReviewDraft.draft);
  const termTrack = useCallback((longTerms: ReactNode): ReactNode => <WorkspaceTermTrack
    lang={lang} doc={doc} latest={latest} judged={judged} summaryParts={summaryParts} comparison={comparison}
    current={current} source={effectiveReviewDraft.draft.source} target={effectiveReviewDraft.draft.target}
    direction={reviewDirection}
    sourceLength={reviewTrackSourceLength} targetLength={reviewTrackTargetLength}
    sourceCompatible={sourceCompatible} phase={phase} verdictFilter={verdictFilter} onVerdictFilterChange={handleVerdictFilterChange}
    visibleFindings={visibleFindings} findingCounts={findingCounts} activeFindingId={activeFindingId}
    activeVisibleIndex={activeVisibleIndex} onSelectFinding={selectFinding} onJumpTo={jumpTo}
    onOpenRevision={rev.openRevision} termbaseEntries={termbase.termbaseEntries}
    onPromoteToTermbase={termbase.promoteToTermbase} longTerms={longTerms}
    checkDisabled={!validInput || phase === 'loading' || translating || reviewsClosed}
    onCheck={withChoices => void doc.check(withChoices, { reviewsClosed })}
  />, [
    lang, doc, latest, judged, summaryParts, comparison, current,
    effectiveReviewDraft.draft.source, effectiveReviewDraft.draft.target, reviewDirection,
    reviewTrackSourceLength, reviewTrackTargetLength,
    sourceCompatible, phase, verdictFilter, handleVerdictFilterChange,
    visibleFindings, findingCounts, activeFindingId, activeVisibleIndex,
    selectFinding, jumpTo, rev.openRevision, termbase.termbaseEntries, termbase.promoteToTermbase,
    validInput, translating, reviewsClosed,
  ]);

  const translateAll = () => {
    setCopy(null);
    const { draft } = doc.getSnapshot();
    if (doc.retranslationNeedsConfirm()) setPendingImport({ kind: 'retranslate', own: doc.retranslationReplaces(), draft });
    else if (draft.target.trim()) void doc.retranslate({ translationClosed });
    else void doc.translateInReview({ translationClosed });
  };
  const translateSegment = useCallback((view: PairView | TranslationPart) => {
    if (doc.retranslationNeedsConfirm(view)) setPendingImport({ kind: 'retranslate', own: doc.retranslationReplaces(view), segment: view, draft: doc.getSnapshot().draft });
    else void doc.translatePair(view);
  }, [doc]);

  return <section className="document-workspace" data-mode={workspaceMode} aria-labelledby="workspace-title">
    <WorkspaceDialogs
      lang={lang} direction={direction} target={target} phase={phase} translating={translating}
      holdsWork={holdsWork} saveView={saveView} manuscriptSavedLocally={manuscriptSavedLocally} sidebarUnsaved={sidebarUnsaved} error={error} errorTextValue={errorTextValue}
      revision={rev.revision} revisionDialog={rev.revisionDialog} fragmentBox={rev.fragmentBox}
      onUpdateRevision={rev.updateRevision} onCancelRevision={() => rev.cancelRevision()} onConfirmRevision={rev.confirmRevision}
      leaveDialog={leaveDialog} stayLeaveButton={stayLeaveButton} onDismissLeave={() => setPendingLeaveUrl(null)}
      onSave={save} onExportProseTxt={exportProseTxt} onLeaveAnyway={leaveAnyway}
      pendingImport={pendingImport} importDialog={importDialog} keepImportButton={keepImportButton}
      onCancelImport={() => setPendingImport(null)}
      onConfirmImport={pending => {
        if (pending.kind === 'retranslate') {
          importDialog.current?.close();
          setPendingImport(null);
          if (doc.getSnapshot().draft !== pending.draft || doc.translationClosed(pool, pending.segment)) return;
          void (pending.segment ? doc.translatePair(pending.segment, pending.draft) : doc.retranslate());
        }
        else if (pending.kind === 'text') replaceWithText(pending.text);
        else if (pending.kind === 'query') { replaceWithText(pending.text, 'movedQuery'); sourceEditor.current?.focus(); }
        else if (pending.kind === 'structured' || pending.kind === 'structured_columns') replaceWithStructured(pending.structured);
        else {
          replaceWithWorkfile(pending.workfile);
          if (pending.localRecord) localDraft.markConfirmedRestore(pending.localRecord);
        }
      }}
    />
    <header className="workspace-head">
      <div className="workspace-heading">
        <h1 id="workspace-title" tabIndex={-1}>{m.hero.title}<span>{m.hero.titleAccent}</span></h1>
      </div>
      <div className="mode-switch" role="group" aria-label={w.modeAria}>
        <button type="button" aria-pressed={quick} disabled={!quick && longDocument} title={!quick && longDocument ? w.modeQuickLocked : undefined} onClick={() => doc.setWorkspaceMode('quick')}>{w.modeQuick}</button>
        <button type="button" aria-pressed={!quick} onClick={() => doc.setWorkspaceMode('manuscript')}>{w.modeManuscript}</button>
      </div>
    </header>
    <div className="workspace-grid">
      <div className="manuscript-workspace">
        <WorkspaceEditorPane onJumpTo={jumpTo} onTranslateSegment={translateSegment}
          pairingOpen={pairingFor === resetSignal} setPairing={setPairing}
          lang={lang} doc={doc} pool={pool} quick={quick}
          promptRefsOn={promptRefsOn} contextOn={contextOn} semanticOn={semanticOn}
          sourceLength={sourceLength} charCountText={charCountText}
          validInput={validInput} reviewsClosed={reviewsClosed} translationClosed={translationClosed}
          semanticRunActive={semanticRunActive} holdsWork={holdsWork} basisChanged={basisChanged}
          waitedSeconds={waitedSeconds} copied={copy?.targetRevision === targetRevision ? copy.result : null} saveStateText={saveStateText}
          localDraft={localDraft.status === 'saved' && holdsWork && !manuscriptSavedLocally
            ? { ...localDraft, status: 'saving' } : localDraft}
          noticeText={noticeText} errorTextValue={errorTextValue} errorDetails={errorDetails}
          termbaseFeedback={termbase.termbaseFeedback} editorLayout={editorLayout}
          onToggleEditorLayout={() => setEditorLayout(prev => (prev === 'split' ? 'stacked' : 'split'))}
          syncScroll={syncScroll} onToggleSyncScroll={() => setSyncScroll(value => !value)}
          markdownPreview={markdownPreview} onToggleMarkdownPreview={toggleMarkdownPreview}
          onLookupSelection={lookupSelection}
          onInspectSelection={inspectSelection}
          onHighlightClick={handleHighlightClick}
          onPromoteSelection={() => termbase.promoteSelectionToTermbase(() => sourceEditor.current?.selection() ?? null, () => targetEditor.current?.selection() ?? null)}
          onConcordanceSelection={openConcordanceFromSelection}
          sourceHighlights={sourceHighlights} targetHighlights={targetHighlights} omittedHighlights={omittedHighlights}
          sourceEditor={sourceEditor} targetEditor={targetEditor} fileBox={fileBox}
          onSubmit={(e: FormEvent) => {
            e.preventDefault(); setAskedToCheck(documentOf(draft).revision); openPanel('review'); void doc.check(true, { reviewsClosed });
            // The check button gives way to the panel's own button, which takes over the focus.
            requestAnimationFrame(() => document.querySelector<HTMLElement>('[data-testid="review-toggle"]')?.focus({ preventScroll: true }));
          }}
          reviewOpen={reviewOpen} reviewCount={reviewBadgeCount} onOpenPanel={openPanel}
          manualSplits={showMismatch ? panelAttention.manualSplits : 0}
          manualDetail={showMismatch ? panelAttention.manualDetail : null}
          onToggleReview={() => {
            if (reviewOpen) { setInspectorOpen({ epoch: documentEpoch, open: false }); return; }
            setAskedToCheck(documentOf(draft).revision);
            openPanel('review');
          }}
          hasPersonalEntries={termbase.termbaseEntries.length + tm.tmEntries.length > 0}
          onTranslate={translateAll}
          onEditorScroll={handleEditorScroll}
          onCursorChange={(side, offset) => {
            if (side === 'source') lastSourceCaretRef.current = offset;
            if (side === 'target') lastTargetCaretRef.current = offset;
            tm.setTmCursor(prev => (prev?.kind === 'offset' && prev.side === side && prev.offset === offset ? prev : { kind: 'offset', side, offset }));
          }}
          onEditSide={editSide} onCopyTranslation={() => void copyTranslation()}
          onImportFile={file => void importFile(file)}
          onClearDraft={() => {
            if (!doc.clearDraft()) return;
            // Starting another quick message leaves a previously saved manuscript available for recovery.
            if (!quick) localDraft.deleteOwnDraft();
            sourceEditor.current?.focus();
          }}
          onSave={save} onSaveCompatible={target => { const out = doc.saveCompatibleCopy(target ? { target } : undefined); if (out) downloadFile(out.filename, out.content, out.mimeType); }} onExportProseTxt={exportProseTxt}
          onExportTxt={() => { const out = doc.exportTxt(); downloadFile(out.filename, out.content, out.mimeType); }}
          onExportStructured={bilingual => {
            void doc.exportStructured({ bilingual }).then(out => {
              if (out) downloadFile(out.filename, out.content, out.mimeType);
            });
          }}
          onExportProofsheet={delimiter => {
            const proofsheetStamp: SegmentRowSnapshotStamp = consistencyMatchesLive && consistencyState !== null
              ? captureSegmentRowSnapshotStamp(consistencyState)
              : segmentRowStamp;
            const proofsheetStale = !isSegmentRowSnapshotCurrent(
              { documentEpoch, sourceRevision, targetRevision, draft },
              proofsheetStamp,
            ) || (hasConsistencyContent && !consistencyMatchesLive);
            void doc.exportProofsheet({
              delimiter: delimiter ?? ',',
              headerLocale: lang === 'zh' ? 'zh' : 'en',
              consistencyScan,
              layer1,
              notesStale: proofsheetStale,
              notesStamp: proofsheetStamp,
              lang,
            }).then(out => {
              if (out) downloadFile(out.filename, out.content, out.mimeType);
            });
          }}
          onChangeStructuredColumns={(sourceCol, targetCol) => {
            void doc.setStructuredCsvColumns(sourceCol, targetCol).then(outcome => {
              if (outcome.status === 'needs_confirm') {
                setPendingImport({ kind: 'structured_columns', structured: outcome.pendingStructured });
              }
            });
          }}
          onExportResult={() => { const out = doc.exportResult(); downloadFile(out.filename, out.content, out.mimeType); }}
          onExportMarkdown={() => { const out = doc.exportMarkdown(lang); downloadFile(out.filename, out.content, out.mimeType); }}
        />
        {!quick && <WorkspaceInspector
          lang={lang} doc={doc} reviewDraft={effectiveReviewDraft} pool={pool} inspectorTab={activeTab}
          open={reviewOpen} onReveal={reviewOpen ? undefined : () => showInspector('review')} onAttentionChange={reportAttention}
          onSelectTab={selectInspectorTab} reviewBadgeCount={reviewBadgeCount} reconciled={reconciled}
          readyCount={ready.length}
          scanReady={consistencyScanReady}
          retryScan={retryScan}
          consistencyScan={consistencyScan} consistencyScanError={consistencyScanError}
          onJumpTo={jumpTo} termTrack={termTrack}
          onPromoteToTermbase={termbase.promoteToTermbase} onActiveSemanticChange={setActiveSemanticId}
          segmentStatusRows={segmentStatusRows} segmentRowStamp={segmentRowStamp} segmentRowsStale={segmentRowsStale}
          tmBatchBusy={tm.tmBatchBusy}
          onTranslateSegment={translateSegment}
          onConfirmSegment={tm.confirmSegment} onBatchConfirmSegments={tm.batchConfirmSegments}
          tools={sharedTools}
        />}
      </div>
      {quick && <WorkspaceQuickSide tools={sharedTools} />}
    </div>
    <RuntimeStatus saveView={saveView} reportCommit={latest?.report.dictionary.source_commit ?? null} />
    {activeInspectTrigger && (
      <ContextPopover
        key={activeInspectTrigger.key}
        lang={lang}
        trigger={activeInspectTrigger}
        supplied={inspectedReferences}
        stale={draft !== activeInspectTrigger.draft}
        direction={direction}
        autoDirection={draft.direction === null}
        quick={quick}
        knowledgeInspectOn={knowledgeInspectOn}
        knowledgeQueryOn={knowledgeOn}
        termbaseEntries={termbase.termbaseEntries}
        tmEntries={tm.tmEntries}
        onClose={() => setInspectState(null)}
        onJumpTo={jumpTo}
        onPromoteToTermbase={termbase.promoteToTermbase}
        onApplyTargetSpans={(spans, replacement) => doc.getSnapshot().draft === activeInspectTrigger.draft
          ? doc.applyTargetSpansReplacement(spans, replacement) : { appliedCount: 0, firstSpan: null }}
      />
    )}
  </section>;
}
