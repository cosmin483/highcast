# Machine-learning lifecycle

## Problem

For a station and a day D, predict the probability that the official highest temperature falls in each
of the market's ranges (e.g. 48–49 °F). Predictions are made before D starts at the station.

The model predicts a **distribution**: a most likely value μ and an uncertainty σ (normal distribution,
in °C). The probability of a range [lo, hi] in whole degrees is P(lo − 0.5 ≤ X < hi + 0.5) after
converting to the market's unit, which matches how the official reading is rounded.

## Features (`highcast/features.py`)

| Feature | Meaning |
|---|---|
| `fc_<model>` | each weather model's forecast maximum for D, issued ~24 h ahead |
| `ens_mean`, `ens_spread`, `n_models` | average of the models, their disagreement, how many were available |
| `doy_sin`, `doy_cos` | time of year as a smooth cycle |
| `recent_bias` | the station's average forecast error over D−9…D−2 |
| station | one-hot (Ridge) or categorical (gradient boosting) |

`recent_bias` deliberately skips D−1: when D is predicted, D−1 has not finished, so using it would leak
information that isn't available live. A unit test checks this.

## Candidates (`highcast/models.py`)

| Name | What |
|---|---|
| `raw_ensemble` | average of the weather models, unchanged (baseline) |
| `best_single` | ECMWF alone, unchanged (baseline) |
| `ridge` | Ridge regression with cross-validated regularisation: a linear correction per station |
| `gbm` | HistGradientBoostingRegressor with early stopping: non-linear corrections |

σ is estimated per station from out-of-fold residuals (time-series cross-validation, so every residual
comes from a model trained only on earlier days), shrunk toward the overall σ when a station has little
data.

## Evaluation

The most recent `HOLDOUT_DAYS` (60) days are held out. Every candidate is trained on the earlier days
and scored on the holdout:

- **CRPS** (continuous ranked probability score, °C): scores the whole distribution; used to choose.
- **MAE / RMSE / bias** of μ.
- **Exact whole degree** and **within 2°** after rounding, in the market's unit.
- **80% interval coverage**: should be ≈ 80%; lower means overconfident.
- **Reliability**: predicted probabilities of 2-degree ranges against how often they happened.
- **Against the market**: on settled markets in the holdout period, log loss and Brier score of the
  model and of the market prices at 12:00 local time the day before, plus a backtest of the
  paper-betting rule including a 1¢ spread.

## Lifecycle

1. Weekly (Sunday 03:00 UTC by default), the worker downloads the latest price history and runs
   `train_and_select()`.
2. The best candidate by CRPS is refitted on all data (including the holdout) and saved to
   `models/<version>.joblib`; `model_runs` records every candidate's scores, and the winner becomes the
   champion.
3. The holdout predictions are stored in `evaluations`, so the dashboard can show genuinely
   out-of-sample forecasts next to what happened.
4. A Markdown report is written to `reports/model-<version>.md` and is linked from the dashboard.
5. Live predictions are stored in `predictions` with the model version, and later compared with the
   observed highs ("live record").

## Known limitations

- Training uses archived forecasts issued 24 h ahead; live predictions use the latest run, which can be
  slightly more accurate. The live record shows the effect.
- σ is per station, so it does not yet widen on days when the weather models disagree. A natural next
  step is to model σ as a function of `ens_spread`.
- Archived forecasts start in early 2024, so extremes are underrepresented.
- Paper-bet results ignore fees and assume the best ask was available for the full stake.
