"""Rebuild and publish the September holdout. No test-day observations enter fitting."""
import argparse
import csv
import json
import os
from pathlib import Path
import sys

os.environ["OPENBLAS_NUM_THREADS"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

import numpy as np

from app.data_sources.mysql_repo import MySQLRepository
from app.services.forecast.evaluation import evaluate, diagnostics, summary, curve
from app.services.forecast import boost
from app.services.forecast.quality import audited_day
from app.services.forecast.model import (
    BLIND, ROLLING, mean_valid, predict_blind, predict_rolling, profile, train,
)
from app.services.forecast.panel import DAYS, LOAD, SLOTS, WORK, profiles


def run(db, grids, reuse):
    static = np.array([(r["capacity_kw"], r["pile_count"]) for r in grids], dtype=float)
    days, extras = [], []
    for date in DAYS[:4]:
        day, features, _ = audited_day(db, grids, date, reuse)
        days.append(day)
        extras.append(features)
    print("Fitting LightGBM load model on Sep 2-4", flush=True)
    trees = boost.fit(days, static, extras)
    (WORK / "lightgbm.txt").write_text(trees.model_to_string(), encoding="utf-8")
    raw_prediction = boost.forecast(trees, days, static, extras)
    # The first strength meeting a 2% city target on the Sep 4 inner workday holdout.
    forecast_kw = boost.reconcile(raw_prediction, days, .90)
    del extras, trees
    training = np.concatenate(days)
    print("Fitting ridge models on Sep 2-4", flush=True)
    models = train(training, static)
    baseline = mean_valid(np.stack(days[1:])[:, :, :, LOAD])
    template = profile(training, 4)
    blind = predict_blind(models[0], template, static)
    ridge_day = blind[..., LOAD].copy()
    blind[..., LOAD] = forecast_kw
    np.savez(WORK / "before_test.npz", blind=blind, baseline=baseline,
             **{f"weights_{s}": w for s, w in models.items()})
    residuals = {BLIND: [], ROLLING: []}
    validation = {}
    for date in DAYS[4:6]:
        valid, _, _ = audited_day(db, grids, date, reuse)
        one = boost.rolling_load(forecast_kw, valid, 1)[0]
        validation[date] = {}
        for name, forecast in [(BLIND, forecast_kw), (ROLLING, one)]:
            error = valid[..., LOAD] - forecast
            if date == DAYS[4] and name == ROLLING:
                # The first issue would precede completion of the training phase.
                error[0] = np.nan
            residuals[name].append(error)
            validation[date][name] = summary(valid[..., LOAD], forecast, np.isfinite(error))
        days.append(valid)
    print("Validation complete. Frozen full-day forecast saved before opening Sep 7", flush=True)
    test, _, raw = audited_day(db, grids, DAYS[-1], reuse)
    rolling = predict_rolling(models, template, static, days[-1], test)
    ridge_step = rolling[0, ..., LOAD].copy()
    rolling[..., LOAD] = boost.rolling_load(forecast_kw, test)
    if not np.isfinite(rolling).all() or not np.isfinite(blind).all():
        raise ValueError("模型产生了非有限预测值")
    np.savez(WORK / "rolling.npz", rolling=rolling)
    actual = test[:, :, LOAD]
    result = dict(rolling=rolling, blind=blind, baseline=baseline, actual=actual,
                  **{name: np.concatenate(r) for name, r in residuals.items()})
    report = {"validation": validation, "train_samples": int(np.isfinite(training[SLOTS:, :, LOAD]).sum()),
              "observed_count": int(np.isfinite(actual).sum()), "candidates": actual.size}
    for name, prediction in [(ROLLING, rolling[0]), (BLIND, blind)]:
        report[name] = evaluate(actual, prediction[..., LOAD], baseline)
        info = diagnostics(actual, prediction[..., LOAD], baseline, days[-1][..., LOAD],
                           float(np.nanmean(training[SLOTS:, :, LOAD])),
                           ridge_day if name == BLIND else ridge_step, raw)
        report[name].update(info)
        result[name + "_diagnostics"] = json.dumps(info, ensure_ascii=False, allow_nan=False)
    np.savez(WORK / "results.npz", ids=[g["grid_id"] for g in grids], **result)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    (WORK / "scores.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return result


def write_comparison(result):
    """Export matched subtotals separately from the sum over all piled grids."""
    def series(predictions):
        return curve(result["actual"], predictions, result["baseline"], (None, None))

    blind = series(result["blind"][..., LOAD])
    rolling = series(result["rolling"][0, ..., LOAD])
    path = WORK / "9月7日全市预测与实测对照.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        header = ["日期", "目标时刻", "有效网格数", "仅预测网格数", "实测配对小计(kW)", "同段基线配对小计(kW)"]
        for name in ("盲测", "滚动"):
            header.extend(name + label for label in ("全市预测总量(kW)", "仅预测小计(kW)", "配对预测小计(kW)",
                                                        "偏差(kW)", "绝对误差(kW)", "绝对相对误差(%)"))
        writer.writerow([*header, "故障窗口"])
        for i, (b, r) in enumerate(zip(blind, rolling, strict=True)):
            row = [DAYS[-1], f"{i // 4:02d}:{i % 4 * 15:02d}", b["valid_count"],
                   b["prediction_only_count"], b["actual_kw"], b["baseline_kw"]]
            for p in (b, r):
                row.extend(p[k] for k in ("forecast_total_kw", "prediction_only_kw", "paired_predicted_kw",
                                          "error_kw", "absolute_error_kw"))
                row.append(p["relative_error"] * 100 if p["relative_error"] is not None else None)
            row.append("是" if 68 <= i < 80 else "否")
            writer.writerow(round(v, 2) if isinstance(v, float) else v for v in row)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reuse-panel", action="store_true", help="Use locally extracted daily DWS arrays")
    parser.add_argument("--no-publish", action="store_true", help="Evaluate locally without writing SQL")
    parser.add_argument("--publish-only", action="store_true", help="Publish a completed local run")
    args = parser.parse_args()
    db = MySQLRepository(readonly=args.no_publish)
    try:
        grids = profiles(db)
        if args.publish_only:
            with np.load(WORK / "results.npz", allow_pickle=False) as data:
                if not np.array_equal(data["ids"], [g["grid_id"] for g in grids]):
                    raise ValueError("网格维表与模型不匹配")
                result = {k: data[k] for k in data if k != "ids"}
                if BLIND not in result or ROLLING not in result:
                    raise ValueError("旧批次不匹配，请重新运行训练")
        else:
            result = run(db, grids, args.reuse_panel)
        write_comparison(result)
        if not args.no_publish:
            from app.services.forecast.publish import publish
            publish(db, grids, result)
    finally:
        db.close()


if __name__ == "__main__":
    main()
