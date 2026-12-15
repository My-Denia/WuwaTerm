// Cross-checks the vendored fixture in `tests/fixtures/established-renderings-v1.json`
// against the backend checkout's own copy. The copy is vendored because the current
// release pin (Core v0.24.0, f48597a...) predates the fixture's introduction in Core
// 9f8b1362928f86b134f18d9bbcc58f937101982d. Skipping is allowed ONLY for that known
// old pin with the fixture absent; any other backend commit missing
// `contracts/established-renderings-v1.json` fails, so a future fixture deletion in
// Core can never pass here silently. Behavior itself is pinned by
// `tests/established-renderings-contract.test.mjs`, which needs no backend checkout.
//
// A Core advertising `long-doc-ledger-v1` (Core ADR 0026) widens the anchor bound to 12
// pairs while the vendored snapshot still pins the pre-ledger 6-pair expectation Web
// extraction uses; that one case is compared against the published bound instead of the
// snapshot, and every other case stays strictly equal.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { CAPABILITY_LONG_DOC_LEDGER, LONG_DOC_LEDGER_LIMITS } from '../../lib/knowledge-query.js';
import { requireBackendCheckout } from './backend-source.mjs';

const KNOWN_PRE_FIXTURE_PIN = 'f48597a0a96a96c578f169b853d1f7806d42bc6a';

function backendHead(root) {
  try {
    return execFileSync('git', ['-C', root, 'rev-parse', 'HEAD'], { stdio: ['ignore', 'pipe', 'pipe'] })
      .toString('utf8').trim();
  } catch {
    return null;
  }
}

function advertisesLongDocLedger(root) {
  const openapi = JSON.parse(readFileSync(join(root, 'docs', 'api', 'openapi.json'), 'utf8'));
  const capabilities = openapi.components?.schemas?.CapabilitiesResponseBody?.properties?.capabilities?.items?.enum ?? [];
  return Array.isArray(capabilities) && capabilities.includes(CAPABILITY_LONG_DOC_LEDGER);
}

test('vendored established-renderings fixture matches the backend checkout', (t) => {
  const backendRoot = requireBackendCheckout();
  const backendFixturePath = join(backendRoot, 'contracts', 'established-renderings-v1.json');
  if (!existsSync(backendFixturePath)) {
    const head = backendHead(backendRoot);
    assert.equal(
      head,
      KNOWN_PRE_FIXTURE_PIN,
      `backend checkout at ${head ?? 'unknown'} is missing contracts/established-renderings-v1.json; `
      + 'only the known pre-fixture pin f48597a0a96a96c578f169b853d1f7806d42bc6a may skip',
    );
    t.skip('pinned backend predates contracts/established-renderings-v1.json (Core 9f8b1362); vendored copy is pinned by tests/established-renderings-contract.test.mjs');
    return;
  }
  const vendored = JSON.parse(readFileSync(new URL('../fixtures/established-renderings-v1.json', import.meta.url), 'utf8'));
  const backend = JSON.parse(readFileSync(backendFixturePath, 'utf8'));
  if (!advertisesLongDocLedger(backendRoot)) {
    assert.deepEqual(vendored, backend);
    return;
  }
  assert.equal(backend.version, vendored.version);
  assert.equal(backend.function, vendored.function);
  const backendCases = new Map(backend.cases.map(case_ => [case_.name, case_]));
  assert.deepEqual(
    [...backendCases.keys()].sort(),
    vendored.cases.map(case_ => case_.name).sort(),
  );
  for (const vendoredCase of vendored.cases) {
    const backendCase = backendCases.get(vendoredCase.name);
    if (vendoredCase.name !== 'established_renderings_cap') {
      assert.deepEqual(vendoredCase, backendCase, vendoredCase.name);
      continue;
    }
    const cap = LONG_DOC_LEDGER_LIMITS.documentAnchorEstablishedRenderings;
    assert.equal(backendCase.bounded_expected.length, cap);
    assert.deepEqual(backendCase.bounded_expected, backendCase.expected.slice(0, cap));
  }
});
