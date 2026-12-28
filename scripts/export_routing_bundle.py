"""Export only a trusted, locally built graph cache for deployment."""
import pickle
import shutil
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from graph_bundle import export_bundle


if __name__ == "__main__":
    with (ROOT / "data/processed/toronto.pkl").open("rb") as source:
        bundle = pickle.load(source)
    target = ROOT / "routing-data/toronto.json.gz"
    export_bundle(bundle, target)
    print(f"Exported {len(bundle['graph'])} nodes to {target.relative_to(ROOT)} ({target.stat().st_size:,} bytes)")
    # Aggregate build outputs that are safe to commit: per-site count volumes for the
    # backtest (no raw rows) and the data-quality report.
    for name, destination in (("backtest-counts.json.gz", ROOT / "routing-data/backtest-counts.json.gz"),
                              ("data-quality.json", ROOT / "docs/data-quality.json")):
        source = ROOT / "data/processed" / name
        if source.exists():
            shutil.copyfile(source, destination)
            print(f"Copied {name} to {destination.relative_to(ROOT)} ({destination.stat().st_size:,} bytes)")
