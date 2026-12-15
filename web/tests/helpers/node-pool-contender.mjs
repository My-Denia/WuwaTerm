import { createNodeEnvironment } from '../../lib/runtime/node.js';
import { admitRequest } from '../../lib/shared-pool.js';

const environment = createNodeEnvironment(process.env);
process.send('ready');
process.on('message', async message => {
  if (message !== 'go') return;
  const started = performance.now();
  const result = await admitRequest(environment, 'terms');
  const outcome = {
    status: result.ok ? 200 : result.response.status,
    reason: result.ok ? null : (await result.response.json()).reason,
    elapsedMs: Math.round(performance.now() - started),
  };
  process.send(outcome, () => {
    environment.DB.close();
    process.disconnect();
  });
});
