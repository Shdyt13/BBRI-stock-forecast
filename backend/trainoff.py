import json
import os
import pickle
import platform
import time
from datetime import datetime

import numpy as np
import pandas as pd
import sklearn
from pandas.tseries.offsets import BDay
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import GridSearchCV, TimeSeriesSplit
from sklearn.svm import SVR
from sklearn.tree import export_text

from ml_pipeline import (
    FEATURES,
    clean_float,
    create_next_day_target,
    preprocess_data,
    scale_features,
    select_features,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATASET_DIR = os.path.join(BASE_DIR, "dataset")
MODELS_DIR = os.path.join(BASE_DIR, "models")

TRAINING_CSV_PATH = os.path.join(DATASET_DIR, "Data_Training.csv")
TESTING_CSV_PATH = os.path.join(DATASET_DIR, "Data_Testing.csv")
TRAINING_PROCESSED_PATH = os.path.join(MODELS_DIR, "training_processed.csv")
TESTING_PROCESSED_PATH = os.path.join(MODELS_DIR, "testing_processed.csv")

SVR_PARAM_GRID = {
    "C": [0.1, 1, 10, 100],
    "epsilon": [0.01, 0.1, 0.2],
    "gamma": ["scale", "auto"],
}

RF_PARAM_GRID = {
    "n_estimators": [50, 100],
    "max_depth": [None, 10, 20],
    "min_samples_split": [2, 5],
}


def load_csv_file(filepath: str) -> pd.DataFrame:
    """Membaca file CSV dan memvalidasi struktur kolom sama seperti backend/main.py."""
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"File dataset tidak ditemukan: {filepath}")

    df = pd.read_csv(filepath, encoding="utf-8-sig")
    df.columns = df.columns.astype(str).str.strip()

    if (
        "Date" not in df.columns
        and len(df.columns) > 1
        and str(df.columns[0]).strip().lower() in {"price", "ticker"}
        and len(df) >= 2
        and str(df.iloc[0, 0]).strip().lower() == "ticker"
        and str(df.iloc[1, 0]).strip().lower() == "date"
    ):
        df = df.iloc[2:].copy()
        df.columns = ["Date", *df.columns[1:]]

    missing_columns = [col for col in ["Date", *FEATURES] if col not in df.columns]
    if missing_columns:
        raise ValueError(
            f"File {filepath} tidak memiliki kolom wajib: {', '.join(missing_columns)}"
        )

    if df.empty:
        raise ValueError(f"File {filepath} kosong.")

    return df


def sanitize_scalar(val):
    """Mengubah nilai NumPy/Pandas/NaN menjadi tipe Python standar aman JSON."""
    if val is None:
        return None
    if isinstance(val, (pd.Timestamp, datetime)):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (np.integer,)):
        return int(val)
    if isinstance(val, (np.floating, float)):
        if np.isnan(val) or np.isinf(val):
            return None
        return float(val)
    if isinstance(val, (np.bool_, bool)):
        return bool(val)
    if pd.isna(val):
        return None
    return val


def df_to_records(df: pd.DataFrame, round_digits: int = 6) -> list:
    """Mengonversi DataFrame menjadi list of dicts yang bersih untuk JSON."""
    records = []
    for _, row in df.iterrows():
        item = {}
        for col in df.columns:
            val = row[col]
            if isinstance(val, (np.floating, float)) and not (np.isnan(val) or np.isinf(val)):
                item[str(col)] = round(float(val), round_digits)
            else:
                item[str(col)] = sanitize_scalar(val)
        records.append(item)
    return records


def describe_numeric_df(df: pd.DataFrame, cols: list) -> list:
    """Menghasilkan ringkasan statistik ala df.describe() untuk ditampilkan sebagai tabel."""
    desc = df[cols].describe().T
    rows = []
    for feat, row in desc.iterrows():
        rows.append(
            {
                "feature": str(feat),
                "count": int(row["count"]),
                "mean": round(float(row["mean"]), 4),
                "std": round(float(row["std"]), 4),
                "min": round(float(row["min"]), 4),
                "p25": round(float(row["25%"]), 4),
                "p50": round(float(row["50%"]), 4),
                "p75": round(float(row["75%"]), 4),
                "max": round(float(row["max"]), 4),
            }
        )
    return rows


def compute_series_stats(series: pd.Series) -> dict:
    """Menghitung statistik ringkas untuk sebuah Series numerik."""
    clean_s = series.dropna()
    return {
        "count": int(len(clean_s)),
        "min": clean_float(clean_s.min()),
        "max": clean_float(clean_s.max()),
        "mean": clean_float(clean_s.mean()),
        "std": clean_float(clean_s.std()),
        "median": clean_float(clean_s.median()),
    }


def compute_regression_metrics(actual: np.ndarray, predicted: np.ndarray) -> dict:
    """Menghitung MAE, RMSE, dan R2 pada skala harga penutupan (Rupiah)."""
    return {
        "MAE": clean_float(mean_absolute_error(actual, predicted)),
        "RMSE": clean_float(np.sqrt(mean_squared_error(actual, predicted))),
        "R2": clean_float(r2_score(actual, predicted)),
    }


def compute_residual_stats(actual: np.ndarray, predicted: np.ndarray) -> dict:
    """Menghitung statistik error/residual prediksi harga penutupan (Rupiah)."""
    errors = predicted - actual
    abs_errors = np.abs(errors)
    pct_errors = np.where(actual != 0, (abs_errors / actual) * 100.0, 0.0)
    return {
        "mean_error": clean_float(np.mean(errors)),
        "std_error": clean_float(np.std(errors)),
        "min_abs_error": clean_float(np.min(abs_errors)),
        "median_abs_error": clean_float(np.median(abs_errors)),
        "max_abs_error": clean_float(np.max(abs_errors)),
        "mape_percent": clean_float(np.mean(pct_errors)),
    }


def extract_cv_results(grid: GridSearchCV, n_splits: int = 5) -> list:
    """Mengekstrak seluruh baris hasil GridSearchCV diurutkan dari rank terbaik."""
    cv = grid.cv_results_
    n_candidates = len(cv["params"])
    rows = []
    for i in range(n_candidates):
        raw_params = {}
        for k, v in cv["params"][i].items():
            raw_params[str(k)] = None if v is None else sanitize_scalar(v)

        mean_neg_mse = float(cv["mean_test_score"][i])
        mean_mse = -mean_neg_mse
        std_mse = float(cv["std_test_score"][i])
        mean_rmse = float(np.sqrt(max(0.0, mean_mse)))

        row = {
            "candidate_index": int(i),
            "rank": int(cv["rank_test_score"][i]),
            "params": raw_params,
            "mean_mse": clean_float(mean_mse),
            "std_mse": clean_float(std_mse),
            "mean_rmse": clean_float(mean_rmse),
            "mean_fit_time_s": clean_float(cv["mean_fit_time"][i]),
            "is_best": bool(i == grid.best_index_),
        }
        for s in range(n_splits):
            key = f"split{s}_test_score"
            if key in cv:
                row[f"split{s}_mse"] = clean_float(-float(cv[key][i]))
        rows.append(row)

    rows.sort(key=lambda r: (r["rank"], r["candidate_index"]))
    return rows


def fit_and_audit_scenario(
    X_train: pd.DataFrame,
    y_train: pd.Series,
    X_test: pd.DataFrame,
    y_test: pd.Series,
    prev_close_test: pd.Series,
    feature_names: list,
) -> dict:
    """Melatih SVR & Random Forest via GridSearchCV+TimeSeriesSplit lalu mengaudit hasil lengkapnya."""
    tscv = TimeSeriesSplit(n_splits=5)

    # A. SUPPORT VECTOR REGRESSION (SVR)
    t_svr = time.time()
    svr = SVR(kernel="rbf")
    svr_grid = GridSearchCV(
        estimator=svr,
        param_grid=SVR_PARAM_GRID,
        cv=tscv,
        scoring="neg_mean_squared_error",
        n_jobs=-1,
    )
    svr_grid.fit(X_train, y_train)
    svr_duration = round(time.time() - t_svr, 3)
    svr_best = svr_grid.best_estimator_

    # Inspeksi atribut estimator SVR terlatih secara aman
    n_sv = int(svr_best.n_support_[0]) if hasattr(svr_best, "n_support_") and len(svr_best.n_support_) > 0 else int(len(getattr(svr_best, "support_", [])))
    intercept_val = clean_float(svr_best.intercept_[0]) if hasattr(svr_best, "intercept_") else 0.0
    eff_gamma_raw = getattr(svr_best, "_gamma", None)
    if eff_gamma_raw is None:
        if svr_best.gamma == "scale":
            x_var = float(np.var(X_train.values))
            eff_gamma_raw = 1.0 / (X_train.shape[1] * x_var) if x_var > 0 else 0.0
        elif svr_best.gamma == "auto":
            eff_gamma_raw = 1.0 / X_train.shape[1]
        else:
            eff_gamma_raw = svr_best.gamma

    svr_best_details = {
        "model_repr": str(svr_best),
        "C": sanitize_scalar(svr_best.C),
        "epsilon": sanitize_scalar(svr_best.epsilon),
        "gamma": str(svr_best.gamma),
        "effective_gamma": clean_float(eff_gamma_raw),
        "n_support_vectors": n_sv,
        "support_vector_ratio_pct": round((n_sv / len(X_train)) * 100.0, 2),
        "intercept_b": intercept_val,
        "n_features_in": int(getattr(svr_best, "n_features_in_", len(feature_names))),
    }

    svr_cv_rows = extract_cv_results(svr_grid, n_splits=5)

    # B. RANDOM FOREST REGRESSOR (RFR)
    t_rf = time.time()
    rf = RandomForestRegressor(random_state=42)
    rf_grid = GridSearchCV(
        estimator=rf,
        param_grid=RF_PARAM_GRID,
        cv=tscv,
        scoring="neg_mean_squared_error",
        n_jobs=-1,
    )
    rf_grid.fit(X_train, y_train)
    rf_duration = round(time.time() - t_rf, 3)
    rf_best = rf_grid.best_estimator_

    tree_depths = [int(est.get_depth()) for est in rf_best.estimators_]
    tree_leaves = [int(est.get_n_leaves()) for est in rf_best.estimators_]
    rf_importances = {
        str(col): round(clean_float(imp), 6)
        for col, imp in zip(feature_names, rf_best.feature_importances_)
    }

    rf_best_details = {
        "model_repr": str(rf_best),
        "n_estimators": int(rf_best.n_estimators),
        "max_depth": sanitize_scalar(rf_best.max_depth),
        "min_samples_split": int(rf_best.min_samples_split),
        "tree_depth_min": int(min(tree_depths)),
        "tree_depth_mean": round(float(np.mean(tree_depths)), 2),
        "tree_depth_max": int(max(tree_depths)),
        "avg_leaf_nodes": round(float(np.mean(tree_leaves)), 2),
        "feature_importances": rf_importances,
        "n_features_in": int(getattr(rf_best, "n_features_in_", len(feature_names))),
    }

    rf_cv_rows = extract_cv_results(rf_grid, n_splits=5)

    # C. PREDIKSI LOG RETURN & KONVERSI KE RUPIAH
    svr_pred_log = svr_best.predict(X_test)
    rf_pred_log = rf_best.predict(X_test)

    actual_close = prev_close_test.values * np.exp(y_test.values)
    svr_pred_close = prev_close_test.values * np.exp(svr_pred_log)
    rf_pred_close = prev_close_test.values * np.exp(rf_pred_log)

    metrics = {
        "SVR": compute_regression_metrics(actual_close, svr_pred_close),
        "RandomForest": compute_regression_metrics(actual_close, rf_pred_close),
    }

    svr_best_mse = clean_float(-svr_grid.best_score_)
    rf_best_mse = clean_float(-rf_grid.best_score_)

    return {
        "metrics": metrics,
        "svr_pred_log": svr_pred_log,
        "rf_pred_log": rf_pred_log,
        "svr_pred_close": svr_pred_close,
        "rf_pred_close": rf_pred_close,
        "svr_best": svr_best,
        "rf_best": rf_best,
        "svr_best_params": {k: sanitize_scalar(v) for k, v in svr_grid.best_params_.items()},
        "rf_best_params": {k: sanitize_scalar(v) for k, v in rf_grid.best_params_.items()},
        "svr_audit": {
            "duration_s": svr_duration,
            "total_candidates": int(len(svr_cv_rows)),
            "total_fits": int(len(svr_cv_rows) * 5),
            "best_index": int(svr_grid.best_index_),
            "best_score_neg_mse": clean_float(svr_grid.best_score_),
            "best_cv_mse": svr_best_mse,
            "best_cv_rmse": clean_float(np.sqrt(max(0.0, svr_best_mse))),
            "refit_time_s": clean_float(getattr(svr_grid, "refit_time_", 0.0)),
            "best_params": {k: sanitize_scalar(v) for k, v in svr_grid.best_params_.items()},
            "best_model_details": svr_best_details,
            "cv_results": svr_cv_rows,
        },
        "rf_audit": {
            "duration_s": rf_duration,
            "total_candidates": int(len(rf_cv_rows)),
            "total_fits": int(len(rf_cv_rows) * 5),
            "best_index": int(rf_grid.best_index_),
            "best_score_neg_mse": clean_float(rf_grid.best_score_),
            "best_cv_mse": rf_best_mse,
            "best_cv_rmse": clean_float(np.sqrt(max(0.0, rf_best_mse))),
            "refit_time_s": clean_float(getattr(rf_grid, "refit_time_", 0.0)),
            "best_params": {k: sanitize_scalar(v) for k, v in rf_grid.best_params_.items()},
            "best_model_details": rf_best_details,
            "cv_results": rf_cv_rows,
        },
    }


def inspect_rf_trees(
    rf_best: RandomForestRegressor,
    X_test: pd.DataFrame,
    y_test: pd.Series,
    prev_close_test: pd.Series,
    latest_X: pd.DataFrame,
    last_close: float,
    feature_names: list,
    grid_tested_n_estimators: list,
) -> dict:
    """Mengaudit seluruh decision tree pada RandomForestRegressor serta konvergensi ensemble-nya."""
    X_test_np = X_test.values
    latest_X_np = latest_X.values
    prev_vals = prev_close_test.values
    actual_close = prev_vals * np.exp(y_test.values)

    tree_preds_log = np.array([est.predict(X_test_np) for est in rf_best.estimators_])
    tree_preds_t1_log = np.array([float(est.predict(latest_X_np)[0]) for est in rf_best.estimators_])

    avg_test_log = tree_preds_log.mean(axis=0)
    rf_pred_log = rf_best.predict(X_test)
    avg_verification_diff = float(np.max(np.abs(avg_test_log - rf_pred_log)))

    n_trees = len(rf_best.estimators_)
    steps = np.arange(1, n_trees + 1)
    cum_preds_log = np.cumsum(tree_preds_log, axis=0) / steps[:, None]
    cum_t1_log = np.cumsum(tree_preds_t1_log) / steps

    trees_list = []
    root_counts = {}
    for idx, est in enumerate(rf_best.estimators_):
        indiv_close = prev_vals * np.exp(tree_preds_log[idx])
        indiv_mae = float(mean_absolute_error(actual_close, indiv_close))
        indiv_rmse = float(np.sqrt(mean_squared_error(actual_close, indiv_close)))
        indiv_r2 = float(r2_score(actual_close, indiv_close))

        cum_close = prev_vals * np.exp(cum_preds_log[idx])
        cum_mae = float(mean_absolute_error(actual_close, cum_close))
        cum_rmse = float(np.sqrt(mean_squared_error(actual_close, cum_close)))
        cum_r2 = float(r2_score(actual_close, cum_close))

        root_feat_idx = int(est.tree_.feature[0])
        if root_feat_idx >= 0:
            root_feature = str(feature_names[root_feat_idx])
            root_threshold = round(float(est.tree_.threshold[0]), 6)
            root_rule = f"{root_feature} <= {root_threshold:.4f}"
        else:
            root_feature = "LEAF"
            root_threshold = None
            root_rule = "Leaf Only (No Split)"

        root_counts[root_feature] = root_counts.get(root_feature, 0) + 1

        trees_list.append(
            {
                "tree_number": int(idx + 1),
                "depth": int(est.get_depth()),
                "n_nodes": int(est.tree_.node_count),
                "n_leaves": int(est.get_n_leaves()),
                "root_feature": root_feature,
                "root_threshold": root_threshold,
                "root_rule": root_rule,
                "indiv_mae_rp": round(indiv_mae, 4),
                "indiv_rmse_rp": round(indiv_rmse, 4),
                "indiv_r2": round(indiv_r2, 4),
                "indiv_pred_t1_log": round(float(tree_preds_t1_log[idx]), 6),
                "indiv_pred_t1_rp": round(float(last_close * np.exp(tree_preds_t1_log[idx])), 2),
                "cum_ensemble_mae_rp": round(cum_mae, 4),
                "cum_ensemble_rmse_rp": round(cum_rmse, 4),
                "cum_ensemble_r2": round(cum_r2, 4),
                "cum_ensemble_pred_t1_rp": round(float(last_close * np.exp(cum_t1_log[idx])), 2),
                "is_best_individual_tree": False,
                "is_worst_individual_tree": False,
                "is_best_cumulative_step": False,
                "is_final_ensemble": bool(idx == n_trees - 1),
            }
        )

    best_indiv_idx = int(np.argmin([r["indiv_rmse_rp"] for r in trees_list]))
    worst_indiv_idx = int(np.argmax([r["indiv_rmse_rp"] for r in trees_list]))
    best_cum_idx = int(np.argmin([r["cum_ensemble_rmse_rp"] for r in trees_list]))

    trees_list[best_indiv_idx]["is_best_individual_tree"] = True
    trees_list[worst_indiv_idx]["is_worst_individual_tree"] = True
    trees_list[best_cum_idx]["is_best_cumulative_step"] = True

    best_est = rf_best.estimators_[best_indiv_idx]
    decision_rules_text = export_text(best_est, feature_names=list(feature_names), max_depth=3)
    best_tree_importances = {
        str(col): round(clean_float(imp), 6)
        for col, imp in zip(feature_names, best_est.feature_importances_)
    }
    sorted_root_counts = dict(sorted(root_counts.items(), key=lambda kv: (-kv[1], kv[0])))

    return {
        "total_trees_built": int(n_trees),
        "gridsearch_tested_n_estimators": list(grid_tested_n_estimators),
        "gridsearch_selected_n_estimators": int(rf_best.n_estimators),
        "max_depth": sanitize_scalar(rf_best.max_depth),
        "min_samples_split": int(rf_best.min_samples_split),
        "avg_verification_diff": sanitize_scalar(avg_verification_diff),
        "root_feature_counts": sorted_root_counts,
        "best_individual_tree": {
            **trees_list[best_indiv_idx],
            "feature_importances": best_tree_importances,
            "decision_rules_text": decision_rules_text,
        },
        "worst_individual_tree": trees_list[worst_indiv_idx],
        "best_cumulative_step": {
            "step_tree_number": trees_list[best_cum_idx]["tree_number"],
            "cum_ensemble_mae_rp": trees_list[best_cum_idx]["cum_ensemble_mae_rp"],
            "cum_ensemble_rmse_rp": trees_list[best_cum_idx]["cum_ensemble_rmse_rp"],
            "cum_ensemble_r2": trees_list[best_cum_idx]["cum_ensemble_r2"],
            "cum_ensemble_pred_t1_rp": trees_list[best_cum_idx]["cum_ensemble_pred_t1_rp"],
        },
        "final_ensemble": {
            "total_trees": int(n_trees),
            "mae_rp": trees_list[-1]["cum_ensemble_mae_rp"],
            "rmse_rp": trees_list[-1]["cum_ensemble_rmse_rp"],
            "r2": trees_list[-1]["cum_ensemble_r2"],
            "pred_t1_rp": trees_list[-1]["cum_ensemble_pred_t1_rp"],
            "explanation": (
                f"Random Forest tidak memilih 1 pohon tunggal untuk prediksi akhir, melainkan merata-ratakan "
                f"seluruh {n_trees} pohon hasil bagging (n_estimators={rf_best.n_estimators} "
                f"terpilih oleh GridSearchCV). Secara evaluasi pengujian, pohon tunggal terbaik adalah "
                f"Tree #{trees_list[best_indiv_idx]['tree_number']} (RMSE Rp{trees_list[best_indiv_idx]['indiv_rmse_rp']:.4f}), "
                f"sedangkan rata-rata kumulatif mencapai titik terendah pada Langkah Tree #{trees_list[best_cum_idx]['tree_number']} "
                f"(RMSE Rp{trees_list[best_cum_idx]['cum_ensemble_rmse_rp']:.4f}) sebelum konvergen ke RMSE final "
                f"Rp{trees_list[-1]['cum_ensemble_rmse_rp']:.4f}."
            ),
        },
        "trees": trees_list,
    }


def inspect_svr_internals(
    svr_best: SVR,
    X_train: pd.DataFrame,
    train_dates: list,
    latest_X: pd.DataFrame,
    last_close: float,
    feature_names: list,
) -> dict:
    """Mengaudit support vector, koefisien dual, serta kontribusi kernel RBF SVR untuk proyeksi T+1."""
    sv_indices = svr_best.support_
    dual_coefs = svr_best.dual_coef_[0]
    intercept_b = float(svr_best.intercept_[0])
    eff_gamma = float(getattr(svr_best, "_gamma"))

    sv_X = X_train.values[sv_indices]
    x_t1 = latest_X.values[0]
    sq_dists = np.sum((sv_X - x_t1) ** 2, axis=1)
    k_vals = np.exp(-eff_gamma * sq_dists)
    contribs = dual_coefs * k_vals

    sum_contribs = float(np.sum(contribs))
    manual_pred_log = sum_contribs + intercept_b
    sklearn_pred_log = float(svr_best.predict(latest_X)[0])
    verif_diff = float(abs(manual_pred_log - sklearn_pred_log))

    top_idx = np.argsort(np.abs(contribs))[::-1][:10]
    top_sv_rows = []
    for rank_i, j in enumerate(top_idx, start=1):
        tr_idx = int(sv_indices[j])
        top_sv_rows.append(
            {
                "sv_rank": int(rank_i),
                "train_row_idx": tr_idx,
                "train_date": str(train_dates[tr_idx]),
                "dual_coef": round(float(dual_coefs[j]), 6),
                "sq_euclidean_dist": round(float(sq_dists[j]), 6),
                "rbf_kernel_val": round(float(k_vals[j]), 6),
                "contribution": round(float(contribs[j]), 6),
                "direction": "Positif ↑" if contribs[j] >= 0 else "Negatif ↓",
            }
        )

    n_total = len(X_train)
    n_sv = len(sv_indices)
    return {
        "total_training_samples": int(n_total),
        "n_support_vectors": int(n_sv),
        "support_vector_ratio_pct": round((n_sv / n_total) * 100.0, 2),
        "positive_sv_count": int(np.sum(dual_coefs > 0)),
        "negative_sv_count": int(np.sum(dual_coefs < 0)),
        "C": sanitize_scalar(svr_best.C),
        "epsilon": sanitize_scalar(svr_best.epsilon),
        "gamma_param": str(svr_best.gamma),
        "effective_gamma": clean_float(eff_gamma),
        "intercept_b": clean_float(intercept_b),
        "sum_all_sv_contributions": clean_float(sum_contribs),
        "manual_pred_t1_log": clean_float(manual_pred_log),
        "sklearn_pred_t1_log": clean_float(sklearn_pred_log),
        "verification_diff": sanitize_scalar(verif_diff),
        "pred_t1_rp": round(float(last_close * np.exp(sklearn_pred_log)), 2),
        "formula_text": "f(x) = Σ (αᵢ - αᵢ*) · exp(-γ‖xᵢ - x‖²) + b",
        "top_support_vectors_t1": top_sv_rows,
    }


def main():
    pipeline_t0 = time.time()
    os.makedirs(MODELS_DIR, exist_ok=True)

    print("=" * 76)
    print("  BBRI STOCK FORECASTING — OFFLINE NOTEBOOK COMPUTATION LOG (trainoff.py)")
    print("=" * 76)

    # =========================================================================
    # CELL [1]: LOAD & INSPEKSI DATASET MENTAH
    # =========================================================================
    t0 = time.time()
    raw_train_df = load_csv_file(TRAINING_CSV_PATH)
    raw_test_df = load_csv_file(TESTING_CSV_PATH)

    raw_train_sorted = raw_train_df.copy()
    raw_train_sorted["Date"] = pd.to_datetime(raw_train_sorted["Date"], errors="coerce")
    raw_train_sorted = raw_train_sorted.sort_values("Date").reset_index(drop=True)

    raw_test_sorted = raw_test_df.copy()
    raw_test_sorted["Date"] = pd.to_datetime(raw_test_sorted["Date"], errors="coerce")
    raw_test_sorted = raw_test_sorted.sort_values("Date").reset_index(drop=True)

    cell_1 = {
        "cell_number": 1,
        "title": "Load & Inspeksi Dataset Mentah (Data_Training.csv & Data_Testing.csv)",
        "command": "raw_train_df, raw_test_df = load_csv_file(...)",
        "duration_s": round(time.time() - t0, 4),
        "training_file": TRAINING_CSV_PATH,
        "testing_file": TESTING_CSV_PATH,
        "training_shape": [int(raw_train_df.shape[0]), int(raw_train_df.shape[1])],
        "testing_shape": [int(raw_test_df.shape[0]), int(raw_test_df.shape[1])],
        "total_rows": int(len(raw_train_df) + len(raw_test_df)),
        "date_ranges": {
            "training_start": raw_train_sorted["Date"].iloc[0].strftime("%d %B %Y"),
            "training_end": raw_train_sorted["Date"].iloc[-1].strftime("%d %B %Y"),
            "testing_start": raw_test_sorted["Date"].iloc[0].strftime("%d %B %Y"),
            "testing_end": raw_test_sorted["Date"].iloc[-1].strftime("%d %B %Y"),
        },
        "columns": list(raw_train_df.columns),
        "dtypes": {str(c): str(dt) for c, dt in raw_train_df.dtypes.items()},
        "missing_values_before": {
            "training": {str(c): int(raw_train_df[c].isna().sum()) for c in raw_train_df.columns},
            "testing": {str(c): int(raw_test_df[c].isna().sum()) for c in raw_test_df.columns},
        },
        "duplicate_dates": {
            "training": int(raw_train_df["Date"].duplicated().sum()),
            "testing": int(raw_test_df["Date"].duplicated().sum()),
        },
        "train_head_5": df_to_records(raw_train_sorted.head(5), 4),
        "train_tail_5": df_to_records(raw_train_sorted.tail(5), 4),
        "test_head_5": df_to_records(raw_test_sorted.head(5), 4),
        "test_tail_5": df_to_records(raw_test_sorted.tail(5), 4),
        "describe_train": describe_numeric_df(raw_train_sorted, FEATURES),
        "describe_test": describe_numeric_df(raw_test_sorted, FEATURES),
    }
    print(f"\n[In [1]] Dataset Loaded -> Train {cell_1['training_shape']}, Test {cell_1['testing_shape']}, Total {cell_1['total_rows']} rows")

    # =========================================================================
    # CELL [2]: DATA CLEANING, TRANSFORMASI LOG RETURN, & TARGET ONE-STEP-AHEAD
    # =========================================================================
    t0 = time.time()
    combined_df = pd.concat([raw_train_df, raw_test_df], ignore_index=True)
    preprocessed_combined = preprocess_data(combined_df)
    combined_model = create_next_day_target(preprocessed_combined)

    training_model_mem = combined_model.iloc[: len(raw_train_df)].copy()
    testing_model_mem = combined_model.iloc[len(raw_train_df) :].copy()

    # Simpan & baca ulang CSV agar identik 100% dengan backend/main.py
    training_model_mem.to_csv(TRAINING_PROCESSED_PATH, index=False)
    testing_model_mem.to_csv(TESTING_PROCESSED_PATH, index=False)

    training_df = pd.read_csv(TRAINING_PROCESSED_PATH)
    testing_df = pd.read_csv(TESTING_PROCESSED_PATH)
    training_df["Date"] = pd.to_datetime(training_df["Date"])
    testing_df["Date"] = pd.to_datetime(testing_df["Date"])

    training_model_df = training_df.dropna(subset=["Target_Log_Return"]).copy()
    testing_model_df = testing_df.dropna(subset=["Target_Log_Return"]).copy()

    full_processed_for_preview = pd.concat([training_df, testing_df], ignore_index=True)
    full_processed_for_preview["Close_prev"] = full_processed_for_preview["Close"].shift(1)

    preview_cols = ["Date", "Close_prev", "Close", "Log_Return", "Target_Log_Return", "Target_Close", "Target_Date"]
    sample_initial_5 = df_to_records(full_processed_for_preview[preview_cols].head(5), 6)
    boundary_start = max(0, len(training_df) - 3)
    boundary_end = min(len(full_processed_for_preview), len(training_df) + 3)
    sample_boundary_6 = df_to_records(
        full_processed_for_preview.iloc[boundary_start:boundary_end][preview_cols], 6
    )
    sample_final_3 = df_to_records(full_processed_for_preview[preview_cols].tail(3), 6)

    X_train = training_model_df[FEATURES]
    y_train = training_model_df["Target_Log_Return"]
    X_test = testing_model_df[FEATURES]
    y_test = testing_model_df["Target_Log_Return"]
    prev_close_test = testing_model_df["Close"]

    cell_2 = {
        "cell_number": 2,
        "title": "Data Cleaning, Transformasi Log Return, & Pembentukan Target (t+1)",
        "command": "combined_model = create_next_day_target(preprocess_data(combined_df))",
        "duration_s": round(time.time() - t0, 4),
        "rows_before_cleaning": int(len(combined_df)),
        "rows_after_cleaning": int(len(preprocessed_combined)),
        "rows_dropped_missing": int(len(combined_df) - len(preprocessed_combined)),
        "missing_values_after_features": {str(c): int(full_processed_for_preview[c].isna().sum()) for c in FEATURES},
        "target_formula": "Log_Return_t = ln(Close_t / Close_{t-1}); Target_Log_Return_t = Log_Return_{t+1}",
        "log_return_stats_train": compute_series_stats(training_df["Log_Return"]),
        "log_return_stats_test": compute_series_stats(testing_df["Log_Return"]),
        "target_na_dropped_for_eval": {
            "training": int(training_df["Target_Log_Return"].isna().sum()),
            "testing": int(testing_df["Target_Log_Return"].isna().sum()),
        },
        "matrix_shapes": {
            "X_train": [int(X_train.shape[0]), int(X_train.shape[1])],
            "y_train": [int(y_train.shape[0])],
            "X_test": [int(X_test.shape[0]), int(X_test.shape[1])],
            "y_test": [int(y_test.shape[0])],
            "X_future_T_plus_1": [1, int(len(FEATURES))],
        },
        "sample_initial_5": sample_initial_5,
        "sample_boundary_6": sample_boundary_6,
        "sample_final_3": sample_final_3,
    }
    print(f"[In [2]] Preprocessing Done -> X_train {cell_2['matrix_shapes']['X_train']}, X_test {cell_2['matrix_shapes']['X_test']}")

    # =========================================================================
    # CELL [3]: NORMALISASI FITUR (MIN-MAX SCALING [0, 1])
    # =========================================================================
    t0 = time.time()
    X_train_scaled, X_test_scaled, _, scaler = scale_features(X_train, X_test)

    feature_bounds = {}
    for i, col in enumerate(FEATURES):
        feature_bounds[col] = {
            "train_min": clean_float(scaler.data_min_[i]),
            "train_max": clean_float(scaler.data_max_[i]),
            "train_range": clean_float(scaler.data_range_[i]),
            "train_scaled_min": clean_float(X_train_scaled[col].min()),
            "train_scaled_max": clean_float(X_train_scaled[col].max()),
            "test_raw_min": clean_float(X_test[col].min()),
            "test_raw_max": clean_float(X_test[col].max()),
            "test_scaled_min": clean_float(X_test_scaled[col].min()),
            "test_scaled_max": clean_float(X_test_scaled[col].max()),
        }

    def build_before_after_rows(df_dates: pd.Series, raw_df: pd.DataFrame, scaled_df: pd.DataFrame, n: int = 5) -> list:
        out = []
        for idx in range(min(n, len(raw_df))):
            row = {"Date": pd.to_datetime(df_dates.iloc[idx]).strftime("%Y-%m-%d")}
            for c in FEATURES:
                row[f"{c}_raw"] = round(clean_float(raw_df[c].iloc[idx]), 4)
                row[f"{c}_scaled"] = round(clean_float(scaled_df[c].iloc[idx]), 6)
            out.append(row)
        return out

    close_raw_0 = clean_float(X_train["Close"].iloc[0])
    close_min = feature_bounds["Close"]["train_min"]
    close_max = feature_bounds["Close"]["train_max"]
    close_scaled_0 = clean_float(X_train_scaled["Close"].iloc[0])

    cell_3 = {
        "cell_number": 3,
        "title": "Normalisasi Fitur (MinMaxScaler [0, 1] Fit pada Training Set)",
        "command": "X_train_scaled, X_test_scaled, _, scaler = scale_features(X_train, X_test)",
        "duration_s": round(time.time() - t0, 4),
        "scaler_repr": str(scaler),
        "fit_scope": f"X_train ({len(X_train)} baris) -> zero data leakage ke X_test",
        "manual_check_example": {
            "feature": "Close",
            "date": pd.to_datetime(training_model_df["Date"].iloc[0]).strftime("%Y-%m-%d"),
            "raw_value": close_raw_0,
            "train_min": close_min,
            "train_max": close_max,
            "formula": f"({close_raw_0:.4f} - {close_min:.4f}) / ({close_max:.4f} - {close_min:.4f})",
            "scaled_value": round(close_scaled_0, 6),
        },
        "feature_bounds": feature_bounds,
        "train_before_after_5": build_before_after_rows(training_model_df["Date"], X_train, X_train_scaled, 5),
        "test_before_after_5": build_before_after_rows(testing_model_df["Date"], X_test, X_test_scaled, 5),
    }
    print(f"[In [3]] MinMaxScaler Fitted -> Close row[0]: {close_raw_0:.2f} -> {close_scaled_0:.6f}")

    # =========================================================================
    # CELL [4]: SELEKSI FITUR (RANDOM FOREST FEATURE IMPORTANCE TOP-4)
    # =========================================================================
    t0 = time.time()
    ranking = select_features(X_train_scaled, y_train, top_k=4)

    # Hitung juga standar deviasi antar pohon (tree_std) dari estimator yang sama
    rf_selector = RandomForestRegressor(n_estimators=100, random_state=42, n_jobs=-1)
    rf_selector.fit(X_train_scaled, y_train)
    tree_importances_matrix = np.array([tree.feature_importances_ for tree in rf_selector.estimators_])
    tree_std_map = {
        col: clean_float(np.std(tree_importances_matrix[:, i]))
        for i, col in enumerate(X_train_scaled.columns)
    }

    cumulative_pct = 0.0
    enriched_ranking = []
    for item in ranking:
        pct = round(item["score"] * 100.0, 2)
        cumulative_pct = round(cumulative_pct + pct, 2)
        enriched_ranking.append(
            {
                "rank": item["rank"],
                "name": item["name"],
                "score": item["score"],
                "percentage": pct,
                "cumulative_percentage": cumulative_pct,
                "tree_std": round(tree_std_map.get(item["name"], 0.0), 6),
                "status": item["status"],
            }
        )

    selected_features = [item["name"] for item in enriched_ranking if item["status"] == "selected"]
    dropped_features = [item["name"] for item in enriched_ranking if item["status"] == "dropped"]

    X_train_selected = X_train_scaled[selected_features]
    X_test_selected = X_test_scaled[selected_features]

    cell_4 = {
        "cell_number": 4,
        "title": "Seleksi Fitur — Random Forest Feature Importance (Top-4)",
        "command": "ranking = select_features(X_train_scaled, y_train, top_k=4)",
        "duration_s": round(time.time() - t0, 4),
        "model_repr": str(rf_selector),
        "fit_scope": f"X_train_scaled ({len(X_train_scaled)} baris, 6 fitur)",
        "top_k": 4,
        "selected_features": selected_features,
        "dropped_features": dropped_features,
        "shape_before": [int(X_train_scaled.shape[0]), int(X_train_scaled.shape[1])],
        "shape_after": [int(X_train_selected.shape[0]), int(X_train_selected.shape[1])],
        "selected_total_pct": round(sum(r["percentage"] for r in enriched_ranking if r["status"] == "selected"), 2),
        "ranking": enriched_ranking,
    }
    print(f"[In [4]] Feature Selection Top-4 -> {selected_features} | Dropped -> {dropped_features}")

    # =========================================================================
    # CELL [5]: KONFIGURASI VALIDASI SILANG TIME SERIES SPLIT (5-FOLD)
    # =========================================================================
    t0 = time.time()
    tscv = TimeSeriesSplit(n_splits=5)
    train_dates_series = training_model_df["Date"].reset_index(drop=True)
    folds_info = []
    for fold_idx, (tr_idx, val_idx) in enumerate(tscv.split(X_train_scaled), start=1):
        folds_info.append(
            {
                "fold": fold_idx,
                "train_rows": int(len(tr_idx)),
                "train_idx_range": f"[0 .. {int(tr_idx[-1])}]",
                "train_start": train_dates_series.iloc[tr_idx[0]].strftime("%Y-%m-%d"),
                "train_end": train_dates_series.iloc[tr_idx[-1]].strftime("%Y-%m-%d"),
                "val_rows": int(len(val_idx)),
                "val_idx_range": f"[{int(val_idx[0])} .. {int(val_idx[-1])}]",
                "val_start": train_dates_series.iloc[val_idx[0]].strftime("%Y-%m-%d"),
                "val_end": train_dates_series.iloc[val_idx[-1]].strftime("%Y-%m-%d"),
            }
        )

    cell_5 = {
        "cell_number": 5,
        "title": "Validasi Silang Runtun Waktu — TimeSeriesSplit(n_splits=5)",
        "command": "tscv = TimeSeriesSplit(n_splits=5); tscv.split(X_train_scaled)",
        "duration_s": round(time.time() - t0, 4),
        "cv_repr": str(tscv),
        "n_splits": 5,
        "total_training_rows": int(len(X_train_scaled)),
        "folds": folds_info,
    }
    print(f"[In [5]] TimeSeriesSplit Ready -> 5 chronological folds over {len(X_train_scaled)} training rows")

    # =========================================================================
    # CELL [6]: HYPERPARAMETER TUNING SKENARIO 1 (ALL FEATURES - 6 FITUR)
    # =========================================================================
    t0 = time.time()
    scenario1 = fit_and_audit_scenario(
        X_train_scaled, y_train, X_test_scaled, y_test, prev_close_test, FEATURES
    )
    cell_6 = {
        "cell_number": 6,
        "title": "Hyperparameter Tuning Skenario 1 — All Features (6 Fitur)",
        "command": "train_and_evaluate_models(X_train_scaled, y_train, X_test_scaled, y_test, prev_close_test)",
        "duration_s": round(time.time() - t0, 3),
        "scenario": "All Features (Tanpa Seleksi Fitur)",
        "features": FEATURES,
        "search_grids": {
            "SVR": {"kernel": "rbf", **SVR_PARAM_GRID},
            "RandomForest": {"random_state": 42, **RF_PARAM_GRID},
        },
        "svr": scenario1["svr_audit"],
        "random_forest": scenario1["rf_audit"],
    }
    print(
        f"[In [6]] Skenario 1 Tuned -> SVR Best {scenario1['svr_best_params']} (CV RMSE={scenario1['svr_audit']['best_cv_rmse']:.6f}) | "
        f"RF Best {scenario1['rf_best_params']} (CV RMSE={scenario1['rf_audit']['best_cv_rmse']:.6f})"
    )

    # =========================================================================
    # CELL [7]: HYPERPARAMETER TUNING SKENARIO 2 (SELECTED TOP-4 FEATURES)
    # =========================================================================
    t0 = time.time()
    scenario2 = fit_and_audit_scenario(
        X_train_selected, y_train, X_test_selected, y_test, prev_close_test, selected_features
    )
    cell_7 = {
        "cell_number": 7,
        "title": "Hyperparameter Tuning Skenario 2 — Selected Top-4 Features",
        "command": "train_and_evaluate_models(X_train_selected, y_train, X_test_selected, y_test, prev_close_test)",
        "duration_s": round(time.time() - t0, 3),
        "scenario": "Selected Top-4 Features (Dengan Seleksi Fitur)",
        "features": selected_features,
        "search_grids": {
            "SVR": {"kernel": "rbf", **SVR_PARAM_GRID},
            "RandomForest": {"random_state": 42, **RF_PARAM_GRID},
        },
        "svr": scenario2["svr_audit"],
        "random_forest": scenario2["rf_audit"],
    }
    print(
        f"[In [7]] Skenario 2 Tuned -> SVR Best {scenario2['svr_best_params']} (CV RMSE={scenario2['svr_audit']['best_cv_rmse']:.6f}) | "
        f"RF Best {scenario2['rf_best_params']} (CV RMSE={scenario2['rf_audit']['best_cv_rmse']:.6f})"
    )

    # Siapkan vektor T_0 (2025-12-30) dan tanggal training untuk audit internal model & proyeksi T+1
    latest_row = testing_df.iloc[[-1]]
    last_date = latest_row["Date"].iloc[0]
    last_close = clean_float(latest_row["Close"].iloc[0])
    latest_X_scaled = pd.DataFrame(scaler.transform(latest_row[FEATURES]), columns=FEATURES)
    latest_X_selected = latest_X_scaled[selected_features]

    train_dates_all = training_model_df["Date"].dt.strftime("%Y-%m-%d").tolist()
    train_target_dates_all = pd.to_datetime(training_model_df["Target_Date"]).dt.strftime("%Y-%m-%d").tolist()

    # =========================================================================
    # CELL [8]: PROSES INTERNAL MODEL (PER-TREE RANDOM FOREST & KERNEL SVR)
    # =========================================================================
    t0 = time.time()
    rf_internals_all = inspect_rf_trees(
        scenario1["rf_best"], X_test_scaled, y_test, prev_close_test,
        latest_X_scaled, last_close, FEATURES, RF_PARAM_GRID["n_estimators"],
    )
    rf_internals_sel = inspect_rf_trees(
        scenario2["rf_best"], X_test_selected, y_test, prev_close_test,
        latest_X_selected, last_close, selected_features, RF_PARAM_GRID["n_estimators"],
    )
    svr_internals_all = inspect_svr_internals(
        scenario1["svr_best"], X_train_scaled, train_dates_all, latest_X_scaled, last_close, FEATURES,
    )
    svr_internals_sel = inspect_svr_internals(
        scenario2["svr_best"], X_train_selected, train_dates_all, latest_X_selected, last_close, selected_features,
    )

    # Tautkan ringkasan best tree & best step ke metadata Cell [6] & [7]
    cell_6["random_forest"]["best_model_details"]["best_individual_tree_number"] = rf_internals_all["best_individual_tree"]["tree_number"]
    cell_6["random_forest"]["best_model_details"]["best_cumulative_step_number"] = rf_internals_all["best_cumulative_step"]["step_tree_number"]
    cell_7["random_forest"]["best_model_details"]["best_individual_tree_number"] = rf_internals_sel["best_individual_tree"]["tree_number"]
    cell_7["random_forest"]["best_model_details"]["best_cumulative_step_number"] = rf_internals_sel["best_cumulative_step"]["step_tree_number"]

    cell_8 = {
        "cell_number": 8,
        "title": "Proses Internal Model — Pembangunan Tree Random Forest & Kernel SVR",
        "command": "inspect_rf_trees(rf_best) & inspect_svr_internals(svr_best)",
        "duration_s": round(time.time() - t0, 4),
        "feature_selection_trees_built": int(len(rf_selector.estimators_)),
        "All_Features": {
            "scenario_label": "Skenario 1 — All Features (6 Fitur)",
            "features": FEATURES,
            "random_forest": rf_internals_all,
            "svr": svr_internals_all,
        },
        "Selected_Features": {
            "scenario_label": "Skenario 2 — Selected Top-4 Features",
            "features": selected_features,
            "random_forest": rf_internals_sel,
            "svr": svr_internals_sel,
        },
    }
    print(
        f"[In [8]] Model Internals Audited -> "
        f"RF All: {rf_internals_all['total_trees_built']} trees "
        f"(Best Indiv=#{rf_internals_all['best_individual_tree']['tree_number']}, Best Step=#{rf_internals_all['best_cumulative_step']['step_tree_number']}) | "
        f"RF Sel: {rf_internals_sel['total_trees_built']} trees "
        f"(Best Indiv=#{rf_internals_sel['best_individual_tree']['tree_number']}, Best Step=#{rf_internals_sel['best_cumulative_step']['step_tree_number']}) | "
        f"SVR SV: {svr_internals_all['n_support_vectors']} / {svr_internals_sel['n_support_vectors']}"
    )

    # =========================================================================
    # CELL [9]: PREDIKSI TRAINING & TESTING + RETRANSFORMASI KE HARGA RUPIAH
    # =========================================================================
    t0 = time.time()
    prev_close_train = training_model_df["Close"].values
    train_actual_all = prev_close_train * np.exp(y_train.values)

    train_svr_all_log = scenario1["svr_best"].predict(X_train_scaled)
    train_rf_all_log = scenario1["rf_best"].predict(X_train_scaled)
    train_svr_sel_log = scenario2["svr_best"].predict(X_train_selected)
    train_rf_sel_log = scenario2["rf_best"].predict(X_train_selected)

    train_svr_all_close = prev_close_train * np.exp(train_svr_all_log)
    train_rf_all_close = prev_close_train * np.exp(train_rf_all_log)
    train_svr_sel_close = prev_close_train * np.exp(train_svr_sel_log)
    train_rf_sel_close = prev_close_train * np.exp(train_rf_sel_log)

    test_dates_all = testing_model_df["Date"].dt.strftime("%Y-%m-%d").tolist()
    test_target_dates_all = pd.to_datetime(testing_model_df["Target_Date"]).dt.strftime("%Y-%m-%d").tolist()
    test_actual_all = prev_close_test.values * np.exp(y_test.values)

    def build_prediction_samples(
        indices: list,
        dates_arr: list,
        target_dates_arr: list,
        close_t_arr: np.ndarray,
        y_act_log: np.ndarray,
        act_close: np.ndarray,
        svr_a_log: np.ndarray,
        svr_a_cls: np.ndarray,
        svr_s_log: np.ndarray,
        svr_s_cls: np.ndarray,
        rf_a_log: np.ndarray,
        rf_a_cls: np.ndarray,
        rf_s_log: np.ndarray,
        rf_s_cls: np.ndarray,
    ) -> list:
        samples = []
        for idx in indices:
            act_c = float(act_close[idx])
            samples.append(
                {
                    "row_index": int(idx),
                    "date": dates_arr[idx],
                    "target_date": target_dates_arr[idx],
                    "close_t": round(float(close_t_arr[idx]), 2),
                    "actual_log_return": round(float(y_act_log[idx]), 6),
                    "actual_close": round(act_c, 2),
                    "svr_all_log": round(float(svr_a_log[idx]), 6),
                    "svr_all_close": round(float(svr_a_cls[idx]), 2),
                    "svr_all_err": round(float(svr_a_cls[idx] - act_c), 2),
                    "svr_sel_log": round(float(svr_s_log[idx]), 6),
                    "svr_sel_close": round(float(svr_s_cls[idx]), 2),
                    "svr_sel_err": round(float(svr_s_cls[idx] - act_c), 2),
                    "rf_all_log": round(float(rf_a_log[idx]), 6),
                    "rf_all_close": round(float(rf_a_cls[idx]), 2),
                    "rf_all_err": round(float(rf_a_cls[idx] - act_c), 2),
                    "rf_sel_log": round(float(rf_s_log[idx]), 6),
                    "rf_sel_close": round(float(rf_s_cls[idx]), 2),
                    "rf_sel_err": round(float(rf_s_cls[idx] - act_c), 2),
                }
            )
        return samples

    n_train = len(train_dates_all)
    n_test = len(test_dates_all)

    train_samples_head_5 = build_prediction_samples(
        list(range(min(5, n_train))),
        train_dates_all, train_target_dates_all, prev_close_train, y_train.values, train_actual_all,
        train_svr_all_log, train_svr_all_close, train_svr_sel_log, train_svr_sel_close,
        train_rf_all_log, train_rf_all_close, train_rf_sel_log, train_rf_sel_close,
    )
    train_samples_tail_5 = build_prediction_samples(
        list(range(max(0, n_train - 5), n_train)),
        train_dates_all, train_target_dates_all, prev_close_train, y_train.values, train_actual_all,
        train_svr_all_log, train_svr_all_close, train_svr_sel_log, train_svr_sel_close,
        train_rf_all_log, train_rf_all_close, train_rf_sel_log, train_rf_sel_close,
    )
    test_samples_head_5 = build_prediction_samples(
        list(range(min(5, n_test))),
        test_dates_all, test_target_dates_all, prev_close_test.values, y_test.values, test_actual_all,
        scenario1["svr_pred_log"], scenario1["svr_pred_close"], scenario2["svr_pred_log"], scenario2["svr_pred_close"],
        scenario1["rf_pred_log"], scenario1["rf_pred_close"], scenario2["rf_pred_log"], scenario2["rf_pred_close"],
    )
    test_samples_tail_10 = build_prediction_samples(
        list(range(max(0, n_test - 10), n_test)),
        test_dates_all, test_target_dates_all, prev_close_test.values, y_test.values, test_actual_all,
        scenario1["svr_pred_log"], scenario1["svr_pred_close"], scenario2["svr_pred_log"], scenario2["svr_pred_close"],
        scenario1["rf_pred_log"], scenario1["rf_pred_close"], scenario2["rf_pred_log"], scenario2["rf_pred_close"],
    )

    residual_stats = {
        "All_Features": {
            "SVR": compute_residual_stats(test_actual_all, scenario1["svr_pred_close"]),
            "RandomForest": compute_residual_stats(test_actual_all, scenario1["rf_pred_close"]),
        },
        "Selected_Features": {
            "SVR": compute_residual_stats(test_actual_all, scenario2["svr_pred_close"]),
            "RandomForest": compute_residual_stats(test_actual_all, scenario2["rf_pred_close"]),
        },
    }

    chart_data_last_50 = {
        "dates": test_dates_all[-50:],
        "actual": [round(clean_float(v), 2) for v in test_actual_all[-50:]],
        "svr_all": [round(clean_float(v), 2) for v in scenario1["svr_pred_close"][-50:]],
        "rf_all": [round(clean_float(v), 2) for v in scenario1["rf_pred_close"][-50:]],
        "svr_selected": [round(clean_float(v), 2) for v in scenario2["svr_pred_close"][-50:]],
        "rf_selected": [round(clean_float(v), 2) for v in scenario2["rf_pred_close"][-50:]],
    }

    cell_9 = {
        "cell_number": 9,
        "title": "Prediksi Training & Testing serta Retransformasi Log Return ke Rupiah",
        "command": "pred_close = prev_close * np.exp(best_model.predict(X))",
        "duration_s": round(time.time() - t0, 4),
        "formula": "Close_hat_{t+1} = Close_t * exp(Log_Return_hat_{t+1})",
        "training_samples_count": int(n_train),
        "testing_samples_count": int(n_test),
        "residual_stats": residual_stats,
        "train_samples_head_5": train_samples_head_5,
        "train_samples_tail_5": train_samples_tail_5,
        "test_samples_head_5": test_samples_head_5,
        "test_samples_tail_10": test_samples_tail_10,
        "chart_data_last_50": chart_data_last_50,
    }
    print(f"[In [9]] Predictions & Retransformation Computed -> {n_train} train + {n_test} test rows")

    # =========================================================================
    # CELL [10]: EVALUASI KINERJA MODEL & IDENTIFIKASI BEST OVERALL MODEL
    # =========================================================================
    t0 = time.time()
    testing_metrics = {
        "All_Features": scenario1["metrics"],
        "Selected_Features": scenario2["metrics"],
    }
    training_metrics = {
        "All_Features": {
            "SVR": compute_regression_metrics(train_actual_all, train_svr_all_close),
            "RandomForest": compute_regression_metrics(train_actual_all, train_rf_all_close),
        },
        "Selected_Features": {
            "SVR": compute_regression_metrics(train_actual_all, train_svr_sel_close),
            "RandomForest": compute_regression_metrics(train_actual_all, train_rf_sel_close),
        },
    }

    svr_delta_mae = round(testing_metrics["Selected_Features"]["SVR"]["MAE"] - testing_metrics["All_Features"]["SVR"]["MAE"], 4)
    svr_delta_rmse = round(testing_metrics["Selected_Features"]["SVR"]["RMSE"] - testing_metrics["All_Features"]["SVR"]["RMSE"], 4)
    svr_delta_r2 = round(testing_metrics["Selected_Features"]["SVR"]["R2"] - testing_metrics["All_Features"]["SVR"]["R2"], 4)

    rf_delta_mae = round(testing_metrics["Selected_Features"]["RandomForest"]["MAE"] - testing_metrics["All_Features"]["RandomForest"]["MAE"], 4)
    rf_delta_rmse = round(testing_metrics["Selected_Features"]["RandomForest"]["RMSE"] - testing_metrics["All_Features"]["RandomForest"]["RMSE"], 4)
    rf_delta_r2 = round(testing_metrics["Selected_Features"]["RandomForest"]["R2"] - testing_metrics["All_Features"]["RandomForest"]["R2"], 4)

    candidates_eval = [
        {
            "name": "SVR (All Features)",
            "scenario": "All_Features",
            "algorithm": "SVR",
            "best_params": scenario1["svr_best_params"],
            "metrics": testing_metrics["All_Features"]["SVR"],
            "model_repr": scenario1["svr_audit"]["best_model_details"]["model_repr"],
        },
        {
            "name": "SVR (Selected Top-4)",
            "scenario": "Selected_Features",
            "algorithm": "SVR",
            "best_params": scenario2["svr_best_params"],
            "metrics": testing_metrics["Selected_Features"]["SVR"],
            "model_repr": scenario2["svr_audit"]["best_model_details"]["model_repr"],
        },
        {
            "name": "Random Forest (All Features)",
            "scenario": "All_Features",
            "algorithm": "RandomForest",
            "best_params": scenario1["rf_best_params"],
            "metrics": testing_metrics["All_Features"]["RandomForest"],
            "model_repr": scenario1["rf_audit"]["best_model_details"]["model_repr"],
        },
        {
            "name": "Random Forest (Selected Top-4)",
            "scenario": "Selected_Features",
            "algorithm": "RandomForest",
            "best_params": scenario2["rf_best_params"],
            "metrics": testing_metrics["Selected_Features"]["RandomForest"],
            "model_repr": scenario2["rf_audit"]["best_model_details"]["model_repr"],
        },
    ]
    best_overall_model = min(candidates_eval, key=lambda c: (c["metrics"]["RMSE"], -c["metrics"]["R2"]))

    cell_10 = {
        "cell_number": 10,
        "title": "Evaluasi Kinerja Model (MAE, RMSE, R2) & Penentuan Best Model",
        "command": "evaluate_all_models(testing_set, training_set)",
        "duration_s": round(time.time() - t0, 4),
        "testing_set": testing_metrics,
        "training_set": training_metrics,
        "feature_selection_impact": {
            "SVR": {
                "delta_mae": svr_delta_mae,
                "delta_rmse": svr_delta_rmse,
                "delta_r2": svr_delta_r2,
                "effect_summary": (
                    "Seleksi fitur sedikit meningkatkan error SVR karena kernel RBF lebih optimal pada dimensi penuh 6 fitur."
                    if svr_delta_rmse > 0
                    else "Seleksi fitur menurunkan error SVR."
                ),
            },
            "RandomForest": {
                "delta_mae": rf_delta_mae,
                "delta_rmse": rf_delta_rmse,
                "delta_r2": rf_delta_r2,
                "effect_summary": (
                    "Seleksi fitur menurunkan RMSE dan menaikkan R2 pada Random Forest dengan membuang fitur redundan (Close, Low)."
                    if rf_delta_rmse < 0
                    else "Seleksi fitur tidak menurunkan RMSE Random Forest."
                ),
            },
        },
        "best_overall_model": best_overall_model,
    }
    print(f"[In [10]] Best Overall Model -> {best_overall_model['name']} | R2={best_overall_model['metrics']['R2']:.4f}, RMSE={best_overall_model['metrics']['RMSE']:.4f}")

    # =========================================================================
    # CELL [11]: PREDIKSI HARI PERDAGANGAN BERIKUTNYA (T+1) & PENYIMPANAN ARTEFAK
    # =========================================================================
    t0 = time.time()
    pred_log_svr_all = clean_float(scenario1["svr_best"].predict(latest_X_scaled)[0])
    pred_log_rf_all = clean_float(scenario1["rf_best"].predict(latest_X_scaled)[0])
    pred_log_svr_sel = clean_float(scenario2["svr_best"].predict(latest_X_selected)[0])
    pred_log_rf_sel = clean_float(scenario2["rf_best"].predict(latest_X_selected)[0])

    pred_close_svr_all = clean_float(last_close * np.exp(pred_log_svr_all))
    pred_close_rf_all = clean_float(last_close * np.exp(pred_log_rf_all))
    pred_close_svr_sel = clean_float(last_close * np.exp(pred_log_svr_sel))
    pred_close_rf_sel = clean_float(last_close * np.exp(pred_log_rf_sel))

    last_date_obj = pd.to_datetime(last_date)
    if last_date_obj.strftime("%Y-%m-%d") == "2025-12-30":
        prediction_date = "02 Januari 2026"
        actual_target_close = 3640.0
    else:
        next_bday = last_date_obj + BDay(1)
        months_id = [
            "Januari", "Februari", "Maret", "April", "Mei", "Juni",
            "Juli", "Agustus", "September", "Oktober", "November", "Desember",
        ]
        prediction_date = f"{next_bday.day:02d} {months_id[next_bday.month - 1]} {next_bday.year}"
        actual_target_close = 0.0

    def build_forecast_item(pred_val: float, pred_log: float) -> dict:
        item = {
            "predicted_log_return": round(pred_log, 6),
            "exp_multiplier": round(float(np.exp(pred_log)), 6),
            "predicted_close_idr": round(pred_val, 2),
        }
        if actual_target_close > 0:
            diff = abs(pred_val - actual_target_close)
            acc = max(0.0, 100.0 - (diff / actual_target_close) * 100.0)
            item["absolute_diff_idr"] = round(diff, 2)
            item["point_accuracy_percent"] = round(acc, 2)
        return item

    next_day_forecast = {
        "base_date": last_date_obj.strftime("%d %B %Y"),
        "prediction_date": prediction_date,
        "last_actual_close": round(last_close, 2),
        "actual_target_close_benchmark": actual_target_close,
        "All_Features": {
            "SVR": build_forecast_item(pred_close_svr_all, pred_log_svr_all),
            "RandomForest": build_forecast_item(pred_close_rf_all, pred_log_rf_all),
        },
        "Selected_Features": {
            "SVR": build_forecast_item(pred_close_svr_sel, pred_log_svr_sel),
            "RandomForest": build_forecast_item(pred_close_rf_sel, pred_log_rf_sel),
        },
    }

    # Simpan model .pkl
    model_artifacts = {
        "minmax_scaler.pkl": (scaler, "MinMaxScaler [0, 1] fit pada X_train"),
        "svr_all_features.pkl": (scenario1["svr_best"], "Best SVR Estimator — All Features (6 Fitur)"),
        "rf_all_features.pkl": (scenario1["rf_best"], "Best Random Forest Estimator — All Features (6 Fitur)"),
        "svr_selected_features.pkl": (scenario2["svr_best"], "Best SVR Estimator — Selected Top-4 Features"),
        "rf_selected_features.pkl": (scenario2["rf_best"], "Best Random Forest Estimator — Selected Top-4 Features"),
    }
    for filename, (obj, _) in model_artifacts.items():
        with open(os.path.join(MODELS_DIR, filename), "wb") as f:
            pickle.dump(obj, f)

    input_raw_features = {c: round(clean_float(latest_row[c].iloc[0]), 4) for c in FEATURES}
    input_scaled_features = {c: round(clean_float(latest_X_scaled[c].iloc[0]), 6) for c in FEATURES}

    cell_11 = {
        "cell_number": 11,
        "title": "Proyeksi Harga 1 Hari Ke Depan (T+1) & Penyimpanan Artefak Model",
        "command": "forecast_next_trading_day(latest_row, scaler, best_models) -> save models/*",
        "duration_s": round(time.time() - t0, 4),
        "input_row_date": last_date_obj.strftime("%Y-%m-%d"),
        "input_raw_features": input_raw_features,
        "input_scaled_features": input_scaled_features,
        "base_date": next_day_forecast["base_date"],
        "prediction_date": prediction_date,
        "last_actual_close": round(last_close, 2),
        "actual_target_close_benchmark": actual_target_close,
        "All_Features": next_day_forecast["All_Features"],
        "Selected_Features": next_day_forecast["Selected_Features"],
        "saved_artifacts": [],
    }

    total_elapsed = round(time.time() - pipeline_t0, 3)

    metadata = {
        "execution_info": {
            "generated_at": datetime.now().isoformat(),
            "elapsed_seconds": total_elapsed,
            "script": "trainoff.py",
            "python_version": platform.python_version(),
            "scikit_learn_version": sklearn.__version__,
            "pandas_version": pd.__version__,
            "numpy_version": np.__version__,
        },
        "dataset": {
            "training": {
                "rows": int(cell_1["training_shape"][0]),
                "start_date": cell_1["date_ranges"]["training_start"],
                "last_date": cell_1["date_ranges"]["training_end"],
                "features": len(FEATURES),
                "feature_names": FEATURES,
            },
            "testing": {
                "rows": int(cell_1["testing_shape"][0]),
                "start_date": cell_1["date_ranges"]["testing_start"],
                "last_date": cell_1["date_ranges"]["testing_end"],
                "features": len(FEATURES),
                "feature_names": FEATURES,
            },
            "total_raw_rows": cell_1["total_rows"],
            "training_model_rows": n_train,
            "testing_model_rows": n_test,
        },
        "feature_selection": {
            "method": "RandomForestRegressor Feature Importance (n_estimators=100, random_state=42)",
            "top_k": 4,
            "selected_features": selected_features,
            "dropped_features": dropped_features,
            "ranking": enriched_ranking,
        },
        "hyperparameter_tuning": {
            "cross_validation": "TimeSeriesSplit(n_splits=5)",
            "scoring": "neg_mean_squared_error",
            "best_parameters": {
                "All_Features": {
                    "SVR": scenario1["svr_best_params"],
                    "RandomForest": scenario1["rf_best_params"],
                },
                "Selected_Features": {
                    "SVR": scenario2["svr_best_params"],
                    "RandomForest": scenario2["rf_best_params"],
                },
            },
        },
        "evaluation_metrics": {
            "testing_set": testing_metrics,
            "training_set": training_metrics,
        },
        "next_day_forecast": next_day_forecast,
        "chart_data_last_50": chart_data_last_50,
        "colab_cells": {
            "cell_1_dataset_inspection": cell_1,
            "cell_2_preprocessing_target": cell_2,
            "cell_3_normalization": cell_3,
            "cell_4_feature_selection": cell_4,
            "cell_5_timeseries_cv": cell_5,
            "cell_6_tuning_scenario_1": cell_6,
            "cell_7_tuning_scenario_2": cell_7,
            "cell_8_model_internals": cell_8,
            "cell_9_train_test_predictions": cell_9,
            "cell_10_model_evaluation": cell_10,
            "cell_11_next_day_forecast_and_artifacts": cell_11,
        },
    }

    metadata_path = os.path.join(MODELS_DIR, "metadata.json")
    metadata_js_path = os.path.join(MODELS_DIR, "metadata.js")

    def write_metadata_files():
        with open(metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)
        with open(metadata_js_path, "w", encoding="utf-8") as f:
            f.write("window.__BBRI_METADATA__ = ")
            json.dump(metadata, f, indent=2, ensure_ascii=False)
            f.write(";\n")

    # Tulis awal agar ukuran file metadata.json & metadata.js dapat terukur akurat
    write_metadata_files()

    artifact_descriptions = {
        **{k: desc for k, (_, desc) in model_artifacts.items()},
        "training_processed.csv": "Dataset training terproses (hasil preprocess_data + Target t+1)",
        "testing_processed.csv": "Dataset testing terproses (hasil preprocess_data + Target t+1)",
        "metadata.json": "Metadata komputasi lengkap ala Google Colab (Cells [1]-[11])",
        "metadata.js": "Pembungkus JS metadata.json untuk pembukaan langsung via file://",
    }
    saved_artifacts = []
    for fname, desc in artifact_descriptions.items():
        fpath = os.path.join(MODELS_DIR, fname)
        size_kb = round(os.path.getsize(fpath) / 1024.0, 2) if os.path.exists(fpath) else 0.0
        saved_artifacts.append({"filename": fname, "size_kb": size_kb, "description": desc})

    metadata["colab_cells"]["cell_11_next_day_forecast_and_artifacts"]["saved_artifacts"] = saved_artifacts
    write_metadata_files()

    print(
        f"[In [11]] T+1 ({prediction_date}) -> SVR All: {pred_close_svr_all:.2f} | "
        f"RF All: {pred_close_rf_all:.2f} | SVR Sel: {pred_close_svr_sel:.2f} | RF Sel: {pred_close_rf_sel:.2f}"
    )
    print("\n" + "=" * 76)
    print("  RINGKASAN EVALUASI TESTING SET (KONSISTEN DENGAN FRONTEND / main.py)")
    print("=" * 76)
    print(f"  SVR  (All Features)      -> MAE: {testing_metrics['All_Features']['SVR']['MAE']:.4f} | RMSE: {testing_metrics['All_Features']['SVR']['RMSE']:.4f} | R2: {testing_metrics['All_Features']['SVR']['R2']:.4f}")
    print(f"  SVR  (Selected Top-4)    -> MAE: {testing_metrics['Selected_Features']['SVR']['MAE']:.4f} | RMSE: {testing_metrics['Selected_Features']['SVR']['RMSE']:.4f} | R2: {testing_metrics['Selected_Features']['SVR']['R2']:.4f}")
    print(f"  RF   (All Features)      -> MAE: {testing_metrics['All_Features']['RandomForest']['MAE']:.4f} | RMSE: {testing_metrics['All_Features']['RandomForest']['RMSE']:.4f} | R2: {testing_metrics['All_Features']['RandomForest']['R2']:.4f}")
    print(f"  RF   (Selected Top-4)    -> MAE: {testing_metrics['Selected_Features']['RandomForest']['MAE']:.4f} | RMSE: {testing_metrics['Selected_Features']['RandomForest']['RMSE']:.4f} | R2: {testing_metrics['Selected_Features']['RandomForest']['R2']:.4f}")
    print("-" * 76)
    print(f"  Metadata JSON : {metadata_path}")
    print(f"  Total durasi  : {total_elapsed} detik")
    print("=" * 76)


if __name__ == "__main__":
    main()
