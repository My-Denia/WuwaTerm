'use client';

import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { canonicalDigest, canonicalDigestAsync, leaveGuardActive, manuscriptSaveView } from '../../../lib/manuscript.js';
import { matchingSave, rememberSave, saveSnapshot, workPresent } from '../../../lib/workbench-store.ts';
import { useWorkbenchSelector } from '../../../lib/use-workbench-selector.ts';
import type { WorkbenchController } from '../../../lib/workbench-controller.ts';

type AnchorLike = Pick<HTMLAnchorElement, 'hasAttribute' | 'getAttribute' | 'target' | 'href'>;

function unloadUrl(anchor: AnchorLike, baseHref: string): string | null {
  if (anchor.hasAttribute('download') || anchor.target === '_blank') return null;
  const raw = anchor.getAttribute('href');
  if (!raw || raw.startsWith('#')) return null;
  let url: URL;
  let current: URL;
  try {
    current = new URL(baseHref);
    url = new URL(anchor.href || raw, current);
  } catch { return null; }
  if (url.origin === current.origin && url.pathname === current.pathname && url.search === current.search) return null;
  return url.href;
}

export function attachLeaveGuardListeners(options: {
  doc: Pick<Document, 'addEventListener' | 'removeEventListener'>;
  win: Pick<Window, 'addEventListener' | 'removeEventListener'>;
  baseHref?: () => string;
  shouldGuard: () => boolean;
  isBypassed: () => boolean;
  onBlock: (url: string) => void;
  onPageShow: () => void;
}): () => void {
  const { doc, win, shouldGuard, isBypassed, onBlock, onPageShow } = options;
  const getHref = options.baseHref ?? (() => window.location.href);
  function onClick(event: MouseEvent) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const target = event.target as { closest?: (selector: string) => unknown } | null;
    if (typeof Element !== 'undefined') {
      if (!(event.target instanceof Element)) return;
    } else if (!target || typeof target.closest !== 'function') return;
    const anchor = target!.closest!('a') as AnchorLike | null;
    if (typeof HTMLAnchorElement !== 'undefined') {
      if (!(anchor instanceof HTMLAnchorElement)) return;
    } else if (!anchor || typeof anchor.hasAttribute !== 'function' || typeof anchor.getAttribute !== 'function') return;
    const url = unloadUrl(anchor, getHref());
    if (!url) return;
    if (!shouldGuard()) return;
    event.preventDefault();
    event.stopPropagation();
    onBlock(url);
  }
  function onBeforeUnload(event: BeforeUnloadEvent) {
    if (isBypassed()) return;
    if (!shouldGuard()) return;
    event.preventDefault();
    event.returnValue = '1';
  }
  doc.addEventListener('click', onClick, true);
  win.addEventListener('pageshow', onPageShow);
  win.addEventListener('beforeunload', onBeforeUnload);
  return () => {
    doc.removeEventListener('click', onClick, true);
    win.removeEventListener('pageshow', onPageShow);
    win.removeEventListener('beforeunload', onBeforeUnload);
  };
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

  useEffect(() => attachLeaveGuardListeners({
    doc: document,
    win: window,
    shouldGuard,
    isBypassed: () => leaveBypass.current,
    onBlock: setPendingLeaveUrl,
    onPageShow: () => { leaveBypass.current = false; setPendingLeaveUrl(null); },
  }), []);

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
