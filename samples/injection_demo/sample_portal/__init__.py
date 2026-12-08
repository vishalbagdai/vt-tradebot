"""A sample host project that injects the two reusable components (market_feeds and tasty_connect)."""

import sys
from pathlib import Path

# Use the installed packages (pip install -e ../../packages/market_feeds ../../packages/tasty_connect); fall back
# to the source folders in this repository so the sample also runs straight from a checkout.
_PACKAGES = Path(__file__).resolve().parents[3] / "packages"
for _name in ("market_feeds", "tasty_connect"):
    try:
        __import__(_name)
    except ImportError:
        sys.path.insert(0, str(_PACKAGES / _name))
