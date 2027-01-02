'use client';

import { startTransition, useEffect, useMemo, useRef, useState, useSyncExternalStore, type MutableRefObject } from 'react';
import type { WorkbenchController, WorkbenchSnapshot } from './workbench-controller.ts';
import { isLargeManuscript, shallowEqual } from './workbench-selector.ts';

export { shallowEqual };

function createSelectorStoreBinding<T>(
  controller: WorkbenchController,
  selector: (snapshot: WorkbenchSnapshot) => T,
  isEqual: (a: T, b: T) => boolean,
): {
  subscribe: (onStoreChange: () => void) => () => void;
  getSnapshot: () => T;
} {
  let hasMemo = false;
  let memoizedSnapshot: WorkbenchSnapshot | null = null;
  let memoizedValue: T;

  const getSnapshot = (): T => {
    const snap = controller.getSnapshot();
    if (hasMemo && Object.is(memoizedSnapshot, snap)) {
      return memoizedValue;
    }
    const next = selector(snap);
    if (hasMemo && isEqual(memoizedValue, next)) {
      memoizedSnapshot = snap;
      return memoizedValue;
    }
    hasMemo = true;
    memoizedSnapshot = snap;
    memoizedValue = next;
    return next;
  };

  const subscribe = (onStoreChange: () => void): (() => void) =>
    controller.subscribeSelector(selector, () => onStoreChange(), isEqual);

  return { subscribe, getSnapshot };
}

/**
 * Fine-grained React subscription hook over `WorkbenchController`.
 * Uses `controller.subscribeSelector` and memoizes the selected slice by `isEqual`
 * (default `Object.is`) so consumers only re-render when their selected slice changes.
 * Pass a stable selector (e.g. module-level function) for zero subscription churn.
 */
export function useWorkbenchSelector<T>(
  controller: WorkbenchController,
  selector: (snapshot: WorkbenchSnapshot) => T,
  isEqual: (a: T, b: T) => boolean = Object.is,
): T {
  const { subscribe, getSnapshot } = useMemo(
    () => createSelectorStoreBinding(controller, selector, isEqual),
    [controller, selector, isEqual],
  );

  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/**
 * Subscribe to a derived controller slice that commits immediately on small docs or structural
 * transitions and debounces large-manuscript keystrokes inside a transition, bailing out when
 * `isEqual` holds.
 */
export function useSettledSlice<T>(
  doc: WorkbenchController,
  read: (s: WorkbenchSnapshot) => T,
  options: {
    active?: boolean;
    delay?: number;
    deps?: readonly unknown[];
    isEqual?: (a: T, b: T) => boolean;
    immediate?: (prev: WorkbenchSnapshot, next: WorkbenchSnapshot) => boolean;
    shouldDebounce?: (prev: WorkbenchSnapshot, next: WorkbenchSnapshot) => boolean;
    flushRef?: MutableRefObject<() => void>;
    extraSubscribe?: (schedule: (now: boolean) => void) => () => void;
    onCommit?: (snap: WorkbenchSnapshot) => void;
  } = {},
): T {
  const { active = true, delay = 200, deps, isEqual = Object.is, immediate, shouldDebounce, flushRef, extraSubscribe, onCommit } = options;
  const [value, setValue] = useState<T>(() => read(doc.getSnapshot()));
  const lastSnap = useRef<WorkbenchSnapshot>(doc.getSnapshot());
  const lastVal = useRef<T>(value);
  const commitRef = useRef<(transition?: boolean) => void>(() => {});
  const prevDeps = useRef<readonly unknown[] | undefined>(deps);
  const cfg = useRef({ read, isEqual, immediate, shouldDebounce, extraSubscribe, onCommit });
  useEffect(() => {
    cfg.current = { read, isEqual, immediate, shouldDebounce, extraSubscribe, onCommit };
    const prev = prevDeps.current;
    prevDeps.current = deps;
    if (active && deps && (!prev || prev.length !== deps.length || deps.some((v, i) => !Object.is(v, prev[i])))) {
      queueMicrotask(() => commitRef.current(false));
    }
  });

  useEffect(() => {
    if (!active) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const commit = (transition = false) => {
      if (!alive) return;
      clearTimeout(timer);
      timer = undefined;
      const live = doc.getSnapshot();
      lastSnap.current = live;
      cfg.current.onCommit?.(live);
      const next = cfg.current.read(live);
      if (cfg.current.isEqual(lastVal.current, next)) return;
      lastVal.current = next;
      if (transition) startTransition(() => setValue(next));
      else setValue(next);
    };
    commitRef.current = commit;
    const schedule = (now: boolean) => {
      clearTimeout(timer);
      if (now || !isLargeManuscript(doc.getSnapshot().draft)) commit();
      else timer = setTimeout(() => commit(true), delay);
    };
    if (flushRef) flushRef.current = () => { if (doc.getSnapshot() !== lastSnap.current) commit(); };
    // Defer initial sync to microtask so activating a tab never triggers cascading setState-in-effect.
    queueMicrotask(() => commit());
    const unsub = doc.subscribe(() => {
      const live = doc.getSnapshot();
      const prev = lastSnap.current;
      if (live === prev) return;
      if (cfg.current.immediate?.(prev, live)) { commit(); return; }
      if (cfg.current.shouldDebounce && !cfg.current.shouldDebounce(prev, live)) { lastSnap.current = live; return; }
      schedule(false);
    });
    const unsubExtra = cfg.current.extraSubscribe?.(schedule);
    return () => {
      alive = false;
      commitRef.current = () => {};
      unsub();
      unsubExtra?.();
      clearTimeout(timer);
    };
  }, [doc, active, delay, flushRef]);

  return value;
}
