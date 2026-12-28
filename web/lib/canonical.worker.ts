// Dedicated Web Worker for off-main-thread canonical manuscript serialization.
// Keeps keystroke latency flat on large manuscripts (up to 44 MiB v5 workfiles).
import type { EntityProfile } from './entity-profiles.ts';
import type { TranslationState } from './ownership-state.ts';
import { installEditorModule } from './structure-worker-client.ts';
import { canonicalOf } from './workbench-store.ts';
import type { Choice, Draft, FormatEnvelopeV6, ParagraphProtectionEntry, SemanticState, SessionBasis, Snapshot } from './workbench-model.ts';

type CanonicalWorkerRequest = {
  id: number;
  draft: Draft;
  choices: Choice[];
  reports: Snapshot[];
  semantic: SemanticState;
  basis: SessionBasis;
  formatEnvelope?: FormatEnvelopeV6 | null;
  paragraphProtection: readonly ParagraphProtectionEntry[];
  entityProfiles?: readonly EntityProfile[];
  translationState: TranslationState;
};

type CanonicalWorkerResponse = {
  id: number;
  canonical: string | null;
};

self.addEventListener('message', (event: MessageEvent<WebAssembly.Module | CanonicalWorkerRequest>) => {
  if (event.data instanceof WebAssembly.Module) {
    installEditorModule(event.data);
    return;
  }
  const { id, draft, choices, reports, semantic, basis, formatEnvelope, paragraphProtection, entityProfiles, translationState } = event.data;
  const canonical = canonicalOf(draft, choices, reports, semantic, basis, {
    formatEnvelope: formatEnvelope ?? null,
    paragraphProtection,
    entityProfiles: entityProfiles ?? [],
    translationState,
  });
  const reply: CanonicalWorkerResponse = { id, canonical };
  self.postMessage(reply);
});
