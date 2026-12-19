"""Print verified summary tables (paired stats, scaling, workloads, RQ4) from manifests."""

from __future__ import annotations

import json
from pathlib import Path
import pandas as pd


MANIFEST_DIR = Path("research/experiments/manifests")


def main() -> None:
    df = pd.read_csv(MANIFEST_DIR / "runs.csv")
    df_rq4 = pd.read_csv(MANIFEST_DIR / "rq4_assertions.csv")
    summary = json.loads((MANIFEST_DIR / "summary_stats.json").read_text())

    print("=== SYSTEM & WALL TIME ===")
    print(summary["system_info"], "| total_wall_sec:", summary.get("total_wall_sec"))

    print("\n=== PAIRED V1 vs V2 ===")
    print(json.dumps(summary["paired_v1_vs_v2"], indent=2))

    print("\n=== SCALING (median_time_sec | iqr | success_rate | median_cost) ===")
    sc = df[df["workload_id"].str.startswith("scale_")]
    tbl_sc = sc.groupby(["n_rows", "method"]).agg(
        succ=("sql_verified", "mean"),
        med_t=("total_time_sec", "median"),
        iqr_t=("total_time_sec", lambda s: s.quantile(0.75) - s.quantile(0.25)),
        med_c=("edit_cost", "median"),
    ).reset_index()
    print(tbl_sc.to_string(index=False))

    print("\n=== WORKLOADS (non-scaling) ===")
    wl = df[~df["workload_id"].str.startswith("scale_")]
    tbl_wl = wl.groupby(["workload_id", "fault_op", "validation_tier", "method"]).agg(
        succ=("sql_verified", "mean"),
        med_t=("total_time_sec", "median"),
        iqr_t=("total_time_sec", lambda s: s.quantile(0.75) - s.quantile(0.25)),
        med_c=("edit_cost", "median"),
        statuses=("status", lambda s: ",".join(sorted(set(s)))),
    ).reset_index()
    print(tbl_wl.to_string(index=False))

    print("\n=== RQ4 ASSERTIONS ===")
    print(json.dumps(summary["rq4"], indent=2))
    print(df_rq4.groupby(["case_type", "mechanism"])["detected"].agg(["count", "mean"]).to_string())


if __name__ == "__main__":
    main()
