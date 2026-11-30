"""Build data/cities.csv from GeoNames (CC-BY 4.0, no key needed).

  uv run --no-project python3 scripts/build_geo_db.py

Sources (download.geonames.org/export/dump/):
  cities15000.zip      every place with population >= 15,000, worldwide,
                       including neighbourhood-level rows (feature PPLX)
  admin1CodesASCII.txt region (state / province) names
  countryInfo.txt      country names

Output columns: country,country_name,region_code,region,city,feature,lat,lng,population
Used by src/geo.ts (CLI) and assets/maps-list-builder.html (Artifact app).
"""
import csv
import io
import urllib.request
import zipfile
from pathlib import Path

BASE = "https://download.geonames.org/export/dump/"
OUT = Path(__file__).resolve().parent.parent / "data" / "cities.csv"
FIELDS = ["country", "country_name", "region_code", "region", "city", "feature", "lat", "lng", "population"]


def fetch(name: str) -> str:
    with urllib.request.urlopen(BASE + name) as r:
        data = r.read()
    if name.endswith(".zip"):
        return zipfile.ZipFile(io.BytesIO(data)).read(name[:-4] + ".txt").decode("utf-8")
    return data.decode("utf-8")


def tsv(text: str):
    return csv.reader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE)


def main() -> None:
    countries = {r[0]: r[4] for r in tsv(fetch("countryInfo.txt")) if r and not r[0].startswith("#") and len(r) > 4}
    regions = {r[0]: r[1] for r in tsv(fetch("admin1CodesASCII.txt")) if len(r) > 1}
    rows = []
    for r in tsv(fetch("cities15000.zip")):
        name, lat, lng, feature, country, admin1, population = r[1], r[4], r[5], r[7], r[8], r[10], int(r[14] or 0)
        rows.append({
            "country": country,
            "country_name": countries.get(country, country),
            "region_code": admin1,
            "region": regions.get(f"{country}.{admin1}", admin1),
            "city": name,
            "feature": feature,
            "lat": lat,
            "lng": lng,
            "population": population,
        })
    rows.sort(key=lambda x: (x["country"], -x["population"], x["city"]))
    OUT.parent.mkdir(exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)

    # self-check
    assert len(rows) > 30000, len(rows)
    assert all(r["lat"] and r["lng"] and r["country"] for r in rows)
    have = {(r["country"], r["region"], r["city"]) for r in rows}
    assert ("US", "Texas", "Austin") in have
    assert ("IN", "Maharashtra", "Pune") in have
    assert ("US", "New York", "Harlem") in have
    print(f"{len(rows)} places, {len({r['country'] for r in rows})} countries -> {OUT}")


if __name__ == "__main__":
    main()
