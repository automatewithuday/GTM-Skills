---
name: local-contact-finder
description: "Use after a Google Maps pull (or any list of local businesses with a website but no email) to find the published inbox (info@, contact@) and, where it exists, the owner's name, email and phone, verified and ready for Smartlead. Also use when someone says 'get the emails for these businesses', 'find the owner of these shops', or asks why /email-waterfall cannot run on a Maps CSV (it needs a person's name; this skill supplies it)."
license: MIT
compatibility: Python 3.11+ via uv, stdlib only. Needs the treg CLI logged in (`treg login`); QuickEnrich, crawl4ai and Filtrat are billed through treg, no provider accounts.
metadata:
  author: automatewithuday
  source: martechs.io
  version: "1.0"
  category: list-building
---

# Local Contact Finder

Turns a list of local businesses with a website into a list you can send from. For each domain it finds the
**published generic inbox** (info@, contact@, hello@, or the Gmail address a one-truck shop put on its site) and,
where the shop is big enough to show up in a contact database, the **owner or general manager** by name with email
and phone. Every address is verified before it is written. One command, hard spend cap, re-runs free from cache.

Input: the CSV from [`/google-maps-list-builder`](../google-maps-list-builder/SKILL.md) (`name, website,
company_domain, ...`) or any CSV with a `company_domain` or `website` column. Output: the same rows plus
`generic_email, generic_email_source, generic_email_status, owner_first_name, owner_last_name, owner_title,
owner_email, owner_email_status, owner_phone, owner_linkedin, contact_note`.

## Why the generic inbox comes first

For a local business the generic inbox usually *is* the owner's inbox: a six-person plumbing shop has no
receptionist triaging email, info@ forwards to the owner's phone, and they read it between jobs because quote
requests land there. It is also the most reliable address you will get, because the business published it
themselves. The owner's personal email is often in no database and a guessed firstname@ on a tiny domain is a bounce.
So the generic inbox is the primary contact, and the owner lookup is for shops big enough that someone screens
info@, or for rows where no inbox was published. (This is the local-outbound playbook from
[@shaw_gtm](https://x.com/shaw_gtm/status/2122720110607470954); the tooling below is ours.)

## The waterfall, per domain, cheapest first

| Stage | Source | Cost | Stops the waterfall when |
|---|---|---|---|
| 1 | QuickEnrich Contact Finder (free), `home_page_email` field | $0 | it has the site's published email |
| 2 | Plain fetch of `/`, `/contact`, `/contact-us`, `/about`, `/about-us`; `mailto:` and text emails | $0 | an email is found |
| 3 | crawl4ai render of `/` and `/contact`, for sites the plain fetch could not read | $0.00025 a page | an email is found |
| 4 | QuickEnrich Domain Search, titles Owner, Founder, President, CEO, General Manager | ~$0.005 per titled contact with email or phone, misses free | runs by `--owners` rule, not a stop |
| 5 | Filtrat verify on every email found | $0.00018 verified or invalid; catch-all and unknown free | always |

Email ranking inside a page: addresses at the company domain first, then generic prefixes (info, contact, hello,
office, ...) before personal ones, and platform noise (sentry, wix, image file names) dropped. Rows whose "website"
is a Facebook, Instagram, Yelp, Thumbtack or similar listing are marked `social_or_directory_domain` and cost
nothing; fix the domain or call them.

`--owners`:

- `auto` (default): owner lookup only for rows with no published inbox. Cheapest, matches the playbook.
- `all`: every row, for a measurement run or when the offer needs a named person.
- `none`: inbox only.

**Chains and franchises are the expensive rows.** Domain Search bills per titled contact on the page, and
rotorooter.com or mrrooter.com has dozens, so one call can cost $0.10 and the "owner" it returns is a manager in
another city. Drop chains before this step if the GTM excludes them, or run with `auto`.

## Measured: 50 Austin plumbers, 1 Dec 2026 (`--owners=all`)

| | Rows | Share |
|---|---|---|
| Generic inbox found | 26 | 52% (14 site fetch, 11 QuickEnrich free, 1 crawl4ai) |
| Generic inbox verified | 23 | 46% (2 catch-all, 1 invalid) |
| Owner named | 24 | 48% |
| Owner email found | 21 | 42% (18 verified, 2 catch-all, 1 invalid) |
| Owner phone | 6 | 12% |
| **Rows with at least one verified email** | **35** | **70%** |
| Site unreachable | 5 | 10% |

Spend $0.44, of which $0.43 was Domain Search; verification and crawl4ai were under a cent together. Time 3 min
with 8 workers. Of the owner hits, 3 were franchise managers at another location (Mr. Rooter, Roto-Rooter, Benjamin
Franklin), which is why chains should be cut first. The same run with `--owners=auto` would have made 24 owner
calls instead of 50 and skipped the three franchises' expensive pages.

## Measured: 976 Pune dentists, 1 Dec 2026 (`--owners=auto`, default)

| | Rows | Share |
|---|---|---|
| Rows with a usable domain | 522 | 53% (434 had no website, 20 were Facebook or directory links) |
| Generic inbox found | 334 | 64% of usable domains (274 site fetch, 52 QuickEnrich free, 8 crawl4ai) |
| Generic inbox verified | 253 | 48% of usable domains, 26% of all rows (40 invalid, 24 catch-all, 17 unknown) |
| Owner named | 2 | ~0%: QuickEnrich's database is US-heavy, every Indian owner lookup missed, at no charge |
| Site unreachable | 51 | 10% |

Spend $0.05 for the whole file, 7 minutes with 16 workers. 210 of the 253 verified inboxes are Gmail addresses the
clinic published itself, which is normal for Indian SMBs and is the address the dentist actually reads. Outside the
US, plan on the inbox stages doing all the work and the owner stage costing nothing; a dedicated Indian people
database would be the upgrade if named owners matter.

## Steps

1. Confirm the input has `company_domain` or `website`, and that `treg` is logged in (`treg balance`).
2. Dry run: `uv run scripts/local_contacts.py INPUT.csv --out out/contacts.csv --dry-run`. Prints row count,
   typical and worst-case cost, spends nothing.
3. Test on 50 rows for real: add `--limit 50 --cap-usd 2`. Read the report.
4. Full run: `uv run scripts/local_contacts.py INPUT.csv --out out/contacts.csv --cap-usd N`. The cap is a hard
   stop; rows after it are marked `cap_aborted` and a re-run continues from cache at $0 for everything already fetched.
5. Report the `<out>.report.md` numbers: inbox coverage by source, owner coverage, verification split, spend by
   endpoint, and five sample rows. Only `verified` addresses go to Smartlead; `catch_all` and `unknown` go to a
   call or LinkedIn track; rows with neither stay as phone-only (the Maps pull gave 93%+ a phone).
6. Hand off to [`/cold-email-starter-kit`](../cold-email-starter-kit/SKILL.md). Write to the business by name when
   sending to the generic inbox; use the owner's first name only on `owner_email` rows.

Do not: guess firstname@domain when both stages miss, send to a catch-all because the count looks small, or run
`--owners=all` on a list that still contains chains.

## Quick reference

| Flag | Meaning | Default |
|---|---|---|
| `--out PATH` | output CSV; report at `<out>.report.md` | required |
| `--owners auto\|all\|none` | when to run the owner lookup | `auto` |
| `--titles "A,B"` | owner titles for Domain Search | Owner, Founder, President, CEO, General Manager |
| `--cap-usd N` | hard stop on total spend | 5 |
| `--limit N` | first N rows only | all |
| `--workers N` | parallel domains | 8 |
| `--crawl-always` | run crawl4ai even when the plain fetch read the site but found no email | off |
| `--dry-run` | count and estimate, no calls | off |
| `--selftest` | offline checks of the parsers | |

Cache: `.cache/calls.jsonl` holds every successful call (emails included). It is git-ignored; delete it when a
project ends. Errors and refusals are not cached, so a re-run retries them.

## Files

```
skills/local-contact-finder/
  SKILL.md
  scripts/local_contacts.py     # the whole pipeline, stdlib only, calls treg via the CLI
  tests/test_local_contacts.py  # runs --selftest; no network
```

## Related skills

- [`/google-maps-list-builder`](../google-maps-list-builder/SKILL.md), the step before this one
- [`/email-waterfall`](../email-waterfall/SKILL.md), for lists that already have a person's name or LinkedIn URL
- [`/list-quality-scorecard`](../list-quality-scorecard/SKILL.md), to grade the output
