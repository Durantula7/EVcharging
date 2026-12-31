"""Physical routing for a single validated read. No query is issued to test a candidate."""
from __future__ import annotations

from app.agents.lexicon import VALID_DATE_MAX
from app.agents.runtime.execution import ALL_SOURCES, SourceConstraint
from app.agents.tools import is_sql_tool, resolve_sql_tool
from app.data_sources.coverage import snapshot


_SNAPSHOT = {"energy_kwh", "avg_charge_load_kw", "load_ratio", "avg_veh_count",
             "avg_charging_veh_count", "pile_count", "capacity_kw"}
_SLOT = {"charge_load_kw", "veh_count", "charging_veh_count", "energy_kwh", "load_ratio", "capacity_kw"}


def point_kind(spec: dict) -> str | None:
    """Only a point or an unfiltered day curve can use the corresponding HBase key."""
    if spec.keys() & {"date_range", "slot_window", "threshold", "op", "count_of", "direction",
                      "top_n", "compare_districts", "street_keys"}:
        return None
    metric, groups, slot = spec.get("metric"), spec.get("group_by") or [], spec.get("slot")
    if groups == ["slot"] and slot is None and metric == "charge_load_kw":
        if spec.get("grid_id") and spec.get("date"):
            return "grid_15min"
        if spec.get("street"):
            return "street_15min"
    if spec.get("intent", "aggregate") != "aggregate":
        return None
    if spec.get("grid_id") and groups in ([], ["grid_id"]):
        if slot and spec.get("date") and metric in _SLOT:
            return "grid_15min"
        if not slot and spec.get("date", VALID_DATE_MAX) == VALID_DATE_MAX and metric in _SNAPSHOT:
            return "grid_latest"
    if (spec.get("street") and not spec.get("grid_id") and not slot and metric == "energy_kwh"
            and groups in ([], ["street"], ["district", "street"])):
        return "street_daily"
    return None


def _point(plan: dict, kind: str) -> None:
    scope, window = plan["scope"], plan["window"]
    day, slot = window.setdefault("date", VALID_DATE_MAX), window.get("slot")
    params = {"lookup_type": kind, **scope}
    if kind == "grid_latest":
        params["rowkey"] = scope["grid_id"]
    else:
        params["date"] = day
        key = scope["grid_id"] if kind == "grid_15min" else f'{scope["district"]}|{scope["street"]}'
        if kind == "street_daily":
            params["rowkey"] = f"{key}|{day}"
        elif slot:
            params.update(slot=slot, rowkey=f"{key}|{day}|{slot:02d}")
        else:
            params["row_prefix"] = f"{key}|{day}|"
    goal = {"street_15min": "curve", "grid_15min": "grid_15min" if slot else "grid_curve"}.get(kind, kind)
    plan.update(strategy="tool_lookup", tool_name="hbase_lookup", params=params, sql=None, display_sql=None,
                goal=goal, expected_source="hbase")


def route(plan: dict, task: dict, cfg: dict, tools: dict) -> None:
    """Apply authority first, then capability and coverage, finally preference."""
    budget = cfg.get("budget")
    access = getattr(budget, "policy", cfg.get("access"))
    constraint = SourceConstraint(required=task.get("required_source"), preferred=task.get("preferred_source"),
                                  exclude=task.get("exclude_sources") or [])
    allowed = constraint.allowed() & getattr(access, "sources", ALL_SOURCES)
    if not is_sql_tool(plan["tool_name"]):
        if plan["expected_source"] not in allowed:
            raise ValueError("当前来源限制不允许读取该业务窗口。")
        return

    semantic = plan["semantic_summary"]
    tables = set(semantic["tables"])
    if not tables <= set(getattr(access, "tables", tables)) or not tables <= set(cfg.get("allowed_tables", tables)):
        raise ValueError("该查询使用了未授权的业务表。")
    spec = semantic.get("query_spec") or {}
    point = point_kind(spec) if plan["strategy"] == "semantic" and not cfg.get("reconcile_sources") else None
    explicit = constraint.required or task.get("source_hint")
    preferred = constraint.preferred
    history = plan["goal"] in ("history", "details")
    if explicit and explicit != "auto":
        plan["expected_source"] = explicit
        candidates = [explicit]
    else:
        candidates = [preferred, "hbase" if point else None, "hive" if history else None, "mysql", "hive"]

    # MySQL is the serving database. Optional copies must prove they cover the
    # requested key and partition(s) before even a connectivity probe.
    manifest = None
    ports = cfg.get("ports")
    filters = {**plan["window"], **semantic.get("filters", {})}
    keys = {k: filters.get(k) for k in ("date", "date_range", "grid_id")}
    omitted = ""
    for engine in dict.fromkeys(candidates):
        if engine not in allowed or engine not in ("mysql", "hive", "hbase"):
            continue
        if engine == "hbase" and not point:
            if explicit == "hbase":
                raise ValueError("HBase 不支持该范围、指标或统计粒度。")
            continue
        optional = engine != explicit and engine != "mysql"
        mock = getattr(ports, "mode", None) == "mock" or engine in getattr(ports, "sources", ())
        if not mock:
            manifest = manifest or getattr(budget, "coverage", None) or snapshot()
            datasets = [point] if engine == "hbase" else tables
            states = {manifest.status(engine, name, **keys) for name in datasets}
            if "uncovered" in states or optional and states != {"verified"}:
                omitted = (f"{engine} 的装载或覆盖校验未通过。" if "uncovered" in states else
                           f"{engine} 缺少该范围的覆盖证明。")
                continue
        if optional:
            tool = tools.get("hbase_lookup") if engine == "hbase" else resolve_sql_tool(tools)
            if tool is None or tool.source_status(engine) not in ("ready", "mock"):
                omitted = f"{engine} 当前不可用。"
                continue
        if omitted and (preferred or task.get("action") == "lookup_hbase" or history):
            plan["source_note"] = f"{omitted}本次使用 {engine}。"
        if engine == "hbase":
            _point(plan, point)
        else:
            plan["params"]["engine"] = plan["expected_source"] = engine
        return
    if omitted:
        raise LookupError(omitted)
    raise ValueError("没有符合指定来源和权限的可用查询。")
