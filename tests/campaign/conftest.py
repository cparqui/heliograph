import sys
from pathlib import Path

# make `lib.campaign` importable as top-level package `campaign`
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
