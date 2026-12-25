// Replaces hosted-core.js in the static build only. The browser knows neither
// a device token nor a private upstream address. Core admits the session.
export function configuredUpstream() {
  return { baseUrl: new URL(location.origin), baseValue: location.origin };
}
export function coreAuth() {
  return { headers: {}, credentials: 'same-origin' };
}
export function admitRequest() { return { ok: true }; }
export function chargeCharacters() { return { ok: true }; }
export function chargeUnit() { return { ok: true }; }
export function unitFits() { return true; }
export function sensitiveToUpstream() { return false; }
export function runtimeEnvironment() { return environment; }

// WeakMap caches in the shared adapter must never span a generation change.
let environment;
export function changeGeneration(ready) {
  environment = ready ? { WUWATERM_RUNTIME_MODE: 'local' } : undefined;
}
