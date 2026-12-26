"""Build local UI fixtures for Sept 7 only, without modifying the API or model."""
import json
from statistics import mean, quantiles
from math import sqrt
from prepare_demo import OUTPUT, SLOTS, save


def load(day, name):
    return json.loads((OUTPUT / f'2026-09-0{day}' / f'{name}.data').read_text(encoding='utf-8'))


def preview():
    dates = [OUTPUT / f'2026-09-0{i}' for i in range(2, 8)]
    if not all((path / 'day.data').exists() for path in dates):
        print("Forecast preview needs cached demo data for September 2-7.")
        return
    grids = {g['grid_id']: g for g in load(7, 'day')['grids'] if g['pile_count']}
    errors, actuals, residuals, series, risks = [], [], [], [], []
    for slot in SLOTS:
        frames = [load(d, slot) for d in range(2, 8)]
        predicted = {}
        overload = queue = missing = 0
        for key, grid in grids.items():
            observations = [f[key][0] for f in frames[:3] if f[key][0] is not None and f[key][0]>=0]
            cars = [f[key][4] for f in frames[:3] if f[key][4] is not None]
            estimate = mean(observations) if observations else None
            predicted[key] = round(estimate, 3) if estimate is not None else None
            actual = frames[-1][key][0]
            if estimate is not None and actual is not None and actual >= 0:
                errors.append(estimate-actual)
                actuals.append(actual)
            if estimate is not None and estimate > grid['capacity_kw']*.9:
                overload += 1
            if cars and mean(cars) > grid['pile_count']*.8:
                queue += 1
            if not cars or estimate is None:
                missing += 1
        save(OUTPUT / '2026-09-07' / f'preview-{slot}.data', predicted)
        predicted_kw = sum(v for v in predicted.values() if v is not None)
        def observed(frame):
            return sum(row[0] for row in frame.values() if row[0] is not None and row[0]>=0)
        residuals.extend(observed(f)-predicted_kw for f in frames[3:5])
        series.append(dict(slot=slot, actual_kw=round(observed(frames[-1]),2), predicted_kw=round(predicted_kw,2)))
        level = 'overload' if overload else 'queue' if queue else 'missing' if missing else 'normal'
        risks.append(dict(target_date='2026-09-07',target_slot=slot,risk=level,model_name='grid_slot_mean',
                          overload_count=overload,queue_count=queue,placeholder=True))
    limits = quantiles(residuals, n=20,method='inclusive')
    for row in series:
        row['lower_kw'] = max(0,round(row['predicted_kw'] + limits[0],2))
        row['upper_kw'] = max(0,round(row['predicted_kw'] + limits[-1],2))
    wape=sum(map(abs,errors))/sum(actuals)
    metrics=dict(wape=wape,mae_kw=mean(map(abs,errors)),rmse_kw=sqrt(mean(e*e for e in errors)),
                 baseline_wape=wape,valid_count=len(errors))
    save(OUTPUT / '2026-09-07' / 'preview.data',dict(points=series,risks=risks,metrics=metrics))
    print("Demo only:",metrics, risks[72:76])


if __name__ == '__main__':
    preview()
