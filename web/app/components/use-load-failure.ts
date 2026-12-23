'use client';

import { useEffect } from 'react';
import { failedAssetUrl, isLoadError, LOAD_NOTICE_ID } from '@/lib/load-guard';

// An error page for a file that did not arrive replaces the notice and joins the same bounded retry.
export function useLoadFailure(error: Error): boolean {
  const load = isLoadError(error);
  useEffect(() => {
    if (!load) return;
    window.wuwatermLoadFailed?.(failedAssetUrl(error));
    document.getElementById(LOAD_NOTICE_ID)?.remove();
  }, [error, load]);
  return load;
}
