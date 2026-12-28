"""Stage 1: Route-2 DeepSeek Supervisor planning & conditional context inheritance.

Supports at most 1 fast LLM JSON planning call (with deterministic rule fallback when
offline/disabled) to triage every turn across 7 routes:
  1. `chitchat` - greeting / identity / capability (0 DB queries, 0 context pollution)
  2. `concept`  - metric formulas / 96-slot rule / thresholds / table catalog (0 DB queries, 0 context pollution)
  3. `clarify`  - genuine slot ambiguity routed to `clarify_gate`
  4. `playbook` - 4 certified multi-step diagnostic playbooks
  5. `semantic` - controlled semantic layer, HBase lookup, realtime, forecast
  6. `open_sql` - valid open exploration SQL guarded by the 6-gate AST validator
  7. `plan` - a structured task graph validated by the supervisor
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from langchain_core.runnables import RunnableConfig

from app.agents.chart import slot_to_time_label
from app.agents.graph.events import emit_step, upsert_step
from app.agents.graph.state import TurnState
from app.agents.query.refine import refine_slots, resolve_reference
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots, extract_slots
from app.agents.llm import LLMClient, generate_json
from app.agents.playbooks import match_playbook
from app.agents.semantic.dimensions import get_default_street_cache, normalize_district
from app.agents.semantic.metrics import METRIC_REGISTRY
from app.agents.semantic.parser import parse_rule_based
from app.agents.semantic.synonyms import COMPARE_CUES
from app.agents.graph.planning import PLAN_PROMPT, propose

VALID_SUPERVISOR_ROUTES: frozenset[str] = frozenset(
    {"chitchat", "concept", "clarify", "playbook", "semantic", "open_sql", "plan"}
)

_FORBIDDEN_OBJECT_RE = re.compile(
    r"(mysql\.user|information_schema|performance_schema|\bsys\.[a-z_]+|\bdrop\s+table|\bdelete\s+from|\bupdate\s+\w+\s+set|\binsert\s+into|\balter\s+table|\btruncate\s+table|\bsleep\s*\(|\bload_file\s*\()",
    re.IGNORECASE,
)

_REFINEMENT_CUES: tuple[str, ...] = (
    "改看",
    "换成",
    "改成",
    "再看",
    "只看",
    "换个",
    "换到",
    "这里",
    "那里",
    "该街道",
    "这个街道",
    "该网格",
    "这个网格",
    "该区",
    "这个区",
    "同时段",
    "同日",
    "此时",
    "呢",
)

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
    "该网格",
    "这个网格",
    "该区",
    "这个区",
    "同时段",
    "同日",
    "此时",
    "它的",
    "它们",
)

_CITY_WIDE_CUES: tuple[str, ...] = (
    "全市",
    "上海市",
    "上海",
    "全上海",
)

_PLAYBOOK_INTENT_CUES: tuple[str, ...] = (
    "为何异常",
    "为什么异常",
    "故障窗口",
    "数据缺测",
    "缺测情况",
    "最该扩容",
    "哪里扩容",
    "差多少",
    "最新完整窗口",
)

_RANKING_INTENT_CUES: tuple[str, ...] = (
    "最多",
    "最高",
    "最大",
    "最低",
    "最少",
    "最小",
    "排名",
    "排行",
    "榜单",
    "top",
    "TOP",
    "Top",
    "哪一天",
    "哪天",
    "哪个区",
    "哪些区",
    "哪个街道",
    "哪些街道",
)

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
    "设备",
    "pile_id",
    "桩型号",
    "v2g",
    "V2G",
    "v2g_capable",
    "网格密度",
    "密度",
    "单桩功率",
    "单桩",
    "平均功率",
    "rated_power_kw",
    "total_power_kw",
    "经纬度",
    "大网格",
    "big_grid_id",
    "换电站",
    "swap_station",
    "光伏",
    "pv_gen_kw",
    "站负荷",
    "station_load_kw",
    "占用桩",
    "pile_occupied",
    "桩状态",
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
    "wape",
    "mae",
    "rmse",
    "slot",
    "时段",
    "缺口",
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

_WHOLE_DAY_CURVE_CUES: tuple[str, ...] = (
    "一天",
    "全天",
    "变化",
    "走势",
    "波动",
    "曲线",
    "趋势",
    "分时",
)

_SUPERVISOR_SYSTEM_PROMPT = (
    "你是上海市车桩网充电服务运行监测平台的智能问数总控大脑「沪电助手」。\n"
    "请对用户问题做一次性意图分诊与上下文继承判定，仅返回合法 JSON 对象。\n"
    "可选 route 包括以下单任务路径和 plan 多任务路径。\n"
    "1. chitchat：闲聊问候、身份询问（如「你是谁」「你好」「谢谢」「你能做什么」）。0 查库直出，inherit_context 必须为 false。\n"
    "2. concept：指标口径/公式/规则/数据表/96时段换算等概念解释（如「负载率怎么算」「96时段是什么」「高负载阈值」「有哪些数据表」）。0 查库直出，inherit_context 必须为 false。\n"
    "3. clarify：用户问题存在必须澄清的歧义（如仅问某区“负荷是多少”未说明日均/分时/曲线，或同名街道未指区，或对比仅给出1个区）。\n"
    "4. playbook：命中4套专题剧本（负荷异常与故障窗口诊断、缺测与数据质量诊断、供需缺口与扩容选址、实时偏差与未来四窗风险预判）。\n"
    "5. semantic：受控认证语义查询（区/街道/网格/全市充电量、负荷、负载率、车流量、充电车辆数、桩数、排名、对比、分时曲线）、HBase点查、实时监控或未来预测查询。\n"
    "6. open_sql：受控语义未覆盖的合法开放数据分析（如按建成年份、运营商、充电站V2G、设备条数、单桩功率、网格密度、光伏/站负荷等自由维度聚合）。\n\n"
    "上下文继承规则（inherit_context）：\n"
    "- 仅当当前问题是明确追问/指代上轮对象时才为 true（如「18点呢？」「那张江镇呢？」「改看9月6日」「换个区看」「这里最新完整窗口…」）。\n"
    "- 当问题是独立新问（如「全市一天充电负荷怎么变化？」「哪个建成年份总功率最大？」「充电桩最多的五个区是哪些？」）或 chitchat/concept 时，inherit_context 必须为 false，严禁沿用上轮区/街道/时段。\n\n"
    "平台权威事实（用于 chitchat / concept 直答，严禁编造）：\n"
    "- 数据覆盖日期：2026-09-01 至 2026-09-07；18 张授权只读表（dim_grid/dim_pile_info/dim_station_info/dim_grid_pile_profile/dws_panel/ads_kpi/ads_district_supply/ads_street_daily/ads_grid_heatmap/ads_pile_structure/ads_grid_gap/ads_quality/rt_grid_15min/rt_alert/rt_rule_config/ads_forecast/ads_forecast_series/ads_forecast_metrics）。\n"
    "- 96 时段规则：每日每 15 分钟 1 个 slot（1..96），公式 slot = 1 + floor((hour*60 + minute)/15)；00:00=1，17:00=69，17:45=72，18:00=73，23:45=96；故障窗口 2026-09-07 17:00-20:00（slot 69-80）。\n"
    "- 核心口径：负载率 = SUM(charge_load_kw) / NULLIF(SUM(capacity_kw), 0)；充电量 = SUM(charge_load_kw) * 0.25 (kWh)；日均充电负荷 = energy_kwh / 24.0 (kW)；车流量（veh_count）= SUM(veh_count)（15 分钟窗口到达车辆合计，来源 dws_panel / rt_grid_15min）；充电车辆数（charging_veh_count）= SUM(charging_veh_count)；日均车辆数（avg_veh_count）与日均充电车辆数（avg_charging_veh_count）来源 ads_grid_heatmap；供需缺口得分 = 0.45*D + 0.25*(100-S) + 0.30*P；闲置得分 = 100 - P；缺测率 = SUM(numerator)/NULLIF(SUM(denominator), 0)。\n"
    f"- 已注册指标清单（key/中文名/单位）：{'；'.join(f'{m.key}/{m.label}/{m.unit}' for m in METRIC_REGISTRY.values())}。\n"
    "- 过载与排队风险要按已启用规则严格大于阈值判断，默认过载 90%，排队 80%，实时断流阈值 8 秒。\n\n"
    "返回 JSON 格式（direct_reply 必须为纯中文自然段，严禁使用 **粗体**、`反引号` 或 # 标题等 Markdown 符号）：\n"
    '{"route": "chitchat|concept|clarify|playbook|semantic|open_sql|plan", "inherit_context": false, '
    '"direct_reply": "仅当 route 为 chitchat 或 concept 时填写自然中文纯文本回答，否则为空字符串", '
    '"follow_ups": ["可选2-3条推荐追问"]}'
)


@dataclass
class SupervisorDecision:
    route: str
    inherit_context: bool
    source: str = "rule"
    reason: str = ""
    concept_topic: str | None = None
    direct_reply: str = ""
    follow_ups: list[str] = field(default_factory=list)
    proposal: dict[str, Any] = field(default_factory=dict)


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
    }


def _dict_to_extracted(d: dict[str, Any]) -> ExtractedSlots:
    sw = d.get("slot_window")
    return ExtractedSlots(
        district=d.get("district"),
        street=d.get("street"),
        metric=d.get("metric"),
        slot=d.get("slot"),
        data_date=d.get("data_date"),
        threshold=d.get("threshold"),
        top_n=d.get("top_n"),
        grid_id=d.get("grid_id"),
        compare_districts=list(d.get("compare_districts") or []),
        date_out_of_range=d.get("date_out_of_range"),
        slot_window=(int(sw[0]), int(sw[1])) if isinstance(sw, (list, tuple)) and len(sw) == 2 else None,
        time_explicit=bool(d.get("time_explicit", False)),
        metric_ambiguous=bool(d.get("metric_ambiguous", False)),
        street_candidates=list(d.get("street_candidates") or []),
        count_of=d.get("count_of"),
        op=d.get("op"),
    )


def _normalize_context(ctx: dict[str, Any] | None) -> dict[str, Any]:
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
        d = ctx["date"].strip()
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


def _is_chitchat(message: str, cur_dict: dict[str, Any]) -> bool:
    q = message.strip()
    if not q or _FORBIDDEN_OBJECT_RE.search(q):
        return False
    if any(
        cur_dict.get(k) is not None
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


def _match_concept_topic(message: str, cur_dict: dict[str, Any]) -> str | None:
    q = message.strip()
    if not q or _FORBIDDEN_OBJECT_RE.search(q) or cur_dict.get("date_out_of_range"):
        return None
    q_low = q.lower()

    # Special case: explicit slot conversion question like "18点对应哪个slot"
    if "slot" in q_low and any(k in q for k in ("对应", "换算", "第几个", "怎么算", "是什么", "怎么划分")):
        return "slot_96"

    # Live adjustable rule queries (forecast_rules / rt_rule_config) must query DB tools rather than static concept text.
    if "规则" in q and any(k in q for k in ("预测", "实时", "告警", "预警")):
        return None

    if any(
        cur_dict.get(k) is not None
        for k in ("district", "street", "grid_id", "data_date", "threshold", "top_n")
    ):
        return None

    has_concept_cue = any(cue in q_low for cue in _CONCEPT_CUES)
    if not has_concept_cue:
        return None

    # Reject data-value queries that merely contain "是什么" / "是多少" without definition intent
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
        # Allow "<topic>是什么" / "什么是<topic>" only when asking about a known concept & not asking for rankings/counts/curves
        if any(k in q for k in ("有多少", "多少个", "多少根", "排名", "最高", "最多", "曲线", "对比", "告警列表", "实时负荷")):
            return None
        if not ("是什么" in q or "什么是" in q):
            return None

    for topic, keywords in _CONCEPT_TOPIC_RULES:
        if any(kw in q_low for kw in keywords):
            return topic
    return "general_metrics" if has_strong_def else None


def _has_open_sql_cue(message: str) -> bool:
    q_low = message.lower()
    return any(cue.lower() in q_low for cue in _OPEN_SQL_CUES)


def _ends_with_ne(message: str) -> bool:
    stripped = message.strip().rstrip("？?！!。.,， ")
    return stripped.endswith("呢")


def _rule_should_inherit(
    message: str,
    cur_dict: dict[str, Any],
    inherited: dict[str, Any],
    ctx_norm: dict[str, Any],
    *,
    expired_notice: bool,
) -> bool:
    has_prior = bool(inherited)
    has_ctx_scope = bool(ctx_norm.get("district") or ctx_norm.get("street") or ctx_norm.get("grid_id"))
    if not has_prior and not has_ctx_scope:
        return False

    has_deictic = any(cue in message for cue in _DEICTIC_FOLLOWUP_CUES) or _ends_with_ne(message)
    if has_deictic:
        return True

    # Explicit city-wide scope -> independent fresh query
    if any(c in message for c in _CITY_WIDE_CUES):
        return False

    # Open-SQL non-semantic queries without deictic cue -> independent fresh query
    if _has_open_sql_cue(message):
        return False

    # Self-contained citywide playbooks, multi-district compare, or ranking across districts/dates -> fresh
    if len(cur_dict.get("compare_districts") or []) >= 2:
        return False
    if any(k in message for k in ("为何异常", "为什么异常", "故障窗口", "数据缺测", "缺测情况", "最该扩容", "哪里扩容")):
        return False
    if any(k in message for k in ("哪些区", "哪个区", "五个区", "十个区", "各区", "哪一天", "哪天")):
        return False

    # Explicitly naming a new district (without trailing "呢") starts a fresh district query
    if cur_dict.get("district"):
        return False

    # Lost checkpoint with explicit page filter context (e.g. "日均负载率是多少？" + context.district)
    if expired_notice and has_ctx_scope:
        return True

    # Elliptic metric/time follow-up with no spatial target and no count/ranking cue
    is_count_or_rank = (
        cur_dict.get("top_n") is not None
        or any(k in message for k in _RANKING_INTENT_CUES)
        or any(k in message for k in ("有多少", "多少个", "多少根", "几个"))
    )
    if not is_count_or_rank and not cur_dict.get("street") and not cur_dict.get("grid_id"):
        if cur_dict.get("metric") or cur_dict.get("slot") is not None or cur_dict.get("slot_window") is not None:
            return True

    return False


def _compute_blocking_reasons(
    message: str,
    merged: dict[str, Any],
    cur_dict: dict[str, Any],
    *,
    suppress_ambiguous_load: bool = False,
) -> tuple[list[str], dict[str, bool]]:
    ambiguous_load = False if suppress_ambiguous_load else bool(merged.get("metric_ambiguous"))
    duplicate_street = len(merged.get("street_candidates") or []) > 1 and not cur_dict.get("district")

    asks_street_lookup = (
        "街道" in message
        and any(k in message for k in ("曲线", "点查", "负荷", "电量"))
        and "哪些街道" not in message
        and "前" not in message
        and "最高" not in message
        and "最多" not in message
    )
    asks_grid_lookup = any(k in message for k in ("网格最新", "最新快照", "该网格", "这个网格", "点查"))
    missing_lookup_scope = False
    if asks_grid_lookup and not merged.get("grid_id"):
        missing_lookup_scope = True
    elif asks_street_lookup and not merged.get("street") and not merged.get("grid_id"):
        if not duplicate_street:
            missing_lookup_scope = True

    has_compare_cue = any(cue in message for cue in ("对比", "比较", "相比"))
    compare_too_few = bool(
        has_compare_cue
        and len(merged.get("compare_districts") or []) < 2
        and len(cur_dict.get("compare_districts") or []) < 2
    )
    # Comparing forecasts against observations does not require two districts.
    if any(k in message.casefold() for k in ("差多少", "实时", "最新窗口", "预测", "回测", "wape", "mae", "rmse")):
        compare_too_few = False

    blocking: list[str] = []
    if ambiguous_load:
        blocking.append("ambiguous_load")
    if duplicate_street:
        blocking.append("duplicate_street")
    if missing_lookup_scope:
        blocking.append("missing_lookup_scope")
    if compare_too_few:
        blocking.append("compare_too_few")

    flags = {
        "ambiguous_load": ambiguous_load,
        "duplicate_street": duplicate_street,
        "missing_lookup_scope": missing_lookup_scope,
        "compare_too_few": compare_too_few,
    }
    return blocking, flags


def _merge_slots(
    message: str,
    cur_dict: dict[str, Any],
    inherited: dict[str, Any],
    ctx_norm: dict[str, Any],
    *,
    inherit_context: bool,
    expired_notice: bool,
) -> tuple[dict[str, Any], bool]:
    """Merge slots according to conditional `inherit_context` without polluting fresh turns."""
    merged: dict[str, Any] = {
        "district": None,
        "street": None,
        "grid_id": None,
        "data_date": None,
        "slot": None,
        "metric": None,
        "threshold": None,
        "top_n": None,
        "compare_districts": [],
        "date_out_of_range": None,
        "slot_window": None,
        "time_explicit": False,
        "metric_ambiguous": False,
        "street_candidates": [],
        "count_of": None,
        "op": None,
    }

    if inherit_context:
        # 1. Start from parent lineage
        for k in ("district", "street", "grid_id", "data_date", "slot"):
            if inherited.get(k) is not None:
                merged[k] = inherited[k]

        # 2. Apply explicit context spatial scope when not shadowed by finer/broader parent lineage
        if ctx_norm.get("district"):
            if merged.get("district") and ctx_norm["district"] != merged["district"]:
                if not ctx_norm.get("street"):
                    merged["street"] = None
                if not ctx_norm.get("grid_id"):
                    merged["grid_id"] = None
                merged["district"] = ctx_norm["district"]
            elif not merged.get("district"):
                merged["district"] = ctx_norm["district"]

        # Only pull ctx street/grid if inherited didn't already establish a district-only scope
        parent_was_district_only = bool(inherited.get("district")) and not inherited.get("street") and not inherited.get("grid_id")
        if ctx_norm.get("street") and (expired_notice or not parent_was_district_only):
            if merged.get("street") and ctx_norm["street"] != merged["street"] and not ctx_norm.get("grid_id"):
                merged["grid_id"] = None
            if not merged.get("street"):
                merged["street"] = ctx_norm["street"]
        if ctx_norm.get("grid_id") and (expired_notice or not parent_was_district_only):
            if not merged.get("grid_id"):
                merged["grid_id"] = ctx_norm["grid_id"]

    # Always respect page date picker as default date when user didn't state a date
    if ctx_norm.get("data_date") and not merged.get("data_date"):
        merged["data_date"] = ctx_norm["data_date"]

    # 3. Apply current_input (highest precedence)
    mentions_city_wide = any(c in message for c in _CITY_WIDE_CUES)
    if mentions_city_wide and not cur_dict["district"] and not cur_dict["street"] and not cur_dict["grid_id"]:
        merged["district"] = None
        merged["street"] = None
        merged["grid_id"] = None

    if cur_dict["district"]:
        if not cur_dict["street"]:
            merged["street"] = None
        if not cur_dict["grid_id"]:
            merged["grid_id"] = None
        merged["district"] = cur_dict["district"]

    if cur_dict["street"]:
        if not cur_dict["grid_id"]:
            merged["grid_id"] = None
        merged["street"] = cur_dict["street"]

    if cur_dict["grid_id"]:
        merged["grid_id"] = cur_dict["grid_id"]

    if cur_dict["date_out_of_range"]:
        merged["date_out_of_range"] = cur_dict["date_out_of_range"]
        merged["data_date"] = None
    elif cur_dict["data_date"]:
        merged["data_date"] = cur_dict["data_date"]
    elif not merged.get("data_date"):
        merged["data_date"] = VALID_DATE_MAX

    # Slot precedence
    is_daily_or_ranking = any(
        k in message for k in ("日均", "日充电量", "每日", "全天", "一天", "前五", "前十", "对比", "最高", "最多", "哪一天", "哪天")
    )
    if cur_dict["slot"] is not None:
        merged["slot"] = cur_dict["slot"]
    elif cur_dict["slot_window"] is not None or cur_dict["time_explicit"] or is_daily_or_ranking:
        merged["slot"] = None
    elif inherit_context and ctx_norm.get("slot") is not None and any(k in message for k in ("同时段", "该时段", "这个时段", "此时")):
        merged["slot"] = ctx_norm["slot"]
    elif not (inherit_context and inherited.get("slot")):
        merged["slot"] = None

    # Metric inheritance only when inherit_context is True and current turn is a follow-up/refinement
    is_refinement = inherit_context and bool(inherited) and (
        any(c in message for c in _REFINEMENT_CUES) or _ends_with_ne(message)
    ) and cur_dict["metric"] is None
    if cur_dict["metric"] is not None:
        merged["metric"] = cur_dict["metric"]
    elif is_refinement and inherited.get("metric"):
        merged["metric"] = inherited["metric"]
    else:
        merged["metric"] = None

    for key in (
        "threshold",
        "top_n",
        "compare_districts",
        "slot_window",
        "time_explicit",
        "metric_ambiguous",
        "street_candidates",
        "count_of",
        "op",
    ):
        merged[key] = cur_dict[key]

    return merged, is_refinement


def _rule_triage(
    message: str,
    cur_dict: dict[str, Any],
    inherited: dict[str, Any],
    ctx_norm: dict[str, Any],
    *,
    expired_notice: bool,
) -> SupervisorDecision:
    if _FORBIDDEN_OBJECT_RE.search(message) or cur_dict.get("date_out_of_range"):
        return SupervisorDecision(route="semantic", inherit_context=False, source="rule", reason="触发安全或日期范围校验")

    if _is_chitchat(message, cur_dict):
        return SupervisorDecision(route="chitchat", inherit_context=False, source="rule", reason="闲聊问候直答")

    concept_topic = _match_concept_topic(message, cur_dict)
    if concept_topic is not None:
        return SupervisorDecision(
            route="concept",
            inherit_context=False,
            source="rule",
            reason=f"命中平台口径概念({concept_topic})",
            concept_topic=concept_topic,
        )

    inherit_ctx = _rule_should_inherit(
        message, cur_dict, inherited, ctx_norm, expired_notice=expired_notice
    )
    probe_slots, _ = _merge_slots(
        message, cur_dict, inherited, ctx_norm, inherit_context=inherit_ctx, expired_notice=expired_notice
    )
    probe_extracted = _dict_to_extracted(probe_slots)
    pb = match_playbook(message, probe_extracted, {**ctx_norm, **{k: v for k, v in probe_slots.items() if v is not None}})
    if pb is not None:
        return SupervisorDecision(
            route="playbook",
            inherit_context=inherit_ctx,
            source="rule",
            reason=f"命中专题剧本 {pb.playbook_id}",
        )

    is_open = _has_open_sql_cue(message)
    blocking, _ = _compute_blocking_reasons(
        message, probe_slots, cur_dict, suppress_ambiguous_load=is_open
    )
    if blocking:
        return SupervisorDecision(
            route="clarify",
            inherit_context=inherit_ctx,
            source="rule",
            reason=f"检测到待澄清项：{','.join(blocking)}",
        )

    if is_open:
        return SupervisorDecision(
            route="open_sql",
            inherit_context=inherit_ctx,
            source="rule",
            reason="检测到开放探索维度，转入受控 SQL 探索",
        )

    # Check direct tool routes (lookup / realtime / forecast) or rule-based semantic parser
    if any(k in message.casefold() for k in ("实时", "告警", "断流", "规则", "预测", "回测", "过载", "排队", "wape", "mae", "rmse", "误差带", "未来四窗", "下一时段")):
        return SupervisorDecision(route="semantic", inherit_context=inherit_ctx, source="rule", reason="命中实时或预测工具路由")

    if probe_slots.get("grid_id") or (probe_slots.get("street") and probe_slots.get("district")):
        return SupervisorDecision(route="semantic", inherit_context=inherit_ctx, source="rule", reason="命中街道/网格点查或语义查询")

    rule_spec, conf = parse_rule_based(message, probe_extracted, default_date=probe_slots.get("data_date") or VALID_DATE_MAX)
    if rule_spec is not None and conf >= 0.7:
        return SupervisorDecision(route="semantic", inherit_context=inherit_ctx, source="rule", reason="命中受控语义模板")

    return SupervisorDecision(
        route="open_sql",
        inherit_context=inherit_ctx,
        source="rule",
        reason="未命中固定语义模板，建议开放探索 SQL",
    )


async def _call_supervisor_llm(
    message: str,
    cur_dict: dict[str, Any],
    inherited: dict[str, Any],
    recent_turns: list[dict[str, Any]],
    ctx_norm: dict[str, Any],
    llm_client: LLMClient | None,
    mode: str = "auto",
    parent_output: dict[str, Any] | None = None,
) -> SupervisorDecision | None:
    if llm_client is None or not llm_client.is_configured:
        return None

    user_payload = json.dumps(
        {
            "message": message,
            "mode": mode,
            "selected_result": {k: v for k, v in (parent_output or {}).items()
                                if k in ("output_id", "window", "title", "ambiguous", "status")},
            "extracted_slots": {k: v for k, v in cur_dict.items() if v not in (None, False, [])},
            "inherited_slots": {k: v for k, v in inherited.items() if v is not None},
            "recent_turns": recent_turns[-3:],
            "page_date": ctx_norm.get("data_date") or VALID_DATE_MAX,
        },
        ensure_ascii=False,
    )
    timeout_sec = max(1.0, float(llm_client.timeout_sec or 15))
    try:
        raw = await generate_json(
            _SUPERVISOR_SYSTEM_PROMPT + PLAN_PROMPT,
            user_payload,
            purpose="supervisor",
            client=llm_client,
            timeout_sec=timeout_sec,
            max_tokens=2048,
        )
    except Exception:
        return None

    if not isinstance(raw, dict):
        return None
    route = str(raw.get("route") or "").strip().lower()
    if route not in VALID_SUPERVISOR_ROUTES:
        return None

    inherit_raw = raw.get("inherit_context")
    inherit_ctx = bool(inherit_raw) if isinstance(inherit_raw, bool) else False
    if route in ("chitchat", "concept"):
        inherit_ctx = False

    direct_reply = str(raw.get("direct_reply") or "").strip() if route in ("chitchat", "concept") else ""
    raw_fups = raw.get("follow_ups")
    follow_ups = (
        [str(x).strip() for x in raw_fups if isinstance(x, str) and x.strip()][:3]
        if isinstance(raw_fups, list)
        else []
    )
    concept_topic = _match_concept_topic(message, cur_dict) if route == "concept" else None
    return SupervisorDecision(
        route=route,
        inherit_context=inherit_ctx,
        source="llm",
        reason="模型规划",
        proposal={k: raw[k] for k in ("tasks", "days", "horizon", "context_action", "reference") if k in raw},
        concept_topic=concept_topic,
        direct_reply=direct_reply,
        follow_ups=follow_ups,
    )


def _infer_semantic_intent_tag(
    message: str,
    merged: dict[str, Any],
    *,
    blocking_reasons: list[str],
) -> str:
    if merged.get("date_out_of_range"):
        return "日期越界"
    if any(k in message for k in _PLAYBOOK_INTENT_CUES):
        return "专题剧本"
    if any(k in message for k in ("实时", "告警", "断流", "规则")):
        return "实时监测"
    if any(k in message for k in ("预测", "过载", "排队", "wape", "mae", "rmse", "误差带", "未来四窗", "下一时段")):
        return "预测预警"
    if (
        merged.get("grid_id")
        and any(k in message for k in ("最新", "快照", "点查", "hbase", "HBase", "详情"))
        and merged.get("slot") is None
    ) or (
        merged.get("street")
        and any(k in message for k in ("曲线", "点查", "最新快照", "快照", "hbase", "HBase", "负荷曲线"))
        and merged.get("slot") is None
    ):
        return "点查分析"
    if len(merged.get("compare_districts") or []) >= 2 or any(k in message for k in COMPARE_CUES):
        return "多区对比"
    if merged.get("top_n") is not None or any(k in message for k in _RANKING_INTENT_CUES):
        return "排名分析"
    if merged.get("threshold") is not None:
        return "阈值筛选"
    if merged.get("slot") is not None or merged.get("slot_window") is not None or merged.get("time_explicit"):
        return "分时趋势"
    if merged.get("metric"):
        return "指标汇总"
    if blocking_reasons:
        return "待澄清"
    return "语义解析"


def _build_understand_tags(
    message: str,
    decision: SupervisorDecision,
    merged: dict[str, Any],
    *,
    expired_notice: bool,
    blocking_reasons: list[str],
    model_label: str = "模型",
) -> list[str]:
    tags: list[str] = []

    if decision.route == "chitchat":
        tags.append("闲聊直答")
        tags.append("独立新问")
        if decision.source == "llm":
            tags.append(f"{model_label} 规划")
        return tags

    if decision.route == "concept":
        tags.append("概念口径")
        tags.append("独立新问")
        if decision.source == "llm":
            tags.append(f"{model_label} 规划")
        return tags

    if decision.route == "plan":
        intent_tag = "跨源任务"
    elif decision.route == "playbook":
        intent_tag = "专题剧本"
    elif decision.route == "open_sql":
        intent_tag = "开放探索 SQL"
    elif decision.route == "clarify":
        intent_tag = _infer_semantic_intent_tag(message, merged, blocking_reasons=blocking_reasons)
    else:
        intent_tag = _infer_semantic_intent_tag(message, merged, blocking_reasons=blocking_reasons)

    tags.append(intent_tag)

    if expired_notice:
        tags.append("上下文已过期")
        tags.append("独立新问")
    elif decision.inherit_context:
        tags.append("承接上轮")
    else:
        tags.append("独立新问")

    if decision.source == "llm":
        tags.append(f"{model_label} 规划")

    if merged.get("data_date"):
        tags.append(str(merged["data_date"]))
    elif merged.get("date_out_of_range"):
        tags.append(str(merged["date_out_of_range"]))

    compare_districts = list(merged.get("compare_districts") or [])
    if len(compare_districts) >= 2:
        tags.append(" vs ".join(str(d) for d in compare_districts[:2]))
    else:
        if merged.get("district"):
            tags.append(str(merged["district"]))
        if merged.get("street"):
            tags.append(str(merged["street"]))
        if merged.get("grid_id"):
            tags.append(f"网格 {merged['grid_id']}")

    if merged.get("slot") is not None:
        tags.append(slot_to_time_label(int(merged["slot"])))
    elif merged.get("slot_window") and len(merged["slot_window"]) == 2:
        sw0, sw1 = merged["slot_window"]
        tags.append(f"{slot_to_time_label(int(sw0))}-{slot_to_time_label(int(sw1))}")

    if blocking_reasons and intent_tag != "待澄清":
        tags.append("待澄清")

    return tags


async def understand_node(state: TurnState, config: RunnableConfig) -> dict[str, Any]:
    t0 = time.perf_counter()
    if state.get("restore_clarify"):
        step = emit_step("understand", "ok", title="恢复查询条件", detail="恢复原有范围和查询模式，等待重新确认。")
        return {**state["restore_clarify"], "restore_clarify": {}, "steps": [step]}
    emit_step(
        "understand",
        "running",
        detail="意图分诊、上下文判定与槽位规划",
        title="意图识别与规划",
        tags=["规划中"],
    )

    message = str(state.get("message") or "").strip()
    raw_context = state.get("context") or {}
    ctx_norm = _normalize_context(raw_context)
    inherited = dict(state.get("inherited") or {})
    recent_turns = list(state.get("recent_turns") or [])
    expired_notice = bool(state.get("expired_notice", False))

    configurable = (config or {}).get("configurable") or {}
    ports = configurable.get("ports")
    llm_client: LLMClient | None = configurable.get("llm_client")
    street_cache = configurable.get("street_cache") or get_default_street_cache()

    extracted = extract_slots(message, street_cache=street_cache)
    cur_dict = _slots_to_dict(extracted)

    # Guarantee true 0-DB execution for chitchat / concept / security blocks:
    # only refresh street_cache from MySQL when the turn may actually need spatial lookup.
    is_fast_zero_db = (
        bool(_FORBIDDEN_OBJECT_RE.search(message))
        or _is_chitchat(message, cur_dict)
        or _match_concept_topic(message, cur_dict) is not None
    )
    if (not is_fast_zero_db and ports is not None and not street_cache.loaded_from_db
            and not getattr(ports, "mode", None) == "mock" and not getattr(ports, "sources", None)
            and not cur_dict.get("street") and ("街道" in message or "镇" in message)):
        try:
            await street_cache.refresh(ports)
            if street_cache.loaded_from_db:
                extracted = extract_slots(message, street_cache=street_cache)
                cur_dict = _slots_to_dict(extracted)
        except Exception:
            pass

    # Disambiguate whole-day load change queries like "全市一天充电负荷怎么变化？"
    if (
        "负荷" in message
        and any(k in message for k in _WHOLE_DAY_CURVE_CUES)
        and cur_dict["slot"] is None
        and not cur_dict["slot_window"]
    ):
        cur_dict["metric"] = "charge_load_kw"
        cur_dict["time_explicit"] = True
        cur_dict["metric_ambiguous"] = False

    resolve_reference(message, cur_dict, inherited, state.get("parent_snapshot") or {})

    # 1. Deterministic baseline triage (always available offline)
    rule_decision = _rule_triage(
        message, cur_dict, inherited, ctx_norm, expired_notice=expired_notice
    )

    # 2. Optional 1-call DeepSeek Supervisor planning (skipped on security/out-of-range attacks)
    decision = rule_decision
    is_hard_boundary = bool(_FORBIDDEN_OBJECT_RE.search(message) or cur_dict.get("date_out_of_range"))
    if not is_hard_boundary:
        llm_decision = await _call_supervisor_llm(
            message, cur_dict, inherited, recent_turns, ctx_norm, llm_client,
            state.get("mode", "auto"), state.get("parent_output")
        )
        if llm_decision is not None:
            decision = llm_decision
            if decision.route == "chitchat" and rule_decision.route != "chitchat" and (
                    cur_dict.get("metric") or cur_dict.get("district") or cur_dict.get("grid_id")
                    or re.search(r"\d|桩|负荷|容量|比较|同期|时段|过载|风险|多少|网格", message)):
                decision = rule_decision
            # A concept route is only valid when deterministic concept cues match.
            # Never let the supervisor LLM turn a data query (e.g. "全市车流量是多少")
            # into an ungrounded 0-DB concept answer.
            if decision.route == "concept" and decision.concept_topic is None:
                decision = rule_decision
            # A high-confidence controlled semantic template must not be downgraded to
            # free-form LLM SQL; open_sql is only for questions the semantic layer cannot cover.
            if (
                rule_decision.route == "semantic"
                and rule_decision.reason == "命中受控语义模板"
                and decision.route in ("open_sql", "concept")
            ):
                decision = rule_decision
            # Reconcile hard safety / anti-pollution / playbook invariants
            if rule_decision.route == "playbook" and decision.route == "semantic":
                decision.route = "playbook"
            if any(c in message for c in _CITY_WIDE_CUES) and not any(c in message for c in _DEICTIC_FOLLOWUP_CUES) and not _ends_with_ne(message):
                decision.inherit_context = False
            if decision.route in ("chitchat", "concept"):
                decision.inherit_context = False
            # Guard against falsely inheriting when neither lineage nor explicit context has scope
            if decision.inherit_context and not inherited and not (
                ctx_norm.get("district") or ctx_norm.get("street") or ctx_norm.get("grid_id")
            ):
                decision.inherit_context = False

    window_request = {}
    if decision.route == "plan" and state.get("graph_version") == "v1":
        decision = rule_decision
    action = decision.proposal.get("context_action")
    if action in ("inherit", "entities", "replace") and inherited:
        decision.inherit_context = True
    if action == "new" and not any(x in message for x in _DEICTIC_FOLLOWUP_CUES):
        decision.inherit_context = False
    # 3. Build slots & blocking reasons without polluting chitchat/concept/fresh turns
    if decision.route in ("chitchat", "concept"):
        merged: dict[str, Any] = {}
        blocking_reasons: list[str] = []
        candidates: dict[str, Any] = {
            "ambiguous_load": False,
            "duplicate_street": False,
            "missing_lookup_scope": False,
            "compare_too_few": False,
            "blocking_reasons": [],
            "street_candidates": [],
            "compare_districts": [],
            "is_refinement": False,
        }
    else:
        merged, is_refinement = _merge_slots(
            message,
            cur_dict,
            inherited,
            ctx_norm,
            inherit_context=decision.inherit_context,
            expired_notice=expired_notice,
        )
        if refine_slots(message, cur_dict, merged, state, action=action):
            decision.inherit_context = True
            is_refinement = True
            merged["refine_spec"] = True
            if state.get("parent_snapshot", {}).get("query_specs") and decision.route != "plan":
                decision.route = "semantic"
        if cur_dict.get("slot") is None and (
                cur_dict.get("metric") in ("pile_count", "piled_grid_count", "capacity_kw", "avg_charge_load_kw")
                or any(word in message for word in ("每日", "日均", "日充电量", "全天"))):
            merged["slot"] = None
        suppress_load_ambig = decision.route == "open_sql" or _has_open_sql_cue(message)
        blocking_reasons, flags = _compute_blocking_reasons(
            message, merged, cur_dict, suppress_ambiguous_load=suppress_load_ambig
        )
        if state.get("graph_version", "v2") == "v2" and not is_hard_boundary and not merged.get("date_out_of_range"):
            window_request = propose(state, cur_dict, merged, decision)
            if window_request:
                decision.route = "plan"
                flags.update(compare_too_few=False, ambiguous_load=False,
                             missing_lookup_scope=bool(window_request.get("missing_scope")),
                             choose_output=bool(window_request.get("choose")))
                blocking_reasons = [key for key, value in flags.items() if value]
        if cur_dict.get("missing_level"):
            merged["missing_level"] = cur_dict["missing_level"]
            flags["missing_lookup_scope"] = True
            blocking_reasons = [key for key, value in flags.items() if value]
        if decision.route == "clarify" and not blocking_reasons:
            # Downgrade LLM clarify if no structured clarify payload applies
            decision.route = rule_decision.route if rule_decision.route != "clarify" else "semantic"
        elif blocking_reasons and decision.route != "open_sql":
            decision.route = "clarify"

        candidates = {
            **flags,
            "blocking_reasons": blocking_reasons,
            "street_candidates": list(merged.get("street_candidates") or []),
            "compare_districts": list(merged.get("compare_districts") or []),
            "is_refinement": is_refinement,
        }

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    detail_parts: list[str] = []
    if expired_notice:
        detail_parts.append("上下文已过期，已按当前请求与页面筛选恢复")
    if decision.route == "chitchat":
        detail_parts.append("判定为闲聊直答（0 查库，不污染上下文）")
    elif decision.route == "concept":
        detail_parts.append("判定为平台口径/概念说明（0 查库，不污染上下文）")
    else:
        detail_parts.append("承接上轮上下文" if decision.inherit_context else "独立新问")
        if merged.get("district"):
            detail_parts.append(f"区={merged['district']}")
        if merged.get("street"):
            detail_parts.append(f"街道={merged['street']}")
        if merged.get("grid_id"):
            detail_parts.append(f"网格={merged['grid_id']}")
        if merged.get("data_date"):
            detail_parts.append(f"日期={merged['data_date']}")
        if merged.get("metric"):
            detail_parts.append(f"指标={merged['metric']}")
        if blocking_reasons:
            detail_parts.append(f"待澄清={','.join(blocking_reasons)}")

    understand_tags = _build_understand_tags(
        message,
        decision,
        merged,
        expired_notice=expired_notice,
        blocking_reasons=blocking_reasons,
        model_label="DeepSeek" if llm_client and "deepseek" in llm_client.model.lower() else "模型",
    )
    step_rec = emit_step(
        "understand",
        "ok",
        elapsed_ms=elapsed_ms,
        detail="；".join(detail_parts) or "槽位解析完成",
        title="意图识别与规划",
        tags=understand_tags,
    )
    steps = upsert_step(state.get("steps"), step_rec)

    return {
        "slots": merged,
        "window_request": window_request,
        "candidates": candidates,
        "supervisor_route": decision.route,
        "supervisor_source": decision.source,
        "supervisor_reason": decision.reason,
        "supervisor_reply": decision.direct_reply,
        "supervisor_follow_ups": list(decision.follow_ups),
        "inherit_context": decision.inherit_context,
        "concept_topic": decision.concept_topic,
        "steps": steps,
    }


__all__ = ["SupervisorDecision", "VALID_SUPERVISOR_ROUTES", "understand_node"]
