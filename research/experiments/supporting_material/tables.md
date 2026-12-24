# Full experimental tables

Detailed results for *Constraint-Guided Stress Testing of Business Intelligence Data Quality Controls*. The [experiment manifests](../manifests/) contain the run-level data and parameters. The [SQL catalog](queries.sql) gives the query templates.

In the inventory, the row and group counts describe the reporting window and clean KPI, respectively. The TPC-DS infeasible and HAVING workloads use the same threshold of half the clean store revenue, with different validation and HAVING settings. The suffix _1m in the two UCI workload IDs denotes a one-month window.

## Parameters for the paired workloads and infeasible control

| Workload | Edit | Rows/groups | Budget | Subgroup bound | Max shift (days) | Month | Target and threshold or comparison |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `scale_2000` | Reassign | 2,000/6 | 15 | -- | -- | 200212 | AAAAAAAAIAAAAAAA, 35,566,398 |
| `scale_5000` | Reassign | 5,000/6 | 15 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 83,187,220 |
| `scale_10000` | Reassign | 10,000/6 | 15 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 162,904,483 |
| `scale_20000` | Reassign | 20,000/6 | 15 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 310,617,550 |
| `scale_35000` | Reassign | 35,000/6 | 15 | -- | -- | 200212 | AAAAAAAAKAAAAAAA, 525,475,543 |
| `ds_margin_tight` | Reassign | 10,000/6 | 12 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 163,731,409 |
| `ds_margin_med` | Reassign | 10,000/6 | 15 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 158,769,851 |
| `ds_infeasible` | Reassign | 10,000/6 | 10 | 25% | -- | 200212 | AAAAAAAACAAAAAAA, 82,692,631 |
| `ds_tier_schema` | Reassign | 10,000/6 | 15 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 160,423,704 |
| `ds_tier_strong` | Reassign | 10,000/6 | 15 | 25% | -- | 200212 | AAAAAAAACAAAAAAA, 160,423,704 |
| `ds_rank_catbal` | Reassign | 10,000/6 | 20 | -- | -- | 200212 | AAAAAAAACAAAAAAA > AAAAAAAAIAAAAAAA |
| `ds_store_cat` | Reassign | 10,000/64 | 12 | -- | -- | 200212 | AAAAAAAACAAAAAAA\|Sports, 20,906,559 |
| `ds_period_shift` | Shift | 10,000/6 | 15 | -- | 5 | 200212 | AAAAAAAAIAAAAAAA >0 |
| `ds_dup_omit` | Replay | 10,000/6 | 8 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 165,381,262 |
| `ds_avg_ticket` | Reassign | 10,000/6 | 12 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 184,689 |
| `tpch_rev_region` | Reassign | 8,113/25 | 12 | 25% | -- | 199401 | STORE_10, 668,209,726 |
| `tpch_cnt` | Reassign | 8,113/25 | 10 | -- | -- | 199401 | STORE_10, 213 |
| `syn_exact` | Reassign | 20/3--4 | 4 | -- | -- | Seed-specific | Top group, revenue minus 2,500 |
| `ds_having_evict` | Reassign | 10,000/2 | 8 | -- | -- | 200212 | AAAAAAAACAAAAAAA, 82,692,631, min. count 889 |
| `ds_window_rank` | Reassign | 10,000/6 | 20 | -- | -- | 200212 | AAAAAAAACAAAAAAA > AAAAAAAAIAAAAAAA |
| `ds_scd2_split` | SCD2 | 10,000/2 | 12 | -- | -- | 200212 | Flagship, 260,184,643 |
| `olist_thresh` | Reassign | 15,637/17 | 10 | -- | -- | 201805 | PR, 7,256,387 |
| `olist_rank_cat` | Reassign | 15,637/17 | 10 | -- | -- | 201805 | PR > RJ |
| `olist_shift` | Shift | 15,637/17 | 12 | -- | 3 | 201805 | PR, 7,407,562 |
| `olist_dup` | Replay | 15,637/17 | 10 | -- | -- | 201805 | PR, 7,445,355 |
| `olist_window` | Reassign | 15,637/17 | 16 | -- | -- | 201805 | RJ > MG |
| `olist_scd2` | SCD2 | 15,637/2 | 12 | -- | -- | 201805 | Flagship, 12,090,253 |
| `olist_full_110k` | Reassign | 110,197/17 | 10 | -- | -- | 201805 | PR > RJ |
| `uci_rank_1m` | Reassign | 34,483/24 | 10 | -- | -- | 201108 | Germany > EIRE |
| `uci_dup_1m` | Replay | 34,483/24 | 10 | -- | -- | 201108 | Germany, 1,893,245 |
| `uci_shift_2m` | Shift | 73,127/24 | 10 | -- | 3 | 201108 | Germany, 1,902,856 |
| `uci_full_530k` | Reassign | 530,100/23 | 10 | -- | -- | 201111 | France > EIRE |
| `nyc_thresh` | Reassign | 101,931/229 | 10 | -- | -- | 202512 | 161, 5,791,424 |
| `nyc_rank_cat` | Reassign | 101,931/229 | 10 | -- | -- | 202512 | 234 > 068 |
| `nyc_shift_26` | Shift | 97,518/230 | 12 | -- | 3 | 202601 | 161, 4,927,713 |
| `nyc_dup` | Replay | 101,931/229 | 10 | -- | -- | 202512 | 161, 5,832,582 |
| `nyc_window` | Reassign | 101,931/229 | 12 | -- | -- | 202512 | 068 > 163 |
| `nyc_scd2` | SCD2 | 101,931/2 | 10 | -- | -- | 202512 | Flagship, 97,579,557 |
| `uk_thresh` | Reassign | 169,662/113 | 10 | -- | -- | 202512 | SURREY, 1,000,989,229 |
| `uk_rank_cat` | Reassign | 169,662/113 | 10 | -- | -- | 202512 | SURREY > ESSEX |
| `uk_shift` | Shift | 169,662/113 | 12 | -- | 3 | 202512 | SURREY, 1,011,203,405 |
| `uk_dup` | Replay | 169,662/113 | 10 | -- | -- | 202512 | SURREY, 1,016,310,493 |
| `uk_scd2` | SCD2 | 169,662/2 | 10 | -- | -- | 202512 | Flagship, 17,729,119,065 |
| `uk_full_1m` | Reassign | 1,004,363/113 | 10 | -- | -- | 202512 | SURREY > ESSEX |
| `nyc_full_1m` | Reassign | 1,000,000/249 | 10 | -- | -- | 202512 | 230 > 236 |
| `nyc_shift_1m` | Shift | 1,000,000/248 | 12 | -- | 3 | 202601 | 161, 24,087,877 |

## Discovery rates, runtimes and edit costs on benchmark workloads

| Workload | Benchmark / operator / tier | Targeted discovery | Targeted median s | Targeted cost | Full discovery | Full median s (IQR) | Full cost | Prefix discovery | Prefix median s (IQR) | Prefix cost |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Tight 1% | DS / Reass. / Bal. | 1.0 | 0.309 | 2 | 1.0 | 1.656 (0.018) | 2 | 1.0 | 0.033 (0.001) | 2 |
| Med 4% | DS / Reass. / Bal. | 1.0 | 1.676 | 6 | 1.0 | 1.645 (0.008) | 6 | 1.0 | 0.036 (0.001) | 6 |
| Schema-Only | DS / Reass. / Schema | 1.0 | 1.699 | 5 | 1.0 | 1.339 (0.029) | 4 | 1.0 | 0.034 (0.007) | 4 |
| Strong Sub. | DS / Reass. / Sub. | 1.0 | 1.894 | 5 | 0.0 | 8.032 (0.014) | -- | 1.0 | 0.043 (0.004) | 4 |
| Rank+Cat | DS / Reass. / Cat. | 1.0 | 1.843 | 5 | 1.0 | 2.345 (0.165) | 4 | 1.0 | 0.043 (0.001) | 4 |
| Store×Cat | DS / Reass. / Bal. | 1.0 | 0.586 | 2 | 1.0 | 2.121 (0.326) | 1 | 1.0 | 0.037 (0.001) | 1 |
| AvgTicket | DS / Reass. / Bal. | 1.0 | 0.318 | 1 | 1.0 | 2.151 (0.094) | 1 | 1.0 | 0.041 (0.006) | 1 |
| DateShift | DS / Shift / Bal. | 0.0 | 8.091 | -- | 1.0 | 1.575 (0.053) | 3 | 1.0 | 0.038 (0.001) | 3 |
| Dup--Omit | DS / Dup / Bal. | 1.0 | 0.598 | 2 | 0.0 | 7.988 (0.047) | -- | 1.0 | 0.050 (0.011) | 2 |
| HAVING Evict | DS / Reass. / Bal. | 1.0 | 1.715 | 3 | 1.0 | 2.051 (0.230) | 3 | 1.0 | 0.033 (0.002) | 3 |
| Window Rank | DS / Reass. / Bal. | 0.6 | 1.990 | 9 | 1.0 | 2.206 (0.011) | 7 | 1.0 | 0.046 (0.001) | 7 |
| SCD2 Split | DS / SCD2 / Bal. | 1.0 | 2.418 | 5 | 1.0 | 0.493 (0.009) | 5 | 1.0 | 0.032 (0.002) | 5 |
| TPC-H Cnt | H(25) / Reass. / Bal. | 1.0 | 1.152 | 4 | 1.0 | 2.763 (0.534) | 4 | 1.0 | 0.036 (0.001) | 4 |
| TPC-H Reg | H(25) / Reg. / Sub. | 0.0 | 1.517 | -- | 0.0 | 8.015 (0.005) | -- | 1.0 | 0.038 (0.006) | 10 |
| Infeasible | DS / 50% Drop / Sub. | 0.0 | 1.829 | -- | 0.0 | 1.614 (0.033) | -- | 0.0 | 0.013 (0.000) | -- |

Runs use five seeds and an 8.0 s budget. DS denotes TPC-DS and H(25) denotes 25-store TPC-H. Bal., Sub., and Cat. refer to balancing, subgroup and category validation. Succ. gives the fraction of runs with a SQL-verified witness. Med. gives the median, IQR the interquartile range, and c the median edit cost. The fault operators are Reass., Shift, Dup, and SCD2. Reg. limits reassignment to the same region. A dash in the cost column denotes a run group with no verified witness. Times include runs without a witness.

## Search component ablations and stronger baselines on eight workloads

| Method | Discovery | Total (s) | SQL (s) | Solve (s) | Build probe (s) | Variables | Python memory | Median cost |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Conservation-aware greedy | 14.3% | 0.038 | 0.013 | 0.000 | -- | 0 | 4.9 MB | 1 |
| Full window | 54.3% | 4.681 | 0.013 | 1.326 | 1.170 | 120,000 | 44.1 MB | 3 |
| Full-Projection CP-SAT | 85.7% | 0.682 | 0.019 | 0.204 | 0.238 | 20,592 | 11.4 MB | 2.5 |
| Projection + capacity | 85.7% | 0.684 | 0.018 | 0.208 | 0.226 | 20,592 | 11.4 MB | 2.5 |
| Projection + hints | 85.7% | 0.819 | 0.018 | 0.215 | 0.288 | 20,592 | 11.4 MB | 2.5 |
| Ranked prefix | 100.0% | 0.037 | 0.017 | 0.003 | 0.006 | 690 | 5.1 MB | 2 |

We use five seeds per workload and an 8.0 s budget. Succ. measures discovery among feasible runs. Times, variable counts and edit costs are medians. The build probe reports the median model-construction time across the same eight workloads at seed 11 with one DuckDB thread. Total, SQL and solve summarize the five-seed runs. Python memory counts Python allocations and excludes native DuckDB and CP-SAT allocations.

## First-prefix discoveries and elapsed time with ranked and shuffled candidate orders

| Workload | Ranked first-prefix discoveries | Shuffled first-prefix discoveries | Ranked median s | Shuffled median s |
| --- | --- | --- | --- | --- |
| TPC-DS tight margin | 5/5 | 5/5 | 0.030 | 0.031 |
| TPC-DS strong subgroup | 5/5 | 3/5 | 0.033 | 0.036 |
| TPC-DS rank + category balance | 5/5 | 1/5 | 0.041 | 0.102 |
| TPC-DS period shift | 5/5 | 5/5 | 0.033 | 0.035 |
| TPC-DS replay with omission | 5/5 | 5/5 | 0.028 | 0.034 |
| Olist rank + category balance | 5/5 | 0/5 | 0.049 | 0.095 |
| UCI rank | 5/5 | 2/5 | 0.105 | 0.180 |
| All feasible workloads | 35/35 | 21/35 | 0.034 | 0.071 |

Five seeds per workload. Discovery requires verification by the 8.0 s deadline. The deliberately infeasible control is reported separately.

## Effect of the starting prefix size on discovery, runtime and edit cost

| Starting budget term | Discovery rate | First-prefix discovery | Median total (s) | Median variables | Median cost |
| --- | --- | --- | --- | --- | --- |
| 1B | 100.0% | 50.0% | 0.054 | 192.5 | 3.0 |
| 2B | 100.0% | 75.0% | 0.045 | 364.5 | 3.0 |
| 4B | 100.0% | 100.0% | 0.053 | 728.5 | 3.0 |
| 8B | 100.0% | 100.0% | 0.054 | 1,456.5 | 3.0 |

The experiment uses M=max(10,mB) in 80 runs across four workloads and five seeds. The first-prefix hit rate counts the fraction of runs solved at the starting prefix. Vars counts CP-SAT variables. Times, variable counts and edit costs are medians.

## Edit costs against full-projection CP-SAT

| Workload | Rows | Pairs | Costs matched | Full projection (s) | Ranked prefix (s) | Median cost |
| --- | --- | --- | --- | --- | --- | --- |
| `ds_margin_tight` | 8,000 | 10 | 10/10 | 0.313 | 0.034 | 2 |
| `ds_period_shift` | 8,000 | 10 | 10/10 | 0.076 | 0.037 | 3 |
| `ds_rank_catbal` | 8,000 | 10 | 10/10 | 0.752 | 0.049 | 4 |
| `ds_tier_strong` | 8,000 | 10 | 10/10 | 1.169 | 0.038 | 4 |
| `olist_rank_cat` | 15,637 | 10 | 10/10 | 0.684 | 0.059 | 2 |
| `uci_rank_1m` | 34,483 | 10 | 10/10 | 0.934 | 0.099 | 1 |

Ten seeds per workload, 60 pairs. Elapsed times and verified edit costs are medians. Cost agreement is measured against the witness returned by the full-projection model.

The manuscript's 90-pair result comes from a separate [objective-bound audit](../manifests/manuscript_projection_objective_probe.json). In that audit, all 90 full-projection solves reported optimal status and all 90 ranked-prefix costs matched the objective bound for the corresponding projected model.

## Witness discovery, runtime and edit cost for Olist and UCI Online Retail

| Workload | Rows | Operator | Targeted discovery | Full discovery | Full median s (cost) | Prefix median s (cost) |
| --- | --- | --- | --- | --- | --- | --- |
| Olist Thresh | 15,637 | Reass. | 1.0 | 1.0 | 5.088 (2) | 0.056 (2) |
| Olist Rank+Cat | 15,637 | Reass. | 1.0 | 0.8 | 6.954 (2) | 0.063 (2) |
| Olist Shift | 15,637 | Shift | 0.8 | 1.0 | 1.998 (1) | 0.045 (1) |
| Olist Dup--Omit | 15,637 | Dup | 0.6 | 0.6 | 8.018 (8) | 0.061 (4) |
| Olist Window | 15,637 | Reass. | 1.0 | 1.0 | 6.102 (3) | 0.083 (3) |
| Olist SCD2 | 15,637 | SCD2 | 1.0 | 1.0 | 0.208 (2) | 0.046 (2) |
| Olist Full | 110,197 | Reass. | 1.0 | 0.0 | 8.018 (--) | 0.164 (2) |
| UCI Rank | 34,483 | Reass. | 1.0 | 0.0 | 14.831 (--) | 0.099 (1) |
| UCI Dup--Omit | 34,483 | Dup | 0.4 | 0.0 | 8.017 (--) | 0.082 (4) |
| UCI Shift | 73,127 | Shift | 0.0 | 1.0 | 6.709 (3) | 0.110 (3) |
| UCI Full | 530,100 | Reass. | 0.0 | 0.0 | 8.089 (--) | 0.598 (2) |

Each workload uses five seeds with an 8.0 s budget. Op identifies the fault operator, and Succ. is the fraction of runs with a SQL-verified witness. The entries show median seconds followed by median edit cost c in parentheses. Ranked-Prefix CP-SAT finds a witness on every workload. A dash means no witness was found. Median times include runs without a witness. The 14.831 s for `UCI Rank` includes C++ presolve that continued past the nominal limit.

## NYC TLC and UK Land Registry results

Targeted mutation verified no cross-month date-shift witness in 15 runs.

| Workload | Rows | Operator | Greedy discovery | Targeted discovery | Full discovery | Full median s (cost) | Prefix median s (cost) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| NYC Thresh | 101,931 | Reass. | 1.0 | 1.0 | 0.0 | 8.199 (--) | 0.501 (5) |
| NYC Rank+Cat | 101,931 | Reass. | 0.0 | 1.0 | 0.0 | 8.184 (--) | 0.477 (3) |
| NYC NY-Shift | 97,518 | Shift | 1.0 | 0.0 | 0.0 | 8.498 (--) | 0.156 (4) |
| NYC Dup--Omit | 101,931 | Dup | 0.0 | 0.0 | 0.0 | 8.190 (--) | 0.290 (8) |
| NYC Window | 101,931 | Reass. | 1.0 | 1.0 | 0.0 | 8.363 (--) | 0.668 (4) |
| NYC SCD2 | 101,931 | SCD2 | 0.0 | 1.0 | 1.0 | 3.221 (9) | 0.148 (9) |
| NYC Full Rank | 1,000,000 | Reass. | 0.0 | 1.0 | 0.0 | 8.142 (--) | 1.445 (3) |
| NYC Full Shift | 1,000,000 | Shift | 1.0 | 0.0 | 0.0 | 8.014 (--) | 1.092 (5) |
| UK Thresh | 169,662 | Reass. | 1.0 | 1.0 | 0.0 | 8.099 (--) | 0.386 (1) |
| UK Rank+Cat | 169,662 | Reass. | 1.0 | 1.0 | 0.0 | 8.073 (--) | 0.513 (1) |
| UK Shift | 169,662 | Shift | 1.0 | 0.0 | 0.0 | 13.577 (--) | 0.243 (7) |
| UK Dup--Omit | 169,662 | Dup | 0.0 | 0.6 | 0.0 | 8.298 (--) | 0.335 (4) |
| UK SCD2 | 169,662 | SCD2 | 0.0 | 1.0 | 0.0 | 54.452 (--) | 0.259 (2) |
| UK Full Rank | 1,004,363 | Reass. | 1.0 | 1.0 | 0.0 | 8.096 (--) | 1.217 (1) |

NYC data cover October 2025--January 2026; UK data cover January--December 2025. Five seeds; 8.0 s budget. Greedy, Targeted, and Full Succ. report discovery fractions; Ranked-Prefix CP-SAT succeeds on all workloads. Times are medians with median edit cost c in parentheses. Reass., Shift, Dup, and SCD2 identify fault operators. A dash indicates no witness. Median elapsed times cover all runs, including time spent in presolve beyond the cutoff.

## Witness search with a joint budget for store reassignment and date shifts

| Workload | Reassignment cost | Shift cost | Full discovery | Full median s | Prefix discovery | Prefix median s | Prefix cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ds_mixed` | 6 | -- (0%) | 1.0 | 5.497 | 1.0 | 0.032 | 6 |
| `olist_mixed` | 3 | 4 | 0.8 | 8.521 | 1.0 | 0.042 | 2 |

Each workload uses five seeds and an 8.0 s budget. Reass. c and Shift c give median costs when edits are limited to the named operator. Succ. is the fraction of runs that find a witness. Runtimes and joint costs are medians. Date shifting alone finds no witness for `ds_mixed`.

## Fault detection and false-positive rates for the same-batch SQL guards

| Mechanism (suite) | Primary trigger or status | Alert rate (n) | Median s |
| --- | --- | --- | --- |
| `reassign_store` (Bench) | `store_share_band` | 100.0% (8) | 0.011 |
| `date_shift` (Bench) | `store_share_band` | 100.0% (4) | 0.011 |
| `dup_omit` (Bench) | `replay_dup_spike` | 100.0% (4) | 0.011 |
| Benign (Bench) | None triggered | 0.0% (20) | 0.013 |
| `reassign_store` (Olist and UCI) | `store_share_band` | 100.0% (10) | 0.014 |
| `date_shift` (Olist and UCI) | 3-rule: no alert; 4-rule: `boundary_flux` | 0.0% → 100.0% (10) | 0.016 / 0.041 |
| `dup_omit` (Olist and UCI) | `replay_dup_spike` | 100.0% (10) | 0.015 |
| Benign (Olist and UCI) | None triggered (3-Rule & 4-Rule) | 0.0% (20) | 0.032 / 0.041 |
| 3-rule total (46 faults) | Share band, edge density, replay | 78.3% (36/46) | 0.014 |
| 4-rule total (46 faults) | Includes 10 regression cases | 100.0% (46/46) | 0.041 |
| NYC TLC held-out faults | Three rules → four rules | 10/15 → 15/15 | -- |
| UK Land Registry held-out faults | Three rules → four rules | 10/15 → 15/15 | -- |
| NYC and UK benign | Replay multiplicity | 5/20 | -- |

Bench identifies benchmark data. Benign cases use ±1.5% batch noise, and Olist and UCI date shifts aim for 1--2% decision flips. The three-rule suite checks revenue share, boundary density and replay multiplicity. The fourth rule measures net boundary flux. Arrows track changes after that rule was added, and pairs of times refer to the three- and four-rule suites. Alerts count as detections on fault cases and as false positives on benign cases. The ten Olist and UCI date shifts without alerts under the three-rule suite serve as regression tests for the fourth rule.

## False alarms across clean monthly transitions

| Dataset | Transitions | Static false positives | Adaptive false positives | Median band | New fault alerts |
| --- | --- | --- | --- | --- | --- |
| Olist (201803--201805) | 15 | 73.3% (11/15) | 26.7% (4/15) | ± 22.7% | 5/15 |
| UCI Online Retail (201108--201111) | 20 | 100.0% (20/20) | 10.0% (2/20) | ± 56.7% | 0/15 |
| NYC TLC Taxi (202512--202601) | 10 | 90.0% (9/10) | 90.0% (9/10) | ± 4.8% | 0/15 |
| UK Land Registry (202503--202512) | 50 | 78.0% (39/50) | 24.0% (12/50) | ± 10.6% | 0/15 |

FP gives the false-positive rate and the parentheses show counts. The static band uses ±2.5%. The adaptive band uses max(2.5%,3·MAD/median), with MAD denoting the median absolute deviation. The final column counts regenerated, verified fault cases that triggered a new adaptive-band alarm.
