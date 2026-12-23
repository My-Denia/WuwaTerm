// These two values are fixed by the self-host build; neither contains secrets.
// Public Sites builds leave them unset and retain the root-mounted UI.
export function isSelfHosted(): boolean {
  return process.env.NEXT_PUBLIC_WUWATERM_SELFHOST === '1';
}

export function workbenchBasePath(): string {
  return isSelfHosted() ? (process.env.NEXT_PUBLIC_WUWATERM_BASE_PATH || '') : '';
}

// Call only with an application-relative absolute path, before adding a query.
export function workbenchPath(path: string): string {
  return `${workbenchBasePath()}${path}`;
}

type Transport = (path: string, init: RequestInit) => Promise<Response>;
let localTransport: Transport | undefined;

// Only the static entry installs this adapter, before creating the React tree.
export function installLocalCore(transport: Transport) {
  localTransport = transport;
}

export function isLocalCore() {
  return localTransport !== undefined;
}

// Only the public site spends a shared allowance: a self-hosted instance has its own and local Core has none.
export function usesSharedQuota() {
  return !isSelfHosted() && !isLocalCore();
}

export function workbenchFetch(path: string, init: RequestInit) {
  return localTransport ? localTransport(path, init) : fetch(workbenchPath(path), init);
}
