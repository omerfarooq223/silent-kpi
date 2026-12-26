"""V2: Structure-aware counterexample search via relational dependency projection,
conservation capacity bounds, and margin-ranked local CP-SAT realization.
"""

from __future__ import annotations

from bisect import bisect_left
import random
import time
import duckdb
from ortools.sat.python import cp_model

from research.baselines.v0_mutations import SearchOutcome
from research.faults.grammar import EditOp, FaultGrammar
from research.verifier.duckdb_verifier import (
    _setup_clean_baseline_tables,
    verify_edits_duckdb,
)
from research.workloads.specs import KpiValue, WorkloadSpec, integer_subgroup_bound


def _row_group_key(row: tuple, wl: WorkloadSpec) -> str:
    if wl.query_template == "scd_tier_rev":
        return str(row[11])
    sid = str(row[2])
    cat = str(row[8])
    return f"{sid}|{cat}" if wl.query_template == "store_cat_rev" else sid


def _row_impact_on_group(row: tuple, wl: WorkloadSpec, grp: str) -> float:
    """Signed contribution of a row to KPI group grp in the clean workload."""
    if _row_group_key(row, wl) != grp:
        return 0.0
    c_month = int(row[6])
    amt = int(row[9])
    if wl.query_template == "store_cnt":
        return 1.0 if c_month == wl.target_month else 0.0
    elif wl.query_template == "period_delta":
        if c_month == wl.target_month:
            return float(amt)
        if wl.prev_month is not None and c_month == wl.prev_month:
            return float(-amt)
        return 0.0
    elif wl.query_template == "store_avg_ticket":
        assert wl.threshold_cents is not None
        return float(amt - wl.threshold_cents) if c_month == wl.target_month else 0.0
    else:
        return float(amt) if c_month == wl.target_month else 0.0


def _solve_subproblem_cpsat(
    rows_sub: list[tuple],
    stores: list[tuple],
    dates: list[tuple],
    scd_by_store: dict[str, list[tuple[int, str]]],
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    kpi_clean: dict[str, KpiValue],
    dec_clean: bool | str,
    h_clean: dict[str, int],
    fixed_group_sums: dict[str, int],
    fixed_group_cnts: dict[str, int],
    fixed_global_sum: int,
    fixed_global_cnt: int,
    fixed_cat_sums: dict[str, int],
    seed: int,
    time_budget_sec: float,
    build_deadline: float | None = None,
    hint_row_ids: set[int] | None = None,
    metrics_out: dict | None = None,
) -> list[EditOp] | None:
    """Solve exact CP-SAT on the pruned/projected active subset rows_sub."""
    op_type = grammar.allowed_ops[0]
    build_start = time.perf_counter()
    model = cp_model.CpModel()
    hint_set = hint_row_ids or set()

    store_keys = [s[0] for s in stores]
    store_id_by_key = {s[0]: s[1] for s in stores}
    store_reg_by_key = {s[0]: s[2] for s in stores}

    date_keys = [d[0] for d in dates]
    date_obj_by_key = {d[0]: d[1] for d in dates}
    date_month_by_key = {d[0]: d[2] for d in dates}

    group_terms: dict[str, list] = {g: [v] for g, v in fixed_group_sums.items()}
    group_cnt_terms: dict[str, list] = {g: [v] for g, v in fixed_group_cnts.items()}
    cat_sum_terms: dict[str, list] = {c: [v] for c, v in fixed_cat_sums.items()}
    global_sum_terms: list = [fixed_global_sum]
    global_cnt_terms: list = [fixed_global_cnt]
    cost_terms: list = []
    store_balance = wl.validation_tier in ("schema_balancing", "strong_subgroup") and (
        wl.preserve_store_balance or wl.preserve_store_month_balance
    )
    store_sum_deltas: dict[tuple[str, int | None], list] = {}
    store_count_deltas: dict[tuple[str, int | None], list] = {}

    def add_store_delta(store: str, month: int, amount: int, count_delta) -> None:
        periods = []
        if wl.preserve_store_balance:
            periods.append(None)
        if wl.preserve_store_month_balance:
            periods.append(month)
        for period in periods:
            group = (store, period)
            store_sum_deltas.setdefault(group, []).append(amount * count_delta)
            store_count_deltas.setdefault(group, []).append(count_delta)

    if op_type == "reassign_store":
        x = {}
        for r_i, row in enumerate(rows_sub):
            if build_deadline is not None and r_i % 500 == 0 and time.perf_counter() >= build_deadline:
                if metrics_out is not None:
                    metrics_out["timed_out"] = True
                return None
            orig_sk = int(row[1])
            orig_reg = str(row[3])
            amt = int(row[9])
            cat = str(row[8])
            c_month = int(row[6])

            allowed_s = [
                sk for sk in store_keys
                if not grammar.same_region_only or store_reg_by_key[sk] == orig_reg
            ]
            # If preserve_category_balance, reassign_store inherently preserves category sums
            vars_r = []
            for sk in allowed_s:
                v = model.NewBoolVar(f"x_{r_i}_{sk}")
                x[(r_i, sk)] = v
                vars_r.append(v)
                if hint_set and int(row[0]) not in hint_set and sk == orig_sk:
                    model.AddHint(v, 1)
                elif hint_set and int(row[0]) not in hint_set:
                    model.AddHint(v, 0)
                if sk != orig_sk:
                    cost_terms.append(v)
                    if store_balance:
                        add_store_delta(store_id_by_key[orig_sk], c_month, amt, -v)
                        add_store_delta(store_id_by_key[sk], c_month, amt, v)
                sid = store_id_by_key[sk]
                if wl.query_template == "store_cat_rev":
                    grp = f"{sid}|{cat}"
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
                    if c_month == wl.target_month:
                        group_cnt_terms.setdefault(sid, []).append(v)
                elif wl.query_template == "scd_tier_rev":
                    if c_month == wl.target_month:
                        group_terms.setdefault(str(row[11]), []).append(amt * v)
                else:
                    if c_month == wl.target_month:
                        group_terms.setdefault(sid, []).append(amt * v)
                cat_sum_terms.setdefault(cat, []).append(amt * v)
                global_sum_terms.append(amt * v)
                global_cnt_terms.append(v)
            model.Add(sum(vars_r) == 1)

    elif op_type == "date_shift":
        y = {}
        for r_i, row in enumerate(rows_sub):
            if build_deadline is not None and r_i % 500 == 0 and time.perf_counter() >= build_deadline:
                if metrics_out is not None:
                    metrics_out["timed_out"] = True
                return None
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
                if hint_set and int(row[0]) not in hint_set:
                    model.AddHint(v, 1 if dk == orig_dk else 0)
                if dk != orig_dk:
                    cost_terms.append(v)
                m = date_month_by_key[dk]
                if store_balance and wl.preserve_store_month_balance and m != int(row[6]):
                    add_store_delta(sid, int(row[6]), amt, -v)
                    add_store_delta(sid, m, amt, v)
                if wl.query_template == "store_cat_rev":
                    grp = f"{sid}|{cat}"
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
                    if m == wl.target_month:
                        group_cnt_terms.setdefault(sid, []).append(v)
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
        dup_v, omit_v = {}, {}
        for r_i, row in enumerate(rows_sub):
            if build_deadline is not None and r_i % 500 == 0 and time.perf_counter() >= build_deadline:
                if metrics_out is not None:
                    metrics_out["timed_out"] = True
                return None
            sid = str(row[2])
            cat = str(row[8])
            c_month = int(row[6])
            amt = int(row[9])
            d_var = model.NewBoolVar(f"dup_{r_i}")
            o_var = model.NewBoolVar(f"omit_{r_i}")
            if hint_set and int(row[0]) not in hint_set:
                model.AddHint(d_var, 0)
                model.AddHint(o_var, 0)
            model.Add(d_var + o_var <= 1)
            mult = 1 + d_var - o_var
            dup_v[r_i] = d_var
            omit_v[r_i] = o_var
            cost_terms.append(d_var)
            cost_terms.append(o_var)
            if store_balance:
                add_store_delta(sid, c_month, amt, d_var - o_var)

            if wl.query_template == "store_cat_rev":
                grp = f"{sid}|{cat}"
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
                if c_month == wl.target_month:
                    group_cnt_terms.setdefault(sid, []).append(mult)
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
        for r_i, row in enumerate(rows_sub):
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

    if not cost_terms:
        return None

    total_cost = sum(cost_terms)
    model.Add(total_cost >= 1)
    model.Add(total_cost <= grammar.max_edit_cost)

    # Rows outside the prefix do not contribute a delta.
    for group, deltas in store_sum_deltas.items():
        model.AddLinearConstraint(sum(deltas), -wl.eta_cents, wl.eta_cents)
        model.Add(sum(store_count_deltas[group]) == 0)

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

    def group_sum(grp: str):
        return sum(group_terms.get(grp, ()))

    def group_count(grp: str):
        return sum(group_cnt_terms.get(grp, ()))

    def present(grp: str, minimum: int):
        count = group_count(grp)
        flag = model.NewBoolVar(f"present_{grp}")
        model.Add(count >= minimum).OnlyEnforceIf(flag)
        model.Add(count < minimum).OnlyEnforceIf(flag.Not())
        return flag

    active_amount = sum(row[9] for row in rows_sub)
    if op_type == "dup_omit":
        active_amount *= 2

    def constrain_average(grp: str, too_low, too_high):
        """Convert DuckDB's DOUBLE average test to integer SUM intervals by COUNT."""
        numerator = group_sum(grp)
        count = group_count(grp)
        clean_count = fixed_group_cnts.get(grp, 0) + sum(
            row[6] == wl.target_month and _row_group_key(row, wl) == grp for row in rows_sub
        )
        max_sum = active_amount + fixed_group_sums.get(grp, 0)
        values = range(max_sum + 1)
        budget = grammar.max_edit_cost
        for n in range(max(1, clean_count - budget), clean_count + budget + 1):
            first = bisect_left(values, True, key=lambda total: not too_low(float(total) / n))
            last = bisect_left(values, True, key=lambda total: too_high(float(total) / n)) - 1
            this_count = model.NewBoolVar(f"average_count_{grp}_{n}")
            model.Add(count == n).OnlyEnforceIf(this_count)
            model.Add(count != n).OnlyEnforceIf(this_count.Not())
            model.AddLinearConstraint(numerator, first, last).OnlyEnforceIf(this_count)

    if wl.query_template in ("having_filtered_rev", "window_rolling_rank"):
        minimum = max(1, wl.having_min_cnt or 1) if wl.query_template == "having_filtered_rev" else 1
        for grp in (kpi_clean.keys() | {wl.target_group, wl.compare_group}) - {None}:
            if grp not in group_terms:
                continue
            total = group_sum(grp)
            visible = present(grp, minimum)
            value = model.NewIntVar(0, active_amount + fixed_group_sums.get(grp, 0),
                                    f"visible_{grp}")
            model.Add(value == total).OnlyEnforceIf(visible)
            model.Add(value == 0).OnlyEnforceIf(visible.Not())
            group_terms[grp] = [value]

    if wl.validation_tier == "strong_subgroup":
        beta = wl.subgroup_max_rel_shift
        for grp, clean_val in kpi_clean.items():
            if wl.query_template == "store_avg_ticket":
                # The verifier checks the relative delta of a floating
                # average. Convert this monotone interval per possible count.
                limit = beta + 1e-9
                def admissible(value):
                    return abs(value - clean_val) / abs(clean_val) <= limit

                constrain_average(grp, lambda value: value < clean_val and not admissible(value),
                                  lambda value: value > clean_val and not admissible(value))
                if not admissible(0):
                    model.Add(group_count(grp) >= 1)
            else:
                bound = integer_subgroup_bound(clean_val, beta)
                value = group_sum(grp)
                model.AddLinearConstraint(value, clean_val - bound, clean_val + bound)

    if wl.decision_type == "threshold_ge":
        assert wl.target_group is not None and wl.threshold_cents is not None
        target = group_sum(wl.target_group)
        if wl.query_template == "store_avg_ticket":
            count = group_count(wl.target_group)
            visible = present(wl.target_group, 1)
            threshold = wl.threshold_cents
            constrain_average(wl.target_group, lambda value: not dec_clean and value < threshold,
                              lambda value: dec_clean and value >= threshold)
            if (0 >= wl.threshold_cents) == dec_clean:
                model.Add(visible == 1)
        else:
            model.Add(target < wl.threshold_cents if dec_clean else target >= wl.threshold_cents)
    elif wl.decision_type == "pairwise_rank":
        assert wl.target_group is not None and wl.compare_group is not None
        e1 = group_sum(wl.target_group)
        e2 = group_sum(wl.compare_group)
        model.Add(e1 <= e2 if dec_clean else e1 > e2)
    elif wl.decision_type == "period_sign":
        assert wl.target_group is not None
        target = group_sum(wl.target_group)
        model.Add(target <= 0 if dec_clean else target > 0)

    model.Minimize(total_cost)
    if metrics_out is not None:
        metrics_out["model_build_sec"] = metrics_out.get("model_build_sec", 0.0) + (time.perf_counter() - build_start)
    solver = cp_model.CpSolver()
    remaining = time_budget_sec if build_deadline is None else build_deadline - time.perf_counter()
    if remaining <= 0:
        if metrics_out is not None:
            metrics_out["timed_out"] = True
        return None
    solver.parameters.max_time_in_seconds = remaining
    solver.parameters.random_seed = seed
    solver.parameters.num_workers = 1
    if metrics_out is not None:
        metrics_out["n_solver_vars"] = max(metrics_out.get("n_solver_vars", 0), len(model.Proto().variables))
    t_s0 = time.perf_counter()
    status = solver.Solve(model)
    if metrics_out is not None:
        metrics_out["solver_sec"] = metrics_out.get("solver_sec", 0.0) + (time.perf_counter() - t_s0)
        metrics_out.setdefault("cp_sat_attempts", []).append({
            "status": solver.StatusName(status),
            "objective_bound": solver.BestObjectiveBound() if status in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.UNKNOWN) else None,
        })
    if status == cp_model.MODEL_INVALID:
        raise ValueError(f"{wl.workload_id}: invalid CP-SAT subproblem: {model.Validate()}")
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        if metrics_out is not None and status == cp_model.UNKNOWN:
            metrics_out["timed_out"] = True
        return None

    edits: list[EditOp] = []
    if op_type == "reassign_store":
        for r_i, row in enumerate(rows_sub):
            orig_sk = int(row[1])
            for sk in store_keys:
                var = x.get((r_i, sk))
                if var is not None and sk != orig_sk and solver.Value(var) == 1:
                    edits.append(EditOp("reassign_store", int(row[0]), new_store_key=sk))
    elif op_type == "date_shift":
        for r_i, row in enumerate(rows_sub):
            orig_dk = int(row[4])
            for dk in date_keys:
                var = y.get((r_i, dk))
                if var is not None and dk != orig_dk and solver.Value(var) == 1:
                    edits.append(EditOp("date_shift", int(row[0]), new_date_key=dk))
    elif op_type == "dup_omit":
        dups = [int(rows_sub[r_i][0]) for r_i in range(len(rows_sub)) if solver.Value(dup_v[r_i]) == 1]
        omits = [int(rows_sub[r_i][0]) for r_i in range(len(rows_sub)) if solver.Value(omit_v[r_i]) == 1]
        for rid_d, rid_o in zip(dups, omits):
            edits.append(EditOp("dup_omit", rid_d, omit_row_id=rid_o))
    elif op_type == "scd_version_split":
        for r_i, row in enumerate(rows_sub):
            orig_vk = int(row[10])
            for vk, _ in scd_by_store.get(str(row[2]), []):
                var = z.get((r_i, vk))
                if var is not None and vk != orig_vk and solver.Value(var) == 1:
                    edits.append(EditOp("scd_version_split", int(row[0]), new_version_key=vk))
    return edits


def run_v2_structure_aware(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    seed: int = 42,
    time_budget_sec: float = 10.0,
    *,
    use_dep_proj: bool = True,
    use_cap_prune: bool = True,
    use_prefix_pool: bool = True,
    use_hints: bool = False,
    method_label: str = "v2_structure",
    metrics_out: dict | None = None,
    prefix_mult: int = 4,
    min_pool: int = 25,
    randomize_prefix_order: bool = False,
) -> SearchOutcome:
    """Structure-aware search:
    1. Fetch reporting-window rows in DuckDB and project eligible rows in Python.
    2. Check capacity bounds on the candidate pool before constructing a model.
    3. Margin-ranked bounded candidate selection + progressive local CP-SAT.
    4. Mandatory DuckDB verification.
    """
    t0 = time.perf_counter()
    if metrics_out is not None:
        metrics_out.update({"sql_prep_sec": 0.0, "solver_sec": 0.0, "verify_sec": 0.0, "n_solver_vars": 0, "timed_out": False, "model_build_sec": 0.0, "cp_sat_attempts": []})
    base_cache = _setup_clean_baseline_tables(con, wl)
    kpi_clean, dec_clean, h_clean = base_cache
    op_type = grammar.allowed_ops[0]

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
    scd_by_store: dict[str, list[tuple[int, str]]] = {}
    for r in con.execute("SELECT version_key, store_id, tier FROM DimStoreSCD2 ORDER BY version_key").fetchall():
        scd_by_store.setdefault(str(r[1]), []).append((int(r[0]), str(r[2])))

    # Reconciliation is window-scoped. SQL KPIs read complete calendar
    # months, so rows outside the edit window still supply fixed KPI offsets.
    active_months = {wl.target_month}
    if wl.query_template in ("period_delta", "window_rolling_rank") and wl.prev_month is not None:
        active_months.add(wl.prev_month)
    joined_rows = con.execute("""
        SELECT f.row_id, f.store_key, s.store_id, s.region, f.date_key, d.full_date, d.calendar_month,
               f.product_key, p.category, f.sales_cents, f.store_version_key, scd.tier
        FROM FactSales f
        JOIN DimStore s ON f.store_key = s.store_key
        JOIN DimStoreSCD2 scd ON f.store_version_key = scd.version_key
        JOIN DimDate d ON f.date_key = d.date_key
        JOIN DimProduct p ON f.product_key = p.product_key
        WHERE f.date_key BETWEEN ? AND ? OR d.calendar_month IN (SELECT UNNEST(?))
        ORDER BY f.row_id;
    """, [wl.window_start_date_key, wl.window_end_date_key, sorted(active_months)]).fetchall()
    rows_all = [row for row in joined_rows if wl.window_start_date_key <= row[4] <= wl.window_end_date_key]

    def no_witness() -> SearchOutcome:
        if metrics_out is not None:
            metrics_out["sql_prep_sec"] = time.perf_counter() - t0
        return SearchOutcome(method_label, False, [], None, None, time.perf_counter() - t0, 0, "NO_WITNESS_FOUND")

    if not rows_all or (op_type == "scd_version_split" and wl.query_template != "scd_tier_rev"):
        return no_witness()

    # Keep any row that can affect either the decision or its subgroup
    # validation. Replay can need a compensating row outside the KPI months.
    target_groups = {grp for grp in (wl.target_group, wl.compare_group) if grp is not None}
    eligible_rows = rows_all
    if use_dep_proj and op_type == "reassign_store":
        eligible_rows = [row for row in rows_all if row[6] in active_months]
        if (wl.query_template in ("store_rev", "store_cat_rev", "store_cnt")
                and wl.decision_type == "threshold_ge"
                and wl.validation_tier != "strong_subgroup"
                and not (wl.preserve_store_balance or wl.preserve_store_month_balance)):
            eligible_rows = [
                row for row in eligible_rows
                if (_row_group_key(row, wl) == wl.target_group) == dec_clean
            ]
        elif wl.preserve_store_balance:
            # Inactive months can compensate changes in window-wide totals.
            eligible_rows = rows_all
    elif use_dep_proj and op_type == "date_shift":
        shiftable_dates = {
            dk for dk, day, month in dates
            if any(other_month != month and abs((other_day - day).days) <= grammar.max_date_shift_days
                   for _, other_day, other_month in dates)
        }
        eligible_rows = [row for row in rows_all if row[4] in shiftable_dates]
    elif use_dep_proj and op_type == "scd_version_split":
        eligible_rows = [
            row for row in rows_all
            if row[6] == wl.target_month and len(scd_by_store.get(str(row[2]), ())) > 1
        ]

    # A downward target-month revenue flip must remove enough original
    # target revenue. It need not transfer that revenue to another store
    # in the same month, and new groups need not have a clean KPI bound.
    if (use_cap_prune and dec_clean and wl.decision_type == "threshold_ge"
            and wl.query_template == "store_rev"):
        assert wl.target_group is not None and wl.threshold_cents is not None
        target = kpi_clean.get(wl.target_group, 0)
        required = target - wl.threshold_cents + 1
        donors = sorted(
            (row[9] for row in eligible_rows
             if row[6] == wl.target_month and _row_group_key(row, wl) == wl.target_group),
            reverse=True,
        )
        capacity = sum(donors[:grammar.max_edit_cost])
        if wl.validation_tier == "strong_subgroup":
            capacity = min(capacity, integer_subgroup_bound(target, wl.subgroup_max_rel_shift))
        if capacity < required:
            return no_witness()

    # Stage 3: Margin-Ranked Progressive Subproblem Solving
    def _rank_key(row: tuple) -> float:
        amt = int(row[9])
        grp = _row_group_key(row, wl)
        if wl.query_template == "store_avg_ticket" and wl.threshold_cents is not None:
            return abs(amt - wl.threshold_cents) if grp in target_groups else 0.0
        return float(amt) + (1e12 if grp in target_groups else 0.0)

    if op_type == "dup_omit":
        # Prioritize exact/near-amount matched (target_row, other_row) pairs sorted by sales_cents descending
        tgt_rows = sorted([r for r in eligible_rows if _row_group_key(r, wl) in target_groups], key=lambda r: r[9], reverse=True)
        oth_rows = [r for r in eligible_rows if _row_group_key(r, wl) not in target_groups]
        by_amt: dict[int, list[tuple]] = {}
        for r in oth_rows:
            by_amt.setdefault(int(r[9]), []).append(r)

        matched_tgt: list[tuple] = []
        matched_oth: list[tuple] = []
        seen_tgt: set[int] = set()
        seen_oth: set[int] = set()
        for r in tgt_rows:
            amt = int(r[9])
            cands = [
                x for x in by_amt.get(amt, [])
                if x[0] not in seen_oth and (not wl.preserve_category_balance or str(x[8]) == str(r[8]))
            ]
            if cands:
                seen_tgt.add(int(r[0]))
                matched_tgt.append(r)
                cand_r = cands[0]
                seen_oth.add(int(cand_r[0]))
                matched_oth.append(cand_r)
            if len(matched_tgt) >= max(30, grammar.max_edit_cost * 6):
                break

        # Pad with remaining top target/other rows in case multi-pair compensation is needed
        for r in tgt_rows:
            if int(r[0]) not in seen_tgt:
                seen_tgt.add(int(r[0]))
                matched_tgt.append(r)
            if len(matched_tgt) >= max(45, grammar.max_edit_cost * 8):
                break
        for r in sorted(oth_rows, key=lambda x: x[9], reverse=True):
            if int(r[0]) not in seen_oth:
                seen_oth.add(int(r[0]))
                matched_oth.append(r)
            if len(matched_oth) >= max(45, grammar.max_edit_cost * 8):
                break

        # Interleave matched_tgt and matched_oth so every prefix window contains both sides of matched pairs
        ranked_pool = []
        for i in range(max(len(matched_tgt), len(matched_oth))):
            if i < len(matched_tgt):
                ranked_pool.append(matched_tgt[i])
            if i < len(matched_oth):
                ranked_pool.append(matched_oth[i])
    else:
        ranked_pool = sorted(eligible_rows, key=_rank_key, reverse=True)

    if randomize_prefix_order:
        random.Random(seed).shuffle(ranked_pool)

    # Progressive window sizes: small fast core first, then fallback to full eligible_rows if needed
    base_k = max(min_pool, grammar.max_edit_cost * prefix_mult)
    if use_prefix_pool:
        windows = [base_k, min(len(ranked_pool), base_k * 4), len(eligible_rows)]
        seen_w = set()
        window_sizes = []
        for w in windows:
            w_clamped = min(w, len(eligible_rows))
            if w_clamped > 0 and w_clamped not in seen_w:
                seen_w.add(w_clamped)
                window_sizes.append(w_clamped)
    else:
        window_sizes = [len(eligible_rows)] if eligible_rows else []

    if metrics_out is not None:
        metrics_out["projected_rows"] = len(eligible_rows)
        metrics_out["prefix_schedule"] = [
            min(size, len(ranked_pool)) if index < len(window_sizes) - 1 else len(eligible_rows)
            for index, size in enumerate(window_sizes)
        ]

    hint_ids: set[int] | None = {int(r[0]) for r in ranked_pool[:base_k]} if use_hints else None

    # Precompute full-table totals so fixed offsets for excluded rows are exact
    full_group_sums: dict[str, int] = {}
    full_group_cnts: dict[str, int] = {}
    full_cat_sums: dict[str, int] = {}
    full_global_sum = 0
    full_global_cnt = len(rows_all)
    for row in joined_rows:
        amt = int(row[9])
        cat = str(row[8])
        c_month = int(row[6])
        sid = str(row[2])
        grp = str(row[11]) if wl.query_template == "scd_tier_rev" else (f"{sid}|{cat}" if wl.query_template == "store_cat_rev" else sid)
        if wl.window_start_date_key <= row[4] <= wl.window_end_date_key:
            full_global_sum += amt
            full_cat_sums[cat] = full_cat_sums.get(cat, 0) + amt
        if wl.query_template == "store_cnt":
            if c_month == wl.target_month:
                full_group_sums[grp] = full_group_sums.get(grp, 0) + 1
        elif wl.query_template == "period_delta":
            if c_month == wl.target_month:
                full_group_sums[grp] = full_group_sums.get(grp, 0) + amt
            elif wl.prev_month is not None and c_month == wl.prev_month:
                full_group_sums[grp] = full_group_sums.get(grp, 0) - amt
        elif wl.query_template in ("store_avg_ticket", "having_filtered_rev"):
            if c_month == wl.target_month:
                full_group_sums[grp] = full_group_sums.get(grp, 0) + amt
                full_group_cnts[grp] = full_group_cnts.get(grp, 0) + 1
        elif wl.query_template == "window_rolling_rank":
            if c_month == wl.target_month or (wl.prev_month is not None and c_month == wl.prev_month):
                full_group_sums[grp] = full_group_sums.get(grp, 0) + amt
            if c_month == wl.target_month:
                full_group_cnts[grp] = full_group_cnts.get(grp, 0) + 1
        else:
            if c_month == wl.target_month:
                full_group_sums[grp] = full_group_sums.get(grp, 0) + amt

    if metrics_out is not None:
        metrics_out["sql_prep_sec"] = time.perf_counter() - t0

    eval_count = 0
    for idx_w, w_sz in enumerate(window_sizes):
        rem_time = time_budget_sec - (time.perf_counter() - t0)
        if rem_time <= 0.02:
            return SearchOutcome(method_label, False, [], None, None, time.perf_counter() - t0, eval_count, "TIMEOUT")

        sub_rows = ranked_pool[:w_sz] if idx_w < len(window_sizes) - 1 else eligible_rows

        # Compute exact fixed residuals for rows NOT in sub_rows
        fixed_group_sums = dict(full_group_sums)
        fixed_group_cnts = dict(full_group_cnts)
        fixed_cat_sums = dict(full_cat_sums)
        fixed_global_sum = full_global_sum
        fixed_global_cnt = full_global_cnt - len(sub_rows)

        for row in sub_rows:
            amt = int(row[9])
            cat = str(row[8])
            c_month = int(row[6])
            sid = str(row[2])
            grp = str(row[11]) if wl.query_template == "scd_tier_rev" else (f"{sid}|{cat}" if wl.query_template == "store_cat_rev" else sid)
            fixed_global_sum -= amt
            fixed_cat_sums[cat] -= amt
            if wl.query_template == "store_cnt":
                if c_month == wl.target_month:
                    fixed_group_sums[grp] -= 1
            elif wl.query_template == "period_delta":
                if c_month == wl.target_month:
                    fixed_group_sums[grp] -= amt
                elif wl.prev_month is not None and c_month == wl.prev_month:
                    fixed_group_sums[grp] += amt
            elif wl.query_template in ("store_avg_ticket", "having_filtered_rev"):
                if c_month == wl.target_month:
                    fixed_group_sums[grp] -= amt
                    fixed_group_cnts[grp] -= 1
            elif wl.query_template == "window_rolling_rank":
                if c_month == wl.target_month or (wl.prev_month is not None and c_month == wl.prev_month):
                    fixed_group_sums[grp] -= amt
                if c_month == wl.target_month:
                    fixed_group_cnts[grp] -= 1
            else:
                if c_month == wl.target_month:
                    fixed_group_sums[grp] -= amt

        edits = _solve_subproblem_cpsat(
            sub_rows,
            stores,
            dates,
            scd_by_store,
            wl,
            grammar,
            kpi_clean,
            dec_clean,
            h_clean,
            fixed_group_sums,
            fixed_group_cnts,
            fixed_global_sum,
            fixed_global_cnt,
            fixed_cat_sums,
            seed=seed,
            time_budget_sec=rem_time,
            build_deadline=t0 + time_budget_sec,
            hint_row_ids=hint_ids,
            metrics_out=metrics_out,
        )
        if edits:
            eval_count += 1
            t_v0 = time.perf_counter()
            ver = verify_edits_duckdb(con, wl, grammar, edits, baseline_cache=base_cache)
            if metrics_out is not None:
                metrics_out["verify_sec"] = metrics_out.get("verify_sec", 0.0) + (time.perf_counter() - t_v0)
            elapsed = time.perf_counter() - t0
            if ver.valid:
                if metrics_out is not None:
                    metrics_out["prefix_stage"] = idx_w + 1
                    metrics_out["prefix_rows"] = len(sub_rows)
                return SearchOutcome(method_label, True, edits, ver, elapsed, elapsed, eval_count, "WITNESS_FOUND")

    st_final = "TIMEOUT" if (metrics_out and metrics_out.get("timed_out")) or ((time.perf_counter() - t0) >= time_budget_sec) else "NO_WITNESS_FOUND"
    return SearchOutcome(method_label, False, [], None, None, time.perf_counter() - t0, eval_count, st_final)


def run_v2_diverse_witnesses(
    con: duckdb.DuckDBPyConnection,
    wl: WorkloadSpec,
    grammar: FaultGrammar,
    max_witnesses: int = 5,
    seed: int = 42,
    time_budget_sec: float = 10.0,
) -> list[SearchOutcome]:
    """Discover a diverse collection of SQL-verified witnesses across fault mechanisms."""
    t0 = time.perf_counter()
    witnesses: list[SearchOutcome] = []
    for op in grammar.allowed_ops:
        rem = time_budget_sec - (time.perf_counter() - t0)
        if rem <= 0.05 or len(witnesses) >= max_witnesses:
            break
        sub_gram = FaultGrammar(
            allowed_ops=(op,),
            max_date_shift_days=grammar.max_date_shift_days,
            max_edit_cost=grammar.max_edit_cost,
            same_region_only=grammar.same_region_only,
        )
        out = run_v2_structure_aware(con, wl, sub_gram, seed=seed, time_budget_sec=rem)
        if out.found:
            witnesses.append(out)
    return witnesses
