# Reproducibility Artifact & Experimental Manifest Guide

This document describes the complete, self-contained artifact for:
**Constraint-Guided Stress Testing of BI Data-Quality Controls Under Compensating Errors**.

## 1. Environment & Software Stack
- **Reference Hardware / OS:** Apple M2 (8 GB unified RAM, macOS / Darwin arm64), single-threaded solver execution (`num_workers = 1`).
- **Python Environment (`uv`):** Python `3.12.13` (`pyproject.toml`, `uv.lock`).
- **Pinned Core Packages:** `duckdb==2.0.1`, `ortools==9.15.6755`, `z3-solver>=4.13.0`, `scipy>=1.14.0`, `numpy>=2.0.0`, `pandas>=2.2.0`, `pyarrow>=18.0.0`, `pytest>=8.3.0`.

```bash
uv sync --python 3.12
```

## 2. Dataset Preparation & Cleaning Predicates
All warehouses run strictly in-memory inside DuckDB (`:memory:`) via [research/schemas/warehouse.py](research/schemas/warehouse.py):
1. **TPC-DS & TPC-H:** Built deterministically via DuckDB's `dsdgen` (`sf=1.0`, contiguous reporting windows) and `dbgen` (`sf=0.25`, `25` nations/stores) extensions.
2. **Olist Brazilian E-Commerce** (`research/data/olist/`): Joins `olist_order_items_dataset.csv`, `olist_orders_dataset.csv`, `olist_sellers_dataset.csv`, `olist_products_dataset.csv`, and `product_category_name_translation.csv`. Filters strictly to `o.order_status = 'delivered'`, valid non-null purchase timestamps, and integer `ROUND(price * 100) >= 1`, yielding `110,197` clean items across `22` seller states (`DimStore`, mapped to `5` IBGE macro-regions) and `74` English categories (`DimProduct`).
3. **UCI Online Retail** (`research/data/uci_retail/online-retail-dataset.csv`): Parses `%m/%d/%Y %H:%M` invoice timestamps; excludes cancellations, non-positive quantities/unit prices (`Quantity > 0 AND UnitPrice > 0`), null countries, and sub-penny items (`ROUND(Quantity * UnitPrice * 100) >= 1`), yielding `530,100` clean positive line items across `38` countries (`DimStore`).
4. **NYC TLC Yellow Taxi Financial Ledger (Oct 2025--Jan 2026)** (`research/data/nyc_tlc/yellow_tripdata_2025-{10,11,12}.parquet`, `2026-01.parquet`, `taxi_zone_lookup.csv`): Official City of New York Parquet trip records joined to NYC Taxi Zones (`242` named zones across `8` Boroughs) and `59` vendor/rate/payment classes (`DimProduct`), filtered to positive settlements (`ROUND(total_amount * 100) >= 1`) in `2025-10-01`..`2026-01-31` and tested on deterministic `200,000`-row and `1,000,000`-row slices.
5. **UK HM Land Registry Price Paid (2025)** (`research/data/uk_land_registry/pp-2025.csv`): Complete `Jan--Dec 2025` Crown financial settlements (`1,004,363` positive transactions in integer GBP across `113` counties in `4` macro-regions and `35` property-type/tenure classes).
6. **SCD Type 2 Version Dimension (`DimStoreSCD2`):** Deterministic effective-date tier intervals (`Standard` vs. `Flagship` partitioned at median `date_key`) attached across even-indexed stores so clean tuples carry temporally valid `store_version_key` FKs; `scd_version_split` models surrogate-resolution bugs assigning another valid key of the same store across tiers while keeping store-level and global sums invariant.

### Re-downloading Public Commercial Datasets
```bash
mkdir -p research/data/olist research/data/uci_retail research/data/nyc_tlc research/data/uk_land_registry
for f in olist_order_items_dataset.csv olist_orders_dataset.csv olist_sellers_dataset.csv olist_products_dataset.csv product_category_name_translation.csv; do
  curl -4 -fSL "https://raw.githubusercontent.com/olist/work-at-olist-data/master/datasets/$f" -o "research/data/olist/$f"
done
curl -4 -fSL "https://raw.githubusercontent.com/databricks/Spark-The-Definitive-Guide/master/data/retail-data/all/online-retail-dataset.csv" -o "research/data/uci_retail/online-retail-dataset.csv"
curl -4 -fSL "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv" -o "research/data/nyc_tlc/taxi_zone_lookup.csv"
for m in 2025-10 2025-11 2025-12 2026-01; do
  curl -4 -fSL "https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_$m.parquet" -o "research/data/nyc_tlc/yellow_tripdata_$m.parquet"
done
curl -4 -fSL "http://prod.publicdata.landregistry.gov.uk.s3-website-eu-west-1.amazonaws.com/pp-2025.csv" -o "research/data/uk_land_registry/pp-2025.csv"
```

## 3. SQL Workloads, Fault Grammar & Solvers
- **SQL KPI & Validation Templates:** [research/workloads/specs.py](research/workloads/specs.py) (`store_rev`, `store_cat_rev`, `store_cnt`, `period_delta`, `store_avg_ticket`, `having_filtered_rev`, `window_rolling_rank`, `scd_tier_rev`).
- **Operational Fault Grammar $E(D)$:** [research/faults/grammar.py](research/faults/grammar.py) (`reassign_store` cost 1, `date_shift` cost 1 with $|\Delta d| \le 3$, `dup_omit` cost 2, `scd_version_split` cost 1).
- **Mandatory DuckDB Oracle:** [research/verifier/duckdb_verifier.py](research/verifier/duckdb_verifier.py) executes every candidate edit set inside an isolated transaction/schema check verifying `V(D') = PASS`, `|H(D') - H(D)| <= eta`, `|F'| = |F|`, decision flip `f(Q(D')) != f(Q(D))`, and `cost <= B`.
- **Baselines & Structure-Aware Method:**
  - `V0-Random`, `V0-Stratified`, `V0-Targeted`: [research/baselines/v0_mutations.py](research/baselines/v0_mutations.py)
  - `V1` (Monolithic OR-Tools CP-SAT & Z3 SMT): [research/baselines/v1_generic_solver.py](research/baselines/v1_generic_solver.py)
  - `Greedy-Conserv` (Conservation-aware SQL/Python greedy): [research/baselines/greedy_conserv.py](research/baselines/greedy_conserv.py)
  - `V3` (Exact Iterative-Deepening Oracle): [research/baselines/v3_exact.py](research/baselines/v3_exact.py)
  - `V2` + Ablation Variants (`v1_dep_proj`, `v1_dep_cap`, `v1_dep_hints`): [research/method/v2_structure_aware.py](research/method/v2_structure_aware.py)

## 4. Executing Tests & Full Manifest Regeneration
```bash
# 1. Full regression test suite (7 test files)
.venv/bin/pytest -q research/verifier/test_verifier_unit.py \
  research/experiments/test_g2_prototype.py \
  research/experiments/test_g3_comparison.py \
  research/experiments/test_g3_matrix.py \
  research/experiments/test_extensions_smoke.py \
  research/method/test_v2_diversity.py \
  research/experiments/test_realworld_smoke.py

# 2. Benchmark & extension runs (430 runs + 36 RQ4 checks)
.venv/bin/python -m research.experiments.run_benchmark
.venv/bin/python -m research.experiments.run_extensions_benchmark

# 3. Real-world Olist (110k) + UCI Online Retail (530k) runs (220 runs + 50 RQ4 checks)
.venv/bin/python -m research.experiments.run_realworld_benchmark

# 4. Component ablation, stronger baselines, expanded V3 optimality gap, & statistical audit
.venv/bin/python -m research.experiments.run_ablation_experiments

# 5. Joint multi-operator composition & closed-loop Rule 4 (boundary_flux)
.venv/bin/python -m research.experiments.run_mixed_and_flux

# 6. Extended experiments: prefix sensitivity, 10-seed projected optimality gap,
#    longitudinal adaptive MAD drift analysis, & witness walkthroughs
.venv/bin/python -m research.experiments.run_extended_experiments

# 7. Recent 2025-2026 commercial benchmarks (NYC TLC 200k/1M & UK Land Registry 1.004M)
.venv/bin/python -m research.experiments.run_recent_realworld_experiments

# 8. Million-row projected/hinted V1 baselines & count-preserving boundary swap test
.venv/bin/python -m research.experiments.run_scalability_baselines
```

## 5. Run-Level Manifest Files (`research/experiments/manifests/`)
- `runs.csv` / `runs.parquet`: All 430 benchmark runs with `run_id`, `seed`, `benchmark`, `n_rows`, `workload_id`, `fault_op`, `validation_tier`, `method`, `sql_verified`, `status`, `total_time_sec`, `edit_cost`, `candidates_evaluated`, `duckdb_version`, `ortools_version`.
- `realworld_runs.csv` / `realworld_runs.parquet`: All 220 Olist & UCI Online Retail runs.
- `recent_realworld_runs.csv` / `recent_realworld_runs.parquet`, `recent_opt_gap.csv`, `recent_mixed_flux.json`, `recent_longitudinal_guards.csv`, & `recent_realworld_summary.json`: All 450 search runs (NYC TLC Oct 2025--Jan 2026 up to 1M rows; UK HM Land Registry 2025 full 1,004,363 rows), 30 10-seed optimality pairs, 20 joint multi-operator composition checks, 50 untuned 4-rule guard evaluations, 60 longitudinal transitions, and verbatim 1M-row witness walkthroughs.
- `ablation_runs.csv`: All component ablation & stronger baseline runs including `sql_prep_sec`, `solver_sec`, `verify_sec`, `n_solver_vars`, and `peak_mb`.
- `v3_optimality_gap.csv`: Exact `V3` vs. `V1` / `V2` cost comparisons across tractable small grids (`N = 16, 20, 24`).
- `rq4_assertions.csv` & `realworld_rq4.csv`: All 86 held-out supplemental assertion evaluations and trigger logs.
- `mixed_and_flux.json`: Joint multi-operator (`ds_mixed`, `olist_mixed`) and closed-loop Rule 4 (`boundary_flux`) detection metrics.
- `sensitivity_runs.csv`, `large_opt_gap.csv`, `longitudinal_guards.csv`, & `extended_experiments.json`: Prefix multiplier sweep (`1B, 2B, 4B, 8B`; 80 runs), 10-seed large-scale projected optimality gap (60 pairs / 120 runs), longitudinal month-to-month MAD drift evaluation (35 clean transitions), and Olist / UCI witness logs.
- `million_row_baselines.csv` & `scalability_baselines.json`: Projected/hinted `V1` baselines (`V1+DepProj`, `V1+DepProj+CapPrune`, `V1+DepProj+Hints`, `V2`) across 1M-row NYC TLC and 1.004M-row UK Land Registry (`40` runs), plus the count-preserving cross-month boundary swap test.
- `summary_stats.json`, `realworld_summary.json`, & `ablation_stats.json`: Aggregated statistics, 95% bootstrap CIs, effect sizes, McNemar tests, and timeout-capped sensitivity audits.
