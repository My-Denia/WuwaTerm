'use client';

import { useEffect, useRef, useState } from 'react';
import { createCanonicalComputer, type CanonicalComputer } from '../../../lib/canonical-worker-client';
import type { EntityProfile } from '../../../lib/entity-profiles';
import { leaveGuardActive, manuscriptSaveView } from '../../../lib/manuscript.js';
import type { Choice, Draft, FormatEnvelopeV6, ParagraphProtectionEntry, SemanticState, SessionBasis, Snapshot } from '../../../lib/workbench-model';

function unloadUrl(anchor: HTMLAnchorElement): string | null {
  if (anchor.hasAttribute('download') || anchor.target === '_blank') return null;
  const raw = anchor.getAttribute('href');
  if (!raw || raw.startsWith('#')) return null;
  let url: URL;
  try { url = new URL(anchor.href, window.location.href); } catch { return null; }
  if (url.origin === window.location.origin && url.pathname === window.location.pathname && url.search === window.location.search) return null;
  return url.href;
}

export type SidebarUnsavedState = {
  termbase: boolean;
  memory: boolean;
  pendingReview: boolean;
};

export function useCanonicalAndLeaveGuard(options: {
  holdsWork: boolean;
  draft: Draft;
  choices: Choice[];
  reports: Snapshot[];
  semantic: SemanticState;
  basis: SessionBasis;
  formatEnvelope: FormatEnvelopeV6 | null;
  paragraphProtection: readonly ParagraphProtectionEntry[];
  entityProfiles: readonly EntityProfile[];
  importedCanonical: string | null;
  downloadedCanonical: string | null;
  localDraftSavedCanonical?: string | null;
  resetSignal: number;
  checkInFlight: boolean;
  sidebarUnsaved?: SidebarUnsavedState;
}) {
  const {
    holdsWork, draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles,
    importedCanonical, downloadedCanonical, localDraftSavedCanonical = null, resetSignal, checkInFlight, sidebarUnsaved,
  } = options;
  const hasSidebarUnsaved = Boolean(
    sidebarUnsaved?.termbase || sidebarUnsaved?.memory || sidebarUnsaved?.pendingReview,
  );

  const [pendingLeaveUrl, setPendingLeaveUrl] = useState<string | null>(null);
  const leaveDialog = useRef<HTMLDialogElement>(null);
  const stayLeaveButton = useRef<HTMLButtonElement>(null);
  const leaveBypass = useRef(false);

  const canonicalComputerRef = useRef<CanonicalComputer | null>(null);
  const canonicalGenRef = useRef(0);
  const canonicalPendingRef = useRef(false);
  const prevSavedMarkersRef = useRef({ importedCanonical, downloadedCanonical, resetSignal });
  const [canonicalState, setCanonicalState] = useState<{
    value: string | null;
    computed: boolean;
    forDraft: Draft | null;
    forChoices: Choice[] | null;
    forReports: Snapshot[] | null;
    forSemantic: SemanticState | null;
    forBasis: SessionBasis | null;
    forFormatEnvelope: FormatEnvelopeV6 | null;
    forParagraphProtection: readonly ParagraphProtectionEntry[] | null;
    forEntityProfiles: readonly EntityProfile[] | null;
  }>({
    value: null,
    computed: false,
    forDraft: null,
    forChoices: null,
    forReports: null,
    forSemantic: null,
    forBasis: null,
    forFormatEnvelope: null,
    forParagraphProtection: null,
    forEntityProfiles: null,
  });

  useEffect(() => {
    const computer = createCanonicalComputer();
    canonicalComputerRef.current = computer;
    return () => {
      computer.dispose();
      canonicalComputerRef.current = null;
    };
  }, []);

  // Track canonical save state whenever the page holds work OR has an imported/downloaded baseline
  // (e.g. clearing the last character profile on an imported profile-only v7 manuscript must still diverge).
  const trackSaveState = holdsWork || importedCanonical !== null || downloadedCanonical !== null;

  // Offload expensive canonicalOf() serialization/validation to a debounced Web Worker
  // (small drafts stay on a microtask with zero Worker network overhead) and bind
  // each result strictly to its exact manuscript snapshot.
  useEffect(() => {
    if (!trackSaveState) {
      canonicalGenRef.current += 1;
      canonicalPendingRef.current = false;
      const timer = setTimeout(() => {
        setCanonicalState(prev => (!prev.computed && prev.value === null ? prev : {
          value: null,
          computed: false,
          forDraft: null,
          forChoices: null,
          forReports: null,
          forSemantic: null,
          forBasis: null,
          forFormatEnvelope: null,
          forParagraphProtection: null,
          forEntityProfiles: null,
        }));
      }, 0);
      return () => clearTimeout(timer);
    }
    const gen = ++canonicalGenRef.current;
    canonicalPendingRef.current = true;
    const markersChanged =
      prevSavedMarkersRef.current.importedCanonical !== importedCanonical
      || prevSavedMarkersRef.current.downloadedCanonical !== downloadedCanonical
      || prevSavedMarkersRef.current.resetSignal !== resetSignal;
    prevSavedMarkersRef.current = { importedCanonical, downloadedCanonical, resetSignal };
    const delayMs = markersChanged ? 0 : 120;
    const inputSnap = { draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles };
    const timer = setTimeout(() => {
      const computer = canonicalComputerRef.current ?? createCanonicalComputer({ disableWorker: true });
      void computer.compute(inputSnap).then(result => {
        if (canonicalGenRef.current !== gen) return;
        canonicalPendingRef.current = false;
        setCanonicalState({
          value: result,
          computed: true,
          forDraft: inputSnap.draft,
          forChoices: inputSnap.choices,
          forReports: inputSnap.reports,
          forSemantic: inputSnap.semantic,
          forBasis: inputSnap.basis,
          forFormatEnvelope: inputSnap.formatEnvelope,
          forParagraphProtection: inputSnap.paragraphProtection,
          forEntityProfiles: inputSnap.entityProfiles,
        });
      });
    }, delayMs);
    return () => clearTimeout(timer);
  }, [trackSaveState, holdsWork, draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles, importedCanonical, downloadedCanonical, resetSignal]);

  const canonicalMatchesCurrent = canonicalState.computed
    && canonicalState.forDraft === draft
    && canonicalState.forChoices === choices
    && canonicalState.forReports === reports
    && canonicalState.forSemantic === semantic
    && canonicalState.forBasis === basis
    && canonicalState.forFormatEnvelope === formatEnvelope
    && canonicalState.forParagraphProtection === paragraphProtection
    && canonicalState.forEntityProfiles === entityProfiles;
  const canonical = canonicalMatchesCurrent ? canonicalState.value : null;
  const saveView = !trackSaveState
    ? 'empty'
    : !canonicalMatchesCurrent
      ? (importedCanonical !== null || downloadedCanonical !== null ? 'diverged' : 'page-only')
      : manuscriptSaveView({ holdsWork, canonical, importedCanonical, downloadedCanonical });
  const savedLocallyCurrent = localDraftSavedCanonical !== null && canonical !== null && canonical === localDraftSavedCanonical;
  const manuscriptGuard = savedLocallyCurrent ? checkInFlight : leaveGuardActive({ view: saveView, checkInFlight });
  const guard = manuscriptGuard || hasSidebarUnsaved;
  const liveLeaveGuardRef = useRef(() => guard);
  const liveComputeCanonicalSyncRef = useRef<() => string | null>(() => null);
  const liveComputeCanonicalAsyncRef = useRef<() => Promise<string | null>>(async () => null);
  useEffect(() => {
    const inputSnap = { draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles };
    liveComputeCanonicalSyncRef.current = () => {
      if (!trackSaveState) return null;
      return !canonicalMatchesCurrent || canonicalPendingRef.current
        ? (canonicalComputerRef.current ?? createCanonicalComputer({ disableWorker: true })).computeSync(inputSnap)
        : canonicalState.value;
    };
    liveComputeCanonicalAsyncRef.current = () => {
      if (!trackSaveState) return Promise.resolve(null);
      if (canonicalMatchesCurrent && !canonicalPendingRef.current) return Promise.resolve(canonicalState.value);
      return (canonicalComputerRef.current ?? createCanonicalComputer({ disableWorker: true })).compute(inputSnap);
    };
    liveLeaveGuardRef.current = () => {
      if (hasSidebarUnsaved) return true;
      if (!trackSaveState) return checkInFlight;
      const latestCanonical = liveComputeCanonicalSyncRef.current();
      if (localDraftSavedCanonical !== null && latestCanonical !== null && latestCanonical === localDraftSavedCanonical) {
        return checkInFlight;
      }
      const liveView = manuscriptSaveView({ holdsWork, canonical: latestCanonical, importedCanonical, downloadedCanonical });
      return leaveGuardActive({ view: liveView, checkInFlight });
    };
  });

  useEffect(() => {
    if (pendingLeaveUrl) {
      if (!leaveDialog.current?.open) leaveDialog.current?.showModal();
      stayLeaveButton.current?.focus();
    } else leaveDialog.current?.close();
  }, [pendingLeaveUrl]);

  useEffect(() => {
    function onClick(event: MouseEvent) {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      if (!(event.target instanceof Element)) return;
      const anchor = event.target.closest('a');
      if (!(anchor instanceof HTMLAnchorElement)) return;
      const url = unloadUrl(anchor);
      if (!url) return;
      if (!liveLeaveGuardRef.current()) return;
      event.preventDefault();
      event.stopPropagation();
      setPendingLeaveUrl(url);
    }
    document.addEventListener('click', onClick, true);
    return () => document.removeEventListener('click', onClick, true);
  }, []);

  useEffect(() => {
    function onPageShow() { leaveBypass.current = false; setPendingLeaveUrl(null); }
    window.addEventListener('pageshow', onPageShow);
    return () => window.removeEventListener('pageshow', onPageShow);
  }, []);

  useEffect(() => {
    function onBeforeUnload(event: BeforeUnloadEvent) {
      if (leaveBypass.current) return;
      if (!liveLeaveGuardRef.current()) return;
      event.preventDefault();
      event.returnValue = '1';
    }
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => window.removeEventListener('beforeunload', onBeforeUnload);
  }, []);

  function leaveAnyway() {
    const url = pendingLeaveUrl;
    if (!url) { setPendingLeaveUrl(null); return; }
    leaveBypass.current = true;
    window.location.assign(url);
  }

  return {
    canonical,
    computeCanonicalSync: () => liveComputeCanonicalSyncRef.current(),
    computeCanonicalAsync: () => liveComputeCanonicalAsyncRef.current(),
    saveView,
    pendingLeaveUrl, setPendingLeaveUrl, leaveDialog, stayLeaveButton, leaveAnyway,
  };
}
