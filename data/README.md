# Data provenance

All numbers in the paper are produced by `run_evaluation.py` from the files in `data/raw/`.
Run `python3 run_evaluation.py` to regenerate every figure, table and the LaTeX macros
(`generated/results.tex`). Derived CSVs are written to `data/results/`.

| File | Source repository / branch | Path | Content |
|------|---------------------------|------|---------|
| `v22_10_ue_results_50.csv`, `v23_11_ue_results_50.csv`, `v25_10_ue_results_50.csv` | `saishresphd/openran-version`, branch `working_v25`, commit `3fdeaeb036ece9836d34139dec3c3e5cbc30e839` | `results/ver_eval/<stack>/ue_results_50.csv` | One row per UE, measured while `n_attached` UEs were running (UEs started one at a time). Ping, iperf3 DL at 18 offered rates, turbostat/RAPL host power, CPU. Protocol: `run_v25.py` in the same repository. |
| `master_accumulation.csv` | `saishresphd/POWDER-Load-Balancing`, branch `110-ue-scale` | `results/ue50_60_experiment/` | 11 measured single-UE migrations gNB1 -> gNB2 (UE 50..60): power on both hosts, detach and reattach time. |
| `handover_events.csv` | same | `results/ue50_experiment/` | Timeline of one cold start migration (T0..T6). |
| `accum_ramp_per_ue_count.csv` | local copy of `saishresphd/POWDER-Load-Balancing` (the public repository now returns 404; only `openran-version` is public) | `results/accum_ramp_experiment/dataset_per_ue_count.csv` | CPU package power against attached UE count. Only the measured and zero UE baseline rows are kept (31 rows, nothing interpolated). Gives the approximate idle floor (about 15 W with no UE, about 22 W from 15 UEs) and about 0.2 W per attached idle UE. Package power only, noisy zero UE baseline. |
| `bpea_load_balancing.py` | `saishresphd/openran-version` | `scripts/working_oai/` | Original BPEALB implementation, kept for reference. |

## Files deliberately NOT used

The following files in `openran-version` were committed together on 2 Oct and are not raw
measurements (they contain per-UE columns overwritten by formulas, and no handover logs):
`lb_unmanaged/standard_3gpp/bpea_proposed_ue_results_50.csv`, `openran_lb_publication_dataset_50ue.csv`,
`lb_comparison_summary.csv`, `lb_comparison_time_series.csv`, `oai_lb_time_series.csv`.
See `AUDIT_AND_STRATEGY.md`.

## Measured versus modelled

* **Measured:** delivered rate, ping RTT, host power and CPU as a function of attached UEs (three srsRAN versions: v22.10, v23.11, v25.10; OpenAirInterface is not used);
  K = 1 migration power, detach and reattach time.
* **Trace driven (modelled):** every outcome for K > 1 (SLA share, mean rate, system power). Each cell
  is assumed to follow the measured single host response curve at its own UE count.
* **Predicted (trace driven):** the CPU saving of the PAC-ORAN style mode is computed from the raw
  columns `gnb_ts_busy_pct`, `gnb_ts_irq`, `gnb_ts_ipc` and `gnb_rapl_total_w` of each stack (function
  `Stack.pac_rule` in `run_evaluation.py`) and learned by the ensemble as a fifth target. No run parked
  cores, so it is a model, not a measurement. Modelling choices: thresholds are moving averages over
  `PAC_WIN = 5` UE counts up to the largest SLA feasible load, `CPU_MAX = 80 %`, and power linear in per
  core load between the idle floor and the reference. No numbers from other papers are used.
* **Approximate:** the idle power of a powered target host. The model uses `p_sb = p(1)` (24.9 W on v25.10);
  the measured gNB2 with one UE draws 21.65 W, and the accumulation run gives the package power values above.
* **Trace driven also covers:** the CPU saving mode and consolidation of an active target.
* **Not measured:** PRB utilisation (`ran_dl_prb` is 0 for all srsRAN rows), RAM before/after migration,
  any two host run with K > 1, repeated runs.
