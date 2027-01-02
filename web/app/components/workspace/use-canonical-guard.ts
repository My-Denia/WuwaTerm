'use client';

import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { canonicalDigest, canonicalDigestAsync, leaveGuardActive, manuscriptSaveView } from '../../../lib/manuscript.js';
import { matchingSave, rememberSave, saveSnapshot, workPresent } from '../../../lib/workbench-store';
import { useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import type { WorkbenchController } from '../../../lib/workbench-controller';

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
  doc: WorkbenchController;
  holdsWork: boolean;
  importedCanonical: string | null;
  downloadedCanonical: string | null;
  localDraftSavedCanonical?: string | null;
  checkInFlight: boolean;
  sidebarUnsaved?: SidebarUnsavedState;
}) {
  const {
    doc, holdsWork,
    importedCanonical, downloadedCanonical, localDraftSavedCanonical = null, checkInFlight, sidebarUnsaved,
  } = options;
  const hasSidebarUnsaved = Boolean(
    sidebarUnsaved?.termbase || sidebarUnsaved?.memory || sidebarUnsaved?.pendingReview,
  );

  const [pendingLeaveUrl, setPendingLeaveUrl] = useState<string | null>(null);
  const leaveDialog = useRef<HTMLDialogElement>(null);
  const stayLeaveButton = useRef<HTMLButtonElement>(null);
  const leaveBypass = useRef(false);

  const [, refresh] = useState(0);
  const canonicalHash = useWorkbenchSelector(doc, s =>
    matchingSave(s, s.importedCanonical, s.downloadedCanonical, localDraftSavedCanonical));
  const candidate = useWorkbenchSelector(doc, s => !canonicalHash &&
    matchingSave(s, s.importedCanonical, s.downloadedCanonical, localDraftSavedCanonical, true) ? s : null);
  useEffect(() => {
    if (!candidate) return;
    const timer = setTimeout(async () => {
      if (doc.getSnapshot() !== candidate) return;
      const file = saveSnapshot(candidate);
      if (!file || file.capExceeded) return;
      const hash = await canonicalDigestAsync(file.canonical);
      if (doc.getSnapshot() !== candidate || !hash) return;
      const kind = hash === importedCanonical ? 'import' : hash === downloadedCanonical ? 'download'
        : hash === localDraftSavedCanonical ? 'local' : null;
      if (kind) {
        rememberSave(candidate, kind, hash);
        refresh(n => n + 1);
      }
    }, 0);
    return () => clearTimeout(timer);
  }, [candidate, doc, importedCanonical, downloadedCanonical, localDraftSavedCanonical]);

  const saveView = manuscriptSaveView({ holdsWork, canonical: canonicalHash ?? '', importedCanonical, downloadedCanonical });
  const shouldGuard = useEffectEvent(() => {
    if (hasSidebarUnsaved || checkInFlight) return true;
    // A browser navigation may precede React's next commit.
    const live = doc.getSnapshot();
    let hash = matchingSave(live, live.importedCanonical, live.downloadedCanonical, localDraftSavedCanonical);
    if (!hash && matchingSave(live, live.importedCanonical, live.downloadedCanonical, localDraftSavedCanonical, true)) {
      const file = saveSnapshot(live);
      if (!file || file.capExceeded) return true;
      hash = canonicalDigest(file.canonical);
    }
    if (hash && hash === localDraftSavedCanonical) return false;
    return leaveGuardActive({ view: manuscriptSaveView({
      holdsWork: workPresent(live.draft, live.choices, live.reports, live.semantic, live.formatEnvelope, live.entityProfiles),
      canonical: hash ?? '', importedCanonical: live.importedCanonical, downloadedCanonical: live.downloadedCanonical,
    }) });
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
    function onPageShow() { leaveBypass.current = false; setPendingLeaveUrl(null); }
    function onBeforeUnload(event: BeforeUnloadEvent) {
      if (leaveBypass.current) return;
      if (!shouldGuard()) return;
      event.preventDefault();
      event.returnValue = '1';
    }
    document.addEventListener('click', onClick, true);
    window.addEventListener('pageshow', onPageShow);
    window.addEventListener('beforeunload', onBeforeUnload);
    return () => {
      document.removeEventListener('click', onClick, true);
      window.removeEventListener('pageshow', onPageShow);
      window.removeEventListener('beforeunload', onBeforeUnload);
    };
  }, []);

  function leaveAnyway() {
    const url = pendingLeaveUrl;
    if (!url) { setPendingLeaveUrl(null); return; }
    leaveBypass.current = true;
    window.location.assign(url);
  }

  return {
    canonicalHash, saveView,
    pendingLeaveUrl, setPendingLeaveUrl, leaveDialog, stayLeaveButton, leaveAnyway,
  };
}
