import sys
from pathlib import Path

# make `experiment` importable (heliograph/lib/experiment)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "heliograph" / "lib"))
