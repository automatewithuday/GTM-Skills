# Google Maps List Builder — core files (local CLI)

Copy these into a fresh project (see SKILL.md → Project Setup), plus `data/cities.csv` from this skill folder
(or regenerate it with `scripts/build_geo_db.py`). Works for any country.

```
google-maps-scraper/
  data/cities.csv      # GeoNames places >= 15,000 people, worldwide (CC-BY 4.0)
  src/index.ts         # CLI entry point
  src/geo.ts           # Area resolver, region filter, grid tiles
  src/client.ts        # RapidAPI Maps Data client with rate limiting
  src/csv.ts           # CSV export
  src/types.ts         # Interfaces
```

### src/types.ts

```typescript
export interface SearchParams {
  query: string;        // "dentist", "roofing contractor"
  limit?: number;       // max results per search (default 20, provider max 20)
  country?: string;     // ISO-2, lower case (default "us")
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

/** Square tiles at zoom 14 inside a circle; 2.2 km step gives slight overlap. */
export function gridTiles(lat: number, lng: number, radiusKm: number): { lat: number; lng: number }[] {
  const step = 2.2, dLat = step / 111, dLng = step / (111 * Math.cos((lat * Math.PI) / 180));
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

Rate-limited RapidAPI client with retries. `search` is the verified path. `nearby` targets the documented
`nearby.php` endpoint and has not been exercised against a live key yet; treat it as best-effort until you have.

```typescript
import Bottleneck from 'bottleneck';
import type { SearchParams, NearbyParams, Place } from './types.js';

interface RawItem {
  place_id?: string; title?: string; name?: string; address?: string; latitude?: number; longitude?: number;
  rating?: number; reviews?: number; phone?: string; website?: string; types?: string[]; type?: string; category?: string;
}
interface RawSearchResponse { data?: RawItem[]; error?: string }
interface GeocodingResponse { latitude?: number; longitude?: number; error?: string }

export function domainOf(url?: string): string {
  const m = (url || '').match(/^(?:https?:\/\/)?(?:www\.)?([^/?#:]+)/i);
  return m ? m[1].toLowerCase() : '';
}

export class GoogleMapsClient {
  private limiter: Bottleneck;
  private host = 'maps-data.p.rapidapi.com';
  constructor(private opts: { apiKey: string; requestsPerSecond?: number; maxRetries?: number }) {
    this.limiter = new Bottleneck({ maxConcurrent: 1, minTime: Math.floor(1000 / (opts.requestsPerSecond ?? 2)) });
  }

  /** Text search: "dentist in Harlem, New York, United States". */
  async search(p: SearchParams, searchLocation = p.query): Promise<Place[]> {
    const res = await this.request<RawSearchResponse>('searchmaps.php', {
      query: p.query, limit: String(p.limit ?? 20), country: (p.country ?? 'us').toLowerCase(), lang: p.language ?? 'en',
    });
    if (res.error) throw new Error(`Search failed: ${res.error}`);
    return this.transform(res.data || [], searchLocation);
  }

  /** Point search around a coordinate (grid mode). Unverified against a live key. */
  async nearby(p: NearbyParams): Promise<Place[]> {
    const res = await this.request<RawSearchResponse>('nearby.php', {
      query: p.query, lat: String(p.lat), lng: String(p.lng), zoom: String(p.zoom ?? 14),
      limit: String(p.limit ?? 20), country: (p.country ?? 'us').toLowerCase(), lang: p.language ?? 'en',
    });
    if (res.error) throw new Error(`Nearby failed: ${res.error}`);
    return this.transform(res.data || [], `${p.lat},${p.lng}`);
  }

  async geocode(query: string, country = 'us'): Promise<{ lat: number; lng: number }> {
    const res = await this.request<GeocodingResponse>('geocoding.php', { query: `${query}, ${country.toUpperCase()}` });
    if (!res.latitude || !res.longitude) throw new Error(`Could not geocode: ${query}`);
    return { lat: res.latitude, lng: res.longitude };
  }

  private request<T>(endpoint: string, params: Record<string, string>): Promise<T> {
    return this.limiter.schedule(() => this.withRetry<T>(endpoint, params));
  }

  private async withRetry<T>(endpoint: string, params: Record<string, string>, attempt = 0): Promise<T> {
    const url = new URL(`https://${this.host}/${endpoint}`);
    for (const [k, v] of Object.entries(params)) if (v != null) url.searchParams.set(k, v);
    try {
      const res = await fetch(url, { headers: { 'X-RapidAPI-Key': this.opts.apiKey, 'X-RapidAPI-Host': this.host } });
      if (!res.ok) { const e: any = new Error(`API ${res.status}: ${res.statusText}`); e.statusCode = res.status; throw e; }
      return (await res.json()) as T;
    } catch (err: any) {
      const max = this.opts.maxRetries ?? 3;
      const retryable = attempt < max && (err.statusCode === 429 || err.statusCode >= 500 || err.code === 'ECONNRESET' || err.code === 'ETIMEDOUT');
      if (!retryable) throw err;
      await new Promise(r => setTimeout(r, 1000 * 2 ** attempt));
      return this.withRetry<T>(endpoint, params, attempt + 1);
    }
  }

  private transform(data: RawItem[], searchLocation: string): Place[] {
    return data.map(i => ({
      place_id: i.place_id || '', name: i.title || i.name || '', category: i.category || i.type || (i.types || [])[0],
      address: i.address || '', phone: i.phone, website: i.website, company_domain: domainOf(i.website),
      rating: i.rating, reviews_count: i.reviews, lat: i.latitude || 0, lng: i.longitude || 0, search_location: searchLocation,
    }));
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
import { GoogleMapsClient } from './client.js';
import { exportCSV } from './csv.js';
import { resolveArea, byRegion, gridTiles, placeLabel } from './geo.js';
import type { Place } from './types.js';

const USAGE = `
Google Maps List Builder (any country)

  npm run scrape -- --query="dentist" --area="New York, US"            # city + every neighbourhood within 30 km
  npm run scrape -- --query="dentist" --country=IN --region=Maharashtra --min-pop=500000
  npm run scrape -- --query="plumber" --cities="Manchester, GB;Leeds, GB;CR0, GB"
  npm run scrape -- --query="restaurant" --grid="Pune, IN" --radius-km=10  # exhaustive point search

OPTIONS
  --query=TEXT        Business type (required)
  --area="City, CC"   Resolve a city and sweep everything around it (CC = ISO-2 country)
  --country=CC        Country for --region / --cities (default us)
  --region=NAME       Sweep a whole state/province (use with --min-pop to keep it cheap)
  --cities=A;B;C      Free-text locations, ';'-separated, exactly as you'd type in Google Maps
  --min-pop=N         Drop places below N people (default 15000)
  --grid="City, CC"   Grid mode: tiles around the city centre (needs nearby.php on your plan)
  --radius-km=N       Grid radius (default 10)
  --limit=N           Rows per call (default 20)
  --dry-run           Print the locations and call count, make no API calls
  --output=PATH       CSV path (default ./output/results.csv)

ENV
  RAPIDAPI_KEY        https://rapidapi.com/alexanderxbx/api/maps-data
`;

const arg = (args: string[], k: string) => { const m = args.find(a => a.startsWith(k + '=')); return m ? m.slice(k.length + 1) : undefined; };
const splitCC = (s: string) => { const [name, cc] = s.split(',').map(x => x.trim()); return { name, cc: (cc || 'us').toLowerCase() }; };
const dedup = (ps: Place[]) => { const seen = new Set<string>(); return ps.filter(p => { const k = p.place_id || p.name + '|' + p.address; if (seen.has(k)) return false; seen.add(k); return true; }); };

async function main() {
  const args = process.argv.slice(2);
  const query = arg(args, '--query'), area = arg(args, '--area'), grid = arg(args, '--grid');
  const country = (arg(args, '--country') || 'us').toLowerCase();
  const region = arg(args, '--region'), cities = arg(args, '--cities');
  const minPop = +(arg(args, '--min-pop') || 15000), limit = +(arg(args, '--limit') || 20);
  const radiusKm = +(arg(args, '--radius-km') || 10), output = arg(args, '--output') || './output/results.csv';
  const dryRun = args.includes('--dry-run');
  if (!query || !(area || grid || region || cities)) { console.log(USAGE); process.exit(1); }

  // Build the job list: either text locations (city mode) or tiles (grid mode).
  const jobs: { label: string; country: string; tile?: { lat: number; lng: number } }[] = [];
  if (grid) {
    const { name, cc } = splitCC(grid);
    const res = resolveArea(name, cc); if (!res) throw new Error(`Unknown place: ${grid}`);
    for (const t of gridTiles(res.centre.lat, res.centre.lng, radiusKm)) jobs.push({ label: `${t.lat},${t.lng}`, country: cc, tile: t });
    console.log(`Grid: ${res.centre.city} centre, ${radiusKm} km radius -> ${jobs.length} tiles`);
  } else {
    if (area) {
      const { name, cc } = splitCC(area);
      const res = resolveArea(name, cc); if (!res) throw new Error(`Unknown place: ${area}`);
      const places = res.places.filter(p => p.population >= minPop || p === res.centre);
      console.log(`Area: ${res.centre.city} + ${places.length - 1} places within ${res.radiusKm} km`);
      for (const p of places) jobs.push({ label: placeLabel(p), country: cc });
    }
    if (region) for (const p of byRegion(country, region, minPop)) jobs.push({ label: placeLabel(p), country });
    if (cities) for (const c of cities.split(';').map(s => s.trim()).filter(Boolean)) jobs.push({ label: c, country });
  }
  if (!jobs.length) { console.error('No locations resolved.'); process.exit(1); }

  console.log(`"${query}" across ${jobs.length} ${grid ? 'tiles' : 'locations'}${dryRun ? ' (dry run)' : ''}`);
  if (dryRun) { jobs.forEach((j, i) => console.log(`  ${i + 1}. ${j.label}`)); return; }

  const apiKey = process.env.RAPIDAPI_KEY;
  if (!apiKey) { console.error('RAPIDAPI_KEY is required'); process.exit(1); }
  const client = new GoogleMapsClient({ apiKey, requestsPerSecond: 2 });
  const all: Place[] = []; const start = Date.now();
  for (let i = 0; i < jobs.length; i++) {
    const j = jobs[i]; process.stdout.write(`  [${i + 1}/${jobs.length}] ${j.label} `);
    try {
      const rows = j.tile
        ? await client.nearby({ query, lat: j.tile.lat, lng: j.tile.lng, limit, country: j.country })
        : await client.search({ query: `${query} in ${j.label}`, limit, country: j.country }, j.label);
      all.push(...rows); console.log(`${rows.length}${rows.length >= limit ? ' (full page)' : ''}`);
    } catch (err: any) { console.log(`ERROR ${err.message}`); }
  }
  const unique = dedup(all);
  await exportCSV(unique, output);
  console.log(`\n${all.length} rows, ${unique.length} unique -> ${output} (${((Date.now() - start) / 1000).toFixed(0)}s)`);
}

main().catch(err => { console.error('Fatal:', err.message); process.exit(1); });
```
