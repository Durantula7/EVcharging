"""Build development fixtures from local course CSVs. No network or database required."""
import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIM = ROOT.parent / '01-数据' / 'dim'
OUTPUT = ROOT / 'tmp' / 'demo'
SLOTS = range(1, 97)


def read(path):
    with path.open(encoding='utf-8-sig', newline='') as source:
        rows = csv.reader(source)
        next(rows)
        yield from rows


def save(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')), encoding='utf-8')


def build(day):
    date = f'2026-09-0{day}'
    folder = OUTPUT / date
    def ods(domain):
        files = list((DIM.parent / 'ods' / domain / ('dt=' + date.replace('-', ''))).rglob('*.csv'))
        if len(files) != 1:
            raise ValueError((domain, files))
        return read(files[0])

    grids = {r[6]: dict(grid_id=r[6], street=r[0], district=r[1], lng=float(r[2]), lat=float(r[3]),
                       pile_count=0, capacity_kw=0, normal_capacity_kw=0, normal_pile_count=0)
             for r in read(DIM / 'sh_grid_500m.csv')}
    groups = {k: dict(group_key=k, pile_count=0, capacity_kw=0) for k in ['ac', 'dc', 'v2g', 'unlimited']}
    for r in read(DIM / 'pile_info.csv'):
        grid = grids[r[2]]
        group = groups['unlimited' if r[3].endswith('_inf') else r[3].split('_')[0]]
        for row in (grid, group):
            row['pile_count'] += 1
            row['capacity_kw'] += float(r[4])
        if r[7] == '正常':
            grid['normal_pile_count'] += 1
            grid['normal_capacity_kw'] += float(r[4])
    ids = sorted(g for g in grids if grids[g]['pile_count'])
    assert len(ids) == 5000 and len(grids) == 28110
    for field in ['pile_count', 'capacity_kw']:
        total = sum(g[field] for g in groups.values())
        for g in groups.values():
            g['count_share' if field == 'pile_count' else 'capacity_share'] = g[field] / total

    power = {s: {} for s in SLOTS}
    outage = set()
    for r in ods('power'):
        grid, slot = r[0], int(r[3])
        if grid not in grids:
            continue
        if day == 7 and 69 <= slot <= 80:
            outage.add((grid, slot))
        if grids[grid]['pile_count']:
            power[slot][grid] = [float(r[6]), float(r[8]), float(r[7])]
    # The course vehicle file includes duplicate (time, grid, type) records.
    # A bit field per grid/slot keeps the first row without retaining the source CSV.
    vehicles = defaultdict(dict)
    kinds = {}
    for r in ods('vehicle'):
        g = r[1]
        if g not in grids:
            continue
        slot = int(r[0][11:13]) * 4 + int(r[0][14:16]) // 15 + 1
        mask = 1 << kinds.setdefault(r[2], len(kinds))
        v = vehicles[g].setdefault(slot, [0, 0, 0])
        if not v[2] & mask:
            v[0] += float(r[3] or 0)
            v[1] += float(r[6] or 0)
            v[2] |= mask

    # A reported pile type contributes its total once, not its occupied count.
    online = {s: {} for s in SLOTS}
    for r in ods('pile'):
        online[int(r[3])][r[0]] = sum(int(float(n)) for n in r[6:54:4])

    curves = defaultdict(lambda: [[None, None] for _ in SLOTS])
    for g, row in grids.items():
        flow = vehicles[g]
        row['avg_veh_count'] = round(sum(v[0] for v in flow.values()) / len(flow), 3) if flow else None
        row['avg_charging_veh_count'] = round(sum(v[1] for v in flow.values()) / len(flow), 3) if flow else None
        cap = row['capacity_kw']
        values = [power[s][g][0] for s in SLOTS if g in power[s]]
        row['valid_slots'] = len(values)
        row['energy_kwh'] = round(sum(values) / 4, 4) if values or not cap else None
        row['avg_charge_load_kw'] = round(sum(values) / 96, 6) if values or not cap else None
        row['load_ratio'] = row['avg_charge_load_kw'] / cap if cap and values else None
        row['vehicle_pile_ratio'] = row['avg_veh_count'] / row['pile_count'] if cap and flow else None
        if not cap:
            continue
        series = [curves[k] for k in ('city', row['district'], row['street'])]
        for s in SLOTS:
            pair = power[s].get(g)
            cars = flow.get(s)
            for curve in series:
                out = curve[s - 1]
                if pair:
                    out[0] = (out[0] or 0) + pair[0]
                if cars:
                    out[1] = (out[1] or 0) + cars[0]
    missing = sum(5000 - len(power[s]) for s in range(69, 81)) if day == 7 else None
    quality = dict(missing=missing, all_missing=337320-len(outage) if day == 7 else None)
    for s in SLOTS:
        save(folder / f'{s}.data', {g: power[s].get(g, [None] * 3) + vehicles[g].get(s, [None, None])[:2] + [online[s].get(g)]
                                   for g in ids})
    save(folder / 'day.data', dict(date=date, grids=list(grids.values()), curves=curves,
                                   groups=list(groups.values()), quality=quality))
    print(date, 'grids', len(grids), 'missing', quality, 'slot 69', curves['city'][68],
          'slot 73', power[73].get('125_120'), flush=True)


if __name__ == '__main__':
    args = argparse.ArgumentParser()
    args.add_argument('--days', type=int, nargs='+', choices=range(1, 8), default=[7])
    for day in args.parse_args().days:
        build(day)
