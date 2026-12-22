"""V1 generic constraint-solver baselines (OR-Tools CP-SAT and Z3 SMT).

V1 encodes all rows in the reporting window directly as uniform decision
variables, enforces all validation, conservation, and decision-flip constraints,
and relies strictly on the generic solver without structure-aware flow
decomposition or decision-margin variable pruning.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
import duckdb
from ortools.sat.python import cp_model
import z3

from research.baselines.v0_mutations import SearchOutcome
from research.faults.grammar import EditOp, FaultGrammar
from research.verifier.duckdb_verifier import (
    _setup_clean_baseline_tables,
    verify_edits_duckdb,
)
from research.workloads.specs import WorkloadSpec


def _load_solver_rows(con: duckdb.DuckDBPyConnection, wl: WorkloadSpec) -> tuple[list[tuple], list[tuple], list[tuple], list[tuple]]:
    stores = [
        (int(r[0]), str(r[1]), str(r[2]))
        for r in con.execute("SELECT store_key, store_id, region FROM DimStore ORDER BY store_key").fetchall()
    ]
    dates = [
        (int(r[0]), r[1], int(r[2]))
        for r in con.execute(
            "SELECT date_key, full_date, calendar_month FROM DimDate WHERE date_key BETWEEN ? AND ? ORDER BY date_key",
            [wl.window_start_date_key, wl.window_end_date_key],
        ).fetchall()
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
    return stores, dates, scd_versions, rows


def run_v1_cpsat(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    seed: int = 42,
    time_budget_sec: float = 10.0,
    metrics_out: dict | None = None,
    *,
    num_workers: int = 1,
) -> SearchOutcome:
    """Generic OR-Tools CP-SAT encoding over full window rows."""
    t0 = time.perf_counter()
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean, dec_clean, h_clean = base_cache
    stores, dates, scd_versions, rows = _load_solver_rows(con, wl)
    t_prep_end = time.perf_counter()
    if metrics_out is not None:
        metrics_out["sql_prep_sec"] = t_prep_end - t0
        metrics_out["solver_sec"] = 0.0
        metrics_out["verify_sec"] = 0.0
        metrics_out["n_solver_vars"] = 0

    if not rows or len(grammar.allowed_ops) != 1:
        # Support single primary fault op cleanly; multi-op dispatch uses first or iterates
        pass

    build_start = time.perf_counter()
    op_type = grammar.allowed_ops[0]
    model = cp_model.CpModel()

    store_keys = [s[0] for s in stores]
    store_id_by_key = {s[0]: s[1] for s in stores}
    store_reg_by_key = {s[0]: s[2] for s in stores}
    store_idx = {sk: i for i, sk in enumerate(store_keys)}

    date_keys = [d[0] for d in dates]
    date_obj_by_key = {d[0]: d[1] for d in dates}
    date_month_by_key = {d[0]: d[2] for d in dates}
    scd_by_store: dict[str, list[tuple[int, str]]] = {}
    for vk, sid, tier in scd_versions:
        scd_by_store.setdefault(sid, []).append((vk, tier))

    n_rows = len(rows)
    if n_rows == 0:
        return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "NO_WITNESS_FOUND")

    # Helper: map KPI group label -> linear expression over mutated rows
    # Group keys: store_id (for store_rev/store_cnt/period_delta/store_avg_ticket) or "store_id|category"
    group_terms: dict[str, list] = {}
    group_cnt_terms: dict[str, list] = {}
    all_groups: set[str] = set(kpi_clean.keys())
    for sk, sid, _ in stores:
        if wl.query_template != "store_cat_rev":
            all_groups.add(sid)

    cost_terms = []
    cat_sum_terms: dict[str, list] = {}
    global_sum_terms = []
    global_cnt_terms = []

    if op_type == "reassign_store":
        # Generic full-row assignment variables x[r, s] in {0, 1}
        x = {}
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            orig_sk = int(row[1])
            orig_reg = str(row[3])
            amt = int(row[9])
            cat = str(row[8])
            c_month = int(row[6])

            allowed_s = [
                sk for sk in store_keys
                if not grammar.same_region_only or store_reg_by_key[sk] == orig_reg
            ]
            vars_r = []
            for sk in allowed_s:
                v = model.NewBoolVar(f"x_{r_i}_{sk}")
                x[(r_i, sk)] = v
                vars_r.append(v)
                if sk != orig_sk:
                    cost_terms.append(v)

                sid = store_id_by_key[sk]
                if wl.query_template == "store_cat_rev":
                    grp = f"{sid}|{cat}"
                    all_groups.add(grp)
                    if c_month == wl.target_month:
                        group_terms.setdefault(grp, []).append(amt * v)
                elif wl.query_template == "store_cnt":
                    if c_month == wl.target_month:
                        group_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "period_delta":
                    if c_month == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                    elif wl.prev_month is not None and c_month == wl.prev_month:
                        group_terms.setdefault(sid, []).append(-amt * v)
                elif wl.query_template == "store_avg_ticket":
                    if c_month == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                        group_cnt_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "having_filtered_rev":
                    if c_month == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                        group_cnt_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "window_rolling_rank":
                    if c_month == wl.target_month or (wl.prev_month is not None and c_month == wl.prev_month):
                        group_terms.setdefault(sid, []).append(amt * v)
                elif wl.query_template == "scd_tier_rev":
                    if c_month == wl.target_month:
                        group_terms.setdefault(str(row[11]), []).append(amt * v)
                else:  # store_rev
                    if c_month == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)

                cat_sum_terms.setdefault(cat, []).append(amt * v)
                global_sum_terms.append(amt * v)
                global_cnt_terms.append(v)
            model.Add(sum(vars_r) == 1)

    elif op_type == "date_shift":
        # Generic full-row date assignment variables y[r, dk] in {0, 1}
        y = {}
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            orig_dk = int(row[4])
            d1 = date_obj_by_key[orig_dk]
            sid = str(row[2])
            cat = str(row[8])
            amt = int(row[9])

            allowed_d = [
                dk for dk in date_keys
                if abs((date_obj_by_key[dk] - d1).days) <= grammar.max_date_shift_days
            ]
            vars_r = []
            for dk in allowed_d:
                v = model.NewBoolVar(f"y_{r_i}_{dk}")
                y[(r_i, dk)] = v
                vars_r.append(v)
                if dk != orig_dk:
                    cost_terms.append(v)
                m = date_month_by_key[dk]
                if wl.query_template == "store_cat_rev":
                    grp = f"{sid}|{cat}"
                    all_groups.add(grp)
                    if m == wl.target_month:
                        group_terms.setdefault(grp, []).append(amt * v)
                elif wl.query_template == "store_cnt":
                    if m == wl.target_month:
                        group_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "period_delta":
                    if m == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                    elif wl.prev_month is not None and m == wl.prev_month:
                        group_terms.setdefault(sid, []).append(-amt * v)
                elif wl.query_template == "store_avg_ticket":
                    if m == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                        group_cnt_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "having_filtered_rev":
                    if m == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                        group_cnt_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "window_rolling_rank":
                    if m == wl.target_month or (wl.prev_month is not None and m == wl.prev_month):
                        group_terms.setdefault(sid, []).append(amt * v)
                elif wl.query_template == "scd_tier_rev":
                    if m == wl.target_month:
                        group_terms.setdefault(str(row[11]), []).append(amt * v)
                else:
                    if m == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                cat_sum_terms.setdefault(cat, []).append(amt * v)
                global_sum_terms.append(amt * v)
                global_cnt_terms.append(v)
            model.Add(sum(vars_r) == 1)

    elif op_type == "dup_omit":
        # Generic multiplicity mult[r] in {0, 1, 2} with dup[r], omit[r] indicators
        dup_v, omit_v = {}, {}
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            sid = str(row[2])
            cat = str(row[8])
            c_month = int(row[6])
            amt = int(row[9])
            d_var = model.NewBoolVar(f"dup_{r_i}")
            o_var = model.NewBoolVar(f"omit_{r_i}")
            model.Add(d_var + o_var <= 1)
            mult = 1 + d_var - o_var
            dup_v[r_i] = d_var
            omit_v[r_i] = o_var
            cost_terms.append(d_var)
            cost_terms.append(o_var)

            if wl.query_template == "store_cat_rev":
                grp = f"{sid}|{cat}"
                all_groups.add(grp)
                if c_month == wl.target_month:
                    group_terms.setdefault(grp, []).append(amt * mult)
            elif wl.query_template == "store_cnt":
                if c_month == wl.target_month:
                    group_terms.setdefault(sid, []).append(mult)
            elif wl.query_template == "period_delta":
                if c_month == wl.target_month:
                    group_terms.setdefault(sid, []).append(amt * mult)
                elif wl.prev_month is not None and c_month == wl.prev_month:
                    group_terms.setdefault(sid, []).append(-amt * mult)
            elif wl.query_template == "store_avg_ticket":
                if c_month == wl.target_month:
                    group_terms.setdefault(sid, []).append(amt * mult)
                    group_cnt_terms.setdefault(sid, []).append(mult)
            elif wl.query_template == "having_filtered_rev":
                if c_month == wl.target_month:
                    group_terms.setdefault(sid, []).append(amt * mult)
                    group_cnt_terms.setdefault(sid, []).append(mult)
            elif wl.query_template == "window_rolling_rank":
                if c_month == wl.target_month or (wl.prev_month is not None and c_month == wl.prev_month):
                    group_terms.setdefault(sid, []).append(amt * mult)
            elif wl.query_template == "scd_tier_rev":
                if c_month == wl.target_month:
                    group_terms.setdefault(str(row[11]), []).append(amt * mult)
            else:
                if c_month == wl.target_month:
                    group_terms.setdefault(sid, []).append(amt * mult)

            cat_sum_terms.setdefault(cat, []).append(amt * mult)
            global_sum_terms.append(amt * mult)
            global_cnt_terms.append(mult)

        model.Add(sum(dup_v.values()) == sum(omit_v.values()))

    elif op_type == "scd_version_split":
        z = {}
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            orig_vk = int(row[10])
            sid = str(row[2])
            cat = str(row[8])
            c_month = int(row[6])
            amt = int(row[9])
            choices = scd_by_store.get(sid, [(orig_vk, str(row[11]))])
            vars_r = []
            for vk, tier in choices:
                v = model.NewBoolVar(f"z_{r_i}_{vk}")
                z[(r_i, vk)] = v
                vars_r.append(v)
                if vk != orig_vk:
                    cost_terms.append(v)
                if wl.query_template == "scd_tier_rev" and c_month == wl.target_month:
                    group_terms.setdefault(tier, []).append(amt * v)
                cat_sum_terms.setdefault(cat, []).append(amt * v)
                global_sum_terms.append(amt * v)
                global_cnt_terms.append(v)
            model.Add(sum(vars_r) == 1)

    # Budget constraint
    total_cost = sum(cost_terms)
    model.Add(total_cost >= 1)
    model.Add(total_cost <= grammar.max_edit_cost)

    # Reconciliation constraints H(D')
    if wl.validation_tier in ("schema_balancing", "strong_subgroup"):
        model.Add(sum(global_cnt_terms) == h_clean["global_row_count"])
        g_sum = sum(global_sum_terms)
        model.Add(g_sum >= h_clean["global_sum_cents"] - wl.eta_cents)
        model.Add(g_sum <= h_clean["global_sum_cents"] + wl.eta_cents)
        if wl.preserve_category_balance:
            for k, clean_c in h_clean.items():
                if k.startswith("cat_sum::"):
                    cat_name = k.split("::", 1)[1]
                    c_expr = sum(cat_sum_terms.get(cat_name, [0]))
                    model.Add(c_expr >= clean_c - wl.eta_cents)
                    model.Add(c_expr <= clean_c + wl.eta_cents)

    # Strong subgroup assertion constraints
    if wl.validation_tier == "strong_subgroup":
        beta = wl.subgroup_max_rel_shift
        for grp, clean_val in kpi_clean.items():
            if wl.query_template == "store_avg_ticket":
                # |sum - clean_avg*cnt| <= beta * clean_avg * cnt -> linear!
                s_expr = sum(group_terms.get(grp, [0]))
                c_expr = sum(group_cnt_terms.get(grp, [0]))
                lo = int((1.0 - beta) * clean_val)
                hi = int((1.0 + beta) * clean_val) + 1
                model.Add(s_expr >= lo * c_expr)
                model.Add(s_expr <= hi * c_expr)
            else:
                g_expr = sum(group_terms.get(grp, [0]))
                bound = int(abs(clean_val) * beta)
                model.Add(g_expr >= int(round(clean_val)) - bound)
                model.Add(g_expr <= int(round(clean_val)) + bound)

    # Decision-flip constraint f(Q(D')) != f(Q(D))
    if wl.decision_type == "threshold_ge":
        assert wl.target_group is not None and wl.threshold_cents is not None
        if wl.query_template == "store_avg_ticket":
            s_expr = sum(group_terms.get(wl.target_group, [0]))
            c_expr = sum(group_cnt_terms.get(wl.target_group, [0]))
            model.Add(c_expr >= 1)
            if dec_clean:
                model.Add(s_expr < wl.threshold_cents * c_expr)
            else:
                model.Add(s_expr >= wl.threshold_cents * c_expr)
        elif wl.query_template == "having_filtered_rev":
            t_expr = sum(group_terms.get(wl.target_group, [0]))
            c_expr = sum(group_cnt_terms.get(wl.target_group, [0]))
            min_c = int(wl.having_min_cnt or 1)
            if dec_clean:
                b_rev = model.NewBoolVar("flip_rev")
                b_cnt = model.NewBoolVar("flip_cnt")
                model.Add(t_expr < wl.threshold_cents).OnlyEnforceIf(b_rev)
                model.Add(c_expr < min_c).OnlyEnforceIf(b_cnt)
                model.AddBoolOr([b_rev, b_cnt])
            else:
                model.Add(t_expr >= wl.threshold_cents)
                model.Add(c_expr >= min_c)
        else:
            t_expr = sum(group_terms.get(wl.target_group, [0]))
            if dec_clean:
                model.Add(t_expr < wl.threshold_cents)
            else:
                model.Add(t_expr >= wl.threshold_cents)
    elif wl.decision_type == "pairwise_rank":
        assert wl.target_group is not None and wl.compare_group is not None
        e1 = sum(group_terms.get(wl.target_group, [0]))
        e2 = sum(group_terms.get(wl.compare_group, [0]))
        if dec_clean:
            model.Add(e1 <= e2)
        else:
            model.Add(e1 > e2)
    elif wl.decision_type == "period_sign":
        assert wl.target_group is not None
        e_t = sum(group_terms.get(wl.target_group, [0]))
        if dec_clean:
            model.Add(e_t <= 0)
        else:
            model.Add(e_t > 0)

    model.Minimize(total_cost)
    if metrics_out is not None:
        metrics_out["model_build_sec"] = time.perf_counter() - build_start

    solver = cp_model.CpSolver()
    remaining = max(0.05, time_budget_sec - (time.perf_counter() - t0))
    solver.parameters.max_time_in_seconds = remaining
    solver.parameters.random_seed = seed
    solver.parameters.num_workers = num_workers
    if metrics_out is not None:
        metrics_out["n_solver_vars"] = len(model.Proto().variables)

    t_s0 = time.perf_counter()
    status = solver.Solve(model)
    if metrics_out is not None:
        metrics_out["solver_sec"] = time.perf_counter() - t_s0
        metrics_out["cp_sat_attempts"] = [{
            "status": solver.StatusName(status),
            "objective_bound": solver.BestObjectiveBound() if status in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.UNKNOWN) else None,
        }]
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        st_label = "INFEASIBLE" if status == cp_model.INFEASIBLE else "TIMEOUT"
        return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, st_label)

    # Extract concrete edits
    edits: list[EditOp] = []
    if op_type == "reassign_store":
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            orig_sk = int(row[1])
            for sk in store_keys:
                var = x.get((r_i, sk))
                if var is not None and sk != orig_sk and solver.Value(var) == 1:
                    edits.append(EditOp("reassign_store", int(row[0]), new_store_key=sk))
    elif op_type == "date_shift":
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            orig_dk = int(row[4])
            for dk in date_keys:
                var = y.get((r_i, dk))
                if var is not None and dk != orig_dk and solver.Value(var) == 1:
                    edits.append(EditOp("date_shift", int(row[0]), new_date_key=dk))
    elif op_type == "dup_omit":
        dups = [int(rows[r_i][0]) for r_i in range(n_rows) if solver.Value(dup_v[r_i]) == 1]
        omits = [int(rows[r_i][0]) for r_i in range(n_rows) if solver.Value(omit_v[r_i]) == 1]
        for rid_d, rid_o in zip(dups, omits):
            edits.append(EditOp("dup_omit", rid_d, omit_row_id=rid_o))
    elif op_type == "scd_version_split":
        for r_i, row in enumerate(rows):
            if r_i % 500 == 0 and (time.perf_counter() - t0) >= time_budget_sec:
                return SearchOutcome("v1_cpsat", False, [], None, None, time.perf_counter() - t0, 0, "TIMEOUT")
            orig_vk = int(row[10])
            for vk, _ in scd_by_store.get(str(row[2]), []):
                var = z.get((r_i, vk))
                if var is not None and vk != orig_vk and solver.Value(var) == 1:
                    edits.append(EditOp("scd_version_split", int(row[0]), new_version_key=vk))

    t_v0 = time.perf_counter()
    ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
    if metrics_out is not None:
        metrics_out["verify_sec"] = time.perf_counter() - t_v0
    elapsed = time.perf_counter() - t0
    return SearchOutcome(
        "v1_cpsat",
        ver.valid,
        edits,
        ver,
        elapsed if ver.valid else None,
        elapsed,
        1,
        "WITNESS_FOUND" if ver.valid else f"VERIFICATION_FAILED:{ver.reason}",
    )


def run_v1_z3(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    seed: int = 42,
    time_budget_sec: float = 10.0,
    metrics_out: dict | None = None,
) -> SearchOutcome:
    """Generic Z3 Optimize encoding for reassign_store (G2 comparison vs CP-SAT)."""
    t0 = time.perf_counter()
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean, dec_clean, h_clean = base_cache
    stores, _, _, rows = _load_solver_rows(con, wl)
    op_type = grammar.allowed_ops[0]
    if not rows or op_type != "reassign_store":
        return SearchOutcome("v1_z3", False, [], None, None, time.perf_counter() - t0, 0, "UNSUPPORTED_OP")

    opt = z3.Optimize()
    opt.set("timeout", int(max(100, time_budget_sec * 1000)))
    opt.set("random_seed", seed)

    store_keys = [s[0] for s in stores]
    store_id_by_key = {s[0]: s[1] for s in stores}
    store_reg_by_key = {s[0]: s[2] for s in stores}

    assign_vars = [z3.Int(f"s_{i}") for i in range(len(rows))]
    changed_vars = []
    group_terms: dict[str, list] = {}

    for i, row in enumerate(rows):
        orig_sk = int(row[1])
        orig_reg = str(row[3])
        amt = int(row[9])
        c_month = int(row[6])
        cat = str(row[8])
        allowed_s = [sk for sk in store_keys if not grammar.same_region_only or store_reg_by_key[sk] == orig_reg]
        opt.add(z3.Or([assign_vars[i] == sk for sk in allowed_s]))
        ch = z3.If(assign_vars[i] != orig_sk, 1, 0)
        changed_vars.append(ch)
        if c_month == wl.target_month:
            for sk in allowed_s:
                sid = store_id_by_key[sk]
                grp = f"{sid}|{cat}" if wl.query_template == "store_cat_rev" else sid
                group_terms.setdefault(grp, []).append(z3.If(assign_vars[i] == sk, amt, 0))

    total_cost = z3.Sum(changed_vars)
    opt.add(total_cost >= 1, total_cost <= grammar.max_edit_cost)

    if wl.decision_type == "threshold_ge":
        t_expr = z3.Sum(group_terms.get(wl.target_group, [0]))
        opt.add(t_expr < wl.threshold_cents if dec_clean else t_expr >= wl.threshold_cents)
    elif wl.decision_type == "pairwise_rank":
        e1 = z3.Sum(group_terms.get(wl.target_group, [0]))
        e2 = z3.Sum(group_terms.get(wl.compare_group, [0]))
        opt.add(e1 <= e2 if dec_clean else e1 > e2)

    opt.minimize(total_cost)
    res = opt.check()
    if res != z3.sat:
        st = "INFEASIBLE" if res == z3.unsat else "TIMEOUT"
        return SearchOutcome("v1_z3", False, [], None, None, time.perf_counter() - t0, 0, st)

    model = opt.model()
    edits: list[EditOp] = []
    for i, row in enumerate(rows):
        new_sk = model.evaluate(assign_vars[i]).as_long()
        if new_sk != int(row[1]):
            edits.append(EditOp("reassign_store", int(row[0]), new_store_key=new_sk))

    t_v0 = time.perf_counter()
    ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
    if metrics_out is not None:
        metrics_out["verify_sec"] = time.perf_counter() - t_v0
    elapsed = time.perf_counter() - t0
    return SearchOutcome("v1_z3", ver.valid, edits, ver, elapsed if ver.valid else None, elapsed, 1, "WITNESS_FOUND" if ver.valid else f"FAIL:{ver.reason}")
