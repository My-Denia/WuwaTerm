// Debounced Web Worker client for canonical manuscript serialization.
// Small drafts compute asynchronously on a microtask without spawning a Worker
// (avoiding unnecessary worker script fetches during lightweight quick-mode work);
// large or multi-segment manuscripts offload to a dedicated module Worker.
// Transparently falls back to synchronous canonicalSnapshotOf() in Node/test/SSR or on
// async Worker error, preserving exact canonical results for in-flight requests.
// Zero React imports.
import type { EntityProfile } from './entity-profiles.ts';
import { translationStateFor } from './draft-ownership.ts';
import { fileProtection } from './workbench-protection.ts';
import { canonicalDigest, canonicalDigestAsync, leaveGuardActive, manuscriptSaveView, validManuscriptText } from './manuscript.js';
import { canonicalSnapshotOf } from './workbench-store.ts';
import { startKernelWorker } from './structure-worker-client.ts';
import type { Choice, Draft, FormatEnvelopeV6, SemanticState, SessionBasis, Snapshot } from './workbench-model.ts';

export const WORKER_OFFLOAD_CHAR_THRESHOLD = 4000;

export type CanonicalInput = {
  draft: Draft;
  choices: Choice[];
  reports: Snapshot[];
  semantic: SemanticState;
  basis: SessionBasis;
  /** The v6 skeleton and v7 character profiles, when the document holds them. */
  formatEnvelope?: FormatEnvelopeV6 | null;
  entityProfiles?: readonly EntityProfile[];
};

// Unequal texts prove divergence. Equal texts never prove a match: unit
// ownership, profiles and review decisions can change independently.
// Only skip validation for plain edits with no review data to reconcile.
export function needsCanonicalCheck(
  input: CanonicalInput,
  previous: { input: CanonicalInput; value: string | null } | null,
  imported: string | null,
  downloaded: string | null,
): boolean {
  const { draft, choices, reports, semantic } = input;
  if (imported !== null || downloaded !== null) {
    if (!previous || (imported !== null && imported !== previous.value)
      || (downloaded !== null && downloaded !== previous.value)) return true;
    const saved = previous.input.draft;
    if (draft.source === saved.source && draft.target === saved.target) return true;
  }
  return !!(choices.length || reports.length || semantic.results.length || semantic.history.length
    || semantic.decisions.length || semantic.long.records.length || semantic.long.history.length
    || input.entityProfiles?.length || input.formatEnvelope)
    || !validManuscriptText(draft.source) || !validManuscriptText(draft.target);
}

export type CanonicalResult = {
  capExceeded?: true;
  canonical: string | null;
  digest: string | null;
};

export type CanonicalComputer = {
  /** Compute canonical manuscript and its 64-character SHA-256 digest asynchronously. */
  computeResult(input: CanonicalInput, options?: { includeCanonical?: boolean }): Promise<CanonicalResult>;
  /** Navigation can precede the Worker. Keep the restore limit with the comparison bytes. */
  computeSync: typeof runSync;
  /** Terminate any backing Worker and cancel pending waiters cleanly. */
  dispose(): void;
};

export type CanonicalComputerOptions = {
  disableWorker?: boolean;
  /** Override threshold (in UTF-16 code units) for spawning the Web Worker; defaults to WORKER_OFFLOAD_CHAR_THRESHOLD. */
  offloadCharThreshold?: number;
  /** Injectable Worker constructor for deterministic unit testing of async error fallback. */
  workerFactory?: () => Worker;
};

type PendingResolver = {
  input: CanonicalInput;
  includeCanonical: boolean;
  resolve: (value: CanonicalResult) => void;
};

export function shouldOffloadCanonicalToWorker(
  input: CanonicalInput,
  charThreshold = WORKER_OFFLOAD_CHAR_THRESHOLD,
): boolean {
  const textLen = input.draft.source.length + input.draft.target.length + (input.formatEnvelope?.raw.length ?? 0);
  return textLen >= charThreshold
    || input.reports.length > 2
    || input.semantic.long.records.length > 0
    || input.semantic.results.length > 2;
}

function runSync(input: CanonicalInput) {
  return canonicalSnapshotOf(input.draft, input.choices, input.reports, input.semantic, input.basis, {
    formatEnvelope: input.formatEnvelope ?? null,
    entityProfiles: input.entityProfiles ?? [],
  });
}

/** Navigation may have only a synchronous snapshot while the Worker is pending. */
export function shouldGuard(
  snapshot: ReturnType<typeof runSync> | Pick<CanonicalResult, 'digest' | 'capExceeded'>,
  saved: {
    holdsWork: boolean;
    importedCanonical: string | null;
    downloadedCanonical: string | null;
    localDraftSavedCanonical: string | null;
  },
): boolean {
  if (snapshot?.capExceeded) return true;
  const latest = snapshot && 'digest' in snapshot ? snapshot.digest : canonicalDigest(snapshot?.canonical);
  if (latest !== null && latest === saved.localDraftSavedCanonical) return false;
  return leaveGuardActive({ view: manuscriptSaveView({ ...saved, canonical: latest }) });
}

async function runResultAsync(input: CanonicalInput, includeCanonical: boolean): Promise<CanonicalResult> {
  const snapshot = runSync(input);
  const digest = await canonicalDigestAsync(snapshot?.canonical);
  if (snapshot?.capExceeded) return { canonical: null, digest, capExceeded: true };
  return { canonical: includeCanonical ? snapshot?.canonical ?? null : null, digest };
}

export function createCanonicalComputer(options: CanonicalComputerOptions = {}): CanonicalComputer {
  const charThreshold = options.offloadCharThreshold ?? WORKER_OFFLOAD_CHAR_THRESHOLD;
  let worker: Worker | null = null;
  let workerBroken = options.disableWorker === true;
  let nextId = 0;
  let disposed = false;
  const pending = new Map<number, PendingResolver>();
  let inFlightFull: { input: CanonicalInput; promise: Promise<CanonicalResult> } | null = null;
  let inFlightDigest: { input: CanonicalInput; promise: Promise<CanonicalResult> } | null = null;

  function failWorkerToFallback() {
    workerBroken = true;
    if (worker) {
      try { worker.terminate(); } catch { /* ignore */ }
      worker = null;
    }
    const entries = [...pending.entries()];
    pending.clear();
    for (const [, entry] of entries) {
      if (disposed) {
        entry.resolve({ canonical: null, digest: null });
      } else {
        void runResultAsync(entry.input, entry.includeCanonical).then(result => {
          entry.resolve(disposed ? { canonical: null, digest: null } : result);
        });
      }
    }
  }

  function ensureWorker(): Worker | null {
    if (disposed || workerBroken) return null;
    if (worker) return worker;
    if (!options.workerFactory && (typeof window === 'undefined' || typeof Worker === 'undefined')) {
      workerBroken = true;
      return null;
    }
    try {
      const instance = options.workerFactory
        ? options.workerFactory()
        : new Worker(new URL('./canonical.worker.ts', import.meta.url), { type: 'module' });
      instance.addEventListener('message', (event: MessageEvent<{ id: number; canonical: string | null; digest?: string | null; capExceeded?: boolean }>) => {
        const entry = pending.get(event.data.id);
        if (!entry) return;
        pending.delete(event.data.id);
        const rawCanonical = event.data.canonical ?? null;
        if (event.data.digest !== undefined) {
          entry.resolve({
            canonical: entry.includeCanonical ? rawCanonical : null,
            digest: event.data.digest,
            ...(event.data.capExceeded ? { capExceeded: true } : {}),
          });
        } else {
          void canonicalDigestAsync(rawCanonical).then(digest => {
            entry.resolve(disposed
              ? { canonical: null, digest: null }
              : { canonical: entry.includeCanonical ? rawCanonical : null, digest });
          });
        }
      });
      instance.addEventListener('error', () => {
        failWorkerToFallback();
      });
      instance.addEventListener('messageerror', () => {
        failWorkerToFallback();
      });
      worker = instance;
      startKernelWorker(instance);
      return worker;
    } catch {
      failWorkerToFallback();
      return null;
    }
  }

  function startCompute(input: CanonicalInput, includeCanonical: boolean): Promise<CanonicalResult> {
    if (!shouldOffloadCanonicalToWorker(input, charThreshold)) {
      return Promise.resolve().then(() => (disposed ? { canonical: null, digest: null } : runResultAsync(input, includeCanonical)));
    }
    const instance = ensureWorker();
    if (!instance) {
      return Promise.resolve().then(() => (disposed ? { canonical: null, digest: null } : runResultAsync(input, includeCanonical)));
    }
    const id = ++nextId;
    return new Promise<CanonicalResult>(resolve => {
      pending.set(id, { input, includeCanonical, resolve });
      try {
        instance.postMessage({
          ...input, id,
          includeCanonical,
          translationState: translationStateFor(input.draft),
          paragraphProtection: fileProtection(input.draft),
        });
      } catch {
        pending.delete(id);
        failWorkerToFallback();
        void runResultAsync(input, includeCanonical).then(result => {
          resolve(disposed ? { canonical: null, digest: null } : result);
        });
      }
    });
  }

  function computeResult(
    input: CanonicalInput,
    resultOptions: { includeCanonical?: boolean } = {},
  ): Promise<CanonicalResult> {
    const includeCanonical = resultOptions.includeCanonical !== false;
    if (disposed) return Promise.resolve({ canonical: null, digest: null });
    if (inFlightFull && inFlightFull.input === input) {
      return includeCanonical
        ? inFlightFull.promise
        : inFlightFull.promise.then(result => ({ ...result, canonical: null }));
    }
    if (!includeCanonical && inFlightDigest && inFlightDigest.input === input) {
      return inFlightDigest.promise;
    }
    const promise = startCompute(input, includeCanonical).finally(() => {
      if (includeCanonical && inFlightFull?.promise === promise) inFlightFull = null;
      if (!includeCanonical && inFlightDigest?.promise === promise) inFlightDigest = null;
    });
    if (includeCanonical) inFlightFull = { input, promise };
    else inFlightDigest = { input, promise };
    return promise;
  }

  return {
    computeResult,
    computeSync: runSync,
    dispose(): void {
      disposed = true;
      inFlightFull = null;
      inFlightDigest = null;
      if (worker) {
        try { worker.terminate(); } catch { /* ignore */ }
        worker = null;
      }
      for (const entry of pending.values()) entry.resolve({ canonical: null, digest: null });
      pending.clear();
    },
  };
}
