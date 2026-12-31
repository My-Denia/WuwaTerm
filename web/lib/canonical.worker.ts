// Dedicated Web Worker for off-main-thread canonical manuscript serialization.
// Keeps keystroke latency flat on large manuscripts (up to 44 MiB v8 workfiles).
import type { CanonicalInput } from './canonical-worker-client.ts';
import { releaseDocument } from './draft-ownership.ts';
import { canonicalDigestAsync } from './manuscript.js';
import { installEditorModule } from './structure-worker-client.ts';
import { canonicalOf, type WorkfileExtras } from './workbench-store.ts';

type CanonicalWorkerRequest = CanonicalInput & WorkfileExtras & { id: number; includeCanonical?: boolean };

self.addEventListener('message', async (event: MessageEvent<WebAssembly.Module | CanonicalWorkerRequest>) => {
  if (event.data instanceof WebAssembly.Module) {
    installEditorModule(event.data);
    return;
  }
  const { id, draft, choices, reports, semantic, basis, includeCanonical = true, ...extras } = event.data;
  let canonical;
  try {
    canonical = canonicalOf(draft, choices, reports, semantic, basis, extras);
  } finally {
    releaseDocument(draft);
  }
  const digest = await canonicalDigestAsync(canonical);
  self.postMessage({ id, canonical: includeCanonical ? canonical : null, digest });
});
