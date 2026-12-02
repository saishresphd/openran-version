# BPEALB ensemble for Open RAN load balancing: reproduction code

This repository holds the code and raw logs behind the paper. One script does both the model
training and the result generation, so every number, table and figure in the paper can be
rebuilt from the raw logs.

## Run

    pip install -r requirements.txt
    python3 run_evaluation.py        # about 30 s

Or open `bpealb_reproduce.ipynb` in Google Colab.

## What the script does

1. Reads the raw logs in `data/raw/` (three srsRAN versions, 50 UEs each, plus migration and idle-power runs).
2. Trains the ridge (cubic), random forest and gradient boosting models for rate, latency, power, CPU load and CPU saving.
   The ensemble is the plain mean of the members. Ridge is not a member of the CPU saving ensemble.
3. Scores them with blocked 10-fold cross validation and leave-one-srsRAN-version-out (LOSO).
4. Runs the BPEALB, 3GPP, consolidation and no-action candidates, and selects one.
5. Writes everything to disk.

## Outputs

| Path | Content |
|------|---------|
| `data/results/predictor_accuracy.csv` | R2, MAE, RMSE, MAE as % of mean and range, LOSO R2 for every model and target |
| `data/results/cv_diagnostics.csv` | Error share per UE block, shuffled-fold R2, cross-version R2 |
| `data/results/scenarios.csv`, `k_sweep.csv`, `stack_summary.csv`, `weight_sensitivity.csv`, `k1_migrations.csv`, `scaling_summary.csv` | Controller results |
| `generated/results.tex`, `generated/tab_*.tex` | LaTeX macros and tables used by the paper |
| `figures/` | Stand-alone plots, PNG and PDF |

## Data provenance

See `data/README.md`. The raw files come from the POWDER testbed runs. Each stack was measured once.
