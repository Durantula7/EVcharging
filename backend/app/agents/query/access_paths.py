"""Declarative HBase access paths.

Each path describes one physical lookup shape: which scope/time/metric shape it
accepts, how its key is compiled, what coverage proof and metadata it requires,
and (when needed) how its result is validated and projected. Routing resolves a
query against this registry; adding a new HBase shape means adding a descriptor,
not branching in ``route()``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable

from app.agents.lexicon import VALID_DATE_MAX


_BLOCKED_KEYS = frozenset({
    "date_range", "slot_window", "threshold", "op", "count_of", "direction",
    "top_n", "compare_districts", "street_keys",
})
_SNAPSHOT_METRICS = frozenset({
    "energy_kwh", "avg_charge_load_kw", "load_ratio", "avg_veh_count",
    "avg_charging_veh_count", "pile_count", "capacity_kw",
})
_SLOT_METRICS = frozenset({
    "charge_load_kw", "veh_count", "charging_veh_count", "energy_kwh",
    "load_ratio", "capacity_kw",
})
_CITY_DAILY_METRICS = frozenset({
    "energy_kwh", "peak_load_kw", "load_ratio", "capacity_kw", "pile_count",
})
_DISTRICT_DAILY_METRICS = frozenset({
    "energy_kwh", "load_ratio", "capacity_kw", "pile_count",
})
_STREET_GROUPS = ((), ("street",), ("district", "street"))
_GRID_GROUPS = ((), ("grid_id",))
_AREA_GROUPS = ((), ("district",))

Validator = Callable[
    ["HBaseAccessPath", list[dict[str, Any]], dict[str, Any], dict[str, Any], str,
     dict[str, Any], list[str], str],
    tuple[list[dict[str, Any]], str],
]


def _slot_number(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    return number if 1 <= number <= 96 else None


def validate_street_point(
    path: "HBaseAccessPath",
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    scope: dict[str, Any],
    metric: str,
    coverage: dict[str, Any],
    limitations: list[str],
    status: str,
) -> tuple[list[dict[str, Any]], str]:
    """Validate one street point row and project grid coverage evidence."""
    target_date = str(window.get("date") or "")[:10]
    slot_req = window.get("slot")
    if len(rows) != 1:
        raise ValueError("HBase 街道点查应返回唯一记录。")
    row = rows[0]
    district_req = str((scope or {}).get("district") or "")
    street_req = str((scope or {}).get("street") or "")
    if (not target_date or slot_req is None
            or str(row.get("date") or "")[:10] != target_date
            or int(row.get("slot") or 0) != int(slot_req)
            or (district_req and str(row.get("district") or "") != district_req)
            or (street_req and str(row.get("street") or "") != street_req)):
        raise ValueError("HBase 街道点查的日期、时段或街镇与请求不一致。")
    grid_count = missing_count = None
    if {"grid_count", "missing_count"} <= set(path.required_metadata_columns):
        try:
            grid_count = int(row.get("grid_count"))
            missing_count = int(row.get("missing_count"))
        except (TypeError, ValueError):
            grid_count = missing_count = None
    if (grid_count is not None and grid_count > 0
            and missing_count is not None and 0 <= missing_count <= grid_count):
        coverage.update(grid_count=grid_count, expected_count=grid_count,
                        observed_count=grid_count - missing_count,
                        missing_count=missing_count)
    else:
        limitations.append("HBase 街道点查缺少网格覆盖计数，未按全量覆盖处理。")
    if row.get(metric) is None or (grid_count is not None and missing_count == grid_count):
        rows = []
        status = "empty"
        limitations.append("该范围没有有效测量值，未按零计算。")
    else:
        rows = [{k: row.get(k) for k in ("date", "slot", "district", "street", metric)
                 if row.get(k) is not None}]
    return rows, status


def validate_area_point(
    path: "HBaseAccessPath",
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    scope: dict[str, Any],
    metric: str,
    coverage: dict[str, Any],
    limitations: list[str],
    status: str,
) -> tuple[list[dict[str, Any]], str]:
    """Validate one city/district point row and project grid coverage evidence."""
    target_date = str(window.get("date") or "")[:10]
    slot_req = window.get("slot")
    if len(rows) != 1:
        raise ValueError("HBase 区域点查应返回唯一记录。")
    row = rows[0]
    district_req = str((scope or {}).get("district") or "")
    if (not target_date or slot_req is None
            or str(row.get("date") or "")[:10] != target_date
            or int(row.get("slot") or 0) != int(slot_req)
            or (district_req and str(row.get("district") or "") != district_req)):
        raise ValueError("HBase 区域点查的日期、时段或行政区与请求不一致。")
    grid_count = missing_count = None
    if {"grid_count", "missing_count"} <= set(path.required_metadata_columns):
        try:
            grid_count = int(row.get("grid_count"))
            missing_count = int(row.get("missing_count"))
        except (TypeError, ValueError):
            grid_count = missing_count = None
    if (grid_count is not None and grid_count > 0
            and missing_count is not None and 0 <= missing_count <= grid_count):
        coverage.update(grid_count=grid_count, expected_count=grid_count,
                        observed_count=grid_count - missing_count,
                        missing_count=missing_count)
    else:
        limitations.append("HBase 区域点查缺少网格覆盖计数，未按全量覆盖处理。")
    if row.get(metric) is None or (grid_count is not None and missing_count == grid_count):
        rows = []
        status = "empty"
        limitations.append("该范围没有有效测量值，未按零计算。")
    else:
        rows = [{k: row.get(k) for k in ("date", "slot", "district", metric)
                 if row.get(k) is not None}]
    return rows, status


@dataclass(frozen=True)
class HBaseAccessPath:
    """One declarative HBase lookup/scan capability."""

    id: str
    legacy_kind: str
    lookup_type: str
    table: str
    goal: str
    scan_kind: str                 # point | prefix_scan
    cost_tier: str                 # point | curve
    scope: str                     # grid | street | district | city
    key_fields: tuple[str, ...]
    metrics: frozenset[str]
    group_by: tuple[tuple[str, ...], ...]
    intent: str | None = "aggregate"
    slot_rule: str = "forbidden"   # required | forbidden
    date_rule: str = "required"    # required | latest_default | optional
    include_date: bool = True
    include_slot: bool = False
    rowkey_template: str | None = None
    prefix_template: str | None = None
    expected_rows: int = 1
    required_metadata_columns: tuple[str, ...] = ()
    coverage_fields: tuple[str, ...] = ("date", "date_range", "grid_id")
    validator: Validator | None = None

    def matches(self, spec: dict[str, Any]) -> bool:
        if not isinstance(spec, dict) or spec.keys() & _BLOCKED_KEYS:
            return False
        if self.scope == "grid":
            if not spec.get("grid_id"):
                return False
        elif self.scope == "street":
            if not spec.get("street") or spec.get("grid_id"):
                return False
        elif self.scope == "district":
            if not spec.get("district") or spec.get("street") or spec.get("grid_id"):
                return False
        elif self.scope == "city":
            if any(spec.get(key) for key in ("district", "street", "grid_id")):
                return False
        else:
            return False
        if tuple(spec.get("group_by") or ()) not in self.group_by:
            return False
        if spec.get("metric") not in self.metrics:
            return False
        if self.intent is not None and spec.get("intent", "aggregate") != self.intent:
            return False
        raw_slot = spec.get("slot")
        if self.slot_rule == "required":
            if _slot_number(raw_slot) is None:
                return False
        elif self.slot_rule == "forbidden":
            if raw_slot not in (None, "", 0):
                return False
        else:
            return False
        if self.date_rule == "required":
            if not spec.get("date"):
                return False
        elif self.date_rule == "latest_default":
            if spec.get("date", VALID_DATE_MAX) != VALID_DATE_MAX:
                return False
        elif self.date_rule != "optional":
            return False
        return True

    def compile_params(
        self,
        scope: dict[str, Any] | None,
        window: dict[str, Any] | None,
        spec: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        scope, window, spec = scope or {}, window or {}, spec or {}
        values: dict[str, Any] = {}
        for field in self.key_fields:
            value = scope.get(field)
            if value in (None, ""):
                value = spec.get(field)
            if value in (None, ""):
                raise ValueError(f"HBase 访问路径 {self.id} 缺少范围字段 {field}。")
            values[field] = str(value)
        day = window.get("date") or spec.get("date") or VALID_DATE_MAX
        if self.include_date:
            values["date"] = str(day)[:10]
        if self.include_slot:
            slot = _slot_number(window.get("slot") if window.get("slot") is not None else spec.get("slot"))
            if slot is None:
                raise ValueError(f"HBase 访问路径 {self.id} 缺少有效时段。")
            values["slot"] = slot
        params: dict[str, Any] = {"lookup_type": self.lookup_type, **values}
        if self.rowkey_template:
            params["rowkey"] = self.rowkey_template.format(**values)
        elif self.prefix_template:
            params["row_prefix"] = self.prefix_template.format(**values)
        return params


HBASE_ACCESS_PATHS: tuple[HBaseAccessPath, ...] = (
    HBaseAccessPath(
        id="grid_latest", legacy_kind="grid_latest", lookup_type="grid_latest",
        table="grid_latest", goal="grid_latest", scan_kind="point", cost_tier="point",
        scope="grid", key_fields=("grid_id",), metrics=_SNAPSHOT_METRICS, group_by=_GRID_GROUPS,
        intent="aggregate", slot_rule="forbidden", date_rule="latest_default",
        include_date=False, include_slot=False, rowkey_template="{grid_id}",
        coverage_fields=("date", "date_range", "grid_id"),
    ),
    HBaseAccessPath(
        id="grid_15min_point", legacy_kind="grid_15min", lookup_type="grid_15min",
        table="grid_15min", goal="grid_15min", scan_kind="point", cost_tier="point",
        scope="grid", key_fields=("grid_id",), metrics=_SLOT_METRICS, group_by=_GRID_GROUPS,
        intent="aggregate", slot_rule="required", date_rule="required",
        include_date=True, include_slot=True, rowkey_template="{grid_id}|{date}|{slot:02d}",
        coverage_fields=("date", "date_range", "grid_id"),
    ),
    HBaseAccessPath(
        id="grid_15min_curve", legacy_kind="grid_15min", lookup_type="grid_15min",
        table="grid_15min", goal="grid_curve", scan_kind="prefix_scan", cost_tier="curve",
        scope="grid", key_fields=("grid_id",), metrics=frozenset({"charge_load_kw"}),
        group_by=(("slot",),), intent=None, slot_rule="forbidden", date_rule="required",
        include_date=True, include_slot=False, prefix_template="{grid_id}|{date}|",
        expected_rows=96, coverage_fields=("date", "date_range", "grid_id"),
    ),
    HBaseAccessPath(
        id="street_15min_curve", legacy_kind="street_15min", lookup_type="street_15min",
        table="street_15min", goal="curve", scan_kind="prefix_scan", cost_tier="curve",
        scope="street", key_fields=("district", "street"), metrics=frozenset({"charge_load_kw"}),
        group_by=(("slot",),), intent=None, slot_rule="forbidden", date_rule="required",
        include_date=True, include_slot=False, prefix_template="{district}|{street}|{date}|",
        expected_rows=96, coverage_fields=("date", "date_range"),
    ),
    HBaseAccessPath(
        id="street_point", legacy_kind="street_point", lookup_type="street_15min",
        table="street_15min", goal="street_point", scan_kind="point", cost_tier="point",
        scope="street", key_fields=("district", "street"), metrics=frozenset({"charge_load_kw"}),
        group_by=_STREET_GROUPS, intent="aggregate", slot_rule="required", date_rule="required",
        include_date=True, include_slot=True, rowkey_template="{district}|{street}|{date}|{slot:02d}",
        required_metadata_columns=("grid_count", "missing_count"),
        coverage_fields=("date", "date_range"), validator=validate_street_point,
    ),
    HBaseAccessPath(
        id="street_daily", legacy_kind="street_daily", lookup_type="street_daily",
        table="street_daily", goal="street_daily", scan_kind="point", cost_tier="point",
        scope="street", key_fields=("district", "street"), metrics=frozenset({"energy_kwh"}),
        group_by=_STREET_GROUPS, intent="aggregate", slot_rule="forbidden", date_rule="optional",
        include_date=True, include_slot=False, rowkey_template="{district}|{street}|{date}",
        coverage_fields=("date", "date_range"),
    ),
    HBaseAccessPath(
        id="city_15min_curve", legacy_kind="city_15min", lookup_type="city_15min",
        table="city_15min", goal="curve", scan_kind="prefix_scan", cost_tier="curve",
        scope="city", key_fields=(), metrics=frozenset({"charge_load_kw"}),
        group_by=(("slot",),), intent=None, slot_rule="forbidden", date_rule="required",
        include_date=True, include_slot=False, prefix_template="{date}|",
        expected_rows=96, coverage_fields=("date", "date_range"),
    ),
    HBaseAccessPath(
        id="city_point", legacy_kind="city_point", lookup_type="city_15min",
        table="city_15min", goal="city_point", scan_kind="point", cost_tier="point",
        scope="city", key_fields=(), metrics=frozenset({"charge_load_kw"}),
        group_by=((),), intent="aggregate", slot_rule="required", date_rule="required",
        include_date=True, include_slot=True, rowkey_template="{date}|{slot:02d}",
        required_metadata_columns=("grid_count", "missing_count"),
        coverage_fields=("date", "date_range"), validator=validate_area_point,
    ),
    HBaseAccessPath(
        id="city_daily", legacy_kind="city_daily", lookup_type="city_daily",
        table="city_daily", goal="city_daily", scan_kind="point", cost_tier="point",
        scope="city", key_fields=(), metrics=_CITY_DAILY_METRICS,
        group_by=((),), intent="aggregate", slot_rule="forbidden", date_rule="required",
        include_date=True, include_slot=False, rowkey_template="{date}",
        coverage_fields=("date", "date_range"),
    ),
    HBaseAccessPath(
        id="district_15min_curve", legacy_kind="district_15min", lookup_type="district_15min",
        table="district_15min", goal="curve", scan_kind="prefix_scan", cost_tier="curve",
        scope="district", key_fields=("district",), metrics=frozenset({"charge_load_kw"}),
        group_by=(("slot",),), intent=None, slot_rule="forbidden", date_rule="required",
        include_date=True, include_slot=False, prefix_template="{district}|{date}|",
        expected_rows=96, coverage_fields=("date", "date_range"),
    ),
    HBaseAccessPath(
        id="district_point", legacy_kind="district_point", lookup_type="district_15min",
        table="district_15min", goal="district_point", scan_kind="point", cost_tier="point",
        scope="district", key_fields=("district",), metrics=frozenset({"charge_load_kw"}),
        group_by=_AREA_GROUPS, intent="aggregate", slot_rule="required", date_rule="required",
        include_date=True, include_slot=True, rowkey_template="{district}|{date}|{slot:02d}",
        required_metadata_columns=("grid_count", "missing_count"),
        coverage_fields=("date", "date_range"), validator=validate_area_point,
    ),
    HBaseAccessPath(
        id="district_daily", legacy_kind="district_daily", lookup_type="district_daily",
        table="district_daily", goal="district_daily", scan_kind="point", cost_tier="point",
        scope="district", key_fields=("district",), metrics=_DISTRICT_DAILY_METRICS,
        group_by=_AREA_GROUPS, intent="aggregate", slot_rule="forbidden", date_rule="required",
        include_date=True, include_slot=False, rowkey_template="{district}|{date}",
        coverage_fields=("date", "date_range"),
    ),
)

_PATHS_BY_ID = {path.id: path for path in HBASE_ACCESS_PATHS}
_PATHS_BY_GOAL = {path.goal: path for path in HBASE_ACCESS_PATHS}


def match_access_paths(
    spec: dict[str, Any] | None,
    registry: Iterable[HBaseAccessPath] = HBASE_ACCESS_PATHS,
) -> list[HBaseAccessPath]:
    if not isinstance(spec, dict) or not spec:
        return []
    return [path for path in registry if path.matches(spec)]


def resolve_access_path(
    spec: dict[str, Any] | None,
    registry: Iterable[HBaseAccessPath] = HBASE_ACCESS_PATHS,
) -> HBaseAccessPath | None:
    matches = match_access_paths(spec, registry)
    if len(matches) > 1:
        raise ValueError("HBase 访问路径匹配冲突：" + ", ".join(path.id for path in matches))
    return matches[0] if matches else None


def access_path_by_id(path_id: str | None) -> HBaseAccessPath | None:
    return _PATHS_BY_ID.get(str(path_id or ""))


def access_path_for_goal(goal: str | None) -> HBaseAccessPath | None:
    return _PATHS_BY_GOAL.get(str(goal or ""))


def hbase_required_metadata_columns() -> dict[str, tuple[str, ...]]:
    """Required metadata columns per HBase table, derived from access paths."""
    required: dict[str, list[str]] = {}
    for path in HBASE_ACCESS_PATHS:
        if not path.required_metadata_columns:
            continue
        columns = required.setdefault(path.table, [])
        for column in path.required_metadata_columns:
            if column not in columns:
                columns.append(column)
    return {table: tuple(columns) for table, columns in required.items()}


def compile_hbase_plan(
    plan: dict[str, Any],
    path: HBaseAccessPath,
    spec: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a matched access path into plan params, rowkey/prefix and goal."""
    params = path.compile_params(plan.get("scope") or {}, plan.get("window") or {}, spec or {})
    plan.update(strategy="tool_lookup", tool_name="hbase_lookup", params=params,
                sql=None, display_sql=None, goal=path.goal, expected_source="hbase")
    return params


def validate_hbase_result(
    goal: str | None,
    rows: list[dict[str, Any]],
    window: dict[str, Any],
    scope: dict[str, Any],
    metric: str,
    coverage: dict[str, Any],
    limitations: list[str],
    status: str,
) -> tuple[list[dict[str, Any]], str] | None:
    """Run the result validator declared by the access path for ``goal``."""
    path = access_path_for_goal(goal)
    if path is None or path.validator is None:
        return None
    return path.validator(path, rows, window, scope, metric, coverage, limitations, status)


__all__ = [
    "HBASE_ACCESS_PATHS", "HBaseAccessPath", "access_path_by_id", "access_path_for_goal",
    "compile_hbase_plan", "hbase_required_metadata_columns", "match_access_paths",
    "resolve_access_path", "validate_area_point", "validate_hbase_result", "validate_street_point",
]
