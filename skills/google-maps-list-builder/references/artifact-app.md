# Google Maps List Builder — the web app (Claude Artifact)

`assets/maps-list-builder.html` is a ready-made page: pick a country and an area, it lists every GeoNames place
around it, searches Google Maps for each, dedupes, and downloads a CSV with `company_domain`. Any country.

## How it gets data

A published Artifact runs in a locked frame that cannot call outside APIs directly. The page instead calls the
viewer's **treg** connector through the Artifact `mcp` capability, so each person pays for their own calls at
treg's pass-through prices and no API key is ever in the page.

**One-time setup per viewer:** claude.ai → Settings → Connectors → *Add custom connector* → name it exactly
`treg`, URL `https://treg.to/mcp/`, then sign in to treg when prompted. The page looks the connector up by that
display name. A treg server configured only in Claude Code (`claude mcp add`) does not count: the browser page
cannot see Claude Code's MCP servers. The first Run asks you once to allow the page to use treg.

For the agent: check for the connector before publishing, and if it is missing give the person the steps above
and wait for them to confirm. Creating a connector is the person's own account change; never create it for them.

| Mode | treg endpoint | Price | What one call returns |
|---|---|---|---|
| City (default) | `crawl4ai.google.serp.maps` | ~$0.00023 | up to 100 businesses for "query" in a free-text location |
| Grid (exhaustive) | `dataforseo.x.serp-google-maps-live-advanced` | $0.002 | 100 businesses as seen from one coordinate at zoom 14 |

Rough costs: "dentist" across New York City, its neighbourhoods and nearby towns (113 places) ≈ $0.03. A 10 km grid ≈ 65 tiles ≈ $0.13;
30 km ≈ 600 tiles ≈ $1.20; halving the tile size (1.1 km, for dense centres) quadruples both. The page shows
the estimate before you press Run and a per-call spend cap.

## Publishing it (what Claude does when you ask)

Ask Claude: *"Publish the Google Maps list builder web app from the google-maps-list-builder skill."* Claude
publishes `assets/maps-list-builder.html` with the Artifact tool using exactly:

```
file_path:    skills/google-maps-list-builder/assets/maps-list-builder.html
files:        { "data/cities.csv": "skills/google-maps-list-builder/data/cities.csv" }
capabilities: { "mcp": { "servers": [ { "server": "treg", "tools": ["call"] } ] }, "downloads": true }
icon:         map
```

The page calls `callTool("treg", "call", {endpoint_id, params, max_cost_usd})`. If the publish result resolves
the connector to a different display name, update the two `'treg'` strings in the page's `callTool` and
`explainError` and republish. The artifact starts private; share it with teammates who also have treg.

First run asks the viewer to allow the page to use treg. Viewers without the connector see an "add treg" notice
and nothing else breaks.

## Without treg

The CLI in `references/core-files.md` calls the same two endpoints over treg's REST API (`POST
https://treg.to/call/<endpoint-id>`, header `X-Treg-Token`). If you would rather hold your own provider account,
any of these return Google Maps businesses by query + location; swap the endpoint and request shape in
`src/client.ts` (or in the page's `buildJobs`) and keep everything else:

| Provider | Notes |
|---|---|
| Apify `compass/crawler-google-places` | ~$0.006 per result, slowest, richest fields (emails with add-on) |
| SerpAPI Google Maps | $0.015 per search, 20 per page, very reliable |
| DataForSEO SERP Maps Live (direct) | $0.002 per call, 100 per call, `location_coordinate` for grids |
| Serper.dev Maps | $0.003 per call |
| RapidAPI Maps Data (`searchmaps.php`) | pay per request, 20 per search; what v1 of this skill used |

## Self-hosted UI (Express, optional)

If you prefer your own server, the CLI's client works behind a tiny Express form:

```bash
npm install express && npm install -D @types/express
```

`src/server.ts`:

```typescript
import express from 'express';
import { MapsClient } from './client.js';
import { resolveArea, placeLabel } from './geo.js';
import { exportCSV } from './csv.js';
import { tmpdir } from 'os';
import { join } from 'path';
import { readFile, unlink } from 'fs/promises';

const app = express();
app.use(express.urlencoded({ extended: true }));
const client = new MapsClient({ token: process.env.TREG_TOKEN!, requestsPerSecond: 2 });

app.get('/', (_req, res) => res.send(`<!DOCTYPE html><html><body style="font-family:sans-serif;max-width:600px;margin:40px auto">
<h1>Maps List Builder</h1><form method="POST" action="/scrape">
<p><input name="query" placeholder="dentist" required style="width:100%;padding:8px"></p>
<p><input name="area" placeholder="New York, US" required style="width:100%;padding:8px"></p>
<button type="submit">Scrape</button></form></body></html>`));

app.post('/scrape', async (req, res) => {
  const [name, cc = 'us'] = String(req.body.area).split(',').map((s: string) => s.trim());
  const area = resolveArea(name, cc);
  if (!area) return res.status(400).send('Unknown place');
  const all = [];
  for (const p of area.places) {
    try { all.push(...await client.search({ query: req.body.query, limit: 100 }, placeLabel(p))); } catch {}
  }
  const seen = new Set<string>();
  const unique = all.filter(p => !seen.has(p.place_id) && seen.add(p.place_id));
  const tmp = join(tmpdir(), `scrape-${Date.now()}.csv`);
  await exportCSV(unique, tmp);
  const csv = await readFile(tmp, 'utf-8'); await unlink(tmp);
  res.setHeader('Content-Type', 'text/csv');
  res.setHeader('Content-Disposition', `attachment; filename="maps-${Date.now()}.csv"`);
  res.send(csv);
});

app.listen(+(process.env.PORT || 3000), () => console.log('http://localhost:3000'));
```

Add `"serve": "tsx src/server.ts"` to `package.json` scripts. Deploys anywhere Node runs (Railway, Render, Fly.io,
Docker `node:20-slim`); set `TREG_TOKEN` as an environment variable there.
