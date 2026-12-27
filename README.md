# SilentKPI

**Constraint-Guided Stress Testing of BI Data-Quality Controls Under Compensating Errors**

SilentKPI is an experimental framework for stress-testing business-intelligence (BI) data-quality controls against low-cost, compensating ETL faults. Given a clean star-schema warehouse $D$, a SQL KPI workload $Q$, a downstream decision rule $f(Q(D))$, reconciliation invariants $H(D)$, and validation checks $V(D)$, SilentKPI searches for low-cost edit sets that transform $D$ into $D'$ such that:

1. **Validation rules pass:** $V(D') = \text{PASS}$ (schema, null/domain checks, row-count conservation $|F'| = |F|$).
2. **Higher-level reconciliations hold:** Enabled monetary totals agree within tolerance, and enabled reconciliation counts agree exactly.
3. **Downstream KPI decisions flip:** $f(Q(D')) \neq f(Q(D))$ (e.g., top-ranked store/category changes or threshold crossings invert).
4. **Edit cost stays within budget:** $c(D, D') \le B$.

Every candidate counterexample is verified by full SQL re-execution in an isolated, in-memory DuckDB oracle (`:memory:`). Solver feasibility alone never counts as a valid witness.

---

## How It Works

1. **Warehouse & Workload Setup (`research/schemas/`, `research/workloads/`):**
   Builds an in-memory DuckDB star schema (`FactSales`, `DimStore`, `DimDate`, `DimProduct`, and optional `DimStoreSCD2`) and evaluates baseline KPI queries, decision rules, and reconciliation totals.
2. **Fault Grammar (`research/faults/grammar.py`):**
   Models realistic ETL bugs:
   - `reassign_store` (cost 1): misroutes a fact row to another store.
   - `date_shift` (cost 1): shifts a transaction date within the allowed window and configured day limit (three days by default).
   - `dup_omit` (cost 2): duplicates one row while omitting another to preserve $|F'| = |F|$.
   - `scd_version_split` (cost 1): resolves an SCD Type 2 foreign key to an alternate valid tier version of the same store.
3. **Constraint-Guided Search (`research/baselines/`, `research/method/`):**
   Compares randomized/targeted mutation (`V0`), conservation-aware greedy search (`Greedy-Conserv`), monolithic CP-SAT/Z3 encodings (`V1`), an exact iterative-deepening oracle (`V3`) for small grids, and our structure-aware search (`V2`) combining dependency projection, capacity pruning, and margin-ranked CP-SAT.
4. **DuckDB SQL Oracle (`research/verifier/duckdb_verifier.py`):**
   Applies candidate edits in DuckDB and re-executes $V(D')$, $H(D')$, $Q(D')$, and $f(Q(D'))$ to confirm every witness end-to-end.

---

## Supported Workloads & Datasets

### SQL KPI Templates (`research/workloads/specs.py`)
- `store_rev`, `store_cat_rev`, `store_cnt`: Store revenue, store-by-category revenue, and store transaction counts.
- `period_delta`: Period-over-period revenue delta comparisons.
- `store_avg_ticket`: Average order value / ticket size per store.
- `having_filtered_rev`: Filtered `HAVING` aggregations.
- `window_rolling_rank`: Window-function rolling rankings.
- `scd_tier_rev`: SCD Type 2 tier-level revenue aggregations.

### Benchmarks & Datasets (`research/schemas/warehouse.py`)
- **Synthetic & Standard Benchmarks:** DuckDB `dsdgen` (TPC-DS, `sf=1.0`) and `dbgen` (TPC-H, `sf=0.05` in the main benchmark runner), plus controlled synthetic star schemas.
- **Public datasets (downloaded separately into `research/data/`):**
  - **Olist Brazilian E-Commerce:** 110,197 delivered order items across 22 seller states and 74 categories.
  - **UCI Online Retail:** 530,100 positive line items across 38 countries.
  - **NYC TLC Yellow Taxi (Oct 2025–Jan 2026):** Official Parquet trip records joined to the taxi-zone lookup and sampled at 200,000 and 1,000,000 rows.
  - **UK HM Land Registry Price Paid (2025):** 1,004,363 property transactions across 113 counties.

---

## Experiments in v1.0.2

[v1.0.2](https://github.com/omerfarooq223/silent-kpi/releases/tag/v1.0.2) contains the revised single-operator ranked-prefix search, the corrected SQL verifier and workload model, and the approval-aware posting control.

| Experiment | Saved results |
|---|---|
| [Exhaustive small-instance audit](research/experiments/manifests/aci_small_witness_audit.json) | 3,269 legal assignments across 276 workload–operator combinations. Full and projected searches agreed with exhaustive DuckDB verification on witness existence and minimum edit cost when a witness existed. |
| [Held-out release-control comparison](research/experiments/manifests/aci_heldout_controls.json) · [protocol](research/experiments/aci_heldout_protocol.md) | Adding a store-month value check increased detections from 197/240 to 240/240. Both controls flagged 80/240 benign cases. |
| [Authorized-posting follow-up](research/experiments/manifests/aci_authorized_posting.json) · [protocol](research/experiments/aci_authorized_posting_protocol.md) | Compared with the frozen reference, the approval-aware control increased detections from 404/405 to 405/405 and reduced benign alerts from 64/207 to 0/207. The release cases and approvals were simulated. |

[Reproduction instructions](REPRODUCIBILITY.md#aci-revision-checks) give the runner commands, required input files, and audit procedures. The archived timing results used the [historical implementation](https://github.com/omerfarooq223/silent-kpi/tree/bb8c015ba42f0069a3136eae5377cd4f3a34df13).

---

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
    ├── method/            # Ranked-prefix search, supplemental guards, and approval-aware checks
    └── experiments/       # Benchmark runners, summary scripts, and CSV/Parquet/JSON manifests
```

---

## Quickstart

### 1. Environment Setup

Requires Python 3.12 (or 3.13) managed via [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync --locked --python 3.12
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
  research/method/test_approved_posting_control.py \
  research/experiments/test_realworld_smoke.py
```

### 3. Run Benchmarks & Reproduce Manifests

All DuckDB databases run strictly in-memory (`:memory:`), and compact run-level results are saved under `research/experiments/manifests/`. See [REPRODUCIBILITY.md](REPRODUCIBILITY.md) for dataset download `curl` commands and the full sequence of experiment runner scripts.
