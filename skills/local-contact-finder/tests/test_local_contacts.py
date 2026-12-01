"""Offline test: no network, no spend. Run `uv run --with pytest pytest tests/` from skills/local-contact-finder/."""
import subprocess, sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "local_contacts.py"


def test_selftest():
    r = subprocess.run([sys.executable, str(SCRIPT), "--selftest"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.strip().endswith("OK")
