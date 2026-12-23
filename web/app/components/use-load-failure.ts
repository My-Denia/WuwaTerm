'use client';

import { useEffect } from 'react';
import { failedAssetUrl, isLoadError, LOAD_NOTICE_ID } from '@/lib/load-guard';

// An error page takes the place of the guard's notice. A file that did not arrive also joins the same bounded retry.
export function useLoadFailure(error: Error): boolean {
  const load = isLoadError(error);
  useEffect(() => {
    if (load) window.wuwatermLoadFailed?.(failedAssetUrl(error));
    document.getElementById(LOAD_NOTICE_ID)?.remove();
  }, [error, load]);
  return load;
}
