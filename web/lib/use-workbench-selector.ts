'use client';

import { useMemo, useSyncExternalStore } from 'react';
import type { WorkbenchController, WorkbenchSnapshot } from './workbench-controller';
import { shallowEqual } from './workbench-selector';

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
