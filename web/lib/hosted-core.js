import { boundedText, nonEmptyString } from './wire-text.js';
import { refundCharacters as refundPoolCharacters } from './shared-pool.js';
export { admitRequest, chargeCharacters } from './shared-pool.js';

let cfWaitUntil = null;

/** Keeps D1 refunds alive on Cloudflare Workers even after a cancelled stream response. */
export function refundCharacters(environment, day, characters) {
  const pending = refundPoolCharacters(environment, day, characters);
  if (cfWaitUntil) try { cfWaitUntil(pending); } catch { /* outside request context */ }
  return pending;
}

export function coreAuth(configured) {
  return { headers: { authorization: `Bearer ${configured.token}` }, credentials: 'omit' };
}

const EXPECTED_API_MOUNT_PATH = '/wuwaterm-api/';

function validPinnedHostname(hostname) {
  if (!boundedText(hostname, 253) || hostname !== hostname.toLowerCase()) return false;
  if (hostname.includes(':') || /^\d{1,3}(?:\.\d{1,3}){3}$/u.test(hostname)) return false;
  if (
    hostname === 'localhost' ||
    hostname.endsWith('.localhost') ||
    hostname.endsWith('.local') ||
    hostname.endsWith('.internal') ||
    hostname.endsWith('.home.arpa')
  ) {
    return false;
  }
  return hostname.includes('.') && hostname.split('.').every(
    (label) => /^(?!-)[a-z0-9-]{1,63}(?<!-)$/u.test(label),
  );
}

function configuredSelfhostUpstream(environment) {
  const baseValue = environment?.WUWATERM_API_BASE_URL;
  const token = environment?.WUWATERM_SITE_DEVICE_TOKEN;
  if (!boundedText(baseValue, 2_048) || baseValue !== baseValue.trim()
    || !boundedText(token, 4_096) || token !== token.trim()) return null;
  // Check the literal authority as well as the parsed URL. URL parsing accepts
  // alternate IPv4 spellings and normalizes dot segments, which we do not.
  const literal = /^(https?):\/\/([^/?#]+)(\/[^?#]*)?$/u.exec(baseValue);
  if (!literal) return null;
  let baseUrl;
  try { baseUrl = new URL(baseValue); } catch { return null; }
  if (baseUrl.username || baseUrl.password || baseUrl.search || baseUrl.hash
    || literal[2] !== baseUrl.host || baseUrl.port === '0'
    || (literal[3] || '/') !== baseUrl.pathname
    || !/^\/(?:[a-zA-Z0-9_-]+\/)*[a-zA-Z0-9_-]*$/u.test(baseUrl.pathname)) return null;
  if (baseUrl.protocol === 'http:') {
    if (!['127.0.0.1', '[::1]'].includes(baseUrl.hostname)) return null;
  } else if (baseUrl.protocol === 'https:') {
    const host = environment?.WUWATERM_API_ALLOWED_HOST;
    if (!boundedText(host, 253) || host !== baseUrl.hostname
      || host !== host.toLowerCase() || !host.includes('.')
      || !host.split('.').every(label => /^(?!-)[a-z0-9-]{1,63}(?<!-)$/u.test(label))) return null;
  } else return null;
  if (!baseUrl.pathname.endsWith('/')) baseUrl.pathname += '/';
  return { baseValue, baseUrl, token };
}

// Exported for Node's startup validation and private admission boundary.
export function configuredUpstream(environment) {
  if (environment?.WUWATERM_RUNTIME_MODE === 'selfhost') return configuredSelfhostUpstream(environment);
  if (environment?.WUWATERM_RUNTIME_MODE !== undefined && environment.WUWATERM_RUNTIME_MODE !== 'public') return null;
  const baseValue = environment?.WUWATERM_API_BASE_URL;
  const allowedHost = environment?.WUWATERM_API_ALLOWED_HOST;
  const token = environment?.WUWATERM_SITE_DEVICE_TOKEN;
  if (!nonEmptyString(baseValue) || !nonEmptyString(allowedHost) || !nonEmptyString(token)) {
    return null;
  }
  if (!validPinnedHostname(allowedHost)) return null;
  if (
    baseValue !== `https://${allowedHost}${EXPECTED_API_MOUNT_PATH}`
    && baseValue !== `https://${allowedHost}${EXPECTED_API_MOUNT_PATH.slice(0, -1)}`
  ) return null;

  let baseUrl;
  try {
    baseUrl = new URL(baseValue);
  } catch {
    return null;
  }
  if (
    baseUrl.protocol !== 'https:' ||
    baseUrl.username ||
    baseUrl.password ||
    baseUrl.port ||
    baseUrl.search ||
    baseUrl.hash ||
    baseUrl.hostname.toLowerCase() !== allowedHost
  ) {
    return null;
  }

  const normalizedPath = baseUrl.pathname.endsWith('/')
    ? baseUrl.pathname
    : `${baseUrl.pathname}/`;
  if (normalizedPath !== EXPECTED_API_MOUNT_PATH) return null;
  baseUrl.pathname = EXPECTED_API_MOUNT_PATH;

  return {
    baseValue,
    baseUrl,
    token,
  };
}

/** @returns {Promise<Record<string, unknown>>} */
export async function runtimeEnvironment() {
  if (typeof process !== 'undefined' && process.env.WUWATERM_RUNTIME_MODE === 'selfhost') {
    // The Node startup hook installs a validated DB-backed environment. Never
    // fall back to the process environment when that initialization failed.
    return globalThis[Symbol.for('wuwaterm.node.environment')] ?? {};
  }
  try {
    const workers = await import('cloudflare:workers');
    if (typeof workers.waitUntil === 'function') cfWaitUntil = workers.waitUntil;
    return workers.env;
  } catch {
    return process.env;
  }
}

// The values a client must never see: the device token exactly, and the upstream's own addresses case-insensitively.
export function sensitiveToUpstream(value, configured, upstreamUrl) {
  return containsSensitiveValue(value, [configured.token], [
    configured.baseValue,
    upstreamUrl.origin,
    upstreamUrl.hostname,
    configured.baseUrl.pathname === '/' ? null : configured.baseUrl.pathname,
    upstreamUrl.toString(),
  ]);
}

function containsSensitiveValue(value, exactValues, caseInsensitiveValues = []) {
  const projectedStrings = Object.values(value).filter(
    (field) => typeof field === 'string',
  );
  const serialized = JSON.stringify(value);
  const exactMatch = exactValues.some((sensitive) => {
    if (!nonEmptyString(sensitive)) return false;
    const escapedSensitive = JSON.stringify(sensitive).slice(1, -1);
    return projectedStrings.some((field) => field.includes(sensitive))
      || serialized.includes(escapedSensitive);
  });
  if (exactMatch) return true;
  const foldedStrings = projectedStrings.map((field) => field.toLowerCase());
  const foldedSerialized = serialized.toLowerCase();
  return caseInsensitiveValues.some((sensitive) => {
    if (!nonEmptyString(sensitive)) return false;
    const folded = sensitive.toLowerCase();
    const escapedFolded = JSON.stringify(sensitive).slice(1, -1).toLowerCase();
    return foldedStrings.some((field) => field.includes(folded))
      || foldedSerialized.includes(escapedFolded);
  });
}
