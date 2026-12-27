# Reproducibility Artifact & Experimental Manifest Guide

This document describes the complete, self-contained artifact for:
**Constraint-Guided Stress Testing of BI Data-Quality Controls Under Compensating Errors**.

## 1. Environment & Software Stack
- **Reference Hardware / OS:** Apple M2 (8 GB unified RAM, macOS / Darwin arm64), one CP-SAT worker (`num_workers = 1`). The warehouse builder sets DuckDB to four threads for SQL execution.
- **Python Environment (`uv`):** Python `3.12.13` (`pyproject.toml`, `uv.lock`).
- **Pinned Core Packages:** `duckdb==2.0.1`, `ortools==9.15.6755`, `z3-solver>=4.13.0`, `scipy>=1.14.0`, `numpy>=2.0.0`, `pandas>=2.2.0`, `pyarrow>=18.0.0`, `pytest>=8.3.0`.

```bash
uv sync --python 3.12
```

## 2. Dataset Preparation & Cleaning Predicates
All warehouses run strictly in-memory inside DuckDB (`:memory:`) via [research/schemas/warehouse.py](research/schemas/warehouse.py):
1. **TPC-DS & TPC-H:** Built deterministically via DuckDB's `dsdgen` (`sf=1.0`, contiguous reporting windows) and `dbgen` (`sf=0.05` in the main benchmark runner, `25` nations/stores) extensions.
2. **Olist Brazilian E-Commerce** (`research/data/olist/`): Joins `olist_order_items_dataset.csv`, `olist_orders_dataset.csv`, `olist_sellers_dataset.csv`, `olist_products_dataset.csv`, and `product_category_name_translation.csv`. Filters strictly to `o.order_status = 'delivered'`, valid non-null purchase timestamps, and integer `ROUND(price * 100) >= 1`, yielding `110,197` clean items across `22` seller states (`DimStore`, mapped to `5` IBGE macro-regions) and `74` English categories (`DimProduct`).
3. **UCI Online Retail** (`research/data/uci_retail/online-retail-dataset.csv`): Parses `%m/%d/%Y %H:%M` invoice timestamps; excludes cancellations, non-positive quantities/unit prices (`Quantity > 0 AND UnitPrice > 0`), null countries, and sub-penny items (`ROUND(Quantity * UnitPrice * 100) >= 1`), yielding `530,100` clean positive line items across `38` countries (`DimStore`).
4. **NYC TLC Yellow Taxi Financial Ledger (Oct 2025--Jan 2026)** (`research/data/nyc_tlc/yellow_tripdata_2025-{10,11,12}.parquet`, yellow_tripdata_2026-01.parquet, `taxi_zone_lookup.csv`): Official City of New York Parquet trip records joined to the taxi-zone lookup. The store dimension groups pickup zones by borough, and the product dimension records vendor, rate and payment classes. Trips are filtered to positive settlements (`ROUND(total_amount * 100) >= 1`) in `2025-10-01`..`2026-01-31` and sampled by a seeded hash at 200,000 and 1,000,000 rows. The December ranking KPI on the million-row sample returns 249 pickup zones.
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
- **Mandatory DuckDB Oracle:** [research/verifier/duckdb_verifier.py](research/verifier/duckdb_verifier.py) checks the edit grammar and budget, applies the edits in a scratch schema, reruns the validation and decision queries, and requires a decision flip. The fault grammar preserves the fact row count. The balancing and strong-subgroup tiers also enforce the enabled reconciliation checks, including exact reporting-window row counts. The schema-only tier records the global revenue difference for diagnostics.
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


### Replaying saved witnesses

After downloading the public data described above, run the replay check from
the repository root. It uses the archived row edits without running a search.

```bash
uv run python -m research.experiments.recheck_saved_witnesses
```

The expected results are in [saved_witness_recheck.json](research/experiments/manifests/saved_witness_recheck.json).
The paired benchmark manifests retain outcomes and timings for the original
runs. They do not contain per-run edit lists.

### Reviewer reruns

Run the separate worker-count check and the historical search suites from the
repository root after preparing the source datasets.

```bash
uv run python -m research.experiments.run_reviewer_replays \
  workers prefix_order mixed_and_flux extended ablation_and_exact million_row \
  benchmark benchmark_extensions retail recent
```

The worker-count check uses the same workload, seed, budget and DuckDB thread
count for the one- and eight-worker full-window runs. Its results are kept
separately in `reviewer_worker_probe.json`. The historical suites run
sequentially and retain their original solver settings and workload seeds.
Their per-call records are in `research/experiments/manifests/reviewer_replays/`.
Each record identifies the warehouse, workload, fault grammar, solver options,
search outcome and any edit list accepted by DuckDB. The runner resumes an
interrupted suite from its last recorded call and skips completed suites.
The archives are new search runs and leave the original timing and outcome
manifests in place.

After the suites finish, audit coverage and the recorded verification results.

```bash
uv run python -m research.experiments.summarize_reviewer_replays
```

### Reconciliation granularity

With the benchmark and retail replay records available, run:

```bash
uv run python -m research.experiments.run_reconciliation_granularity
```

The experiment repeats six monthly-revenue workloads at four cumulative levels
of exact reconciliation. Each level uses the same workload snapshots, edit
budgets and five seeds. The runner uses one DuckDB thread and one CP-SAT worker
with an eight-second budget. The
[granularity manifest](research/experiments/manifests/reconciliation_granularity.json)
records the configuration, outcome, elapsed time and DuckDB-verified edits for
every run.

### Supporting tables and SQL

The [full experimental tables](research/experiments/supporting_material/tables.md)
include the workload inventory, detailed comparison tables, ablation and
sensitivity results, and guard outcomes. The
[SQL catalog](research/experiments/supporting_material/queries.sql) contains the
representative KPI and reconciliation checks and the extended templates. Bind
the workload parameters and prepare the DuckDB schemas before running queries
from the catalog.

### Comparing prefix order

Run the paired ranked-versus-shuffled comparison from the repository root.

\`\`\`bash
uv run python -m research.experiments.run_random_prefix_ablation
\`\`\`

This uses the existing component-ablation workloads and the current verifier.
Both arms use one DuckDB thread, one CP-SAT worker and an eight-second budget.
The shuffled arm permutes the same candidate list using the paired solver seed.
For replay with omission, both arms keep the list created by matching and
padding. The full-projection attempt uses the same rows in the same order.
The runner checks that the planned prefix sizes and projected row counts match
within pairs. It writes the run-level CSV and summary JSON to
\`research/experiments/manifests/\`. Re-running it replaces those two outputs with
the newly measured timings.

## ACI revision checks

The archived performance manifests describe the original solver. Use [commit `bb8c015`](https://github.com/omerfarooq223/silent-kpi/tree/bb8c015ba42f0069a3136eae5377cd4f3a34df13) to rerun those timing comparisons. The published ACI revision records are:

- [Exhaustive small-instance audit](research/experiments/manifests/aci_small_witness_audit.json).
- [Held-out release-control comparison](research/experiments/manifests/aci_heldout_controls.json) and its [protocol](research/experiments/aci_heldout_protocol.md).
- [Authorized-posting follow-up](research/experiments/manifests/aci_authorized_posting.json) and its [protocol](research/experiments/aci_authorized_posting_protocol.md).

After installing the pinned dependencies with `uv sync --locked`, check the revised single-operator V2, its DuckDB verifier and the held-out controls with:

```sh
uv run --no-sync python -m research.experiments.run_small_witness_audit --output /tmp/aci-small-audit.json
uv run --no-sync python -m research.experiments.recheck_saved_witnesses
uv run --no-sync python -m research.experiments.run_aci_heldout_controls --output /tmp/aci-heldout-controls.json
```

The held-out runner reads February through September 2026 `yellow_tripdata_2026-MM.parquet` and `pp-2026.csv` from `research/data/heldout_controls/`. Use the [NYC TLC trip records](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page) and the [Land Registry yearly CSV](https://www.gov.uk/government/statistical-data-sets/price-paid-data-yearly-file). The Land Registry file is updated by the provider, so verify every input against the SHA-256 values in the held-out manifest. See [the study protocol](research/experiments/aci_heldout_protocol.md) for the sample, controls, deadlines, and interpretation. Contains HM Land Registry data © Crown copyright and database right 2021. This data is licensed under the Open Government Licence v3.0.

### Authorized posting corrections

The [follow-up protocol](research/experiments/aci_authorized_posting_protocol.md) compares the frozen reference with a reference adjusted by a trusted, release-scoped approval list. Place the official `pp-2024.csv` and October 2026 `yellow_tripdata_2026-10.parquet` in `research/data/authorized_controls/`. The runner also reads the September 2026 taxi file from the prior study as context for the October window. The follow-up manifest records all input hashes, individual search outcomes, and guard signals.

```sh
uv run --no-sync python -m research.experiments.run_aci_authorized_posting --output /tmp/aci-authorized-posting.json
uv run --no-sync python -m pytest -q research/method/test_approved_posting_control.py
```
