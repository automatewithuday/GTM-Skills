// Runs the page's pure helpers (the <script id="lib"> block) against data/cities.csv.
//   node scripts/check-page.mjs
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const html = readFileSync(join(root, 'assets/maps-list-builder.html'), 'utf8');
const src = html.match(/<script id="lib">([\s\S]*?)<\/script>/)[1];
const lib = new Function(src + '; return { parseCSV, resolveArea, gridTiles, zoomForStep, normalizeRow, dedup, toCSV, domainOf, extractRows, placeLabel, applyFilters };')();

const geo = lib.parseCSV(readFileSync(join(root, 'data/cities.csv'), 'utf8'));
assert.ok(geo.length > 30000, 'cities.csv loads');

const ny = lib.resolveArea(geo, 'new york', 'US');
assert.equal(ny.centre.city, 'New York City');
const names = ny.places.map(p => p.city);
assert.ok(names.includes('Brooklyn') && names.includes('Harlem'), 'NYC sweep includes boroughs and neighbourhoods');
assert.ok(lib.resolveArea(geo, 'Pune', 'IN').places.length >= 3, 'Pune resolves with neighbours');
assert.equal(lib.resolveArea(geo, 'London', 'GB').centre.feature, 'PPLC');
assert.equal(lib.placeLabel(ny.centre), 'New York City, New York, United States');

const tiles = lib.gridTiles(53.48, -2.24, 5);
assert.ok(tiles.length > 10 && tiles.length < 40, `grid 5 km -> ${tiles.length} tiles`);
assert.ok(lib.gridTiles(53.48, -2.24, 5, 1.1).length > 3 * tiles.length, 'half-size tiles give ~4x the count');
assert.equal(lib.zoomForStep(2.2), 14); assert.equal(lib.zoomForStep(1.1), 15);

const c4 = { name: 'A', address: 'x', phone: '1', website: 'https://www.example.co.uk/?utm=1', rating: 4.5, review_count: 10, place_id: 'p1', latitude: 1, longitude: 2, category: 'Dentist', url: 'https://maps/p1' };
const d4 = { type: 'maps_search', title: 'B', address: 'y', phone: '2', url: 'http://foo.com', domain: 'foo.com', rating: { value: 4, votes_count: 7 }, place_id: 'p2', latitude: 3, longitude: 4, category: 'Dentist' };
const a = lib.normalizeRow(c4, 'city', 'Manchester'), b = lib.normalizeRow(d4, 'grid', '53,-2');
assert.equal(a.company_domain, 'example.co.uk');
assert.equal(b.reviews_count, 7);
assert.equal(b.maps_url, 'https://www.google.com/maps/place/?q=place_id:p2');
assert.equal(lib.dedup([a, a, b]).length, 2);
assert.equal(lib.extractRows({ body: { rows: [c4] } }, 'city').length, 1);
assert.equal(lib.extractRows(JSON.stringify({ body: { tasks: [{ result: [{ items: [d4] }] }] } }), 'grid').length, 1);
assert.ok(lib.toCSV([a]).split('\n')[1].includes('"https://www.example.co.uk/?utm=1"') === false, 'no needless quoting');
assert.ok(lib.toCSV([{ ...a, name: 'Smith, Jones' }]).includes('"Smith, Jones"'), 'comma is quoted');
const rows = [
  { name: 'good', rating: 4.6, reviews_count: 120, website: 'https://a.com', phone: '1', category: 'Dentist' },
  { name: 'weak', rating: 3.2, reviews_count: 8, website: '', phone: '1', category: 'Dentist' },
  { name: 'new', rating: '', reviews_count: '', website: 'https://c.com', phone: '', category: 'Dental clinic' },
];
const kept = (f) => lib.applyFilters(rows, f).map(r => r.name).join(',');
assert.equal(kept({}), 'good,weak,new');
assert.equal(kept({ minRating: 4 }), 'good', 'min rating drops weak and unrated');
assert.equal(kept({ maxRating: 4, hasWebsite: false }), 'weak', 'under 4 stars: weak only, unrated dropped');
assert.equal(kept({ maxRating: 4, rated: 'unrated' }), 'new', 'unrated only wins over rating bound');
assert.equal(kept({ hasWebsite: true, minReviews: 50 }), 'good');
assert.equal(kept({ rated: 'unrated' }), 'new');
assert.equal(kept({ category: 'clinic' }), 'new');
console.log('check-page: ok');
