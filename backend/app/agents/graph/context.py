"""Unified conversation context: typed frames, follow-up resolution and deterministic plan compilation.

Natural-language pattern matching belongs in the parsing layer only.  Control flow
(which DAG to run, which slots to inherit, whether a confirmation is executable)
is driven by :class:`QueryFrame` / :class:`PendingOffer` values produced here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as dt_date
from datetime import timedelta
import json
import re
from typing import Any

from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots, extract_slots
from app.agents.semantic.dimensions import (
    SHANGHAI_DISTRICTS,
    STATIC_STREET_TO_DISTRICT,
    normalize_district,
)
from app.agents.semantic.metrics import METRIC_REGISTRY

SCOPE: tuple[str, ...] = ("district", "street", "grid_id")

_CITY_WIDE_CUES: tuple[str, ...] = ("全市", "上海市", "上海", "全上海")
_TOPIC_RESET_PREFIXES: tuple[str, ...] = ("新话题", "重新开始", "另一个问题", "换个话题")
_DEICTIC_FOLLOWUP_CUES: tuple[str, ...] = (
    "这里", "那里", "改看", "换成", "改成", "再看", "只看", "换个", "换到",
    "该街道", "这个街道", "原街道", "该网格", "这个网格", "该区", "这个区",
    "同时段", "同日", "此时", "它们", "这些", "原窗口", "这个窗口", "该窗口", "同一窗口",
)
_WHOLE_DAY_CURVE_CUES: tuple[str, ...] = ("一天", "全天", "变化", "走势", "波动", "曲线", "趋势", "分时")
_OPEN_SQL_CUES: tuple[str, ...] = (
    "建成年份", "建设年份", "年份", "build_year", "运营商", "operator", "充电站", "站点",
    "station_id", "设备条数", "设备数", "pile_id", "v2g", "v2g_capable", "单桩功率",
    "平均功率", "rated_power_kw", "total_power_kw", "换电站", "光伏", "pv_gen_kw",
)

_LATEST_RE = re.compile(r"最新|实时|当前|现在|此刻|眼下|刚刚|刚结束|已完成|刚过去|最近.*(?:窗口|时段)")
_SAME_RE = re.compile(
    r"同期|同一?时段|同一?时间|同时段|同时|前[0-9一二两三四五六七八九十]+\s*[天日]|"
    r"过去[0-9一二两三四五六七八九十]+\s*[天日]|前几天|昨天|昨日|比前|较前|相对前|"
    r"历史.*(?:差|变化|相比|偏差|对比)"
)
_COMPARE_REQUEST_RE = re.compile(
    r"同期|同一?时段|同一?时间|同时段|前[0-9一二两三四五六七八九十]+\s*[天日]|"
    r"过去[0-9一二两三四五六七八九十]+\s*[天日]|前几天|比前|较前|相对前|共同网格|共同样本|"
    r"同一批网格|相同网格|交集|都有(?:有效)?(?:记录|数据)|排除.*缺测|剔除.*缺测|排除.*缺失|"
    r"可比网格|固定样本|同一套网格|六天都|6\s*天都|历史.*(?:差|变化|相比|偏差|对比)"
)
_COMMON_GRID_RE = re.compile(
    r"共同网格|共同样本|同一批网格|同一套网格|相同网格|交集|都有(?:有效)?(?:记录|数据)|"
    r"排除.*缺测|剔除.*缺测|排除.*缺失|可比网格|固定样本|六天都|六天均|6\s*天都|6\s*天均"
)
_CONDITIONAL_RE = re.compile(
    r"如果|若是|若覆盖|覆盖不同|先按|先看|先别补查|先别查|别补查|别查|不要查|"
    r"再按.*(?:复算|计算|比较)|再复算|再比较|只按|只取|只看每日|只看汇总"
)
_FUTURE_RE = re.compile(r"下个|下一|未来|接下来|下[一1]?段|后[一二两三四1-4]|往后")
_RISK_RE = re.compile(r"风险|预警|过载|超载|超容|超标|超限|排队")
_FIXED_WINDOW_RE = re.compile(r"原窗口|这个窗口|该窗口|原时段|不更新|这次对比|刚才的|刚才那|同一窗口")
_REFER_RE = re.compile(r"这里|该街道|这个街道|这片|该区|这个区|那里|同一地点|该网格")
_REFRESH_RE = re.compile(r"刷新|重新取|更新到|再看最新")
_SOURCE_RE = re.compile(r"hive|mysql|hbase|实时|预测|realtime|forecast", re.IGNORECASE)
_EXPLICIT_SOURCE_RE = re.compile(r"\b(hive|mysql|hbase|realtime|forecast)\b|(?:用|使用|通过|走|查|看)\s*(hive|mysql|hbase)|实时|预测", re.IGNORECASE)
_SKIP_OR_DISCUSS_RE = re.compile(
    r"(?:别|不要|不用|无需|禁止|不再|不必)(?:再|去|调)?(?:查询?|取数|调数据|查库|调数据)"
    r"|先别查|别调数据|假设|改写|润色|答辩|举例|概括|讲讲|怎么回答|如何回答|建议怎么|"
    r"为什么不用|怎么理解|说说区别|严谨吗|意味着|等于需求|如果.*(?:复算|再查)"
)
_QUERYISH_RE = re.compile(r"多少|总量|最高|最低|排名|统计|查询|哪|几|是什么|\d{4}-\d{2}-\d{2}|怎么样|如何|同比|环比|对比|比较")
_REFERENCE_ONLY_RE = re.compile(r"前面提到|上一轮|上轮|刚才的|此前|你刚才|上面说|前面说")
_SPOKEN_NUM = "零一二三四五六七八九十"

_AFFIRMATIONS = frozenset({
    "需要", "要", "要的", "好的", "好吧", "好", "好呀", "好哒", "可以", "可以啊", "可以呀",
    "行", "行吧", "继续", "继续吧", "是的", "是", "对", "对的", "嗯", "嗯嗯", "确认", "同意",
    "开始", "执行", "需要继续", "需要请继续", "好的继续", "好的请继续", "麻烦继续", "请继续",
    "继续查询", "继续查", "就这样", "按这个", "按你说的", "按这个口径重算", "按这个重算",
    "没错", "没问题", "麻烦查一下", "查吧",
})
_REJECTIONS = frozenset({
    "不用", "不用了", "不需要", "不要", "不要了", "算了", "取消", "不查了", "不继续", "不看了",
    "拒绝", "别查了", "先不用", "先不查", "暂不", "不用查", "不需要了", "不必了",
})


def _clean_compact(message: str) -> str:
    return re.sub(r"\s+", "", message or "")


def _extract_number(text: str, pattern: str, default: int) -> int:
    match = re.search(pattern, text)
    if not match:
        return default
    raw = match.group(1)
    if raw.isdecimal():
        return int(raw)
    normalized = raw.replace("两", "二")
    if normalized in _SPOKEN_NUM:
        return _SPOKEN_NUM.index(normalized)
    return default


def _metric_cn_label(metric: str | None) -> str:
    if not metric:
        return "充电量"
    if metric in METRIC_REGISTRY:
        return METRIC_REGISTRY[metric].label
    return {
        "energy_kwh": "日充电量", "charge_load_kw": "充电负荷",
        "avg_charge_load_kw": "日均充电负荷", "load_ratio": "负载率",
        "pile_count": "充电桩数量", "piled_grid_count": "有桩网格数",
        "veh_count": "车流量", "charging_veh_count": "充电车辆数",
    }.get(metric, metric)


def scope_of(slots: dict[str, Any] | ExtractedSlots | None) -> dict[str, str]:
    if slots is None:
        return {}
    if isinstance(slots, ExtractedSlots):
        return {k: str(getattr(slots, k)) for k in SCOPE if getattr(slots, k, None)}
    return {k: str(slots[k]) for k in SCOPE if slots.get(k)}


def _slots_to_dict(s: ExtractedSlots) -> dict[str, Any]:
    return {
        "district": s.district, "street": s.street, "metric": s.metric, "slot": s.slot,
        "data_date": s.data_date, "threshold": s.threshold, "top_n": s.top_n,
        "grid_id": s.grid_id, "compare_districts": list(s.compare_districts),
        "date_out_of_range": s.date_out_of_range,
        "slot_window": list(s.slot_window) if s.slot_window else None,
        "time_explicit": s.time_explicit, "metric_ambiguous": s.metric_ambiguous,
        "street_candidates": list(s.street_candidates), "count_of": s.count_of, "op": s.op,
        "date_range": list(s.date_range) if s.date_range else None,
    }


def _format_threshold_text(threshold: float, metric: str | None, op: str | None) -> str:
    op_cn = {">": "超过", ">=": "不低于", "<": "低于", "<=": "不超过", "=": "等于"}.get(op or ">", "超过")
    if metric in ("load_ratio", "missing_rate") and threshold <= 1.0:
        val_txt = f"{threshold * 100.0:g}%"
    else:
        val_txt = f"{threshold:g}"
    return f"{_metric_cn_label(metric)}{op_cn} {val_txt}"


def _build_rewritten_question(
    *,
    scope: dict[str, str], data_date: str | None, slot: int | None, metric: str | None,
    intent: str | None, group_by: str | None, top_n: int | None, threshold: float | None,
    op: str | None, count_of: str | None, direction: str | None, original_message: str,
) -> str:
    loc = (
        f"网格 {scope['grid_id']}" if scope.get("grid_id")
        else (f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street")
              else (scope.get("district") or "全市"))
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
        return f"{date_part}{slot_part}{loc}的{_metric_cn_label(metric)}是多少？".strip()
    return original_message


def build_clarify_payload(
    reason_key: str, slots: dict[str, Any], *, street_candidates: list[str] | None = None,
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
            "options": [{"id": f"district:{d}", "label": d, "hint": f"限定在 {d} 内查询"} for d in cands[:5]],
            "allow_free_text": True,
        }
    if reason_key == "missing_district":
        return {
            "reason_key": "missing_district",
            "question": "您指的是哪一个行政区？",
            "reason": "上一轮结果包含多个行政区，请选择要继续查询的行政区。",
            "slot": "district",
            "options": [{"id": f"district:{d}", "label": d, "hint": f"查询 {d}"} for d in ("浦东新区", "杨浦区", "徐汇区", "闵行区")],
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
    if reason_key == "unsupported_scope":
        return {
            "reason_key": "unsupported_scope",
            "question": "该诊断模板目前仅支持全市范围，是否按全市查询？",
            "reason": "所给地区限定无法直接代入该诊断模板，未扩大范围执行。",
            "slot": "district",
            "options": [
                {"id": "citywide", "label": "按全市查询", "hint": "清空地区限定，按全市诊断"},
                {"id": "change", "label": "换一种限定", "hint": "改问该地区的普通指标"},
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
        "options": [{"id": f"compare:{d}", "label": d, "hint": f"与 {existing[0] if existing else '目标区'} 对比 {d}"} for d in suggestions],
        "allow_free_text": True,
    }


@dataclass
class QueryFrame:
    metric: str | None = None
    scope: dict[str, str] = field(default_factory=dict)
    data_date: str | None = None
    slot: int | None = None
    date_range: list[str] | None = None
    days: int = 5
    horizon: int = 1
    anchor_mode: str = "none"  # none | fixed | latest_window | date_range
    comparison: bool = False
    common_only: bool = False
    intent: str | None = None
    group_by: list[str] = field(default_factory=list)
    top_n: int | None = None
    direction: str | None = None
    threshold: float | None = None
    op: str | None = None
    count_of: str | None = None
    compare_districts: list[str] | None = None
    street_keys: list[list[str]] | None = None
    locked_entities: list[dict[str, str]] | None = None
    entities: list[dict[str, str]] | None = None
    source_constraint: str | None = None
    last_kind: str = "single"
    historical: bool = False
    risk: bool = False
    diagnostic_kind: str | None = None
    conditional: bool = False
    goal: str = ""
    plan_kind: str = "query"  # query | comparison | window_risk | diagnostic | slot_extremes

    def clone(self) -> "QueryFrame":
        return QueryFrame.from_dict(self.to_dict())

    def is_meaningful(self) -> bool:
        return bool(
            self.metric or self.scope or self.data_date or self.slot is not None
            or self.date_range or self.compare_districts or self.street_keys or self.entities
            or self.last_kind not in ("", "single")
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric, "scope": dict(self.scope), "data_date": self.data_date,
            "slot": self.slot, "date_range": list(self.date_range) if self.date_range else None,
            "days": self.days, "horizon": self.horizon, "anchor_mode": self.anchor_mode,
            "comparison": self.comparison, "common_only": self.common_only, "intent": self.intent,
            "group_by": list(self.group_by), "top_n": self.top_n, "direction": self.direction,
            "threshold": self.threshold, "op": self.op, "count_of": self.count_of,
            "compare_districts": list(self.compare_districts) if self.compare_districts else None,
            "street_keys": [list(x) for x in self.street_keys] if self.street_keys else None,
            "locked_entities": list(self.locked_entities) if self.locked_entities else None,
            "entities": list(self.entities) if self.entities else None,
            "source_constraint": self.source_constraint, "last_kind": self.last_kind,
            "historical": self.historical, "risk": self.risk, "diagnostic_kind": self.diagnostic_kind,
            "conditional": self.conditional, "goal": self.goal, "plan_kind": self.plan_kind,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "QueryFrame":
        if not isinstance(raw, dict):
            return cls()
        frame = cls()
        frame.metric = raw.get("metric") if isinstance(raw.get("metric"), str) else None
        scope = raw.get("scope") if isinstance(raw.get("scope"), dict) else {}
        frame.scope = {k: str(v) for k, v in scope.items() if k in SCOPE and v}
        frame.data_date = raw.get("data_date") if isinstance(raw.get("data_date"), str) else None
        frame.slot = raw.get("slot") if isinstance(raw.get("slot"), int) else None
        dr = raw.get("date_range")
        frame.date_range = [str(x)[:10] for x in dr[:2]] if isinstance(dr, (list, tuple)) and len(dr) == 2 else None
        try:
            frame.days = int(raw.get("days") or 5)
        except (TypeError, ValueError):
            frame.days = 5
        try:
            frame.horizon = int(raw.get("horizon") or 1)
        except (TypeError, ValueError):
            frame.horizon = 1
        frame.anchor_mode = str(raw.get("anchor_mode") or "none")
        frame.comparison = bool(raw.get("comparison"))
        frame.common_only = bool(raw.get("common_only"))
        frame.intent = raw.get("intent") if isinstance(raw.get("intent"), str) else None
        group = raw.get("group_by")
        if isinstance(group, list):
            frame.group_by = [str(x) for x in group if x]
        elif isinstance(group, str) and group:
            frame.group_by = [group]
        frame.top_n = raw.get("top_n") if isinstance(raw.get("top_n"), int) else None
        frame.direction = raw.get("direction") if isinstance(raw.get("direction"), str) else None
        frame.threshold = raw.get("threshold") if isinstance(raw.get("threshold"), (int, float)) else None
        frame.op = raw.get("op") if isinstance(raw.get("op"), str) else None
        frame.count_of = raw.get("count_of") if isinstance(raw.get("count_of"), str) else None
        frame.compare_districts = list(raw["compare_districts"]) if isinstance(raw.get("compare_districts"), list) else None
        frame.street_keys = [list(x) for x in raw["street_keys"]] if isinstance(raw.get("street_keys"), list) else None
        frame.locked_entities = list(raw["locked_entities"]) if isinstance(raw.get("locked_entities"), list) else None
        frame.entities = list(raw["entities"]) if isinstance(raw.get("entities"), list) else None
        frame.source_constraint = raw.get("source_constraint") if isinstance(raw.get("source_constraint"), str) else None
        frame.last_kind = str(raw.get("last_kind") or "single")
        frame.historical = bool(raw.get("historical"))
        frame.risk = bool(raw.get("risk"))
        frame.diagnostic_kind = raw.get("diagnostic_kind") if isinstance(raw.get("diagnostic_kind"), str) else None
        frame.conditional = bool(raw.get("conditional"))
        frame.goal = str(raw.get("goal") or "")
        frame.plan_kind = str(raw.get("plan_kind") or "query")
        return frame

    def to_active_state(self) -> dict[str, Any]:
        out: dict[str, Any] = {**self.scope}
        out.update({
            "data_date": self.data_date,
            "slot": self.slot,
            "metric": self.metric,
            "intent": self.intent,
            "group_by": self.group_by[-1] if self.group_by else None,
            "top_n": self.top_n,
            "threshold": self.threshold,
            "op": self.op,
            "count_of": self.count_of,
            "direction": self.direction,
            "last_kind": self.last_kind,
            "compare_districts": self.compare_districts,
            "historical": self.historical,
            "days": self.days,
            "horizon": self.horizon,
            "anchor_mode": self.anchor_mode,
            "comparison": self.comparison,
            "common_only": self.common_only,
            "risk": self.risk,
            "date_range": self.date_range,
            "frame": self.to_dict(),
        })
        if self.locked_entities:
            out["locked_entities"] = list(self.locked_entities)
        if self.street_keys:
            out["street_keys"] = [list(x) for x in self.street_keys]
        if self.entities:
            out["entities"] = list(self.entities)
        return out


@dataclass
class PendingOffer:
    kind: str  # common_grid_recompute | query
    frame: QueryFrame
    turn_id: str = ""
    prompt: str = ""
    options: list[str] = field(default_factory=lambda: ["confirm", "reject"])

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "frame": self.frame.to_dict(), "turn_id": self.turn_id,
            "prompt": self.prompt, "options": list(self.options),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "PendingOffer | None":
        if not isinstance(raw, dict) or not raw.get("kind"):
            return None
        return cls(
            kind=str(raw["kind"]), frame=QueryFrame.from_dict(raw.get("frame")),
            turn_id=str(raw.get("turn_id") or ""), prompt=str(raw.get("prompt") or ""),
            options=[str(x) for x in raw.get("options") or ["confirm", "reject"]],
        )


@dataclass
class ConversationFrame:
    query: QueryFrame = field(default_factory=QueryFrame)
    pending_offer: PendingOffer | None = None

    @classmethod
    def from_active_state(cls, active: dict[str, Any] | None) -> "ConversationFrame":
        raw = active if isinstance(active, dict) else {}
        pending = PendingOffer.from_dict(raw.get("pending_offer"))
        if isinstance(raw.get("frame"), dict) and raw["frame"]:
            frame = QueryFrame.from_dict(raw["frame"])
            # Top-level legacy fields win when present (data_reference / tests may update them).
            for key in ("metric", "data_date", "slot", "intent", "top_n", "direction",
                        "threshold", "op", "count_of", "last_kind"):
                if key in raw and raw[key] is not None:
                    setattr(frame, key, raw[key])
            group = raw.get("group_by")
            if group:
                frame.group_by = [group] if isinstance(group, str) else list(group)
            for key in SCOPE:
                if raw.get(key):
                    frame.scope[key] = str(raw[key])
            if raw.get("historical") is not None:
                frame.historical = bool(raw.get("historical"))
            if isinstance(raw.get("compare_districts"), list):
                frame.compare_districts = raw["compare_districts"]
            if isinstance(raw.get("street_keys"), list):
                frame.street_keys = raw["street_keys"]
            if isinstance(raw.get("locked_entities"), list):
                frame.locked_entities = raw["locked_entities"]
            if isinstance(raw.get("entities"), list):
                frame.entities = raw["entities"]
            if isinstance(raw.get("date_range"), list):
                frame.date_range = raw["date_range"]
            if raw.get("anchor_mode"):
                frame.anchor_mode = str(raw["anchor_mode"])
            if "comparison" in raw:
                frame.comparison = bool(raw["comparison"])
            if "common_only" in raw:
                frame.common_only = bool(raw["common_only"])
            if "risk" in raw:
                frame.risk = bool(raw["risk"])
            return cls(query=frame, pending_offer=pending)

        frame = QueryFrame()
        if not isinstance(active, dict) or not active:
            return cls(query=frame)
        frame.scope = {k: str(active[k]) for k in SCOPE if active.get(k)}
        frame.metric = active.get("metric") if isinstance(active.get("metric"), str) else None
        frame.data_date = active.get("data_date") if isinstance(active.get("data_date"), str) else None
        frame.slot = active.get("slot") if isinstance(active.get("slot"), int) else None
        frame.date_range = list(active["date_range"]) if isinstance(active.get("date_range"), list) else None
        try:
            frame.days = int(active.get("days") or 5)
        except (TypeError, ValueError):
            frame.days = 5
        try:
            frame.horizon = int(active.get("horizon") or 1)
        except (TypeError, ValueError):
            frame.horizon = 1
        raw_intent = active.get("intent")
        if raw_intent == "rank":
            raw_intent = "ranking"
        frame.intent = str(raw_intent) if raw_intent else None
        group = active.get("group_by")
        if isinstance(group, list):
            frame.group_by = [str(x) for x in group if x]
        elif isinstance(group, str) and group:
            frame.group_by = [group]
        frame.top_n = active.get("top_n") if isinstance(active.get("top_n"), int) else None
        frame.direction = active.get("direction") if isinstance(active.get("direction"), str) else None
        frame.threshold = active.get("threshold") if isinstance(active.get("threshold"), (int, float)) else None
        frame.op = active.get("op") if isinstance(active.get("op"), str) else None
        frame.count_of = active.get("count_of") if isinstance(active.get("count_of"), str) else None
        frame.compare_districts = list(active["compare_districts"]) if isinstance(active.get("compare_districts"), list) else None
        frame.street_keys = [list(x) for x in active["street_keys"]] if isinstance(active.get("street_keys"), list) else None
        frame.locked_entities = list(active["locked_entities"]) if isinstance(active.get("locked_entities"), list) else None
        frame.entities = list(active["entities"]) if isinstance(active.get("entities"), list) else None
        frame.last_kind = str(active.get("last_kind") or "single")
        frame.historical = bool(active.get("historical"))
        frame.comparison = bool(active.get("comparison")) or frame.last_kind in ("period_compare", "window_combo")
        frame.common_only = bool(active.get("common_only"))
        frame.risk = bool(active.get("risk")) or frame.last_kind in ("forecast_risk", "window_combo")
        if active.get("anchor_mode"):
            frame.anchor_mode = str(active["anchor_mode"])
        elif frame.historical and frame.slot is not None:
            frame.anchor_mode = "fixed"
        elif frame.last_kind in ("period_compare", "window_combo", "current"):
            frame.anchor_mode = "latest_window"
        elif frame.date_range:
            frame.anchor_mode = "date_range"
        if not frame.plan_kind or frame.plan_kind == "query":
            if frame.last_kind in ("fault_window", "data_quality", "supply_gap"):
                frame.plan_kind = "diagnostic"
            elif frame.last_kind in ("period_compare", "window_combo", "current"):
                frame.plan_kind = "comparison" if frame.comparison else "window_risk"
        return cls(query=frame, pending_offer=pending)

    def to_active_state(self) -> dict[str, Any]:
        active = self.query.to_active_state()
        active["pending_offer"] = self.pending_offer.to_dict() if self.pending_offer is not None else None
        return active


@dataclass
class ResolvedTurn:
    kind: str  # affinity | rejection | scope_patch | comparison | window_risk | diagnostic | slot_extremes | query | direct | clarify
    frame: QueryFrame
    deterministic: bool = False
    requires_query: bool = False
    plan: dict[str, Any] | None = None
    direct_intent: str = ""
    direct_reply: str = ""
    clarify: dict[str, Any] | None = None
    intent_tag: str = ""
    pending_offer: PendingOffer | None = None
    flags: dict[str, Any] = field(default_factory=dict)


def _strip_markdown_noise(text: str) -> str:
    return re.sub(r"[\s，,。.!！?？~～、;；:：]+", "", text or "")


def parse_flags(message: str) -> dict[str, Any]:
    compact = _clean_compact(message)
    return {
        "compact": compact,
        "latest": bool(_LATEST_RE.search(compact)),
        "same": bool(_SAME_RE.search(compact)),
        "compare_request": bool(_COMPARE_REQUEST_RE.search(compact)),
        "common": bool(_COMMON_GRID_RE.search(compact)),
        "conditional": bool(_CONDITIONAL_RE.search(compact)),
        "future": bool(_FUTURE_RE.search(compact)),
        "risk": bool(_RISK_RE.search(compact)),
        "fixed_window": bool(_FIXED_WINDOW_RE.search(compact)),
        "refer": bool(_REFER_RE.search(compact)),
        "refresh": bool(_REFRESH_RE.search(compact)),
        "skip_or_discuss": bool(_SKIP_OR_DISCUSS_RE.search(compact)),
        "reference_only": bool(_REFERENCE_ONLY_RE.search(compact)),
        "explicit_source": (
            (m.group(1) or "realtime") if (m := re.search(r"\b(hive|mysql|hbase|realtime|forecast)\b", compact, re.I))
            else ("realtime" if "实时" in compact else ("forecast" if "预测" in compact else None))
        ),
    }


def _scope_from_token(token: str, slots: ExtractedSlots, street_cache: Any = None) -> dict[str, str] | None:
    raw = token.strip()
    if not raw:
        return None
    if raw in ("全市", "上海市", "上海", "全上海", "全部"):
        return {}
    if raw in ("该区", "这个区"):
        return None
    grid_match = re.fullmatch(r"(\d+_\d+)(?:网格|格)?", raw)
    if grid_match:
        return {"grid_id": grid_match.group(1)}
    if raw.endswith("网格"):
        candidate = raw[:-2]
        if re.fullmatch(r"\d+_\d+", candidate):
            return {"grid_id": candidate}
    district = normalize_district(raw)
    if district in SHANGHAI_DISTRICTS:
        return {"district": district}
    # street token
    street = raw
    for suffix in ("街道",):
        pass
    if raw in STATIC_STREET_TO_DISTRICT or raw.endswith(("街道", "镇")):
        # Prefer lexicon extraction for canonical district pairing.
        extracted = extract_slots(raw, street_cache=street_cache)
        if extracted.street:
            scope = {"street": extracted.street}
            if extracted.district:
                scope["district"] = extracted.district
            elif raw in STATIC_STREET_TO_DISTRICT:
                scope["district"] = STATIC_STREET_TO_DISTRICT[raw]
            return scope
    return None


def parse_scope_only(message: str, slots: ExtractedSlots, active_frame: QueryFrame, street_cache: Any = None) -> dict[str, str] | None:
    """Return new scope when the entire turn is a scope patch such as '那浦东新区呢'."""
    compact = _strip_markdown_noise(message)
    if not compact or len(compact) > 24:
        return None
    # Explicit extra requirements mean this is not a pure scope switch.
    if (slots.metric or slots.data_date or slots.slot is not None or slots.top_n is not None
            or slots.threshold is not None or slots.date_range or slots.count_of
            or slots.compare_districts):
        return None
    work = compact
    changed = True
    while changed and work:
        changed = False
        for prefix in ("那如果", "那么", "那", "如果", "要是", "换成", "换到", "改看", "改成", "改查",
                       "再看", "看看", "看下", "只看", "只查", "麻烦"):
            if work.startswith(prefix) and len(work) > len(prefix):
                work = work[len(prefix):]
                changed = True
        for suffix in ("的情况", "怎么样", "如何", "呢", "那边", "那里", "吧", "的"):
            if work.endswith(suffix) and len(work) > len(suffix):
                work = work[:-len(suffix)]
                changed = True
    if not work:
        return None
    if work in ("该区", "这个区"):
        return {"district": active_frame.scope["district"]} if active_frame.scope.get("district") else None
    if work.endswith("网格"):
        work = work[:-2] or work
    if work.endswith("的") and len(work) > 1:
        work = work[:-1]
    return _scope_from_token(work, slots, street_cache)


def _scope_from_message(compact: str, cur_scope: dict[str, str], active_frame: QueryFrame, *,
                        explicit_slot_scope: dict[str, str], common: bool, fixed: bool,
                        refer: bool, had_prior_window: bool, recent: bool, future: bool) -> dict[str, str]:
    if "全市" in compact or re.search(r"不限定|清空范围", compact):
        return {}
    if explicit_slot_scope:
        return dict(explicit_slot_scope)
    if re.search(r"该区|这个区", compact):
        if active_frame.scope.get("district"):
            return {"district": active_frame.scope["district"]}
        return {}
    if common or fixed or refer or had_prior_window or (
        not explicit_slot_scope and active_frame.scope.get("street") and (recent or future)
    ):
        return dict(active_frame.scope)
    return {}


def _metric_for_comparison(message: str, slots: ExtractedSlots, active_frame: QueryFrame, *, common: bool, fixed: bool) -> str:
    compact = _clean_compact(message)
    metric = slots.metric if not slots.metric_ambiguous else None
    if metric:
        return metric
    if "charge_load" in compact.lower() or "充电负荷" in compact or "负荷" in compact:
        return "charge_load_kw"
    if "充电量" in compact or "电量" in compact:
        return "energy_kwh"
    if "充电车" in compact:
        return "charging_veh_count"
    if "车流" in compact or "车辆" in compact:
        return "veh_count"
    if "负载率" in compact:
        return "load_ratio"
    if common or fixed:
        return active_frame.metric or "charge_load_kw"
    if "负荷" in compact:
        return "charge_load_kw"
    return active_frame.metric or "charge_load_kw"


def _find_reusable_evidence(
    evidence_index: list[dict[str, Any]] | None, *, kind: str,
    scope: dict[str, Any] | None = None, window: dict[str, Any] | None = None,
    metric: str | None = None, days: int | None = None,
) -> dict[str, Any] | None:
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
            if src in ("hive", "mysql") and cov.get("days") is not None and "observed_by_day" in cov:
                if days is None or int(cov["days"]) == days + 1:
                    return item
        elif kind == "details":
            if (src in ("hive", "mysql") and cov.get("days") is not None and "observed_by_day" not in cov
                    and ("details" in tid or "明细" in qtxt)):
                if days is None or int(cov["days"]) == days + 1:
                    return item
    return None


find_reusable_evidence = _find_reusable_evidence


def _default_date(ctx: dict[str, Any] | None) -> str:
    ctx_norm = ctx if isinstance(ctx, dict) else {}
    return str(ctx_norm.get("date") or ctx_norm.get("data_date") or VALID_DATE_MAX)[:10]


def _yesterday_boundary(prev_d: str) -> dict[str, Any] | None:
    if prev_d < VALID_DATE_MIN:
        return {
            "action": "direct", "direct_intent": "boundary", "tasks": [],
            "direct_reply": f"{prev_d} 超出覆盖范围（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}）。",
            "intent_tag": "边界护栏",
        }
    return None


# ---------------------------------------------------------------------------
# Plan compilation
# ---------------------------------------------------------------------------

def _compile_comparison(frame: QueryFrame, message: str, context: dict[str, Any] | None,
                        evidence_index: list[dict[str, Any]], *, common: bool, recent: bool,
                        future: bool, risk: bool, explicit_hive: bool) -> dict[str, Any]:
    compact = _clean_compact(message)
    scope = frame.scope
    metric = frame.metric or "charge_load_kw"
    days = frame.days
    horizon = frame.horizon
    source_auto = "hive" if explicit_hive else "auto"
    loc_name = scope.get("grid_id") or (
        f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street")
        else (scope.get("district") or "全市")
    )
    mlabel = _metric_cn_label(metric)
    tasks: list[dict[str, Any]] = []
    fixed_branch = frame.historical or (frame.anchor_mode == "fixed")
    can_reuse = (frame.historical or common or (not recent and not (scope != frame.scope))) and not _REFRESH_RE.search(compact)
    reused_latest = (
        _find_reusable_evidence(evidence_index, kind="latest", scope=scope, metric=metric)
        if can_reuse and not frame.historical else None
    )
    if reused_latest is None and can_reuse and risk and not frame.comparison and not frame.historical:
        reused_latest = _find_reusable_evidence(evidence_index, kind="latest", scope=scope)
    reused_history = (
        _find_reusable_evidence(
            evidence_index, kind="history", scope=scope,
            window=(reused_latest.get("window") if reused_latest else None), metric=metric, days=days,
        ) if can_reuse else None
    )

    if fixed_branch:
        anchor_date = str(
            frame.data_date
            or (reused_history.get("window", {}).get("date") if reused_history else None)
            or _default_date(context)
        )[:10]
        anchor_slot = frame.slot if frame.slot is not None else (
            reused_history.get("window", {}).get("slot") if reused_history else None
        )
        if not anchor_slot:
            return {"action": "clarify", "clarify": build_clarify_payload("missing_lookup_scope", {
                **scope, "metric": metric,
            }), "tasks": [], "intent_tag": "待澄清"}
        win_ref = {"date": anchor_date, "slot": int(anchor_slot), "timezone": "Asia/Shanghai"}
        hist: dict[str, Any] = {
            "task_id": "B", "role": "query", "title": "查询目标日与历史同期",
            "question": f"查询 {loc_name} {anchor_date} 第 {anchor_slot} 时段及前 {days} 天同期 {mlabel}",
            "source_hint": source_auto, "goal": "history", "evidence_key": "history",
            "window_ref": win_ref,
            "extra_params": {
                "scope": scope, "days": days, "metric": metric,
                **({"require_hive": True} if explicit_hive else {}),
            },
        }
        if reused_history and reused_history.get("window", {}).get("date") == anchor_date and reused_history.get("window", {}).get("slot") == int(anchor_slot):
            hist["reuse_evidence_id"] = reused_history["evidence_id"]
        tasks.append(hist)
        details_id = "G" if frame.common_only else "details"
        if frame.common_only:
            cached = _find_reusable_evidence(
                evidence_index, kind="details", scope=scope, window=win_ref, metric=metric, days=days,
            ) if reused_history else None
            det: dict[str, Any] = {
                "task_id": "G", "role": "query", "goal": "details", "depends_on": ["B"],
                "title": "读取同期明细", "source_hint": source_auto,
                "question": f"读取{loc_name}前{days}天和目标日同期的网格{mlabel}明细",
                "extra_params": {"scope": scope, "days": days, "metric": metric, "details_only": True},
            }
            if cached:
                det["reuse_evidence_id"] = cached["evidence_id"]
            tasks.append(det)
        d_task: dict[str, Any] = {
            "task_id": "D", "role": "analysis",
            "title": "共同网格对比" if frame.common_only else "同期对比",
            "operator_id": "period_compare",
            "params": {"common_only": frame.common_only, "days": days, "metric": metric},
            "depends_on": ["B", details_id] if frame.common_only else ["B"],
            "output_id": "comparison",
        }
        tasks.append(d_task)
        next_frame = frame.clone()
        next_frame.metric = metric
        next_frame.data_date = anchor_date
        next_frame.slot = int(anchor_slot)
        next_frame.days = days
        next_frame.horizon = horizon
        next_frame.historical = True
        next_frame.comparison = True
        next_frame.last_kind = "period_compare"
        next_frame.anchor_mode = "fixed"
        next_frame.plan_kind = "comparison"
        next_frame.scope = dict(scope)
        return {
            "action": "execute", "tasks": tasks, "active_state": next_frame.to_active_state(),
            "intent_tag": "历史同期对比", "intent_tag_short": "历史同期对比",
        }

    # Latest completed-window flow
    latest_extra: dict[str, Any] = {"scope": scope, "metric": metric}
    if frame.data_date and frame.anchor_mode != "date_range":
        latest_extra["date"] = frame.data_date
    if frame.slot is not None and recent:
        latest_extra["slot"] = int(frame.slot)
    latest_task: dict[str, Any] = {
        "task_id": "A", "role": "query", "title": "确认已完成窗口",
        "question": f"读取 {loc_name} 最新已完成实时窗口的 {mlabel}",
        "source_hint": "realtime", "goal": "latest", "evidence_key": "latest",
        "extra_params": latest_extra,
    }
    if reused_latest:
        latest_task["reuse_evidence_id"] = reused_latest["evidence_id"]
    tasks.append(latest_task)
    if frame.comparison:
        hist_task: dict[str, Any] = {
            "task_id": "B", "role": "query", "title": "查询目标日与历史同期",
            "question": f"查询 {loc_name} 目标窗口及前 {days} 天同期 {mlabel}",
            "source_hint": source_auto, "goal": "history", "evidence_key": "history",
            "depends_on": ["A"],
            "extra_params": {"scope": scope, "days": days, "metric": metric},
        }
        if reused_history:
            hist_task["reuse_evidence_id"] = reused_history["evidence_id"]
        tasks.append(hist_task)
    if risk:
        tasks.append({
            "task_id": "C", "role": "query", "title": "读取目标时段的预测批次",
            "question": f"查询 {loc_name} 未来 {horizon} 个时段的已发布预测与过载排队阈值",
            "source_hint": "forecast", "goal": "forecast", "evidence_key": "forecast",
            "depends_on": ["A"],
            "extra_params": {"scope": scope, "horizon": horizon, "query": "published"},
        })
    if frame.comparison and frame.common_only:
        details = _find_reusable_evidence(
            evidence_index, kind="details", scope=scope,
            window=reused_history["window"] if reused_history else None, metric=metric, days=days,
        ) if reused_history else None
        det = {
            "task_id": "G", "role": "query", "goal": "details", "depends_on": ["A"],
            "title": "读取同期明细", "source_hint": source_auto,
            "question": f"读取{loc_name}前{days}天和目标日同期的网格{mlabel}明细",
            "extra_params": {"scope": scope, "days": days, "metric": metric, "details_only": True},
        }
        if details:
            det["reuse_evidence_id"] = details["evidence_id"]
        tasks.append(det)
    if frame.comparison:
        tasks.append({
            "task_id": "D", "role": "analysis",
            "title": "共同网格对比" if frame.common_only else "同期对比",
            "operator_id": "period_compare",
            "params": {"common_only": frame.common_only, "days": days, "metric": metric},
            "depends_on": ["A", "B", "G"] if frame.common_only else ["A", "B"],
            "output_id": "comparison",
        })
    if risk:
        risk_params: dict[str, Any] = {}
        if "排队" in compact and "过载" not in compact and "风险" not in compact:
            risk_params["queue_enabled"] = True
        tasks.append({
            "task_id": "E", "role": "analysis", "title": "预测风险",
            "operator_id": "forecast_risk", "params": risk_params,
            "depends_on": ["A", "C"], "output_id": "risk", "playbook": "realtime_risk",
        })
    if not frame.comparison and not risk:
        tasks.append({
            "task_id": "W", "role": "analysis", "title": "已完成窗口",
            "operator_id": "multi_compare", "params": {"mode": "current", "metric": metric},
            "depends_on": ["A"], "output_id": "current",
        })
    last_kind = (
        "window_combo" if frame.comparison and risk
        else ("period_compare" if frame.comparison else ("forecast_risk" if risk else "current"))
    )
    next_frame = frame.clone()
    next_frame.metric = metric
    next_frame.days = days
    next_frame.horizon = horizon
    next_frame.historical = False
    next_frame.last_kind = last_kind
    next_frame.anchor_mode = "latest_window"
    next_frame.scope = dict(scope)
    next_frame.plan_kind = "window_risk" if risk else ("comparison" if frame.comparison else "query")
    next_frame.risk = risk
    return {
        "action": "execute", "tasks": tasks, "active_state": next_frame.to_active_state(),
        "intent_tag": "跨源协同分析",
    }


def _compile_diagnostic(frame: QueryFrame, context: dict[str, Any] | None) -> dict[str, Any] | None:
    kind = frame.diagnostic_kind
    target_date = str(frame.data_date or _default_date(context))[:10]
    district = frame.scope.get("district")
    scope = dict(frame.scope)
    if kind == "fault_window":
        if scope:
            return {
                "action": "clarify",
                "clarify": build_clarify_payload("unsupported_scope", {**scope}),
                "active_state": frame.to_active_state(),
                "tasks": [],
                "intent_tag": "待澄清",
            }
        try:
            target_dt = dt_date.fromisoformat(target_date)
            base_end = min(target_dt - timedelta(days=1), dt_date.fromisoformat(VALID_DATE_MAX)).isoformat()
            base_start = max(target_dt - timedelta(days=5), dt_date.fromisoformat(VALID_DATE_MIN)).isoformat()
        except ValueError:
            base_start, base_end = "2026-09-02", "2026-09-06"
        tasks = [
            {"task_id": "Q1", "role": "query", "title": f"读取 {target_date} 全市 96 时段实际负荷",
             "question": f"查询 {target_date} 全市 96 时段充电负荷曲线", "source_hint": "mysql",
             "goal": "fault_actual", "evidence_key": "actual", "extra_params": {"date": target_date}},
            {"task_id": "Q2", "role": "query", "title": f"读取 {base_start[5:]}~{base_end[5:]} 同时段均值基线",
             "question": f"计算 {base_start} 至 {base_end} 同时段负荷均值基线", "source_hint": "mysql",
             "goal": "fault_baseline", "evidence_key": "baseline",
             "extra_params": {"baseline_start": base_start, "baseline_end": base_end}},
            {"task_id": "Q3", "role": "query", "title": "统计 slot 69-80 故障窗口缺测数",
             "question": f"统计 {target_date} slot 69-80 网侧缺测数", "source_hint": "mysql",
             "goal": "fault_slots", "evidence_key": "slots", "extra_params": {"date": target_date}},
            {"task_id": "Q4", "role": "query", "title": "统计故障窗口各区偏差与缺测",
             "question": f"统计 {target_date} slot 69-80 各行政区偏差与缺测数", "source_hint": "mysql",
             "goal": "fault_districts", "evidence_key": "districts", "extra_params": {"date": target_date}},
            {"task_id": "A1", "role": "analysis", "title": "负荷异常与故障窗口诊断",
             "operator_id": "fault_missing",
             "params": {"fault_slot_from": 69, "fault_slot_to": 80, "full_grid_count": 28110},
             "depends_on": ["Q3"], "optional_depends_on": ["Q1", "Q2", "Q4"],
             "output_id": "main", "playbook": "fault_window"},
        ]
        out = QueryFrame(data_date=target_date, metric="charge_load_kw", last_kind="fault_window",
                         plan_kind="diagnostic", diagnostic_kind="fault_window")
        return {"action": "execute", "tasks": tasks, "active_state": out.to_active_state(),
                "intent_tag": "故障窗口诊断"}
    if kind == "data_quality":
        if scope:
            return {
                "action": "clarify",
                "clarify": build_clarify_payload("unsupported_scope", {**scope}),
                "active_state": frame.to_active_state(),
                "tasks": [],
                "intent_tag": "待澄清",
            }
        tasks = [
            {"task_id": "Q1", "role": "query", "title": f"读取 {target_date} 缺测质量口径汇总",
             "question": f"查询 {target_date} ads_quality 缺测率指标及分子分母", "source_hint": "mysql",
             "goal": "quality_summary", "evidence_key": "quality", "extra_params": {"date": target_date}},
            {"task_id": "Q2", "role": "query", "title": f"统计 {target_date} 96 时段缺测分布",
             "question": f"统计 {target_date} 分时段网侧缺测分布", "source_hint": "mysql",
             "goal": "slot_missing", "evidence_key": "slots", "extra_params": {"date": target_date}},
            {"task_id": "Q3", "role": "query", "title": f"统计 {target_date} 各区网侧缺测排名",
             "question": f"统计 {target_date} 各行政区网侧缺测排名", "source_hint": "mysql",
             "goal": "district_missing", "evidence_key": "districts", "extra_params": {"date": target_date}},
            {"task_id": "Q4", "role": "query", "title": "核对全量桩与正常桩容量双口径",
             "question": "按桩状态统计全量与正常桩额定容量双口径", "source_hint": "mysql",
             "goal": "dual_capacity", "evidence_key": "capacity", "extra_params": {"date": target_date}},
            {"task_id": "A1", "role": "analysis", "title": "缺测与数据质量诊断",
             "operator_id": "fault_missing",
             "params": {"fault_slot_from": 69, "fault_slot_to": 80, "full_grid_count": 28110},
             "depends_on": ["Q2"], "optional_depends_on": ["Q1", "Q3", "Q4"],
             "output_id": "main", "playbook": "data_quality"},
        ]
        out = QueryFrame(data_date=target_date, metric="missing_rate", last_kind="data_quality",
                         plan_kind="diagnostic", diagnostic_kind="data_quality")
        return {"action": "execute", "tasks": tasks, "active_state": out.to_active_state(),
                "intent_tag": "缺测质量诊断"}
    if kind == "supply_gap":
        top_n = frame.top_n or 10
        tasks = [
            {"task_id": "Q1", "role": "query", "title": f"查询 {target_date} 供需缺口 Top {top_n} 网格",
             "question": f"查询 {target_date} {district or '全市'}供需缺口排名前 {top_n} 的网格",
             "source_hint": "mysql", "goal": "gap_top", "evidence_key": "gap",
             "extra_params": {"date": target_date, "scope": scope, "top_n": top_n}},
            {"task_id": "Q2", "role": "query", "title": "统计各行政区高缺口网格数量",
             "question": f"统计 {target_date} 各行政区高缺口网格数量与平均得分",
             "source_hint": "mysql", "goal": "gap_districts", "evidence_key": "districts",
             "extra_params": {"date": target_date}},
            {"task_id": "Q3", "role": "query", "title": "筛选有桩闲置候选网格",
             "question": f"筛选 {target_date} 有桩且低负载率的空闲桩候选网格",
             "source_hint": "mysql", "goal": "gap_idle", "evidence_key": "idle",
             "extra_params": {"date": target_date}},
            {"task_id": "A1", "role": "analysis", "title": "供需缺口与扩容选址",
             "operator_id": "supply_gap", "params": {"high_gap_threshold": 60.0, "top_n": top_n},
             "depends_on": ["Q1"], "optional_depends_on": ["Q2", "Q3"],
             "output_id": "main", "playbook": "supply_gap"},
        ]
        out = QueryFrame(data_date=target_date, metric="gap_score", scope=scope,
                         last_kind="supply_gap", plan_kind="diagnostic", diagnostic_kind="supply_gap")
        return {"action": "execute", "tasks": tasks, "active_state": out.to_active_state(),
                "intent_tag": "供需缺口诊断"}
    return None


def _compile_slot_extremes(frame: QueryFrame, message: str, context: dict[str, Any] | None) -> dict[str, Any] | None:
    q = (message or "").strip()
    metric = frame.metric
    if not metric or not any(k in q for k in ("时段", "时刻")):
        return None
    has_hi = any(k in q for k in ("最高", "最大", "峰值", "峰时段", "峰时", "峰谷", "高峰"))
    has_lo = any(k in q for k in ("最低", "最小", "谷值", "谷时段", "谷时", "峰谷", "低谷"))
    has_total = any(k in q for k in ("总量", "合计", "总计", "总共", "一共"))
    if not ((has_hi and has_lo) or (has_total and (has_hi or has_lo))):
        return None
    if frame.threshold is not None or frame.slot is not None:
        return None
    date = str(frame.data_date or _default_date(context))[:10]
    if isinstance(frame.date_range, list) and len(frame.date_range) == 2:
        start, end = str(frame.date_range[0])[:10], str(frame.date_range[1])[:10]
        date_spec: dict[str, Any] = {"date_range": [start, end]}
        date_txt = f"{start} 至 {end} "
    else:
        date_spec = {"date": date}
        date_txt = f"{date} "
    scope = dict(frame.scope)
    if frame.compare_districts:
        return None
    scope_name = scope.get("grid_id") or (
        f"{scope.get('district', '')}{scope.get('street', '')}" if scope.get("street")
        else (scope.get("district") or "全市")
    )
    metric_cn = _metric_cn_label(metric)
    base_spec: dict[str, Any] = {"metric": metric, **date_spec, **scope}
    tasks: list[dict[str, Any]] = []
    if has_total or not (has_hi and has_lo):
        tasks.append({
            "task_id": "Q1", "role": "query", "title": f"{scope_name}{metric_cn}总量",
            "question": f"{date_txt}{scope_name}{metric_cn}总量是多少？",
            "query_spec": {**base_spec, "intent": "aggregate"},
        })
    idx = len(tasks) + 1
    if has_hi:
        tasks.append({
            "task_id": f"Q{idx}", "role": "query", "title": f"{scope_name}{metric_cn}最高时段",
            "question": f"{date_txt}{scope_name}{metric_cn}最高的时段是哪个？",
            "query_spec": {**base_spec, "intent": "ranking", "group_by": ["slot"], "direction": "DESC", "top_n": 1},
        })
        idx += 1
    if has_lo:
        tasks.append({
            "task_id": f"Q{idx}", "role": "query", "title": f"{scope_name}{metric_cn}最低时段",
            "question": f"{date_txt}{scope_name}{metric_cn}最低的时段是哪个？",
            "query_spec": {**base_spec, "intent": "ranking", "group_by": ["slot"], "direction": "ASC", "top_n": 1},
        })
    if not tasks:
        return None
    out = QueryFrame(metric=metric, scope=scope, data_date=date,
                     date_range=frame.date_range, last_kind="single", plan_kind="slot_extremes")
    return {"action": "execute", "tasks": tasks, "active_state": out.to_active_state(),
            "intent_tag": "总量与极值时段的拆分查询"}


def _compile_generic(frame: QueryFrame, message: str, context: dict[str, Any] | None,
                     *, followup: bool, original_q: str,
                     metric_explicit: bool = False, date_explicit: bool = False) -> dict[str, Any]:
    q = message
    scope = frame.scope
    metric = frame.metric
    data_date = frame.data_date or _default_date(context)
    slot = frame.slot
    group_by = frame.group_by
    intent = frame.intent
    top_n = frame.top_n
    direction = frame.direction
    threshold = frame.threshold
    op = frame.op
    count_of = frame.count_of
    street_keys = frame.street_keys
    locked_entities = frame.locked_entities
    compare_districts = frame.compare_districts

    if followup and not street_keys:
        if metric is not None and re.search(r"该区|这个区", _clean_compact(q)):
            query_question = re.sub(r"该区|这个区", scope.get("district", ""), q)
            if data_date and not frame.data_date and metric not in ("pile_count", "piled_grid_count"):
                query_question = f"{data_date} {query_question}"
        else:
            query_question = _build_rewritten_question(
                scope=scope, data_date=data_date, slot=slot, metric=metric, intent=intent,
                group_by=group_by[-1] if group_by else None, top_n=top_n,
                threshold=threshold, op=op, count_of=count_of,
                direction=direction or "DESC", original_message=q,
            )
    elif street_keys:
        query_question = f"{data_date} 指定街道的{_metric_cn_label(metric)}"
    else:
        query_question = q
        is_date_rank = any(k in q for k in ("哪天", "哪一天", "每天", "分日"))
        is_static_asset = (
            metric in ("pile_count", "piled_grid_count", "grid_count")
            and not date_explicit and frame.slot is None and frame.threshold is None
            and not any(cue.lower() in q.lower() for cue in _OPEN_SQL_CUES)
        )
        ctx_explicit_date = bool(context and (context.get("date") or context.get("data_date")))
        if ctx_explicit_date and not date_explicit and not is_date_rank and not is_static_asset and not any(cue.lower() in q.lower() for cue in _OPEN_SQL_CUES):
            if not re.search(r"昨日|昨天", q):
                query_question = f"{data_date} {q}"

    extra_params: dict[str, Any] = {}
    if scope:
        extra_params["scope"] = dict(scope)
    if street_keys:
        extra_params["street_keys"] = street_keys
    if data_date and (followup or re.search(r"昨日|昨天", _clean_compact(q)) or street_keys):
        extra_params["date"] = data_date
    if metric and (followup or street_keys):
        extra_params["metric"] = metric
    if slot is not None and followup:
        extra_params["slot"] = slot

    if followup and locked_entities and compare_districts and not street_keys:
        query_question = f"{data_date} {'和'.join(compare_districts)}的{_metric_cn_label(metric)}对比"
        extra_params.pop("scope", None)
    if followup and group_by and group_by[-1] in ("street", "district") and not street_keys:
        changed = re.search(r"改成前([一二三四五六七八九十0-9]+)", _clean_compact(q))
        if changed:
            n = _extract_number(_clean_compact(q), r"改成前([一二三四五六七八九十0-9]+)", top_n or 5)
            if top_n is not None:
                query_question = query_question.replace(f"前 {top_n}", f"前 {n}")
            else:
                query_question = f"{data_date} {scope.get('district') or ''}{_metric_cn_label(metric)}排名前 {n} 的街道"
            top_n = n

    active_last_kind = frame.last_kind
    if (followup and active_last_kind == "curve" and scope.get("street")
            and not metric_explicit and slot is None):
        query_question = f"{data_date} {scope['street']} 全天充电负荷曲线"
        extra_params["metric"] = "charge_load_kw"

    source_hint = "auto"
    goal = frame.goal or ""
    q_low = query_question.casefold()
    source_explicit = frame.source_constraint
    if source_explicit and source_explicit in ("hive", "mysql", "hbase"):
        source_hint = source_explicit
    if any(k in q_low for k in ("预测", "回测", "wape", "mae", "rmse", "误差带", "预警", "过载", "排队")):
        source_hint = "forecast"
    elif any(k in q_low for k in ("实时", "断流", "实时告警")):
        source_hint = "realtime"
    elif (
        scope.get("street") and scope.get("district") and slot is None
        and "hive" not in q_low
        and any(k in q_low for k in ("全天", "曲线", "点查", "hbase", "96"))
    ):
        source_hint = "hbase" if "hbase" in q_low else "auto"
        goal = "curve"
    elif scope.get("grid_id") and slot is None and any(k in q_low for k in ("快照", "最新", "点查", "hbase")):
        source_hint = "hbase" if "hbase" in q_low else "auto"
        goal = "grid_latest"

    inferred_intent = intent
    inferred_group_by = list(group_by)
    if not inferred_intent:
        if threshold is not None:
            inferred_intent = "filter"
        elif top_n is not None or any(k in q for k in ("最多", "最高", "最大", "最低", "最少", "排名", "排行", "前", "top", "哪天", "哪一天")):
            inferred_intent = "ranking"
            if any(k in q for k in ("哪天", "哪一天")):
                inferred_group_by = ["date"]
            elif any(k in q for k in ("街道", "车道", "街镇")) or (scope.get("district") and not any(k in q for k in ("各区", "哪些区", "哪个区", "个区"))):
                inferred_group_by = ["street"]
            elif any(k in q for k in ("网格",)):
                inferred_group_by = ["grid_id"]
            elif any(k in q for k in ("时段", "时刻")):
                inferred_group_by = ["slot"]
            else:
                inferred_group_by = ["district"]
        else:
            inferred_intent = "aggregate"

    next_frame = frame.clone()
    next_frame.metric = metric
    next_frame.scope = dict(scope)
    next_frame.data_date = data_date
    next_frame.slot = slot
    next_frame.intent = inferred_intent
    next_frame.group_by = inferred_group_by
    next_frame.top_n = top_n
    next_frame.direction = direction or "DESC"
    next_frame.threshold = threshold
    next_frame.op = op
    next_frame.count_of = count_of
    next_frame.compare_districts = compare_districts
    next_frame.street_keys = street_keys
    next_frame.locked_entities = locked_entities
    next_frame.last_kind = "curve" if goal == "curve" else ("grid_latest" if goal == "grid_latest" else "single")
    next_frame.plan_kind = "query"
    next_frame.goal = goal
    next_frame.source_constraint = None

    task = {
        "task_id": "Q1", "role": "query", "title": "数据查询",
        "question": query_question, "source_hint": source_hint, "goal": goal,
        "extra_params": extra_params, "output_id": "main",
    }
    return {
        "action": "execute", "tasks": [task], "active_state": next_frame.to_active_state(),
        "intent_tag": "语义/工具查询",
    }


def _diagnostic_kind(message: str) -> str | None:
    q = message or ""
    if (
        any(k in q for k in ("为何异常", "为什么异常", "异常原因"))
        or ("故障窗口" in q and any(k in q for k in ("负荷", "异常", "诊断", "原因", "对比", "基线")))
        or (("傍晚" in q or "晚高峰" in q) and any(k in q for k in ("异常", "骤降", "偏低", "原因", "故障", "为何", "为什么")))
        or ("负荷" in q and "异常" in q and "最新" not in q)
    ):
        return "fault_window"
    if (
        any(k in q for k in ("缺测情况", "数据质量", "三种缺测", "容量双口径", "双口径差异"))
        or (("缺测" in q or "缺失" in q) and any(k in q for k in ("如何", "情况", "诊断", "分布", "审计"))
            and "对比" not in q and "同期" not in q and "共同" not in q)
    ):
        return "data_quality"
    if (
        any(k in q for k in ("最该扩容", "扩容选址", "哪里扩容", "扩容", "建桩"))
        or ("供需缺口" in q and any(k in q for k in ("哪里", "选址", "分析", "诊断", "闲置", "推荐", "排名", "前")))
        or ("缺口" in q and any(k in q for k in ("哪里", "最缺", "闲置", "扩容")))
    ):
        return "supply_gap"
    return None


# ---------------------------------------------------------------------------
# Follow-up resolution
# ---------------------------------------------------------------------------

def _merge_scope_slot(cur: dict[str, Any]) -> dict[str, str]:
    return {k: str(cur[k]) for k in SCOPE if cur.get(k)}


def resolve_turn(
    message: str,
    memory: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    *,
    street_cache: Any = None,
) -> ResolvedTurn:
    mem = memory if isinstance(memory, dict) else {}
    conv = ConversationFrame.from_active_state(mem.get("active_state"))
    active = conv.query
    evidence_index = list(mem.get("evidence_index") or [])
    ctx_norm = context if isinstance(context, dict) else {}
    q = (message or "").strip()
    compact_clean = _strip_markdown_noise(q)
    flags = parse_flags(q)

    # 1. Structured pending offer confirmation / rejection.
    if compact_clean and len(compact_clean) <= 20:
        if compact_clean in _REJECTIONS:
            new_offer_prompt = "好的，已取消，不查询数据。"
            return ResolvedTurn(
                kind="rejection", frame=active.clone(), deterministic=True,
                direct_intent="clarify", direct_reply=new_offer_prompt,
                intent_tag="取消待确认动作", pending_offer=None,
                plan={"action": "direct", "direct_intent": "clarify", "direct_reply": new_offer_prompt,
                      "concept_topic": None, "follow_ups": [], "clarify": None, "tasks": [],
                      "active_state": {**active.to_active_state(), "pending_offer": None},
                      "intent_tag": "取消待确认动作"},
            )
        if compact_clean in _AFFIRMATIONS:
            offer = conv.pending_offer
            if offer is not None:
                if offer.kind == "common_grid_recompute":
                    frame = offer.frame.clone()
                    # Ensure the recompute uses the exact fixed anchor stored in the offer.
                    frame.comparison = True
                    frame.common_only = True
                    frame.historical = True
                    frame.anchor_mode = "fixed"
                    frame.plan_kind = "comparison"
                    if not frame.data_date or frame.slot is None:
                        base = active.clone()
                        frame.data_date = frame.data_date or base.data_date
                        frame.slot = frame.slot if frame.slot is not None else base.slot
                        frame.scope = frame.scope or base.scope
                        frame.metric = frame.metric or base.metric
                        frame.days = frame.days or base.days
                    plan = _compile_comparison(
                        frame, q, context, evidence_index, common=True, recent=False,
                        future=False, risk=False, explicit_hive=False,
                    )
                    return ResolvedTurn(
                        kind="affinity", frame=frame, deterministic=True, requires_query=True,
                        plan=plan, intent_tag="共同网格重算", pending_offer=None,
                    )
                if offer.kind == "query":
                    frame = offer.frame.clone()
                    offer_question = _build_rewritten_question(
                        scope=frame.scope, data_date=frame.data_date, slot=frame.slot,
                        metric=frame.metric, intent=frame.intent,
                        group_by=frame.group_by[-1] if frame.group_by else None,
                        top_n=frame.top_n, threshold=frame.threshold, op=frame.op,
                        count_of=frame.count_of, direction=frame.direction or "DESC",
                        original_message="",
                    )
                    plan = compile_frame_plan(
                        frame, message=offer_question, context=context,
                        evidence_index=evidence_index, active_frame=active,
                        followup=True, original_q=offer_question,
                    )
                    return ResolvedTurn(
                        kind="affinity", frame=frame, deterministic=True, requires_query=True,
                        plan=plan, intent_tag="确认上一轮查询", pending_offer=None,
                    )
            reply = "请直接说明要继续查询的对象、指标和范围，我再按该条件查询。"
            cleared = {**active.to_active_state(), "pending_offer": None}
            return ResolvedTurn(
                kind="affinity", frame=active.clone(), deterministic=True, requires_query=False,
                plan={"action": "direct", "direct_intent": "clarify", "direct_reply": reply,
                      "concept_topic": None, "follow_ups": [], "clarify": None, "tasks": [],
                      "active_state": cleared, "intent_tag": "待补充条件"},
                direct_reply=reply, direct_intent="clarify", intent_tag="待补充条件",
            )

    # 2. Pure scope patch on the previous verified frame.
    slots = extract_slots(q, street_cache=street_cache)
    cur = _slots_to_dict(slots)
    cur_scope = _merge_scope_slot(cur)
    if active.is_meaningful():
        patched_scope = parse_scope_only(q, slots, active, street_cache)
        if patched_scope is not None:
            frame = active.clone()
            frame.scope = dict(patched_scope)
            if not frame.scope:
                frame.locked_entities = None
                frame.street_keys = None
                frame.entities = None
                frame.compare_districts = None
            elif "district" in patched_scope:
                # Switching district releases street/grid unless explicitly included.
                if "street" not in patched_scope and "grid_id" not in patched_scope:
                    frame.locked_entities = None
                    frame.street_keys = None
                frame.entities = None
            elif "street" in patched_scope or "grid_id" in patched_scope:
                frame.locked_entities = None
                frame.street_keys = None
                frame.entities = None
            if frame.comparison or frame.last_kind in ("period_compare", "window_combo"):
                # Preserve comparison semantics; compile will decide fixed vs latest.
                frame.comparison = True
                if frame.risk:
                    # A scope switch keeps the comparison, not the old forecast-risk side branch.
                    frame.risk = False
                    frame.last_kind = "period_compare"
                    frame.plan_kind = "comparison"
                if frame.anchor_mode not in ("fixed", "latest_window"):
                    frame.anchor_mode = "fixed" if frame.historical else "latest_window"
                plan = compile_frame_plan(frame, message=q, context=context,
                                          evidence_index=evidence_index, active_frame=active)
            else:
                plan = compile_frame_plan(frame, message=q, context=context,
                                          evidence_index=evidence_index, active_frame=active,
                                          followup=True, original_q=q)
            out_state = plan.get("active_state") if isinstance(plan, dict) else None
            return ResolvedTurn(
                kind="scope_patch", frame=frame, deterministic=True, requires_query=True,
                plan=plan, intent_tag=str((plan or {}).get("intent_tag") or "范围切换"),
            )

    explicit_reset = q.lstrip().startswith(_TOPIC_RESET_PREFIXES)
    if explicit_reset:
        active = QueryFrame()
        conv = ConversationFrame(query=active)
    has_active = active.is_meaningful()

    # 3. Diagnostics / compound slot extremes (compiled deterministically).
    diag_kind = _diagnostic_kind(q)
    if diag_kind:
        frame = QueryFrame(
            metric=str(cur.get("metric") or "charge_load_kw"),
            scope=cur_scope,
            data_date=str(cur.get("data_date") or _default_date(ctx_norm))[:10],
            slot=cur.get("slot"),
            top_n=cur.get("top_n"),
            last_kind={"fault_window": "fault_window", "data_quality": "data_quality",
                       "supply_gap": "supply_gap"}[diag_kind],
            plan_kind="diagnostic", diagnostic_kind=diag_kind,
        )
        if diag_kind == "supply_gap" and cur_scope:
            frame.scope = cur_scope
            if "街道" in q and cur.get("street"):
                frame.scope = {"district": cur.get("district")} if cur.get("district") else {}
        plan = compile_frame_plan(frame, message=q, context=ctx_norm, evidence_index=evidence_index)
        return ResolvedTurn(
            kind="diagnostic", frame=frame, deterministic=False, requires_query=True,
            plan=plan, intent_tag=str((plan or {}).get("intent_tag") or "诊断"),
        )

    # Slot extremes: total + highest/lowest slot within one turn.
    if cur.get("metric") and any(k in q for k in ("时段", "时刻")):
        has_hi = any(k in q for k in ("最高", "最大", "峰值", "峰时段", "峰时", "峰谷", "高峰"))
        has_lo = any(k in q for k in ("最低", "最小", "谷值", "谷时段", "谷时", "峰谷", "低谷"))
        has_total = any(k in q for k in ("总量", "合计", "总计", "总共", "一共"))
        if ((has_hi and has_lo) or (has_total and (has_hi or has_lo))) and cur.get("threshold") is None and cur.get("slot") is None and not cur.get("slot_window"):
            frame = QueryFrame(
                metric=str(cur.get("metric")), scope=cur_scope,
                data_date=str(cur.get("data_date") or _default_date(ctx_norm))[:10],
                date_range=cur.get("date_range"), compare_districts=cur.get("compare_districts"),
                plan_kind="slot_extremes",
            )
            plan = _compile_slot_extremes(frame, q, ctx_norm)
            if plan:
                return ResolvedTurn(
                    kind="slot_extremes", frame=frame, deterministic=False, requires_query=True,
                    plan=plan, intent_tag=plan.get("intent_tag", ""),
                )

    # 4. Window / period comparison / forecast-risk frames.
    recent = flags["latest"]
    future = flags["future"]
    risk = flags["risk"]
    common_request = flags["common"] and not flags["conditional"]
    conditional = flags["conditional"]
    fixed_window = flags["fixed_window"]
    refer = flags["refer"]
    refresh = flags["refresh"]
    same = flags["same"]
    had_prior_window = active.last_kind in ("period_compare", "forecast_risk", "window_combo", "current")
    historical = bool(same and slots.slot is not None and not recent and not future)
    want_compare = bool(common_request or (flags["compare_request"] and (recent or fixed_window or future or historical)))
    want_risk = bool(risk and (recent or future or fixed_window))
    # Explicit dated+slotted realtime queries are normal typed queries, not "latest window" requests.
    explicit_dated_slot_realtime = (
        slots.data_date is not None and slots.slot is not None
        and not re.search(r"最新|刚结束|刚过去|已完成|窗口|此刻|眼下", flags["compact"])
    )
    want_current = bool(
        recent and not (want_compare or want_risk) and not explicit_dated_slot_realtime
        and not any(k in flags["compact"].lower() for k in ("快照", "hbase", "全天", "曲线", "预测", "告警", "规则"))
        and (
            "窗口" in flags["compact"]
            or re.search(r"刚结束|刚过去|已完成|刚刚|此刻|眼下", flags["compact"])
            or ("负荷" in flags["compact"] and any(k in flags["compact"] for k in ("最新", "当前", "现在")))
            or (slots.slot is None and slots.data_date is None)
        )
    )
    if not want_compare and not want_risk and not want_current and flags["compare_request"] and common_request:
        want_compare = True
    # Explicit dated + slotted forecast-only request stays a single forecast query.
    if (want_risk and not want_compare and not recent and not fixed_window
            and not historical and (slots.slot is not None or not (future or had_prior_window))):
        want_risk = False

    if want_compare or want_risk or want_current:
        scope = _scope_from_message(
            flags["compact"], cur_scope, active, explicit_slot_scope=cur_scope,
            common=common_request, fixed=fixed_window, refer=refer,
            had_prior_window=had_prior_window, recent=recent, future=future,
        )
        if "该区" in flags["compact"] or "这个区" in flags["compact"]:
            if not active.scope.get("district") and not cur_scope.get("district"):
                return ResolvedTurn(
                    kind="clarify", frame=active.clone(), deterministic=True,
                    clarify=build_clarify_payload("missing_district", cur),
                    plan={"action": "clarify", "clarify": build_clarify_payload("missing_district", cur),
                          "active_state": active.to_active_state(), "tasks": [], "intent_tag": "待澄清"},
                    intent_tag="待澄清",
                )
            if active.scope.get("district"):
                scope = {"district": active.scope["district"]}
        if "街道" in flags["compact"] and not scope.get("street") and not re.search(r"该街道|这个街道|原街道|同一街道|哪些街道|哪个街道|各街道", flags["compact"]):
            payload = build_clarify_payload("missing_lookup_scope", cur)
            return ResolvedTurn(kind="clarify", frame=active.clone(), deterministic=True, clarify=payload,
                                plan={"action": "clarify", "clarify": payload,
                                      "active_state": active.to_active_state(), "tasks": [], "intent_tag": "待澄清"},
                                intent_tag="待澄清")
        if refer and not scope:
            payload = build_clarify_payload("missing_lookup_scope", cur)
            return ResolvedTurn(kind="clarify", frame=active.clone(), deterministic=True, clarify=payload,
                                plan={"action": "clarify", "clarify": payload,
                                      "active_state": active.to_active_state(), "tasks": [], "intent_tag": "待澄清"},
                                intent_tag="待澄清")
        metric = _metric_for_comparison(q, slots, active, common=common_request, fixed=fixed_window)
        if common_request and metric == "missing_rate":
            # "排除缺测影响" refers to the sample filter, not the missing_rate metric.
            cleaned = _clean_compact(q).replace("缺测", "").replace("缺失", "")
            metric = None
            if "充电量" in cleaned or "电量" in cleaned:
                metric = "energy_kwh"
            elif "充电车" in cleaned:
                metric = "charging_veh_count"
            elif "车流" in cleaned or "车辆" in cleaned:
                metric = "veh_count"
            elif "负载率" in cleaned:
                metric = "load_ratio"
            else:
                metric = active.metric or "charge_load_kw"
        prior_days = int(active.days or 5) if active.days else 5
        days = _extract_number(flags["compact"], r"(?:前|近|过去|往前)([0-9]+|[一二两三四五六七八九十]+)\s*[天日]", prior_days)
        if re.search(r"昨天|昨日|前一天", flags["compact"]) and same:
            days = 1
        if not 1 <= days <= 6:
            reply = f"历史同期对比仅支持前 1 至 6 天，请求的 {days} 天超出支持范围。"
            return ResolvedTurn(
                kind="direct", frame=active.clone(), deterministic=True, direct_intent="boundary",
                direct_reply=reply,
                plan={"action": "direct", "direct_intent": "boundary", "direct_reply": reply,
                      "follow_ups": ["长海路街道最新负荷比前五天同期怎样？"],
                      "active_state": active.to_active_state(), "tasks": [], "intent_tag": "边界护栏"},
                intent_tag="边界护栏",
            )
        horizon = _extract_number(flags["compact"], r"(?:未来|接下来|往后|后|下)([0-9]+|[一二两三四五六七八九十]+)个?(?:时段|窗|段)", 1)
        if re.search(r"下(个|一|段|1)(?!.*(?:四|4|三|3|两|二|2))", flags["compact"]):
            horizon = 1
        if "一小时" in flags["compact"] or "1小时" in flags["compact"]:
            horizon = 4
        if not 1 <= horizon <= 4:
            reply = f"未来风险预判仅支持未来 1 至 4 个时段，请求的 {horizon} 段超出支持范围。"
            return ResolvedTurn(
                kind="direct", frame=active.clone(), deterministic=True, direct_intent="boundary",
                direct_reply=reply,
                plan={"action": "direct", "direct_intent": "boundary", "direct_reply": reply,
                      "follow_ups": ["同一窗口往后四个时段有过载风险吗？"],
                      "active_state": active.to_active_state(), "tasks": [], "intent_tag": "边界护栏"},
                intent_tag="边界护栏",
            )
        if common_request:
            req_count = _extract_number(flags["compact"], r"([0-9]+|[一二两三四五六七八九十]+)\s*天都", days + 1)
            if req_count != days + 1:
                reply = f"原窗口包含 {days + 1} 天，不能直接按 {req_count} 天共同样本复算。请先指定新的对比天数。"
                return ResolvedTurn(
                    kind="direct", frame=active.clone(), deterministic=True, direct_intent="boundary",
                    direct_reply=reply,
                    plan={"action": "direct", "direct_intent": "boundary", "direct_reply": reply,
                          "follow_ups": [f"只比较这 {days + 1} 天都有记录的网格呢？"],
                          "active_state": active.to_active_state(), "tasks": [], "intent_tag": "边界护栏"},
                    intent_tag="边界护栏",
                )
        inherited_compare = bool(common_request and not recent and not historical and active.comparison)
        if inherited_compare and active.historical:
            historical = True
        if (common_request and not recent and not historical
                and not active.comparison and not active.historical):
            reply = "当前会话没有可复用的同范围同期对比窗口，请先查询最新完整窗口与历史同期。"
            return ResolvedTurn(
                kind="direct", frame=active.clone(), deterministic=True, direct_intent="boundary",
                direct_reply=reply,
                plan={"action": "direct", "direct_intent": "boundary", "direct_reply": reply,
                      "follow_ups": ["长海路街道最新负荷比前五天同期怎样？"],
                      "active_state": active.to_active_state(), "tasks": [], "intent_tag": "边界护栏"},
                intent_tag="边界护栏",
            )
        anchor_mode = "latest_window"
        if historical or (flags["compare_request"] and slots.data_date is not None and slots.slot is not None and not recent and not future and not flags["common"]):
            anchor_mode = "fixed"
            historical = True
        if anchor_mode == "fixed":
            frame_date = str(slots.data_date or active.data_date or _default_date(ctx_norm))[:10]
        else:
            frame_date = str(slots.data_date)[:10] if slots.data_date else None
        frame_slot = slots.slot if slots.slot is not None else (
            active.slot if (anchor_mode == "fixed" or inherited_compare) and active.slot is not None else None
        )
        frame = QueryFrame(
            metric=metric, scope=scope,
            data_date=frame_date,
            slot=frame_slot,
            days=days, horizon=horizon, anchor_mode=anchor_mode, comparison=want_compare,
            common_only=common_request, historical=historical,
            last_kind=("fault_window" if False else ("period_compare" if want_compare else "single")),
            risk=want_risk, conditional=conditional,
            plan_kind="comparison" if want_compare else ("window_risk" if want_risk else "query"),
        )
        explicit_hive = "hive" in flags["compact"].lower()
        if want_compare or want_risk or want_current:
            plan = _compile_comparison(
                frame, q, ctx_norm, evidence_index, common=common_request,
                recent=recent, future=future, risk=want_risk, explicit_hive=explicit_hive,
            )
        latest_context_compare = bool(
            recent and want_compare and not common_request and not flags["conditional"]
            and (active.historical or active.last_kind in ("period_compare", "window_combo"))
        )
        simple_deterministic = bool(
            not conditional and not want_risk and (
                (historical and want_compare)
                or latest_context_compare
            )
        )
        requires = True
        return ResolvedTurn(
            kind=("comparison" if want_compare else ("window_risk" if want_risk else "window")),
            frame=frame, deterministic=simple_deterministic, requires_query=requires,
            plan=plan, intent_tag=str(plan.get("intent_tag") or "跨源协同分析"), flags=flags,
        )

    # 5. Generic fresh / follow-up query frame.
    if flags["skip_or_discuss"]:
        # Let the model handle discussion / explicit no-query replies when available.
        return ResolvedTurn(
            kind="direct", frame=QueryFrame(scope=cur_scope, data_date=cur.get("data_date"),
                                            metric=cur.get("metric"), slot=cur.get("slot")),
            deterministic=False, requires_query=False, flags=flags,
        )

    has_active = active.is_meaningful()
    is_clear_scope = bool(re.search(r"清空范围|不限定范围|看全部", compact_clean))
    is_locked_pronoun = bool(re.search(r"它们|这些街道|这几个街道", compact_clean))
    rerank = bool(re.search(r"重新排|重排|重新取榜", compact_clean))
    has_deictic = bool(
        rerank or re.search(r"换成|改成|改看|回到刚才", compact_clean)
        or any(cue in q for cue in _DEICTIC_FOLLOWUP_CUES)
        or q.rstrip().rstrip("？?！!。.,， ").endswith("呢")
    )
    is_open_sql = any(cue.lower() in q.lower() for cue in _OPEN_SQL_CUES)
    is_city_switch_only = any(c in q for c in _CITY_WIDE_CUES) and (
        q.rstrip().endswith("呢") or len(compact_clean) <= 6
    ) and not cur.get("metric")
    is_fresh_city_topic = any(c in q for c in _CITY_WIDE_CUES) and not is_city_switch_only
    is_fresh_multi_compare = len(cur.get("compare_districts") or []) >= 2
    is_fresh_self_contained = (
        is_fresh_city_topic or is_fresh_multi_compare or is_open_sql
        or (bool(cur.get("district")) and bool(cur.get("metric")) and not has_deictic)
        or (bool(cur.get("street")) and (bool(cur.get("metric")) or any(k in q for k in _WHOLE_DAY_CURVE_CUES)))
        or (bool(cur.get("grid_id")) and not has_deictic)
    )
    is_followup = False
    if has_active and not explicit_reset and not is_fresh_self_contained:
        if is_clear_scope or is_locked_pronoun or is_city_switch_only or has_deictic:
            is_followup = True
        elif (
            not cur.get("district") and not cur.get("street") and not cur.get("grid_id")
            and cur.get("top_n") is None
            and not any(k in q for k in ("哪天", "哪一天", "哪个区", "哪些区", "多少根", "有多少"))
            and (cur.get("slot") is not None or cur.get("data_date") is not None)
        ):
            is_followup = True

    if re.search(r"该区|这个区", compact_clean) and not cur.get("district") and has_active:
        if not active.scope.get("district"):
            payload = build_clarify_payload("missing_district", cur)
            return ResolvedTurn(kind="clarify", frame=active.clone(), deterministic=False,
                                requires_query=False, clarify=payload,
                                plan={"action": "clarify", "clarify": payload,
                                      "active_state": active.to_active_state(), "tasks": [], "intent_tag": "待澄清"},
                                intent_tag="待澄清")

    merged_scope: dict[str, str] = {}
    default_date = _default_date(ctx_norm)
    merged_date: str | None = cur.get("data_date")
    merged_slot: int | None = cur.get("slot")
    merged_metric: str | None = cur.get("metric")
    merged_intent: str | None = None
    merged_group_by: list[str] = []
    merged_top_n: int | None = cur.get("top_n")
    merged_threshold: float | None = cur.get("threshold")
    merged_op: str | None = cur.get("op")
    merged_count_of: str | None = cur.get("count_of")
    merged_direction: str | None = "ASC" if any(k in q for k in ("最低", "最少", "最小", "谷值")) else "DESC"
    street_keys_param: list[list[str]] | None = None
    locked_entities: list[dict[str, str]] | None = None
    compare_districts_param = cur.get("compare_districts") or None

    if is_followup:
        if not merged_date and re.search(r"昨天|昨日|前一天", compact_clean):
            base_d = str(active.data_date or default_date)
            try:
                prev_d = (dt_date.fromisoformat(base_d) - timedelta(days=1)).isoformat()
                boundary = _yesterday_boundary(prev_d)
                if boundary:
                    return ResolvedTurn(kind="direct", frame=active.clone(), deterministic=False,
                                        requires_query=False, direct_intent="boundary",
                                        direct_reply=boundary["direct_reply"], plan=boundary,
                                        intent_tag="边界护栏")
                merged_date = prev_d
            except ValueError:
                pass
        if not merged_date:
            merged_date = active.data_date or default_date
        if is_clear_scope or is_city_switch_only:
            merged_scope = {}
        elif re.search(r"该区|这个区", compact_clean) and active.scope.get("district"):
            merged_scope = {"district": str(active.scope["district"])}
        elif cur.get("district"):
            merged_scope = {"district": str(cur["district"])}
            if cur.get("street"):
                merged_scope["street"] = str(cur["street"])
            if cur.get("grid_id"):
                merged_scope["grid_id"] = str(cur["grid_id"])
        elif cur.get("street"):
            merged_scope = cur_scope
        elif cur.get("grid_id"):
            merged_scope = {"grid_id": str(cur["grid_id"])}
        else:
            merged_scope = dict(active.scope)
        prior_entities = None if rerank else (active.locked_entities or (active.entities if is_locked_pronoun else None))
        if not is_clear_scope and not cur.get("district") and not cur.get("street") and prior_entities:
            valid_streets = [
                [str(e["district"]), str(e["street"])]
                for e in prior_entities if isinstance(e, dict) and e.get("district") and e.get("street")
            ]
            if valid_streets and (is_locked_pronoun or bool(active.locked_entities)):
                street_keys_param = valid_streets
                locked_entities = [{"district": p[0], "street": p[1]} for p in valid_streets]
                merged_scope = {}
        if merged_metric is None:
            merged_metric = active.metric
            merged_intent = active.intent
            merged_group_by = list(active.group_by)
            if merged_top_n is None:
                merged_top_n = active.top_n
            if merged_threshold is None:
                merged_threshold = active.threshold
                merged_op = active.op
                merged_count_of = active.count_of
            if active.direction:
                merged_direction = active.direction
            if cur.get("slot") is not None and (
                merged_metric in (None, "energy_kwh", "avg_charge_load_kw") or merged_intent == "ranking"
            ):
                merged_metric = "charge_load_kw"
                merged_intent = "time"
                merged_group_by = []
                merged_top_n = None
        else:
            merged_group_by = list(cur.get("group_by") or []) if isinstance(cur.get("group_by"), list) else []
        if merged_slot is None and cur.get("metric") is None and not re.search(r"日均|每日|全天|前|最高|最多|该区", compact_clean):
            merged_slot = active.slot
        if re.search(r"该区", compact_clean) and cur.get("slot") is None:
            merged_slot = None
        if is_locked_pronoun and active.compare_districts:
            compare_districts_param = list(active.compare_districts)
    else:
        merged_scope = dict(cur_scope)
        if not merged_date and re.search(r"昨天|昨日", compact_clean):
            try:
                prev_d = (dt_date.fromisoformat(default_date) - timedelta(days=1)).isoformat()
                boundary = _yesterday_boundary(prev_d)
                if boundary:
                    return ResolvedTurn(kind="direct", frame=QueryFrame(), deterministic=False,
                                        requires_query=False, direct_intent="boundary",
                                        direct_reply=boundary["direct_reply"], plan=boundary,
                                        intent_tag="边界护栏")
                merged_date = prev_d
            except ValueError:
                pass
        if not merged_date:
            merged_date = default_date
        merged_group_by = list(cur.get("group_by") or []) if isinstance(cur.get("group_by"), list) else []

    # Ambiguity / lookup clarifications (same contract as legacy planner).
    if len(cur.get("street_candidates") or []) > 1 and not merged_scope.get("district"):
        payload = build_clarify_payload("duplicate_street", {**cur, **merged_scope},
                                        street_candidates=cur.get("street_candidates"))
        active_state = QueryFrame(scope=merged_scope, data_date=merged_date).to_active_state()
        active_state["original_message"] = q
        return ResolvedTurn(
            kind="clarify", frame=QueryFrame(scope=merged_scope, data_date=merged_date),
            deterministic=False, requires_query=False, clarify=payload,
            plan={"action": "clarify", "direct_intent": "", "direct_reply": "", "concept_topic": None,
                  "follow_ups": [], "clarify": payload, "tasks": [], "active_state": active_state,
                  "intent_tag": "待澄清"},
            intent_tag="待澄清",
        )
    ambiguous_load = bool(cur.get("metric_ambiguous")) and not is_open_sql and merged_slot is None and not is_followup
    if ambiguous_load and not any(cue in q for cue in _WHOLE_DAY_CURVE_CUES):
        # Whole-day load curve is explicitly disambiguated in the generic builder below.
        payload = build_clarify_payload("ambiguous_load", {**cur, **merged_scope})
        active_state = QueryFrame(scope=merged_scope, data_date=merged_date).to_active_state()
        active_state["original_message"] = q
        return ResolvedTurn(
            kind="clarify", frame=QueryFrame(scope=merged_scope, data_date=merged_date),
            deterministic=False, requires_query=False, clarify=payload,
            plan={"action": "clarify", "direct_intent": "", "direct_reply": "", "concept_topic": None,
                  "follow_ups": [], "clarify": payload, "tasks": [], "active_state": active_state,
                  "intent_tag": "待澄清"},
            intent_tag="待澄清",
        )
    asks_grid_lookup = any(k in q for k in ("网格最新", "最新快照", "该网格", "这个网格", "点查"))
    asks_street_lookup = (
        "街道" in q and any(k in q for k in ("曲线", "点查", "负荷", "电量"))
        and not any(k in q for k in ("哪些街道", "哪个街道", "前", "最高", "最多", "排名", "排行"))
    )
    if (asks_grid_lookup and not merged_scope.get("grid_id")) or (
        asks_street_lookup and not merged_scope.get("street") and not merged_scope.get("grid_id")
    ):
        payload = build_clarify_payload("missing_lookup_scope", {**cur, **merged_scope})
        active_state = QueryFrame(scope=merged_scope, data_date=merged_date).to_active_state()
        active_state["original_message"] = q
        return ResolvedTurn(
            kind="clarify", frame=QueryFrame(scope=merged_scope, data_date=merged_date),
            deterministic=False, requires_query=False, clarify=payload,
            plan={"action": "clarify", "direct_intent": "", "direct_reply": "", "concept_topic": None,
                  "follow_ups": [], "clarify": payload, "tasks": [], "active_state": active_state,
                  "intent_tag": "待澄清"},
            intent_tag="待澄清",
        )
    has_compare_cue = any(cue in q for cue in ("对比", "比较", "相比"))
    compare_too_few = (
        has_compare_cue and len(cur.get("compare_districts") or []) < 2
        and not any(k in q.casefold() for k in ("差多少", "实时", "最新", "预测", "回测", "wape", "mae", "rmse", "同期", "前"))
    )
    if compare_too_few and not re.search(r"哪[天日]|哪一天", compact_clean):
        payload = build_clarify_payload("compare_too_few", {**cur, **merged_scope},
                                        compare_districts=cur.get("compare_districts"))
        active_state = QueryFrame(scope=merged_scope, data_date=merged_date).to_active_state()
        active_state["original_message"] = q
        return ResolvedTurn(
            kind="clarify", frame=QueryFrame(scope=merged_scope, data_date=merged_date),
            deterministic=False, requires_query=False, clarify=payload,
            plan={"action": "clarify", "direct_intent": "", "direct_reply": "", "concept_topic": None,
                  "follow_ups": [], "clarify": payload, "tasks": [], "active_state": active_state,
                  "intent_tag": "待澄清"},
            intent_tag="待澄清",
        )

    # Whole-day load curve disambiguation.
    if (
        "负荷" in q and any(k in q for k in _WHOLE_DAY_CURVE_CUES)
        and merged_slot is None and not cur.get("slot_window") and merged_metric in (None, "charge_load_kw")
    ):
        merged_metric = "charge_load_kw"
        cur["metric_ambiguous"] = False

    frame = QueryFrame(
        metric=merged_metric, scope=merged_scope, data_date=merged_date, slot=merged_slot,
        date_range=cur.get("date_range"), days=int(active.days or 5),
        intent=merged_intent, group_by=merged_group_by, top_n=merged_top_n,
        direction=merged_direction, threshold=merged_threshold, op=merged_op,
        count_of=merged_count_of, compare_districts=compare_districts_param,
        street_keys=street_keys_param, locked_entities=locked_entities,
        entities=None if not is_followup else active.entities,
        source_constraint=flags["explicit_source"],
        last_kind=active.last_kind if is_followup else "single",
    )
    plan = _compile_generic(
        frame, q, ctx_norm, followup=is_followup, original_q=q,
        metric_explicit=bool(cur.get("metric")), date_explicit=bool(cur.get("data_date")),
    )
    next_state = plan.get("active_state") if isinstance(plan, dict) else {}
    # Ensure legacy state keys expected by callers.
    if isinstance(next_state, dict):
        if locked_entities:
            next_state["locked_entities"] = locked_entities
        if is_followup and active.direction and merged_metric is None:
            next_state["direction"] = merged_direction
    out_frame = ConversationFrame.from_active_state({"frame": frame.to_dict(), **next_state}).query
    requires_query = _needs_query(q, frame, cur, slots, flags)
    return ResolvedTurn(
        kind="query", frame=out_frame, deterministic=False, requires_query=requires_query,
        plan=plan, intent_tag=str((plan or {}).get("intent_tag") or "语义/工具查询"), flags=flags,
    )


def _needs_query(message: str, frame: QueryFrame, cur: dict[str, Any], slots: ExtractedSlots,
                 flags: dict[str, Any]) -> bool:
    if flags["skip_or_discuss"] or flags["reference_only"]:
        return False
    if any(k in message for k in ("别查", "不要查", "不用查", "先别查", "别调数据", "别再查", "假设", "答辩")):
        return False
    explicit = bool(
        cur.get("metric") or cur.get("data_date") or cur.get("slot") is not None
        or cur.get("date_range") or cur.get("threshold") is not None or cur.get("top_n") is not None
        or cur.get("compare_districts") or cur.get("grid_id") or cur.get("street")
        or cur.get("district") and any(k in message for k in ("多少", "排名", "最高", "最低", "总量", "合计", "统计", "对比"))
    )
    if not explicit:
        return False
    if _REFERENCE_ONLY_RE.search(message) and not any(k in message for k in ("改成", "换成", "重新", "再看", "它们")):
        return False
    return bool(_QUERYISH_RE.search(message) or cur.get("metric") or cur.get("slot") is not None
                or cur.get("threshold") is not None or cur.get("top_n") is not None
                or cur.get("data_date") is not None and any(k in message for k in ("多少", "总量", "合计", "排名", "最高", "最低")))


def compile_frame_plan(
    frame: QueryFrame,
    *,
    message: str = "",
    context: dict[str, Any] | None = None,
    evidence_index: list[dict[str, Any]] | None = None,
    active_frame: QueryFrame | None = None,
    followup: bool = False,
    original_q: str = "",
) -> dict[str, Any]:
    ev_index = list(evidence_index or [])
    if frame.plan_kind == "diagnostic" and frame.diagnostic_kind:
        plan = _compile_diagnostic(frame, context)
        if plan is not None:
            return plan
    if frame.plan_kind == "slot_extremes":
        plan = _compile_slot_extremes(frame, message, context)
        if plan is not None:
            return plan
    if frame.comparison or frame.plan_kind in ("comparison", "window_risk") or frame.risk:
        compact = _clean_compact(message)
        recent = bool(_LATEST_RE.search(compact)) or frame.anchor_mode == "latest_window"
        future = bool(_FUTURE_RE.search(compact))
        risk = bool(frame.risk or _RISK_RE.search(compact))
        # Fixed anchor comparison does not need a realtime latest task.
        historical = bool(frame.historical or frame.anchor_mode == "fixed")
        f = frame.clone()
        f.historical = historical
        if frame.anchor_mode == "none":
            f.anchor_mode = "fixed" if historical else "latest_window"
        # Determine scope/date/slot fallbacks for scope patches (empty message).
        if not f.data_date and active_frame is not None:
            f.data_date = active_frame.data_date
        if f.slot is None and historical and active_frame is not None:
            f.slot = active_frame.slot
        return _compile_comparison(
            f, original_q or message, context, ev_index, common=bool(f.common_only),
            recent=recent and not historical, future=future, risk=risk,
            explicit_hive="hive" in compact.lower(),
        )
    # Generic query compilation (scope patches etc.).
    plan = _compile_generic(frame, original_q or message, context, followup=followup,
                            original_q=original_q or message)
    # Preserve followup comparison/risk active fields for scope patches on non-query kinds.
    return plan


def extra_requirements(source_message: str, proposed_text: str, task: dict[str, Any] | None = None) -> list[str]:
    """Requirements introduced by an LLM rewrite that the user's wording did not imply."""
    def cues(text: str) -> set[str]:
        t = text or ""
        out: set[str] = set()
        for pattern, label in (
            (r"最高|最多|最大|峰值", "max"), (r"最低|最少|最小|谷值", "min"),
            (r"对比|比较|比一比|相比|对照", "compare"), (r"同期|环比|同比", "period"),
            (r"预测", "forecast"), (r"实时", "realtime"), (r"趋势|走势", "trend"),
            (r"分时段|各时段|每个时段|逐时", "by_slot"),
        ):
            if re.search(pattern, t):
                out.add(label)
        for m in re.finditer(r"前\s*([0-9一二三四五六七八九十]+)\s*(?!\s*(?:天|日|周|星期|月|年|小时|分钟|个?时段|个?钟头))|top\s*(\d+)", t, re.I):
            raw = m.group(1) or m.group(2)
            try:
                value = int(raw)
            except ValueError:
                normalized = raw.replace("两", "二")
                value = _SPOKEN_NUM.index(normalized) if normalized in _SPOKEN_NUM else raw
            out.add(f"top:{value}")
        return out

    def allowed(cue: str, source: str, goal: str) -> bool:
        if cue == "period":
            return bool(re.search(r"同期|往常|相同|比一比|相比|对比|历史|前[0-9一二两三四五六七八九十]+[天日]|过去", source)
                        or goal in ("history", "details"))
        if cue == "forecast":
            return bool(re.search(r"预测|风险|过载|未来|下个|下一|提前|告警", source) or goal == "forecast")
        if cue == "realtime":
            return bool(re.search(r"实时|最新|当前|现在|此刻|刚结束|已完成|眼下", source) or goal in ("latest", "grid_latest"))
        if cue == "trend":
            return bool(re.search(r"趋势|走势|曲线|折线|变化|波动|全天", source) or goal == "curve")
        if cue == "by_slot":
            return bool(re.search(r"时段|时刻|小时|钟点|曲线|折线|全天|24", source))
        if cue.startswith("top:"):
            return bool(re.search(r"前|top|排名|排行|最高|最低|最多|最少|最大|最小", source, re.I))
        if cue == "compare":
            return bool(re.search(r"对比|比较|比一比|相比|跟|和|与|对照|差异|差别", source))
        return False

    source = source_message or ""
    goal = str((task or {}).get("goal") or "")
    added = cues(proposed_text) - cues(source)
    return sorted(cue for cue in added if not allowed(cue, source, goal))


def enforce_source_constraint(raw: dict[str, Any], source_message: str) -> None:
    """Only an explicit source in the current user message may restrict query sources."""
    tasks = raw.get("tasks")
    if not isinstance(tasks, list) or _SOURCE_RE.search(source_message or ""):
        return
    cleaned: list[Any] = []
    for task in tasks:
        if not isinstance(task, dict):
            cleaned.append(task)
            continue
        item = dict(task)
        if item.get("role") == "query":
            item.pop("source_hint", None)
            question = item.get("question")
            if isinstance(question, str):
                stripped = re.sub(r"(?:用|使用|通过|走)?\s*(?:hive|mysql|hbase|realtime|forecast)\s*", "", question, flags=re.I).strip()
                item["question"] = stripped or question
            for key in ("query_spec", "extra_params"):
                payload = item.get(key)
                if isinstance(payload, dict):
                    sub = dict(payload)
                    for key_name in ("source", "require_hive", "require_hbase"):
                        sub.pop(key_name, None)
                    item[key] = sub
        cleaned.append(item)
    raw["tasks"] = cleaned


def proposal_conflicts_with_frame(
    source_frame: QueryFrame, source_message: str, task: dict[str, Any],
) -> list[str]:
    """Reject an LLM task that contradicts an explicit citywide/context scope."""
    if not isinstance(task, dict) or task.get("role") != "query":
        return []
    spec = task.get("query_spec") if isinstance(task.get("query_spec"), dict) else {}
    extra = task.get("extra_params") if isinstance(task.get("extra_params"), dict) else {}
    merged = {**extra, **spec}
    question = str(task.get("question") or "")
    task_slots = extract_slots(question)
    task_scope = scope_of(task_slots)
    for key in ("district", "street", "grid_id"):
        if isinstance(merged.get(key), str) and merged[key].strip():
            task_scope[key] = merged[key].strip()
    raw_scope = merged.get("scope")
    if isinstance(raw_scope, dict):
        for key in SCOPE:
            if isinstance(raw_scope.get(key), str) and raw_scope[key].strip():
                task_scope[key] = raw_scope[key].strip()
    compact = _clean_compact(source_message)
    explicit_city = any(c in compact for c in ("全市", "全上海")) and not source_frame.scope
    if explicit_city and task_scope:
        return [f"scope:{','.join(task_scope)}"]
    if source_frame.scope:
        for key in SCOPE:
            src_val = source_frame.scope.get(key)
            task_val = task_scope.get(key)
            if src_val and task_val and src_val != task_val:
                return [f"scope_conflict:{key}"]
    return []


__all__ = [
    "ConversationFrame", "PendingOffer", "QueryFrame", "ResolvedTurn",
    "build_clarify_payload", "compile_frame_plan", "enforce_source_constraint",
    "extra_requirements", "find_reusable_evidence", "parse_flags",
    "proposal_conflicts_with_frame", "resolve_turn", "scope_of",
]
