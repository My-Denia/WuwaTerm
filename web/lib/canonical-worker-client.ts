// Debounced Web Worker client for canonical manuscript serialization.
// Small drafts compute asynchronously on a microtask without spawning a Worker
// (avoiding unnecessary worker script fetches during lightweight quick-mode work);
// large or multi-segment manuscripts offload to a dedicated module Worker.
// Transparently falls back to synchronous canonicalOf() in Node/test/SSR or on
// async Worker error, preserving exact canonical results for in-flight requests.
// Zero React imports.
import type { EntityProfile } from './entity-profiles.ts';
import { alignmentsForCopy, translationStateFor } from './draft-ownership.ts';
import { paragraphProtectionOf } from './workbench-protection.ts';
import { canonicalDigest, validManuscriptText } from './manuscript.js';
import { canonicalOf } from './workbench-store.ts';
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
  canonical: string | null;
  digest: string | null;
};

/** Drop a retained canonical JSON string while preserving `input` and `digest` for fast-path checks. */
export function dropCanonicalValue<T extends { input: CanonicalInput; value: string | null; digest: string | null }>(
  result: T | null,
): T | null {
  if (!result || result.value === null) return result;
  return { ...result, value: null };
}

/** Coalesce concurrent full-canonical requests for the same `CanonicalInput` reference. */
export function createCanonicalResultCoalescer() {
  let inFlight: { input: CanonicalInput; promise: Promise<CanonicalResult> } | null = null;
  return {
    run(input: CanonicalInput, compute: () => Promise<CanonicalResult>): Promise<CanonicalResult> {
      if (inFlight && inFlight.input === input) return inFlight.promise;
      const promise = compute().finally(() => {
        if (inFlight?.promise === promise) inFlight = null;
      });
      inFlight = { input, promise };
      return promise;
    },
    clear(): void {
      inFlight = null;
    },
  };
}

export type CanonicalComputer = {
  /** Compute canonical manuscript asynchronously (off-main-thread when Worker is available and needed). */
  compute(input: CanonicalInput): Promise<string | null>;
  /** Compute canonical manuscript and its 64-character SHA-256 digest asynchronously. */
  computeResult(input: CanonicalInput, options?: { includeCanonical?: boolean }): Promise<CanonicalResult>;
  /** Compute canonical manuscript synchronously (for save/leave-guard confirmation). */
  computeSync(input: CanonicalInput): string | null;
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

function runSync(input: CanonicalInput): string | null {
  return canonicalOf(input.draft, input.choices, input.reports, input.semantic, input.basis, {
    formatEnvelope: input.formatEnvelope ?? null,
    entityProfiles: input.entityProfiles ?? [],
  });
}

function runResultSync(input: CanonicalInput, includeCanonical: boolean): CanonicalResult {
  const canonical = runSync(input);
  return {
    canonical: includeCanonical ? canonical : null,
    digest: canonicalDigest(canonical),
  };
}

export function createCanonicalComputer(options: CanonicalComputerOptions = {}): CanonicalComputer {
  const charThreshold = options.offloadCharThreshold ?? WORKER_OFFLOAD_CHAR_THRESHOLD;
  let worker: Worker | null = null;
  let workerBroken = options.disableWorker === true;
  let nextId = 0;
  let disposed = false;
  const pending = new Map<number, PendingResolver>();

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
        entry.resolve(runResultSync(entry.input, entry.includeCanonical));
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
      instance.addEventListener('message', (event: MessageEvent<{ id: number; canonical: string | null; digest?: string | null }>) => {
        const entry = pending.get(event.data.id);
        if (!entry) return;
        pending.delete(event.data.id);
        const rawCanonical = event.data.canonical ?? null;
        const digest = event.data.digest !== undefined ? event.data.digest : canonicalDigest(rawCanonical);
        entry.resolve({
          canonical: entry.includeCanonical ? rawCanonical : null,
          digest,
        });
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

  function computeResult(
    input: CanonicalInput,
    resultOptions: { includeCanonical?: boolean } = {},
  ): Promise<CanonicalResult> {
    const includeCanonical = resultOptions.includeCanonical !== false;
    if (disposed) return Promise.resolve({ canonical: null, digest: null });
    if (!shouldOffloadCanonicalToWorker(input, charThreshold)) {
      return Promise.resolve().then(() => (disposed ? { canonical: null, digest: null } : runResultSync(input, includeCanonical)));
    }
    const instance = ensureWorker();
    if (!instance) {
      return Promise.resolve().then(() => (disposed ? { canonical: null, digest: null } : runResultSync(input, includeCanonical)));
    }
    const id = ++nextId;
    return new Promise<CanonicalResult>(resolve => {
      pending.set(id, { input, includeCanonical, resolve });
      try {
        instance.postMessage({
          ...input, id,
          includeCanonical,
          translationState: translationStateFor(input.draft),
          paragraphProtection: paragraphProtectionOf(input.draft),
          legacy: alignmentsForCopy(input.draft),
        });
      } catch {
        pending.delete(id);
        failWorkerToFallback();
        resolve(disposed ? { canonical: null, digest: null } : runResultSync(input, includeCanonical));
      }
    });
  }

  return {
    compute(input: CanonicalInput): Promise<string | null> {
      return computeResult(input, { includeCanonical: true }).then(result => result.canonical);
    },
    computeResult,
    computeSync(input: CanonicalInput): string | null {
      return runSync(input);
    },
    dispose(): void {
      disposed = true;
      if (worker) {
        try { worker.terminate(); } catch { /* ignore */ }
        worker = null;
      }
      for (const entry of pending.values()) entry.resolve({ canonical: null, digest: null });
      pending.clear();
    },
  };
}
