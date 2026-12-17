"""Smoke test confirming Olist and UCI Online Retail star-schema loading and witness search."""

from pathlib import Path
import pytest

from research.faults.grammar import FaultGrammar
from research.method.v2_structure_aware import run_v2_structure_aware
from research.schemas.warehouse import WarehouseSpec, build_clean_warehouse
from research.workloads.specs import WorkloadSpec


def test_realworld_olist_and_uci_smoke() -> None:
    if not Path("research/data/olist/olist_order_items_dataset.csv").exists():
        pytest.skip("Real-world CSVs not present locally")

    con_o = build_clean_warehouse(WarehouseSpec("olist"))
    wl_o = WorkloadSpec(
        "smoke_olist", "store_rev", "pairwise_rank", 201805, 201804, 20180401, 20180531,
        target_group="PR", compare_group="RJ", validation_tier="schema_balancing",
    )
    out_o = run_v2_structure_aware(con_o, wl_o, FaultGrammar(("reassign_store",), max_edit_cost=8), seed=11, time_budget_sec=8.0)
    assert out_o.found and out_o.verification and out_o.verification.valid
    con_o.close()

    if not Path("research/data/uci_retail/online-retail-dataset.csv").exists():
        pytest.skip("UCI Retail CSV not present locally")

    con_u = build_clean_warehouse(WarehouseSpec("uci_retail"))
    wl_u = WorkloadSpec(
        "smoke_uci", "store_rev", "pairwise_rank", 201108, 201107, 20110701, 20110831,
        target_group="Germany", compare_group="EIRE", validation_tier="schema_balancing",
    )
    out_u = run_v2_structure_aware(con_u, wl_u, FaultGrammar(("reassign_store",), max_edit_cost=8), seed=11, time_budget_sec=8.0)
    assert out_u.found and out_u.verification and out_u.verification.valid
    con_u.close()
