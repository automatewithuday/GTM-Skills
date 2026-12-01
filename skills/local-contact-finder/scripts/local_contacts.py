#!/usr/bin/env python3
"""Local contact finder: a Google Maps CSV (name, website, company_domain) -> published inbox + owner contact, verified.

Per domain (duplicate domains are fetched once and the result copied to every row), cheapest first:
  1. QuickEnrich Contact Finder (free)            -> home_page_email and the titled-staff count (chain signal)
  2. Plain fetch of /, /contact, /contact-us, /about (free, stdlib)
  3. crawl4ai render of / and /contact ($0.00025 a page) when the plain fetch failed or came back empty
  4. QuickEnrich Domain Search with owner titles (~$0.005 per titled contact with an email, misses free)
     -> owner name, email, phone. Skipped for chains: a domain on more than one input row, or >= CHAIN_STAFF titled staff.
  5. Filtrat verify on every email found ($0.00018 verified/invalid, catch-all and unknown free); MX provider,
     secure gateway and role-account flag from the same payload are written to the CSV at no extra cost.

Paid calls go through the logged-in `treg` CLI (`treg login`); no keys on disk. Every successful call is cached in
.cache/calls.jsonl; replays cost $0 and do not count against `--cap-usd`, so a run that hit the cap continues on re-run.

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

OWNER_TITLES = "Owner,Founder,President,CEO,General Manager"  # every titled match with an email is charged, so keep this short
CHAIN_STAFF = 10  # titled staff on the free Contact Finder page at or above this = chain/franchise, owner lookup skipped
# "website" values that are a listing, platform page, shortener or messaging link, not the business's own site
SOCIAL_DOMAINS = ("facebook.com", "m.facebook.com", "instagram.com", "linkedin.com", "yelp.com", "business.site", "google.com",
                  "g.page", "nextdoor.com", "x.com", "twitter.com", "tiktok.com", "youtube.com", "angi.com", "homeadvisor.com",
                  "thumbtack.com", "justdial.com", "practo.com", "lybrate.com", "healthplix.com", "getmy.clinic", "wa.me", "wa.link",
                  "linktr.ee", "shorturl.at", "bit.ly", "sites.google.com", "wixsite.com", "clay.site", "fly-social.site", "onprime.in")
FREEMAIL = ("gmail", "yahoo", "ymail", "hotmail", "outlook", "live", "msn", "icloud", "aol", "protonmail", "proton", "rediffmail", "rediff")
GENERIC_RANK = ["info", "contact", "hello", "office", "admin", "enquiries", "inquiries", "sales", "frontdesk", "reception",
                "appointments", "bookings", "team", "support", "mail", "service", "help"]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
JUNK_DOMAINS = ("example.com", "sentry.io", "wixpress.com", "sentry-next.wixpress.com", "domain.com", "email.com", "yourdomain.com",
                "schema.org", "w3.org", "godaddy.com", "squarespace.com", "wordpress.com", "mysite.com", "company.com",
                "reallygreatsite.com", "yourclinic.com", "website.com", "yoursite.com")  # template/placeholder hosts
JUNK_LOCAL = ("example", "youremail", "yourname", "email", "name", "user")
PAGES = ["", "/contact", "/contact-us", "/about", "/about-us"]
PRICE = {"crawl": 0.00025, "owner_hit": 0.004834, "owner_hold": 0.0967, "verify": 0.00018}  # owner_hold: treg reserves 20 credits per titled search
STATUS_RANK = {"verified": 0, "catch_all": 1, "unknown": 2, "error": 3, "invalid": 4, "other_domain": 5, "": 9}
OUT_FIELDS = ("generic_email", "generic_email_source", "generic_email_status", "mx_provider", "gateway", "role_account",
              "owner_first_name", "owner_last_name", "owner_title", "owner_email", "owner_email_status", "owner_phone",
              "owner_linkedin", "contact_note")

SPEND = {"usd": 0.0, "held": 0.0, "replayed": 0.0, "cap": None, "calls": 0, "by": {}}
LOCK = threading.Lock()
_MEM = {"path": None, "d": {}}  # cache file loaded once per path


class CapExceeded(RuntimeError):
    pass


# ---- cache + treg ----
def _cache_dict():
    with LOCK:
        if _MEM["path"] != CACHE:
            d = {}
            if CACHE.exists():
                for line in CACHE.read_text().splitlines():
                    try:
                        e = json.loads(line)
                        d[e["k"]] = e["v"]
                    except (ValueError, KeyError):
                        continue
            _MEM.update(path=CACHE, d=d)
        return _MEM["d"]


def _cached(key, fn, keep=lambda v: True):
    """Replay fn() by key from the cache. Returns (value, replayed). Only values passing keep() are stored, so errors retry next run."""
    k = hashlib.sha256(key.encode()).hexdigest()
    d = _cache_dict()
    if k in d:
        return d[k], True
    v = fn()
    if keep(v):
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        with LOCK, CACHE.open("a") as f:
            f.write(json.dumps({"k": k, "t": time.time(), "v": v}) + "\n")
            d[k] = v
    return v, False


def _reserve(est):
    """Hold est against the cap until the call settles, so concurrent workers cannot each pass the same check."""
    with LOCK:
        if SPEND["cap"] is not None and SPEND["usd"] + SPEND["held"] + est > SPEND["cap"]:
            raise CapExceeded(f"cap ${SPEND['cap']:.2f} would be exceeded (spent ${SPEND['usd']:.4f})")
        SPEND["held"] += est


def treg(endpoint, params, est_usd, max_cost=0.01, method="POST", key=None):
    """One catalog call via the treg CLI. Returns (result_json, http_status). New charges go to SPEND, replays to SPEND['replayed']."""
    key = key or json.dumps([endpoint, method, params], sort_keys=True)

    def go():
        _reserve(est_usd)
        try:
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
        finally:
            with LOCK:
                SPEND["held"] -= est_usd

    r, replayed = _cached(key, go, keep=lambda v: v["status"] == 200)
    with LOCK:
        SPEND["calls"] += 1
        if replayed:
            SPEND["replayed"] += r["cost"]
        else:
            SPEND["usd"] += r["cost"]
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


def is_social(domain):
    return any(domain == d or domain.endswith("." + d) for d in SOCIAL_DOMAINS)


def off_domain(email, domain):
    """True for an address at neither the company domain nor a freemail host: an agency, vendor or platform, not the business."""
    dom = email.partition("@")[2]
    return not (dom == domain or root_label(dom) == root_label(domain) or root_label(dom) in FREEMAIL)


def extract_emails(text, domain):
    """Emails in page text, deduped, company-domain first, generic prefixes first. Junk (images, platform noise, placeholders) dropped."""
    text = unquote(html.unescape(text or "")).replace("&#64;", "@").replace("[at]", "@").replace("(at)", "@").replace("[dot]", ".")
    found = {}
    for m in EMAIL_RE.findall(text):
        e = m.strip(".").lower()
        if e.endswith(JUNK_SUFFIX) or any(e.endswith("@" + j) or e.endswith("." + j) for j in JUNK_DOMAINS):
            continue
        if e.startswith(("u003e", "x3e")) or len(e) > 80 or e.partition("@")[0] in JUNK_LOCAL:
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
    """Returns (home_page_email, titled_staff_total)."""
    body = {"company_url": {"include": [domain], "exclude": []}, "page": 1, "per_page": 20}
    res, st = treg("quickenrich.people.search", body, 0.0)
    res = res or {}
    total = (res.get("meta") or {}).get("total") or 0
    for r in res.get("data") or []:
        e = (r.get("home_page_email") or "").strip().lower()
        if e and e != "n/a":
            return e, total
    return "", total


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
    q = {"company_url": domain, "title": titles, "page": 1, "has_email": 1}  # has_email=1: phone-only contacts are billed too, and unusable here
    # treg reserves up to 20 credits (~$0.10) for a titled search and settles on the hits; below 0.10 the call is refused (402).
    res, st = treg("quickenrich.people.search.domain", q, PRICE["owner_hold"], max_cost=0.10, method="GET", key=f"owner:{domain}:{titles}")
    return owner_pick((res or {}).get("data") or [], domain) if st == 200 else None


def stage_verify(email):
    """Returns (status, intel) where intel has mx_provider, gateway, role_account from Filtrat's domain intelligence."""
    if not email:
        return "", {}
    res, st = treg("filtrat.people.email.verify", {"email": email, "resolve_catchall": False}, PRICE["verify"])
    res = res or {}
    di = res.get("domain_intelligence") or {}
    intel = {"mx_provider": di.get("mx_provider") or "", "gateway": di.get("gateway") or "", "role_account": "yes" if res.get("role_account") else ""}
    s = res.get("status", "")
    return {"verified": "verified", "invalid": "invalid", "catchall": "catch_all"}.get(s, "unknown" if st == 200 else "error"), intel


def process(rows, opts):
    """All rows share one domain; the lookup runs once and its fields are copied onto every row."""
    domain = norm_domain(rows[0].get("company_domain") or rows[0].get("website"))
    out = {k: "" for k in OUT_FIELDS}
    if not domain:
        out["contact_note"] = "no_domain"
    elif is_social(domain):
        out["contact_note"] = "social_or_directory_domain"  # a Facebook page, directory listing, platform page or WhatsApp link
    else:
        try:
            e, staff = stage_quickenrich_free(domain)
            if e:
                cands, src = [e], "quickenrich_free"
            else:
                cands, reachable = stage_plain_fetch(domain)
                src = "site_fetch"
                if not cands and (not reachable or opts.crawl_always):
                    cands, src = stage_crawl(domain), "crawl4ai"
                    if not cands and not reachable:
                        out["contact_note"] = "site_unreachable"
            best = None
            for c in cands[:3]:  # verify in rank order; keep the best status seen, stop at the first verified
                if best is None:
                    out.update(generic_email=c, generic_email_source=src)  # written before the paid verify so a cap hit keeps it
                st, intel = ("other_domain", {}) if off_domain(c, domain) else stage_verify(c)
                if best is None or STATUS_RANK.get(st, 9) < STATUS_RANK.get(best[1], 9):
                    best = (c, st, intel)
                if st == "verified":
                    break
            if best:
                out.update(generic_email=best[0], generic_email_source=src, generic_email_status=best[1], **best[2])
            want_owner = opts.owners == "all" or (opts.owners == "auto" and out["generic_email_status"] != "verified")
            if want_owner and (len(rows) > 1 or staff >= CHAIN_STAFF):
                out["contact_note"] = out["contact_note"] or "chain_skipped_owner"  # many locations or titled staff: the "owner" would be a manager elsewhere
            elif want_owner:
                o = stage_owner(domain, opts.titles)
                if o:
                    g = lambda k: "" if (o.get(k) in (None, "N/A")) else o.get(k)
                    out.update(owner_first_name=g("first_name"), owner_last_name=g("last_name"), owner_title=g("title"),
                               owner_email=(g("email") or "").lower(), owner_phone=g("employee_phone"), owner_linkedin=g("employee_linkedin"))
                    out["owner_email_status"], intel = stage_verify(out["owner_email"])
                    if out["generic_email_status"] != "verified":
                        out.update(**intel)
        except CapExceeded as ex:
            out["contact_note"] = f"cap_aborted: {ex}"
        except Exception as ex:  # one bad domain must not lose the run; the row says what happened and a re-run retries it
            out["contact_note"] = f"error:{type(ex).__name__}"
    return [dict(r, company_domain=domain, **out) for r in rows]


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
    sendable = [r for r in rows if r.get("generic_email_status") == "verified" or r.get("owner_email_status") == "verified"]
    uniq = len({r.get("generic_email") if r.get("generic_email_status") == "verified" else r.get("owner_email") for r in sendable})
    lines = [
        f"# local-contact-finder report", "",
        f"rows: {n}   with domain: {sum(1 for r in rows if r.get('company_domain'))}   time: {time.time() - started:.0f}s   "
        f"spend: ${SPEND['usd']:.4f} new over {SPEND['calls']} calls (${SPEND['replayed']:.4f} replayed from cache at $0)",
        "spend by endpoint: " + ", ".join(f"{k}=${v:.4f}" for k, v in sorted(SPEND["by"].items(), key=lambda x: -x[1])), "",
        f"generic email found: {pct('generic_email')}   sources: {by('generic_email_source')}",
        f"generic email status: {by('generic_email_status')}",
        f"mx provider: {by('mx_provider')}   gateway: {by('gateway')}   role accounts: {pct('role_account')}",
        f"owner found (name): {pct('owner_first_name')}   owner email: {pct('owner_email')}   owner phone: {pct('owner_phone')}",
        f"owner email status: {by('owner_email_status')}",
        f"rows with at least one VERIFIED email (sendable): {len(sendable)} ({100 * len(sendable) // max(n, 1)}%), {uniq} unique addresses",
        f"notes: {by('contact_note')}", "",
        f"output: {out_path}",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", nargs="?")
    ap.add_argument("--out", help="output CSV; report lands at <out>.report.md")
    ap.add_argument("--owners", choices=["auto", "all", "none"], default="auto",
                    help="auto: owner lookup only when no verified generic inbox (Shaw's rule); all: every row; none: skip")
    ap.add_argument("--titles", default=OWNER_TITLES, help="comma-separated owner titles for the Domain Search")
    ap.add_argument("--cap-usd", type=float, default=5.0, help="hard stop on new spend for the run; cache replays are free")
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
    groups = {}  # domain -> input row indexes; one lookup per domain
    for i, r in enumerate(rows):
        groups.setdefault(norm_domain(r.get("company_domain") or r.get("website")), []).append(i)
    with_dom = len([d for d in groups if d and not is_social(d)])
    typical = with_dom * (2 * PRICE["crawl"] + (PRICE["owner_hit"] * 2 if a.owners != "none" else 0) + 2 * PRICE["verify"])
    worst = with_dom * (2 * PRICE["crawl"] + (PRICE["owner_hold"] if a.owners != "none" else 0) + 2 * PRICE["verify"])
    print(f"{len(rows)} rows, {with_dom} distinct usable domains. Typical about ${typical:.2f}, worst case ${worst:.2f} (owners={a.owners}), cap ${a.cap_usd:.2f}.\n"
          "Measured on 50 Austin plumbers: $0.44 with --owners=all before chain skipping; chains and franchises were 2/3 of that.")
    if a.dry_run:
        return 0
    SPEND.update(usd=0.0, held=0.0, replayed=0.0, cap=a.cap_usd, calls=0, by={})
    started = time.time()
    results = [None] * len(rows)
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        for ids, outs in zip(groups.values(), ex.map(lambda ids: process([rows[i] for i in ids], a), groups.values())):
            for i, o in zip(ids, outs):
                results[i] = o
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
            'noreply@sentry.io office&#64;acme.com example@gmail.com info@yourclinic.com')
    got = extract_emails(page, "acme.com")
    assert got[:3] == ["info@acme.com", "office@acme.com", "sales@acme.com"], got
    assert extract_emails('href="mailto:%20Vaish@Acme.com"', "acme.com") == ["vaish@acme.com"]
    assert "bob@gmail.com" in got and "noreply@sentry.io" not in got and not any(e.endswith(".png") for e in got)
    assert "example@gmail.com" not in got and "info@yourclinic.com" not in got
    assert not off_domain("info@acme.com", "acme.com") and not off_domain("acme@gmail.com", "acme.com") and not off_domain("x@yahoo.co.in", "acme.com")
    assert off_domain("fly@zoomlocal.in", "acme.com")
    rows = [{"email": "N/A", "employee_phone": "+1555"}, {"email": "jane@acme.com", "employee_phone": "N/A"}, {"email": "x@other.com"}]
    assert owner_pick(rows, "acme.com")["email"] == "jane@acme.com"
    assert owner_pick([{"email": "x@other.com", "employee_phone": "+1"}], "acme.com")["employee_phone"] == "+1"
    assert owner_pick([], "acme.com") is None
    assert is_social("m.facebook.com") and is_social("clinic.getmy.clinic") and is_social("wa.me") and not is_social("acme.com")
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
