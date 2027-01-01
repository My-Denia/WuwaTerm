// Dedicated Web Worker for off-main-thread canonical manuscript serialization.
// Keeps keystroke latency flat on large manuscripts (up to 44 MiB v8 workfiles).
import type { CanonicalInput } from './canonical-worker-client.ts';
import { project } from './draft-ownership.ts';
import { openSession } from './ownership.ts';
import { canonicalDigestAsync } from './manuscript.js';
import { installEditorModule } from './structure-worker-client.ts';
import { canonicalSnapshotOf, type WorkfileExtras } from './workbench-store.ts';

type CanonicalWorkerRequest = CanonicalInput & WorkfileExtras & { id: number; includeCanonical?: boolean };

self.addEventListener('message', async (event: MessageEvent<WebAssembly.Module | CanonicalWorkerRequest>) => {
  if (event.data instanceof WebAssembly.Module) {
    installEditorModule(event.data);
    return;
  }
  const { id, draft, choices, reports, semantic, basis, includeCanonical = true, ...extras } = event.data;
  const session = openSession(draft.source, draft.target, { state: extras.translationState, alignments: draft.alignments });
  let snapshot;
  try {
    project(draft, session);
    snapshot = canonicalSnapshotOf(draft, choices, reports, semantic, basis, extras);
  } finally {
    session.free();
  }
  const digest = await canonicalDigestAsync(snapshot?.canonical);
  // A comparison digest is useful even when the bytes cannot be restored.
  const canonical = includeCanonical && !snapshot?.capExceeded ? snapshot?.canonical ?? null : null;
  self.postMessage({ id, canonical, digest, capExceeded: snapshot?.capExceeded });
});
