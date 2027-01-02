'use client';

import { startTransition, useEffect, useMemo, useRef, useState, useSyncExternalStore, type MutableRefObject } from 'react';
import type { WorkbenchController, WorkbenchSnapshot } from './workbench-controller.ts';
import { isLargeManuscript, shallowEqual, syncSettledSlice } from './workbench-selector.ts';

export { shallowEqual };

function selectorBinding<T>(
  controller: WorkbenchController,
  selector: (snapshot: WorkbenchSnapshot) => T,
  isEqual: (a: T, b: T) => boolean,
) {
  let hasMemo = false;
  let memoSnap: WorkbenchSnapshot | null = null;
  let memoVal: T;
  return {
    subscribe: (onStoreChange: () => void) => controller.subscribeSelector(selector, () => onStoreChange(), isEqual),
    getSnapshot: (): T => {
      const snap = controller.getSnapshot();
      if (hasMemo && Object.is(memoSnap, snap)) return memoVal;
      const next = selector(snap);
      if (hasMemo && isEqual(memoVal, next)) { memoSnap = snap; return memoVal; }
      hasMemo = true;
      memoSnap = snap;
      return (memoVal = next);
    },
  };
}

export function useWorkbenchSelector<T>(
  controller: WorkbenchController,
  selector: (snapshot: WorkbenchSnapshot) => T,
  isEqual: (a: T, b: T) => boolean = Object.is,
): T {
  const { subscribe, getSnapshot } = useMemo(
    () => selectorBinding(controller, selector, isEqual),
    [controller, selector, isEqual],
  );
  return useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
}

/**
 * Subscribe to a derived controller slice that commits immediately on small docs or structural
 * transitions and debounces large-manuscript keystrokes inside a transition.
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
  const [settled, setSettled] = useState<{ snap: WorkbenchSnapshot; value: T; active: boolean }>(() => {
    const snap = doc.getSnapshot();
    return { snap, value: read(snap), active };
  });
  // Synchronously align on reveal or document replacement so the first active render never reads a released session.
  const current = syncSettledSlice(settled, doc.getSnapshot(), active, read, isEqual);
  if (current !== settled) setSettled(current);
  const stateRef = useRef({
    snap: current.snap, val: current.value, active, deps, commit: (() => {}) as (transition?: boolean) => void,
    cfg: { read, isEqual, immediate, shouldDebounce, extraSubscribe, onCommit },
  });
  useEffect(() => {
    const st = stateRef.current;
    st.cfg = { read, isEqual, immediate, shouldDebounce, extraSubscribe, onCommit };
    if (active && (!st.active || st.snap.documentEpoch !== current.snap.documentEpoch)) {
      st.snap = current.snap;
      st.val = current.value;
    }
    st.active = active;
    const prev = st.deps;
    st.deps = deps;
    if (active && deps && (!prev || prev.length !== deps.length || deps.some((v, i) => !Object.is(v, prev[i])))) {
      queueMicrotask(() => st.commit(false));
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
      const st = stateRef.current;
      const live = doc.getSnapshot();
      const prevEpoch = st.snap.documentEpoch;
      st.snap = live;
      st.cfg.onCommit?.(live);
      const next = st.cfg.read(live);
      const sameVal = st.cfg.isEqual(st.val, next);
      if (sameVal && prevEpoch === live.documentEpoch) return;
      st.val = sameVal ? st.val : next;
      const update = { snap: live, value: st.val, active: true };
      if (transition) startTransition(() => setSettled(update));
      else setSettled(update);
    };
    const st = stateRef.current;
    st.commit = commit;
    const schedule = (now: boolean) => {
      clearTimeout(timer);
      if (now || !isLargeManuscript(doc.getSnapshot().draft)) commit();
      else timer = setTimeout(() => commit(true), delay);
    };
    if (flushRef) flushRef.current = () => { if (doc.getSnapshot() !== st.snap) commit(); };
    queueMicrotask(() => commit());
    const unsub = doc.subscribe(() => {
      const live = doc.getSnapshot();
      if (live === st.snap) return;
      if (st.snap.documentEpoch !== live.documentEpoch || st.cfg.immediate?.(st.snap, live)) { commit(); return; }
      if (st.cfg.shouldDebounce && !st.cfg.shouldDebounce(st.snap, live)) { st.snap = live; return; }
      schedule(false);
    });
    const unsubExtra = st.cfg.extraSubscribe?.(schedule);
    return () => { alive = false; st.commit = () => {}; unsub(); unsubExtra?.(); clearTimeout(timer); };
  }, [doc, active, delay, flushRef]);

  return current.value;
}
