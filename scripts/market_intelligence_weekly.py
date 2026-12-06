"""Entry point for the weekly Market Intelligence run over the company's own sites (apps/market-radar/seo_weekly.py)."""
import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "apps"))

if __name__ == "__main__":
    sys.exit(importlib.import_module("market-radar.seo_weekly").main())
