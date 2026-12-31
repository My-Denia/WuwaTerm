import { validOfficialCollisionsRequest, validOfficialCollisionsResponse } from './official-collisions.js';
import type { KnownOfficialTerm } from './consistency-lqa';
import type { TermbaseDirection } from './termbase';
import { workbenchFetch } from './ui-runtime.ts';

type OfficialCheck = 'failed' | 'clear' | KnownOfficialTerm;
export type OfficialChecks = { revision: string | null; results: ReadonlyMap<string, OfficialCheck | symbol> };

export function checkKey(source: string, direction: TermbaseDirection) {
  return direction + ':' + source.trim();
}

export function recordCheck(previous: OfficialChecks, revision: string | null, key: string, request: symbol, result?: OfficialCheck): OfficialChecks {
  // A late response must not replace a newer dictionary's checks.
  if (result && (previous.revision !== revision || previous.results.get(key) !== request)) return previous;
  const results = new Map(previous.revision === revision && revision ? previous.results : []);
  results.set(key, result ?? request);
  return { revision, results };
}

// The editor names the target language. Core returns the source language in each match.
export async function checkOfficialTerm(source: string, direction: TermbaseDirection): Promise<OfficialCheck> {
  const input = { direction: direction === 'en' ? 'zh_to_en' : 'en_to_zh', sources: [source.trim()] };
  if (!input.sources[0] || !validOfficialCollisionsRequest(input)) return 'failed';
  try {
    const response = await workbenchFetch('/api/terms/official-collisions', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(input),
      cache: 'no-store',
      signal: AbortSignal.timeout(20_000),
    });
    if (!response.ok) return 'failed';
    const data = await response.json();
    if (!validOfficialCollisionsResponse(data, input)) return 'failed';
    const match = data.matches[0];
    if (!match) return 'clear';
    if (match.source !== input.sources[0]) return 'failed';
    return { zh: match.zh, en: match.en };
  } catch {
    return 'failed';
  }
}
