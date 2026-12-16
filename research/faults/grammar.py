"""Explicit ETL fault grammar E(D) and edit cost model c(D, D')."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

FaultOpType = Literal["reassign_store", "date_shift", "dup_omit", "scd_version_split"]


@dataclass(frozen=True)
class EditOp:
    """Single atomic operation inside the allowed mutation grammar E(D)."""
    op_type: FaultOpType
    row_id: int
    new_store_key: int | None = None
    new_date_key: int | None = None
    omit_row_id: int | None = None  # for paired dup_omit: duplicate row_id, delete omit_row_id
    new_version_key: int | None = None  # for scd_version_split on DimStoreSCD2

    @property
    def cost(self) -> int:
        # Reassignment or date shift modifies 1 record (cost 1);
        # Paired duplication-omission inserts 1 duplicate + omits 1 record (cost 2).
        return 2 if self.op_type == "dup_omit" else 1


@dataclass(frozen=True)
class FaultGrammar:
    """Allowed corruption operations and operational bounds fixed prior to search."""
    allowed_ops: tuple[FaultOpType, ...] = ("reassign_store",)
    max_date_shift_days: int = 3
    max_edit_cost: int = 20
    same_region_only: bool = False  # optional stricter attribution plausibility


def total_edit_cost(edits: list[EditOp]) -> int:
    return sum(e.cost for e in edits)
