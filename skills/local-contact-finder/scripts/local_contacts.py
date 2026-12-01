#!/usr/bin/env python3
"""Local contact finder: a Google Maps CSV (name, website, company_domain) -> published inbox + owner contact, verified.

Per domain, cheapest first, stop at the first published email:
  1. QuickEnrich Contact Finder (free)            -> home_page_email, their crawl of the site
  2. Plain fetch of /, /contact, /contact-us, /about (free, stdlib)
  3. crawl4ai render of / and /contact ($0.00025 a page) when the plain fetch failed or came back empty
  4. QuickEnrich Domain Search with owner titles (~$0.005 per hit, misses free) -> owner name, email, phone
  5. Filtrat verify on every email found ($0.00018 verified/invalid, catch-all and unknown free)

Paid calls go through the logged-in `treg` CLI (`treg login`); no keys on disk. Every call is cached in
.cache/calls.jsonl so a re-run replays at $0. `--cap-usd` is a hard stop on the whole run.

Usage:
  uv run scripts/local_contacts.py INPUT.csv --out out/contacts.csv [--owners auto|all|none] [--cap-usd 5]
                                             [--limit N] [--dry-run] [--workers 8]
  uv run scripts/local_contacts.py --selftest
"""
import argparse, csv, hashlib, html, json, re, subprocess, sys, threading, time, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache" / "calls.jsonl"

OWNER_TITLES = "Owner,Founder,President,CEO,General Manager"  # every titled match with email or phone is charged, so keep this short
SOCIAL_DOMAINS = ("facebook.com", "m.facebook.com", "instagram.com", "linkedin.com", "yelp.com", "business.site", "google.com",
                  "nextdoor.com", "x.com", "twitter.com", "tiktok.com", "youtube.com", "angi.com", "homeadvisor.com", "thumbtack.com")
GENERIC_RANK = ["info", "contact", "hello", "office", "admin", "enquiries", "inquiries", "sales", "frontdesk", "reception",
                "appointments", "bookings", "team", "support", "mail", "service", "help"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
JUNK_DOMAINS = ("example.com", "sentry.io", "wixpress.com", "sentry-next.wixpress.com", "domain.com", "email.com", "yourdomain.com",
                "schema.org", "w3.org", "godaddy.com", "squarespace.com", "wordpress.com", "mysite.com", "company.com")
PAGES = ["", "/contact", "/contact-us", "/about", "/about-us"]
PRICE = {"crawl": 0.00025, "owner_hit": 0.004834, "owner_hold": 0.0967, "verify": 0.00018}  # owner_hold: treg reserves 20 credits per titled search

SPEND = {"usd": 0.0, "cap": None, "calls": 0, "by": {}}
LOCK = threading.Lock()


class CapExceeded(RuntimeError):
    pass


# ---- cache + treg ----
def _cached(key, fn, keep=lambda v: True):
    """Replay fn() by key from .cache/calls.jsonl; only values passing keep() are stored (errors are retried next run)."""
    k = hashlib.sha256(key.encode()).hexdigest()
    if CACHE.exists():
        hit = None
        for line in CACHE.read_text().splitlines():  # ponytail: full-file scan per call, fine to ~100k entries
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e["k"] == k:
                hit = e
        if hit:
            return hit["v"]
    v = fn()
    if keep(v):
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        with LOCK, CACHE.open("a") as f:
            f.write(json.dumps({"k": k, "t": time.time(), "v": v}) + "\n")
    return v


def _reserve(est):
    with LOCK:
        if SPEND["cap"] is not None and SPEND["usd"] + est > SPEND["cap"]:
            raise CapExceeded(f"cap ${SPEND['cap']:.2f} would be exceeded (spent ${SPEND['usd']:.4f})")


def treg(endpoint, params, est_usd, max_cost=0.01, method="POST"):
    """One catalog call via the treg CLI. Returns (result_json, http_status). Charged amount is added to SPEND."""
    key = json.dumps([endpoint, method, params], sort_keys=True)

    def go():
        _reserve(est_usd)
        args = ["treg", "--json", "call", endpoint, "--method", method, "-H", f"X-Treg-Route-Max-Cost: {max_cost}"]
        if method == "GET":
            for k, v in params.items():
                args += ["-p", f"{k}={v}"]
        else:
            args += ["--data", json.dumps(params)]
        p = subprocess.run(args, capture_output=True, text=True, timeout=180)
        try:
            out = json.loads(p.stdout)
        except ValueError:
            return {"result": None, "status": 0, "cost": 0.0, "err": (p.stderr or p.stdout)[:300]}
        t = out.get("_treg", {})
        return {"result": out.get("result"), "status": t.get("http_status", 0), "cost": (t.get("charged_micro") or 0) / 1e6}

    r = _cached(key, go, keep=lambda v: v["status"] == 200)
    with LOCK:
        SPEND["usd"] += r["cost"]
        SPEND["calls"] += 1
        SPEND["by"][endpoint] = SPEND["by"].get(endpoint, 0.0) + r["cost"]
    return r["result"], r["status"]


# ---- pure helpers ----
def norm_domain(url_or_domain):
    s = (url_or_domain or "").strip().lower()
    if not s:
        return ""
    if "://" not in s:
        s = "http://" + s
    host = urlparse(s).hostname or ""
    return host[4:] if host.startswith("www.") else host


def root_label(domain):
    parts = domain.split(".")
    return parts[-3] if len(parts) >= 3 and len(parts[-2]) <= 3 else (parts[-2] if len(parts) >= 2 else domain)


def extract_emails(text, domain):
    """Emails in page text, deduped, company-domain first, generic prefixes first. Junk (images, platform noise) dropped."""
    text = unquote(html.unescape(text or "")).replace("&#64;", "@").replace("[at]", "@").replace("(at)", "@").replace(" at ", " at ")
    found = {}
    for m in EMAIL_RE.findall(text):
        e = m.strip(".").lower()
        if e.endswith(JUNK_SUFFIX) or any(e.endswith("@" + j) or e.endswith("." + j) for j in JUNK_DOMAINS):
            continue
        if e.startswith(("u003e", "x3e")) or len(e) > 80:
            continue
        found.setdefault(e, 0)
    def rank(e):
        local, _, dom = e.partition("@")
        same = 0 if (dom == domain or root_label(dom) == root_label(domain)) else 1
        gen = GENERIC_RANK.index(local) if local in GENERIC_RANK else len(GENERIC_RANK)
        return (same, gen, e)
    return sorted(found, key=rank)


def owner_pick(rows, domain):
    """From a Domain Search page: first contact with a real email at the company domain, else first with a phone."""
    def ok(v):
        return v and v != "N/A"
    with_email = [r for r in rows if ok(r.get("email")) and root_label(norm_domain(r["email"].split("@")[-1])) == root_label(domain)]
    with_phone = [r for r in rows if ok(r.get("employee_phone"))]
    return (with_email or with_phone or [None])[0]


# ---- stages ----
def stage_quickenrich_free(domain):
    body = {"company_url": {"include": [domain], "exclude": []}, "page": 1, "per_page": 20}
    res, st = treg("quickenrich.people.search", body, 0.0)
    for r in (res or {}).get("data") or []:
        e = (r.get("home_page_email") or "").strip().lower()
        if e and e != "n/a":
            return e
    return ""


def _fetch(url, timeout=6):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; contact-finder/1.0)", "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if "text/html" not in (r.headers.get("Content-Type") or "text/html"):
            return ""
        return r.read(1_500_000).decode(r.headers.get_content_charset() or "utf-8", "replace")


def stage_plain_fetch(domain):
    """Returns (emails, reachable). reachable=False means every fetch errored or the site had no text, so crawl4ai should try."""
    got, reachable = [], False
    for p in PAGES:
        for scheme in ("https", "http"):
            try:
                body = _fetch(f"{scheme}://{domain}{p}")
            except Exception:
                continue
            if re.sub(r"<[^>]+>", " ", body).strip():
                reachable = True
            got = extract_emails(body, domain)
            break
        if got:
            return got, True
    return got, reachable


def stage_crawl(domain):
    for p in ("", "/contact"):
        res, st = treg("crawl4ai.web.scrape", {"url": f"https://{domain}{p}", "format": "md", "timeout": 25}, PRICE["crawl"])
        if st == 200 and res:
            emails = extract_emails((res.get("markdown") or "") + " " + (res.get("html") or ""), domain)
            if emails:
                return emails
    return []


def stage_owner(domain, titles):
    q = {"company_url": domain, "title": titles, "page": 1, "has_email": 0}
    # treg reserves up to 20 credits (~$0.10) for a titled search and settles on the hits; below 0.10 the call is refused (402).
    res, st = treg("quickenrich.people.search.domain", q, PRICE["owner_hold"], max_cost=0.10, method="GET")
    return owner_pick((res or {}).get("data") or [], domain) if st == 200 else None


def stage_verify(email):
    if not email:
        return ""
    res, st = treg("filtrat.people.email.verify", {"email": email, "resolve_catchall": False}, PRICE["verify"])
    s = (res or {}).get("status", "")
    return {"verified": "verified", "invalid": "invalid", "catchall": "catch_all"}.get(s, "unknown" if st == 200 else "error")


def process(row, opts):
    domain = norm_domain(row.get("company_domain") or row.get("website"))
    out = dict(row, company_domain=domain, generic_email="", generic_email_source="", generic_email_status="",
               owner_first_name="", owner_last_name="", owner_title="", owner_email="", owner_email_status="",
               owner_phone="", owner_linkedin="", contact_note="")
    if not domain:
        out["contact_note"] = "no_domain"
        return out
    if any(domain == d or domain.endswith("." + d) for d in SOCIAL_DOMAINS):
        out["contact_note"] = "social_or_directory_domain"  # a Facebook page or directory listing, not the business's site
        return out
    try:
        cands, src = [], ""
        e = stage_quickenrich_free(domain)
        if e:
            cands, src = [e], "quickenrich_free"
        else:
            cands, reachable = stage_plain_fetch(domain)
            src = "site_fetch"
            if not cands and (not reachable or opts.crawl_always):
                cands, src = stage_crawl(domain), "crawl4ai"
                if not cands and not reachable:
                    out["contact_note"] = "site_unreachable"
        for c in cands[:3]:  # verify in rank order; an invalid top address falls through to the next published one
            st = stage_verify(c)
            out.update(generic_email=c, generic_email_source=src, generic_email_status=st)
            if st in ("verified", "catch_all"):
                break
        if opts.owners == "all" or (opts.owners == "auto" and not out["generic_email"]):
            o = stage_owner(domain, opts.titles)
            if o:
                g = lambda k: "" if (o.get(k) in (None, "N/A")) else o.get(k)
                out.update(owner_first_name=g("first_name"), owner_last_name=g("last_name"), owner_title=g("title"),
                           owner_email=(g("email") or "").lower(), owner_phone=g("employee_phone"), owner_linkedin=g("employee_linkedin"))
        out["owner_email_status"] = stage_verify(out["owner_email"])
    except CapExceeded as ex:
        out["contact_note"] = f"cap_aborted: {ex}"
    return out


# ---- report ----
def report(rows, started, out_path):
    n = len(rows)
    def pct(k):
        c = sum(1 for r in rows if r.get(k))
        return f"{c} ({100 * c // max(n, 1)}%)"
    def by(k):
        d = {}
        for r in rows:
            d[r.get(k) or "-"] = d.get(r.get(k) or "-", 0) + 1
        return ", ".join(f"{k}={v}" for k, v in sorted(d.items(), key=lambda x: -x[1]))
    sendable = sum(1 for r in rows if r.get("generic_email_status") == "verified" or r.get("owner_email_status") == "verified")
    lines = [
        f"# local-contact-finder report", "",
        f"rows: {n}   with domain: {sum(1 for r in rows if r.get('company_domain'))}   time: {time.time() - started:.0f}s   "
        f"spend: ${SPEND['usd']:.4f} over {SPEND['calls']} calls (cached replays included)",
        "spend by endpoint: " + ", ".join(f"{k}=${v:.4f}" for k, v in sorted(SPEND["by"].items(), key=lambda x: -x[1])), "",
        f"generic email found: {pct('generic_email')}   sources: {by('generic_email_source')}",
        f"generic email status: {by('generic_email_status')}",
        f"owner found (name): {pct('owner_first_name')}   owner email: {pct('owner_email')}   owner phone: {pct('owner_phone')}",
        f"owner email status: {by('owner_email_status')}",
        f"rows with at least one VERIFIED email (sendable): {sendable} ({100 * sendable // max(n, 1)}%)",
        f"notes: {by('contact_note')}", "",
        f"output: {out_path}",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?")
    ap.add_argument("--out", help="output CSV; report lands at <out>.report.md")
    ap.add_argument("--owners", choices=["auto", "all", "none"], default="auto",
                    help="auto: owner lookup only when no generic inbox was found (Shaw's rule); all: every row; none: skip")
    ap.add_argument("--titles", default=OWNER_TITLES, help="comma-separated owner titles for the Domain Search")
    ap.add_argument("--cap-usd", type=float, default=5.0, help="hard stop on total spend for the run")
    ap.add_argument("--limit", type=int, help="process only the first N rows")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--crawl-always", action="store_true", help="run crawl4ai even when the plain fetch reached the site but found no email")
    ap.add_argument("--dry-run", action="store_true", help="count rows, print the worst-case cost, make no calls")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.input or not a.out:
        ap.error("INPUT and --out are required")
    rows = list(csv.DictReader(open(a.input, newline="", encoding="utf-8")))
    if a.limit:
        rows = rows[: a.limit]
    with_dom = sum(1 for r in rows if norm_domain(r.get("company_domain") or r.get("website")))
    typical = with_dom * (2 * PRICE["crawl"] + (PRICE["owner_hit"] * 2 if a.owners != "none" else 0) + 2 * PRICE["verify"])
    worst = with_dom * (2 * PRICE["crawl"] + (PRICE["owner_hold"] if a.owners != "none" else 0) + 2 * PRICE["verify"])
    print(f"{len(rows)} rows, {with_dom} with a domain. Typical about ${typical:.2f}, worst case ${worst:.2f} (owners={a.owners}), cap ${a.cap_usd:.2f}.\n"
          "Measured on 50 Austin plumbers: $0.44 with --owners=all; chains and franchises are the expensive rows (many titled staff per page).")
    if a.dry_run:
        return 0
    SPEND["cap"] = a.cap_usd
    started = time.time()
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        results = list(ex.map(lambda r: process(r, a), rows))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    fields = list(results[0].keys()) if results else []
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(results)
    rep = report(results, started, out)
    Path(str(out) + ".report.md").write_text(rep + "\n")
    print(rep)
    return 0


def selftest():
    assert norm_domain("https://www.Smiles-Dental.com/about") == "smiles-dental.com"
    assert norm_domain("kinikarclinic.com") == "kinikarclinic.com" and norm_domain("") == ""
    assert root_label("acme.co.uk") == "acme" and root_label("acme.com") == "acme"
    page = ('<a href="mailto:Info@Acme.com">mail</a> logo@2x.png sales@acme.com bob@gmail.com '
            'noreply@sentry.io office&#64;acme.com')
    got = extract_emails(page, "acme.com")
    assert got[:3] == ["info@acme.com", "office@acme.com", "sales@acme.com"], got
    assert extract_emails('href="mailto:%20Vaish@Acme.com"', "acme.com") == ["vaish@acme.com"]
    assert "bob@gmail.com" in got and "noreply@sentry.io" not in got and not any(e.endswith(".png") for e in got)
    rows = [{"email": "N/A", "employee_phone": "+1555"}, {"email": "jane@acme.com", "employee_phone": "N/A"}, {"email": "x@other.com"}]
    assert owner_pick(rows, "acme.com")["email"] == "jane@acme.com"
    assert owner_pick([{"email": "x@other.com", "employee_phone": "+1"}], "acme.com")["employee_phone"] == "+1"
    assert owner_pick([], "acme.com") is None
    assert any("m.facebook.com" == d or "m.facebook.com".endswith("." + d) for d in SOCIAL_DOMAINS)
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
