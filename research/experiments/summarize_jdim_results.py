"""Recompute JDIM timing and edit-cost summaries from the saved run manifests."""

import json
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats


MANIFESTS = Path(__file__).resolve().parent / "manifests"
BUDGET_SEC = 8.0
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 42


def paired_timing(filename):
    runs = pd.read_csv(MANIFESTS / filename)
    runs = runs.loc[runs["margin_regime"] != "infeasible_50pct"]
    keys = ["workload_id", "seed"]
    full = runs.loc[runs["method"] == "v1_cpsat"].set_index(keys)
    prefix = runs.loc[runs["method"] == "v2_structure"].set_index(keys)
    if not full.index.is_unique or not prefix.index.is_unique:
        raise ValueError(f"Duplicate workload and seed pair in {filename}")
    full, prefix = full.align(prefix, join="inner", axis=0)

    full_elapsed = full["total_time_sec"].to_numpy()
    prefix_elapsed = prefix["total_time_sec"].to_numpy()
    full_capped = np.minimum(full_elapsed, BUDGET_SEC)
    prefix_capped = np.minimum(prefix_elapsed, BUDGET_SEC)
    full_verified = full["sql_verified"]
    prefix_verified = prefix["sql_verified"]
    both_verified = full_verified & prefix_verified
    full_first = full.loc[both_verified, "time_to_first_sec"].to_numpy()
    prefix_first = prefix.loc[both_verified, "time_to_first_sec"].to_numpy()
    assert np.isfinite(full_first).all() and np.isfinite(prefix_first).all()

    def ratio_summary(numerator, denominator):
        ratios = numerator / denominator
        rng = np.random.default_rng(BOOTSTRAP_SEED)
        resampled = rng.choice(ratios, size=(BOOTSTRAP_RESAMPLES, len(ratios)))
        ci = np.quantile(np.median(resampled, axis=1), [0.025, 0.975])
        return {"median_ratio": float(np.median(ratios)), "ci95": ci.tolist()}

    def discovery_summary(verified_full, verified_prefix):
        full_only = int((verified_full & ~verified_prefix).sum())
        prefix_only = int((verified_prefix & ~verified_full).sum())
        discordant = full_only + prefix_only
        return {
            "full_window_verified": int(verified_full.sum()),
            "ranked_prefix_verified": int(verified_prefix.sum()),
            "mcnemar_exact_p": float(stats.binomtest(full_only, discordant).pvalue) if discordant else 1.0,
        }

    def runtime_test(full_times, prefix_times):
        differences = full_times - prefix_times
        nonzero = differences[differences != 0]
        ranks = stats.rankdata(np.abs(nonzero))
        return {
            "wilcoxon_two_sided_p": float(stats.wilcoxon(differences).pvalue),
            "rank_biserial_correlation": float(np.dot(ranks, np.sign(nonzero)) / ranks.sum()),
        }

    return {
        "source": filename,
        "pairs": len(full),
        "discovery_at_run_end": discovery_summary(full_verified, prefix_verified),
        "discovery_by_cutoff": discovery_summary(
            full_verified & (full["time_to_first_sec"] <= BUDGET_SEC),
            prefix_verified & (prefix["time_to_first_sec"] <= BUDGET_SEC),
        ),
        "full_window_elapsed_over_cutoff": int((full_elapsed > BUDGET_SEC).sum()),
        "ranked_prefix_elapsed_over_cutoff": int((prefix_elapsed > BUDGET_SEC).sum()),
        "elapsed_at_run_end": ratio_summary(full_elapsed, prefix_elapsed)
        | runtime_test(full_elapsed, prefix_elapsed),
        "elapsed_capped_at_cutoff": ratio_summary(full_capped, prefix_capped)
        | runtime_test(full_capped, prefix_capped),
        "first_verified_witness_when_both_succeed": {
            "pairs": int(both_verified.sum()),
            "full_window_median_sec": float(np.median(full_first)),
            "ranked_prefix_median_sec": float(np.median(prefix_first)),
            "paired_median_ratio": float(np.median(full_first / prefix_first)),
        },
    }


def edit_cost_agreement(filename, exact_enumeration=False):
    runs = pd.read_csv(MANIFESTS / filename)
    if exact_enumeration:
        both_found = runs["v3_found"] & runs["v2_found"]
        gap = runs["v2_opt_gap"]
    else:
        both_found = runs["proj_opt_succ"] & runs["v2_succ"]
        gap = runs["gap"]
    return {
        "source": filename,
        "both_found": int(both_found.sum()),
        "costs_matched": int((both_found & gap.eq(0)).sum()),
    }


if __name__ == "__main__":
    summary = {
        "budget_sec": BUDGET_SEC,
        "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
        "bootstrap_seed": BOOTSTRAP_SEED,
        "timing": {
            "benchmark": paired_timing("runs.csv"),
            "olist_uci": paired_timing("realworld_runs.csv"),
            "nyc_uk": paired_timing("recent_realworld_runs.csv"),
        },
        "cost_agreement": {
            "exact_enumeration": edit_cost_agreement("v3_optimality_gap.csv", exact_enumeration=True),
            "full_projection": edit_cost_agreement("large_opt_gap.csv"),
            "full_projection_recent": edit_cost_agreement("recent_opt_gap.csv"),
        },
    }
    print(json.dumps(summary, indent=2))
