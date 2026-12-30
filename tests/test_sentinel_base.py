"""Both Sentinel distributions must pick up a Debian maintenance refresh."""
import re
from pathlib import Path


def test_sentinel_distribution_bases_match():
    root = Path(__file__).resolve().parents[1] / "apps" / "edge-sentinel"
    integrated = (root / "Dockerfile").read_text()
    standalone = (root / "Dockerfile.standalone").read_text()
    pin = r"(python:3\.12-slim@sha256:[a-f0-9]{64})"
    reference = re.findall(r"^FROM " + pin + r"$", integrated, re.M)
    assert len(reference) == 1
    assert re.findall(r"^ARG PYTHON_IMAGE=" + pin + r"$", standalone, re.M) == reference
    assert all(line.split()[1] == "${PYTHON_IMAGE}" for line in standalone.splitlines() if line.startswith("FROM "))
