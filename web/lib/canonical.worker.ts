// Dedicated Web Worker for off-main-thread canonical manuscript serialization.
// Keeps keystroke latency flat on large manuscripts (up to 44 MiB v5 workfiles).
import type { CanonicalInput } from './canonical-worker-client.ts';
import { installEditorModule } from './structure-worker-client.ts';
import { canonicalOf, type WorkfileExtras } from './workbench-store.ts';

type CanonicalWorkerRequest = CanonicalInput & WorkfileExtras & { id: number };

self.addEventListener('message', (event: MessageEvent<WebAssembly.Module | CanonicalWorkerRequest>) => {
  if (event.data instanceof WebAssembly.Module) {
    installEditorModule(event.data);
    return;
  }
  const { id, draft, choices, reports, semantic, basis, ...extras } = event.data;
  const canonical = canonicalOf(draft, choices, reports, semantic, basis, extras);
  self.postMessage({ id, canonical });
});
