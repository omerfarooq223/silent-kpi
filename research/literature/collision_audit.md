# Gate G1 — Direct Collision Audit & Novelty Boundary

This document executes **Gate G1** of `Datawarehouse Proposal.pdf` (Section 4.4 and Section 13): reconstructing the formal models of the closest prior work, testing whether SilentKPI reduces directly to any existing formulation, and defining the precise algorithmic boundary that must hold in Gate G3.

---

## 1. Formal Reconstruction of Closest Prior Works

### 1.1 Meliou et al. (SIGMOD 2011) — View-Conditioned Causality
- **Problem inputs:** An already-corrupted observed database $D_{\text{obs}}$, query/view transformation $\Phi$, observed outputs $z = \Phi(D_{\text{obs}})$, and contextual ground-truth observations $\Psi$ specifying which views are known to be right vs. wrong.
- **Optimization / search space:** Find minimal contingency tuple set $\Gamma \subseteq X \setminus X_i$ and counterfactual repair values $(x_i', \gamma')$ that restore the erroneous view to its expected value $z^*$ while keeping $\Psi$ intact. Responsibility is $\rho_{X_i} = 1 / (|\Gamma| + 1)$.
- **Solver mechanism:** Translates relational provenance of SPJU transformations into Boolean CNF and calls SAT / Weighted Partial Max-SAT solvers.
- **Reduction check against SilentKPI:**
  - *Surface overlap:* Both hold a set of views/checks fixed ($\Psi$ vs. $V \cup H$) while changing a target output.
  - *Structural non-equivalence:*
    1. **Repair vs. Adversarial Fault Synthesis:** VC causality begins with a known error in $z$ and searches backward for input repairs. SilentKPI begins with a *clean* reference warehouse $D$ and searches forward in an explicit ETL fault grammar $E(D)$ for minimal corruptions $D' \in E(D)$ that *evade* $V \cup H$ while flipping a downstream discrete decision $f(Q(D')) \neq f(Q(D))$.
    2. **Arithmetic Aggregates & Boundary Inequalities:** VC causality encodes Boolean relational provenance in CNF. SilentKPI requires `SUM`/`COUNT`/ratio preservation ($\|H(D') - H(D)\| \le \eta$) coupled with inequality thresholds ($A_g(D') < \tau$ vs. $\ge \tau$) or pairwise rank reversals ($A_a(D') > A_b(D')$), which induce arithmetic conservation flows rather than pure tuple-presence provenance.

### 1.2 Shah et al. (ICDE 2011, XData) — Constraint-Based SQL Mutant Data Generation
- **Problem inputs:** Relational schema $S$, a reference SQL query $Q$, and a syntactic mutant catalog $\mathcal{M}(Q)$ (join-type swaps, comparison operator edits, `GROUP BY`/aggregate bugs).
- **Optimization / search space:** Synthesize a minimal fresh database $D_{\text{syn}}$ from schema constraints such that $Q(D_{\text{syn}}) \neq Q'(D_{\text{syn}})$ for mutant $Q' \in \mathcal{M}(Q)$.
- **Reduction check against SilentKPI:**
  - *Surface overlap:* Both translate SQL + schema constraints into solver constraints to witness an SQL output difference.
  - *Structural non-equivalence:*
    1. **Fixed Data/Mutated Query vs. Fixed Query/Mutated Data:** XData mutates $Q$ and invents a handful of fresh tuples from scratch. SilentKPI fixes $Q, V, H$ and perturbs an existing populated warehouse $D$ under operational fault costs $c(D, D')$.
    2. **Coupled Conservation Flows:** Killing an isolated SQL mutant never imposes global aggregate conservation $\|H(D') - H(D)\| \le \eta$ against a large existing baseline $H(D)$. In SilentKPI, changing one group's aggregate forces compensating edits elsewhere to preserve $H(D)$.

### 1.3 Miao et al. (SIGMOD 2019, RATest) — Explaining Wrong Queries Using Small Examples
- **Problem inputs:** A large populated database $D$ and two inequivalent queries $Q_1, Q_2$ with $Q_1(D) \neq Q_2(D)$.
- **Optimization / search space:** Find a **subset** $D' \subseteq D$ minimizing $|D'|$ subject to $Q_1(D') \neq Q_2(D')$ (NP-hard; uses provenance and SMT/ILP).
- **Reduction check against SilentKPI:**
  - *Structural non-equivalence:* RATest restricts $D'$ to pure tuple deletion ($D' \subseteq D$). Under exact global reconciliation ($\|H(D') - H(D)\| = 0$ on `SUM` and `COUNT`), pure deletion from positive-valued fact rows leaves the search space **empty**. SilentKPI operates over value/FK rewrites, date shifts, and paired duplication–omission within $E(D)$.

### 1.4 Galhotra et al. (SIGMOD 2022, DataPrism), Chen et al. (SIGMOD 2025, Auto-Test), and Homayouni et al. (IEEE QRS-C 2024)
- **DataPrism:** Performs causal interventions at the *distributional profile* level (missingness fraction, skew, cardinality) to explain black-box system degradation; it does not synthesize row-level SQL-verified witnesses satisfying exact relational keys and balancing equations.
- **Auto-Test:** Learns semantic-domain constraints (SDCs) automatically from corpora to catch single-table/column data errors. SilentKPI is complementary: we include stronger subgroup/semantic assertions (the class Auto-Test and ETL validators produce) inside $V$ to test *which* validation tiers still admit compensating errors.
- **Homayouni et al. (QRS-C 2024):** Classifies and empirically evaluates functional and balancing ETL tests on real warehouses. Their finding that balancing tests can miss misattributed records directly motivates SilentKPI's automated counterexample stress-tester.

---

## 2. Summary Novelty Matrix

| Dimension | Meliou '11 (VC Causality) | Shah '11 (XData) | Miao '19 (RATest) | Galhotra '22 (DataPrism) | Chen '25 (Auto-Test) | **SilentKPI (Ours)** |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Fixed vs. Varied** | Fixed $D_{\text{obs}}$, query $\Phi$ | Fixed $S$, mutated $Q'$ | Fixed $Q_1 \neq Q_2$, subset $D' \subseteq D$ | Varied profile stats | Learned SDC rules | Fixed $Q, V, H, f$; mutated $D' \in E(D)$ |
| **Direction** | Post-hoc repair/blame | Synthetic test generation | Counterexample minimization | Root-cause diagnosis | Error detection | Forward adversarial stress test |
| **Search Space** | Tuple contingency $\Gamma$ | Small fresh DB ($<10$ rows) | Row subset ($D' \subseteq D$) | Distribution profiles | Column/table domains | Cost-bounded ETL fault grammar $E(D)$ |
| **Balancing / Flow** | Optional Boolean view | None | None (fails $\eta=0$) | None | Statistical/semantic | Linear conservation $\|H(D') - H(D)\| \le \eta$ |
| **Target Trigger** | View error $z \neq z^*$ | $Q(D') \neq Q'(D')$ | $Q_1(D') \neq Q_2(D')$ | System perf/failure | Constraint violation | BI decision flip $f(Q(D')) \neq f(Q(D))$ |

---

## 3. Gate G1 Verdict & Hypothesis for Gate G3

1. **Verdict:** SilentKPI does **not** trivially reduce to VC causality [1], XData [2], or RATest [3]. No prior formulation solves forward, cost-minimized warehouse corruption inside an ETL fault grammar subject simultaneously to validation pass ($V$), aggregate conservation ($\|H(D')-H(D)\| \le \eta$), and downstream decision inversion ($f(Q(D')) \neq f(Q(D))$).
2. **Surviving Algorithmic Risk (Must Test in Gate G3):** A generic SMT or CP-SAT encoding (`V1`) given the exact same constraints $V, H, f, E(D)$ *can* express this problem directly. Therefore, SilentKPI's algorithmic contribution (`V2`) stands or falls on whether **Relational Dependency Projection + Group-Flow Conservation Decomposition** demonstrably outperforms generic row-level `V1` on fair identical budgets across realistic warehouse scales (and/or yields a provably sound pruning reduction from $O(|Fact|)$ variables to $O(|Groups|)$ flow variables).
