"""Declarative HBase access paths: matching boundaries, key compilation, proof metadata."""
from __future__ import annotations

from dataclasses import replace

import pytest

from app.agents.lexicon import VALID_DATE_MAX
from app.agents.query.access_paths import (
    HBASE_ACCESS_PATHS,
    HBaseAccessPath,
    access_path_for_goal,
    compile_hbase_plan,
    hbase_required_metadata_columns,
    match_access_paths,
    resolve_access_path,
    validate_hbase_result,
)


DAY = "2026-09-07"
STREET = {"district": "杨浦区", "street": "长海路街道"}
DISTRICT = {"district": "杨浦区"}


def _spec(**overrides):
    base = {"metric": "charge_load_kw", "intent": "aggregate", "group_by": [], "date": DAY}
    base.update(overrides)
    return base


@pytest.mark.parametrize("spec,expected", [
    (_spec(grid_id="125_120", date=VALID_DATE_MAX, metric="avg_charge_load_kw"), "grid_latest"),
    (_spec(grid_id="125_120", metric="energy_kwh", group_by=["grid_id"]), "grid_latest"),
    (_spec(grid_id="125_120", slot=5), "grid_15min_point"),
    (_spec(grid_id="125_120", slot=79, metric="veh_count", group_by=["grid_id"]), "grid_15min_point"),
    (_spec(grid_id="125_120", group_by=["slot"], intent="time"), "grid_15min_curve"),
    (_spec(**STREET, slot=73), "street_point"),
    (_spec(**STREET, slot=73, group_by=["street"]), "street_point"),
    (_spec(**STREET, slot=73, group_by=["district", "street"]), "street_point"),
    (_spec(**STREET, group_by=["slot"], intent="time"), "street_15min_curve"),
    (_spec(**STREET, metric="energy_kwh"), "street_daily"),
    (_spec(**STREET, metric="energy_kwh", group_by=["district", "street"]), "street_daily"),
    (_spec(group_by=["slot"], intent="time"), "city_15min_curve"),
    (_spec(slot=73), "city_point"),
    (_spec(metric="energy_kwh"), "city_daily"),
    (_spec(metric="peak_load_kw", group_by=[]), "city_daily"),
    (_spec(**DISTRICT, group_by=["slot"], intent="time"), "district_15min_curve"),
    (_spec(**DISTRICT, slot=73), "district_point"),
    (_spec(**DISTRICT, slot=73, group_by=["district"]), "district_point"),
    (_spec(**DISTRICT, metric="energy_kwh"), "district_daily"),
    (_spec(**DISTRICT, metric="energy_kwh", group_by=["district"]), "district_daily"),
])
def test_registry_matches_supported_shapes(spec, expected):
    matches = match_access_paths(spec)
    assert [path.id for path in matches] == [expected]
    assert resolve_access_path(spec).id == expected


@pytest.mark.parametrize("spec", [
    _spec(**STREET),                                  # street point lacks slot
    _spec(**STREET, slot=0),
    _spec(**STREET, slot=97),
    _spec(**STREET, slot=73, metric="veh_count"),
    _spec(**STREET, slot=73, group_by=["district"]),
    _spec(**STREET, slot=73, date=None),
    _spec(**STREET, metric="energy_kwh", slot=73),
    _spec(**STREET, group_by=["slot"], intent="time", date=None),
    _spec(**STREET, group_by=["slot"], intent="time", slot=10),
    _spec(grid_id="125_120"),                          # grid point lacks slot and is not latest
    _spec(grid_id="125_120", date="2026-09-06", metric="avg_charge_load_kw"),
    _spec(grid_id="125_120", slot=73, date=None),
    _spec(grid_id="125_120", slot=73, metric="avg_charge_load_kw"),
    _spec(grid_id="125_120", group_by=["slot"], intent="time", slot=73),
    _spec(**STREET, slot=73, date_range=[DAY, DAY]),
    _spec(**STREET, slot=73, top_n=3),
    _spec(grid_id="125_120", group_by=["slot"], intent="time", date_range=[DAY, DAY]),
    {"metric": "charge_load_kw", "intent": "aggregate"},
    _spec(group_by=["slot"], intent="time", date_range=["2026-09-01", DAY]),
    _spec(slot=73, date_range=["2026-09-01", DAY]),
    _spec(**DISTRICT, metric="energy_kwh", group_by=["district", "street"]),
    _spec(**DISTRICT, metric="pile_count", slot=73),
    _spec(metric="grid_count"),
])
def test_registry_rejects_unsupported_or_blocked_shapes(spec):
    assert match_access_paths(spec) == []
    assert resolve_access_path(spec) is None


def test_registry_detects_ambiguous_matches():
    duplicate = replace(access_path_for_goal("street_point"), id="street_point_duplicate")
    with pytest.raises(ValueError, match="street_point_duplicate"):
        resolve_access_path(_spec(**STREET, slot=73), (access_path_for_goal("street_point"), duplicate))


def test_registry_accepts_an_added_descriptor_without_router_branches():
    custom = HBaseAccessPath(
        id="street_veh_point", legacy_kind="street_veh_point", lookup_type="street_15min",
        table="street_15min", goal="street_veh_point", scan_kind="point", cost_tier="point",
        scope="street", key_fields=("district", "street"), metrics=frozenset({"veh_count"}),
        group_by=((),), intent="aggregate", slot_rule="required", date_rule="required",
        include_date=True, include_slot=True,
        rowkey_template="{district}|{street}|{date}|{slot:02d}",
        coverage_fields=("date", "date_range"),
    )
    spec = _spec(**STREET, slot=7, metric="veh_count")
    assert resolve_access_path(spec, (*HBASE_ACCESS_PATHS, custom)).id == "street_veh_point"
    assert access_path_for_goal("street_veh_point") is None  # default registry untouched


def test_generic_key_compiler_covers_point_prefix_and_daily_paths():
    street = resolve_access_path(_spec(**STREET, slot=7))
    plan = {"scope": STREET, "window": {"date": DAY, "slot": 7}}
    params = compile_hbase_plan(plan, street, _spec(**STREET, slot=7))
    assert params == {"lookup_type": "street_15min", "district": "杨浦区", "street": "长海路街道",
                      "date": DAY, "slot": 7, "rowkey": f"杨浦区|长海路街道|{DAY}|07"}
    assert plan["goal"] == "street_point" and plan["tool_name"] == "hbase_lookup"
    assert plan["strategy"] == "tool_lookup" and plan["sql"] is None and plan["display_sql"] is None

    curve = resolve_access_path(_spec(**STREET, group_by=["slot"], intent="time"))
    assert curve.compile_params(STREET, {"date": DAY}, {}) == {
        "lookup_type": "street_15min", "district": "杨浦区", "street": "长海路街道",
        "date": DAY, "row_prefix": f"杨浦区|长海路街道|{DAY}|",
    }

    latest = resolve_access_path(_spec(grid_id="125_120", date=VALID_DATE_MAX,
                                       metric="avg_charge_load_kw"))
    assert latest.compile_params({"grid_id": "125_120"}, {}, {}) == {
        "lookup_type": "grid_latest", "grid_id": "125_120", "rowkey": "125_120",
    }

    daily = resolve_access_path(_spec(**STREET, metric="energy_kwh"))
    assert daily.compile_params(STREET, {"date": DAY}, {}) == {
        "lookup_type": "street_daily", "district": "杨浦区", "street": "长海路街道",
        "date": DAY, "rowkey": f"杨浦区|长海路街道|{DAY}",
    }

    grid_curve = resolve_access_path(_spec(grid_id="125_120", group_by=["slot"], intent="time"))
    assert grid_curve.compile_params({"grid_id": "125_120"}, {"date": DAY}, {}) == {
        "lookup_type": "grid_15min", "grid_id": "125_120", "date": DAY,
        "row_prefix": f"125_120|{DAY}|",
    }


def test_required_metadata_columns_are_derived_from_paths():
    assert hbase_required_metadata_columns() == {
        "street_15min": ("grid_count", "missing_count"),
        "city_15min": ("grid_count", "missing_count"),
        "district_15min": ("grid_count", "missing_count"),
    }
    assert access_path_for_goal("street_point").required_metadata_columns == ("grid_count", "missing_count")
    assert access_path_for_goal("city_point").required_metadata_columns == ("grid_count", "missing_count")
    assert access_path_for_goal("district_point").required_metadata_columns == ("grid_count", "missing_count")


def test_city_and_district_keys_compile_from_the_same_descriptor_rules():
    curve = resolve_access_path(_spec(group_by=["slot"], intent="time"))
    assert curve.compile_params({}, {"date": DAY}, {}) == {
        "lookup_type": "city_15min", "date": DAY, "row_prefix": f"{DAY}|",
    }
    point = resolve_access_path(_spec(slot=73))
    assert point.compile_params({}, {"date": DAY, "slot": 73}, {}) == {
        "lookup_type": "city_15min", "date": DAY, "slot": 73, "rowkey": f"{DAY}|73",
    }
    daily = resolve_access_path(_spec(metric="energy_kwh"))
    assert daily.compile_params({}, {"date": DAY}, {}) == {
        "lookup_type": "city_daily", "date": DAY, "rowkey": DAY,
    }
    district_curve = resolve_access_path(_spec(**DISTRICT, group_by=["slot"], intent="time"))
    assert district_curve.compile_params(DISTRICT, {"date": DAY}, {}) == {
        "lookup_type": "district_15min", "district": "杨浦区", "date": DAY,
        "row_prefix": f"杨浦区|{DAY}|",
    }
    district_daily = resolve_access_path(_spec(**DISTRICT, metric="pile_count"))
    assert district_daily.compile_params(DISTRICT, {"date": DAY}, {}) == {
        "lookup_type": "district_daily", "district": "杨浦区", "date": DAY,
        "rowkey": f"杨浦区|{DAY}",
    }


def test_area_point_validators_project_grid_coverage_and_reject_mismatches():
    row = {"date": DAY, "slot": 73, "district": "杨浦区", "charge_load_kw": 31000.0,
           "grid_count": 16, "missing_count": 2}
    coverage, limitations = {}, []
    rows, status = validate_hbase_result("district_point", [row], {"date": DAY, "slot": 73},
                                         DISTRICT, "charge_load_kw", coverage, limitations, "ok")
    assert status == "ok" and rows == [{"date": DAY, "slot": 73, "district": "杨浦区",
                                        "charge_load_kw": 31000.0}]
    assert coverage == {"grid_count": 16, "expected_count": 16, "observed_count": 14, "missing_count": 2}
    assert limitations == []

    coverage, limitations = {}, []
    city_row = {k: v for k, v in row.items() if k != "district"}
    rows, status = validate_hbase_result("city_point", [city_row], {"date": DAY, "slot": 73},
                                         {}, "charge_load_kw", coverage, limitations, "ok")
    assert status == "ok" and rows == [{"date": DAY, "slot": 73, "charge_load_kw": 31000.0}]
    assert coverage["grid_count"] == 16 and limitations == []

    coverage, limitations = {}, []
    rows, status = validate_hbase_result("district_point", [{**row, "missing_count": 16}],
                                         {"date": DAY, "slot": 73}, DISTRICT, "charge_load_kw",
                                         coverage, limitations, "ok")
    assert status == "empty" and rows == [] and coverage["observed_count"] == 0
    assert any("未按零计算" in note for note in limitations)

    with pytest.raises(ValueError, match="日期、时段或行政区"):
        validate_hbase_result("district_point", [{**row, "district": "虹口区"}],
                              {"date": DAY, "slot": 73}, DISTRICT, "charge_load_kw", {}, [], "ok")


def test_street_point_validator_projects_grid_coverage_and_empties_fully_missing():
    path = access_path_for_goal("street_point")
    row = {"date": DAY, "slot": 73, "district": "杨浦区", "street": "长海路街道",
           "charge_load_kw": 4777.0, "grid_count": 40, "missing_count": 3}
    coverage, limitations = {}, []
    rows, status = validate_hbase_result("street_point", [row], {"date": DAY, "slot": 73},
                                         STREET, "charge_load_kw", coverage, limitations, "ok")
    assert status == "ok" and rows == [{"date": DAY, "slot": 73, "district": "杨浦区",
                                        "street": "长海路街道", "charge_load_kw": 4777.0}]
    assert coverage == {"grid_count": 40, "expected_count": 40, "observed_count": 37, "missing_count": 3}
    assert limitations == []

    coverage, limitations = {}, []
    missing = {**row, "missing_count": 40}
    rows, status = validate_hbase_result("street_point", [missing], {"date": DAY, "slot": 73},
                                         STREET, "charge_load_kw", coverage, limitations, "ok")
    assert status == "empty" and rows == []
    assert coverage["observed_count"] == 0 and coverage["missing_count"] == 40
    assert any("未按零计算" in note for note in limitations)

    with pytest.raises(ValueError, match="日期、时段或街镇"):
        validate_hbase_result("street_point", [{**row, "slot": 72}], {"date": DAY, "slot": 73},
                              STREET, "charge_load_kw", {}, [], "ok")
    assert validate_hbase_result("history", [], {}, {}, "charge_load_kw", {}, [], "ok") is None
