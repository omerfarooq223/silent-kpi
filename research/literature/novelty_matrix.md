# Gate G1 Novelty Matrix & Reduction Summary

| Prior Work | Venue & Year | Primary Input | Varied / Synthesized | Solver / Mechanism | Exact Difference vs. SilentKPI |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Meliou et al.~\cite{meliou2011tracing} | ACM SIGMOD 2011 | Faulty DB $D_{\text{obs}}$, views $\Psi$ | Repair contingency $\Gamma$ | Boolean CNF / Max-SAT | Post-hoc repair vs. forward ETL fault search under arithmetic conservation & inequality boundaries |
| Shah et al.~\cite{shah2011generating} | IEEE ICDE 2011 | Schema $S$, query mutants $\mathcal{M}(Q)$ | Fresh micro-DB $D_{\text{syn}}$ | First-order query constraints | Varies $Q$ on fresh tiny DB vs. fixes $Q,V,H$ and perturbs populated warehouse $D$ under cost $c(D,D')$ |
| Miao et al.~\cite{miao2019explaining} | ACM SIGMOD 2019 | Large DB $D$, $Q_1(D)\neq Q_2(D)$ | Row subset $D' \subseteq D$ | Provenance + SMT/ILP | Subset deletion fails exact balancing ($H_{\text{cnt}}(D')=H_{\text{cnt}}(D)$); SilentKPI uses rewrites/shifts/dup-omit |
| Galhotra et al.~\cite{galhotra2022dataprism} | ACM SIGMOD 2022 | Data profiles + black-box system | Profile interventions | Causal profile search | Intervenes on coarse column stats vs. SQL-verified row edits satisfying exact FKs & sums |
| Chen et al.~\cite{chen2025autotest} | ACM SIGMOD 2025 | Table corpora | Learned SDCs | Statistical domain testing | Single-table anomaly detection vs. adversarial stress-testing across multi-tier validation suites |
| Homayouni et al.~\cite{homayouni2024etl} | IEEE QRS-C 2024 | Operational ETL pipelines | Functional & balancing tests | Empirical ETL test taxonomy | Documents balancing blind spots manually; SilentKPI automates minimal SQL witness discovery |
