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


_PURE_SCOPE_PREFIX_RE = re.compile(
    r"^(?:那如果|那么|那|如果|要是|换成|换到|改看|改成|改查|再看|看看|看下)+"
)
_PURE_SCOPE_SUFFIX_RE = re.compile(r"(?:的情况)?(?:呢|怎么样|如何)$")
_PURE_SCOPE_TAIL_RE = re.compile(r"(?:的情况|那边|那里)$")
_NON_QUERY_ACTIVE_KINDS = frozenset({
    "curve", "fault_window", "data_quality", "supply_gap", "period_compare",
    "forecast_risk", "realtime_risk", "window_combo",
})


def is_fixed_history_comparison(message: str, street_cache: Any = None) -> bool:
    """True for an already-anchored historical comparison such as
    '长海路街道 2026-09-07 18:00 的充电负荷比前 5 天同期偏高还是偏低？'.

    Fixed date + slot comparisons need only a history query and period_compare
    analysis; they must never start from the latest realtime window.
    """
    compact = re.sub(r"\s+", "", message or "")
    if not compact or len(compact) > 80:
        return False
    if not re.search(r"同期|同一?时段|同一?时间", compact):
        return False
    if re.search(r"最新|实时|现在|当前|刚刚|已完成|未来|预测|风险|过载|排队", compact):
        return False
    if not re.search(r"前[0-9一二两三四五六七八九十]+天|过去[0-9一二两三四五六七八九十]+天|前几天|昨天|昨日", compact):
        return False
    slots = extract_slots(message, street_cache=street_cache)
    return bool(slots.slot is not None and slots.data_date)


def is_latest_window_comparison(message: str) -> bool:
    """True for 'latest window vs prior N days' comparisons that must run a fresh query."""
    compact = re.sub(r"\s+", "", message or "")
    if not compact or len(compact) > 80:
        return False
    if not re.search(r"最新|实时|当前|现在|刚结束|已完成窗口", compact):
        return False
    if not re.search(
        r"同期|同一?时段|同一?时间|前[0-9一二两三四五六七八九十]+天|"
        r"过去[0-9一二两三四五六七八九十]+天|前几天",
        compact,
    ):
        return False
    if re.search(
        r"预测|未来|下个时段|下一时段|过载|排队|如果|先按|只看|只按|只取|"
        r"别补查|别查|共同网格|复算|再按|再比较|覆盖|下降了吗",
        compact,
    ):
        return False
    return True


_AFFIRMATION_PHRASES = frozenset({
    "需要", "要", "要的", "好的", "好吧", "好", "可以", "行", "继续", "是的", "是",
    "对", "嗯", "嗯嗯", "确认", "同意", "开始", "执行", "需要继续", "需要请继续",
    "好的继续", "好的请继续", "麻烦继续", "请继续", "继续查询", "继续查", "就这样",
    "按这个", "按你说的", "按这个口径重算", "按这个重算",
})


def _is_short_affirmation(message: str) -> bool:
    compact = re.sub(r"[\s，,。.!！?？]+", "", message or "")
    return bool(compact) and len(compact) <= 16 and compact in _AFFIRMATION_PHRASES


def _common_grid_affirmation_plan(active_state: dict[str, Any]) -> dict[str, Any] | None:
    scope = {
        key: str(active_state[key])
        for key in ("district", "street", "grid_id")
        if active_state.get(key)
    }
    anchor_date = str(active_state.get("data_date") or "")[:10]
    try:
        slot = int(active_state.get("slot"))
        days = int(active_state.get("days") or 5)
    except (TypeError, ValueError):
        return None
    metric = str(active_state.get("metric") or "charge_load_kw")
    if (
        not scope
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", anchor_date)
        or not 1 <= slot <= 96
        or not 1 <= days <= 6
    ):
        return None
    loc = (
        f"网格 {scope['grid_id']}" if scope.get("grid_id")
        else (f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street")
              else scope.get("district") or "全市")
    )
    mlabel = _metric_cn_label(metric)
    win_ref = {"date": anchor_date, "slot": slot, "timezone": "Asia/Shanghai"}
    tasks = [
        {
            "task_id": "B", "role": "query", "title": "查询目标日与历史同期",
            "question": f"查询 {loc} {anchor_date} 第 {slot} 时段及前 {days} 天同期 {mlabel}",
            "source_hint": "auto", "goal": "history", "evidence_key": "history",
            "window_ref": win_ref,
            "extra_params": {"scope": scope, "days": days, "metric": metric},
        },
        {
            "task_id": "G", "role": "query", "title": "读取同期明细",
            "question": f"读取{loc}前{days}天和目标日同期的网格{mlabel}明细",
            "source_hint": "auto", "goal": "details", "depends_on": ["B"],
            "extra_params": {"scope": scope, "days": days, "metric": metric, "details_only": True},
        },
        {
            "task_id": "D", "role": "analysis", "title": "共同网格对比",
            "operator_id": "period_compare",
            "params": {"common_only": True, "days": days, "metric": metric},
            "depends_on": ["B", "G"], "output_id": "comparison",
        },
    ]
    return {
        "action": "execute", "direct_intent": "", "direct_reply": "", "concept_topic": None,
        "follow_ups": [], "clarify": None, "tasks": tasks,
        "active_state": {
            **scope, "data_date": anchor_date, "slot": slot, "metric": metric,
            "days": days, "historical": True, "last_kind": "period_compare",
        },
        "intent_tag": "共同网格重算",
    }


def short_affirmation_plan(message: str, memory: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Resolve a short '需要/好的/继续' answer against the last assistant offer.

    Without a structured clarify pause, a bare affirmation must never be routed as a
    brand-new unrelated query. If the previous assistant offered a fixed-sample
    recompute, bind it to the active fixed history window; otherwise ask for the target.
    """
    if not _is_short_affirmation(message):
        return None
    mem = memory if isinstance(memory, dict) else {}
    messages = mem.get("messages") if isinstance(mem.get("messages"), list) else []
    last_assistant = ""
    for entry in reversed(messages):
        if isinstance(entry, dict) and entry.get("assistant"):
            last_assistant = str(entry.get("assistant") or "")
            break
    if not last_assistant or not re.search(r"[?？]|吗|要不要|是否需要|需要我|是否按|要我|确认", last_assistant):
        return None
    active = dict(mem.get("active_state") or {})
    if re.search(r"固定样本|同一批网格|共同网格|都有记录|6\s*天都有|六天都有|样本一致|固定口径|同一批样本", last_assistant):
        plan = _common_grid_affirmation_plan(active)
        if plan is not None:
            return plan
    return {
        "action": "direct", "direct_intent": "clarify",
        "direct_reply": "请直接说明要继续查询的对象、指标和范围，我再按该条件查询。",
        "concept_topic": None, "follow_ups": [], "clarify": None, "tasks": [],
        "active_state": active, "intent_tag": "待补充条件",
    }


def is_pure_scope_followup(message: str, active_state: dict[str, Any] | None) -> bool:
    """True only for short scope-only switches such as '那浦东新区呢' / '那全市呢'.

    These must inherit the immediately preceding verified query state instead of
    letting a model pick an older topic from the conversation window.
    """
    active = active_state if isinstance(active_state, dict) else {}
    if not active or active.get("last_kind") in _NON_QUERY_ACTIVE_KINDS:
        return False
    if not any(
        active.get(key) is not None
        for key in ("metric", "top_n", "threshold", "count_of", "compare_districts")
    ):
        return False
    compact = re.sub(r"\s+", "", message or "").strip("？?！!。.,，")
    if not compact or len(compact) > 20:
        return False
    compact = _PURE_SCOPE_PREFIX_RE.sub("", compact)
    compact = _PURE_SCOPE_SUFFIX_RE.sub("", compact)
    compact = _PURE_SCOPE_TAIL_RE.sub("", compact)
    if not compact:
        return False
    if compact in {"全市", "上海市", "上海", "全上海", "全部"}:
        return True
    return normalize_district(compact) in SHANGHAI_DISTRICTS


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


def find_reusable_evidence(
    evidence_index: list[dict[str, Any]] | None,
    *,
    kind: str,
    scope: dict[str, Any] | None = None,
    window: dict[str, Any] | None = None,
    metric: str | None = None,
    days: int | None = None,
) -> dict[str, Any] | None:
    """Find the most recent `status == 'ok'` evidence entry in session index matching kind/scope/window."""
    if not evidence_index:
        return None
    for item in evidence_index:
        if not isinstance(item, dict) or item.get("status") != "ok":
            continue
        item_scope = item.get("scope") or {}
        if scope is not None and item_scope != scope:
            continue
        item_win = item.get("window") or {}
        if window:
            if window.get("date") and item_win.get("date") != window.get("date"):
                continue
            if window.get("slot") is not None and item_win.get("slot") != window.get("slot"):
                continue
        if metric and item.get("metric") and item.get("metric") != metric:
            continue

        cov = item.get("coverage") or {}
        src = str(item.get("expected_source") or "")
        tid = str(item.get("task_id") or "").lower()
        qtxt = str(item.get("question") or "")

        if kind == "latest":
            if src == "realtime" and item_win.get("completed"):
                return item
        elif kind == "history":
            if (
                src in ("hive", "mysql")
                and cov.get("days") is not None
                and "observed_by_day" in cov
            ):
                if days is None or int(cov["days"]) == days + 1:
                    return item
        elif kind == "details":
            if (
                src in ("hive", "mysql")
                and cov.get("days") is not None
                and "observed_by_day" not in cov
                and ("details" in tid or "明细" in qtxt)
            ):
                if days is None or int(cov["days"]) == days + 1:
                    return item
    return None


def build_clarify_payload(
    reason_key: str,
    slots: dict[str, Any],
    *,
    street_candidates: list[str] | None = None,
    compare_districts: list[str] | None = None,
) -> dict[str, Any]:
    scope = (
        slots.get("grid_id")
        or (f"{slots.get('district') or ''}{slots.get('street') or ''}" if slots.get("street") else slots.get("district"))
        or "全市"
    )
    if reason_key == "ambiguous_load":
        return {
            "reason_key": "ambiguous_load",
            "question": f"您想查询{scope}哪一种“负荷”口径？",
            "reason": "“负荷”可对应日均负荷、晚高峰时段瞬时负荷或全天峰值负荷，请明确统计口径。",
            "slot": "metric",
            "options": [
                {"id": "avg_charge_load_kw", "label": "日均充电负荷 (kW)", "hint": "按日充电量 ÷ 24 折算日均负荷"},
                {"id": "slot_73", "label": "晚高峰 18:00 (slot 73) 负荷", "hint": "查询 18:00（slot 73）分时负荷"},
                {"id": "curve", "label": "全天 96 时段负荷曲线", "hint": "查询全天各 15 分钟时段变化曲线"},
            ],
            "allow_free_text": True,
        }
    if reason_key == "duplicate_street":
        cands = list(street_candidates or ["浦东新区", "杨浦区"])
        return {
            "reason_key": "duplicate_street",
            "question": "检测到街道名称对应多个行政区，请选择所属行政区：",
            "reason": "同名或简称街道在不同行政区均有分布，需要指定行政区以精确检索。",
            "slot": "district",
            "options": [
                {"id": f"district:{d}", "label": d, "hint": f"限定在 {d} 内查询"}
                for d in cands[:5]
            ],
            "allow_free_text": True,
        }
    if reason_key == "missing_district":
        return {
            "reason_key": "missing_district",
            "question": "您指的是哪一个行政区？",
            "reason": "上一轮结果包含多个行政区，请选择要继续查询的行政区。",
            "slot": "district",
            "options": [
                {"id": f"district:{d}", "label": d, "hint": f"查询 {d}"}
                for d in ("浦东新区", "杨浦区", "徐汇区", "闵行区")
            ],
            "allow_free_text": True,
        }
    if reason_key == "missing_lookup_scope":
        return {
            "reason_key": "missing_lookup_scope",
            "question": "点查需要指定具体街道或网格编号，请选择示例或直接输入：",
            "reason": "街道曲线与网格点查按行政区+街道或网格ID定位，当前缺少具体范围。",
            "slot": "street",
            "options": [
                {"id": "sample_changhai", "label": "杨浦区长海路街道", "hint": "查看长海路街道 96 时段负荷曲线"},
                {"id": "sample_125_120", "label": "网格 125_120", "hint": "查看杨浦区长海路街道 125_120 网格快照"},
            ],
            "allow_free_text": True,
        }
    existing = list(compare_districts or [])
    if not existing and slots.get("district"):
        existing = [str(slots["district"])]
    suggestions = [d for d in ("浦东新区", "杨浦区", "徐汇区", "闵行区") if d not in existing][:3]
    return {
        "reason_key": "compare_too_few",
        "question": f"对比分析至少需要两个目标对象（当前已选：{'、'.join(existing) or '无'}），请再选择一个对比区：",
        "reason": "多对象对比至少需要 2 个行政区。",
        "slot": "compare_districts",
        "options": [
            {"id": f"compare:{d}", "label": d, "hint": f"与 {existing[0] if existing else '目标区'} 对比 {d}"}
            for d in suggestions
        ],
        "allow_free_text": True,
    }


def _metric_cn_label(metric: str | None) -> str:
    if not metric:
        return "充电量"
    if metric in METRIC_REGISTRY:
        return METRIC_REGISTRY[metric].label
    return {
        "energy_kwh": "日充电量",
        "charge_load_kw": "充电负荷",
        "avg_charge_load_kw": "日均充电负荷",
        "load_ratio": "负载率",
        "pile_count": "充电桩数量",
        "piled_grid_count": "有桩网格数",
        "veh_count": "车流量",
        "charging_veh_count": "充电车辆数",
    }.get(metric, metric)


def _format_threshold_text(threshold: float, metric: str | None, op: str | None) -> str:
    op_cn = {">": "超过", ">=": "不低于", "<": "低于", "<=": "不超过", "=": "等于"}.get(op or ">", "超过")
    if metric in ("load_ratio", "missing_rate") and threshold <= 1.0:
        pct = threshold * 100.0
        val_txt = f"{pct:g}%"
    else:
        val_txt = f"{threshold:g}"
    return f"{_metric_cn_label(metric)}{op_cn} {val_txt}"


def _build_rewritten_question(
    *,
    scope: dict[str, str],
    data_date: str | None,
    slot: int | None,
    metric: str | None,
    intent: str | None,
    group_by: str | None,
    top_n: int | None,
    threshold: float | None,
    op: str | None,
    count_of: str | None,
    direction: str | None,
    original_message: str,
) -> str:
    loc = (
        f"网格 {scope['grid_id']}"
        if scope.get("grid_id")
        else (f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street") else (scope.get("district") or "全市"))
    )
    date_part = f"{data_date} " if data_date else ""
    slot_part = f"第 {slot} 时段 " if slot is not None else ""

    if threshold is not None and metric:
        cond = _format_threshold_text(threshold, metric, op)
        if count_of == "grid_id" or intent == "filter":
            return f"{date_part}{slot_part}{loc}{cond}的网格有多少个？".strip()
        return f"{date_part}{slot_part}{loc}{cond}的记录有哪些？".strip()

    if intent in ("rank", "ranking") and metric:
        mlabel = _metric_cn_label(metric)
        n = top_n or 5
        adj = "最低" if direction == "ASC" else "最高"
        if group_by == "street":
            return f"{date_part}{loc}{mlabel}排名前 {n} 的街道".strip()
        if group_by == "date":
            return f"{loc}哪一天{mlabel}{adj}？".strip()
        if group_by == "slot":
            return f"{date_part}{loc}{mlabel}{adj}的前 {n} 个时段".strip()
        if group_by == "grid_id":
            return f"{date_part}{loc}{mlabel}排名前 {n} 的网格".strip()
        return f"{date_part}{mlabel}{adj}的前 {n} 个区".strip()

    if metric == "pile_count":
        return f"{loc}总共有多少根充电桩？"
    if metric == "piled_grid_count":
        return f"{loc}有多少个有桩网格？"
    if metric:
        mlabel = _metric_cn_label(metric)
        return f"{date_part}{slot_part}{loc}的{mlabel}是多少？".strip()

    return original_message


def _detect_diagnostic_dag(
    message: str,
    slots: dict[str, Any],
    ctx_norm: dict[str, Any],
) -> dict[str, Any] | None:
    q = message.strip()
    target_date = str(slots.get("data_date") or ctx_norm.get("data_date") or VALID_DATE_MAX)
    district = slots.get("district")

    # 1. Fault window anomaly diagnosis ("9月7日傍晚负荷为何异常？")
    if (
        any(k in q for k in ("为何异常", "为什么异常", "异常原因"))
        or ("故障窗口" in q and any(k in q for k in ("负荷", "异常", "诊断", "原因", "对比", "基线")))
        or (("傍晚" in q or "晚高峰" in q) and any(k in q for k in ("异常", "骤降", "偏低", "原因", "故障")))
        or ("负荷" in q and "异常" in q and "最新" not in q)
    ):
        tasks = [
            {
                "task_id": "Q1",
                "role": "query",
                "title": f"读取 {target_date} 全市 96 时段实际负荷",
                "question": f"查询 {target_date} 全市 96 时段充电负荷曲线",
                "source_hint": "mysql",
                "goal": "fault_actual",
                "evidence_key": "actual",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q2",
                "role": "query",
                "title": "读取 09-02~09-06 同时段均值基线",
                "question": "计算 2026-09-02 至 2026-09-06 同时段负荷均值基线",
                "source_hint": "mysql",
                "goal": "fault_baseline",
                "evidence_key": "baseline",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q3",
                "role": "query",
                "title": "统计 slot 69-80 故障窗口缺测数",
                "question": f"统计 {target_date} slot 69-80 网侧缺测数",
                "source_hint": "mysql",
                "goal": "fault_slots",
                "evidence_key": "slots",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q4",
                "role": "query",
                "title": "统计故障窗口各区偏差与缺测",
                "question": f"统计 {target_date} slot 69-80 各行政区偏差与缺测数",
                "source_hint": "mysql",
                "goal": "fault_districts",
                "evidence_key": "districts",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "A1",
                "role": "analysis",
                "title": "负荷异常与故障窗口诊断",
                "operator_id": "fault_missing",
                "params": {"fault_slot_from": 69, "fault_slot_to": 80, "full_grid_count": 28110},
                "depends_on": ["Q3"],
                "optional_depends_on": ["Q1", "Q2", "Q4"],
                "output_id": "main",
                "playbook": "fault_window",
            },
        ]
        return {
            "action": "execute",
            "tasks": tasks,
            "active_state": {"data_date": target_date, "metric": "charge_load_kw", "last_kind": "fault_window"},
            "intent_tag": "故障窗口诊断",
        }

    # 2. Data quality & missing rate / dual capacity diagnosis ("数据缺测情况如何？")
    if (
        any(k in q for k in ("缺测情况", "数据质量", "三种缺测", "容量双口径", "双口径差异"))
        or (("缺测" in q or "缺失" in q) and any(k in q for k in ("如何", "情况", "诊断", "分布", "审计")) and "对比" not in q and "同期" not in q and "共同" not in q)
    ):
        tasks = [
            {
                "task_id": "Q1",
                "role": "query",
                "title": f"读取 {target_date} 缺测质量口径汇总",
                "question": f"查询 {target_date} ads_quality 缺测率指标及分子分母",
                "source_hint": "mysql",
                "goal": "quality_summary",
                "evidence_key": "quality",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q2",
                "role": "query",
                "title": f"统计 {target_date} 96 时段缺测分布",
                "question": f"统计 {target_date} 分时段网侧缺测分布",
                "source_hint": "mysql",
                "goal": "slot_missing",
                "evidence_key": "slots",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q3",
                "role": "query",
                "title": f"统计 {target_date} 各区网侧缺测排名",
                "question": f"统计 {target_date} 各行政区网侧缺测排名",
                "source_hint": "mysql",
                "goal": "district_missing",
                "evidence_key": "districts",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q4",
                "role": "query",
                "title": "核对全量桩与正常桩容量双口径",
                "question": "按桩状态统计全量与正常桩额定容量双口径",
                "source_hint": "mysql",
                "goal": "dual_capacity",
                "evidence_key": "capacity",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "A1",
                "role": "analysis",
                "title": "缺测与数据质量诊断",
                "operator_id": "fault_missing",
                "params": {"fault_slot_from": 69, "fault_slot_to": 80, "full_grid_count": 28110},
                "depends_on": ["Q2"],
                "optional_depends_on": ["Q1", "Q3", "Q4"],
                "output_id": "main",
                "playbook": "data_quality",
            },
        ]
        return {
            "action": "execute",
            "tasks": tasks,
            "active_state": {"data_date": target_date, "metric": "missing_rate", "last_kind": "data_quality"},
            "intent_tag": "缺测质量诊断",
        }

    # 3. Supply-demand gap & expansion site selection ("哪里最该扩容？")
    if (
        any(k in q for k in ("最该扩容", "扩容选址", "哪里扩容", "扩容", "建桩"))
        or ("供需缺口" in q and any(k in q for k in ("哪里", "选址", "分析", "诊断", "闲置", "推荐", "排名", "前")))
        or ("缺口" in q and any(k in q for k in ("哪里", "最缺", "闲置", "扩容")))
    ):
        top_n = int(slots.get("top_n") or 10)
        scope = {"district": district} if district else {}
        tasks = [
            {
                "task_id": "Q1",
                "role": "query",
                "title": f"查询 {target_date} 供需缺口 Top {top_n} 网格",
                "question": f"查询 {target_date} {district or '全市'}供需缺口排名前 {top_n} 的网格",
                "source_hint": "mysql",
                "goal": "gap_top",
                "evidence_key": "gap",
                "extra_params": {"date": target_date, "scope": scope, "top_n": top_n},
            },
            {
                "task_id": "Q2",
                "role": "query",
                "title": "统计各行政区高缺口网格数量",
                "question": f"统计 {target_date} 各行政区高缺口网格数量与平均得分",
                "source_hint": "mysql",
                "goal": "gap_districts",
                "evidence_key": "districts",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "Q3",
                "role": "query",
                "title": "筛选有桩闲置候选网格",
                "question": f"筛选 {target_date} 有桩且低负载率的空闲桩候选网格",
                "source_hint": "mysql",
                "goal": "gap_idle",
                "evidence_key": "idle",
                "extra_params": {"date": target_date},
            },
            {
                "task_id": "A1",
                "role": "analysis",
                "title": "供需缺口与扩容选址",
                "operator_id": "supply_gap",
                "params": {"high_gap_threshold": 60.0, "top_n": top_n},
                "depends_on": ["Q1"],
                "optional_depends_on": ["Q2", "Q3"],
                "output_id": "main",
                "playbook": "supply_gap",
            },
        ]
        return {
            "action": "execute",
            "tasks": tasks,
            "active_state": {**scope, "data_date": target_date, "metric": "gap_score", "last_kind": "supply_gap"},
            "intent_tag": "供需缺口诊断",
        }

    return None


def _detect_window_or_risk_dag(
    message: str,
    cur: dict[str, Any],
    active_state: dict[str, Any],
    evidence_index: list[dict[str, Any]],
    ctx_norm: dict[str, Any],
) -> dict[str, Any] | None:
    """Detect cross-source realtime / period_compare / common-grid / forecast_risk / street-curve DAGs."""
    compact = re.sub(r"\s", "", message)
    common = bool(
        re.search(
            r"共同网格|共同样本|同一批网格|相同网格|交集|都有(有效)?(记录|数据)|排除.*缺测|剔除.*缺测|排除.*缺失|可比网格|固定样本",
            compact,
        )
    )
    recent = bool(re.search(r"最新|刚刚|当前|现在|实时|最近.*(窗口|一段)|刚结束|已完成|刚过去", compact))
    same = bool(
        re.search(
            r"同期|同一?时段|同一?时间|这个点|历史.*(差|变化|相比|偏差)|过去.*天|前[0-9一二两三四五六七八九十]+天|前几天|昨天|昨日",
            compact,
        )
    )
    future = bool(re.search(r"下个|下一|未来|接下来|下[一1]?段|后[一二两三四1-4]|往后", compact))
    risk = bool(re.search(r"风险|预警|过载|超载|超容|超标|超限|排队", compact))
    fixed = bool(re.search(r"原窗口|这个窗口|该窗口|原时段|不更新|这次对比|刚才的|刚才那|同一窗口", compact))
    refer = bool(re.search(r"这里|该街道|这个街道|这片|该区|这个区|那里|同一地点|该网格", compact))
    refresh = bool(re.search(r"刷新|重新取|更新到|再看最新", compact))

    prior_window_kind = str(active_state.get("last_kind") or "")
    had_prior_window = prior_window_kind in ("period_compare", "forecast_risk", "window_combo", "current")
    replace_scope = bool(
        had_prior_window
        and re.search(r"换成|换到|改成|改看|换个区|全市呢", compact)
        and (scope_of(cur) or "全市" in compact)
        and cur.get("metric") is None
    )

    historical = bool(same and cur.get("slot") is not None and not recent and not future)
    want_compare = common or (same and (recent or fixed or future or historical))
    want_risk = risk and (recent or future or fixed)
    want_current = (
        recent
        and not (want_compare or want_risk)
        and (
            "窗口" in compact
            or ("负荷" in compact and "最新" in compact)
        )
        and not any(k in compact.lower() for k in ("快照", "hbase", "全天", "曲线", "预测", "告警", "规则"))
    )
    want_curve = "全天" in compact and ("曲线" in compact or "负荷" in compact) and bool(cur.get("street") or active_state.get("street"))

    if replace_scope:
        if prior_window_kind in ("period_compare", "window_combo"):
            want_compare = True
        if prior_window_kind == "forecast_risk":
            want_risk = True
        if prior_window_kind == "current":
            want_current = True

    if not (want_compare or want_risk or want_current):
        return None

    # Explicit dated/slotted forecast-only queries without realtime clock stay single forecast query
    if want_risk and not want_compare and not recent and not fixed and (
        cur.get("slot") is not None or not (future or had_prior_window)
    ):
        return None

    # Weekday/holiday filter not supported in continuous calendar-day period compare
    if want_compare and re.search(r"工作日|周末|节假日", compact):
        return {
            "action": "direct",
            "direct_intent": "boundary",
            "direct_reply": "当前同期对比按连续自然日计算，无法按工作日或节假日筛选。",
            "follow_ups": ["长海路街道最新负荷比前五天同期怎样？"],
            "active_state": active_state,
        }

    # Resolve scope cleanly
    explicit_scope = scope_of(cur)
    if "全市" in compact or re.search(r"不限定|清空范围", compact):
        scope: dict[str, str] = {}
    elif explicit_scope:
        scope = dict(explicit_scope)
    elif re.search(r"该区|这个区", compact):
        if active_state.get("district"):
            scope = {"district": str(active_state["district"])}
        else:
            return {
                "action": "clarify",
                "clarify": build_clarify_payload("missing_district", cur),
                "active_state": active_state,
            }
    elif common or fixed or refer or had_prior_window or (not explicit_scope and active_state.get("street") and (recent or future)):
        scope = scope_of(active_state)
    else:
        scope = {}

    if "街道" in compact and not scope.get("street") and not re.search(r"该街道|这个街道|原街道|同一街道|哪些街道|哪个街道|各街道", compact):
        return {
            "action": "clarify",
            "clarify": build_clarify_payload("missing_lookup_scope", cur),
            "active_state": active_state,
        }
    if refer and not scope:
        return {
            "action": "clarify",
            "clarify": build_clarify_payload("missing_lookup_scope", cur),
            "active_state": active_state,
        }

    # Resolve metric (supports ANY numeric metric: charge_load_kw, energy_kwh, veh_count, charging_veh_count, load_ratio...)
    metric = cur.get("metric")
    # In common-grid follow-ups ("排除缺测影响后还在下降吗？"), "缺测" selects common_only rather than missing_rate!
    if common and metric == "missing_rate":
        metric = None
    if not metric:
        if "充电量" in compact or "电量" in compact:
            metric = "energy_kwh"
        elif "充电车" in compact:
            metric = "charging_veh_count"
        elif "车流" in compact or "车辆" in compact:
            metric = "veh_count"
        elif "负载率" in compact:
            metric = "load_ratio"
        elif common or fixed:
            metric = str(active_state.get("metric") or "charge_load_kw")
        else:
            metric = "charge_load_kw"

    prior_days = int(active_state.get("days") or 5)
    days = _extract_number(compact, r"(?:前|近|过去|往前)([0-9]+|[一二两三四五六七八九十])天", prior_days)
    if re.search(r"昨天|昨日|前一天", compact) and same:
        days = 1
    if not 1 <= days <= 6:
        return {
            "action": "direct",
            "direct_intent": "boundary",
            "direct_reply": f"历史同期对比仅支持前 1 至 6 天，请求的 {days} 天超出支持范围。",
            "follow_ups": ["长海路街道最新负荷比前五天同期怎样？"],
            "active_state": active_state,
        }

    horizon = _extract_number(
        compact,
        r"(?:未来|接下来|往后|后|下)([0-9]+|[一二两三四五六七八九十])个?(?:时段|窗|段)",
        1,
    )
    if re.search(r"下(个|一|段|1)(?!.*(?:四|4|三|3|两|二|2))", compact):
        horizon = 1
    if "一小时" in compact or "1小时" in compact:
        horizon = 4
    if not 1 <= horizon <= 4:
        return {
            "action": "direct",
            "direct_intent": "boundary",
            "direct_reply": f"未来风险预判仅支持未来 1 至 4 个时段，请求的 {horizon} 段超出支持范围。",
            "follow_ups": ["同一窗口往后四个时段有过载风险吗？"],
            "active_state": active_state,
        }

    # Check common-grid day-count consistency
    if common:
        req_count = _extract_number(compact, r"([0-9]+|[一二两三四五六七八九十])天都", days + 1)
        if req_count != days + 1:
            return {
                "action": "direct",
                "direct_intent": "boundary",
                "direct_reply": f"原窗口包含 {days + 1} 天，不能直接按 {req_count} 天共同样本复算。请先指定新的对比天数。",
                "follow_ups": [f"只比较这 {days + 1} 天都有记录的网格呢？"],
                "active_state": active_state,
            }

    # Check if we should reuse session evidence pool (e.g. "只比较六天都有记录的网格呢？" or "同一窗口往后四个时段...")
    can_reuse = (fixed or common or (not recent and not replace_scope)) and not refresh
    reused_latest = (
        find_reusable_evidence(evidence_index, kind="latest", scope=scope, metric=metric)
        if can_reuse
        else None
    )
    if reused_latest is None and can_reuse and want_risk and not want_compare:
        reused_latest = find_reusable_evidence(evidence_index, kind="latest", scope=scope)

    reused_history = (
        find_reusable_evidence(
            evidence_index,
            kind="history",
            scope=scope,
            window=(reused_latest.get("window") if reused_latest else None),
            metric=metric,
            days=days,
        )
        if can_reuse
        else None
    )

    # Historical follow-up without realtime clock
    if not recent and not want_risk and not cur.get("slot") and active_state.get("historical") and reused_history:
        historical = True

    if common and not recent and not historical and not reused_history:
        return {
            "action": "direct",
            "direct_intent": "boundary",
            "direct_reply": "当前会话没有可复用的同范围同期对比窗口，请先查询最新完整窗口与历史同期。",
            "follow_ups": ["长海路街道最新负荷比前五天同期怎样？"],
            "active_state": active_state,
        }

    loc_name = scope.get("grid_id") or (f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street") else (scope.get("district") or "全市"))
    mlabel = _metric_cn_label(metric)
    tasks: list[dict[str, Any]] = []

    if historical:
        anchor_date = str(
            cur.get("data_date")
            or (reused_history.get("window", {}).get("date") if reused_history else None)
            or active_state.get("data_date")
            or ctx_norm.get("data_date")
            or VALID_DATE_MAX
        )
        anchor_slot = (
            cur.get("slot")
            if cur.get("slot") is not None
            else (reused_history.get("window", {}).get("slot") if reused_history else active_state.get("slot"))
        )
        if not anchor_slot:
            return None
        win_ref = {"date": anchor_date, "slot": int(anchor_slot), "timezone": "Asia/Shanghai"}
        hist_task: dict[str, Any] = {
            "task_id": "B",
            "role": "query",
            "title": "查询目标日与历史同期",
            "question": f"查询 {loc_name} {anchor_date} 第 {anchor_slot} 时段及前 {days} 天同期 {mlabel}",
            "source_hint": "hive" if "hive" in compact.lower() else "auto",
            "goal": "history",
            "evidence_key": "history",
            "window_ref": win_ref,
            "extra_params": {
                "scope": scope,
                "days": days,
                "metric": metric,
                "require_hive": "hive" in compact.lower(),
            },
        }
        if reused_history and reused_history.get("window", {}).get("date") == anchor_date and reused_history.get("window", {}).get("slot") == int(anchor_slot):
            hist_task["reuse_evidence_id"] = reused_history["evidence_id"]
        tasks.append(hist_task)
        if common:
            cached = find_reusable_evidence(evidence_index, kind="details", scope=scope, window=win_ref,
                                            metric=metric, days=days) if reused_history else None
            tasks.append({"task_id": "details", "role": "query", "goal": "details", "depends_on": ["B"],
                          "reuse_evidence_id": cached["evidence_id"] if cached else None,
                          "title": "读取同期明细", "source_hint": "hive" if "hive" in compact.lower() else "auto", "question": f"{loc_name}历史同期网格明细",
                          "extra_params": {"scope": scope, "metric": metric, "days": days, "details_only": True}})
        tasks.append(
            {
                "task_id": "D",
                "role": "analysis",
                "title": "共同网格对比" if common else "同期对比",
                "operator_id": "period_compare",
                "params": {"common_only": common, "days": days, "metric": metric},
                "depends_on": ["B", "details"] if common else ["B"],
                "output_id": "comparison",
            }
        )
        next_active = {
            **scope,
            "data_date": anchor_date,
            "slot": int(anchor_slot),
            "metric": metric,
            "days": days,
            "horizon": horizon,
            "historical": True,
            "last_kind": "period_compare",
        }
        return {"action": "execute", "tasks": tasks, "active_state": next_active, "intent_tag": "历史同期对比"}

    # Live / completed-window flow (starts with A: latest realtime window)
    latest_extra: dict[str, Any] = {"scope": scope, "metric": metric}
    if cur.get("data_date") and not replace_scope:
        latest_extra["date"] = cur["data_date"]
    if cur.get("slot") is not None and recent:
        latest_extra["slot"] = int(cur["slot"])

    latest_task: dict[str, Any] = {
        "task_id": "A",
        "role": "query",
        "title": "确认已完成窗口",
        "question": f"读取 {loc_name} 最新已完成实时窗口的 {mlabel}",
        "source_hint": "realtime",
        "goal": "latest",
        "evidence_key": "latest",
        "extra_params": latest_extra,
    }
    if reused_latest:
        latest_task["reuse_evidence_id"] = reused_latest["evidence_id"]
    tasks.append(latest_task)

    if want_compare:
        hist_task = {
            "task_id": "B",
            "role": "query",
            "title": "查询目标日与历史同期",
            "question": f"查询 {loc_name} 目标窗口及前 {days} 天同期 {mlabel}",
            "source_hint": "hive" if "hive" in compact.lower() else "auto",
            "goal": "history",
            "evidence_key": "history",
            "depends_on": ["A"],
            "extra_params": {"scope": scope, "days": days, "metric": metric},
        }
        if reused_history:
            hist_task["reuse_evidence_id"] = reused_history["evidence_id"]
        tasks.append(hist_task)

    if want_risk:
        tasks.append(
            {
                "task_id": "C",
                "role": "query",
                "title": "读取目标时段的预测批次",
                "question": f"查询 {loc_name} 未来 {horizon} 个时段的已发布预测与过载排队阈值",
                "source_hint": "forecast",
                "goal": "forecast",
                "evidence_key": "forecast",
                "depends_on": ["A"],
                "extra_params": {"scope": scope, "horizon": horizon, "query": "published"},
            }
        )

    if want_compare and common:
        details = find_reusable_evidence(evidence_index, kind="details", scope=scope,
                                         window=reused_history["window"], metric=metric, days=days) if reused_history else None
        tasks.append({
            "task_id": "details", "role": "query", "goal": "details", "depends_on": ["A"],
            "title": "读取同期明细", "source_hint": "hive" if "hive" in compact.lower() else "auto",
            "question": f"读取{loc_name}前{days}天和目标日同期的网格{mlabel}明细",
            "reuse_evidence_id": details["evidence_id"] if details else None,
            "extra_params": {"scope": scope, "metric": metric, "days": days, "details_only": True},
        })
    if want_compare:
        tasks.append(
            {
                "task_id": "D",
                "role": "analysis",
                "title": "共同网格对比" if common else "同期对比",
                "operator_id": "period_compare",
                "params": {"common_only": common, "days": days, "metric": metric},
                "depends_on": ["A", "B", "details"] if common else ["A", "B"],
                "output_id": "comparison",
            }
        )

    if want_risk:
        risk_params: dict[str, Any] = {}
        if "排队" in compact and "过载" not in compact and "风险" not in compact:
            risk_params["queue_enabled"] = True
        tasks.append(
            {
                "task_id": "E",
                "role": "analysis",
                "title": "预测风险",
                "operator_id": "forecast_risk",
                "params": risk_params,
                "depends_on": ["A", "C"],
                "output_id": "risk",
                "playbook": "realtime_risk",
            }
        )

    if want_current:
        tasks.append(
            {
                "task_id": "W",
                "role": "analysis",
                "title": "已完成窗口",
                "operator_id": "multi_compare",
                "params": {"mode": "current", "metric": metric},
                "depends_on": ["A"],
                "output_id": "current",
            }
        )

    if want_curve and scope.get("street"):
        c_date = str(cur.get("data_date") or ctx_norm.get("data_date") or VALID_DATE_MAX)
        tasks.append(
            {
                "task_id": "S",
                "role": "query",
                "title": "街道全天负荷",
                "question": f"查询 {loc_name} {c_date} 全天 96 时段充电负荷曲线",
                "source_hint": "hbase" if "hbase" in compact.lower() else "auto",
                "goal": "curve",
                "evidence_key": "curve",
                "extra_params": {"scope": scope, "date": c_date, "lookup_type": "street_15min"},
                "output_id": "curve",
            }
        )

    last_kind = (
        "window_combo"
        if (want_compare and want_risk)
        else ("period_compare" if want_compare else ("forecast_risk" if want_risk else "current"))
    )
    next_active = {
        **scope,
        "data_date": str(cur.get("data_date") or active_state.get("data_date") or ctx_norm.get("data_date") or VALID_DATE_MAX),
        "metric": metric,
        "days": days,
        "horizon": horizon,
        "historical": False,
        "last_kind": last_kind,
    }
    return {"action": "execute", "tasks": tasks, "active_state": next_active, "intent_tag": "跨源协同分析"}


def _detect_slot_extremes_dag(
    message: str,
    cur: dict[str, Any],
    ctx_norm: dict[str, Any],
) -> dict[str, Any] | None:
    """Offline split for compound 'total + highest/lowest slot' questions.

    The rule parser can only express one intent/direction per QuerySpec. Splitting
    here keeps the deterministic fallback path usable when the model is offline.
    """
    q = (message or "").strip()
    metric = cur.get("metric")
    if not metric or not any(k in q for k in ("时段", "时刻")):
        return None
    has_hi = any(k in q for k in ("最高", "最大", "峰值"))
    has_lo = any(k in q for k in ("最低", "最小", "谷值"))
    has_total = any(k in q for k in ("总量", "合计", "总计", "总共", "一共"))
    if not ((has_hi and has_lo) or (has_total and (has_hi or has_lo))):
        return None
    if cur.get("threshold") is not None or cur.get("slot") is not None or cur.get("slot_window"):
        return None

    date = str(cur.get("data_date") or ctx_norm.get("data_date") or VALID_DATE_MAX)[:10]
    date_range = cur.get("date_range")
    if (
        isinstance(date_range, (list, tuple)) and len(date_range) == 2
        and all(isinstance(part, str) and len(part) >= 10 for part in date_range)
    ):
        start, end = str(date_range[0])[:10], str(date_range[1])[:10]
        date_spec: dict[str, Any] = {"date_range": [start, end]}
        date_txt = f"{start} 至 {end} "
    else:
        date_spec = {"date": date}
        date_txt = f"{date} "
    scope: dict[str, str] = {}
    for key in ("district", "street", "grid_id"):
        if cur.get(key):
            scope[key] = str(cur[key])
    if cur.get("compare_districts"):
        return None
    scope_name = scope.get("grid_id") or (
        f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street") else scope.get("district")
    ) or "全市"
    metric_cn = _metric_cn_label(metric)
    base_spec: dict[str, Any] = {"metric": metric, **date_spec, **scope}

    tasks: list[dict[str, Any]] = []
    if has_total or not (has_hi and has_lo):
        tasks.append({
            "task_id": "Q1",
            "role": "query",
            "title": f"{scope_name}{metric_cn}总量",
            "question": f"{date_txt}{scope_name}{metric_cn}总量是多少？",
            "query_spec": {**base_spec, "intent": "aggregate"},
        })
    idx = len(tasks) + 1
    if has_hi:
        tasks.append({
            "task_id": f"Q{idx}",
            "role": "query",
            "title": f"{scope_name}{metric_cn}最高时段",
            "question": f"{date_txt}{scope_name}{metric_cn}最高的时段是哪个？",
            "query_spec": {**base_spec, "intent": "ranking", "group_by": ["slot"], "direction": "DESC", "top_n": 1},
        })
        idx += 1
    if has_lo:
        tasks.append({
            "task_id": f"Q{idx}",
            "role": "query",
            "title": f"{scope_name}{metric_cn}最低时段",
            "question": f"{date_txt}{scope_name}{metric_cn}最低的时段是哪个？",
            "query_spec": {**base_spec, "intent": "ranking", "group_by": ["slot"], "direction": "ASC", "top_n": 1},
        })
    if not tasks:
        return None
    return {
        "action": "execute",
        "direct_intent": "",
        "direct_reply": "",
        "concept_topic": None,
        "follow_ups": [],
        "clarify": None,
        "tasks": tasks,
        "active_state": {},
        "intent_tag": "总量与极值时段的拆分查询",
    }


def fallback_plan(
    message: str,
    memory: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    *,
    street_cache: Any = None,
) -> dict[str, Any]:
    """Deterministic offline planner used when LLM is disabled/unavailable & for fast checks."""
    q = (message or "").strip()
    mem = memory if isinstance(memory, dict) else {}
    active_state = dict(mem.get("active_state") or {})
    if active_state.get("intent") == "rank":
        active_state["intent"] = "ranking"
    if re.search(r"(?:别|不要|不用|无需|禁止|不再|不必)(?:再|去|调)?(?:查询?|取数|调数据|查库)|假设|改写|润色|答辩|举例|概括|讲讲|怎么回答|如何回答|建议怎么|为什么不用|怎么理解|说说区别|严谨吗|意味着|等于需求|如果.*(?:复算|再查)", q):
        return {"action": "direct", "tasks": [], "active_state": active_state,
                "direct_reply": "当前模型不可用，无法可靠完成这段讨论或条件判断。本轮没有查询数据。"}
    if re.search(r"别看.+[，,].*只", q):
        q = re.split("[，,]", q, 1)[1]
    evidence_index = list(mem.get("evidence_index") or [])
    ctx_norm = normalize_context(context)

    eff_cache = street_cache or get_default_street_cache()
    extracted = extract_slots(q, street_cache=eff_cache)
    cur = _slots_to_dict(extracted)

    # Disambiguate whole-day load curves ("全市一天充电负荷怎么变化？")
    if (
        "负荷" in q
        and any(k in q for k in _WHOLE_DAY_CURVE_CUES)
        and cur["slot"] is None
        and not cur["slot_window"]
    ):
        cur["metric"] = "charge_load_kw"
        cur["time_explicit"] = True
        cur["metric_ambiguous"] = False

    # 1. Hard zero-DB security / date / scope boundary checks
    boundary = check_hard_boundary(q, cur)
    if boundary is not None:
        reason, hints = boundary
        return {
            "action": "direct",
            "direct_intent": "boundary",
            "direct_reply": reason,
            "concept_topic": None,
            "follow_ups": hints,
            "clarify": None,
            "tasks": [],
            "active_state": active_state,
            "intent_tag": "边界护栏",
        }

    # 2. Chitchat & certified concept definitions (0 DB)
    if is_chitchat(q, cur):
        return {
            "action": "direct",
            "direct_intent": "chitchat",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": None,
            "tasks": [],
            "active_state": active_state,
            "intent_tag": "闲聊直答",
        }

    concept_topic = match_concept_topic(q, cur)
    if concept_topic is not None:
        return {
            "action": "direct",
            "direct_intent": "concept",
            "direct_reply": "",
            "concept_topic": concept_topic,
            "follow_ups": [],
            "clarify": None,
            "tasks": [],
            "active_state": active_state,
            "intent_tag": "概念口径",
        }

    # 3. Reset session active_state on explicit topic switch
    explicit_reset = q.lstrip().startswith(_TOPIC_RESET_PREFIXES)
    if explicit_reset:
        active_state = {}

    # 3b. Compound total + highest/lowest slot question: split into single-intent tasks offline.
    extremes_dag = _detect_slot_extremes_dag(q, cur, ctx_norm)
    if extremes_dag is not None:
        return extremes_dag

    # 4. Diagnostic multi-task DAGs (fault_window / data_quality / supply_gap)
    diag = _detect_diagnostic_dag(q, cur, ctx_norm)
    if diag is not None:
        return {
            "direct_intent": "",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": None,
            **diag,
        }

    # 5. Cross-source realtime / period_compare / common-grid / forecast_risk DAGs
    win_dag = _detect_window_or_risk_dag(q, cur, active_state, evidence_index, ctx_norm)
    if win_dag is not None:
        return {
            "direct_intent": "",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": None,
            "tasks": [],
            **win_dag,
        }

    # 6. Conversational follow-up & scope resolution via `memory.active_state`
    compact = re.sub(r"\s", "", q)
    has_active = bool(active_state)
    is_clear_scope = bool(re.search(r"清空范围|不限定范围|看全部", compact))
    is_locked_pronoun = bool(re.search(r"它们|这些街道|这几个街道", compact))
    rerank = bool(re.search(r"重新排|重排|重新取榜", compact))
    has_deictic = rerank or bool(re.search(r"换成|改成|回到刚才", compact)) or any(cue in q for cue in _DEICTIC_FOLLOWUP_CUES) or _ends_with_ne(q)
    is_open_sql = any(cue.lower() in q.lower() for cue in _OPEN_SQL_CUES)

    # Determine whether this turn is a follow-up to active_state or a clean topic switch
    is_city_switch_only = any(c in q for c in _CITY_WIDE_CUES) and (
        _ends_with_ne(q) or len(compact) <= 6
    ) and cur.get("metric") is None
    is_fresh_city_topic = any(c in q for c in _CITY_WIDE_CUES) and not is_city_switch_only
    is_fresh_multi_compare = len(cur.get("compare_districts") or []) >= 2
    is_fresh_self_contained = (
        is_fresh_city_topic
        or is_fresh_multi_compare
        or is_open_sql
        or (bool(cur.get("district")) and bool(cur.get("metric")) and not has_deictic)
        or (bool(cur.get("street")) and (bool(cur.get("metric")) or any(k in q for k in _WHOLE_DAY_CURVE_CUES)))
        or (bool(cur.get("grid_id")) and not has_deictic)
    )

    is_followup = False
    if has_active and not explicit_reset and not is_fresh_self_contained:
        if is_clear_scope or is_locked_pronoun or is_city_switch_only or has_deictic:
            is_followup = True
        elif (
            not cur.get("district")
            and not cur.get("street")
            and not cur.get("grid_id")
            and cur.get("top_n") is None
            and not any(k in q for k in ("哪天", "哪一天", "哪个区", "哪些区", "多少根", "有多少"))
            and (cur.get("slot") is not None or cur.get("data_date") is not None)
        ):
            is_followup = True

    # Handle "该区..." referring to ambiguous multi-district result
    if re.search(r"该区|这个区", compact) and not cur.get("district"):
        if not active_state.get("district"):
            return {
                "action": "clarify",
                "direct_intent": "",
                "direct_reply": "",
                "concept_topic": None,
                "follow_ups": [],
                "clarify": build_clarify_payload("missing_district", cur),
                "tasks": [],
                "active_state": active_state,
                "intent_tag": "待澄清",
            }

    # Resolve merged scope & attributes
    merged_scope: dict[str, str] = {}
    default_date = ctx_norm.get("data_date") or VALID_DATE_MAX
    merged_date: str | None = cur.get("data_date")
    merged_slot: int | None = cur.get("slot")
    merged_metric: str | None = cur.get("metric")
    merged_intent: str | None = None
    merged_group_by: str | None = None
    merged_top_n: int | None = cur.get("top_n")
    merged_threshold: float | None = cur.get("threshold")
    merged_op: str | None = cur.get("op")
    merged_count_of: str | None = cur.get("count_of")
    merged_direction: str | None = "ASC" if any(k in q for k in ("最低", "最少", "最小", "谷值")) else "DESC"
    street_keys_param: list[list[str]] | None = None
    locked_entities: list[dict[str, str]] | None = None

    if is_followup:
        # Handle relative yesterday ("昨天"/"昨日") against previous active date
        if not merged_date and re.search(r"昨天|昨日|前一天", compact):
            base_d = str(active_state.get("data_date") or default_date)
            try:
                prev_d = (dt_date.fromisoformat(base_d) - timedelta(days=1)).isoformat()
                if prev_d < VALID_DATE_MIN:
                    return {"action": "direct", "direct_intent": "boundary", "tasks": [],
                            "direct_reply": f"{prev_d} 超出覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
                            "active_state": active_state}
                merged_date = prev_d
            except ValueError:
                pass
        if not merged_date:
            merged_date = active_state.get("data_date") or default_date

        if is_clear_scope or is_city_switch_only:
            merged_scope = {}
        elif re.search(r"该区|这个区", compact) and active_state.get("district"):
            merged_scope = {"district": str(active_state["district"])}
        elif cur.get("district"):
            merged_scope = {"district": str(cur["district"])}
            if cur.get("street"):
                merged_scope["street"] = str(cur["street"])
            if cur.get("grid_id"):
                merged_scope["grid_id"] = str(cur["grid_id"])
        elif cur.get("street"):
            merged_scope = scope_of(cur)
        elif cur.get("grid_id"):
            merged_scope = {"grid_id": str(cur["grid_id"])}
        else:
            merged_scope = scope_of(active_state)

        # Locked entities follow-up ("它们昨天呢", "再看 9 月 5 日呢")
        prior_entities = None if rerank else active_state.get("locked_entities") or (active_state.get("entities") if is_locked_pronoun else None)
        if not is_clear_scope and not cur.get("district") and not cur.get("street") and prior_entities:
            valid_streets = [
                [str(e["district"]), str(e["street"])]
                for e in prior_entities
                if isinstance(e, dict) and e.get("district") and e.get("street")
            ]
            if valid_streets and (is_locked_pronoun or bool(active_state.get("locked_entities"))):
                street_keys_param = valid_streets
                locked_entities = [{"district": p[0], "street": p[1]} for p in valid_streets]
                merged_scope = {}

        if merged_metric is None:
            merged_metric = active_state.get("metric")
            merged_intent = active_state.get("intent")
            merged_group_by = active_state.get("group_by")
            if merged_top_n is None:
                merged_top_n = active_state.get("top_n")
            if merged_threshold is None:
                merged_threshold = active_state.get("threshold")
                merged_op = active_state.get("op")
                merged_count_of = active_state.get("count_of")
            merged_direction = active_state.get("direction") or merged_direction
            # Switching to a specific 15-min slot ("18点呢？") after a daily ranking/energy query
            # queries that slot's charge_load_kw for the active scope cleanly.
            if cur.get("slot") is not None and (merged_metric in (None, "energy_kwh", "avg_charge_load_kw") or merged_intent == "ranking"):
                merged_metric = "charge_load_kw"
                merged_intent = "time"
                merged_group_by = None
                merged_top_n = None
        if merged_slot is None and cur.get("metric") is None and not re.search(r"日均|每日|全天|前|最高|最多|该区", compact):
            merged_slot = active_state.get("slot")
        if re.search(r"该区", compact) and cur.get("slot") is None:
            merged_slot = None
    else:
        merged_scope = scope_of(cur)
        if not merged_date and re.search(r"昨天|昨日", compact):
            try:
                prev_d = (dt_date.fromisoformat(default_date) - timedelta(days=1)).isoformat()
                if prev_d < VALID_DATE_MIN:
                    return {"action": "direct", "direct_intent": "boundary", "tasks": [],
                            "direct_reply": f"{prev_d} 超出覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
                            "active_state": active_state}
                merged_date = prev_d
            except ValueError:
                pass
        if not merged_date:
            merged_date = default_date

    # 7. True ambiguities -> clarify
    duplicate_street = len(cur.get("street_candidates") or []) > 1 and not merged_scope.get("district")
    if duplicate_street:
        return {
            "action": "clarify",
            "direct_intent": "",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": build_clarify_payload(
                "duplicate_street",
                {**cur, **merged_scope},
                street_candidates=cur.get("street_candidates"),
            ),
            "tasks": [],
            "active_state": {**merged_scope, "data_date": merged_date, "original_message": q},
            "intent_tag": "待澄清",
        }

    ambiguous_load = bool(cur.get("metric_ambiguous")) and not is_open_sql and merged_slot is None and not is_followup
    if ambiguous_load:
        return {
            "action": "clarify",
            "direct_intent": "",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": build_clarify_payload("ambiguous_load", {**cur, **merged_scope}),
            "tasks": [],
            "active_state": {**merged_scope, "data_date": merged_date, "original_message": q},
            "intent_tag": "待澄清",
        }

    asks_grid_lookup = any(k in q for k in ("网格最新", "最新快照", "该网格", "这个网格", "点查"))
    asks_street_lookup = (
        "街道" in q
        and any(k in q for k in ("曲线", "点查", "负荷", "电量"))
        and not any(k in q for k in ("哪些街道", "哪个街道", "前", "最高", "最多", "排名", "排行"))
    )
    if (asks_grid_lookup and not merged_scope.get("grid_id")) or (
        asks_street_lookup and not merged_scope.get("street") and not merged_scope.get("grid_id")
    ):
        return {
            "action": "clarify",
            "direct_intent": "",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": build_clarify_payload("missing_lookup_scope", {**cur, **merged_scope}),
            "tasks": [],
            "active_state": {**merged_scope, "data_date": merged_date, "original_message": q},
            "intent_tag": "待澄清",
        }

    has_compare_cue = any(cue in q for cue in ("对比", "比较", "相比"))
    compare_too_few = (
        has_compare_cue
        and len(cur.get("compare_districts") or []) < 2
        and not any(k in q.casefold() for k in ("差多少", "实时", "最新", "预测", "回测", "wape", "mae", "rmse", "同期", "前"))
    )
    if compare_too_few and not re.search(r"哪[天日]|哪一天", compact):
        return {
            "action": "clarify",
            "direct_intent": "",
            "direct_reply": "",
            "concept_topic": None,
            "follow_ups": [],
            "clarify": build_clarify_payload(
                "compare_too_few",
                {**cur, **merged_scope},
                compare_districts=cur.get("compare_districts"),
            ),
            "tasks": [],
            "active_state": {**merged_scope, "data_date": merged_date, "original_message": q},
            "intent_tag": "待澄清",
        }

    # 8. Build self-contained single Query task (simple queries skip Analysis Sub-Agent!)
    if is_followup and not street_keys_param:
        if cur.get("metric") is not None and re.search(r"该区|这个区", compact):
            # e.g. "该区的充电桩有多少个" or "该区日充电量最高的 3 个街道"
            query_question = re.sub(r"该区|这个区", merged_scope.get("district", ""), q)
            if merged_date and not cur.get("data_date") and cur.get("metric") not in ("pile_count", "piled_grid_count"):
                query_question = f"{merged_date} {query_question}"
        else:
            query_question = _build_rewritten_question(
                scope=merged_scope,
                data_date=merged_date,
                slot=merged_slot,
                metric=merged_metric,
                intent=merged_intent,
                group_by=merged_group_by,
                top_n=merged_top_n,
                threshold=merged_threshold,
                op=merged_op,
                count_of=merged_count_of,
                direction=merged_direction,
                original_message=q,
            )
    elif street_keys_param:
        query_question = f"{merged_date} 指定街道的{_metric_cn_label(merged_metric)}"
    else:
        query_question = q
        # Attach explicit page date ONLY if question didn't specify a date AND isn't a date-ranking or static asset query
        is_date_rank = any(k in q for k in ("哪天", "哪一天", "每天", "分日"))
        is_static_asset = (
            cur.get("metric") in ("pile_count", "piled_grid_count", "grid_count")
            and cur.get("data_date") is None
            and cur.get("slot") is None
            and cur.get("threshold") is None
            and not is_open_sql
        )
        if not cur.get("data_date") and ctx_norm.get("data_date") and not is_date_rank and not is_static_asset and not is_open_sql:
            if not re.search(r"昨日|昨天", q):
                query_question = f"{merged_date} {q}"

    extra_params: dict[str, Any] = {}
    if merged_scope:
        extra_params["scope"] = dict(merged_scope)
    if street_keys_param:
        extra_params["street_keys"] = street_keys_param
    if merged_date and (is_followup or re.search(r"昨日|昨天", compact) or street_keys_param):
        extra_params["date"] = merged_date
    if merged_metric and (is_followup or street_keys_param):
        extra_params["metric"] = merged_metric
    if merged_slot is not None and is_followup:
        extra_params["slot"] = merged_slot

    previous_districts = active_state.get("compare_districts")
    if is_followup and is_locked_pronoun and previous_districts and not street_keys_param:
        query_question = f"{merged_date} {'和'.join(previous_districts)}的{_metric_cn_label(merged_metric)}对比"
        extra_params.pop("scope", None)
    if is_followup and merged_group_by in ("street", "district") and not street_keys_param:
        changed = re.search(r"改成前([一二三四五六七八九十0-9]+)", compact)
        if changed:
            n = _extract_number(compact, r"改成前([一二三四五六七八九十0-9]+)", merged_top_n or 5)
            query_question = query_question.replace(f"前 {merged_top_n}", f"前 {n}")
            merged_top_n = n

    if (is_followup and active_state.get("last_kind") == "curve" and merged_scope.get("street")
            and not cur.get("metric") and merged_slot is None):
        query_question = f"{merged_date} {merged_scope['street']} 全天充电负荷曲线"
        extra_params["metric"] = "charge_load_kw"
    # Infer source_hint for cleaner plan steps
    source_hint = "auto"
    goal = ""
    q_low = query_question.casefold()
    if any(k in q_low for k in ("预测", "回测", "wape", "mae", "rmse", "误差带", "预警", "过载", "排队")):
        source_hint = "forecast"
    elif any(k in q_low for k in ("实时", "断流", "实时告警")):
        source_hint = "realtime"
    elif (
        merged_scope.get("street")
        and merged_scope.get("district")
        and merged_slot is None
        and "hive" not in q_low
        and any(k in q_low for k in ("全天", "曲线", "点查", "hbase", "96"))
    ):
        source_hint = "hbase" if "hbase" in compact.lower() else "auto"
        goal = "curve"
    elif merged_scope.get("grid_id") and merged_slot is None and any(k in q_low for k in ("快照", "最新", "点查", "hbase")):
        source_hint = "hbase" if "hbase" in compact.lower() else "auto"
        goal = "grid_latest"

    # Never inherit a previous turn's explicit source restriction: without a source in
    # the current wording, follow-ups use auto routing and its MySQL fallback.

    # Compute updated active_state for next turn
    inferred_intent = merged_intent
    inferred_group_by = merged_group_by
    if not inferred_intent:
        if cur.get("threshold") is not None:
            inferred_intent = "filter"
        elif cur.get("top_n") is not None or any(k in q for k in ("最多", "最高", "最大", "最低", "最少", "排名", "排行", "前", "top", "哪天", "哪一天")):
            inferred_intent = "ranking"
            if any(k in q for k in ("哪天", "哪一天")):
                inferred_group_by = "date"
            elif any(k in q for k in ("街道", "车道", "街镇")) or (merged_scope.get("district") and not any(k in q for k in ("各区", "哪些区", "哪个区", "个区"))):
                inferred_group_by = "street"
            elif any(k in q for k in ("网格",)):
                inferred_group_by = "grid_id"
            elif any(k in q for k in ("时段", "时刻")):
                inferred_group_by = "slot"
            else:
                inferred_group_by = "district"
        else:
            inferred_intent = "aggregate"

    next_active_state: dict[str, Any] = {
        **merged_scope,
        "data_date": merged_date,
        "slot": merged_slot,
        "metric": merged_metric,
        "intent": inferred_intent,
        "group_by": inferred_group_by,
        "top_n": merged_top_n,
        "threshold": merged_threshold,
        "op": merged_op,
        "count_of": merged_count_of,
        "direction": merged_direction,
        "last_kind": "curve" if goal == "curve" else "single",
        "compare_districts": cur.get("compare_districts") or (previous_districts if is_locked_pronoun else None),
    }
    if locked_entities:
        next_active_state["locked_entities"] = locked_entities

    task: dict[str, Any] = {
        "task_id": "Q1",
        "role": "query",
        "title": "数据查询",
        "question": query_question,
        "source_hint": source_hint,
        "goal": goal,
        "extra_params": extra_params,
        "output_id": "main",
    }
    return {
        "action": "execute",
        "direct_intent": "",
        "direct_reply": "",
        "concept_topic": None,
        "follow_ups": [],
        "clarify": None,
        "tasks": [task],
        "active_state": next_active_state,
        "intent_tag": "语义/工具查询",
    }


__all__ = [
    "SCOPE",
    "TaskPlanItem",
    "build_clarify_payload",
    "check_hard_boundary",
    "find_reusable_evidence",
    "fallback_plan",
    "is_chitchat",
    "is_fixed_history_comparison",
    "is_latest_window_comparison",
    "is_pure_scope_followup",
    "match_concept_topic",
    "normalize_context",
    "normalize_metric_key",
    "normalize_scope_value",
    "scope_of",
    "short_affirmation_plan",
    "validate_dag",
]
