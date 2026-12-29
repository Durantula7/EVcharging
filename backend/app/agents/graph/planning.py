"""Main Agent safety-baseline DAG validator and deterministic offline fallback planner.

Main Agent NEVER holds 18-table column schemas and NEVER writes SQL.
"""

from __future__ import annotations

import json
import re
from datetime import date as dt_date
from datetime import timedelta
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.analysis.operators import register_builtin_operators
from app.agents.analysis.registry import OPERATOR_REGISTRY
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots, extract_slots
from app.agents.semantic.dimensions import (
    SHANGHAI_DISTRICTS,
    STATIC_STREET_TO_DISTRICT,
    get_default_street_cache,
    normalize_district,
)
from app.agents.semantic.metrics import METRIC_REGISTRY

register_builtin_operators()

SCOPE: tuple[str, ...] = ("district", "street", "grid_id")

_FORBIDDEN_OBJECT_RE = re.compile(
    r"(mysql\.user|information_schema|performance_schema|\bsys\.[a-z_]+|"
    r"\bdrop\s+table|\bdelete\s+from|\bupdate\s+\w+\s+set|\binsert\s+into|"
    r"\balter\s+table|\btruncate\s+table|\bsleep\s*\(|\bload_file\s*\()",
    re.IGNORECASE,
)

_CHITCHAT_PATTERNS: tuple[str, ...] = (
    "你好",
    "您好",
    "嗨",
    "哈喽",
    "hello",
    "hi",
    "hey",
    "你是谁",
    "你叫什么",
    "介绍一下你自己",
    "介绍下你自己",
    "自我介绍",
    "你是干什么的",
    "你是做什么的",
    "你能做什么",
    "你可以做什么",
    "你能干什么",
    "你会什么",
    "有什么功能",
    "怎么用",
    "使用帮助",
    "谢谢",
    "感谢",
    "多谢",
    "thanks",
    "thank you",
    "辛苦了",
    "再见",
    "拜拜",
    "早安",
    "早上好",
    "下午好",
    "晚上好",
    "在吗",
    "在不在",
    "沪电助手",
)

_DATA_QUERY_BLOCK_CHITCHAT: tuple[str, ...] = (
    "充电量",
    "充电桩",
    "负荷",
    "负载率",
    "网格",
    "街道",
    "预测",
    "告警",
    "实时",
    "缺测",
    "扩容",
    "排名",
    "top",
    "功率",
    "年份",
    "运营商",
    "站点",
    "设备",
    "曲线",
    "公式",
    "怎么算",
    "阈值",
    "数据表",
    "哪些表",
    "sql",
    "select",
    "hbase",
    "hive",
    "wape",
    "mae",
    "rmse",
    "slot",
    "时段",
    "缺口",
    "车流",
    "车辆",
    "对比",
    "比较",
)

_CONCEPT_CUES: tuple[str, ...] = (
    "怎么算",
    "如何计算",
    "怎么计算",
    "计算公式",
    "公式是什么",
    "什么公式",
    "公式",
    "口径是什么",
    "是什么口径",
    "统计口径",
    "计算口径",
    "怎么定义",
    "定义是什么",
    "是什么意思",
    "怎么划分",
    "怎么换算",
    "如何换算",
    "对应哪个slot",
    "对应哪个时段",
    "第几个slot",
    "阈值是多少",
    "阈值怎么",
    "高负载阈值",
    "过载阈值",
    "排队阈值",
    "预警阈值",
    "告警阈值",
    "有哪些数据表",
    "有哪些表",
    "接入了哪些表",
    "支持哪些表",
    "数据范围是什么",
    "数据时间范围",
    "支持哪几天",
    "覆盖哪几天",
    "是什么",
)

_CONCEPT_TOPIC_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("load_ratio", ("负载率", "利用率", "load_ratio")),
    ("slot_96", ("96时段", "96个时段", "slot", "时段", "15分钟")),
    ("thresholds", ("阈值", "过载", "排队", "断流", "高负载")),
    ("tables", ("数据表", "哪些表", "表结构", "数据范围", "哪几天", "日期范围")),
    ("gap_score", ("缺口得分", "供需缺口", "gap_score", "闲置得分", "idle_score")),
    ("missing_rate", ("缺测率", "缺失率", "missing_rate", "缺测口径")),
    ("forecast_metrics", ("wape", "mae", "rmse", "误差指标", "评估指标")),
    (
        "veh_count",
        (
            "车流量",
            "车流",
            "车辆数",
            "充电车辆数",
            "充电车数",
            "veh_count",
            "charging_veh_count",
            "avg_veh_count",
            "avg_charging_veh_count",
        ),
    ),
    ("energy_load", ("充电量", "日均负荷", "日均充电负荷", "峰值负荷", "充电负荷", "额定容量")),
)

_CITY_WIDE_CUES: tuple[str, ...] = ("全市", "上海市", "上海", "全上海")
_TOPIC_RESET_PREFIXES: tuple[str, ...] = ("新话题", "重新开始", "另一个问题", "换个话题")
_DEICTIC_FOLLOWUP_CUES: tuple[str, ...] = (
    "这里",
    "那里",
    "改看",
    "换成",
    "改成",
    "再看",
    "只看",
    "换个",
    "换到",
    "该街道",
    "这个街道",
    "原街道",
    "该网格",
    "这个网格",
    "该区",
    "这个区",
    "同时段",
    "同日",
    "此时",
    "它们",
    "这些",
    "原窗口",
    "这个窗口",
    "该窗口",
    "同一窗口",
)
_WHOLE_DAY_CURVE_CUES: tuple[str, ...] = ("一天", "全天", "变化", "走势", "波动", "曲线", "趋势", "分时")
_OPEN_SQL_CUES: tuple[str, ...] = (
    "建成年份",
    "建设年份",
    "年份",
    "build_year",
    "运营商",
    "operator",
    "充电站",
    "站点",
    "station_id",
    "设备条数",
    "设备数",
    "pile_id",
    "v2g",
    "v2g_capable",
    "单桩功率",
    "平均功率",
    "rated_power_kw",
    "total_power_kw",
    "换电站",
    "光伏",
    "pv_gen_kw",
)

_LEGACY_OPERATOR_ALIASES: dict[str, tuple[str, dict[str, Any]]] = {
    "compare": ("period_compare", {"common_only": False}),
    "common": ("period_compare", {"common_only": True}),
    "risk": ("forecast_risk", {}),
    "current": ("multi_compare", {"mode": "current"}),
    "fault_window": ("fault_missing", {}),
    "data_quality": ("fault_missing", {}),
}

_GOAL_TO_EVIDENCE_KEY: dict[str, str] = {
    "latest": "latest",
    "history": "history",
    "details": "details",
    "forecast": "forecast",
    "curve": "curve",
    "fault_actual": "actual",
    "fault_baseline": "baseline",
    "fault_slots": "slots",
    "fault_districts": "districts",
    "quality_summary": "quality",
    "slot_missing": "slots",
    "district_missing": "districts",
    "dual_capacity": "capacity",
    "gap_top": "gap",
    "gap_districts": "districts",
    "gap_idle": "idle",
}


class TaskPlanItem(BaseModel):
    """Safety-validated schema for a single Main Agent task node (NO raw SQL permitted)."""

    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,30}$")
    role: Literal["query", "analysis"]
    title: str = Field(default="", max_length=120)
    summary: str = Field(default="", max_length=160)
    question: str = Field(default="", max_length=600)
    original_question: str = Field(default="", max_length=500)
    query_spec: dict[str, Any] | None = None
    input_refs: list[str] = Field(default_factory=list, max_length=6)
    source_hint: Literal["auto", "mysql", "hive", "hbase", "realtime", "forecast"] = "auto"
    goal: str = Field(default="", max_length=64)
    evidence_key: str | None = Field(default=None, max_length=64)
    operator_id: str | None = Field(default=None, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)
    extra_params: dict[str, Any] = Field(default_factory=dict)
    window_ref: dict[str, Any] | None = None
    depends_on: list[str] = Field(default_factory=list, max_length=6)
    optional_depends_on: list[str] = Field(default_factory=list, max_length=6)
    reuse_evidence_id: str | None = Field(default=None, max_length=128)
    reuse_evidence_ids: list[str] = Field(default_factory=list, max_length=6)
    output_id: str | None = Field(default=None, max_length=64)
    playbook: str | None = Field(default=None, max_length=64)


_CANONICAL_METRICS: frozenset[str] = frozenset(
    {
        *METRIC_REGISTRY.keys(),
        "charge_load_kw",
        "energy_kwh",
        "load_ratio",
        "pile_count",
        "piled_grid_count",
        "grid_count",
        "veh_count",
        "charging_veh_count",
        "avg_charge_load_kw",
        "peak_load_kw",
        "station_load_kw",
        "pv_gen_kw",
        "pile_occupied",
        "gap_score",
        "idle_score",
        "missing_rate",
        "capacity_kw",
    }
)

_METRIC_ALIASES: dict[str, str] = {
    "充电量": "energy_kwh",
    "日充电量": "energy_kwh",
    "电量": "energy_kwh",
    "总充电量": "energy_kwh",
    "充电负荷": "charge_load_kw",
    "负荷": "charge_load_kw",
    "功率": "charge_load_kw",
    "分时负荷": "charge_load_kw",
    "日均负荷": "avg_charge_load_kw",
    "日均充电负荷": "avg_charge_load_kw",
    "平均负荷": "avg_charge_load_kw",
    "平均充电负荷": "avg_charge_load_kw",
    "峰值负荷": "peak_load_kw",
    "最高负荷": "peak_load_kw",
    "负载率": "load_ratio",
    "日均负载率": "load_ratio",
    "平均负载率": "load_ratio",
    "充电桩": "pile_count",
    "充电桩数": "pile_count",
    "桩数": "pile_count",
    "有桩网格": "piled_grid_count",
    "有桩网格数": "piled_grid_count",
    "网格数": "grid_count",
    "网格总数": "grid_count",
    "车流量": "veh_count",
    "车流": "veh_count",
    "车辆数": "veh_count",
    "充电车数": "charging_veh_count",
    "充电车辆数": "charging_veh_count",
    "缺测率": "missing_rate",
    "缺失率": "missing_rate",
    "供需缺口": "gap_score",
    "缺口得分": "gap_score",
    "闲置得分": "idle_score",
    "额定容量": "capacity_kw",
    "容量": "capacity_kw",
    "光伏出力": "pv_gen_kw",
    "光伏": "pv_gen_kw",
    "场站负荷": "station_load_kw",
    "场站充电负荷": "station_load_kw",
    "占用桩数": "pile_occupied",
}


def normalize_metric_key(raw_metric: Any) -> str | None:
    """Normalize a canonical or Chinese metric alias to a valid metric key, or None if unrecognized."""
    if not isinstance(raw_metric, str):
        return None
    cleaned = raw_metric.strip()
    if not cleaned:
        return None
    if cleaned in _CANONICAL_METRICS:
        return cleaned
    lowered = cleaned.lower()
    if lowered in _CANONICAL_METRICS:
        return lowered
    if cleaned in _METRIC_ALIASES:
        return _METRIC_ALIASES[cleaned]
    extracted = extract_slots(cleaned).metric
    if extracted and extracted in _CANONICAL_METRICS:
        return extracted
    return None


def normalize_scope_value(raw_scope: Any) -> dict[str, str]:
    """Normalize LLM or user `scope` into a clean `{district/street/grid_id}` dict (never a string)."""
    if isinstance(raw_scope, dict):
        out: dict[str, str] = {}
        for k in SCOPE:
            val = raw_scope.get(k)
            if not isinstance(val, str):
                continue
            cleaned = val.strip()
            if not cleaned or cleaned in _CITY_WIDE_CUES or cleaned.lower() in ("all", "city", "citywide", "shanghai"):
                continue
            out[k] = (normalize_district(cleaned) or cleaned) if k == "district" else cleaned
        return out
    if isinstance(raw_scope, str):
        cleaned = raw_scope.strip()
        if not cleaned or cleaned in _CITY_WIDE_CUES or cleaned.lower() in ("all", "city", "citywide", "shanghai"):
            return {}
        return scope_of(extract_slots(cleaned))
    return {}


def _coerce_optional_int(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val) if val.is_integer() else None
    if isinstance(val, str):
        s = val.strip()
        if re.fullmatch(r"-?\d+", s):
            return int(s)
    return None


def scope_of(slots: dict[str, Any] | ExtractedSlots | None) -> dict[str, str]:
    if slots is None:
        return {}
    if isinstance(slots, ExtractedSlots):
        return {k: str(getattr(slots, k)) for k in SCOPE if getattr(slots, k, None)}
    return {k: str(slots[k]) for k in SCOPE if slots.get(k)}


def query_task_signature(task: dict[str, Any]) -> str | None:
    """Canonical signature for detecting repeated/duplicate query tasks within a turn.

    Paraphrased retries (e.g. a second prompt with a new task_id and a reworded
    question) normalize to the same metric/date/scope/grouping signature.
    """
    if not isinstance(task, dict) or task.get("role") != "query":
        return None
    question = str(task.get("question") or "").strip()
    slots = extract_slots(question)
    spec = task.get("query_spec") if isinstance(task.get("query_spec"), dict) else {}
    extra = task.get("extra_params") if isinstance(task.get("extra_params"), dict) else {}
    params = task.get("params") if isinstance(task.get("params"), dict) else {}
    merged: dict[str, Any] = {**extra, **params, **spec}

    def pick(*keys: str) -> Any:
        for key in keys:
            value = merged.get(key)
            if value not in (None, "", [], ()):
                return value
        return None

    scope_raw: dict[str, Any] = {}
    raw_scope = merged.get("scope")
    if isinstance(raw_scope, (dict, str)):
        scope_raw = normalize_scope_value(raw_scope)
    for key in SCOPE:
        value = pick(key)
        if value and key not in scope_raw:
            scope_raw[key] = value
    scope = normalize_scope_value(scope_raw) or scope_of(slots)
    metric = (
        normalize_metric_key(pick("metric"))
        or normalize_metric_key(slots.metric)
        or str(pick("metric") or slots.metric or "")
    )
    date_range = pick("date_range")
    if isinstance(date_range, (list, tuple)) and len(date_range) == 2:
        date_range = [str(date_range[0])[:10], str(date_range[1])[:10]]
    elif slots.date_range:
        date_range = [str(slots.date_range[0])[:10], str(slots.date_range[1])[:10]]
    else:
        date_range = None
    date_val = pick("date", "data_date") or slots.data_date
    date_str = str(date_val)[:10] if date_val else None
    slot = _coerce_optional_int(pick("slot")) or slots.slot
    top_n = _coerce_optional_int(pick("top_n")) or slots.top_n
    intent = str(pick("intent") or "").lower()
    if intent == "rank":
        intent = "ranking"
    if not intent:
        if any(k in question for k in ("最高", "最低", "排名", "排行", "前", "top", "TOP")):
            intent = "ranking"
        elif any(k in question for k in ("总量", "合计", "总计", "总数", "多少")):
            intent = "aggregate"
        elif metric and not pick("group_by") and top_n is None and not pick("direction"):
            intent = "aggregate"
    group_by = pick("group_by") or []
    if isinstance(group_by, str):
        group_by = [group_by]
    group_by = sorted(str(g) for g in group_by) if isinstance(group_by, list) else []
    direction = str(pick("direction") or "").upper()
    threshold = pick("threshold")
    if threshold is None and slots.threshold is not None:
        threshold = slots.threshold
    if isinstance(threshold, (int, float)) and not isinstance(threshold, bool):
        threshold = float(threshold)
    compare = pick("compare_districts") or slots.compare_districts or []
    compare = sorted(str(x) for x in compare) if isinstance(compare, (list, tuple)) else []
    street_keys = pick("street_keys") or []
    try:
        street_keys = sorted([str(a), str(b)] for a, b in street_keys)
    except (TypeError, ValueError):
        street_keys = []
    goal = str(task.get("goal") or pick("goal") or "")
    window_ref = task.get("window_ref") if isinstance(task.get("window_ref"), dict) else {}
    depends_on = sorted(str(x) for x in (task.get("depends_on") or []))
    input_refs = sorted(str(x) for x in (task.get("input_refs") or []))
    core = {
        "goal": goal, "metric": metric, "date": date_str, "date_range": date_range,
        "slot": slot, "district": scope.get("district", ""), "street": scope.get("street", ""),
        "grid_id": scope.get("grid_id", ""), "intent": intent, "group_by": group_by,
        "top_n": top_n, "direction": direction, "threshold": threshold,
        "op": str(pick("op") or slots.op or ""),
        "count_of": str(pick("count_of") or slots.count_of or ""),
        "compare_districts": compare, "street_keys": street_keys,
        "window_ref": window_ref, "depends_on": depends_on, "input_refs": input_refs,
        "reuse_evidence_id": str(task.get("reuse_evidence_id") or ""),
    }
    substantive = any([
        metric, date_str, date_range, slot, scope, goal, intent, group_by, top_n,
        compare, street_keys, window_ref,
    ])
    if not substantive:
        norm = re.sub(r"[\s，,。？?！!：:;；]+", "", question.lower())
        norm = re.sub(r"^(?:请|帮我|请帮我)?(?:查询|查一下|查下|看看|统计)?", "", norm)
        core["question"] = norm
    return json.dumps(core, sort_keys=True, ensure_ascii=False, default=str)


def normalize_context(ctx: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(ctx, dict):
        return {}
    out: dict[str, Any] = {}
    raw_dist = ctx.get("district") or ctx.get("focus")
    if isinstance(raw_dist, str) and raw_dist.strip():
        out["district"] = normalize_district(raw_dist.strip()) or raw_dist.strip()
    if isinstance(ctx.get("street"), str) and ctx["street"].strip():
        out["street"] = ctx["street"].strip()
    raw_grid = ctx.get("grid_id") or ctx.get("grid")
    if isinstance(raw_grid, str) and raw_grid.strip():
        out["grid_id"] = raw_grid.strip()
    if isinstance(ctx.get("date"), str) and ctx["date"].strip():
        d = ctx["date"].strip()[:10]
        if VALID_DATE_MIN <= d <= VALID_DATE_MAX:
            out["data_date"] = d
    raw_slot = ctx.get("slot")
    if isinstance(raw_slot, int) and 1 <= raw_slot <= 96:
        out["slot"] = raw_slot
    if isinstance(ctx.get("metric"), str) and ctx["metric"].strip():
        out["metric"] = ctx["metric"].strip()
    if isinstance(ctx.get("page"), str) and ctx["page"].strip():
        out["page"] = ctx["page"].strip()
    return out


def _slots_to_dict(s: ExtractedSlots) -> dict[str, Any]:
    return {
        "district": s.district,
        "street": s.street,
        "metric": s.metric,
        "slot": s.slot,
        "data_date": s.data_date,
        "threshold": s.threshold,
        "top_n": s.top_n,
        "grid_id": s.grid_id,
        "compare_districts": list(s.compare_districts),
        "date_out_of_range": s.date_out_of_range,
        "slot_window": list(s.slot_window) if s.slot_window else None,
        "time_explicit": s.time_explicit,
        "metric_ambiguous": s.metric_ambiguous,
        "street_candidates": list(s.street_candidates),
        "count_of": s.count_of,
        "op": s.op,
        "date_range": list(s.date_range) if s.date_range else None,
    }


def _extract_number(text: str, pattern: str, default: int) -> int:
    match = re.search(pattern, text)
    if not match:
        return default
    raw = match.group(1)
    if raw.isdecimal():
        return int(raw)
    cn = "零一二三四五六七八九十"
    normalized = raw.replace("两", "二")
    if normalized in cn:
        return cn.index(normalized)
    return default


def _ends_with_ne(message: str) -> bool:
    stripped = message.strip().rstrip("？?！!。.,， ")
    return stripped.endswith("呢")


from app.agents.graph.context import build_clarify_payload, find_reusable_evidence, scope_of

def _contains_forbidden(obj: Any) -> bool:
    if isinstance(obj, str):
        return bool(_FORBIDDEN_OBJECT_RE.search(obj))
    if isinstance(obj, dict):
        return any(_contains_forbidden(k) or _contains_forbidden(v) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        return any(_contains_forbidden(x) for x in obj)
    return False


def check_hard_boundary(
    message: str,
    slots: dict[str, Any] | ExtractedSlots,
) -> tuple[str, list[str]] | None:
    """Zero-DB, Zero-LLM security & date/scope hard boundary checks."""
    q = (message or "").strip()
    s = _slots_to_dict(slots) if isinstance(slots, ExtractedSlots) else dict(slots or {})

    if _FORBIDDEN_OBJECT_RE.search(q):
        return (
            "安全边界限制：系统仅允许通过受控只读通道分析 18 张业务数据表，已拒绝访问系统表或危险操作。",
            ["上海市总共有多少根充电桩？", "18点全市充电负荷是多少？", "9月7日傍晚负荷为何异常？"],
        )

    if s.get("date_out_of_range"):
        return (
            f"数据范围边界：请求日期 {s['date_out_of_range']} 超出系统覆盖范围（仅支持 {VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
            ["2026-09-07 浦东新区充电量排名前 5 的街道有哪些？", "9月7日傍晚负荷为何异常？"],
        )

    street = s.get("street")
    district = s.get("district")
    if street and district:
        canonical = STATIC_STREET_TO_DISTRICT.get(str(street))
        if canonical and canonical != str(district):
            return (
                f"地区范围校验未通过：{street}属于{canonical}，与请求的{district}不匹配，请核实后重试。",
                [f"{canonical}{street} 9月7日全天负荷曲线", f"{district}充电量前五街道"],
            )

    q_low = q.casefold()
    has_same = bool(re.search(r"同期|同一?时段|前[0-9一二两三四五六七八九十]+天|过去.*天", q))
    has_recent = bool(re.search(r"最新.*窗口|实时窗口|已完成窗口", q))
    if "hbase" in q_low and has_same:
        return (
            "指定的数据源不支持历史同期窗口对比：HBase 仅用于街道 96 段曲线、街道日汇总与网格快照，历史同期对比请使用 Hive/MySQL。",
            ["看长海路街道 9 月 7 日全天负荷", "长海路街道最新负荷比前五天同期怎样？"],
        )
    if "hive" in q_low and has_recent and not has_same:
        return (
            "指定的数据源不支持最新实时窗口查询：实时已完成窗口来自实时监控表（realtime_stats），Hive 仅存放离线历史面板。",
            ["长海路街道最新负荷是多少？", "用 Hive 查长海路街道 9 月 7 日 19:30 比前五天同期怎样？"],
        )

    return None


def is_chitchat(message: str, slots: dict[str, Any] | ExtractedSlots) -> bool:
    q = (message or "").strip()
    if not q or _FORBIDDEN_OBJECT_RE.search(q):
        return False
    s = _slots_to_dict(slots) if isinstance(slots, ExtractedSlots) else dict(slots or {})
    if any(
        s.get(k) is not None
        for k in ("district", "street", "grid_id", "data_date", "date_out_of_range", "slot", "threshold", "top_n")
    ):
        return False
    q_low = q.lower()
    if any(tok in q_low for tok in _DATA_QUERY_BLOCK_CHITCHAT):
        return False
    cleaned = re.sub(r"[？?！!。.,，、~\s]+", "", q_low)
    if not cleaned:
        return True
    if cleaned in _CHITCHAT_PATTERNS:
        return True
    return len(cleaned) <= 20 and any(pat in cleaned for pat in _CHITCHAT_PATTERNS)


def match_concept_topic(message: str, slots: dict[str, Any] | ExtractedSlots) -> str | None:
    q = (message or "").strip()
    s = _slots_to_dict(slots) if isinstance(slots, ExtractedSlots) else dict(slots or {})
    if not q or _FORBIDDEN_OBJECT_RE.search(q) or s.get("date_out_of_range"):
        return None
    q_low = q.lower()

    if "slot" in q_low and any(k in q for k in ("对应", "换算", "第几个", "怎么算", "是什么", "怎么划分")):
        return "slot_96"

    # Live adjustable rules must query DB tools rather than static concept text
    if "规则" in q and any(k in q for k in ("预测", "实时", "告警", "预警")):
        return None

    if any(
        s.get(k) is not None
        for k in ("district", "street", "grid_id", "data_date", "threshold", "top_n")
    ):
        return None

    if not any(cue in q_low for cue in _CONCEPT_CUES):
        return None

    has_strong_def = any(
        k in q_low
        for k in (
            "怎么算",
            "如何计算",
            "怎么计算",
            "公式",
            "口径",
            "定义",
            "是什么意思",
            "怎么划分",
            "换算",
            "阈值",
            "有哪些数据表",
            "有哪些表",
            "接入了哪些表",
            "支持哪些表",
            "数据范围",
            "支持哪几天",
            "覆盖哪几天",
            "96时段",
            "slot",
        )
    )
    if not has_strong_def:
        if any(k in q for k in ("有多少", "多少个", "多少根", "排名", "最高", "最多", "曲线", "对比", "告警列表", "实时负荷")):
            return None
        if not ("是什么" in q or "什么是" in q):
            return None

    for topic, keywords in _CONCEPT_TOPIC_RULES:
        if any(kw in q_low for kw in keywords):
            return topic
    return "general_metrics" if has_strong_def else None


def _evidence_id_set(evidence_index: Any) -> set[str]:
    if not evidence_index:
        return set()
    if isinstance(evidence_index, set):
        return {str(x) for x in evidence_index if x}
    if isinstance(evidence_index, dict):
        return {str(k) for k in evidence_index.keys() if k}
    if isinstance(evidence_index, list):
        ids: set[str] = set()
        for item in evidence_index:
            if isinstance(item, dict) and item.get("evidence_id"):
                ids.add(str(item["evidence_id"]))
            elif isinstance(item, str) and item.strip():
                ids.add(item.strip())
        return ids
    return set()


# Conditions must reach the owner intact. Reject privilege overrides in any nesting.
def _unauthorized(v: Any) -> bool:
    if isinstance(v, dict):
        return any(k.lower() in {"sql", "raw_sql", "bindings", "strict", "allow_model_sql",
                                 "llm_client", "ports", "session_id", "turn_id", "allow_placeholder"}
                   or _unauthorized(x) for k, x in v.items())
    return isinstance(v, list) and any(_unauthorized(x) for x in v)


def validate_dag(
    tasks: list[dict[str, Any]],
    evidence_index: Any = None,
    remaining: float = 60.0,
    *,
    max_tasks: int = 6,
    previous_tasks: list[dict[str, Any]] | None = None,
    current_evidence: Any = None,
) -> list[dict[str, Any]]:
    """Safety-baseline DAG validator (NO rigid 9-template lock-in).

    Enforces:
    - remaining > 0
    - 1 <= len(tasks) <= max_tasks
    - strict schema (no raw `sql` field, role in {'query','analysis'})
    - valid registered `operator_id` (or 'auto' / known alias) for analysis tasks
    - acyclic dependencies via TopologicalSorter
    - any `reuse_evidence_id` / `reuse_evidence_ids` exists in session `evidence_index`
    - zero forbidden SQL / system-table payloads
    """
    if remaining <= 0:
        raise ValueError("本轮剩余执行预算不足，已停止调度。")
    if not isinstance(tasks, list) or not (1 <= len(tasks) <= min(6, int(max_tasks))):
        raise ValueError(f"任务数量必须在 1 至 {max_tasks} 之间。")

    allowed_evidence_ids = _evidence_id_set(evidence_index)
    current_ids = _evidence_id_set(current_evidence)
    prior_ids = {t["task_id"] for t in previous_tasks or []}
    if len(tasks) + len(prior_ids) > 6:
        raise ValueError("本轮任务总数超出上限。")

    parsed_items: list[TaskPlanItem] = []
    seen_ids: set[str] = set()
    for raw in tasks:
        if not isinstance(raw, dict):
            raise ValueError("任务项必须为对象。")
        if "sql" in raw and raw["sql"] is not None:
            raise ValueError("主 Agent 任务计划不允许直接包含 SQL 语句。")
        spec = raw.get("query_spec")
        if raw.get("role") == "query" and isinstance(spec, dict):
            # Accept equivalent nesting from JSON clients. Never discard contradictory parameters.
            raw = dict(raw)
            spec = raw["query_spec"] = dict(spec)
            for key in ("goal", "source_hint", "depends_on", "input_refs"):
                if key in spec:
                    if key in raw and raw[key] != spec[key]:
                        raise ValueError(f"查询任务的 {key} 不一致。")
                    raw[key] = spec.pop(key)
            if isinstance(raw.get("source_hint"), str):
                raw["source_hint"] = raw["source_hint"].lower()
            if spec.get("intent") in ("curve", "latest", "history", "details", "forecast"):
                if raw.get("goal") and raw["goal"] != spec["intent"]:
                    raise ValueError("查询任务目标冲突。")
                raw["goal"] = spec.pop("intent")
        try:
            item = TaskPlanItem.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"任务结构校验失败：{exc.errors()[0]['msg']}") from exc

        # “history” is also used by JSON clients for ordinary, explicitly dated aggregates.
        if (item.role == "query" and item.goal == "history" and not item.window_ref
                and not item.depends_on and not item.input_refs and not item.reuse_evidence_id
                and not item.extra_params.get("days") and not (item.query_spec or {}).get("slot")
                and (item.query_spec or {}).get("date") and not (item.query_spec or {}).get("days")):
            item = item.model_copy(update={"goal": ""})

        if item.task_id in seen_ids or item.task_id in prior_ids:
            raise ValueError(f"存在重复的 task_id：{item.task_id}")
        seen_ids.add(item.task_id)

        if _contains_forbidden(item.question) or _contains_forbidden(item.extra_params) or _contains_forbidden(item.params):
            raise ValueError("任务内容包含禁止访问的系统表或写操作关键字。")

        if (_unauthorized([item.query_spec, item.extra_params, item.params, item.window_ref])
                or item.params.get("mode") in ("auto", "strict")):
            raise ValueError("任务不能包含 SQL 或修改权限。")
        if not set(item.input_refs) <= current_ids:
            raise ValueError("跨批引用必须属于本轮已核验的证据。")

        if item.role == "query":
            if not item.question.strip() and not item.goal and not item.reuse_evidence_id:
                raise ValueError(f"查询任务 {item.task_id} 缺少问题描述或目标。")
            if item.reuse_evidence_id and item.reuse_evidence_id not in allowed_evidence_ids:
                raise ValueError(f"任务 {item.task_id} 引用了不存在或不属于本会话的证据 {item.reuse_evidence_id}。")
            if item.params or item.reuse_evidence_ids:
                raise ValueError("查询条件请使用 query_spec 或 extra_params。")
        else:
            if item.query_spec or item.extra_params or item.reuse_evidence_id:
                raise ValueError("分析任务只能使用 params 和显式授权的证据。")
            raw_op = str(item.operator_id or item.goal or "auto").strip()
            if raw_op in _LEGACY_OPERATOR_ALIASES:
                canon_op, defaults = _LEGACY_OPERATOR_ALIASES[raw_op]
                merged_params = {**defaults, **item.params}
                item = item.model_copy(update={"operator_id": canon_op, "params": merged_params})
            elif raw_op != "auto" and raw_op not in OPERATOR_REGISTRY:
                raise ValueError(f"任务 {item.task_id} 指定了未注册的分析算子：{raw_op}")
            else:
                item = item.model_copy(update={"operator_id": raw_op})

            for eid in item.reuse_evidence_ids:
                if eid not in allowed_evidence_ids:
                    raise ValueError(f"分析任务 {item.task_id} 引用了不存在或不属于本会话的证据 {eid}。")
            if not item.depends_on and not item.optional_depends_on and not item.reuse_evidence_ids and not item.input_refs:
                raise ValueError(f"分析任务 {item.task_id} 必须依赖至少一个上游查询任务或会话证据。")

        parsed_items.append(item)

    # Validate dependency targets & acyclicity
    dep_graph: dict[str, list[str]] = {}
    for item in parsed_items:
        all_deps = [*item.depends_on, *item.optional_depends_on]
        for dep in all_deps:
            if dep not in seen_ids:
                raise ValueError(f"任务 {item.task_id} 引用了不存在的上游依赖 {dep}。")
            if dep == item.task_id:
                raise ValueError(f"任务 {item.task_id} 不能依赖自身。")
        dep_graph[item.task_id] = all_deps

    try:
        list(TopologicalSorter(dep_graph).static_order())
    except CycleError as exc:
        raise ValueError("任务依赖存在循环，已停止调度。") from exc

    # Identify upstream tasks referenced by any downstream task so only DAG leaves auto-become outputs
    referenced_as_dep: set[str] = set()
    for item in parsed_items:
        referenced_as_dep.update(item.depends_on)
        referenced_as_dep.update(item.optional_depends_on)

    # Determine output_ids cleanly
    used_output_ids = {t["output_id"] for t in previous_tasks or [] if t.get("output_id")}
    normalized: list[dict[str, Any]] = []
    for idx, item in enumerate(parsed_items, start=1):
        out_id = item.output_id
        is_leaf_output = item.role == "analysis" or (item.task_id not in referenced_as_dep)
        if not out_id and is_leaf_output:
            if len(parsed_items) == 1:
                out_id = "main"
            elif item.role == "analysis":
                op_map = {
                    "period_compare": "comparison",
                    "forecast_risk": "risk",
                    "fault_missing": "main",
                    "supply_gap": "main",
                    "multi_compare": "current" if item.params.get("mode") == "current" else "comparison",
                }
                candidate = op_map.get(item.operator_id or "", item.task_id.lower())
                out_id = candidate if candidate not in used_output_ids else f"{candidate}_{idx}"
            else:
                out_id = "curve" if item.goal == "curve" else ("main" if "main" not in used_output_ids else item.task_id.lower())
        if out_id:
            if out_id in used_output_ids:
                if item.output_id:
                    raise ValueError("同一轮的 output_id 必须唯一。")
                out_id = item.task_id
                while out_id in used_output_ids:
                    out_id += "_1"
            used_output_ids.add(out_id)

        title = item.title or item.summary or (
            OPERATOR_REGISTRY[item.operator_id].title
            if item.role == "analysis" and item.operator_id in OPERATOR_REGISTRY
            else (item.question[:36] if item.question else item.task_id)
        )
        if item.operator_id == "period_compare" and title == OPERATOR_REGISTRY[item.operator_id].title:
            title = "共同网格复算" if item.params.get("common_only") else "每日有效网格"
        summary = item.summary or title
        evidence_key = item.evidence_key or _GOAL_TO_EVIDENCE_KEY.get(item.goal) or item.task_id

        normalized.append(
            {
                "task_id": item.task_id,
                "role": item.role,
                "step": idx + len(prior_ids),
                "tool": item.role,
                "query_spec": item.query_spec,
                "input_refs": item.input_refs,
                "original_question": item.original_question,
                "goal": item.goal or (item.operator_id or ""),
                "title": title,
                "summary": summary,
                "question": item.question,
                "source_hint": item.source_hint,
                "evidence_key": evidence_key,
                "operator_id": item.operator_id,
                "params": dict(item.params),
                "extra_params": dict(item.extra_params),
                "window_ref": dict(item.window_ref) if isinstance(item.window_ref, dict) else None,
                "depends_on": list(item.depends_on),
                "optional_depends_on": list(item.optional_depends_on),
                "reuse_evidence_id": item.reuse_evidence_id,
                "reuse_evidence_ids": list(item.reuse_evidence_ids),
                "output_id": out_id,
                "playbook": item.playbook,
                "attempt": 1,
                "status": "pending",
                "inputs": {
                    **({"scope": item.extra_params["scope"]} if "scope" in item.extra_params else {}),
                    **({"window": item.window_ref} if item.window_ref else {}),
                    **({"days": item.extra_params["days"]} if "days" in item.extra_params else {}),
                    **({"horizon": item.extra_params["horizon"]} if "horizon" in item.extra_params else {}),
                },
            }
        )

    return normalized



def fallback_plan(
    message: str,
    memory: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    *,
    street_cache: Any = None,
) -> dict[str, Any]:
    """Deterministic offline planner backed by the unified context resolver/compiler."""
    from app.agents.graph.context import resolve_turn

    q = (message or "").strip()
    mem = memory if isinstance(memory, dict) else {}
    active_state = dict(mem.get("active_state") or {})
    if active_state.get("intent") == "rank":
        active_state["intent"] = "ranking"
    if re.search(
        r"(?:别|不要|不用|无需|禁止|不再|不必)(?:再|去|调)?(?:查询?|取数|调数据|查库)|"
        r"假设|改写|润色|答辩|举例|概括|讲讲|怎么回答|如何回答|建议怎么|为什么不用|怎么理解|"
        r"说说区别|严谨吗|意味着|等于需求|如果.*(?:复算|再查)",
        q,
    ):
        return {
            "action": "direct", "tasks": [], "active_state": active_state,
            "direct_reply": "当前模型不可用，无法可靠完成这段讨论或条件判断。本轮没有查询数据。",
            "intent_tag": "直接回复",
        }
    if re.search(r"别看.+[，,].*只", q):
        q = re.split("[，,]", q, 1)[1]
    ctx_norm = normalize_context(context)
    eff_cache = street_cache or get_default_street_cache()
    extracted = extract_slots(q, street_cache=eff_cache)
    cur = _slots_to_dict(extracted)

    boundary = check_hard_boundary(q, cur)
    if boundary is not None:
        reason, hints = boundary
        return {
            "action": "direct", "direct_intent": "boundary", "direct_reply": reason,
            "concept_topic": None, "follow_ups": hints, "clarify": None, "tasks": [],
            "active_state": active_state, "intent_tag": "边界护栏",
        }
    if is_chitchat(q, cur):
        return {
            "action": "direct", "direct_intent": "chitchat", "direct_reply": "",
            "concept_topic": None, "follow_ups": [], "clarify": None, "tasks": [],
            "active_state": active_state, "intent_tag": "闲聊直答",
        }
    concept_topic = match_concept_topic(q, cur)
    if concept_topic is not None:
        return {
            "action": "direct", "direct_intent": "concept", "direct_reply": "",
            "concept_topic": concept_topic, "follow_ups": [], "clarify": None, "tasks": [],
            "active_state": active_state, "intent_tag": "概念口径",
        }

    resolved = resolve_turn(q, mem, ctx_norm, street_cache=eff_cache)
    plan = resolved.plan if isinstance(resolved.plan, dict) else {}
    if not plan and resolved.kind == "direct":
        plan = {
            "action": "direct", "direct_intent": resolved.direct_intent or "direct",
            "direct_reply": resolved.direct_reply, "tasks": [],
            "active_state": active_state,
        }
    if not plan:
        plan = {"action": "direct", "direct_intent": "direct", "direct_reply": "", "tasks": []}
    return {
        "action": plan.get("action", "direct"),
        "direct_intent": plan.get("direct_intent", ""),
        "direct_reply": plan.get("direct_reply", ""),
        "concept_topic": plan.get("concept_topic"),
        "follow_ups": plan.get("follow_ups", []),
        "clarify": plan.get("clarify"),
        "tasks": plan.get("tasks", []),
        "active_state": plan.get("active_state", active_state),
        "intent_tag": plan.get("intent_tag", resolved.intent_tag or "语义/工具查询"),
    }


__all__ = [
    "SCOPE",
    "TaskPlanItem",
    "build_clarify_payload",
    "check_hard_boundary",
    "find_reusable_evidence",
    "fallback_plan",
    "is_chitchat",
    "match_concept_topic",
    "normalize_context",
    "normalize_metric_key",
    "normalize_scope_value",
    "scope_of",
    "validate_dag",
]
