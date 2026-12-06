"""Entry point for the weekly Market Intelligence run over the company's own sites (apps/market-radar/seo_weekly.py)."""
import importlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "apps"))

if __name__ == "__main__":
    # GH_TOKEN (the owner's MI_SITE_PR_TOKEN in the scheduled job) is used only for --prs open: one draft pull request per domain.
    sys.exit(importlib.import_module("market-radar.seo_weekly").main(pr_token=os.environ.get("GH_TOKEN") or None))
