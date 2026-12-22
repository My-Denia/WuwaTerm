'use client';

import { memo, useMemo, useRef, useState, type Dispatch, type KeyboardEvent, type ReactNode, type SetStateAction } from 'react';
import type { ConsistencyPropagationRequest, ConsistencyScanResult, OfficialTermIndex } from '../../../lib/consistency-lqa';
import { fill, msg } from '../../../lib/messages';
import type { PoolView } from '../../../lib/runtime-store';
import { semanticMsg } from '../../../lib/semantic-messages';
import type { structureSummary } from '../../../lib/structure-layer';
import type { PromoteResult, TermbaseDirection, TermbaseEntry, TermbaseKind } from '../../../lib/termbase';
import type { TmActiveSegment, TmSegmentAlignmentStatus } from '../../../lib/tm-segment';
import type { TmLexicalTermReference } from '../../../lib/tm-term-promote';
import type { TmDirection, TmEntry } from '../../../lib/translation-memory';
import type { UiLanguage } from '../../../lib/ui-language';
import { isLocalCore } from '../../../lib/ui-runtime';
import { shallowEqual, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { selectInspectorState } from '../../../lib/workbench-selector';
import { currentSubtitleQaView, type WorkbenchController, type WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { isRunActive } from '../../../lib/workbench-store';
import type { Draft, Span } from '../../../lib/workbench-model';
import type { SegmentRowSnapshotStamp, SegmentStatusRow } from '../../../lib/workbench-segment-filter';
import {
  ConcordancePanel,
  type ConcordancePersisted,
  type ConcordanceRequestManager,
  type ConcordanceSeed,
} from '../concordance-panel';
import { KnowledgeLookup, type KnowledgeLookupPersisted, type KnowledgeLookupRequestManager } from '../knowledge-lookup';
import { MyMemory, type ApplySuggestionOutcome, type TmDictionaryStatusView, type TmPersistenceAdapter } from '../my-memory';
import { MyTerms, type MyTermsPersisted, type TermbaseDraftSeed, type TermbaseExternalFeedback } from '../my-terms';
import { QuickTermLookup, type TermSeed, type QuickTermLookupPersisted, type QuickTermLookupRequestManager } from '../quick-term-lookup';
import { ConsistencyLqaLayer, StructureLayer, SubtitleQaLayer, TargetedReviewLayer } from '../review-layers';
import { SemanticWorkbench } from '../semantic-workbench';
import { EntityProfilesCard } from './entity-profiles-card';
import { ConsistencyPreview } from './consistency-preview';
import { SegmentFilterBar } from './segment-filter-bar';

export type SharedToolsProps = {
  source: string;
  effectiveTermbaseDirection: TermbaseDirection;
  localizedTermsOn: boolean;
  localizedTermsCandidatesOn: boolean;
  lookupPersisted: QuickTermLookupPersisted;
  onLookupPersistedChange: (next: QuickTermLookupPersisted) => void;
  lookupRequestManager: QuickTermLookupRequestManager;
  onReturnToSelection?: () => void;
  onSeedLocalizedTermbase: (item: TermSeed) => void;
  knowledgeOn: boolean;
  knowledgePersisted: KnowledgeLookupPersisted;
  onKnowledgePersistedChange: Dispatch<SetStateAction<KnowledgeLookupPersisted>>;
  knowledgeRequestManager: KnowledgeLookupRequestManager;
  onInsertTerm: (text: string) => void;
  onMoveQueryToSource: (text: string) => void;
  termbaseEntries: TermbaseEntry[];
  onTermbaseEntriesChange: Dispatch<SetStateAction<TermbaseEntry[]>>;
  onTermbaseSavedBaseline?: (entries: readonly TermbaseEntry[]) => void;
  termbaseOpen: boolean;
  onTermbaseOpenChange: Dispatch<SetStateAction<boolean>>;
  termbaseDraftSeed: TermbaseDraftSeed | null;
  termbaseFeedback: TermbaseExternalFeedback | null;
  myTermsPersisted: MyTermsPersisted;
  onMyTermsPersistedChange: Dispatch<SetStateAction<MyTermsPersisted>>;
  knownOfficialTerms: OfficialTermIndex;
  activeTmSegment: TmActiveSegment;
  tmAlignmentStatus: TmSegmentAlignmentStatus;
  currentTermsDbRevision: string | null;
  currentGameVersion: string | null;
  getDisplayTmBasis: () => { currentTermsDbRevision: string | null; currentGameVersion: string | null };
  getConfirmTmBasis: () => { currentTermsDbRevision: string | null; currentGameVersion: string | null };
  tmDictionaryStatus: TmDictionaryStatusView;
  selfHosted: boolean;
  tmStorageState: 'idle' | 'loading' | 'ready' | 'error';
  onRetryLoadTm?: () => void;
  tmPersistence?: TmPersistenceAdapter;
  tmEntries: TmEntry[];
  onTmEntriesChange: Dispatch<SetStateAction<TmEntry[]>>;
  onTmSavedBaseline?: (entries: readonly TmEntry[]) => void;
  onApplyMemorySuggestion: (text: string) => ApplySuggestionOutcome | boolean | void;
  onSelectTmSegment: (index: number) => void;
  tmOpen: boolean;
  onTmOpenChange: Dispatch<SetStateAction<boolean>>;
  concordanceOpen: boolean;
  onConcordanceOpenChange: Dispatch<SetStateAction<boolean>>;
  concordanceSeed: ConcordanceSeed | null;
  concordancePersisted: ConcordancePersisted;
  onConcordancePersistedChange: Dispatch<SetStateAction<ConcordancePersisted>>;
  concordanceRequestManager: ConcordanceRequestManager;
  onInsertConcordanceTarget: (text: string) => void;
  documentEpoch: number;
  getDocumentEpoch: () => number;
  getSnapshotStamp: () => SegmentRowSnapshotStamp;
  getTermPromoteContext: (direction: TmDirection, sourceText: string) => {
    beforeTarget: string | null;
    promptReferences: readonly TmLexicalTermReference[];
  };
  onConfirmedTmBaseline: (direction: TmDirection, sourceText: string, targetText: string, expectedEpoch?: number) => void;
  onConfirmedTmSegment: (info: {
    segmentIndex: number;
    sourceText: string;
    targetText: string;
    entries: readonly TmEntry[];
    expectedStamp: SegmentRowSnapshotStamp;
  }) => void;
  autoPropagateOnConfirm: boolean;
  onAutoPropagateOnConfirmChange: (enabled: boolean) => void;
  onPromoteTerm: (candidate: {
    source: string;
    target: string;
    direction: TmDirection;
    kind: TermbaseKind;
    replaceSameSource?: boolean;
  }) => PromoteResult;
};

function LookupPanel({ quick, embedded, tools }: { quick: boolean; embedded?: boolean; tools: SharedToolsProps }) {
  return <QuickTermLookup
    quick={quick}
    embedded={embedded}
    localizedTermsOn={tools.localizedTermsOn}
    localizedTermsCandidatesOn={tools.localizedTermsCandidatesOn}
    persisted={tools.lookupPersisted}
    onPersistedChange={tools.onLookupPersistedChange}
    requestManager={tools.lookupRequestManager}
    onInsert={tools.onInsertTerm}
    onUseQuery={tools.onMoveQueryToSource}
    onSeedTermbase={tools.onSeedLocalizedTermbase}
  />;
}

function KnowledgePanel({ quick, embedded, tools }: { quick: boolean; embedded?: boolean; tools: SharedToolsProps }) {
  return <KnowledgeLookup
    enabled={tools.knowledgeOn}
    quick={quick}
    embedded={embedded}
    persisted={tools.knowledgePersisted}
    onPersistedChange={tools.onKnowledgePersistedChange}
    requestManager={tools.knowledgeRequestManager}
  />;
}

function TermsPanel({ tools, onPreview }: { tools: SharedToolsProps; onPreview?: (entry: TermbaseEntry) => void }) {
  return <MyTerms
    onPreview={onPreview}
    source={tools.source}
    direction={tools.effectiveTermbaseDirection}
    entries={tools.termbaseEntries}
    setEntries={tools.onTermbaseEntriesChange}
    open={tools.termbaseOpen}
    onOpenChange={tools.onTermbaseOpenChange}
    draftSeed={tools.termbaseDraftSeed}
    externalFeedback={tools.termbaseFeedback}
    persisted={tools.myTermsPersisted}
    onPersistedChange={tools.onMyTermsPersistedChange}
    onSavedBaseline={tools.onTermbaseSavedBaseline}
    knownOfficialTerms={tools.knownOfficialTerms}
  />;
}

function MemoryPanel({ tools, showPreview }: { tools: SharedToolsProps; showPreview?: boolean }) {
  return <MyMemory
    showPreview={showPreview}
    sourceText={tools.activeTmSegment.sourceText}
    targetText={tools.activeTmSegment.targetText}
    prevSource={tools.activeTmSegment.prevSource}
    nextSource={tools.activeTmSegment.nextSource}
    segmentIndex={tools.activeTmSegment.index}
    segmentTotal={tools.activeTmSegment.total}
    alignmentStatus={tools.tmAlignmentStatus}
    direction={tools.effectiveTermbaseDirection}
    currentTermsDbRevision={tools.currentTermsDbRevision}
    currentGameVersion={tools.currentGameVersion}
    getDisplayBasis={tools.getDisplayTmBasis}
    getConfirmBasis={tools.getConfirmTmBasis}
    dictionaryStatus={tools.tmDictionaryStatus}
    storageMode={tools.selfHosted ? 'selfhost_sqlite' : 'public_memory'}
    storageState={tools.tmStorageState}
    onRetryLoad={tools.onRetryLoadTm}
    persistence={tools.tmPersistence}
    entries={tools.tmEntries}
    setEntries={tools.onTmEntriesChange}
    onSavedBaseline={tools.onTmSavedBaseline}
    onApplySuggestion={tools.onApplyMemorySuggestion}
    onSelectSegment={tools.onSelectTmSegment}
    open={tools.tmOpen}
    onOpenChange={tools.onTmOpenChange}
    termbaseEntries={tools.termbaseEntries}
    documentEpoch={tools.documentEpoch}
    getDocumentEpoch={tools.getDocumentEpoch}
    getSnapshotStamp={tools.getSnapshotStamp}
    getTermPromoteContext={tools.getTermPromoteContext}
    onConfirmedBaseline={tools.onConfirmedTmBaseline}
    onConfirmedSegment={tools.onConfirmedTmSegment}
    autoPropagateOnConfirm={tools.autoPropagateOnConfirm}
    onAutoPropagateOnConfirmChange={tools.onAutoPropagateOnConfirmChange}
    onPromoteTerm={tools.onPromoteTerm}
  />;
}

function ConcordanceSection({ embedded, tools }: { embedded?: boolean; tools: SharedToolsProps }) {
  return <ConcordancePanel
    entries={tools.tmEntries}
    preferredDirection={tools.effectiveTermbaseDirection}
    knowledgeOn={tools.knowledgeOn}
    embedded={embedded}
    open={tools.concordanceOpen}
    onOpenChange={tools.onConcordanceOpenChange}
    seed={tools.concordanceSeed}
    persisted={tools.concordancePersisted}
    onPersistedChange={tools.onConcordancePersistedChange}
    requestManager={tools.concordanceRequestManager}
    onInsertTarget={tools.onInsertConcordanceTarget}
  />;
}

export function WorkspaceQuickSide({ tools }: { tools: SharedToolsProps }) {
  const local = isLocalCore();
  return <div className="workspace-side">
    <LookupPanel quick tools={tools} />
    {!local && <KnowledgePanel quick tools={tools} />}
    <TermsPanel tools={tools} />
    {local && <MemoryPanel tools={tools} showPreview />}
    {local && <KnowledgePanel quick tools={tools} />}
    <ConcordanceSection tools={tools} />
    {!local && <MemoryPanel tools={tools} />}
  </div>;
}

export type InspectorReviewDraft = {
  documentEpoch: number;
  sourceRevision: number;
  targetRevision: number;
  draft: Draft;
};

type InspectorProps = {
  lang: UiLanguage;
  doc: WorkbenchController;
  reviewDraft: InspectorReviewDraft;
  pool: PoolView;
  inspectorTab: 'review' | 'terms' | 'memory';
  onSelectTab: (tab: 'review' | 'terms' | 'memory') => void;
  reviewBadgeCount: number;
  reconciled: { status: string; reason: string; code?: string; resolution: unknown }[];
  readyCount: number;
  structureOn: boolean;
  semanticOn: boolean;
  longDocLedgerOn: boolean;
  layer1Summary: ReturnType<typeof structureSummary>;
  scanReady: boolean;
  retryScan: () => void;
  consistencyScan: ConsistencyScanResult;
  consistencyScanError?: boolean;
  layer2: { listed: number; pending: number; high: number; medium: number; low: number; covered: number };
  termTotal: number;
  ambiguousTotal: number;
  onJumpTo: (side: 'source' | 'target', span: Span) => void;
  termTrack: (longTerms: ReactNode) => ReactNode;
  onPromoteToTermbase: (item: { source: string; target: string; direction?: TermbaseDirection }) => void;
  onActiveSemanticChange: (id: string | null) => void;
  segmentStatusRows: readonly SegmentStatusRow[];
  segmentRowStamp: SegmentRowSnapshotStamp;
  segmentRowsStale: boolean;
  tmBatchBusy: boolean;
  onConfirmSegment: (
    row: SegmentStatusRow,
    stamp: SegmentRowSnapshotStamp,
  ) => Promise<{ ok: true; status: 'added' | 'updated' } | { ok: false; error: string }>;
  onBatchConfirmSegments: (
    rows: readonly SegmentStatusRow[],
    stamp: SegmentRowSnapshotStamp,
  ) => Promise<{
    confirmedCount: number;
    stoppedError: 'list_full' | 'list_too_large' | 'storage_error' | 'stale_snapshot' | null;
  }>;
  tools: SharedToolsProps;
};

const INSPECTOR_TABS = ['review', 'terms', 'memory'] as const;
const selectPreviewSnapshot = (s: WorkbenchSnapshot) => s;

function ConsistencyPreviewBridge({
  doc,
  lang,
  request,
  official,
  scan,
  scanError,
  entries,
  reviewDisabled,
  pending,
  onClose,
  onRetry,
}: {
  doc: WorkbenchController;
  lang: UiLanguage;
  request: ConsistencyPropagationRequest;
  official: OfficialTermIndex;
  scan: ConsistencyScanResult | null;
  scanError: boolean;
  entries: readonly TermbaseEntry[];
  reviewDisabled: boolean;
  pending: boolean;
  onClose: () => void;
  onRetry: () => void;
}) {
  const liveSnapshot = useWorkbenchSelector(doc, selectPreviewSnapshot);
  return (
    <ConsistencyPreview
      doc={doc}
      snapshot={liveSnapshot}
      lang={lang}
      request={request}
      official={official}
      scan={scan}
      scanError={scanError}
      entries={entries}
      reviewDisabled={reviewDisabled}
      pending={pending}
      onClose={onClose}
      onRetry={onRetry}
    />
  );
}

export const WorkspaceInspector = memo(function WorkspaceInspector({
  lang,
  doc,
  reviewDraft,
  pool,
  inspectorTab,
  onSelectTab,
  reviewBadgeCount,
  reconciled,
  readyCount,
  structureOn,
  semanticOn,
  longDocLedgerOn,
  layer1Summary,
  scanReady, retryScan, consistencyScan,
  consistencyScanError = false,
  layer2,
  termTotal,
  ambiguousTotal,
  onJumpTo,
  termTrack,
  onPromoteToTermbase,
  onActiveSemanticChange,
  segmentStatusRows,
  segmentRowStamp,
  segmentRowsStale,
  tmBatchBusy,
  onConfirmSegment,
  onBatchConfirmSegments,
  tools,
}: InspectorProps) {
  const m = msg(lang);
  const w = m.workspace;
  const sm = semanticMsg(lang);
  const inspectorSlice = useWorkbenchSelector(doc, selectInspectorState, shallowEqual);
  const snapshot = useMemo<WorkbenchSnapshot>(() => ({
    ...doc.getSnapshot(),
    ...inspectorSlice,
    draft: reviewDraft.draft,
    documentEpoch: reviewDraft.documentEpoch,
    sourceRevision: reviewDraft.sourceRevision,
    targetRevision: reviewDraft.targetRevision,
  }), [doc, inspectorSlice, reviewDraft]);
  const { choices, semantic, phase } = inspectorSlice;
  const subtitleQaView = currentSubtitleQaView(snapshot);
  const isSrt = subtitleQaView.status !== 'hidden';
  const [preview, setPreview] = useState<{ request: ConsistencyPropagationRequest; key: number } | null>(null);
  const tabRefs = useRef<Record<'review' | 'terms' | 'memory', HTMLButtonElement | null>>({
    review: null,
    terms: null,
    memory: null,
  });
  function openPreview(request: ConsistencyPropagationRequest) {
    setPreview(prev => ({ request, key: (prev?.key ?? 0) + 1 }));
    onSelectTab('review');
  }
  function handleTabKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const idx = INSPECTOR_TABS.indexOf(inspectorTab);
    let nextTab: 'review' | 'terms' | 'memory' | null = null;
    if (event.key === 'ArrowRight') nextTab = INSPECTOR_TABS[(idx + 1) % INSPECTOR_TABS.length]!;
    else if (event.key === 'ArrowLeft') nextTab = INSPECTOR_TABS[(idx - 1 + INSPECTOR_TABS.length) % INSPECTOR_TABS.length]!;
    else if (event.key === 'Home') nextTab = INSPECTOR_TABS[0];
    else if (event.key === 'End') nextTab = INSPECTOR_TABS[INSPECTOR_TABS.length - 1]!;
    if (!nextTab) return;
    event.preventDefault();
    onSelectTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  }
  const reviewActive = inspectorTab === 'review';
  const reasonText = (item: { reason: string; code?: string }) =>
    ((m.choiceReasons as Record<string, string>)[item.code ?? ''] ?? item.reason);
  const scrollTo = (selector: string) => document.querySelector(selector)?.scrollIntoView({ block: 'start' });

  return <aside className="manuscript-review-pane workspace-inspector" aria-label={w.inspectorAria}>
    <div className="inspector-tabs" role="tablist" aria-label={w.inspectorAria} data-testid="inspector-tabs" onKeyDown={handleTabKeyDown}>
      <button
        ref={el => { tabRefs.current.review = el; }}
        type="button"
        role="tab"
        id="inspector-tab-review"
        tabIndex={inspectorTab === 'review' ? 0 : -1}
        aria-selected={inspectorTab === 'review'}
        aria-controls="inspector-panel-review"
        data-inspector-tab="review"
        onClick={() => onSelectTab('review')}
      >
        <span>{w.inspectorReview}</span>
        {reviewBadgeCount > 0 && <span className="inspector-badge">{reviewBadgeCount}</span>}
      </button>
      <button
        ref={el => { tabRefs.current.terms = el; }}
        type="button"
        role="tab"
        id="inspector-tab-terms"
        tabIndex={inspectorTab === 'terms' ? 0 : -1}
        aria-selected={inspectorTab === 'terms'}
        aria-controls="inspector-panel-terms"
        data-inspector-tab="terms"
        onClick={() => onSelectTab('terms')}
      >
        <span>{w.inspectorTerms}</span>
        {(tools.termbaseEntries.length + snapshot.entityProfiles.length) > 0 && (
          <span className="inspector-badge">{tools.termbaseEntries.length + snapshot.entityProfiles.length}</span>
        )}
      </button>
      <button
        ref={el => { tabRefs.current.memory = el; }}
        type="button"
        role="tab"
        id="inspector-tab-memory"
        tabIndex={inspectorTab === 'memory' ? 0 : -1}
        aria-selected={inspectorTab === 'memory'}
        aria-controls="inspector-panel-memory"
        data-inspector-tab="memory"
        onClick={() => onSelectTab('memory')}
      >
        <span>{w.inspectorMemory}</span>
        {tools.tmEntries.length > 0 && <span className="inspector-badge">{tools.tmEntries.length}</span>}
      </button>
    </div>
    <div
      id="inspector-panel-review"
      role="tabpanel"
      aria-labelledby="inspector-tab-review"
      className="inspector-panel"
      hidden={inspectorTab !== 'review'}
    >
      {preview && <ConsistencyPreviewBridge key={preview.key} doc={doc} lang={lang}
        request={preview.request} official={tools.knownOfficialTerms} scan={scanReady ? consistencyScan : null}
        scanError={consistencyScanError} entries={tools.termbaseEntries}
        reviewDisabled={inspectorSlice.inFlight || inspectorSlice.translating || isRunActive(inspectorSlice.run, inspectorSlice.pairTranslating)
          || (pool.kind === 'success' && pool.data.reviews.remaining === 0)}
        pending={[tools.lookupPersisted.terms, tools.lookupPersisted.localizedTerms].some(state => state?.kind === 'loading')}
        onClose={() => setPreview(null)} onRetry={() => { retryScan(); openPreview(preview.request); }} />}
      {segmentStatusRows.length > 1 && (
        <SegmentFilterBar
          lang={lang}
          rows={segmentStatusRows}
          snapshotStamp={segmentRowStamp}
          stale={segmentRowsStale}
          activeSegmentIndex={tools.activeTmSegment.index}
          resetSignal={snapshot.resetSignal}
          tmBusy={tmBatchBusy}
          tmStorageUnavailable={tools.selfHosted && tools.tmStorageState !== 'ready'}
          onJumpTo={onJumpTo}
          onSelectSegment={tools.onSelectTmSegment}
          onConfirmSegment={onConfirmSegment}
          onBatchConfirm={onBatchConfirmSegments}
        />
      )}
      {choices.length > 0 && <div className="choice-records"><h3>{fill(m.review.choiceHeader, { ready: readyCount, pending: choices.length - readyCount })}</h3>
        {choices.map((choice, i) => {
          const rec = reconciled[i];
          if (!rec) return null;
          const canConfirm = rec.status === 'pending' && rec.code !== 'duplicate_position' && doc.canConfirmChoice(i);
          return <div className="choice-record" key={i}><p>{choice.candidate ? fill(m.review.choicePair, { span: choice.source_span.text, zh: choice.candidate.zh, en: choice.candidate.en }) : fill(m.review.choiceNotTerm, { span: choice.source_span.text })} — {rec.status === 'applicable' ? m.review.choiceApplicable : m.review.choicePending}</p><p>{reasonText(rec)}</p><div className="finding-actions">{canConfirm && <button type="button" className="text-button" disabled={phase === 'loading'} onClick={() => doc.confirmChoice(i)}>{m.review.choiceConfirm}</button>}<button type="button" className="text-button" onClick={() => doc.removeChoice(i)}>{m.review.choiceRemove}</button></div></div>;
        })}
      </div>}
      {(semanticOn || structureOn || consistencyScan.issues.length > 0 || isSrt) && <div className="issue-overview layer-overview" role="group" aria-label={sm.overviewAria}>
        {subtitleQaView.status !== 'hidden' && <button type="button" className="secondary-button" data-layer="subtitle-qa" data-status={subtitleQaView.status} onClick={() => scrollTo('#subtitle-qa-title')}>
          {subtitleQaView.status === 'loading'
            ? m.subtitleQa.overviewChecking
            : subtitleQaView.status === 'error'
              ? m.subtitleQa.overviewError
              : subtitleQaView.data.findings.length > 0
                ? fill(m.subtitleQa.overviewCount, { n: subtitleQaView.data.findings.length })
                : m.subtitleQa.overviewOk}
        </button>}
        {structureOn && <button type="button" className="secondary-button" data-layer="1" onClick={() => scrollTo('#layer1-title')}>
          {layer1Summary.checked ? fill(sm.layers.ovL1, { n: layer1Summary.findings + layer1Summary.omitted }) : sm.layers.ovL1None}</button>}
        {consistencyScan.issues.length > 0 && <button type="button" className="secondary-button" data-layer="consistency" onClick={() => scrollTo('#consistency-lqa-title')}>
          {fill(m.consistency.overviewButton, { n: consistencyScan.issues.length })}</button>}
        <button type="button" className="secondary-button" onClick={() => scrollTo('#term-track-title')}>{fill(sm.overviewTerms, { n: termTotal })}</button>
        {ambiguousTotal > 0 && <button type="button" className="secondary-button" data-ambiguous={ambiguousTotal} onClick={() => scrollTo('details.ambiguous-mentions')}>{fill(sm.layers.ovAmbiguous, { n: ambiguousTotal })}</button>}
        {semanticOn && <button type="button" className="secondary-button" data-layer="2" onClick={() => scrollTo('#semantic-title')}>{layer2.listed + layer2.covered || semantic.results.length ? fill(sm.overviewSemantic, { n: layer2.listed, pending: layer2.pending }) : sm.overviewSemanticNone}</button>}
        {semanticOn && layer2.high + layer2.medium > 0 && <span className="overview-note" data-buckets={`${layer2.high}:${layer2.medium}`}>{fill(sm.layers.ovBuckets, { high: layer2.high, medium: layer2.medium })}</span>}
        {semanticOn && layer2.low > 0 && <span className="overview-note" data-low={layer2.low}>{fill(sm.layers.ovLow, { n: layer2.low })}</span>}
        {semanticOn && layer2.covered > 0 && <span className="overview-note" data-covered={layer2.covered}>{fill(sm.layers.ovCovered, { n: layer2.covered })}</span>}
      </div>}
      <SubtitleQaLayer
        doc={doc}
        snapshot={snapshot}
        lang={lang}
        locate={onJumpTo}
        segmentStatusRows={segmentStatusRows}
      />
      <StructureLayer doc={doc} snapshot={snapshot} lang={lang} locate={onJumpTo} active={reviewActive} />
      <ConsistencyLqaLayer
        lang={lang}
        locate={onJumpTo}
        scan={consistencyScan}
        scanError={consistencyScanError}
        onPreview={openPreview}
        active={reviewActive}
      />
      <TargetedReviewLayer doc={doc} snapshot={snapshot} lang={lang} pool={pool} locate={onJumpTo} active={reviewActive} />
      <SemanticWorkbench
        doc={doc}
        snapshot={snapshot}
        lang={lang}
        pool={pool}
        locate={onJumpTo}
        termTrack={termTrack}
        termbaseEntries={tools.termbaseEntries}
        onPromoteToTermbase={onPromoteToTermbase}
        onActiveSemanticChange={onActiveSemanticChange}
        active={reviewActive}
      />
    </div>
    <div
      id="inspector-panel-terms"
      role="tabpanel"
      aria-labelledby="inspector-tab-terms"
      className="inspector-panel inspector-stack"
      hidden={inspectorTab !== 'terms'}
    >
      {tools.onReturnToSelection && <button className="text-button" type="button" onClick={tools.onReturnToSelection}>{m.consistency.back}</button>}
      <LookupPanel quick={false} embedded tools={tools} />
      <KnowledgePanel quick={false} embedded tools={tools} />
      <TermsPanel tools={tools} onPreview={entry => openPreview({
        kind: 'termbase_drift', entryId: entry.id, source: entry.source, rawTarget: entry.target,
        expectedTarget: entry.kind === 'do_not_translate' ? entry.source : entry.target, entryKind: entry.kind,
      })} />
      <EntityProfilesCard
        lang={lang}
        profiles={snapshot.entityProfiles}
        longDocLedgerOn={longDocLedgerOn}
        capabilitiesLoaded={snapshot.capabilities !== null}
        resetSignal={snapshot.resetSignal}
        onUpsert={(input, editingIndex) => doc.upsertEntityProfile(input, editingIndex)}
        onRemove={index => doc.removeEntityProfile(index)}
        onClear={() => doc.clearEntityProfiles()}
      />
    </div>
    <div
      id="inspector-panel-memory"
      role="tabpanel"
      aria-labelledby="inspector-tab-memory"
      className="inspector-panel inspector-stack"
      hidden={inspectorTab !== 'memory'}
    >
      <ConcordanceSection embedded tools={tools} />
      <MemoryPanel tools={tools} />
    </div>
  </aside>;
});
