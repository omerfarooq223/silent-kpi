# SilentKPI

**Constraint-Guided Stress Testing of BI Data-Quality Controls Under Compensating Errors**

SilentKPI is a reproducible research framework that stress-tests business-intelligence (BI) data-quality controls against low-cost, compensating ETL faults—mutations that pass schema/row-count validation rules (`V(D')`) and preserve higher-level financial reconciliations (`H(D')`) within tolerance $\eta$, yet flip downstream KPI decisions (`f(Q(D')) != f(Q(D))`).

Every candidate counterexample is verified by full SQL re-execution in an in-memory DuckDB oracle (`:memory:`).

## Repository Structure

```text
.
├── REPRODUCIBILITY.md     # Dataset download, test, and manifest regeneration guide
├── pyproject.toml         # Project metadata & dependencies (Python 3.12+)
├── uv.lock                # Locked dependency graph
└── research/
    ├── literature/        # Prior-work comparison matrix & collision notes
    ├── schemas/           # In-memory DuckDB star-schema builders
    ├── workloads/         # KPI SQL templates, decision rules, reconciliations, validation suites
    ├── faults/            # Operational ETL fault grammar E(D) and cost model
    ├── verifier/          # Mandatory DuckDB SQL witness verifier & unit tests
    ├── baselines/         # V0 (random/stratified/targeted), Greedy-Conserv, V1 (CP-SAT/Z3), V3 (exact)
    ├── method/            # V2 structure-aware search & RQ4 supplemental assertion synthesis
    └── experiments/       # Benchmark runners, summary scripts, and CSV/Parquet/JSON manifests
```

## Quickstart

### 1. Environment Setup

Requires Python 3.12 (or 3.13) managed via [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync --python 3.12
```

### 2. Run the Test Suite

```bash
.venv/bin/pytest -q \
  research/verifier/test_verifier_unit.py \
  research/experiments/test_g2_prototype.py \
  research/experiments/test_g3_comparison.py \
  research/experiments/test_g3_matrix.py \
  research/experiments/test_extensions_smoke.py \
  research/method/test_v2_diversity.py \
  research/experiments/test_realworld_smoke.py
```

### 3. Datasets & Full Benchmark Reproduction

Public commercial datasets (Olist Brazilian E-Commerce, UCI Online Retail, NYC TLC Yellow Taxi, UK HM Land Registry Price Paid) are excluded from git (`research/data/`) due to file size. See [REPRODUCIBILITY.md](REPRODUCIBILITY.md) for the exact `curl` commands to download them and regenerate all manifests in `research/experiments/manifests/`.
