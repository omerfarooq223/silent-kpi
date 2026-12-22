"""V0 baselines: uniform random, stratified, and naive boundary-targeted mutations."""

from __future__ import annotations

from dataclasses import dataclass
import random
import time
import duckdb

from research.faults.grammar import EditOp, FaultGrammar
from research.verifier.duckdb_verifier import (
    VerificationResult,
    _setup_clean_baseline_tables,
    verify_edits_duckdb,
)
from research.workloads.specs import WorkloadSpec, eval_kpi_sql


@dataclass
class SearchOutcome:
    method: str
    found: bool
    edits: list[EditOp]
    verification: VerificationResult | None
    time_to_first_sec: float | None
    total_time_sec: float
    candidates_evaluated: int
    status: str  # "WITNESS_FOUND", "TIMEOUT", "BUDGET_EXHAUSTED", "NO_WITNESS_FOUND", "INFEASIBLE"


def _fetch_candidate_pool(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
) -> dict:
    """Extract clean rows and valid domain targets from DuckDB."""
    stores = [
        (int(r[0]), str(r[1]), str(r[2]))
        for r in con.execute("SELECT store_key, store_id, region FROM DimStore ORDER BY store_key").fetchall()
    ]
    dates = [
        (int(r[0]), r[1], int(r[2]))
        for r in con.execute("SELECT date_key, full_date, calendar_month FROM DimDate ORDER BY date_key").fetchall()
    ]
    scd_versions = [
        (int(r[0]), str(r[1]), str(r[2]))
        for r in con.execute("SELECT version_key, store_id, tier FROM DimStoreSCD2 ORDER BY version_key").fetchall()
    ]
    rows = con.execute("""
        SELECT f.row_id, f.store_key, s.store_id, s.region, f.date_key, d.full_date, d.calendar_month,
               f.product_key, p.category, f.sales_cents, f.store_version_key, scd.tier
        FROM FactSales f
        JOIN DimStore s ON f.store_key = s.store_key
        JOIN DimStoreSCD2 scd ON f.store_version_key = scd.version_key
        JOIN DimDate d ON f.date_key = d.date_key
        JOIN DimProduct p ON f.product_key = p.product_key
        WHERE f.date_key BETWEEN ? AND ?
        ORDER BY f.row_id;
    """, [wl.window_start_date_key, wl.window_end_date_key]).fetchall()

    return {"stores": stores, "dates": dates, "scd_versions": scd_versions, "rows": rows}


def run_v0_baseline(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    variant: str = "v0_random",  # "v0_random", "v0_stratified", "v0_targeted"
    seed: int = 42,
    time_budget_sec: float = 10.0,
    max_candidates: int = 200,
) -> SearchOutcome:
    t0 = time.perf_counter()
    rng = random.Random(seed)
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean = base_cache[0]
    pool = _fetch_candidate_pool(con, wl, grammar)
    rows = pool["rows"]
    stores = pool["stores"]
    dates = pool["dates"]
    scd_by_store: dict[str, list[int]] = {}
    for vk, sid, _ in pool["scd_versions"]:
        scd_by_store.setdefault(sid, []).append(vk)

    if not rows:
        return SearchOutcome(variant, False, [], None, None, time.perf_counter() - t0, 0, "INFEASIBLE")

    # Pre-index valid date shifts within grammar window
    date_neighbors: dict[int, list[int]] = {}
    for dk1, d1, _ in dates:
        if wl.window_start_date_key <= dk1 <= wl.window_end_date_key:
            nbrs = [
                dk2 for dk2, d2, _ in dates
                if dk2 != dk1
                and wl.window_start_date_key <= dk2 <= wl.window_end_date_key
                and abs((d2 - d1).days) <= grammar.max_date_shift_days
            ]
            if nbrs:
                date_neighbors[dk1] = nbrs

    # Pre-group rows by store_id (or scd_tier) and calendar_month for targeted/stratified sampling
    if wl.query_template == "scd_tier_rev":
        target_rows = [r for r in rows if wl.target_group and r[11] == wl.target_group and r[6] == wl.target_month and len(scd_by_store.get(str(r[2]), [])) > 1]
    elif wl.query_template == "window_rolling_rank":
        active_m = {wl.target_month} | ({wl.prev_month} if wl.prev_month is not None else set())
        target_rows = [r for r in rows if wl.target_group and r[2] == wl.target_group and r[6] in active_m]
    else:
        target_rows = [r for r in rows if wl.target_group and r[2] == wl.target_group.split("|")[0] and r[6] == wl.target_month]
    if wl.prev_month is not None:
        prev_rows = [r for r in rows if wl.target_group and r[2] == wl.target_group.split("|")[0] and r[6] == wl.prev_month]
    else:
        prev_rows = []
    target_ids = {r[0] for r in target_rows}
    other_rows = [r for r in rows if r[0] not in target_ids]

    # Amount index for dup_omit heuristic pairing
    by_amt: dict[int, list[tuple]] = {}
    for r in rows:
        by_amt.setdefault(int(r[9]), []).append(r)

    eval_count = 0
    best_ver: VerificationResult | None = None
    best_edits: list[EditOp] = []
    first_time: float | None = None

    # Pre-sort target rows descending by sales_cents for targeted heuristic
    target_rows_desc = sorted(target_rows, key=lambda r: r[9], reverse=True)

    for attempt in range(max_candidates):
        if time.perf_counter() - t0 >= time_budget_sec:
            status = "WITNESS_FOUND" if best_ver else "TIMEOUT"
            return SearchOutcome(variant, best_ver is not None, best_edits, best_ver, first_time, time.perf_counter() - t0, eval_count, status)

        op_type = rng.choice(grammar.allowed_ops)
        k_ops = rng.randint(1, min(grammar.max_edit_cost, 6)) if variant != "v0_targeted" else min(grammar.max_edit_cost, max(1, (attempt % min(grammar.max_edit_cost, 10)) + 1))

        edits: list[EditOp] = []
        used: set[int] = set()

        if op_type == "reassign_store":
            cand_pool = target_rows_desc[: max(10, len(target_rows_desc))] if (variant == "v0_targeted" and target_rows_desc) else (
                target_rows if (variant == "v0_stratified" and target_rows and rng.random() < 0.7) else rows
            )
            for idx in range(k_ops):
                if variant == "v0_targeted" and idx < len(cand_pool):
                    r = cand_pool[idx] if attempt % 2 == 0 else rng.choice(cand_pool[: min(len(cand_pool), 15)])
                else:
                    r = rng.choice(cand_pool)
                if r[0] in used:
                    continue
                valid_stores = [
                    sk for sk, sid, reg in stores
                    if sk != r[1] and (not grammar.same_region_only or reg == r[3])
                ]
                if not valid_stores:
                    continue
                new_sk = rng.choice(valid_stores)
                used.add(r[0])
                edits.append(EditOp("reassign_store", int(r[0]), new_store_key=new_sk))

        elif op_type == "date_shift":
            shiftable = [r for r in (target_rows if variant in ("v0_targeted", "v0_stratified") and target_rows else rows) if r[4] in date_neighbors]
            if not shiftable:
                shiftable = [r for r in rows if r[4] in date_neighbors]
            if not shiftable:
                continue
            for _ in range(k_ops):
                r = rng.choice(shiftable)
                if r[0] in used:
                    continue
                nbrs = date_neighbors.get(r[4], [])
                if not nbrs:
                    continue
                # For targeted, prefer cross-month shift if available
                cross = [dk for dk in nbrs if any(d[0] == dk and d[2] != r[6] for d in dates)]
                new_dk = rng.choice(cross) if (variant == "v0_targeted" and cross) else rng.choice(nbrs)
                used.add(r[0])
                edits.append(EditOp("date_shift", int(r[0]), new_date_key=new_dk))

        elif op_type == "dup_omit":
            max_pairs = max(1, k_ops // 2)
            omit_pool = target_rows if (variant in ("v0_targeted", "v0_stratified") and target_rows) else rows
            dup_pool = other_rows if (variant in ("v0_targeted", "v0_stratified") and other_rows) else rows
            for _ in range(max_pairs):
                if not omit_pool or not dup_pool:
                    break
                r_omit = rng.choice(omit_pool)
                if r_omit[0] in used:
                    continue
                if variant == "v0_targeted":
                    # Try exact amount match from dup_pool
                    matches = [x for x in by_amt.get(int(r_omit[9]), []) if x[0] != r_omit[0] and x[0] not in used and x[2] != r_omit[2]]
                    r_dup = rng.choice(matches) if matches else rng.choice(dup_pool)
                else:
                    r_dup = rng.choice(dup_pool)
                if r_dup[0] == r_omit[0] or r_dup[0] in used:
                    continue
                used.add(r_omit[0])
                used.add(r_dup[0])
                edits.append(EditOp("dup_omit", int(r_dup[0]), omit_row_id=int(r_omit[0])))

        elif op_type == "scd_version_split":
            multi_rows = [r for r in (target_rows_desc if variant == "v0_targeted" and target_rows_desc else rows) if len(scd_by_store.get(str(r[2]), [])) > 1]
            if not multi_rows:
                continue
            for idx in range(k_ops):
                r = multi_rows[idx % len(multi_rows)] if (variant == "v0_targeted" and attempt % 2 == 0) else rng.choice(multi_rows)
                if r[0] in used:
                    continue
                alt_vks = [vk for vk in scd_by_store[str(r[2])] if vk != int(r[10])]
                if not alt_vks:
                    continue
                used.add(r[0])
                edits.append(EditOp("scd_version_split", int(r[0]), new_version_key=rng.choice(alt_vks)))

        if not edits:
            continue

        eval_count += 1
        ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
        if ver.valid:
            if first_time is None:
                first_time = time.perf_counter() - t0
            if best_ver is None or ver.edit_cost < best_ver.edit_cost:
                best_ver = ver
                best_edits = edits
            if variant != "v0_targeted" or best_ver.edit_cost <= 2:
                return SearchOutcome(variant, True, best_edits, best_ver, first_time, time.perf_counter() - t0, eval_count, "WITNESS_FOUND")

    status = "WITNESS_FOUND" if best_ver else "BUDGET_EXHAUSTED"
    return SearchOutcome(variant, best_ver is not None, best_edits, best_ver, first_time, time.perf_counter() - t0, eval_count, status)
