# Google Maps List Builder — core files (local CLI)

Copy these into a fresh project (see SKILL.md → Project Setup), plus `data/cities.csv` from this skill folder
(or regenerate it with `scripts/build_geo_db.py`). Works for any country.

The CLI calls Google Maps through **treg** (https://treg.to), the same two endpoints the web app uses, over
treg's plain REST API: `POST https://treg.to/call/<endpoint-id>` with an `X-Treg-Token` header. treg relays the
provider's response unchanged, charges the provider's own price (0% markup) from a prepaid balance, and never
bills a failed call. `X-Treg-Route-Max-Cost` caps each call.

| Mode | Endpoint | Price | Returns |
|---|---|---|---|
| City | `crawl4ai.google.serp.maps` | ~$0.00023 | up to 100 businesses for a query in a free-text location |
| Grid | `dataforseo.x.serp-google-maps-live-advanced` | $0.002 | 100 businesses as seen from one coordinate at zoom 14 |

```
google-maps-scraper/
  data/cities.csv      # GeoNames places >= 15,000 people, worldwide (CC-BY 4.0)
  src/index.ts         # CLI entry point
  src/geo.ts           # Area resolver, region filter, grid tiles
  src/client.ts        # treg client: rate limit, retries, cost cap, both providers normalised
  src/csv.ts           # CSV export
  src/types.ts         # Interfaces
```

### src/types.ts

```typescript
export interface SearchParams {
  query: string;        // "dentist", "roofing contractor"
  limit?: number;       // rows per call (default 100, provider max 100)
  language?: string;    // default "en"
}

export interface NearbyParams extends SearchParams {
  lat: number;
  lng: number;
  zoom?: number;        // 14 = ~2.4 km tile (default)
}

export interface Place {
  place_id: string;
  name: string;
  category?: string;
  address: string;
  phone?: string;
  website?: string;
  company_domain?: string;
  rating?: number;
  reviews_count?: number;
  lat: number;
  lng: number;
  search_location: string;
}
```

### src/geo.ts

```typescript
import { readFileSync } from 'fs';
import { join, dirname } from 'path';
import { fileURLToPath } from 'url';

export interface GeoRow {
  country: string; country_name: string; region_code: string; region: string;
  city: string; feature: string; lat: number; lng: number; population: number;
}

let cache: GeoRow[] | null = null;

function splitCSV(line: string): string[] {
  const parts: string[] = []; let cur = ''; let q = false;
  for (let i = 0; i < line.length; i++) {
    const ch = line[i];
    if (ch === '"') { if (q && line[i + 1] === '"') { cur += '"'; i++; } else q = !q; }
    else if (ch === ',' && !q) { parts.push(cur); cur = ''; }
    else cur += ch;
  }
  parts.push(cur); return parts;
}

export function loadPlaces(): GeoRow[] {
  if (cache) return cache;
  const here = dirname(fileURLToPath(import.meta.url));
  const raw = readFileSync(join(here, '..', 'data', 'cities.csv'), 'utf-8');
  const lines = raw.replace(/\r/g, '').split('\n').filter(Boolean);
  const head = splitCSV(lines[0]);
  cache = lines.slice(1).map(line => {
    const p = splitCSV(line); const o: any = {};
    head.forEach((h, i) => { o[h] = p[i] ?? ''; });
    o.lat = +o.lat; o.lng = +o.lng; o.population = +o.population || 0;
    return o as GeoRow;
  });
  return cache;
}

export function haversineKm(aLat: number, aLng: number, bLat: number, bLng: number): number {
  const R = 6371, d2r = Math.PI / 180, dLat = (bLat - aLat) * d2r, dLng = (bLng - aLng) * d2r;
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(aLat * d2r) * Math.cos(bLat * d2r) * Math.sin(dLng / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(h));
}

const norm = (s: string) => s.toLowerCase().normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/\bcity\b/g, '').replace(/[^a-z0-9]+/g, ' ').trim();
export const areaRadiusKm = (pop: number) => (pop > 5e6 ? 30 : pop > 1e6 ? 20 : 10);

/** "New York" + "US" -> New York City plus every GeoNames place in the same state within 30 km (boroughs, neighbourhoods, suburbs). */
export function resolveArea(name: string, country?: string): { centre: GeoRow; radiusKm: number; places: GeoRow[] } | null {
  const n = norm(name); if (!n) return null;
  const pool = loadPlaces().filter(r => !country || r.country === country.toUpperCase());
  const exact = pool.filter(r => norm(r.city) === n);
  const cands = exact.length ? exact : pool.filter(r => norm(r.city).startsWith(n));
  if (!cands.length) return null;
  const centre = cands.reduce((a, b) => (b.population > a.population ? b : a));
  const radiusKm = areaRadiusKm(centre.population);
  const places = pool
    .filter(r => r.country === centre.country && r.region_code === centre.region_code && haversineKm(centre.lat, centre.lng, r.lat, r.lng) <= radiusKm)
    .sort((a, b) => b.population - a.population);
  return { centre, radiusKm, places };
}

/** Every place in a region (state / province), e.g. byRegion("GB", "England", 50000). */
export function byRegion(country: string, region: string, minPop = 0): GeoRow[] {
  const c = country.toUpperCase(), r = region.toLowerCase();
  return loadPlaces().filter(x => x.country === c && x.region.toLowerCase() === r && x.population >= minPop);
}

/** Zoom level that roughly matches a tile width: 2.2 km -> 14, 1.1 km -> 15, 0.55 km -> 16. */
export const zoomForStep = (stepKm: number) => (stepKm <= 0.7 ? 16 : stepKm <= 1.4 ? 15 : 14);

/** Square tiles inside a circle. 2.2 km step (zoom 14) with slight overlap by default; 1.1 km for dense cities. */
export function gridTiles(lat: number, lng: number, radiusKm: number, step = 2.2): { lat: number; lng: number }[] {
  const dLat = step / 111, dLng = step / (111 * Math.cos((lat * Math.PI) / 180));
  const n = Math.ceil(radiusKm / step), tiles: { lat: number; lng: number }[] = [];
  for (let i = -n; i <= n; i++) for (let j = -n; j <= n; j++) {
    const la = lat + i * dLat, ln = lng + j * dLng;
    if (haversineKm(lat, lng, la, ln) <= radiusKm) tiles.push({ lat: +la.toFixed(5), lng: +ln.toFixed(5) });
  }
  return tiles;
}

/** "Harlem, New York, United States" — what you would type into Google Maps. */
export const placeLabel = (r: GeoRow) => `${r.city}, ${r.region && r.region !== r.city ? r.region + ', ' : ''}${r.country_name}`;
```

### src/client.ts

treg REST client. Both paths are verified against live responses (1 Dec 2026): `search` (city mode, crawl4ai)
returns `rows[]`; `nearby` (grid mode, DataForSEO) returns `tasks[0].result[0].items[]` of type `maps_search`,
with `rating` null for unreviewed listings and the country inferred from the coordinates. A tile also returns
the odd off-category listing (a recruiter at a dental address, in our test), which `--category` removes.

```typescript
import Bottleneck from 'bottleneck';
import { execFile } from 'child_process';
import { promisify } from 'util';
import type { SearchParams, NearbyParams, Place } from './types.js';

const run = promisify(execFile);
const BASE = 'https://treg.to/call/';
export const PRICE = { city: 0.00023, grid: 0.002 };

export function domainOf(url?: string): string {
  const m = (url || '').match(/^(?:https?:\/\/)?(?:www\.)?([^/?#:]+)/i);
  return m ? m[1].toLowerCase() : '';
}

export class MapsClient {
  private limiter: Bottleneck;
  /** USD charged so far, from treg's X-Treg-Cost-Micro response header. */
  spentUsd = 0;

  /** `token` is TREG_TOKEN for the REST API. Leave it undefined to go through the logged-in `treg` CLI instead. */
  constructor(private opts: { token?: string; requestsPerSecond?: number; maxRetries?: number; maxCostPerCallUsd?: number }) {
    this.limiter = new Bottleneck({ maxConcurrent: 2, minTime: Math.floor(1000 / (opts.requestsPerSecond ?? 2)) });
  }

  /** City mode: "dentist" in "Harlem, New York, United States" (or a postcode, or anything Maps understands). */
  async search(p: SearchParams, location: string): Promise<Place[]> {
    const body = await this.post('crawl4ai.google.serp.maps', { query: p.query, location, limit: p.limit ?? 100 });
    return ((body?.rows as any[]) || []).map(r => ({
      place_id: r.place_id || r.cid || '', name: r.name || '', category: r.category || (r.categories || [])[0],
      address: r.address || '', phone: r.phone || undefined, website: r.website || undefined, company_domain: domainOf(r.website),
      rating: r.rating ?? undefined, reviews_count: r.review_count ?? undefined,
      lat: r.latitude ?? 0, lng: r.longitude ?? 0, search_location: location,
    }));
  }

  /** Grid mode: 100 results as seen from one coordinate at zoom 14. */
  async nearby(p: NearbyParams): Promise<Place[]> {
    const where = `${p.lat},${p.lng}`;
    const body = await this.post('dataforseo.x.serp-google-maps-live-advanced', [{
      keyword: p.query, location_coordinate: `${where},${p.zoom ?? 14}z`, language_code: p.language ?? 'en', depth: p.limit ?? 100,
    }]);
    const items: any[] = body?.tasks?.[0]?.result?.[0]?.items ?? [];
    return items.filter(i => i.place_id).map(i => ({
      place_id: i.place_id, name: i.title || '', category: i.category,
      address: i.address || '', phone: i.phone || undefined, website: i.url || (i.domain ? `https://${i.domain}` : undefined),
      company_domain: domainOf(i.url || i.domain), rating: i.rating?.value, reviews_count: i.rating?.votes_count,
      lat: i.latitude ?? 0, lng: i.longitude ?? 0, search_location: where,
    }));
  }

  private post(endpoint: string, body: unknown): Promise<any> {
    return this.limiter.schedule(() => (this.opts.token ? this.withRetry(endpoint, body) : this.viaCli(endpoint, body)));
  }

  /** No token: the treg CLI (`treg login`) holds the credential. `treg --json call` prints {result, _treg:{http_status, charged_micro}}. */
  private async viaCli(endpoint: string, body: unknown): Promise<any> {
    const args = ['--json', 'call', endpoint, '--method', 'POST', '--data', JSON.stringify(body), '-H', `X-Treg-Route-Max-Cost: ${this.opts.maxCostPerCallUsd ?? 0.01}`];
    const { stdout } = await run('treg', args, { maxBuffer: 64 * 1024 * 1024 });
    const out = JSON.parse(stdout);
    if (out._treg?.charged_micro) this.spentUsd += out._treg.charged_micro / 1e6;
    if (out._treg?.http_status >= 400) throw new Error(`treg ${out._treg.http_status} on ${endpoint}: ${JSON.stringify(out.result).slice(0, 300)}`);
    return out.result;
  }

  private async withRetry(endpoint: string, body: unknown, attempt = 0): Promise<any> {
    const res = await fetch(BASE + endpoint, {
      method: 'POST',
      headers: {
        'X-Treg-Token': this.opts.token!,
        'content-type': 'application/json',
        'X-Treg-Route-Max-Cost': String(this.opts.maxCostPerCallUsd ?? 0.01),
      },
      body: JSON.stringify(body),
    });
    const micro = Number(res.headers.get('x-treg-cost-micro') || 0);
    if (micro) this.spentUsd += micro / 1e6;
    if (res.ok) return res.json();
    const text = (await res.text()).slice(0, 300);
    const retryable = attempt < (this.opts.maxRetries ?? 3) && (res.status === 429 || res.status === 503 || res.status >= 500);
    if (!retryable) throw new Error(`treg ${res.status} on ${endpoint}: ${text}`);
    const wait = Number(res.headers.get('retry-after') || 0) * 1000 || 1000 * 2 ** attempt;
    await new Promise(r => setTimeout(r, Math.min(wait, 30000)));
    return this.withRetry(endpoint, body, attempt + 1);
  }
}
```

### src/csv.ts

```typescript
import { writeFile, mkdir } from 'fs/promises';
import { dirname } from 'path';
import type { Place } from './types.js';

const HEADERS: (keyof Place)[] = [
  'place_id', 'name', 'category', 'address', 'phone', 'website', 'company_domain',
  'rating', 'reviews_count', 'lat', 'lng', 'search_location',
];

const escape = (v: unknown) => { const s = v == null ? '' : String(v); return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };

export async function exportCSV(places: Place[], outputPath: string): Promise<void> {
  await mkdir(dirname(outputPath), { recursive: true });
  const lines = [HEADERS.join(','), ...places.map(p => HEADERS.map(h => escape(p[h])).join(','))];
  await writeFile(outputPath, lines.join('\n') + '\n', 'utf-8');
}
```

### src/index.ts

```typescript
import { MapsClient, PRICE } from './client.js';
import { exportCSV } from './csv.js';
import { resolveArea, byRegion, gridTiles, zoomForStep, placeLabel } from './geo.js';
import type { Place } from './types.js';

const USAGE = `
Google Maps List Builder (any country, via treg)

  npm run scrape -- --query="dentist" --area="New York, US"        # the full job: city sweep + grid + refine, under --budget
  npm run scrape -- --query="dentist" --area="Pune, IN" --dry-run  # see places, tiles and best/worst cost first
  npm run scrape -- --query="dentist" --country=IN --region=Maharashtra --min-pop=500000
  npm run scrape -- --query="plumber" --cities="Manchester, England, UK;Leeds, UK;CR0, UK"

WHAT --area DOES (in this order, deduped on place_id, stopping when --budget would be exceeded)
  1. City sweep: one search per GeoNames place around the centre (~$0.00023 each). Reaches the suburbs.
  2. Grid: tiles over the centre, 100 rows per tile ($0.002 each). Digs into the dense core.
  3. Refine: every tile that came back full is split into four smaller tiles and searched again, once.

OPTIONS
  --query=TEXT        Business type (required). ';'-separated synonyms run every search once per term and dedupe:
                      --query="roofer;roofing contractor;roofing service" (cost multiplies by the number of terms)
  --area="City, CC"   Resolve a city and do the full job around it (CC = ISO-2 country)
  --country=CC        Country for --region (default us)
  --region=NAME       Sweep a whole state/province (city searches only; use with --min-pop)
  --cities=A;B;C      Free-text locations, ';'-separated, exactly as you'd type in Google Maps
  --min-pop=N         Drop places below N people (default 15000)
  --grid="City, CC"   Grid + refine only, no city sweep
  --radius-km=N       Grid radius around the centre (default 10)
  --tile-km=N         Grid tile size (default 2.2 = zoom 14)
  --no-grid           City sweep only (cheapest, not exhaustive)
  --no-refine         Skip the refinement pass
  --budget=USD        Stop before any call that would push total spend past this (default 2.00)
  --limit=N           Rows per call (default 100)
  --max-cost=USD      Cap per single call, refused by treg above it (default 0.01)
  --dry-run           Print the plan with best and worst case cost; make no API calls
  --output=PATH       CSV path (default ./output/results.csv)

FILTERS (applied after the fetch, before the CSV; they cost nothing)
  --min-rating=N      Keep listings rated N or higher     (unrated listings are dropped by any rating bound)
  --max-rating=N      Keep listings rated N or lower      e.g. --max-rating=3.9 for under-4-star targets
  --min-reviews=N     Keep listings with at least N reviews
  --rated=only|unrated  Keep only rated, or only unrated (new / no reviews yet) listings
  --has-website       Keep listings with a website
  --has-phone         Keep listings with a phone number
  --category=TEXT     Keep listings whose category contains TEXT (case-insensitive)

ENV
  TREG_TOKEN          https://treg.to/app  ($1 free credit; then prepaid, provider prices, 0% markup)
                      Or leave it unset and run \`treg login\` once (curl -fsSL https://treg.to/install.sh | sh)
`;

const arg = (args: string[], k: string) => { const m = args.find(a => a.startsWith(k + '=')); return m ? m.slice(k.length + 1) : undefined; };
const splitCC = (s: string) => { const [name, cc] = s.split(',').map(x => x.trim()); return { name, cc: (cc || 'us').toLowerCase() }; };
const dedup = (ps: Place[]) => { const seen = new Set<string>(); return ps.filter(p => { const k = p.place_id || p.name + '|' + p.address; if (seen.has(k)) return false; seen.add(k); return true; }); };

interface Filters { minRating?: number; maxRating?: number; minReviews?: number; rated?: string; hasWebsite?: boolean; hasPhone?: boolean; category?: string }
/** Post-fetch exclusions. Rating bounds apply to rated rows; an unrated row fails a bound unless --rated=unrated. */
function applyFilters(ps: Place[], f: Filters): Place[] {
  const cat = (f.category || '').toLowerCase();
  return ps.filter(r => {
    const rated = r.rating != null && !Number.isNaN(+r.rating);
    if (f.rated === 'only' && !rated) return false;
    if (f.rated === 'unrated' && rated) return false;
    if ((f.minRating || f.maxRating) && !rated) return f.rated === 'unrated';
    if (f.minRating && +r.rating! < f.minRating) return false;
    if (f.maxRating && +r.rating! > f.maxRating) return false;
    if (f.minReviews && !((r.reviews_count ?? 0) >= f.minReviews)) return false;
    if (f.hasWebsite && !r.website) return false;
    if (f.hasPhone && !r.phone) return false;
    if (cat && !(r.category || '').toLowerCase().includes(cat)) return false;
    return true;
  });
}

type Job = { label: string; query: string; tile?: { lat: number; lng: number; step: number } };
const price = (j: Job) => (j.tile ? PRICE.grid : PRICE.city);

async function main() {
  const args = process.argv.slice(2);
  const query = arg(args, '--query'), area = arg(args, '--area'), grid = arg(args, '--grid');
  const country = (arg(args, '--country') || 'us').toLowerCase();
  const region = arg(args, '--region'), cities = arg(args, '--cities');
  const minPop = +(arg(args, '--min-pop') || 15000), limit = +(arg(args, '--limit') || 100);
  const radiusKm = +(arg(args, '--radius-km') || 10), tileKm = +(arg(args, '--tile-km') || 2.2), output = arg(args, '--output') || './output/results.csv';
  const maxCost = +(arg(args, '--max-cost') || 0.01), budget = +(arg(args, '--budget') || 2), dryRun = args.includes('--dry-run');
  const noGrid = args.includes('--no-grid'), noRefine = args.includes('--no-refine');
  const filters: Filters = {
    minRating: +(arg(args, '--min-rating') || 0), maxRating: +(arg(args, '--max-rating') || 0), minReviews: +(arg(args, '--min-reviews') || 0),
    rated: arg(args, '--rated'), hasWebsite: args.includes('--has-website'), hasPhone: args.includes('--has-phone'), category: arg(args, '--category'),
  };
  if (!query || !(area || grid || region || cities)) { console.log(USAGE); process.exit(1); }
  const terms = query.split(';').map(s => s.trim()).filter(Boolean);  // category synonyms: every search runs once per term

  // ---- plan: city searches first (cheap, wide), then grid tiles (dense core)
  const cityJobs: Job[] = [], gridJobs: Job[] = [];
  const addCity = (label: string) => { for (const t of terms) cityJobs.push({ label, query: t }); };
  const addGrid = (lat: number, lng: number, what: string) => {
    for (const t of gridTiles(lat, lng, radiusKm, tileKm)) for (const q of terms) gridJobs.push({ label: `${t.lat},${t.lng}`, query: q, tile: { ...t, step: tileKm } });
    console.log(`Grid: ${what}, ${radiusKm} km radius, ${tileKm} km tiles (zoom ${zoomForStep(tileKm)}) -> ${gridJobs.length} tiles`);
  };
  if (area) {
    const { name, cc } = splitCC(area);
    const res = resolveArea(name, cc); if (!res) throw new Error(`Unknown place: ${area}`);
    const places = res.places.filter(p => p.population >= minPop || p === res.centre);
    console.log(`Area: ${res.centre.city} + ${places.length - 1} places within ${res.radiusKm} km`);
    for (const p of places) addCity(placeLabel(p));
    if (!noGrid) addGrid(res.centre.lat, res.centre.lng, `${res.centre.city} centre`);
  }
  if (grid) {
    const { name, cc } = splitCC(grid);
    const res = resolveArea(name, cc); if (!res) throw new Error(`Unknown place: ${grid}`);
    addGrid(res.centre.lat, res.centre.lng, `${res.centre.city} centre`);
  }
  if (region) for (const p of byRegion(country, region, minPop)) addCity(placeLabel(p));
  if (cities) for (const c of cities.split(';').map(s => s.trim()).filter(Boolean)) addCity(c);
  if (!cityJobs.length && !gridJobs.length) { console.error('No locations resolved.'); process.exit(1); }

  const base = cityJobs.length * PRICE.city + gridJobs.length * PRICE.grid;
  const worst = base + (noRefine ? 0 : gridJobs.length * 4 * PRICE.grid);
  console.log(`${terms.map(t => `"${t}"`).join(' + ')}: ${cityJobs.length} city searches + ${gridJobs.length} grid tiles` +
    ` ≈ $${base.toFixed(2)} (worst case with refine $${worst.toFixed(2)}, budget $${budget.toFixed(2)})${dryRun ? ' (dry run)' : ''}`);
  if (dryRun) {
    cityJobs.forEach((j, i) => console.log(`  city ${i + 1}. ${j.label}${terms.length > 1 ? ` [${j.query}]` : ''}`));
    if (gridJobs.length) console.log(`  grid: ${gridJobs.length} tiles from ${gridJobs[0].label} to ${gridJobs[gridJobs.length - 1].label}`);
    return;
  }

  const token = process.env.TREG_TOKEN;
  if (!token) console.log('No TREG_TOKEN set: calling through the treg CLI (run `treg login` once; install: curl -fsSL https://treg.to/install.sh | sh)');
  const client = new MapsClient({ token, requestsPerSecond: 2, maxCostPerCallUsd: maxCost });
  const all: Place[] = []; const start = Date.now();
  let stopped = false;

  // ---- run one pass of jobs; returns the jobs that came back full
  async function runPass(name: string, jobs: Job[]): Promise<Job[]> {
    const full: Job[] = [];
    console.log(`\n${name}: ${jobs.length} calls`);
    for (let i = 0; i < jobs.length; i++) {
      const j = jobs[i];
      if (client.spentUsd + price(j) > budget) { console.log(`  budget $${budget.toFixed(2)} reached after $${client.spentUsd.toFixed(4)}; ${jobs.length - i} calls skipped`); stopped = true; break; }
      process.stdout.write(`  [${i + 1}/${jobs.length}] ${j.label}${terms.length > 1 ? ` [${j.query}]` : ''} `);
      try {
        const rows = j.tile
          ? await client.nearby({ query: j.query, lat: j.tile.lat, lng: j.tile.lng, zoom: zoomForStep(j.tile.step), limit })
          : await client.search({ query: j.query, limit }, j.label);
        all.push(...rows);
        if (rows.length >= limit) full.push(j);
        console.log(`${rows.length}${rows.length >= limit ? ' (full)' : ''}`);
      } catch (err: any) { console.log(`ERROR ${err.message}`); }
    }
    return full;
  }

  const fullPlaces = await runPass('City sweep', cityJobs);
  let fullTiles = gridJobs.length && !stopped ? await runPass('Grid', gridJobs) : [];
  if (fullTiles.length && !noRefine && !stopped) {
    // ponytail: one refinement level (quarter tiles). A second level is the same loop again if a city needs it.
    const sub: Job[] = [];
    for (const j of fullTiles) {
      const s = j.tile!.step / 2, d = s / 2, dLat = d / 111, dLng = d / (111 * Math.cos((j.tile!.lat * Math.PI) / 180));
      for (const [a, b] of [[-1, -1], [-1, 1], [1, -1], [1, 1]]) {
        const lat = +(j.tile!.lat + a * dLat).toFixed(5), lng = +(j.tile!.lng + b * dLng).toFixed(5);
        sub.push({ label: `${lat},${lng}`, query: j.query, tile: { lat, lng, step: s } });
      }
    }
    fullTiles = await runPass(`Refine (${fullTiles.length} full tiles -> ${sub.length} tiles of ${(tileKm / 2).toFixed(2)} km)`, sub);
  }

  const unique = dedup(all);
  const kept = applyFilters(unique, filters);
  await exportCSV(kept, output);
  console.log(`\n${all.length} rows, ${unique.length} unique, ${kept.length} after filters -> ${output}`);
  console.log(`spent $${client.spentUsd.toFixed(4)} · ${((Date.now() - start) / 1000).toFixed(0)}s`);
  if (fullPlaces.length) console.log(`${fullPlaces.length} city searches were full: ${fullPlaces.map(j => j.label.split(',')[0]).join(', ')} (the grid covers the centre; add --grid for another hub)`);
  if (fullTiles.length) console.log(`${fullTiles.length} tiles still full after refine: run again with --tile-km=${(tileKm / 4).toFixed(2)} --radius-km=${radiusKm} for the rest`);
  if (stopped) console.log('Stopped at the budget. Raise --budget to continue; results so far are saved.');
}

main().catch(err => { console.error('Fatal:', err.message); process.exit(1); });
```
