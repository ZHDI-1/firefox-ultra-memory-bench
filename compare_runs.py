#!/usr/bin/env python3
"""Compare multiple Firefox ULTRA Memory benchmark summary.json files side by side."""

import json
import sys
from pathlib import Path


def load(p: str) -> dict:
    return json.loads(Path(p).read_text(encoding="utf-8"))


def fmt_delta(base: float, cur: float) -> str:
    if base <= 0:
        return "n/a"
    pct = ((cur - base) / base) * 100.0
    sign = "+" if pct > 0 else ""
    return f"{cur:.3f} GiB ({sign}{pct:.1f}%)"


def main():
    if len(sys.argv) < 2:
        print("Usage: compare_runs.py <baseline/summary.json> [wave1/summary.json ...]")
        sys.exit(1)

    runs = [load(p) for p in sys.argv[1:]]
    base = runs[0]

    stages = ["startup", "peak_loaded", "settle_l1", "settle_l2", "after_minimize"]
    print("=" * 96)
    print(f"Firefox ULTRA Memory Benchmark Comparison (baseline = {base['label']})")
    print("=" * 96)

    for st in stages:
        if st not in base.get("stages", {}):
            continue
        b_phys = base["stages"][st]["total_phys_gib"]
        b_procs = base["stages"][st]["process_count"]
        print(f"\nStage: {st}")
        print(f"  {'Run':<28} {'Procs':>6} {'Phys Footprint':>26} {'RSS':>12} {'Crashes':>8}")
        for r in runs:
            s = r.get("stages", {}).get(st)
            if not s:
                continue
            phys_str = f"{s['total_phys_gib']:.3f} GiB (base)" if r is base else fmt_delta(b_phys, s["total_phys_gib"])
            print(
                f"  {r['label']:<28} {s['process_count']:>6} {phys_str:>26} "
                f"{s['total_rss_gib']:>9.3f} GiB {r.get('crashes', 0):>8}"
            )

    print("\nVerification & Wake Latency:")
    for r in runs:
        v = r.get("verification", {})
        checks = v.get("checks", [])
        avg_wake = (
            sum(c["wakeMs"] for c in checks) / len(checks) if checks else 0.0
        )
        max_wake = max((c["wakeMs"] for c in checks), default=0.0)
        discarded = sum(1 for c in checks if c.get("discarded"))
        print(
            f"  {r['label']:<28} tabs={v.get('totalTabs')} crashes={v.get('crashedTabs')} "
            f"bfBackOk={v.get('bfBackOk')} sampleDiscarded={discarded}/{len(checks)} "
            f"wakeAvg={avg_wake:.1f}ms wakeMax={max_wake:.1f}ms"
        )


if __name__ == "__main__":
    main()
