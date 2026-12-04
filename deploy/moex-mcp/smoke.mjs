// Read-only protocol/validation/cache check. No broker or account credentials.
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';

const cache = await mkdtemp(join(tmpdir(), 'moex-mcp-smoke-'));
let requests = 0;
const server = createServer((req, res) => {
  requests++;
  assert.equal(req.headers.authorization, undefined);
  assert.match(req.url, /candles\.json/);
  res.writeHead(200, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify({ candles: { columns: ['close'], data: [[300.5]] } }));
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const transport = new StdioClientTransport({
  command: process.execPath,
  args: [resolve('node_modules/@ru-financial-tools/moex-mcp/dist/cli.js')],
  env: { SystemRoot: process.env.SystemRoot || '', PATH: process.env.PATH || '',
    MOEX_ISS_BASE_URL: `http://127.0.0.1:${server.address().port}/iss`,
    MOEX_CACHE_PATH: join(cache, 'cache.sqlite') },
  stderr: 'inherit',
});
const client = new Client({ name: 'moex-readonly-smoke', version: '1.0.0' });
try {
  await client.connect(transport);
  const listing = await client.listTools();
  assert(listing.tools.some(t => t.name === 'iss_candles'));
  for (const tool of listing.tools) assert.equal(tool.inputSchema.type, 'object');
  const call = { name: 'iss_candles', arguments: { engine: 'stock', market: 'shares',
    secid: 'SBER', interval: 60, from: '2026-12-01', till: '2026-12-01' } };
  const first = await client.callTool(call);
  assert(!first.isError, JSON.stringify(first));
  assert(JSON.stringify(first).includes('300.5'));
  assert.deepEqual(await client.callTool(call), first);
  assert.equal(requests, 1, 'second request must use SQLite cache');
  const bad = await client.callTool({ name: 'iss_candles', arguments: { ...call.arguments,
    interval: 'not-a-number' } });
  assert(bad.isError);
  assert.equal(requests, 1, 'invalid arguments must not reach API');
  console.log(JSON.stringify({ status: 'PASS', tools: listing.tools.length,
    stdio: true, sqlite_cache: true, invalid_input_rejected: true }));
} finally {
  await client.close();
  await new Promise(resolve => server.close(resolve));
  await rm(cache, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
}
