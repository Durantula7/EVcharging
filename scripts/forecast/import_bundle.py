"""Install the versioned P4 snapshot without training, raw CSV files or a running API."""
import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.data_sources.mysql_repo import MySQLRepository
from app.services.forecast.model import BLIND, ROLLING
from app.services.forecast.publish import DATE, publish


def load_bundle():
    folder = ROOT / "artifacts/forecast"
    scores = json.loads((folder / "scores.json").read_text(encoding="utf-8"))
    with np.load(folder / "results.npz", allow_pickle=False) as data:
        grids = json.loads(str(data["grids"]))
        if len(grids) != 5000 or list(data["ids"]) != [r["grid_id"] for r in grids]:
            raise ValueError("预测网格索引不匹配")
        result = {key: data[key] for key in data.files if key not in ("ids", "grids")}
    from app.services.forecast.evaluation import evaluate
    for model, array, shape in [(BLIND, "blind", (96,5000,2)), (ROLLING, "rolling", (4,96,5000,2))]:
        values = result[array]
        if values.shape != shape or not np.isfinite(values).all() or (values < 0).any():
            raise ValueError("预测文件不完整")
        pred = values if model == BLIND else values[0]
        metrics = evaluate(result["actual"], pred[...,0], result["baseline"])
        if any(not np.isclose(v, scores[model][k]) for k,v in metrics.items()):
            raise ValueError("预测结果与随包评分不一致")
    return grids, result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--replace", action="store_true", help="Replace the existing September 7 forecast batch")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    if args.verify_only:
        load_bundle()
        print("P4 bundle verified")
        return
    db = MySQLRepository()
    try:
        tables = {next(iter(row.values())) for row in db.fetch_all("SHOW TABLES")}
        if not args.replace and "ads_forecast" in tables and db.fetch_one(
                "SELECT 1 FROM ads_forecast WHERE data_date=%s LIMIT 1", (DATE,)):
            print("P4 forecast already present. Keeping existing batch.")
            return
        grids, result = load_bundle()
        publish(db, grids, result)
    finally:
        db.close()


if __name__ == "__main__":
    main()
