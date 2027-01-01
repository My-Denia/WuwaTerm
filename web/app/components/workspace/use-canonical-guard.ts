'use client';

import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react';
import {
  createCanonicalComputer,
  needsCanonicalCheck,
  type CanonicalComputer,
  type CanonicalInput,
  type CanonicalResult,
} from '../../../lib/canonical-worker-client';
import type { EntityProfile } from '../../../lib/entity-profiles';
import { LOCAL_DRAFT_DEBOUNCE_MS } from '../../../lib/local-draft';
import { canonicalDigest, leaveGuardActive, manuscriptSaveView } from '../../../lib/manuscript.js';
import type { Choice, Draft, FormatEnvelopeV6, SemanticState, SessionBasis, Snapshot } from '../../../lib/workbench-model';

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
  entityProfiles: readonly EntityProfile[];
  importedCanonical: string | null;
  downloadedCanonical: string | null;
  localDraftEnabled: boolean;
  localDraftSavedCanonical?: string | null;
  resetSignal: number;
  checkInFlight: boolean;
  sidebarUnsaved?: SidebarUnsavedState;
}) {
  const {
    holdsWork, draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles,
    importedCanonical, downloadedCanonical, localDraftEnabled, localDraftSavedCanonical = null, resetSignal, checkInFlight, sidebarUnsaved,
  } = options;
  const hasSidebarUnsaved = Boolean(
    sidebarUnsaved?.termbase || sidebarUnsaved?.memory || sidebarUnsaved?.pendingReview,
  );

  const [pendingLeaveUrl, setPendingLeaveUrl] = useState<string | null>(null);
  const leaveDialog = useRef<HTMLDialogElement>(null);
  const stayLeaveButton = useRef<HTMLButtonElement>(null);
  const leaveBypass = useRef(false);

  // A profile-only file can diverge by becoming empty. Compare the exact
  // inputs of a save, including a new ownership snapshot with identical text.
  const baseline = importedCanonical !== null || downloadedCanonical !== null;
  const track = holdsWork || baseline;
  const input = useMemo<CanonicalInput | null>(
    () => track ? { draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles } : null,
    [track, draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles],
  );
  const computer = useRef<CanonicalComputer | null>(null);
  const markers = useRef({ importedCanonical, downloadedCanonical, resetSignal });
  const [result, setResult] = useState<{ input: CanonicalInput; value: string | null; digest: string | null; capExceeded?: true } | null>(null);
  const current = result?.input === input;
  const canonical = current && localDraftEnabled ? (result?.value ?? null) : null;
  const digest = current ? result.digest : null;
  const capExceeded = current && result.capExceeded === true;
  const needsValue = localDraftEnabled && current && !capExceeded && canonical === null && digest !== null;
  const hasCachedValue = result !== null && result.value !== null;
  const saveView = !input ? 'empty' : current
    ? manuscriptSaveView({ holdsWork, canonical: digest, importedCanonical, downloadedCanonical })
    : baseline ? 'diverged' : 'page-only';

  useEffect(() => {
    const instance = createCanonicalComputer();
    computer.current = instance;
    return () => {
      instance.dispose();
      computer.current = null;
    };
  }, []);

  // Release any retained canonical JSON string independently of typing debounce
  // so continuous typing after disabling local drafts never pins up to 44 MiB.
  useEffect(() => {
    if (localDraftEnabled || !hasCachedValue) return;
    const timer = setTimeout(() => {
      setResult(prev => (prev?.value != null ? { ...prev, value: null } : prev));
    }, 0);
    return () => clearTimeout(timer);
  }, [localDraftEnabled, hasCachedValue]);

  useEffect(() => {
    const previous = markers.current;
    markers.current = { importedCanonical, downloadedCanonical, resetSignal };
    if (current && !needsValue) return;
    const immediate = !input || needsValue || previous.importedCanonical !== importedCanonical
      || previous.downloadedCanonical !== downloadedCanonical || previous.resetSignal !== resetSignal;
    let cancelled = false;
    const timer = setTimeout(() => {
      if (!input) return setResult(null);
      // Leave the conservative page-only/diverged view in place. Draft
      // persistence always needs the actual bytes at this idle boundary.
      const previousDigest = result ? { input: result.input, value: result.digest } : null;
      if (!localDraftEnabled && !needsCanonicalCheck(input, previousDigest, importedCanonical, downloadedCanonical)) {
        if (!baseline && result) setResult(null);
        return;
      }
      void computer.current!.computeResult(input, { includeCanonical: localDraftEnabled }).then(next => {
        if (!cancelled) setResult({ input, value: localDraftEnabled ? next.canonical : null, digest: next.digest, capExceeded: next.capExceeded });
      });
    }, immediate ? 0 : LOCAL_DRAFT_DEBOUNCE_MS);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [input, current, needsValue, result, baseline, localDraftEnabled, importedCanonical, downloadedCanonical, resetSignal]);

  function computeCanonicalAsync(): Promise<CanonicalResult> {
    if (!input) return Promise.resolve({ canonical: null, digest: null });
    if (capExceeded) return Promise.resolve({ canonical: null, digest, capExceeded: true });
    if (current && (canonical !== null || digest === null)) {
      return Promise.resolve({ canonical, digest });
    }
    return computer.current!.computeResult(input, { includeCanonical: true });
  }

  // Navigation can arrive before the debounced worker. Only an import
  // or a confirmed local save can make it safe to leave without asking.
  const shouldGuard = useEffectEvent(() => {
    if (hasSidebarUnsaved || checkInFlight || capExceeded) return true;
    if (!input) return false;
    if (importedCanonical === null && localDraftSavedCanonical === null) return true;
    const previousDigest = result ? { input: result.input, value: result.digest } : null;
    if (!current && localDraftSavedCanonical === null
      && !needsCanonicalCheck(input, previousDigest, importedCanonical, downloadedCanonical)) return true;
    const snapshot = current ? null : computer.current!.computeSync(input);
    if (snapshot?.capExceeded) return true;
    const latest = current ? digest : canonicalDigest(snapshot?.canonical);
    if (latest !== null && latest === localDraftSavedCanonical) return false;
    const view = manuscriptSaveView({ holdsWork, canonical: latest, importedCanonical, downloadedCanonical });
    return leaveGuardActive({ view, checkInFlight });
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
      if (!shouldGuard()) return;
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
      if (!shouldGuard()) return;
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
    saveInput: input, canonical, capExceeded, canonicalHash: digest, computeCanonicalAsync,
    saveView,
    pendingLeaveUrl, setPendingLeaveUrl, leaveDialog, stayLeaveButton, leaveAnyway,
  };
}
