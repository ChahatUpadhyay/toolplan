// node measure.mjs [measured runs per variant]
// Synthetic HTTP topology experiment. No model, credentials, MCP SDK, or WAN.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer, request, Agent } from "node:http";
import { performance } from "node:perf_hooks";

const runs = Number(process.argv[2] ?? 200);
assert(Number.isInteger(runs) && runs >= 20 && runs <= 5000, "Use 20–5000 runs");
const warmups = 20;
const host = "127.0.0.1";
const agent = new Agent({ keepAlive: true, maxSockets: 8 });
const ids = Array.from({ length: 24 }, (_, i) => i + 1);
const inventory = new Map(ids.map(id => [id, {
  id, units: (id * 7) % 31, notes: "x".repeat(1200)
}]));
const project = rows => rows.filter(x => x.units < 5).map(x => x.id);
const expected = ids.filter(id => inventory.get(id).units < 5);

async function readBody(stream) {
  const chunks = [];
  for await (const chunk of stream) chunks.push(chunk);
  return Buffer.concat(chunks);
}

async function serve(handle) {
  const server = createServer(async (req, res) => {
    try {
      const answer = await handle(JSON.parse(await readBody(req)));
      const payload = JSON.stringify(answer);
      res.writeHead(200, { "content-type": "application/json", "content-length": Buffer.byteLength(payload) });
      res.end(payload);
    } catch {
      res.writeHead(500).end();
    }
  });
  server.listen(0, host);
  await once(server, "listening");
  return server;
}

// Count application body bytes only on the first link, in both directions.
function post(port, data, stats) {
  const body = JSON.stringify(data);
  const bytes = Buffer.byteLength(body);
  const headers = { "content-type": "application/json", "content-length": bytes };
  return new Promise((resolve, reject) => {
    const req = request({ host, port, agent, method: "POST", headers }, async res => {
      try {
        const buffer = await readBody(res);
        assert.equal(res.statusCode, 200);
        if (stats) {
          stats.bodyBytes += bytes + buffer.length;
          stats.hostPosts++;
        }
        resolve(JSON.parse(buffer));
      } catch (err) { reject(err); }
    });
    req.setTimeout(5000, () => req.destroy(new Error("Loopback timeout")));
    req.on("error", reject);
    req.end(body);
  });
}

const backend = await serve(({ keys, reduce }) => {
  const rows = keys.map(key => inventory.get(key));
  return reduce ? project(rows) : rows;
});
const direct = backend.address().port;
const relay = await serve(data => post(direct, data));
const via = relay.address().port;
const cases = [
  ["Serial, direct", direct, 1, false, false],
  ["Serial, relay", via, 1, false, false],
  ["Parallel, direct", direct, 8, false, false],
  ["Parallel, relay", via, 8, false, false],
  ["Bulk, relay", via, 1, true, false],
  ["Bulk + projection, relay", via, 1, true, true]
].map(([name, port, width, bulk, reduce]) => ({
  name, port, width, bulk, reduce, times: []
}));

async function measure(variant, record) {
  const { port, width, bulk, reduce } = variant;
  const stats = { hostPosts: 0, bodyBytes: 0 };
  const start = performance.now();
  let rows = [];
  if (bulk) {
    rows = await post(port, { keys: ids, reduce }, stats);
  } else {
    for (let i = 0; i < ids.length; i += width) {
      const batch = ids.slice(i, i + width);
      const responses = await Promise.all(batch.map(id => post(port, { keys: [id], reduce }, stats)));
      rows.push(...responses.flat());
    }
  }
  const result = reduce ? rows : project(rows);
  const elapsed = performance.now() - start;
  assert.deepEqual(result, expected);
  assert.equal(stats.hostPosts, bulk ? 1 : ids.length);
  if (record) {
    variant.times.push(elapsed);
    variant.stats = stats;
  }
}

try {
  // Rotate the starting variant to distribute warm-up and scheduling effects.
  for (let r = 0; r < warmups + runs; r++) {
    for (let k = 0; k < cases.length; k++) {
      await measure(cases[(k + r) % cases.length], r >= warmups);
    }
  }
  const results = cases.map(({ name, stats, times, port }) => {
    times.sort((a, b) => a - b);
    const ms = p => Number(times[Math.ceil(runs * p) - 1].toFixed(3));
    return { name, ...stats, totalPosts: stats.hostPosts * (port === via ? 2 : 1),
      p50ms: ms(0.50), p95ms: ms(0.95) };
  });
  console.log(JSON.stringify({ node: process.version, platform: process.platform,
    warmups, runs, idsBelowFiveUnits: expected, results }, null, 2));
} finally {
  agent.destroy();
  relay.close();
  backend.close();
}
