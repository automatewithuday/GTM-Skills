"""Offline tests: no network, no spend. A fake `treg` on PATH answers every call. Run `uv run --with pytest pytest tests/`."""
import csv, importlib.util, json, os, stat, subprocess, sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "local_contacts.py"


def test_selftest():
    r = subprocess.run([sys.executable, str(SCRIPT), "--selftest"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip().endswith("OK")


@pytest.fixture
def lc(tmp_path, monkeypatch):
    """Module under test with cache + fake treg redirected into tmp_path. Returns (module, run, calls)."""
    spec = importlib.util.spec_from_file_location("local_contacts", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.CACHE = tmp_path / "calls.jsonl"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "treg"
    fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_treg.py"}" "$@"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "treg.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_TREG_LOG", str(log))

    def run(domains, **flags):
        inp = tmp_path / "in.csv"
        with inp.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["name", "website"])
            w.writeheader()
            w.writerows({"name": d, "website": d} for d in domains)
        out = tmp_path / "out.csv"
        argv = [str(inp), "--out", str(out), "--workers", "2"]
        for k, v in flags.items():
            argv += [f"--{k.replace('_', '-')}", str(v)]
        assert mod.main(argv) == 0
        return list(csv.DictReader(out.open()))

    def calls(endpoint=None):
        got = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
        return [c for c in got if endpoint is None or c[0] == endpoint]

    return mod, run, calls


def test_invalid_top_candidate_falls_through_and_mx_is_written(lc):
    mod, run, calls = lc
    rows = run(["solo.invalid"], owners="none")
    r = rows[0]
    assert r["generic_email"] == "contact@solo.invalid" and r["generic_email_status"] == "verified"
    assert r["mx_provider"] == "Google Workspace" and r["role_account"] == "yes"
    assert [c[1]["email"] for c in calls("filtrat.people.email.verify")] == ["info@solo.invalid", "contact@solo.invalid"]


def test_cap_abort_keeps_free_email_and_rerun_replays_at_zero(lc):
    mod, run, calls = lc
    r = run(["solo.invalid"], owners="none", cap_usd=0.0004)[0]  # crawl 0.00025 + verify 0.00018 > cap
    assert r["generic_email"] == "info@solo.invalid" and r["generic_email_status"] == ""
    assert r["contact_note"].startswith("cap_aborted")
    r = run(["solo.invalid"], owners="none", cap_usd=0.0004)[0]  # crawl replayed free, two verifies fit
    assert r["generic_email_status"] == "verified" and r["contact_note"] == ""
    assert len(calls("crawl4ai.web.scrape")) == 1
    assert mod.SPEND["replayed"] > 0 and mod.SPEND["usd"] == pytest.approx(0.00036)


def test_chain_and_duplicate_domains_skip_owner_lookup(lc):
    mod, run, calls = lc
    rows = run(["chain.invalid", "dup.invalid", "dup.invalid", "solo.invalid"], owners="all")
    by = {}
    for r in rows:
        by.setdefault(r["company_domain"], []).append(r)
    assert [c[1]["company_url"] for c in calls("quickenrich.people.search.domain")] == ["solo.invalid"]
    assert by["solo.invalid"][0]["owner_email"] == "owner@solo.invalid"
    assert by["chain.invalid"][0]["contact_note"] == "chain_skipped_owner"
    assert len(by["dup.invalid"]) == 2 and by["dup.invalid"][0]["generic_email"] == by["dup.invalid"][1]["generic_email"]
    assert len(calls("crawl4ai.web.scrape")) == 3  # one fetch per domain, not per row
    assert [r["name"] for r in rows] == ["chain.invalid", "dup.invalid", "dup.invalid", "solo.invalid"]


def test_off_domain_vendor_email_and_platform_domains_are_not_sendable(lc):
    mod, run, calls = lc
    rows = run(["agency.invalid", "wa.me/911234", "clinic.getmy.clinic"], owners="none")
    assert rows[0]["generic_email"] == "hello@someagency.invalid" and rows[0]["generic_email_status"] == "other_domain"
    assert rows[1]["contact_note"] == "social_or_directory_domain" and rows[2]["contact_note"] == "social_or_directory_domain"
    assert calls("filtrat.people.email.verify") == []


def test_row_error_is_recorded_and_csv_still_written(lc):
    mod, run, calls = lc
    def boom(domain):
        raise RuntimeError("x")
    mod.stage_plain_fetch = boom
    rows = run(["solo.invalid", "other.invalid"], owners="none")
    assert len(rows) == 2 and all(r["contact_note"] == "error:RuntimeError" for r in rows)
