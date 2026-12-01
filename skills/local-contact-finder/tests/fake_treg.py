#!/usr/bin/env python3
"""Stand-in for the treg CLI used by the offline test. Canned answers per endpoint, every call appended to $FAKE_TREG_LOG."""
import json, os, sys


def main(argv):
    ep = argv[argv.index("call") + 1]
    params = {}
    if "--data" in argv:
        params = json.loads(argv[argv.index("--data") + 1])
    for i, a in enumerate(argv):
        if a == "-p":
            k, _, v = argv[i + 1].partition("=")
            params[k] = v
    with open(os.environ["FAKE_TREG_LOG"], "a") as f:
        f.write(json.dumps([ep, params]) + "\n")
    cost = 0
    if ep == "quickenrich.people.search":
        dom = params["company_url"]["include"][0]
        res = {"success": True, "data": [], "meta": {"total": 14 if dom.startswith("chain") else 0}}
    elif ep == "crawl4ai.web.scrape":
        dom = params["url"].split("//")[1].split("/")[0]
        md = "hello@someagency.invalid" if dom.startswith("agency") else f"info@{dom} contact@{dom}"
        res, cost = {"markdown": md}, 250
    elif ep == "filtrat.people.email.verify":
        local = params["email"].split("@")[0]
        res, cost = {"status": "invalid" if local == "info" else "verified", "role_account": local == "contact",
                     "domain_intelligence": {"mx_provider": "Google Workspace", "gateway": None}}, 180
    elif ep == "quickenrich.people.search.domain":
        dom = params["company_url"]
        res, cost = {"data": [{"first_name": "Ann", "last_name": "Lee", "title": "Owner", "email": f"owner@{dom}",
                               "employee_phone": "N/A", "employee_linkedin": "N/A"}]}, 4834
    else:
        res = None
    print(json.dumps({"result": res, "_treg": {"http_status": 200, "charged_micro": cost}}))


if __name__ == "__main__":
    main(sys.argv[1:])
