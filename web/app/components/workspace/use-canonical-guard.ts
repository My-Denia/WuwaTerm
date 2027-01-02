'use client';

import { useEffect, useEffectEvent, useMemo, useRef, useState } from 'react';
import { leaveGuardActive, manuscriptSaveView } from '../../../lib/manuscript.js';
import { matchingSave, type SaveInput } from '../../../lib/workbench-store';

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

export function useCanonicalAndLeaveGuard(options: SaveInput & {
  holdsWork: boolean;
  importedCanonical: string | null;
  downloadedCanonical: string | null;
  localDraftSavedCanonical?: string | null;
  checkInFlight: boolean;
  sidebarUnsaved?: SidebarUnsavedState;
}) {
  const {
    holdsWork, draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles,
    importedCanonical, downloadedCanonical, localDraftSavedCanonical = null, checkInFlight, sidebarUnsaved,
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
  const input = useMemo(() => track ? { draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles } : null,
    [track, draft, choices, reports, semantic, basis, formatEnvelope, entityProfiles]);
  const canonicalHash = useMemo(() => input && matchingSave(input, importedCanonical, downloadedCanonical, localDraftSavedCanonical),
    [input, importedCanonical, downloadedCanonical, localDraftSavedCanonical]);
  const saveView = manuscriptSaveView({ holdsWork, canonical: canonicalHash ?? '', importedCanonical, downloadedCanonical });
  const shouldGuard = useEffectEvent(() => hasSidebarUnsaved || checkInFlight ||
    (input !== null && !(canonicalHash && canonicalHash === localDraftSavedCanonical) && leaveGuardActive({ view: saveView })));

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
    saveInput: input, canonicalHash,
    saveView,
    pendingLeaveUrl, setPendingLeaveUrl, leaveDialog, stayLeaveButton, leaveAnyway,
  };
}
