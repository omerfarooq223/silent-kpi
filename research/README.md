# SilentKPI Experimental Codebase

Codebase for **SilentKPI: Constraint-Guided Stress Testing of BI Data-Quality Controls Under Compensating Errors**.

## Environment Setup
Requires Python 3.12 (or 3.13) via `uv`:
```bash
uv sync --python 3.12
```

## Directory Layout
- `literature/` — Prior-work comparison matrix and formal separation notes.
- `schemas/` — Deterministic in-memory DuckDB star-schema builders (`tpcds`, `tpch`, `synthetic`, `olist`, `uci_retail`, `nyc_tlc`, `uk_land_registry`).
- `workloads/` — KPI SQL templates, decision rules, reconciliations, and multi-tier validation predicates.
- `faults/` — Operational ETL fault grammar $E(D)$ (`reassign_store`, `date_shift`, `dup_omit`, `scd_version_split`) and edit cost model.
- `verifier/` — Mandatory DuckDB SQL witness verifier (`duckdb_verifier.py`) and unit tests.
- `baselines/` — `V0` (random, stratified, targeted), `V1` (generic OR-Tools CP-SAT and Z3 SMT), and `V3` (exact small-instance oracle).
- `method/` — `V2` structure-aware search (`v2_structure_aware.py`) and RQ4 supplemental assertion synthesizer (`assertion_synthesis.py`).
- `experiments/` — Reproducible benchmark runners, summary formatters, and manifests (`CSV`/`Parquet`).

## Running Verification & Full Benchmark
```bash
.venv/bin/pytest -q research/verifier/test_verifier_unit.py research/experiments/test_g2_prototype.py research/experiments/test_g3_comparison.py research/experiments/test_g3_matrix.py research/experiments/test_extensions_smoke.py research/method/test_v2_diversity.py research/experiments/test_realworld_smoke.py
.venv/bin/python -m research.experiments.run_benchmark
.venv/bin/python -m research.experiments.run_extensions_benchmark
.venv/bin/python -m research.experiments.run_realworld_benchmark
.venv/bin/python -m research.experiments.run_ablation_experiments
.venv/bin/python -m research.experiments.run_mixed_and_flux
.venv/bin/python -m research.experiments.run_extended_experiments
.venv/bin/python -m research.experiments.run_recent_realworld_experiments
.venv/bin/python -m research.experiments.run_scalability_baselines
```

All generated DuckDB databases run strictly in-memory (`:memory:`) so no multi-GB intermediate database files accumulate on disk. Compact run-level manifests are persisted in `research/experiments/manifests/`.
