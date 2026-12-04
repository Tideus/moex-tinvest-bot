// Optional public read only. Never loads dotenv or forwards credentials.
import assert from 'node:assert/strict';
import { resolve } from 'node:path';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
const date = process.argv[2];
assert(/^\d{4}-\d{2}-\d{2}$/.test(date), 'pass a completed YYYY-MM-DD');
const transport = new StdioClientTransport({
  command: process.execPath,
  args: [resolve('node_modules/@ru-financial-tools/moex-mcp/dist/cli.js')],
  env: { SystemRoot: process.env.SystemRoot || '', PATH: process.env.PATH || '',
    MOEX_ISS_BASE_URL: 'https://iss.moex.com/iss', MOEX_CACHE_DISABLED: '1',
    NODE_EXTRA_CA_CERTS: resolve('../ubuntu/certificates/russian_trusted_root_ca.crt') },
  stderr: 'inherit',
});
const client = new Client({ name: 'moex-public-probe', version: '1.0.0' });
try {
  await client.connect(transport);
  const result = await client.callTool({ name: 'iss_candles', arguments: {
    engine: 'stock', market: 'shares', secid: 'SBER', interval: 60,
    from: date, till: date } });
  assert(!result.isError, JSON.stringify(result));
  const data = JSON.parse(result.content.find(item => item.type === 'text').text);
  assert(data.candles.data.length > 0, 'empty is not success');
  console.log(JSON.stringify({ status: 'PASS', endpoint: 'iss.moex.com', date,
    rows: data.candles.data.length, credentials: false }));
} finally { await client.close(); }
