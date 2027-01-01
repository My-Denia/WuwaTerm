import { NODE_ENVIRONMENT } from '../../lib/runtime/node.js';
import { POOL_LIMITS } from '../../lib/shared-pool.js';
import { createPool, fixtureEnvironment } from './pool-fixture.mjs';

export async function withPool(run) {
  const DB = createPool();
  try { return await run(DB, fixtureEnvironment(DB)); } finally { DB.close(); }
}

export const json = (body, status = 200, headers = {}) => Response.json(body, { status, headers });

export function core(capabilities, reply) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    const path = url.pathname.replace('/wuwaterm-api/', '');
    const body = init.body === undefined ? undefined : JSON.parse(init.body);
    calls.push({ path, body });
    if (path === 'v1/capabilities') return json({ api_version: 'v1', capabilities, request_id: 'req-caps' });
    return reply(path, body);
  };
  return { fetchImpl, calls, count: path => calls.filter(call => call.path === path).length };
}

export function withRoutes(fetchImpl, run) {
  return withPool(async (DB, environment) => {
    const mode = process.env.WUWATERM_RUNTIME_MODE;
    const previous = globalThis[NODE_ENVIRONMENT];
    const fetch = globalThis.fetch;
    try {
      process.env.WUWATERM_RUNTIME_MODE = 'selfhost';
      globalThis[NODE_ENVIRONMENT] = { ...environment, WUWATERM_RUNTIME_MODE: 'selfhost', WUWATERM_LOCAL_LIMITS: POOL_LIMITS };
      globalThis.fetch = fetchImpl;
      return await run(DB);
    } finally {
      globalThis.fetch = fetch;
      if (previous === undefined) delete globalThis[NODE_ENVIRONMENT];
      else globalThis[NODE_ENVIRONMENT] = previous;
      if (mode === undefined) delete process.env.WUWATERM_RUNTIME_MODE;
      else process.env.WUWATERM_RUNTIME_MODE = mode;
    }
  });
}

export const post = (path, body) => new Request(new URL(path, 'http://127.0.0.1'), {
  method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
});
