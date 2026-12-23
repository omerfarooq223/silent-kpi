"""Check reviewer rerun coverage and archived verification records."""

import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "manifests"
ARCHIVE = ROOT / "reviewer_replays"


def historical(filename):
    with (ROOT / f"{filename}.csv").open(newline="") as handle:
        return list(csv.DictReader(handle))


def archived(suite):
    with (ARCHIVE / f"{suite}.jsonl").open() as handle:
        return [
            row
            for line in handle
            if not (row := json.loads(line))["config"]["memory_probe"]
        ]


def observed_key(row):
    config = row["config"]
    return (
        config["workload"]["workload_id"],
        int(config["options"].get("seed", config["warehouse"]["seed"])),
        row["result"]["method"],
    )


def historical_key(row):
    return row["workload_id"], int(row["seed"]), row["method"]


def check_set(name, expected, found):
    expected, found = Counter(expected), Counter(found)
    assert expected == found, (name, expected - found, found - expected)
    return sum(expected.values())


def main():
    summary = {}
    covered = {}
    for filename, names in (
        ("runs", ["benchmark", "benchmark_extensions"]),
        ("realworld_runs", ["retail"]),
        ("recent_realworld_runs", ["recent"]),
        ("ablation_runs", ["ablation_and_exact"]),
        ("random_prefix_runs", ["prefix_order"]),
    ):
        historical_rows = historical(filename)
        needed = {historical_key(row) for row in historical_rows}
        rows = [
            r for name in names for r in archived(name) if observed_key(r) in needed
        ]
        if filename == "recent_realworld_runs":
            # Latest two calls for these keys are separate, single-seed walkthroughs.
            rows = rows[: len(historical_rows)]
        covered[filename] = check_set(
            filename, map(historical_key, historical_rows), map(observed_key, rows)
        )
        historical_by_key = {historical_key(row): row for row in historical_rows}
        summary[filename] = {
            "historical_verified": sum(
                row["sql_verified"] == "True" for row in historical_rows
            ),
            "rerun_verified": sum(r["result"]["found"] for r in rows),
            "historical_verified_rerun_missed": [
                list(observed_key(r))
                for r in rows
                if not r["result"]["found"]
                and historical_by_key[observed_key(r)]["sql_verified"] == "True"
            ],
        }

    for filename, suite, old_methods in (
        (
            "v3_optimality_gap",
            "ablation_and_exact",
            ("v3_exact", "v1_cpsat", "v2_structure"),
        ),
        ("large_opt_gap", "extended", ("v1_dep_proj", "v2_structure")),
        ("recent_opt_gap", "recent", ("v1_dep_proj", "v2_structure")),
    ):
        hist = historical(filename)
        needed = [
            (h["workload_id"], int(h["seed"]), method)
            for h in hist
            for method in old_methods
        ]
        rows = archived(suite)
        if filename == "large_opt_gap":
            rows = rows[len(historical("sensitivity_runs")) :][: len(needed)]
        elif filename == "recent_opt_gap":
            rows = rows[len(historical("recent_realworld_runs")) :][: len(needed)]
        else:
            rows = [
                r
                for r in rows
                if r["config"]["workload"]["workload_id"].startswith("syn")
            ]
        covered[filename] = check_set(filename, needed, map(observed_key, rows))

    covered["sensitivity_runs"] = check_set(
        "sensitivity_runs",
        [
            (r["workload_id"], int(r["seed"]), int(r["prefix_mult"]))
            for r in historical("sensitivity_runs")
        ],
        [
            (
                observed_key(r)[0],
                observed_key(r)[1],
                r["config"]["options"]["prefix_mult"],
            )
            for r in archived("extended")[: len(historical("sensitivity_runs"))]
        ],
    )
    covered["million_row_baselines"] = check_set(
        "million_row_baselines",
        [
            (r["workload_id"], int(r["seed"]), r["variant"])
            for r in historical("million_row_baselines")
        ],
        map(observed_key, archived("million_row")),
    )
    suites = {
        key.name.removesuffix(".complete.json"): json.loads(key.read_text())
        for key in sorted(ARCHIVE.glob("*.complete.json"))
    }
    assert len(suites) == 9
    moves = Counter()
    for suite, recorded in suites.items():
        rows = archived(suite)
        for row in rows:
            result, grammar = row["result"], row["config"]["grammar"]
            if result["found"]:
                ver = result["verification"]
                edits = result["edits"]
                assert ver["valid"] and ver["reason"] == "VALID_WITNESS"
                assert ver["clean_decision"] != ver["perturbed_decision"]
                assert ver["max_h_diff"] <= row["config"]["workload"]["eta_cents"]
                assert (
                    sum(2 if e["op_type"] == "dup_omit" else 1 for e in edits)
                    == ver["edit_cost"]
                    <= grammar["max_edit_cost"]
                )
                assert all(e["op_type"] in grammar["allowed_ops"] for e in edits)
                assert len(
                    {
                        i
                        for e in edits
                        for i in (e["row_id"], e["omit_row_id"])
                        if i is not None
                    }
                ) == sum(2 if e["op_type"] == "dup_omit" else 1 for e in edits)
                moves.update(e["op_type"] for e in edits)
            else:
                assert not result["edits"]
        assert recorded["search_calls"] == len(rows)
        assert recorded["verified_edit_lists"] == sum(
            r["result"]["found"] for r in rows
        )

    report = {
        "historical_manifest_calls_checked": covered,
        "main_outcome_comparison": summary,
        "rerun_calls_by_suite": suites,
        "total_search_calls": sum(x["search_calls"] for x in suites.values()),
        "total_verified_edit_lists": sum(
            x["verified_edit_lists"] for x in suites.values()
        ),
        "recorded_operations": dict(moves),
    }
    (ROOT / "reviewer_replay_summary.json").write_text(
        json.dumps(report, indent=2) + "\n"
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
