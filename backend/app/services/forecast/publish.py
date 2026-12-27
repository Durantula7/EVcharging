"""Publish one consistent batch to cpw_app. Rule edits survive retraining."""
from collections import defaultdict
from datetime import datetime, timedelta
from uuid import uuid4

import numpy as np

from .evaluation import BAND, curve, evaluate, interval
from .model import BLIND, ROLLING
from .panel import DAYS, ROOT, SLOTS

DATE = DAYS[-1]
SCOPE = "全市有桩网格 × 96 时段的有效配对"


def groups(grids):
    yield "city", "", slice(None)
    for scope in ("district", "street", "grid_id"):
        members = defaultdict(list)
        for i, grid in enumerate(grids):
            members[grid[scope]].append(i)
        for name, indices in members.items():
            yield "grid" if scope == "grid_id" else scope, name, indices


def rows(grids, data):
    for i, grid in enumerate(grids):
        for s in range(SLOTS):
            target = datetime.fromisoformat(DATE) + timedelta(minutes=s * 15)
            actual = data["actual"][s, i]
            baseline = data["baseline"][s, i]
            h = data["rolling"][:, s, i]
            yield (grid["grid_id"], DATE, s + 1, target.strftime("%H:%M"), 577 + s,
                   *h[0].tolist(), ROLLING, target - timedelta(minutes=15),
                   float(actual) if np.isfinite(actual) else None,
                   float(baseline) if np.isfinite(baseline) else None,
                   *data["blind"][s, i].tolist(), *h[1:].ravel().tolist())


def publish(db, grids, data):
    ddl = (ROOT / "sql/forecast/01_forecast.sql").read_text(encoding="utf-8")
    for sql in ddl.split(";"):
        if sql.strip():
            db.execute(sql)
    db.execute_many("INSERT IGNORE INTO forecast_rules (rule_id,threshold) VALUES (%s,%s)", [
        ("F-OVERLOAD", db.settings.forecast_overload_ratio), ("F-QUEUE", db.settings.forecast_queue_ratio),
    ])
    batch = uuid4().hex
    with db._connect() as conn, conn.cursor() as cur:
        conn.begin()
        try:
            cur.executemany("""REPLACE INTO forecast_grid
                (grid_id,district,street,lng,lat,capacity_kw,pile_count)
                VALUES (%(grid_id)s,%(district)s,%(street)s,%(lng)s,%(lat)s,%(capacity_kw)s,%(pile_count)s)""", grids)
            for table, field in [("ads_forecast", "data_date"), ("ads_forecast_series", "date"),
                                 ("ads_forecast_metrics", "date"), ("forecast_calibration", "date"),
                                 ("forecast_evaluation", "date")]:
                cur.execute(f"DELETE FROM {table} WHERE {field}=%s", (DATE,))
            sql = """INSERT INTO ads_forecast
                     (grid_id,data_date,slot,p96,time_idx,charge_load,predicted_charging_veh_count,
                      model_name,issued_at,actual_kw,baseline_kw,blind_kw,blind_cars,kw2,cars2,kw3,cars3,kw4,cars4)
                     VALUES (""" + ",".join(["%s"] * 19) + ")"
            from itertools import islice
            stream = rows(grids, data)
            count = 0
            while chunk := list(islice(stream, 5000)):
                cur.executemany(sql, chunk)
                count += len(chunk)
                if count % 100000 == 0:
                    print(f"已写入 {count} 网格时段", flush=True)
            for name, pred in [(ROLLING, data["rolling"][0, :, :, 0]), (BLIND, data["blind"][:, :, 0])]:
                residuals = data[name]
                bands = [(DATE, name, scope, key, *interval(residuals[:, idx]))
                         for scope, key, idx in groups(grids)]
                cur.executemany("INSERT INTO forecast_calibration VALUES (%s,%s,%s,%s,%s,%s,%s)", bands)
                metrics = evaluate(data["actual"], pred, data["baseline"])
                cur.execute("INSERT INTO forecast_evaluation (date,model_name,details) VALUES (%s,%s,%s)",
                            (DATE, name, str(data[name + "_diagnostics"])))
                cur.execute("""INSERT INTO ads_forecast_metrics
                            (date,model_name,evaluation_scope,batch_id,wape,mae_kw,rmse_kw,baseline_wape,
                             valid_count,relative_improvement,no_gap_wape,no_gap_count)
                            VALUES (%(date)s,%(name)s,%(scope)s,%(batch)s,%(wape)s,%(mae_kw)s,%(rmse_kw)s,
                              %(baseline_wape)s,%(valid_count)s,%(relative_improvement)s,%(no_gap_wape)s,%(no_gap_count)s)""",
                            dict(date=DATE, name=name, scope=SCOPE, batch=batch, **metrics))
                points = curve(data["actual"], pred, data["baseline"], interval(residuals))
                cur.executemany("""INSERT INTO ads_forecast_series
                            (date,slot,model_name,actual_kw,predicted_kw,baseline_kw,forecast_total_kw,
                             valid_count,expected_count,lower_kw,upper_kw,band_method)
                            VALUES (%(date)s,%(slot)s,%(name)s,%(actual_kw)s,%(predicted_kw)s,%(baseline_kw)s,
                              %(forecast_total_kw)s,%(valid_count)s,%(expected_count)s,%(lower_kw)s,%(upper_kw)s,%(band)s)""",
                            [dict(date=DATE, name=name, band=BAND, **p) for p in points])
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    print(f"已发布 {count} 个网格时段，批次 {batch}", flush=True)
